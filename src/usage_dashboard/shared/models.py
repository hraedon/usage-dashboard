from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class Provider(Enum):
    CLAUDE = "claude"
    # A second, optional Claude account (e.g. a work login) with its own OAuth
    # pair. It reuses the whole Claude fetch/refresh/storage path; the clients
    # merge it into the Claude tile as a second, muted set of bars. Absent
    # unless its own tokens are configured.
    CLAUDE_WORK = "claude_work"
    ZAI = "zai"
    OLLAMA = "ollama"
    CODEX = "codex"
    OPENCODE = "opencode"
    # Google Antigravity (Plan 007), read through the official ``agy`` CLI.
    # The session/weekly pair is the shared Gemini (Flash/Pro) pool; Gemini 4
    # Argon's separate weekly-only bucket rides along as a scoped limit.
    ANTIGRAVITY = "antigravity"
    # The Umans Code prepaid wallet (Plan 004). Not a quota provider: the
    # reading is quota-less and its ``detail`` carries the formatted balance
    # ("$16.32" or "$16.32, promo: $7.14"). The touch layout gives it no tile
    # — it renders as the status-bar corner line instead.
    UMANS = "umans"


# Claude-family providers that share the CLI-profile fetch path (Plan 009),
# mapped to their account key. The client renders them as one "Claude" tile.
CLAUDE_PROVIDERS: dict[Provider, str] = {
    Provider.CLAUDE: "claude",
    Provider.CLAUDE_WORK: "claude_work",
}


class ReadingStatus(Enum):
    CURRENT = "current"
    STALE = "stale"
    OFFLINE = "offline"


# Throttle severity for quota-less providers, which have no percentage to
# colour by. "low" = deprioritised routing; "low_interactivity" = a heavy-day
# penalty where requests queue behind interactive sessions until
# service_mode.resets_at; "rate_limited" = a limit hit that keeps the account
# serving at low priority for the window; "boxed" = penalty box, the account is
# locked for the window. Worse states win; an unexpired boxed_until without the
# known-soft rate_limited reason is always "boxed" (fail safe).
THROTTLE_NONE = "none"
THROTTLE_LOW = "low"
THROTTLE_LOW_INTERACTIVITY = "low_interactivity"
THROTTLE_RATE_LIMITED = "rate_limited"
THROTTLE_BOXED = "boxed"

# Volume alert for quota-less providers: how close the trailing-window token
# total is to the (opaque, empirically-guessed) heavy-usage threshold. Computed
# server-side from configurable thresholds so the display isn't locked into
# today's guesses. Advisory only — throttle states always outrank it.
ALERT_NONE = "none"
ALERT_WARN = "warn"
ALERT_CRIT = "crit"


@dataclass(frozen=True, slots=True)
class ModelUsage:
    """A single model/tool's share of a provider's usage.

    Ollama's settings-page scrape filled this from the weekly bar's segments
    until Plan 012; its balance API has no per-model split. For z.ai it
    comes from the TIME_LIMIT API-tools quota's usageDetails (share = share of
    used calls, requests = call count).
    """

    name: str
    requests: int
    share_percent: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "requests": self.requests,
            "share_percent": self.share_percent,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ModelUsage:
        return cls(
            name=data["name"],
            requests=data["requests"],
            share_percent=data["share_percent"],
        )


@dataclass(frozen=True, slots=True)
class ScopedLimit:
    """An extra usage window beyond the ``session``/``weekly`` pair, rendered as
    its own additional bar.

    Two things use it:

    - **Claude** — a window scoped to a single model, from the
      ``/api/oauth/usage`` endpoint's ``limits[]`` array. The top-level
      ``five_hour``/``seven_day`` blocks are all-model aggregates; ``limits[]``
      additionally carries ``weekly_scoped`` entries whose ``scope`` names a
      specific model (e.g. ``{"model": {"display_name": "Fable"}}``). This is
      the only place per-model Claude usage is exposed.
    - **OpenCode Go** — the *monthly* window. It is an all-model aggregate, not
      a model scope, but it is structurally the same thing: a third window with
      a name, a percentage, and a reset time. Giving it first-class
      ``monthly_*`` fields would mean two more columns only one provider ever
      populates.

    ``is_active`` reflects the Claude endpoint's flag for whether this limit is
    the currently-binding constraint on the plan (a scoped limit can be present
    but not active); other providers leave it False.
    """

    name: str
    percent: float | None
    resets_at: datetime | None
    is_active: bool = False
    # Server-internal only: a relative countdown's reported resolution.
    # OpenCode's markup fallback reports rounded text for its monthly window;
    # keeping that resolution out of the API/DB prevents the idle scheduler
    # from mistaking normal countdown drift for usage movement.
    reset_granularity: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "percent": self.percent,
            "resets_at": _format_dt(self.resets_at),
            "is_active": self.is_active,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScopedLimit:
        return cls(
            name=data["name"],
            percent=data["percent"],
            resets_at=_parse_dt(data["resets_at"]),
            is_active=data.get("is_active", False),
        )


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    utc_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    return _parse_required_dt(value)


def _parse_required_dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    # Readings use naive UTC internally. Convert an explicit offset before
    # dropping it; otherwise a DB round trip changes observation/reset times.
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.replace(tzinfo=None)


@dataclass(frozen=True, slots=True)
class Reading:
    provider: Provider
    status: ReadingStatus
    session_percent: float | None
    session_resets_at: datetime | None
    weekly_percent: float | None
    weekly_resets_at: datetime | None
    fetched_at: datetime
    stale: bool
    detail: str | None = None
    models: list[ModelUsage] | None = None
    # Throttle severity (THROTTLE_NONE/LOW/BOXED/...). Quota-less providers use
    # this as their only severity signal, since they have no percentage to
    # colour by.
    throttle: str = THROTTLE_NONE
    # Volume alert (ALERT_NONE/WARN/CRIT): trailing-window token total vs the
    # configured heavy-usage thresholds. Advisory colour cue; throttle wins.
    alert: str = ALERT_NONE
    # Extra per-model usage windows (Claude ``limits[]`` weekly_scoped entries,
    # e.g. Fable). Rendered as additional bars; None/absent for providers that
    # don't report scoped limits.
    scoped_limits: list[ScopedLimit] | None = None
    # Countdown resolution (in seconds) each reset time was actually reported at, for
    # providers that publish a *relative* countdown rather than an absolute
    # instant (OpenCode's markup fallback scrapes "Resets in 5 hours"). The fetcher recomputes an
    # absolute instant from ``now`` every poll, so it drifts forward by ~the
    # poll gap even when nothing changed. The scheduler compares such resets
    # with a tolerance of one unit (which sits between that drift and a real
    # window rollover) instead of the tight absolute-reset epsilon. None = an
    # an exact/absolute-reset path (including OpenCode's hydration blob).
    # Server-internal only — deliberately not serialized, so it never leaks into
    # the API or the DB.
    session_reset_granularity: int | None = None
    weekly_reset_granularity: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider.value,
            "status": self.status.value,
            "session_percent": self.session_percent,
            "session_resets_at": _format_dt(self.session_resets_at),
            "weekly_percent": self.weekly_percent,
            "weekly_resets_at": _format_dt(self.weekly_resets_at),
            "fetched_at": _format_dt(self.fetched_at),
            "stale": self.stale,
            "detail": self.detail,
            "models": [m.to_dict() for m in self.models] if self.models else None,
            "throttle": self.throttle,
            "alert": self.alert,
            "scoped_limits": (
                [s.to_dict() for s in self.scoped_limits] if self.scoped_limits else None
            ),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Reading:
        return cls(
            provider=Provider(data["provider"]),
            status=ReadingStatus(data["status"]),
            session_percent=data["session_percent"],
            session_resets_at=_parse_dt(data["session_resets_at"]),
            weekly_percent=data["weekly_percent"],
            weekly_resets_at=_parse_dt(data["weekly_resets_at"]),
            fetched_at=_parse_required_dt(data["fetched_at"]),
            stale=data["stale"],
            detail=data.get("detail"),
            models=(
                [ModelUsage.from_dict(m) for m in data["models"]]
                if data.get("models")
                else None
            ),
            throttle=data.get("throttle", THROTTLE_NONE) or THROTTLE_NONE,
            alert=data.get("alert", ALERT_NONE) or ALERT_NONE,
            scoped_limits=(
                [ScopedLimit.from_dict(s) for s in data["scoped_limits"]]
                if data.get("scoped_limits")
                else None
            ),
        )


def make_offline_reading(provider: Provider, fetched_at: datetime) -> Reading:
    return Reading(
        provider=provider,
        status=ReadingStatus.OFFLINE,
        session_percent=None,
        session_resets_at=None,
        weekly_percent=None,
        weekly_resets_at=None,
        fetched_at=fetched_at,
        stale=True,
    )


def make_stale_reading(reading: Reading) -> Reading:
    return replace(reading, stale=True, status=ReadingStatus.STALE)
