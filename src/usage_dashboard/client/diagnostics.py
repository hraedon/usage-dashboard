"""Unit diagnostics for the touch GUI's status overlay.

Gathers the few things you actually want when standing in front of a wall-mounted
panel and wondering why it's stale: how to *reach* this unit (hostname + IPs),
which server it points at, what code it's running, and whether the auto-updater
is healthy. The gathering touches the environment (sockets, files, a `git`
call); the parsing and formatting are pure so they're unit-tested without it.

Update health comes from two tiny files the updater (`deploy/pi/update.sh`)
writes on every run — there's no daemon to query, so the updater leaves a
breadcrumb and we read it:

* ``update-last-check``  — ``<iso8601> <result> <short-commit>`` every run
  (``result`` ∈ up-to-date / updated / pip-failed / import-failed / bad-ref /
  no-checkout / reset-failed / fetch-failed)
* ``update-last-change`` — ``<iso8601> <old-short> <new-short>`` only when the
  code actually moved.

Both live under the same state dir as the persisted brightness level.
"""
from __future__ import annotations

import logging
import os
import socket
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from usage_dashboard.client import readings_cache as cache

# The row appears exactly when the panel is correcting its countdowns.
from usage_dashboard.client.cache_view import CLOCK_CORRECTION_MIN_SECONDS

logger = logging.getLogger(__name__)

# A worker that has not published a status since its own promised next poll
# (plus this grace) is not running — crashed, or never started after an edit.
_WORKER_OVERDUE = timedelta(minutes=5)
_MB = 1_000_000

_RESULT_LABELS = {
    "up-to-date": "ok",
    "updated": "updated",
    "pip-failed": "pip failed",
    "import-failed": "import failed",
    # The tracked ref no longer resolves on origin (WI-031). Distinct from a
    # merely old timestamp: the unit is not going to update again on its own,
    # so it must read as a failure here rather than as quiet staleness.
    "bad-ref": "ref gone — stalled",
    # Same class, caught earlier in the run: the checkout is missing/corrupt,
    # or git could not move it. Either way the unit cannot update on its own.
    "no-checkout": "checkout gone — stalled",
    "reset-failed": "git reset failed — stalled",
    # The remote could not be fetched or queried. Unlike bad-ref, this may clear
    # on the next timer tick when connectivity returns.
    "fetch-failed": "git fetch failed — offline",
}
_FAILED_RESULTS = frozenset(
    {
        "pip-failed",
        "import-failed",
        "bad-ref",
        "no-checkout",
        "reset-failed",
        "fetch-failed",
    }
)
# Only these failures happen after the updater has reset the checkout back to
# the previously running revision. Git/ref/setup failures leave the current
# checkout in place; they are warnings, not rollback reports.
_ROLLED_BACK_RESULTS = frozenset({"pip-failed", "import-failed"})


@dataclass(frozen=True)
class UpdateCheck:
    when: datetime | None
    result: str
    commit: str


@dataclass(frozen=True)
class UpdateChange:
    when: datetime | None
    old: str
    new: str


@dataclass(frozen=True)
class Diagnostics:
    hostname: str
    addresses: list[str]
    server_host: str
    running_commit: str
    check: UpdateCheck | None
    change: UpdateChange | None
    # The cellular readings worker's last published status (Plan 010), or None
    # where the worker is not installed.
    cellular: "cache.WorkerStatus | None" = None
    # How far the server's clock is ahead of this unit's (seconds; negative
    # when the unit runs ahead), where the readings worker has published a
    # reference this boot; None otherwise.
    clock_skew: float | None = None


@dataclass(frozen=True)
class DiagLine:
    label: str
    value: str
    warn: bool = False


def default_state_dir() -> Path | None:
    """The shared per-unit state dir (``$XDG_STATE_HOME`` or ``~/.local/state``),
    or None if even the home dir can't be resolved. The updater writes its
    status files here and the GUI reads them, so the two must agree — keep this
    in lockstep with the ``${XDG_STATE_HOME:-$HOME/.local/state}`` in
    ``deploy/pi/update.sh``."""
    base = os.environ.get("XDG_STATE_HOME")
    try:
        root = Path(base) if base else Path.home() / ".local" / "state"
    except (RuntimeError, OSError):
        return None
    return root / "usage-dashboard"


# -- parsing (pure) ---------------------------------------------------------


def _parse_dt(token: str) -> datetime | None:
    try:
        return datetime.fromisoformat(token.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_check(path: Path) -> UpdateCheck | None:
    """Parse ``update-last-check``; None if absent/empty/unreadable."""
    try:
        raw = path.read_text().strip()
    except OSError:
        return None
    if not raw:
        return None
    parts = raw.split()
    return UpdateCheck(
        when=_parse_dt(parts[0]) if parts else None,
        result=parts[1] if len(parts) > 1 else "unknown",
        commit=parts[2] if len(parts) > 2 else "",
    )


def parse_change(path: Path) -> UpdateChange | None:
    """Parse ``update-last-change``; None if absent/empty/unreadable."""
    try:
        raw = path.read_text().strip()
    except OSError:
        return None
    if not raw:
        return None
    parts = raw.split()
    return UpdateChange(
        when=_parse_dt(parts[0]) if parts else None,
        old=parts[1] if len(parts) > 1 else "",
        new=parts[2] if len(parts) > 2 else "",
    )


def format_ago(when: datetime | None, now: datetime) -> str:
    """A compact 'how long ago': just now / Nm / Nh / Nd ago."""
    if when is None:
        return "never"
    delta = (now - when).total_seconds()
    if delta < 60:
        return "just now"
    minutes = int(delta // 60)
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def diagnostic_lines(diag: Diagnostics, now: datetime) -> list[DiagLine]:
    """Label/value rows for the overlay's left column.

    Any known updater failure is flagged, but only install/import failures that
    actually ran the rollback path are marked ``(rolled back)``. Ref, checkout,
    reset, and transport failures leave the current checkout in place and are
    therefore marked ``(current)``.
    """
    lines = [DiagLine("Host", diag.hostname or "—")]
    if diag.addresses:
        lines.append(DiagLine("IP", diag.addresses[0]))
        lines.extend(DiagLine("", ip) for ip in diag.addresses[1:])
    else:
        lines.append(DiagLine("IP", "—"))
    if diag.server_host:
        lines.append(DiagLine("Server", diag.server_host))

    if diag.check is not None:
        failed = diag.check.result in _FAILED_RESULTS
        rolled_back = diag.check.result in _ROLLED_BACK_RESULTS
        state = "(rolled back)" if rolled_back else "(current)"
        lines.append(
            DiagLine("Commit", f"{diag.running_commit or '—'} {state}".strip())
        )
        label = _RESULT_LABELS.get(diag.check.result, diag.check.result)
        lines.append(
            DiagLine("Update", f"{label} · {format_ago(diag.check.when, now)}",
                     warn=failed)
        )
    else:
        lines.append(DiagLine("Commit", diag.running_commit or "—"))
        lines.append(DiagLine("Update", "no record", warn=True))

    if diag.change is not None and diag.change.when is not None:
        lines.append(DiagLine("Changed", format_ago(diag.change.when, now)))
    lines.extend(clock_lines(diag.clock_skew))
    lines.extend(cellular_lines(diag.cellular, now))
    return lines


def clock_lines(skew: float | None) -> list[DiagLine]:
    """A "Clock" row when this unit's clock is off from the server's by enough
    that the panel corrects for it — the usual state of a Pi on cellular, which
    has no real-time clock and no time sync until Wi-Fi returns."""
    if skew is None or abs(skew) < CLOCK_CORRECTION_MIN_SECONDS:
        return []
    direction = "behind" if skew > 0 else "ahead"
    return [DiagLine("Clock", f"{_span(abs(skew))} {direction} · corrected", warn=True)]


def _span(seconds: float) -> str:
    total = int(seconds)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


_CELLULAR_STATE_LABELS = {
    cache.STATE_IDLE: "normal route",
    cache.STATE_FALLBACK: "cellular",
    cache.STATE_BUDGET: "budget used",
    cache.STATE_CLOCK: "clock not set",
}


def cellular_lines(status: "cache.WorkerStatus | None", now: datetime) -> list[DiagLine]:
    """The overlay's cellular rows (Plan 010).

    Nothing is shown while everything is ordinary — the normal route is in use
    and little of the budget is spent — because the overlay has room for only
    a handful of rows and "Cellular: normal route" is not worth one. Once the
    unit is on cellular, over its budget, carrying an error, or has used most
    of a month's data, the two rows that explain it appear.

    ``now`` may be naive or aware UTC; status timestamps are naive UTC.
    """
    if status is None:
        return []
    reference = now.replace(tzinfo=None) if now.tzinfo is not None else now
    budget_mb = status.budget_bytes / _MB
    used_mb = status.bytes_used / _MB
    # The worker states when it will next poll, and withdraws that when it
    # stops. No next poll means it is not running: it stopped cleanly, or has
    # not completed a first cycle.
    stopped = status.next_poll_at is None
    ordinary = (
        not stopped
        and status.state == cache.STATE_IDLE
        and not status.cellular_error
        and not status.normal_error
        and used_mb < 0.9 * budget_mb
    )
    if ordinary:
        return []

    overdue = (
        status.next_poll_at is not None
        and reference > status.next_poll_at + _WORKER_OVERDUE
    )
    if stopped:
        text = "worker stopped"
    else:
        text = _CELLULAR_STATE_LABELS.get(status.state, status.state)
    if status.state == cache.STATE_FALLBACK:
        if status.last_source == cache.SOURCE_CELLULAR and status.last_ok_at is not None:
            text += f" · {format_ago(status.last_ok_at, reference)}"
        elif status.last_ok_at is None:
            # Nothing has ever been read on this unit: there is no preserved
            # payload to fall back on, which is worth saying outright.
            text += " · no reading yet"
    problem = status.cellular_error or status.normal_error
    if problem:
        text += f" ({problem})"
    if overdue:
        text += " · worker stalled"
    warn = (
        stopped
        or overdue
        or status.state in (cache.STATE_BUDGET, cache.STATE_CLOCK)
        or bool(problem)
    )
    lines = [DiagLine("Cellular", text, warn=warn)]
    if status.bytes_used > 0:
        near_limit = used_mb >= 0.9 * budget_mb
        lines.append(DiagLine("Data", f"{used_mb:.1f} of {budget_mb:.0f} MB", warn=near_limit))
    return lines


# -- gathering (touches the environment) ------------------------------------


def _url_host(server_url: str) -> str:
    try:
        return urlsplit(server_url).hostname or ""
    except ValueError:
        return ""


def _primary_ip() -> str | None:
    """The source IP the kernel would use to reach the internet, via a UDP
    *connect* (sets a default peer; sends nothing) so there's no DNS lookup and
    no traffic — fast and safe to call on the render thread."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]  # type: ignore[no-any-return]
    except OSError:
        return None
    finally:
        sock.close()


def _is_loopback_or_linklocal(ip: str) -> bool:
    return ip.startswith("127.") or ip == "::1" or ip.lower().startswith("fe80")


def local_addresses() -> list[str]:
    """This unit's reachable IPs, primary first, loopback/link-local dropped."""
    addrs: list[str] = []
    primary = _primary_ip()
    if primary:
        addrs.append(primary)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ip = str(info[4][0])
            if ip not in addrs and not _is_loopback_or_linklocal(ip):
                addrs.append(ip)
    except OSError:
        pass
    return addrs


def _git_commit() -> str:
    """Short SHA of the running checkout (editable install lives in the repo),
    or '' off a git tree / on failure."""
    try:
        repo = Path(__file__).resolve().parents[3]
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def gather(
    state_dir: Path | None,
    server_url: str = "",
    cellular_dir: Path | None = None,
    clock_skew: float | None = None,
) -> Diagnostics:
    """Snapshot the unit's diagnostics. Cheap enough to call when the overlay
    opens; every piece degrades to a blank/`—` rather than raising. Time-relative
    formatting (e.g. 'updated 4m ago') is applied later by :func:`diagnostic_lines`
    against the draw-time clock, so the snapshot itself carries raw timestamps.

    *cellular_dir* is the readings worker's state dir; pass it only where the
    unit has the worker, so the overlay gains the cellular rows."""
    check = parse_check(state_dir / "update-last-check") if state_dir else None
    change = parse_change(state_dir / "update-last-change") if state_dir else None
    running = check.commit if (check and check.commit) else _git_commit()
    return Diagnostics(
        hostname=socket.gethostname(),
        addresses=local_addresses(),
        server_host=_url_host(server_url),
        running_commit=running,
        check=check,
        change=change,
        cellular=cache.read_status(cellular_dir) if cellular_dir else None,
        clock_skew=clock_skew,
    )
