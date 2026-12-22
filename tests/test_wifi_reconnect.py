"""The diagnostics overlay's "Reconnect Wi-Fi" button (WI-043).

The helper's decisions run against a fake nmcli; the GUI side against a fake
sudo; the overlay geometry and the button's wiring under SDL's dummy driver.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest

from usage_dashboard.client import layout, wifi
from usage_dashboard.deploy import redeploy
from usage_dashboard.deploy import wifi_reconnect as wr

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

REPO = Path(__file__).resolve().parents[1]


def _done(code: int = 0, out: str = "", err: str = "") -> CompletedProcess[str]:
    return CompletedProcess([], code, out, err)


class FakeNmcli:
    """Answers nmcli by the words of the command; records every call."""

    def __init__(self, status: str, connect: CompletedProcess[str] | None = None,
                 radio: str = "enabled", after_connect: str | None = None) -> None:
        self.status = status
        self.after_connect = after_connect
        self.connect = connect or _done()
        self.radio = radio
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str], timeout: float) -> CompletedProcess[str]:
        self.calls.append(command)
        words = command[1:]
        if words[-2:] == ["device", "status"]:
            return _done(out=self.status)
        if words == ["radio", "wifi"]:
            return _done(out=self.radio + "\n")
        if words == ["radio", "wifi", "on"]:
            self.radio = "enabled"
            return _done()
        if "connect" in words:
            if self.connect.returncode == 0 and self.after_connect is not None:
                self.status = self.after_connect
            return self.connect
        return _done()  # the rescan

    def verbs(self) -> list[str]:
        return [" ".join(c[1:]) for c in self.calls]


ETH = "eth0:ethernet:unavailable:--\n"
CELL = "usb0:ethernet:connected:cellular\n"


class TestHelper:
    def test_connects_a_disconnected_device_and_names_the_profile(self) -> None:
        nm = FakeNmcli(ETH + "wlan0:wifi:disconnected:--\n",
                       after_connect="wlan0:wifi:connected:Home\\: 5G\n")
        assert wr.WifiReconnect(nm, sleep=lambda s: None).run() == "connected: Home: 5G"
        assert any("--rescan yes" in v and "ifname wlan0" in v for v in nm.verbs())
        assert any(v.endswith("device connect wlan0") for v in nm.verbs())

    def test_already_connected_does_nothing(self) -> None:
        nm = FakeNmcli("wlan0:wifi:connected:Home\n")
        assert wr.WifiReconnect(nm).run() == "already connected: Home"
        assert not any("connect wlan0" in v for v in nm.verbs())

    def test_only_wifi_devices_are_touched(self) -> None:
        nm = FakeNmcli(CELL + ETH + "wlan0:wifi:disconnected:--\n")
        wr.WifiReconnect(nm, sleep=lambda s: None).run()
        touched = [v for v in nm.verbs() if "connect" in v or "rescan" in v]
        assert touched and all("wlan0" in v for v in touched)
        assert not any("usb0" in v or "eth0" in v for v in nm.verbs())
        # Nothing that could edit or delete a profile, or touch another device.
        assert not any(w in v for v in nm.verbs()
                       for w in ("modify", "delete", "add", "down", "disconnect"))

    def test_a_radio_that_is_off_is_turned_on_first(self) -> None:
        nm = FakeNmcli("wlan0:wifi:unavailable:--\n", radio="disabled")
        wr.WifiReconnect(nm, sleep=lambda s: None).run()
        verbs = nm.verbs()
        assert verbs.index("radio wifi on") < next(
            i for i, v in enumerate(verbs) if "device connect" in v
        )

    def test_a_failed_connect_reports_nmcli_s_reason(self) -> None:
        nm = FakeNmcli("wlan0:wifi:disconnected:--\n", connect=_done(
            4, err="Error: No network with SSID 'Home' found.\n"))
        with pytest.raises(wr.WifiError, match="^No network with SSID 'Home' found.$"):
            wr.WifiReconnect(nm, sleep=lambda s: None).run()

    def test_no_wifi_device(self) -> None:
        with pytest.raises(wr.WifiError, match="no Wi-Fi device"):
            wr.WifiReconnect(FakeNmcli(ETH)).run()

    def test_nmcli_failing_is_a_reason_not_a_crash(self) -> None:
        def broken(command: list[str], timeout: float) -> CompletedProcess[str]:
            return _done(8, err="Error: NetworkManager is not running.\n")

        with pytest.raises(wr.WifiError, match="NetworkManager is not running"):
            wr.WifiReconnect(broken).run()

    def test_it_takes_no_arguments(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert wr.main(["wlan0"]) == 2

    def test_the_deadline_is_inside_the_gui_s_wait(self) -> None:
        assert wr.HELPER_DEADLINE_SECONDS < wr.GUI_TIMEOUT_SECONDS
        longest = wr.RESCAN_WAIT_SECONDS + 5 + wr.CONNECT_WAIT_SECONDS + 10
        assert longest < wr.HELPER_DEADLINE_SECONDS


class TestInstall:
    def test_the_sudoers_rule_forbids_arguments(self) -> None:
        text = (REPO / "deploy/pi/install.sh").read_text()
        assert ('NOPASSWD: /usr/local/bin/usage-dashboard-wifi-reconnect \\"\\""' in text)
        assert "visudo -cf" in text and "/etc/sudoers.d/usage-dashboard-wifi" in text

    def test_the_wrapper_takes_no_arguments_and_runs_isolated(self) -> None:
        text = (REPO / "deploy/pi/usage-dashboard-wifi-reconnect").read_text()
        assert 'if [ "$#" -ne 0 ]; then' in text
        assert '-I -m usage_dashboard.deploy.wifi_reconnect' in text

    def test_auto_redeploy_keeps_the_wrapper_current(self) -> None:
        assert "usage-dashboard-wifi-reconnect" in {c.src for c in redeploy.COMPONENTS}


class TestGuiSide:
    def _run(self, **result: Any):
        calls: list[list[str]] = []

        def runner(command: list[str], **kwargs: Any) -> CompletedProcess[str]:
            calls.append(command)
            if "raise" in result:
                raise result["raise"]
            return CompletedProcess(command, result.get("code", 0),
                                    result.get("out", ""), result.get("err", ""))
        return wifi.reconnect("/usr/local/bin/usage-dashboard-wifi-reconnect", runner), calls

    def test_sudo_runs_the_helper_with_no_arguments(self) -> None:
        res, calls = self._run(out="connected: Home\n")
        assert calls == [["sudo", "-n", "/usr/local/bin/usage-dashboard-wifi-reconnect"]]
        assert res == wifi.WifiResult(True, "Wi-Fi connected: Home")

    def test_a_missing_sudoers_rule_says_what_to_do(self) -> None:
        res, _ = self._run(code=1, err="sudo: a password is required\n")
        assert res == wifi.WifiResult(False, "Wi-Fi: not permitted (re-run install.sh)")

    def test_the_helper_s_reason_is_shown(self) -> None:
        res, _ = self._run(code=1, err="No network with SSID 'Home' found.\n")
        assert res.text == "Wi-Fi failed: No network with SSID 'Home' found."

    def test_a_timeout_never_raises(self) -> None:
        res, _ = self._run(**{"raise": subprocess.TimeoutExpired("sudo", 90)})
        assert res == wifi.WifiResult(False, "Wi-Fi: timed out")

    def test_no_helper_means_no_button(self, tmp_path: Path) -> None:
        assert wifi.available_helper(str(tmp_path / "missing")) is None
        helper = tmp_path / "helper"
        helper.write_text("")
        assert wifi.available_helper(str(helper)) == str(helper)


SIZES = [(1280, 720), (720, 1280), (480, 320), (320, 240), (240, 320)]


class TestOverlayLayout:
    @pytest.mark.parametrize("size", SIZES)
    def test_without_the_helper_nothing_changes(self, size: tuple[int, int]) -> None:
        assert layout.build_status_overlay(size).wifi_button is None
        assert layout.build_status_overlay(size, wifi=False) == layout.build_status_overlay(size)

    @pytest.mark.parametrize("size", SIZES)
    def test_the_button_sits_under_the_diagnostics_inside_the_card(
        self, size: tuple[int, int]
    ) -> None:
        plain = layout.build_status_overlay(size)
        ov = layout.build_status_overlay(size, wifi=True)
        b = ov.wifi_button
        assert b is not None
        p, d = ov.panel, ov.diag_rect
        assert p.x <= b.x and b.x + b.w <= p.x + p.w and p.y <= b.y and b.y + b.h <= p.y + p.h
        assert b.x == d.x and b.w == d.w and d.y + d.h <= b.y
        assert b.h >= min(layout.MIN_TOUCH_TARGET, plain.diag_rect.h)
        # Clear of the brightness column, which is unchanged.
        assert b.x + b.w <= ov.brightness.region.x
        assert ov.brightness == plain.brightness


# -- wiring under the dummy driver -----------------------------------------------------

pygame = pytest.importorskip("pygame")
from usage_dashboard.client.gui import DashboardGui  # noqa: E402


class _Fetcher:
    def __init__(self) -> None:
        self.polled = threading.Event()

    def get_latest_readings(self) -> list[Any]:
        return []

    @property
    def current_interval(self) -> int:
        return 300

    def poll_now(self) -> None:
        self.polled.set()


@pytest.fixture
def surface():
    pygame.display.init()
    pygame.font.init()
    pygame.display.set_mode((1280, 720))
    yield
    pygame.display.quit()


def _gui(runner: Any, helper: str | None = "/usr/local/bin/usage-dashboard-wifi-reconnect"):
    fetcher = _Fetcher()
    gui = DashboardGui(fetcher, (1280, 720), wifi_helper=helper,  # type: ignore[arg-type]
                       wifi_runner=runner)
    return gui, fetcher


def _wait(cond: Any) -> None:
    deadline = time.monotonic() + 5
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


class TestPanelWiring:
    def test_a_tap_on_the_button_reconnects_and_refreshes(self, surface: None) -> None:
        release = threading.Event()
        calls: list[list[str]] = []

        def runner(command: list[str], **kwargs: Any) -> CompletedProcess[str]:
            calls.append(command)
            release.wait(5)
            return CompletedProcess(command, 0, "connected: Home\n", "")

        gui, fetcher = _gui(runner)
        button = gui._status_overlay().wifi_button
        assert button is not None
        gui._handle_overlay_tap((button.x + 5, button.y + 5))
        assert gui._wifi_button_label()[0] == "Connecting Wi-Fi…"
        gui._handle_overlay_tap((button.x + 5, button.y + 5))  # a second tap is ignored
        release.set()
        _wait(lambda: not gui._wifi_pending)
        assert len(calls) == 1
        assert gui._wifi_button_label()[0] == "Wi-Fi connected: Home"
        assert fetcher.polled.is_set() and gui._diag is not None
        gui._draw_status_overlay()  # renders without error

    def test_a_failure_is_shown_and_no_refresh_is_asked(self, surface: None) -> None:
        def runner(command: list[str], **kwargs: Any) -> CompletedProcess[str]:
            return CompletedProcess(command, 1, "", "sudo: a password is required\n")

        gui, fetcher = _gui(runner)
        gui._start_wifi_reconnect()
        _wait(lambda: not gui._wifi_pending)
        text, color = gui._wifi_button_label()
        assert text == "Wi-Fi: not permitted (re-run install.sh)" and color == (0xEF, 0x44, 0x44)
        assert not fetcher.polled.is_set()

    def test_no_helper_no_button(self, surface: None) -> None:
        gui, _ = _gui(None, helper=None)
        assert gui._status_overlay().wifi_button is None
        gui._start_wifi_reconnect()
        assert gui._wifi_pending is False
        gui._draw_status_overlay()
