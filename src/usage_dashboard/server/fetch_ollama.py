"""Ollama cloud usage from the documented balance endpoint (Plan 012).

``GET https://ollama.com/api/balance`` with an Ollama API key as Bearer
(https://docs.ollama.com/api/balance.md). This replaced scraping
``ollama.com/settings`` with a WorkOS browser session cookie, which expired
and could not be re-minted outside a real browser.

``included`` comes in one of two documented shapes:

- **legacy plans** (session + weekly limits): ``session`` and ``weekly``, each
  ``{"remaining_percent": 0-100, "resets_at": <UTC ISO>}``. They map onto the
  reading's two windows as *used* percentages with exact reset instants.
- **current plans** (monthly dollar allowance, since 2026-08-31):
  ``{"balance_usd", "allowance_usd", "period": {"from", "until"}}``. That is a
  single monthly window, carried as a ``ScopedLimit`` named "Monthly" — the
  same shape OpenCode's monthly window uses.

``purchased.balance_usd`` (unexpired bought credit) is reported in ``detail``.
The endpoint allows 10 requests/minute per user and answers 429 with
``Retry-After``; the scheduler polls far below that.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

import httpx

from usage_dashboard.server.fetch_types import (
    FetchAuthError,
    FetchError,
    FetchRateLimitError,
    dump_json,
    retry_after_seconds,
)
from usage_dashboard.shared.models import Provider, Reading, ReadingStatus, ScopedLimit

_OLLAMA_BALANCE_URL = "https://ollama.com/api/balance"
_TIMEOUT = 30.0
_MONTHLY = "Monthly"


def _number(value: object) -> float | None:
    """A finite JSON number, else None (bools are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _clamp_percent(value: float) -> float:
    return max(0.0, min(100.0, value))


def _parse_instant(value: object) -> datetime | None:
    """An ISO-8601 instant as naive UTC (the readings' convention)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _window(block: object) -> tuple[float, datetime | None] | None:
    """(used percent, reset) from a legacy ``session``/``weekly`` block."""
    if not isinstance(block, dict):
        return None
    remaining = _number(block.get("remaining_percent"))
    if remaining is None:
        return None
    return _clamp_percent(100.0 - remaining), _parse_instant(block.get("resets_at"))


def _money(usd: float) -> str:
    sign = "-" if usd < 0 else ""
    return f"{sign}${abs(usd):,.2f}"


def _purchased_usd(payload: dict[str, Any]) -> float | None:
    purchased = payload.get("purchased")
    if not isinstance(purchased, dict):
        return None
    amount = _number(purchased.get("balance_usd"))
    return amount if amount is not None and amount > 0 else None


def parse_balance(payload: object, now: datetime) -> Reading:
    """Fold a ``/api/balance`` response into a reading.

    Raises ``FetchError`` when neither documented shape is present, so a
    format change surfaces as a failed fetch rather than an empty tile.
    """
    if not isinstance(payload, dict):
        raise FetchError("Ollama balance response is not a JSON object")
    included = payload.get("included")
    if not isinstance(included, dict):
        raise FetchError("Ollama balance response has no 'included' block")

    purchased = _purchased_usd(payload)
    session = _window(included.get("session"))
    weekly = _window(included.get("weekly"))

    if session is not None or weekly is not None:
        return Reading(
            provider=Provider.OLLAMA,
            status=ReadingStatus.CURRENT,
            session_percent=session[0] if session else None,
            session_resets_at=session[1] if session else None,
            weekly_percent=weekly[0] if weekly else None,
            weekly_resets_at=weekly[1] if weekly else None,
            fetched_at=now,
            stale=False,
            detail=f"{_money(purchased)} purchased credit" if purchased else None,
        )

    balance = _number(included.get("balance_usd"))
    allowance = _number(included.get("allowance_usd"))
    if balance is not None and allowance is not None and allowance > 0:
        period = included.get("period")
        until = _parse_instant(period.get("until")) if isinstance(period, dict) else None
        used = round(_clamp_percent((allowance - balance) / allowance * 100.0), 2)
        detail = f"{_money(balance)} of {_money(allowance)} left"
        if purchased:
            detail += f", +{_money(purchased)} purchased"
        return Reading(
            provider=Provider.OLLAMA,
            status=ReadingStatus.CURRENT,
            session_percent=None,
            session_resets_at=None,
            weekly_percent=None,
            weekly_resets_at=None,
            fetched_at=now,
            stale=False,
            detail=detail,
            # Purchased credit keeps the account usable past the allowance, so
            # the window only binds when there is none.
            scoped_limits=[
                ScopedLimit(
                    name=_MONTHLY, percent=used, resets_at=until, is_active=not purchased
                )
            ],
        )

    raise FetchError("Ollama balance response missing usage data")


def fetch_ollama_usage(api_key: str) -> Reading:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    try:
        # Redirects are not followed: the API never redirects a valid call,
        # and following one would carry the bearer key to wherever it points.
        with httpx.Client(timeout=_TIMEOUT, follow_redirects=False) as client:
            response = client.get(_OLLAMA_BALANCE_URL, headers=headers)
    except httpx.HTTPError as exc:
        raise FetchError(f"Ollama balance request failed: {type(exc).__name__}") from exc

    status = response.status_code
    if status in (401, 403):
        raise FetchAuthError(f"Ollama API key rejected: HTTP {status}")
    if status == 429:
        raise FetchRateLimitError(
            "Ollama balance rate limited: HTTP 429",
            retry_after_seconds=retry_after_seconds(response),
        )
    if status != 200:
        raise FetchError(f"Ollama balance request failed: HTTP {status}")

    try:
        payload = response.json()
    except ValueError as exc:
        raise FetchError("Ollama balance response is not JSON") from exc
    dump_json("ollama_balance.json", payload)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return parse_balance(payload, now)
