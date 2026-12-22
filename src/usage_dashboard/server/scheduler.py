from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Callable

from usage_dashboard.server.claude_profile import (
    ClaudeProfileConfig,
    fetch_claude_profile_usage,
)
from usage_dashboard.server.codex_app_server import CodexAppServerClient
from usage_dashboard.server.db import Database
from usage_dashboard.server.fetch_antigravity import (
    AntigravityConfig,
    fetch_antigravity_usage,
)
from usage_dashboard.server.fetch_codex import fetch_codex_usage
from usage_dashboard.server.fetch_ollama import fetch_ollama_usage
from usage_dashboard.server.fetch_opencode import fetch_opencode_usage
from usage_dashboard.server.fetch_types import (
    FetchAuthError,
    FetchError,
    FetchRateLimitError,
)
from usage_dashboard.server.fetch_umans import fetch_umans_wallet
from usage_dashboard.server.fetch_zai import fetch_zai_usage
from usage_dashboard.shared.models import (
    THROTTLE_BOXED,
    THROTTLE_LOW_INTERACTIVITY,
    Provider,
    Reading,
    ReadingStatus,
    ScopedLimit,
    make_offline_reading,
    make_stale_reading,
)

logger = logging.getLogger(__name__)

# Never sleep less than this between loop ticks (avoid a busy-loop), and never
# sleep so long that the loop stops re-evaluating due times for new providers.
_MIN_SLEEP_SECONDS = 1.0
_MAX_SLEEP_SECONDS = 1800.0

# How long the loop may go without progress before it counts as wedged. Every
# fetch is bounded far below this, and the longest legitimate sleep is
# _MAX_SLEEP_SECONDS, so a slow or failing provider can never trip it.
_WEDGED_AFTER_SECONDS = 2 * _MAX_SLEEP_SECONDS

# Providers the dashboard cannot re-authenticate on its own. There is nothing
# to refresh when one is rejected — only a human re-login helps — so an auth
# failure parks the provider at the failure cap with an actionable detail line
# instead of retrying on the normal backoff curve. The message differs per
# provider because the causes differ: Ollama can only be a revoked API key
# (Plan 012), while OpenCode Go serves the same sign-in redirect for an expired cookie
# *and* a wrong workspace id. Codex joined this set in Plan 005 — the App
# Server owns its tokens, so the dashboard has no refresh path at all.
_REAUTH_DETAIL: dict[Provider, str] = {
    # Plan 009: the official Claude Code CLI owns each account's credential
    # and its refresh, so a rejection the CLI could not fix needs a re-login.
    Provider.CLAUDE: "login required — sign in on /login",
    Provider.CLAUDE_WORK: "login required — sign in on /login",
    Provider.OLLAMA: "API key rejected — update ollama-api-key",
    Provider.OPENCODE: "cookie expired or bad workspace — re-login",
    Provider.CODEX: "login required — run `usage-dashboard login codex`",
    # Plan 007: the official `agy` CLI owns the Google login, so (like Codex)
    # there is nothing for the dashboard to refresh.
    Provider.ANTIGRAVITY: "login required — sign in on /login",
}


@dataclass
class _ProviderSchedule:
    """Per-provider polling state, tracked independently of every other.

    ``interval`` is the gap to the *next* poll (the frequency knob the two
    ladders move); ``next_due`` is when that poll may run; ``last_success`` is
    the freshness marker (when we last got a real reading).
    """

    interval: float
    next_due: datetime
    last_success: datetime | None = None
    failures: int = 0
    # Set by a 429 only: a manual refresh may skip the ordinary wait, but
    # never the one the provider asked for.
    rate_limited_until: datetime | None = None

    @property
    def due_at(self) -> datetime:
        """When the loop may poll next. A 429's wait is kept apart from
        ``next_due`` and only ever read here, so no other outcome (a slower
        fetch finishing late, a failed write) can shorten it."""
        if self.rate_limited_until is None:
            return self.next_due
        return max(self.next_due, self.rate_limited_until)


class FetchScheduler:
    def __init__(
        self,
        db: Database,
        claude_profile: ClaudeProfileConfig | None = None,
        claude_work_profile: ClaudeProfileConfig | None = None,
        zai_key: str | None = None,
        zai_tokens_warn: int | None = None,
        zai_tokens_crit: int | None = None,
        ollama_api_key: str | None = None,
        opencode_workspace_id: str | None = None,
        opencode_cookie: str | None = None,
        codex_client: CodexAppServerClient | None = None,
        codex_factory: Callable[[], CodexAppServerClient] | None = None,
        umans_key: str | None = None,
        antigravity_config: AntigravityConfig | None = None,
        interval_seconds: int = 300,
        offline_threshold: int = 24,
        rate_limit_default_seconds: int = 300,
        idle_ladder_seconds: tuple[int, ...] | None = None,
        failure_cap_seconds: int = 3600,
        change_epsilon: float = 0.5,
        reset_epsilon_seconds: float = 90.0,
        retention_days: int = 7,
    ) -> None:
        self._db = db
        # Plan 009: the official CLI owns each Claude account's credential
        # (login, storage, refresh) under its CLAUDE_CONFIG_DIR. The scheduler
        # holds where that profile lives, never a token.
        self._claude_profile = claude_profile
        self._claude_work_profile = claude_work_profile
        self._zai_key = zai_key
        # None = use the fetcher's defaults; set only what the env overrides.
        self._zai_overrides: dict[str, int] = {
            name: value
            for name, value in (
                ("tokens_warn", zai_tokens_warn),
                ("tokens_crit", zai_tokens_crit),
            )
            if value is not None
        }
        # Plan 012: an Ollama API key for the documented /api/balance endpoint.
        self._ollama_api_key = ollama_api_key
        # OpenCode Go needs both halves; either alone can't fetch, so the
        # provider stays unconfigured (and absent from the API) unless both are
        # set — the same "never fabricate an offline tile" rule as WI-003.
        self._opencode_workspace_id = opencode_workspace_id
        self._opencode_cookie = opencode_cookie
        # Codex owns its own OAuth now (Plan 005): the dashboard holds a
        # client, not tokens, and has nothing to refresh.
        self._codex_client = codex_client
        # Rebuild hook for pause/resume around enrolment (Plan 006): a closed
        # client can never be reopened, so resuming means constructing a new
        # one exactly the way main built the original.
        self._codex_factory = codex_factory
        self._codex_paused = False
        # Serialises credential swaps and the codex pause/resume bracket; the
        # loop and fetch_now threads only ever read the swapped attributes.
        self._update_lock = threading.RLock()
        # Umans wallet (Plan 004): a key alone configures the provider.
        self._umans_key = umans_key
        # Antigravity (Plan 007): configured by the operator enabling it, not
        # by a credential — the CLI owns the login, so a missing one is an
        # actionable "sign in" tile rather than an absent provider.
        self._antigravity_config = antigravity_config
        self._offline_threshold = offline_threshold
        self._rate_limit_default_seconds = rate_limit_default_seconds
        # The idle ladder widens the poll gap when a provider's reading is not
        # changing, to cut baseline usage. It defaults to 5 -> 10 -> 15 -> 30
        # minutes derived from the configured floor (interval_seconds).
        floor = interval_seconds
        self._idle_ladder: tuple[float, ...] = (
            tuple(float(s) for s in idle_ladder_seconds)
            if idle_ladder_seconds
            else (float(floor), float(floor * 2), float(floor * 3), float(floor * 6))
        )
        self._poll_floor = self._idle_ladder[0]
        self._failure_cap = float(failure_cap_seconds)
        self._change_epsilon = change_epsilon
        self._reset_epsilon = timedelta(seconds=reset_epsilon_seconds)
        self._schedules: dict[Provider, _ProviderSchedule] = {}
        self._retention_days = retention_days
        self._last_prune: datetime | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_progress = time.monotonic()

    # -- scheduling state ---------------------------------------------------

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None)

    def _schedule(self, provider: Provider) -> _ProviderSchedule:
        """Return the provider's schedule, creating it due-now on first sight."""
        sched = self._schedules.get(provider)
        if sched is None:
            sched = _ProviderSchedule(interval=self._poll_floor, next_due=self._now())
            self._schedules[provider] = sched
        return sched

    def _is_blocked(self, provider: Provider, now: datetime) -> bool:
        """True if the provider is not yet due (read-only; no side effects)."""
        sched = self._schedules.get(provider)
        if sched is None:
            return False
        return now < sched.due_at

    def schedule_snapshot(self) -> dict[Provider, dict[str, Any]]:
        """Observability view of per-provider frequency and freshness."""
        return {
            provider: {
                "interval_seconds": sched.interval,
                "next_due": sched.next_due,
                "last_success": sched.last_success,
                "failures": sched.failures,
            }
            for provider, sched in self._schedules.items()
        }

    def _next_idle_interval(self, current: float) -> float:
        """The next rung of the idle ladder strictly above *current*."""
        for rung in self._idle_ladder:
            if rung > current:
                return rung
        return self._idle_ladder[-1]

    def _reading_changed(self, prev: Reading, new: Reading) -> bool:
        """True if *new* differs from *prev* enough to warrant fast polling.

        Drives the idle ladder: an unchanged reading lets the gap widen, a
        changed one snaps it back to the floor. Percentages compare with an
        epsilon so background jitter doesn't keep a provider pinned at 5m;
        ``detail`` is compared verbatim because quota-less providers carry
        their movement there rather than in the percent fields.

        Reset times compare with a per-field tolerance. Absolute-reset
        providers (claude/zai/codex and OpenCode's exact hydration path) use the
        tight ``reset_epsilon``:
        a provider reporting a *relative* countdown has its absolute reset
        instant recomputed from ``now`` on every poll, so it lands slightly off
        the last one even when nothing changed. Exact comparison called that
        "changed" on every poll, pinning the provider to the floor forever.

        A provider whose countdown is only known at coarse resolution
        (OpenCode's markup fallback scrapes rounded text like "Resets in 5
        hours"; Ollama did the same before Plan 012) carries that resolution
        in ``session_reset_granularity`` / ``weekly_reset_granularity`` and
        compares with a tolerance of one unit. That unit sits between the
        poll-gap drift (≤ the widest idle rung, well under an hour) and a
        real window rollover (≥ 5 h), so drift reads as "unchanged" while a
        genuine rollover still snaps back to the floor. A single global epsilon
        cannot do this: the weekly sawtooth (≤ 1 day) exceeds the session
        rollover (5 h), so any epsilon big enough to quiet one suppresses the
        other (WI-026).
        """
        if prev.status is not new.status:
            return True
        if (prev.detail or "") != (new.detail or ""):
            return True
        if prev.throttle != new.throttle:
            return True
        if prev.alert != new.alert:
            return True
        if prev.models != new.models:
            return True
        if self._scoped_limits_changed(prev.scoped_limits, new.scoped_limits):
            return True
        pairs = (
            (prev.session_percent, new.session_percent),
            (prev.weekly_percent, new.weekly_percent),
        )
        for old, cur in pairs:
            if (old is None) != (cur is None):
                return True
            if old is not None and cur is not None and abs(old - cur) >= self._change_epsilon:
                return True
        resets = (
            (prev.session_resets_at, new.session_resets_at, new.session_reset_granularity),
            (prev.weekly_resets_at, new.weekly_resets_at, new.weekly_reset_granularity),
        )
        for old_reset, cur_reset, granularity in resets:
            if (old_reset is None) != (cur_reset is None):
                return True
            if old_reset is None or cur_reset is None:
                continue
            tolerance = (
                max(self._reset_epsilon, timedelta(seconds=granularity))
                if granularity
                else self._reset_epsilon
            )
            if abs(cur_reset - old_reset) >= tolerance:
                return True
        return False

    def _scoped_limits_changed(
        self, previous: list[ScopedLimit] | None, current: list[ScopedLimit] | None
    ) -> bool:
        """Compare extra windows without treating countdown drift as usage.

        Scoped limits are absolute for Claude and exact in OpenCode's hydration
        blob, but OpenCode's markup fallback reports rounded countdown text.
        Compare the useful identity/usage fields directly and apply the same
        reset tolerance policy as the aggregate windows, using the current
        reading's server-only countdown resolution when it has one.
        """
        old_limits = previous or []
        new_limits = current or []
        if len(old_limits) != len(new_limits):
            return True
        for old, cur in zip(old_limits, new_limits):
            if old.name != cur.name or old.is_active != cur.is_active:
                return True
            if (old.percent is None) != (cur.percent is None):
                return True
            if (
                old.percent is not None
                and cur.percent is not None
                and abs(cur.percent - old.percent) >= self._change_epsilon
            ):
                return True
            if (old.resets_at is None) != (cur.resets_at is None):
                return True
            if old.resets_at is None or cur.resets_at is None:
                continue
            tolerance = (
                max(
                    self._reset_epsilon,
                    timedelta(seconds=cur.reset_granularity),
                )
                if cur.reset_granularity
                else self._reset_epsilon
            )
            if abs(cur.resets_at - old.resets_at) >= tolerance:
                return True
        return False

    def _schedule_after_success(
        self, provider: Provider, previous: Reading | None, reading: Reading
    ) -> None:
        sched = self._schedule(provider)
        recovered = previous is None or previous.stale
        if reading.throttle in (THROTTLE_BOXED, THROTTLE_LOW_INTERACTIVITY):
            # While the account is in the penalty box (or low-interactivity
            # mode) the reading can be unchanged poll-to-poll (the reset time
            # is fixed and an idle account moves no counters), which would let
            # the idle ladder widen the gap to ~30m. Pin to the floor instead
            # so the state clearing is caught on the next scan and the normal
            # display returns promptly.
            new_interval = self._poll_floor
            reason = reading.throttle
        elif recovered or self._reading_changed(previous, reading):  # type: ignore[arg-type]
            new_interval = self._poll_floor
            reason = "recovered" if recovered else "changed"
        else:
            new_interval = self._next_idle_interval(sched.interval)
            reason = "idle"
        if new_interval != sched.interval:
            logger.info(
                "%s poll interval -> %.0fs (%s)", provider.value, new_interval, reason
            )
        sched.interval = new_interval
        sched.failures = 0
        sched.last_success = reading.fetched_at
        sched.next_due = self._now() + timedelta(seconds=new_interval)

    # -- fetch tasks --------------------------------------------------------

    def configured_providers(self) -> list[Provider]:
        """Providers that actually have credentials, in ``Provider`` order.

        This is the set the API should report on: a provider absent here was
        never configured (no credential), which is different from a configured
        provider that is currently failing/offline. Derived from
        ``_get_fetch_tasks`` so the two can never drift (WI-003). The one
        addition is Codex while a login has it paused: it has no client to
        poll, but it is still a configured account.
        """
        with self._update_lock:
            configured = {provider for provider, _ in self._get_fetch_tasks()}
            if self._codex_paused and self._codex_factory is not None:
                configured.add(Provider.CODEX)
        return [provider for provider in Provider if provider in configured]

    def _get_fetch_tasks(self) -> list[tuple[Provider, Callable[[], Reading]]]:
        tasks: list[tuple[Provider, Callable[[], Reading]]] = []
        if self._claude_profile is not None:
            tasks.append(
                (
                    Provider.CLAUDE,
                    partial(fetch_claude_profile_usage, self._claude_profile, Provider.CLAUDE),
                )
            )
        if self._claude_work_profile is not None:
            tasks.append(
                (
                    Provider.CLAUDE_WORK,
                    partial(
                        fetch_claude_profile_usage,
                        self._claude_work_profile,
                        Provider.CLAUDE_WORK,
                    ),
                )
            )
        if self._zai_key is not None:
            tasks.append(
                (Provider.ZAI, partial(fetch_zai_usage, self._zai_key, **self._zai_overrides))
            )
        if self._ollama_api_key is not None:
            tasks.append(
                (Provider.OLLAMA, partial(fetch_ollama_usage, self._ollama_api_key))
            )
        if self._codex_client is not None:
            # Configured because the operator enabled app-server mode. A
            # missing or expired login yields an actionable auth failure, not
            # a silently vanishing tile.
            tasks.append(
                (Provider.CODEX, partial(fetch_codex_usage, self._codex_client))
            )
        # Keep these blocks in ``Provider`` enum order:
        # ``configured_providers`` promises that order, and it is derived from
        # this list. UMANS is the last enum member, so its block is last.
        if self._opencode_workspace_id and self._opencode_cookie:
            tasks.append(
                (
                    Provider.OPENCODE,
                    partial(
                        fetch_opencode_usage,
                        self._opencode_workspace_id,
                        self._opencode_cookie,
                    ),
                )
            )
        if self._antigravity_config is not None:
            tasks.append(
                (
                    Provider.ANTIGRAVITY,
                    partial(fetch_antigravity_usage, self._antigravity_config),
                )
            )
        if self._umans_key is not None:
            tasks.append(
                (Provider.UMANS, partial(fetch_umans_wallet, self._umans_key))
            )
        return tasks

    def update_credentials(self, **credentials: object) -> None:
        """Swap credential attributes mid-run (Plan 006).

        Enrolment writes a fresh credential into the token store; the login
        pane calls this so the running scheduler adopts it without a rollout.
        Fetch tasks are rebuilt from these attributes on every cycle, so the
        swap takes effect on the next poll; a fetch already in flight keeps
        the credential it captured and simply reports what it saw. Only
        credential attributes may pass through — anything else is a wiring
        bug and fails loudly.
        """
        allowed = {
            "claude_profile",
            "claude_work_profile",
            "ollama_api_key",
            "opencode_workspace_id",
            "opencode_cookie",
        }
        unknown = set(credentials) - allowed
        if unknown:
            raise ValueError(f"not a credential attribute: {sorted(unknown)}")
        with self._update_lock:
            for name, value in credentials.items():
                setattr(self, f"_{name}", value)

    def pause_codex(self) -> bool:
        """Stop using the App Server child so enrolment can own CODEX_HOME.

        Plan 006 replaces the runbook's CODEX_MODE=disabled + two rollouts:
        closing the client releases the child (blocking until any in-flight
        fetch completes — the client's own lock guarantees that), and
        ``_get_fetch_tasks`` drops the tile until :meth:`resume_codex`.
        Returns whether a client was actually closed.
        """
        with self._update_lock:
            client, self._codex_client = self._codex_client, None
            self._codex_paused = True
        if client is not None:
            client.close()
        return client is not None

    def resume_codex(self) -> bool:
        """Rebuild the App Server client after enrolment finished with
        CODEX_HOME. Returns False when there is nothing to resume (no factory
        wired, or not paused) — the caller reports that the tile stays down
        until the next rollout instead of silently believing it recovered.
        """
        factory = self._codex_factory
        with self._update_lock:
            if factory is None or not self._codex_paused:
                return False
            self._codex_client = factory()
            self._codex_paused = False
        return True

    def fetch_now(self) -> None:
        """Force an immediate fetch for every configured provider (WI-012).

        Used by the client-triggered ``POST /refresh`` endpoint: bypasses each
        provider's per-provider due time and runs the normal fetch path. Each
        ``_fetch_one`` re-schedules its provider (``next_due`` = now + interval
        on success, backoff on failure), so the scheduler loop simply picks up
        the new schedule state on its next tick — no need to wake the loop
        thread. Thread-safe: DB writes are serialized under the Database lock,
        and this is typically called from the API thread while the loop may be
        running concurrently.

        A provider inside a 429's wait is skipped: asking again early is what
        the provider just told us not to do.
        """
        for provider, fetch_fn in self._get_fetch_tasks():
            sched = self._schedules.get(provider)
            until = sched.rate_limited_until if sched is not None else None
            if until is not None and self._now() < until:
                logger.info("Refresh skipped %s: rate-limited until %s", provider.value, until)
                continue
            self._fetch_one(provider, fetch_fn)

    def _fetch_one(
        self,
        provider: Provider,
        fetch_fn: Callable[[], Reading],
    ) -> None:
        """Fetch and record one provider; nothing escapes to the loop.

        Recording a failure writes to the database, so a database that cannot
        be written (a full volume) raises from the failure path itself. Back
        off in memory and try again later.
        """

        def noting_rate_limit() -> Reading:
            # Kept in memory before anything is written, so a refresh and the
            # loop both honour the wait even if recording it is slow or fails.
            try:
                return fetch_fn()
            except FetchRateLimitError as exc:
                sched = self._schedule(provider)
                until = self._now() + timedelta(
                    seconds=exc.retry_after_seconds or self._rate_limit_default_seconds
                )
                # Two overlapping fetches can both be refused: keep the longer.
                with self._update_lock:
                    sched.rate_limited_until = max(sched.rate_limited_until or until, until)
                raise

        try:
            self._fetch_and_record(provider, noting_rate_limit)
        except Exception as exc:
            sched = self._schedule(provider)
            sched.failures += 1
            sched.interval = self._failure_backoff(provider, sched.failures, exc)
            sched.next_due = self._now() + timedelta(seconds=sched.interval)
            logger.exception(
                "Could not record the %s fetch; retrying in %.0fs",
                provider.value,
                sched.interval,
            )

    def _fetch_and_record(
        self,
        provider: Provider,
        fetch_fn: Callable[[], Reading],
    ) -> None:
        previous = self._db.get_latest_readings().get(provider)
        try:
            reading = fetch_fn()
            self._db.store_reading(reading)
            self._db.reset_failures(provider)
            self._schedule_after_success(provider, previous, reading)
        except FetchError as exc:
            if provider in _REAUTH_DETAIL and isinstance(exc, FetchAuthError):
                self._record_auth_failure(provider, exc)
                return
            self._record_failure(provider, exc)
        except Exception as exc:
            # A non-FetchError (e.g. AttributeError parsing an unexpected API
            # payload) must be contained; if it escapes, _run_loop's thread
            # dies and every provider stops fetching for the life of the pod.
            self._record_failure(provider, exc)

    def _failure_backoff(self, provider: Provider, failures: int, exc: Exception) -> float:
        """Seconds to wait before the next attempt after *failures* in a row.

        Any failure backs off exponentially (floor, 2x, 4x, ...) capped at
        ``failure_cap``; a 429 additionally respects the server's Retry-After
        (authoritative, allowed to exceed the cap) or the rate-limit default.
        """
        backoff: float = min(self._poll_floor * float(2 ** (failures - 1)), self._failure_cap)
        if isinstance(exc, FetchRateLimitError):
            if exc.retry_after_seconds:
                backoff = max(backoff, float(exc.retry_after_seconds))
            else:
                backoff = max(backoff, float(self._rate_limit_default_seconds))
        return backoff

    def _record_failure(self, provider: Provider, exc: Exception) -> None:
        existing = self._db.get_latest_readings().get(provider)
        failures = self._db.increment_failures(provider)
        now = self._now()

        backoff = self._failure_backoff(provider, failures, exc)
        sched = self._schedule(provider)
        sched.failures = failures
        sched.interval = backoff
        sched.next_due = now + timedelta(seconds=backoff)

        if failures >= self._offline_threshold:
            self._db.store_reading(
                make_offline_reading(provider, now),
            )
        elif existing is not None:
            stale = make_stale_reading(existing)
            if existing.status is ReadingStatus.OFFLINE and existing.detail:
                stale = replace(stale, detail=None)
            self._db.store_reading(
                stale,
            )
        else:
            self._db.store_reading(
                make_offline_reading(provider, now),
            )
        logger.warning(
            "Fetch failed for %s (failure #%d, backing off %.0fs): %s",
            provider.value,
            failures,
            backoff,
            exc,
        )

    def _record_auth_failure(self, provider: Provider, exc: FetchError) -> None:
        failures = self._db.increment_failures(provider)
        now = self._now()
        backoff = self._failure_cap
        sched = self._schedule(provider)
        sched.failures = failures
        sched.interval = backoff
        sched.next_due = now + timedelta(seconds=backoff)
        self._db.store_reading(
            replace(
                make_offline_reading(provider, now),
                detail=_REAUTH_DETAIL.get(provider, "credential rejected — re-login"),
            ),
        )
        logger.warning(
            "Auth failed for %s (failure #%d, backing off %.0fs): %s",
            provider.value,
            failures,
            backoff,
            exc,
        )

    # -- loop ---------------------------------------------------------------

    def _seconds_until_next_due(
        self, tasks: list[tuple[Provider, Callable[[], Reading]]]
    ) -> float:
        if not tasks:
            return min(self._poll_floor, _MAX_SLEEP_SECONDS)
        now = self._now()
        earliest = min(self._schedule(provider).due_at for provider, _ in tasks)
        secs = (earliest - now).total_seconds()
        return max(_MIN_SLEEP_SECONDS, min(secs, _MAX_SLEEP_SECONDS))

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._last_progress = time.monotonic()
            tasks = self._get_fetch_tasks()
            now = self._now()
            for provider, fetch_fn in tasks:
                if self._stop_event.is_set():
                    return
                if now >= self._schedule(provider).due_at:
                    self._fetch_one(provider, fetch_fn)
                    self._last_progress = time.monotonic()
            self._maybe_prune(now)
            self._stop_event.wait(timeout=self._seconds_until_next_due(tasks))

    def _maybe_prune(self, now: datetime) -> None:
        if self._last_prune is None or (now - self._last_prune).total_seconds() >= 3600:
            # Contain prune failures exactly like _fetch_one contains fetch
            # failures: an exception escaping _run_loop kills the scheduler
            # thread and stops every provider for the life of the pod.
            try:
                self._db.prune_old_readings(self._retention_days)
            except Exception:
                logger.exception(
                    "Pruning old readings failed; will retry on the next prune window"
                )
            self._last_prune = now

    def is_healthy(self) -> bool:
        """False once a started loop has died or stopped making progress.

        Backs the liveness probe, so it must stay true while providers fail:
        only a loop that a restart would fix counts. A scheduler that was
        never started (or was stopped on purpose) is healthy.
        """
        thread = self._thread
        if thread is None:
            return True
        return (
            thread.is_alive()
            and time.monotonic() - self._last_progress < _WEDGED_AFTER_SECONDS
        )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._last_progress = time.monotonic()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        # Release any App Server child the client is holding. Harmless under
        # the default one-shot policy (nothing is retained); required if the
        # client is ever switched to a long-lived process.
        if self._codex_client is not None:
            self._codex_client.close()
