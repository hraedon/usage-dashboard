from __future__ import annotations

import asyncio
import hmac
import html
import math
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from usage_dashboard.server.capacity import (
    DEFAULT_MAX_AGE_SECONDS,
    CapacitySnapshot,
    account_capacity,
    timestamp,
)
from usage_dashboard.server.db import Database
from usage_dashboard.server.enrolment import EnrolmentError, EnrolmentService
from usage_dashboard.server.login_page import render_login_html
from usage_dashboard.server.schedule_config import ScheduleConfig
from usage_dashboard.server.scheduler import FetchScheduler
from usage_dashboard.shared.format import umans_wallet_line
from usage_dashboard.shared.models import (
    ALERT_CRIT,
    ALERT_WARN,
    Provider,
    Reading,
    ReadingStatus,
    make_offline_reading,
)
from usage_dashboard.shared.offpeak import (
    zai_is_offpeak,
    zai_peak_label,
)

_bearer_scheme = HTTPBearer(auto_error=False)

# Every authenticated route is served under this prefix (Plan 003 WP-2). The
# unauthenticated routes (`/`, `/dashboard`, `/health`) deliberately stay off
# `/api` entirely — that is what lets the external ingress route one `/api`
# prefix instead of a hand-maintained path list that has silently 404'd the Pi
# fleet three times (WI-024).
API_V1_PREFIX = "/api/v1"

# The pre-prefix paths keep working. The server rolls on an image rebuild while
# the Pis roll on their own 15-minute `update.sh` timer, so a flag-day rename
# would 404 the whole fleet until every unit caught up. Both path sets are
# served from ONE router mounted twice, so they cannot drift apart. Retiring
# these is WP-4, gated on both units being confirmed on a WP-2 client.
LEGACY_ALIAS_PREFIX = ""

# --- Exposure declaration (Plan 003 WP-3, open question 1) -------------------
#
# Whether a route is reachable from the public host is DECLARED, never inferred.
# Inferring it from "is it authenticated" is default-allow: with a single `/api`
# Prefix on the external ingress, every new authenticated route would be
# internet-reachable the moment it exists. That is how `/history` got exposed on
# 2026-08-07 without anyone deciding to.
#
# Spread these into the route decorator. `openapi_extra` surfaces the marker in
# the OpenAPI schema, which is where the contract test reads it from — the only
# representation stable across fastapi versions (0.141 stopped exposing
# flattened routes on `app.routes`). The test requires EVERY authenticated route
# to carry a marker: an undeclared route fails the build rather than defaulting
# either way, so adding a route forces the decision.
#
#   @api.get("/readings", **EXTERNAL)
#   @api.get("/admin/reset", **INTERNAL_ONLY)
#
# INTERNAL_ONLY routes must be mounted off `/api` (see INTERNAL_V1_PREFIX) so
# the single external `/api` rule cannot reach them; the guard enforces that a
# declared-internal route is NOT covered by the external ingress.
EXPOSURE_KEY = "x-exposure"

# The only path prefixes a public host may route. The manifests live in the
# homelab repo, whose scripts/check-usage-dashboard-routes.py holds the live
# routes to this same list; change both together. The entries after `/api` are
# the legacy aliases, which stay until every Pi uses /api/v1.
PUBLIC_PREFIXES = ("/api", "/readings", "/schedule", "/refresh", "/history")
EXPOSURE_EXTERNAL = "external"
EXPOSURE_INTERNAL_ONLY = "internal-only"

EXTERNAL: dict[str, Any] = {"openapi_extra": {EXPOSURE_KEY: EXPOSURE_EXTERNAL}}
INTERNAL_ONLY: dict[str, Any] = {"openapi_extra": {EXPOSURE_KEY: EXPOSURE_INTERNAL_ONLY}}

# Reserved for authenticated-but-internal-only routes (an admin or debug
# endpoint). Deliberately NOT under /api, which the external ingress routes
# wholesale. Empty today; the machinery exists so the first such route cannot
# be exposed by accident.
INTERNAL_V1_PREFIX = "/internal/v1"


# Upper bound for /history windows — matches the default 7-day retention
# (RETENTION_DAYS). Larger windows are accepted up to this cap; rows older
# than retention simply won't exist.
_MAX_HISTORY_HOURS = 24 * 7

# Minimum gap between client-triggered refreshes (POST /refresh). The touch GUI
# polls every 5-30m on its own; a forced refresh beyond this pace would hammer
# the provider APIs into their own 429 limits.
_REFRESH_MIN_INTERVAL_SECONDS = 60.0

# Same thresholds as the Pi client's bar_color (client/format.py)
_CSS_GREEN = "#22c55e"
_CSS_ORANGE = "#f97316"
_CSS_RED = "#ef4444"
_CSS_GRAY = "#969696"
_CSS_YELLOW = "#eab308"

# The web view deliberately has its own order.  ``Provider`` order follows
# the scheduler's wiring (and includes the folded Claude work account), while
# this is the order a person scans the dashboard in.  OpenCode Go is a web-only
# card; the touch layout intentionally does not include it.
_WEB_PROVIDER_ORDER: tuple[Provider, ...] = (
    Provider.CLAUDE,
    Provider.CODEX,
    Provider.ANTIGRAVITY,
    Provider.ZAI,
    Provider.OLLAMA,
    Provider.OPENCODE,
)
_WEB_PROVIDER_NAMES: dict[Provider, str] = {
    Provider.CLAUDE: "Claude",
    Provider.CODEX: "Codex",
    # Antigravity's bars are the Gemini pool plus Gemini 4 Argon (Plan 007).
    Provider.ANTIGRAVITY: "Gemini",
    Provider.ZAI: "ZAI",
    Provider.OLLAMA: "Ollama",
    Provider.OPENCODE: "OpenCode Go",
}

# Keep these values together with the generated CSS so the responsive contract
# is easy to test without a browser.  At 1280px, body padding leaves 1256px:
# four 260px cards plus three 12px gaps fit.  At 320–390px only one does.
_WEB_BODY_PADDING = 12
_WEB_MAX_WIDTH = 1280
_WEB_GRID_MIN_WIDTH = 260
_WEB_GRID_GAP = 12
_RESET_NEAR_SECONDS = 3 * 24 * 60 * 60


def _bar_color_css(percent: float | None) -> str:
    if percent is None:
        return _CSS_GRAY
    if percent >= 85:
        return _CSS_RED
    if percent >= 75:
        return _CSS_ORANGE
    return _CSS_GREEN


def _alert_color_css(alert: str) -> str:
    """Alert severity -> detail-line colour (warn/orange, crit/red)."""
    if alert == ALERT_CRIT:
        return _CSS_RED
    if alert == ALERT_WARN:
        return _CSS_ORANGE
    return _CSS_GRAY


def _status_name(reading: Reading) -> str:
    """Return the visual status class for *reading*.

    Offline is intentionally checked before stale: an offline reading carries
    ``stale=True`` as part of the model, but the stronger state must remain
    visible to a glance.
    """
    if reading.status == ReadingStatus.OFFLINE:
        return "offline"
    if reading.status == ReadingStatus.STALE or reading.stale:
        return "stale"
    return "current"


def _worst_status(*readings: Reading | None) -> str:
    """Status for a card that may contain more than one account."""
    statuses = {_status_name(reading) for reading in readings if reading is not None}
    if "offline" in statuses:
        return "offline"
    if "stale" in statuses:
        return "stale"
    return "current"


def _status_badge_for(status: str) -> str:
    if status == "offline":
        return ' <span class="badge badge-offline">offline</span>'
    if status == "stale":
        return ' <span class="badge badge-stale">stale</span>'
    return ""


def _seconds_until_reset(resets_at: datetime, now: datetime) -> int:
    """Return whole UTC seconds until a reset, accepting naive or aware times."""
    target = (
        resets_at.replace(tzinfo=timezone.utc)
        if resets_at.tzinfo is None
        else resets_at.astimezone(timezone.utc)
    )
    current = (
        now.replace(tzinfo=timezone.utc)
        if now.tzinfo is None
        else now.astimezone(timezone.utc)
    )
    return int((target - current).total_seconds())


def _countdown_text(resets_at: datetime | None, now: datetime) -> str:
    if resets_at is None:
        return ""
    # Readings are stored as naive UTC, while direct renderer/parity tests often
    # use aware UTC datetimes.  Normalize both sides so the web renderer never
    # raises on an otherwise valid reading.
    total_seconds = _seconds_until_reset(resets_at, now)
    if total_seconds <= 0:
        return "resets 0m"
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    minutes = (total_seconds % 3600) // 60
    if days > 0:
        return f"resets {days}d {hours}h"
    return f"resets {hours}h {minutes}m"


def _countdown_state(resets_at: datetime | None, now: datetime) -> str:
    """Classify a reset the same way the touch client highlights it.

    ``near`` and ``expired`` are both urgent (the touch display uses its
    highlighted reset colour for both); only a reset more than three days away
    is ``distant``.  A missing reset has no visible countdown and is ``none``.
    """
    if resets_at is None:
        return "none"
    total_seconds = _seconds_until_reset(resets_at, now)
    if total_seconds <= 0:
        return "expired"
    if total_seconds <= _RESET_NEAR_SECONDS:
        return "near"
    return "distant"


def _status_badge(reading: Reading) -> str:
    return _status_badge_for(_status_name(reading))


def _bar_row(label: str, percent: float | None, resets_at: datetime | None, now: datetime) -> str:
    color = _bar_color_css(percent)
    width = max(0.0, min(percent, 100.0)) if percent is not None else 0.0
    pct_text = f"{percent:.0f}%" if percent is not None else "N/A"
    countdown = _countdown_text(resets_at, now)
    reset_state = _countdown_state(resets_at, now)
    reset_class = f" reset-{reset_state}" if reset_state != "none" else ""
    return (
        f'<div class="row"><span class="label">{html.escape(label)}</span>'
        f'<span class="track"><span class="fill" style="width:{width:.0f}%;'
        f'background:{color}"></span></span>'
        f'<span class="pct">{pct_text}</span></div>'
        f'<div class="resets{reset_class}" data-reset-state="{reset_state}">'
        f"{countdown}</div>"
    )


def _reading_time_utc(reading: Reading) -> datetime:
    fetched = reading.fetched_at
    return (
        fetched.replace(tzinfo=timezone.utc)
        if fetched.tzinfo is None
        else fetched.astimezone(timezone.utc)
    )


def _age_text(fetched: datetime, now: datetime) -> str:
    minutes = max(0, -_seconds_until_reset(fetched, now)) // 60
    if minutes < 60:
        return f"{minutes}m ago"
    if minutes < 48 * 60:
        return f"{minutes // 60}h ago"
    return f"{minutes // (24 * 60)}d ago"


def _account_rows(reading: Reading, now: datetime, label: str = "") -> str:
    prefix = f"{label} " if label else ""
    rows = ""
    if reading.session_percent is not None:
        rows += _bar_row(
            f"{prefix}Session", reading.session_percent, reading.session_resets_at, now
        )
    if reading.weekly_percent is not None:
        rows += _bar_row(
            f"{prefix}Weekly", reading.weekly_percent, reading.weekly_resets_at, now
        )
    for sl in reading.scoped_limits or []:
        rows += _bar_row(f"{prefix}{sl.name}", sl.percent, sl.resets_at, now)
    # Use the reading's own timestamp: the page-wide maximum can hide a
    # slower account. Offline placeholders also carry fetched_at, so avoid
    # implying that this timestamp proves a successful provider fetch.
    fetched = _reading_time_utc(reading)
    timestamp = fetched.isoformat().replace("+00:00", "Z")
    rows += (
        f'<div class="reading-time">{html.escape(prefix)}Reading time '
        f'<time datetime="{timestamp}">{fetched:%Y-%m-%d %H:%M:%S} UTC</time> '
        f"({_age_text(fetched, now)})</div>"
    )
    return rows


def _render_dashboard_html(readings: list[Reading], now: datetime) -> str:
    by_provider = {r.provider: r for r in readings}
    cards: list[str] = []
    for provider in _WEB_PROVIDER_ORDER:
        # The work Claude account folds into the Claude card, not its own.  If
        # only the work account exists, it still gets one correctly named
        # Claude card rather than disappearing with the folded account.
        if provider == Provider.CLAUDE:
            reading = by_provider.get(Provider.CLAUDE) or by_provider.get(
                Provider.CLAUDE_WORK
            )
        else:
            reading = by_provider.get(provider)
        if reading is None:
            continue

        work = by_provider.get(Provider.CLAUDE_WORK)
        card_status = _worst_status(
            reading,
            work if provider == Provider.CLAUDE and Provider.CLAUDE in by_provider else None,
        )
        name = html.escape(_WEB_PROVIDER_NAMES[provider]) + _status_badge_for(card_status)
        # z.ai's plan discounts off-peak use (peak = Mon–Fri 14:00–18:00
        # Singapore time): tint the card header green off-peak / orange peak so
        # "use it now vs wait it out" is glanceable from across the room.
        header_style = ""
        peak_note = ""
        if provider == Provider.ZAI:
            offpeak = zai_is_offpeak(now)
            color = _CSS_GREEN if offpeak else _CSS_ORANGE
            header_style = f' style="color:{color}"'
            # ...and say how long it lasts. The tint alone answers "is it
            # peak?" but not "for how much longer?", which is the actionable
            # half — you cannot tell from a colour whether to start a job now
            # or wait twenty minutes. Same label the panel shows (WI-030).
            peak_note = (
                f'<span class="peak" style="color:{color}">'
                f"{html.escape(zai_peak_label(now))}</span>"
            )
        if provider == Provider.CLAUDE and Provider.CLAUDE in by_provider and work is not None:
            body = _account_rows(reading, now, "me") + _account_rows(work, now, "work")
        else:
            body = _account_rows(reading, now)
        if reading.detail:
            # Detail lines render under the percentage bars (z.ai's weekly
            # token total) or as the whole card body (quota-less providers).
            # Coloured by the volume alert so "close to the wall" is glanceable.
            detail_color = _alert_color_css(reading.alert)
            body += (
                f'<div class="detail" style="color:{detail_color}">'
                f"{html.escape(reading.detail)}</div>"
            )
        cards.append(
            f'<section class="card status-{card_status}" '
            f'data-provider="{provider.value}" data-status="{card_status}">'
            f'<h2{header_style}>{name}{peak_note}</h2>'
            f"{body}</section>"
        )

    fetched = max((_reading_time_utc(r) for r in readings), default=now)
    provider_count = len(cards)
    provider_word = "provider" if provider_count == 1 else "providers"
    # The Umans wallet capsule (Plan 004): the web counterpart of the touch
    # panel's corner line. Same shared rule, same string — floated right so it
    # sits in the header's corner the way the panel puts it in the status
    # band's corner. A capsule, not a card: the wallet is a balance, not a
    # quota provider with bars.
    wallet_line = umans_wallet_line(readings)
    wallet_pill = (
        f'<span class="wallet">{html.escape(wallet_line)}</span>'
        if wallet_line
        else ""
    )
    header = (
        f'<header><h1>AI Usage {wallet_pill}'
        '<span class="provider-count">'
        f"{provider_count} {provider_word}</span></h1></header>"
    )
    footer = (
        f"Latest reading time {fetched.strftime('%Y-%m-%d %H:%M:%S')} UTC "
        "&middot; refreshes every 5&ndash;30m (adaptive)"
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="300">
<title>AI Usage</title>
<style>
:root {{ --maxw: {_WEB_MAX_WIDTH}px; }}
* {{ box-sizing: border-box; }}
body {{ background:#000; color:#fff; font-family:-apple-system,system-ui,sans-serif;
  margin:0; padding:{_WEB_BODY_PADDING}px; min-width:0; }}
header, footer, .grid {{ width:100%; max-width:var(--maxw); margin-inline:auto; min-width:0; }}
header h1 {{ margin:4px 4px 12px; font-size:1.1rem; font-weight:600;
  letter-spacing:0.06em; color:#ddd; }}
/* Count displayed cards, not raw readings: Claude's optional work account is
   folded into the single Claude card below. */
.provider-count {{ float:right; color:#969696; font-size:0.78rem; font-weight:400;
  letter-spacing:0; }}
/* Umans wallet capsule (Plan 004) — the /dashboard twin of the panel's
   corner line. Declared before .provider-count so, both being float:right,
   the capsule takes the very corner and the count sits to its left. Bounded
   so a long balance can't wrap the header on a phone. */
.wallet {{ float:right; margin-left:10px; max-width:40vw; overflow:hidden;
  text-overflow:ellipsis; white-space:nowrap; color:#ccc; background:#1c1c1c;
  border:1px solid #333; border-radius:999px; padding:1px 10px;
  font-size:0.72rem; font-weight:400; letter-spacing:0; line-height:1.6;
  font-variant-numeric:tabular-nums; }}
/* Fluid grid: 1 column on a phone, 2 on a tablet, up to 4 on a desktop,
   driven by the card min width — no per-device breakpoints needed. */
.grid {{ display:grid; grid-template-columns:repeat(auto-fit,
  minmax(min(100%, {_WEB_GRID_MIN_WIDTH}px), 1fr));
  gap:{_WEB_GRID_GAP}px; align-items:start; }}
.card {{ background:#111; border:1px solid #292929; border-left:4px solid #3b3b3b;
  border-radius:12px; padding:14px 16px; min-width:0; }}
.card.status-stale {{ background:#17130b; border-color:#a16207;
  border-left-color:{_CSS_ORANGE}; }}
.card.status-offline {{ background:#180d0d; border-color:#991b1b;
  border-left-color:{_CSS_RED}; }}
h2 {{ margin:0 0 10px; font-size:1.05rem; letter-spacing:0.04em; }}
.badge {{ font-size:0.7rem; font-weight:700; border:1px solid;
  border-radius:6px; padding:1px 6px; vertical-align:middle; }}
.badge-stale {{ color:{_CSS_ORANGE}; border-color:{_CSS_ORANGE};
  background:#2b1c0a; }}
.badge-offline {{ color:{_CSS_RED}; border-color:{_CSS_RED};
  background:#301010; }}
/* Peak-window countdown beside a card title. Floated right so it reads as a
   subtitle rather than part of the provider name, matching the Pi, where it
   sits in the tile's subtitle slot. */
.peak {{ float:right; font-size:0.78rem; font-weight:400;
  letter-spacing:0; line-height:1.6; }}
.row {{ display:flex; align-items:center; gap:10px; min-width:0; }}
.label {{ flex:0 1 96px; min-width:0; overflow:hidden; text-overflow:ellipsis;
  white-space:nowrap; font-size:0.85rem; color:#ccc; }}
.track {{ flex:1; height:12px; background:#323232; border-radius:6px; overflow:hidden;
  display:block; min-width:0; }}
.fill {{ display:block; height:100%; }}
.pct {{ flex:0 0 44px; width:44px; text-align:right;
  font-variant-numeric:tabular-nums; }}
.resets {{ margin:2px 0 8px 106px; font-size:0.75rem; color:#969696;
  font-variant-numeric:tabular-nums; }}
.resets.reset-near, .resets.reset-expired {{ color:{_CSS_YELLOW};
  font-weight:700; }}
.resets.reset-distant {{ color:#969696; }}
.reading-time {{ margin:6px 0 8px; color:#969696; font-size:0.75rem;
  line-height:1.4; font-variant-numeric:tabular-nums; overflow-wrap:anywhere; }}
.detail {{ font-size:1.0rem; color:#ccc; font-variant-numeric:tabular-nums;
  overflow-wrap:anywhere; }}
footer {{ text-align:center; color:#555; font-size:0.7rem; margin-top:12px; }}
</style>
</head>
<body>
{header}
<main class="grid">
{"".join(cards)}
</main>
<footer>{footer}</footer>
</body>
</html>"""


def _same_api_key(supplied: str, expected: str) -> bool:
    # Compare bytes so non-ASCII input cannot turn an auth refusal into a
    # TypeError. This also keeps both credential surfaces on one comparison.
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


# Request bodies for the enrolment routes. Module level, not local to
# create_app: the module's `from __future__ import annotations` postpones
# annotation evaluation, and FastAPI resolves parameter annotations in module
# scope — a locally-defined model is invisible there and degrades to a query
# parameter (the 422 this comment replaces).
class _ClaudeLoginRequest(BaseModel):
    account: str = "personal"


class _CredentialRequest(BaseModel):
    provider: str
    credential: str
    workspace_id: str | None = None


class _JobInputRequest(BaseModel):
    text: str


def _make_auth_dependency(
    api_key: str,
    display_api_key: str | None = None,
) -> Callable[..., Any]:
    """Bearer check for one route.

    Without *display_api_key* only the operator key is accepted. With it, the
    read-only display credential (Plan 010) is accepted **on this route only** —
    the caller decides the scope by which router the dependency guards, so
    passing it to anything but the readings route would widen that credential.
    """

    async def verify_bearer(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> str:
        if credentials is None:
            raise HTTPException(status_code=401)
        if _same_api_key(credentials.credentials, api_key):
            return credentials.credentials
        if display_api_key and _same_api_key(credentials.credentials, display_api_key):
            return credentials.credentials
        raise HTTPException(status_code=401)

    return verify_bearer


def create_app(
    api_key: str,
    db: Database,
    configured_providers: Iterable[Provider] | Callable[[], Iterable[Provider]] | None = None,
    schedule_config: ScheduleConfig | None = None,
    scheduler: FetchScheduler | None = None,
    enrolment: EnrolmentService | None = None,
    agent_api_key: str | None = None,
    display_api_key: str | None = None,
) -> FastAPI:
    if agent_api_key and _same_api_key(agent_api_key, api_key):
        raise ValueError("AGENT_API_KEY must differ from API_KEY to remain read-only")
    if display_api_key and _same_api_key(display_api_key, api_key):
        raise ValueError("DISPLAY_API_KEY must differ from API_KEY to remain read-only")
    if (
        display_api_key
        and agent_api_key
        and _same_api_key(display_api_key, agent_api_key)
    ):
        # Sharing would widen whichever credential outlives the other: the
        # agent token could then read /readings, or the display token could
        # reach /api/v1/agent/capacity.
        raise ValueError("DISPLAY_API_KEY must differ from AGENT_API_KEY")
    app = FastAPI()
    auth = _make_auth_dependency(api_key)
    # Authenticated routes live on this router so they can be mounted at both
    # /api/v1 and the legacy root paths from a single definition.
    api = APIRouter()
    agent_api = APIRouter()
    # Plan 010: the readings route is the one surface the Pi's cellular
    # readings worker may cross the metered link for. It gets its own router
    # (mounted on both path sets like `api`) because it is the only route that
    # also accepts the read-only display credential. Keeping it off `api` is
    # what scopes that credential: nothing else ever depends on it.
    readings = APIRouter()
    readings_auth = _make_auth_dependency(api_key, display_api_key)

    async def agent_auth(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> None:
        supplied = credentials.credentials if credentials is not None else ""
        full_access = bool(supplied) and _same_api_key(supplied, api_key)
        read_only = bool(agent_api_key) and _same_api_key(supplied, agent_api_key or "")
        if not (full_access or read_only):
            raise HTTPException(status_code=401)

    # Plan 006: enrolment mints credentials, so it is INTERNAL_ONLY — mounted
    # once under /internal/v1 and never reachable through the external
    # ingress's whole-/api rule.
    internal = APIRouter()

    # Only report providers that are actually configured. A provider that was
    # never configured is omitted entirely rather than fabricated as "offline",
    # so a real outage (configured but not reporting) is distinguishable from
    # an absent config (WI-003). A callable follows runtime enrollment while
    # static iterables retain their startup snapshot semantics, including
    # enum classes that are both iterable and callable.
    if callable(configured_providers) and not isinstance(configured_providers, Iterable):
        provider_source = configured_providers
    else:
        configured = tuple(Provider if configured_providers is None else configured_providers)

        def provider_source() -> Iterable[Provider]:
            return configured

    def _reported_readings() -> list[Reading]:
        readings: dict[Provider, Reading] = db.get_latest_readings()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        return [
            readings.get(provider) or make_offline_reading(provider, now)
            for provider in provider_source()
        ]

    @agent_api.get("/agent/capacity", tags=["agents"], **EXTERNAL)
    async def get_agent_capacity(
        response: Response,
        account: Provider | None = None,
        max_age_seconds: int = Query(default=DEFAULT_MAX_AGE_SECONDS, ge=30, le=86400),
        _user: None = Depends(agent_auth),
    ) -> CapacitySnapshot:
        """Assess cached reported limits; does not reserve quota or predict job completion."""
        providers = tuple(provider_source())
        if account is not None and account not in providers:
            raise HTTPException(status_code=404, detail="account_not_configured")
        selected = [account] if account is not None else providers
        now = datetime.now(timezone.utc)
        readings = db.get_latest_readings()
        response.headers["Cache-Control"] = "no-store"
        return CapacitySnapshot(
            schema_version="agent-capacity-v1",
            generated_at=timestamp(now),
            max_age_seconds=max_age_seconds,
            accounts=[
                account_capacity(p, readings.get(p), now=now, max_age_seconds=max_age_seconds)
                for p in selected
            ],
        )

    @readings.get("/readings", **EXTERNAL)
    async def get_readings(
        _user: str = Depends(readings_auth),
    ) -> list[dict[str, Any]]:
        return [reading.to_dict() for reading in _reported_readings()]

    # On-demand refresh (WI-012): the touch GUI posts here to force an
    # immediate collection cycle instead of waiting out the idle ladder.
    # Rate-limit state lives in the closure so each app instance (and each
    # test) gets an independent limiter; ``scheduler is None`` means the app
    # was built without a scheduler (tests, or a config-only server) and the
    # endpoint reports it as unavailable rather than crashing.
    refresh_lock = threading.Lock()
    refresh_last: float = -math.inf

    @api.post("/refresh", **EXTERNAL)
    async def refresh(_user: str = Depends(auth)) -> dict[str, Any]:
        if scheduler is None:
            raise HTTPException(
                status_code=501,
                detail="refresh unavailable (no scheduler configured)",
            )
        nonlocal refresh_last
        now = time.monotonic()
        with refresh_lock:
            elapsed = now - refresh_last
            if elapsed < _REFRESH_MIN_INTERVAL_SECONDS:
                remaining = math.ceil(_REFRESH_MIN_INTERVAL_SECONDS - elapsed)
                raise HTTPException(
                    status_code=429,
                    detail=f"refresh rate-limited; retry in {remaining}s",
                )
            refresh_last = now
        # Run the fetch off the event loop (it does provider network I/O) and
        # wait for it so the client's follow-up /readings poll returns fresh
        # data rather than a race with a background fetch.
        await asyncio.to_thread(scheduler.fetch_now)
        return {"status": "ok", "refreshed": True}

    @api.get("/history", **EXTERNAL)
    async def get_history(
        provider: str,
        hours: float = 24.0,
        _user: str = Depends(auth),
    ) -> dict[str, Any]:
        # Stored readings for one provider over a trailing window, oldest
        # first — for switchboard/operator trend queries. Authenticated like
        # /readings (unlike /dashboard, which is deliberately open).
        try:
            prov = Provider(provider)
        except ValueError:
            valid = ", ".join(sorted(p.value for p in Provider))
            raise HTTPException(
                status_code=400,
                detail=f"unknown provider {provider!r} (valid: {valid})",
            ) from None
        if not 0 < hours <= _MAX_HISTORY_HOURS:
            raise HTTPException(
                status_code=400,
                detail=f"hours must be in (0, {_MAX_HISTORY_HOURS}]",
            )
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
        readings = db.get_readings_since(prov, since)
        return {
            "provider": prov.value,
            "hours": hours,
            "readings": [r.to_dict() for r in readings],
        }

    @app.get("/")
    async def root() -> RedirectResponse:
        # Bare hostname → the dashboard, so the presented URL is just the host.
        return RedirectResponse(url="/dashboard")

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        # Unauthenticated by design: intended for private networks only, and
        # exposes nothing beyond what the display already shows.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        return HTMLResponse(_render_dashboard_html(_reported_readings(), now))

    @api.get("/schedule", **EXTERNAL)
    async def get_schedule(
        unit: str | None = None,
        _user: str = Depends(auth),
    ) -> dict[str, str | None]:
        # Raw spec for the requesting unit (?unit=<UNIT_ID>), or the default,
        # or null. The client parses/validates and falls back on its own.
        spec = schedule_config.for_unit(unit) if schedule_config is not None else None
        return {"schedule": spec}

    # -- enrolment (Plan 006) -------------------------------------------
    #
    # Blocking work (PTY spawn, the codex pause bracket, live verification)
    # runs off the event loop via to_thread, mirroring POST /refresh. All of
    # it requires the bearer key; without an EnrolmentService (tests, a
    # config-only server) the routes report 501 like /refresh does.

    def _require_enrolment() -> EnrolmentService:
        if enrolment is None:
            raise HTTPException(
                status_code=501, detail="enrolment unavailable (not configured)"
            )
        return enrolment

    @internal.get("/login/status", **INTERNAL_ONLY)
    async def login_status(_user: str = Depends(auth)) -> dict[str, Any]:
        return await asyncio.to_thread(_require_enrolment().status)

    @internal.post("/login/claude", **INTERNAL_ONLY)
    async def login_claude(
        request: _ClaudeLoginRequest, _user: str = Depends(auth)
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_require_enrolment().start_claude, request.account)
        except EnrolmentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @internal.post("/login/codex", **INTERNAL_ONLY)
    async def login_codex(_user: str = Depends(auth)) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_require_enrolment().start_codex)
        except EnrolmentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @internal.post("/login/antigravity", **INTERNAL_ONLY)
    async def login_antigravity(_user: str = Depends(auth)) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_require_enrolment().start_antigravity)
        except EnrolmentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @internal.post("/login/credential", **INTERNAL_ONLY)
    async def login_credential(
        request: _CredentialRequest, _user: str = Depends(auth)
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                _require_enrolment().submit_credential,
                request.provider,
                request.credential,
                request.workspace_id,
            )
        except EnrolmentError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @internal.get("/login/jobs/{job_id}", **INTERNAL_ONLY)
    async def login_job(job_id: str, _user: str = Depends(auth)) -> dict[str, Any]:
        try:
            job = await asyncio.to_thread(_require_enrolment().get_job, job_id)
        except EnrolmentError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return job.to_dict()

    @internal.post("/login/jobs/{job_id}/input", **INTERNAL_ONLY)
    async def login_job_input(
        job_id: str, request: _JobInputRequest, _user: str = Depends(auth)
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                _require_enrolment().send_input, job_id, request.text
            )
        except EnrolmentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @internal.post("/login/jobs/{job_id}/cancel", **INTERNAL_ONLY)
    async def login_job_cancel(job_id: str, _user: str = Depends(auth)) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_require_enrolment().cancel, job_id)
        except EnrolmentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/login", response_class=HTMLResponse)
    async def login_pane() -> HTMLResponse:
        # Unauthenticated shell exactly like /dashboard: the pane carries no
        # data until the operator supplies the API key, and /login is not on
        # the external ingress (which routes /api plus the legacy aliases).
        return HTMLResponse(render_login_html())

    @app.get("/health")
    async def health() -> dict[str, str]:
        # The liveness probe: fail only when polling itself has stopped, so
        # the pod is restarted. A failing provider is not a dead server.
        if scheduler is not None and not scheduler.is_healthy():
            raise HTTPException(status_code=503, detail="scheduler stopped")
        return {"status": "ok"}

    # Mount the authenticated surface twice: canonically under /api/v1, and at
    # the legacy root paths for the fleet still on the old client. Same router
    # object, so a route can never exist on one set and not the other.
    app.include_router(api, prefix=API_V1_PREFIX)
    app.include_router(api, prefix=LEGACY_ALIAS_PREFIX)
    app.include_router(readings, prefix=API_V1_PREFIX)
    app.include_router(readings, prefix=LEGACY_ALIAS_PREFIX)
    app.include_router(internal, prefix=INTERNAL_V1_PREFIX)
    # New agent routes have no pre-versioning clients and need no root alias.
    app.include_router(agent_api, prefix=API_V1_PREFIX)

    return app
