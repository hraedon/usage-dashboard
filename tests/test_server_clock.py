"""Countdowns on a unit whose own clock is wrong (WI-043).

A Pi has no real-time clock, and on cellular it never synchronises time, so
its wall clock can sit hours off real time for as long as Wi-Fi is down. Every
countdown — ``resets_at - now`` — was then off by the same amount (a session
reset 1h 49m away read as ~20h). The readings worker now anchors the server's
``Date`` header to the shared monotonic clock and the panel projects it
forward. These tests pin each link of that chain.
"""
from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from usage_dashboard.client import cellular_worker as cw
from usage_dashboard.client import diagnostics as diag
from usage_dashboard.client import layout
from usage_dashboard.client import readings_cache as cache
from usage_dashboard.client.cache_view import CLOCK_CORRECTION_MIN_SECONDS, CacheView
from usage_dashboard.shared.models import Provider, Reading, ReadingStatus

BOOT = "4a1c0f3e-1111-2222-3333-444455556666"
SERVER_NOW = 1_800_000_000.0   # what the server says it is
BEHIND = 18 * 3600.0           # how far the unit's wall clock lags


# -- the Date header ----------------------------------------------------------------


class TestServerDate:
    def test_an_http_date_is_read_and_centred_in_its_second(self) -> None:
        assert cw.server_date("Wed, 25 Nov 2026 17:51:16 GMT") == pytest.approx(
            datetime(2026, 11, 25, 17, 51, 16, tzinfo=timezone.utc).timestamp() + 0.5
        )

    @pytest.mark.parametrize("header", [None, "", "yesterday", "Wed, 99 Nov 2026 99:99:99 GMT"])
    def test_anything_else_is_no_date(self, header: str | None) -> None:
        assert cw.server_date(header) is None

    def test_a_date_without_a_zone_is_not_trusted(self) -> None:
        # RFC 9110 dates are always GMT; "-0000" parses as naive (zone unknown).
        assert cw.server_date("Wed, 25 Nov 2026 17:51:16 -0000") is None


def _cfg(tmp_path: Path) -> cw.WorkerConfig:
    return cw.WorkerConfig(
        host="dash.example", port=443, path=cw.READINGS_PATH, display_key="k",
        destinations=("192.0.2.10",), dest_port=443, interface="cell0",
        helper="/nonexistent", state_dir=tmp_path, request_dir=tmp_path / "request",
        probe_interval=120.0, retry_delay=20.0, poll_interval=600.0, min_interval=60.0,
        backoff_max=3600.0, awake_timeout=150.0, connect_timeout=8.0, read_timeout=15.0,
        resolve_timeout=5.0, budget_bytes=50_000_000,
    )


class TestRequestCarriesTheDate:
    DATE = "Wed, 25 Nov 2026 17:51:16 GMT"

    def _outcome(self, tmp_path: Path, status: int, body: Any) -> cw.FetchOutcome:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json=body, headers={"Date": self.DATE})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        return cw._request(client, _cfg(tmp_path), "192.0.2.10")

    def test_on_success(self, tmp_path: Path) -> None:
        outcome = self._outcome(tmp_path, 200, [{"provider": "claude"}])
        assert outcome.ok and outcome.server_date == cw.server_date(self.DATE)

    def test_on_a_refusal_too(self, tmp_path: Path) -> None:
        # Any answer from the server tells the time, even a 401.
        outcome = self._outcome(tmp_path, 401, {"detail": "no"})
        assert outcome.status == 401 and outcome.server_date == cw.server_date(self.DATE)

    def test_on_a_bad_payload_too(self, tmp_path: Path) -> None:
        outcome = self._outcome(tmp_path, 200, {"not": "a list"})
        assert outcome.reason == "payload" and outcome.server_date is not None


# -- the worker publishes the anchor ---------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.wall = SERVER_NOW - BEHIND
        self.mono = 5_000.0

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


class _Fetch:
    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.normal: cw.FetchOutcome = cw.FetchOutcome(cw.TRANSPORT, reason="timeout")
        self.cellular_ok = True

    def normal_candidates(self) -> list[str]:
        return ["198.51.100.7"]

    def read(self, ip: str, *, cellular: bool) -> cw.FetchOutcome:
        if not cellular:
            return self.normal
        # The server's time at the moment it answers.
        server = self.clock.mono - 5_000.0 + SERVER_NOW
        return cw.FetchOutcome(cw.OK, payload=[], status=200, server_date=server)


class _Signals:
    def awake(self) -> bool:
        return True

    def take_refresh(self) -> float | None:
        return None

    def iface_bytes(self) -> tuple[int, int] | None:
        return None

    def unsynced_clock(self) -> bool:
        return False


def _worker(tmp_path: Path, clock: _Clock, boot: str = BOOT, link_delay: float = 0.0):
    fetch = _Fetch(clock)

    def link(verb: str) -> cw.LinkResult:
        # Withdrawing the route takes time; the anchor must not include it.
        if verb == "unroute":
            clock.advance(link_delay)
        return cw.LinkResult(True)

    worker = cw.ReadingsWorker(
        _cfg(tmp_path), fetch=fetch, link=link, signals=_Signals(), state_dir=tmp_path,
        now=lambda: clock.wall, monotonic=lambda: clock.mono, sleep=lambda s: False,
        clock_monotonic=lambda: clock.mono, boot_id=lambda: boot,
    )
    return worker, fetch


def _into_fallback(worker: cw.ReadingsWorker, clock: _Clock) -> None:
    for _ in range(cw.FAILURES_TO_FALL_BACK):
        clock.advance(worker.cycle())


class TestWorkerAnchor:
    def test_a_cellular_read_publishes_the_server_clock(self, tmp_path: Path) -> None:
        clock = _Clock()
        worker, _ = _worker(tmp_path, clock, link_delay=7.0)
        _into_fallback(worker, clock)
        ref = cache.read_clock(tmp_path)
        assert ref is not None and ref.boot_id == BOOT
        # Projected to "now" it agrees with the server, despite the 7 s spent
        # withdrawing the route after the read and the unit's lagging clock.
        assert ref.server_now(clock.mono, BOOT) == pytest.approx(clock.mono - 5_000 + SERVER_NOW)

    def test_a_reference_that_still_predicts_is_not_rewritten(self, tmp_path: Path) -> None:
        clock = _Clock()
        worker, _ = _worker(tmp_path, clock)
        _into_fallback(worker, clock)
        path = tmp_path / cache.CLOCK_FILE
        first = path.read_text()
        os.utime(path, (1, 1))
        clock.advance(worker.cycle())
        assert path.read_text() == first and path.stat().st_mtime == 1

    def test_a_drifted_reference_is_replaced(self, tmp_path: Path) -> None:
        clock = _Clock()
        worker, _ = _worker(tmp_path, clock)
        _into_fallback(worker, clock)
        # The server's answer moves 30 s relative to monotonic (e.g. it was
        # wrong before); the published reference must follow it.
        worker._note_clock(clock.mono - 5_000 + SERVER_NOW + 30)
        ref = cache.read_clock(tmp_path)
        assert ref is not None
        expected = clock.mono - 5_000 + SERVER_NOW + 30
        assert ref.server_now(clock.mono, BOOT) == pytest.approx(expected)

    def test_no_boot_id_means_no_reference(self, tmp_path: Path) -> None:
        clock = _Clock()
        worker, _ = _worker(tmp_path, clock, boot="")
        _into_fallback(worker, clock)
        assert not (tmp_path / cache.CLOCK_FILE).exists()

    def test_no_date_means_no_reference(self, tmp_path: Path) -> None:
        clock = _Clock()
        worker, fetch = _worker(tmp_path, clock)
        fetch.normal = cw.FetchOutcome(cw.OK, payload=[], status=200)
        clock.advance(worker.cycle())
        assert not (tmp_path / cache.CLOCK_FILE).exists()

    def test_the_normal_route_publishes_too(self, tmp_path: Path) -> None:
        clock = _Clock()
        worker, fetch = _worker(tmp_path, clock)
        fetch.normal = cw.FetchOutcome(cw.HTTP, status=503, server_date=SERVER_NOW)
        worker.cycle()
        assert cache.read_clock(tmp_path) is not None


# -- the file ----------------------------------------------------------------------------


class TestClockRef:
    REF = cache.ClockRef(server_time=SERVER_NOW, monotonic=100.0, boot_id=BOOT)

    def test_projects_forward_on_the_same_boot(self) -> None:
        assert self.REF.server_now(160.0, BOOT) == SERVER_NOW + 60

    @pytest.mark.parametrize("mono,boot", [(160.0, "other-boot"), (160.0, ""), (99.0, BOOT)])
    def test_another_boot_or_an_earlier_instant_is_unusable(self, mono: float, boot: str) -> None:
        assert self.REF.server_now(mono, boot) is None

    def test_round_trip(self, tmp_path: Path) -> None:
        cache.write_clock(self.REF, tmp_path)
        assert cache.read_clock(tmp_path) == self.REF

    @pytest.mark.parametrize("text", [
        "not json",
        '{"schema": "something-else", "server_time": 1, "monotonic": 1, "boot_id": "b"}',
        '{"schema": "usage-dashboard-server-clock-v1", "server_time": "x", "monotonic": 1, '
        '"boot_id": "b"}',
        '{"schema": "usage-dashboard-server-clock-v1", "server_time": 1, "monotonic": 1, '
        '"boot_id": 5}',
        '{"schema": "usage-dashboard-server-clock-v1", "server_time": NaN, "monotonic": 1, '
        '"boot_id": "b"}',
    ])
    def test_a_bad_file_is_ignored(self, tmp_path: Path, text: str) -> None:
        (tmp_path / cache.CLOCK_FILE).write_text(text)
        assert cache.read_clock(tmp_path) is None


# -- the panel -------------------------------------------------------------------------


def _view(tmp_path: Path, wall: float, mono: float, boot: str = BOOT) -> CacheView:
    return CacheView(tmp_path, now=lambda: wall, clock_monotonic=lambda: mono, boot_id=boot)


class TestCorrection:
    def _publish(self, tmp_path: Path) -> None:
        cache.write_clock(cache.ClockRef(SERVER_NOW, 1_000.0, BOOT), tmp_path)

    def test_a_lagging_clock_is_corrected_by_the_lag(self, tmp_path: Path) -> None:
        self._publish(tmp_path)
        view = _view(tmp_path, wall=SERVER_NOW + 600 - BEHIND, mono=1_600.0)
        assert view.clock_skew() == pytest.approx(BEHIND)
        assert view.clock_correction() == pytest.approx(BEHIND)

    def test_a_clock_running_ahead_is_corrected_too(self, tmp_path: Path) -> None:
        self._publish(tmp_path)
        view = _view(tmp_path, wall=SERVER_NOW + 3600, mono=1_000.0)
        assert view.clock_correction() == pytest.approx(-3600)

    def test_a_small_difference_leaves_the_clock_alone(self, tmp_path: Path) -> None:
        self._publish(tmp_path)
        view = _view(tmp_path, wall=SERVER_NOW + CLOCK_CORRECTION_MIN_SECONDS - 1, mono=1_000.0)
        assert view.clock_correction() == 0.0

    def test_a_reference_from_another_boot_is_ignored(self, tmp_path: Path) -> None:
        self._publish(tmp_path)
        view = _view(tmp_path, wall=SERVER_NOW - BEHIND, mono=1_000.0, boot="new-boot")
        assert view.clock_skew() is None and view.clock_correction() == 0.0

    def test_no_reference_means_no_correction(self, tmp_path: Path) -> None:
        view = _view(tmp_path, wall=SERVER_NOW - BEHIND, mono=1_000.0)
        assert view.clock_skew() is None and view.clock_correction() == 0.0

    def test_a_later_step_of_the_wall_clock_does_not_disturb_it(self, tmp_path: Path) -> None:
        # Wi-Fi returns, NTP steps the wall clock to the truth: the reference
        # agrees with it at once, so there is nothing left to correct.
        self._publish(tmp_path)
        view = _view(tmp_path, wall=SERVER_NOW + 600, mono=1_600.0)
        assert view.clock_correction() == 0.0


class TestCountdownWithCorrectedNow:
    def test_session_countdown_matches_the_server(self) -> None:
        server_now = datetime(2026, 11, 25, 17, 50, tzinfo=timezone.utc)
        resets = (server_now + timedelta(hours=1, minutes=49)).replace(tzinfo=None)
        weekly = (server_now + timedelta(days=5, hours=12)).replace(tzinfo=None)
        fetched = server_now.replace(tzinfo=None)
        reading = Reading(Provider.CLAUDE, ReadingStatus.CURRENT, 61.0, resets,
                          13.0, weekly, fetched, False)
        unit_now = server_now - timedelta(seconds=BEHIND)

        def resets_text(now: datetime) -> list[str]:
            tile = layout.build_main_layout([reading], (1280, 720), now=now).tiles[0]
            return [bar.reset_text for bar in tile.bars]

        assert resets_text(unit_now)[0] == "19h 49m"  # the reported bug
        shift = timedelta(seconds=BEHIND)
        assert resets_text(unit_now + shift)[:2] == ["1h 49m", "5d 12h"]


class TestClockRow:
    def test_shown_with_its_direction_when_corrected(self) -> None:
        [line] = diag.clock_lines(BEHIND + 120)
        assert (line.label, line.value, line.warn) == ("Clock", "18h 2m behind · corrected", True)
        [line] = diag.clock_lines(-2 * 86400 - 3600)
        assert line.value == "2d 1h ahead · corrected"

    @pytest.mark.parametrize("skew", [None, 0.0, 59.0, -59.0])
    def test_hidden_when_there_is_nothing_to_correct(self, skew: float | None) -> None:
        assert diag.clock_lines(skew) == []

    def test_part_of_the_overlay(self) -> None:
        d = replace(
            diag.Diagnostics("pi", [], "", "abc", None, None), clock_skew=BEHIND
        )
        labels = [line.label for line in diag.diagnostic_lines(d, datetime(2026, 11, 25))]
        assert "Clock" in labels
