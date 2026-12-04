"""Claude subscription quota via the official Claude Code CLI (Plans 009 & 011).

Each account has a persistent ``CLAUDE_CONFIG_DIR`` on the PVC
(``/data/claude-personal``, ``/data/claude-work``). The official CLI owns the
sign-in, credential file, and token refresh; this module runs its zero-turn
print-mode slash command and parses the structured JSONL stream directly —
never opening ``.credentials.json`` and never calling the undocumented
``GET /api/oauth/usage`` endpoint::

    claude -p /usage \\
      --output-format stream-json --verbose \\
      --no-session-persistence \\
      --setting-sources "" \\
      --strict-mcp-config \\
      --tools ""

**Verified against Claude Code 2.1.322 (linux x64, 2026-12-04), not docs.**
Keep it that way: re-verify every point below on a version bump.

- Result: 3 JSONL events (``system/init``, ``assistant``, ``result``). The
  ``result`` event confirms ``num_turns == 0``, ``duration_api_ms == 0``,
  ``total_cost_usd == 0``, and ``local_command == "usage"`` (~1.7 s wall time,
  ~308 MB peak RSS).
- Quota payload: the ``assistant`` event carries ``usage_report.rate_limits``
  with a ``limits[]`` list (``session``, ``weekly_all``, ``weekly_scoped``
  with ``scope.model.display_name``, ``percent``, ISO-8601 UTC ``resets_at``,
  ``is_active``). A live capture is in ``tests/fixtures/claude_usage_2.1.322.jsonl``.
- Signed-out vs transient disambiguation: when signed out, ``/usage`` still
  exits 0 with ``local_command == "usage"`` and ``num_turns == 0``, omitting
  ``usage_report.rate_limits``. On missing ``rate_limits``, this module runs
  ``claude auth status --json`` (~0.2 s): ``loggedIn: false`` raises
  :class:`FetchAuthError`, while ``loggedIn: true`` (or an indeterminate check)
  raises a transient :class:`FetchError` so a backend/429 blip uses normal
  exponential backoff instead of parking the tile behind "login required".
- PVC hygiene: ``--no-session-persistence`` avoids per-run transcripts, each
  run gets a throwaway ``HOME`` (discarding ~6 kB/run cache), and empty
  ``session-env/<uuid>/`` directories under ``CLAUDE_CONFIG_DIR`` are swept
  after each run under the profile lock.
- ``--bare`` is unusable (disables OAuth), and
  ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`` must NEVER be set (verified
  live on 2.1.322 that it suppresses ``rate_limits`` in ``/usage``).

POSIX-only (``fcntl`` via :mod:`cli_home`), like the rest of the server.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from usage_dashboard.server.cli_home import home_lock, recover_interrupted_swap
from usage_dashboard.server.fetch_types import FetchAuthError, FetchError, dump_json
from usage_dashboard.shared.models import Provider, Reading, ReadingStatus, ScopedLimit

logger = logging.getLogger(__name__)

DEFAULT_CLAUDE_BIN = "claude"

# Account keys -> where each account's CLI profile lives on the PVC. The env
# overrides exist for tests and non-default PVC layouts.
DEFAULT_PROFILE_DIRS = {
    "claude": "/data/claude-personal",
    "claude_work": "/data/claude-work",
}
PROFILE_DIR_ENV = {
    "claude": "CLAUDE_CONFIG_DIR_PERSONAL",
    "claude_work": "CLAUDE_CONFIG_DIR_WORK",
}
ACCOUNT_PROVIDERS = {"claude": Provider.CLAUDE, "claude_work": Provider.CLAUDE_WORK}

# A healthy run takes ~1.7 s; the bound stops a wedged child from holding the
# scheduler thread (and the profile lock) indefinitely.
_DEFAULT_TIMEOUT = 60.0

# The only environment the child gets: the pod's environment carries the
# dashboard API key and every provider secret, and a stray ANTHROPIC_API_KEY
# would silently switch the CLI to API-key auth.
_ENV_PASSTHROUGH = (
    "PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy",
)

# On a timeout the child gets SIGTERM and this long to exit before SIGKILL. A
# CLI killed outright between rotating the token server-side and renaming the
# new file into place would strand the profile on a dead refresh token.
_KILL_GRACE_SECONDS = 5.0

# Words in an ``is_error`` result that mean the CLI's own auth is broken (a
# re-login fixes it), as opposed to a transient failure (a retry fixes it).
_AUTH_HINTS = ("login", "log in", "logged in", "auth", "expired", "invalid_grant", "401", "403")


class MissingRateLimitsError(FetchError):
    """``claude -p /usage`` succeeded with zero turns but omitted ``rate_limits``."""


@dataclass(frozen=True)
class ClaudeProfileConfig:
    """One Claude account's CLI profile."""

    config_dir: str
    binary: str = DEFAULT_CLAUDE_BIN
    timeout: float = _DEFAULT_TIMEOUT


def profile_dir(store_key: str) -> str:
    """The configured ``CLAUDE_CONFIG_DIR`` for an account key."""
    return os.environ.get(PROFILE_DIR_ENV[store_key]) or DEFAULT_PROFILE_DIRS[store_key]


def is_enrolled(config_dir: str) -> bool:
    """True when the profile directory exists and is non-empty (signed in)."""
    if not os.path.isdir(config_dir):
        return False
    try:
        with os.scandir(config_dir) as entries:
            return any(True for _ in entries)
    except OSError:
        return False


def usage_command(binary: str) -> list[str]:
    """The exact argv for the zero-turn structured usage query."""
    return [
        binary,
        "-p",
        "/usage",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--tools",
        "",
    ]


def auth_status_command(binary: str) -> list[str]:
    """The exact argv for the fast local auth-state check."""
    return [binary, "auth", "status", "--json"]


def cli_env(config_dir: str, home: str) -> dict[str, str]:
    """A minimal child environment pinning the CLI to *config_dir*."""
    env = {name: os.environ[name] for name in _ENV_PASSTHROUGH if name in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = home
    env["CLAUDE_CONFIG_DIR"] = config_dir
    env["TZ"] = "UTC"
    env["DISABLE_AUTOUPDATER"] = "1"
    return env


def _stop_group(proc: subprocess.Popen[bytes]) -> None:
    for sig, grace in ((signal.SIGTERM, _KILL_GRACE_SECONDS), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            if sig == signal.SIGKILL:
                proc.kill()
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


def _prune_empty_session_env(config_dir: str) -> None:
    """Remove empty ``session-env/<uuid>/`` dirs created by each print-mode run."""
    session_env = os.path.join(config_dir, "session-env")
    try:
        entries = os.listdir(session_env)
    except OSError:
        return
    for name in entries:
        path = os.path.join(session_env, name)
        if os.path.isdir(path):
            try:
                os.rmdir(path)
            except OSError:
                continue


def parse_stream_events(raw: str) -> list[dict[str, Any]]:
    """Parse newline-delimited JSON objects from ``--output-format stream-json``."""
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        text = line.strip()
        if not text or not text.startswith("{"):
            continue
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    if not events:
        raise FetchError("Claude CLI output contained no JSON events")
    return events


def run_usage_command(config: ClaudeProfileConfig) -> list[dict[str, Any]]:
    """Run ``claude -p /usage`` against ``config.config_dir`` (caller holds lock)."""
    os.makedirs(config.config_dir, mode=0o700, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="claude-cli-home-") as home:
            try:
                proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                    usage_command(config.binary),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=home,
                    env=cli_env(config.config_dir, home),
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError as exc:
                raise FetchError(
                    f"Claude CLI could not start ({config.binary!r}): {exc}"
                ) from exc
            try:
                out, _ = proc.communicate(timeout=config.timeout)
            except subprocess.TimeoutExpired as exc:
                _stop_group(proc)
                raise FetchError(
                    f"Claude CLI usage query timed out after {config.timeout:.0f}s"
                ) from exc
    finally:
        _prune_empty_session_env(config.config_dir)

    raw = out.decode("utf-8", "replace")
    if not raw.strip():
        raise FetchError(f"Claude CLI exited {proc.returncode} with no output")
    return parse_stream_events(raw)


def check_auth_status(config: ClaudeProfileConfig) -> bool | None:
    """Return whether ``config.config_dir`` is signed in via ``claude auth status --json``."""
    try:
        with tempfile.TemporaryDirectory(prefix="claude-cli-home-") as home:
            result = subprocess.run(  # noqa: S603 - fixed argv, no shell
                auth_status_command(config.binary),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                cwd=home,
                env=cli_env(config.config_dir, home),
                timeout=min(config.timeout, 15.0),
                close_fds=True,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return None
    logged_in = payload.get("loggedIn") if isinstance(payload, dict) else None
    return logged_in if isinstance(logged_in, bool) else None


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=None)


def _parse_reset(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _to_naive_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _parse_percent(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value:  # NaN
        return None
    return float(value)


def parse_usage(
    events: list[dict[str, Any]],
    provider: Provider = Provider.CLAUDE,
) -> Reading:
    """Build a Reading from the ``claude -p /usage`` stream-json events."""
    result_event = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if result_event is None:
        raise FetchError("Claude CLI stream contained no result event")

    if result_event.get("is_error") is True:
        text = str(result_event.get("result") or result_event.get("subtype") or "").lower()
        if any(hint in text for hint in _AUTH_HINTS):
            raise FetchAuthError("Claude CLI reports its login is no longer valid")
        raise FetchError("Claude CLI reported an error")

    turns = result_event.get("num_turns")
    if isinstance(turns, int) and not isinstance(turns, bool) and turns != 0:
        raise FetchError(
            f"Claude CLI answered /usage with {turns} model turn(s) instead "
            "of the local slash command; refusing the result"
        )

    if result_event.get("local_command") != "usage":
        raise FetchError("Claude CLI result is not a /usage answer")

    report = next(
        (e["usage_report"] for e in events if isinstance(e.get("usage_report"), dict)),
        None,
    )
    rate_limits = report.get("rate_limits") if isinstance(report, dict) else None
    limits = rate_limits.get("limits") if isinstance(rate_limits, dict) else None

    if not isinstance(limits, list):
        raise MissingRateLimitsError("Claude CLI /usage omitted rate_limits")

    session_percent: float | None = None
    session_resets_at: datetime | None = None
    weekly_percent: float | None = None
    weekly_resets_at: datetime | None = None
    scoped_limits: list[ScopedLimit] = []
    saw_known_limit = False

    for item in limits:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        percent = _parse_percent(item.get("percent"))
        resets_at = _parse_reset(item.get("resets_at"))
        if kind == "session":
            saw_known_limit = True
            session_percent = percent
            session_resets_at = resets_at
        elif kind == "weekly_all":
            saw_known_limit = True
            weekly_percent = percent
            weekly_resets_at = resets_at
        elif kind == "weekly_scoped":
            scope = item.get("scope")
            model = scope.get("model") if isinstance(scope, dict) else None
            name = model.get("display_name") if isinstance(model, dict) else None
            if isinstance(name, str) and name:
                saw_known_limit = True
                scoped_limits.append(
                    ScopedLimit(
                        name=name,
                        percent=percent,
                        resets_at=resets_at,
                        is_active=bool(item.get("is_active")),
                    )
                )

    if not saw_known_limit:
        raise FetchError("Claude CLI /usage result contained no recognised quota windows")

    return Reading(
        provider=provider,
        status=ReadingStatus.CURRENT,
        session_percent=session_percent,
        session_resets_at=session_resets_at,
        weekly_percent=weekly_percent,
        weekly_resets_at=weekly_resets_at,
        fetched_at=datetime.now(timezone.utc).replace(tzinfo=None),
        stale=False,
        scoped_limits=scoped_limits or None,
    )


def fetch_claude_profile_usage(
    config: ClaudeProfileConfig, provider: Provider = Provider.CLAUDE
) -> Reading:
    """Read one account's usage via the official ``claude`` CLI (Plan 011)."""
    with home_lock(config.config_dir):
        recover_interrupted_swap(config.config_dir)
        events = run_usage_command(config)
        dump_json("claude_raw.json", events)
        try:
            return parse_usage(events, provider=provider)
        except MissingRateLimitsError:
            logged_in = check_auth_status(config)
            if logged_in is False:
                raise FetchAuthError("Claude CLI is signed out") from None
            if logged_in is True:
                raise FetchError(
                    "Claude CLI is signed in, but /usage omitted rate_limits (transient error)"
                ) from None
            raise FetchError(
                "Claude CLI /usage omitted rate_limits and auth status could not be confirmed"
            ) from None
