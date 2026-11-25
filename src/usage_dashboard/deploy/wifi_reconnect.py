"""Ask NetworkManager to reconnect Wi-Fi now (WI-043): the privileged half of
the diagnostics overlay's "Reconnect Wi-Fi" button.

NetworkManager gives up on autoconnect after a few failed attempts and only
tries again on its own timer, so a unit that booted out of range of its access
point — or before the access point was up — can sit on cellular long after
Wi-Fi is back. There is deliberately no periodic retry here: the operator taps
the button when they want an attempt.

The GUI runs unprivileged, so it calls this through ``sudo -n`` with no
arguments (``deploy/pi/usage-dashboard-wifi-reconnect`` is the root-owned
wrapper; the sudoers rule forbids arguments). Nothing the GUI could say reaches
this module. It acts only on devices NetworkManager reports as type ``wifi``,
never creates or edits a connection profile, and does three things:

1. turn the Wi-Fi radio on if it is off;
2. rescan, so a newly reachable access point is in the list;
3. ``nmcli device connect`` each Wi-Fi device that is not already connected,
   which activates the best saved profile for it and lifts NetworkManager's
   autoconnect block.

Output contract (read by the GUI): one short line on stdout on success
(``connected: <profile>``), exit 0; on failure the reason's first line on
stderr, exit 1. Every command goes through an injected runner so the
decisions are unit-tested without root or NetworkManager.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from subprocess import CompletedProcess
from typing import Any

Runner = Callable[[list[str], float], CompletedProcess[str]]

# The GUI stops waiting after GUI_TIMEOUT_SECONDS; the helper keeps its own
# deadline below that, so it reports a reason rather than being killed.
CONNECT_WAIT_SECONDS = 40
RESCAN_WAIT_SECONDS = 15
HELPER_DEADLINE_SECONDS = 75
GUI_TIMEOUT_SECONDS = 90.0


class WifiError(Exception):
    """A reason the attempt failed; ``str()`` is a short, panel-sized line."""


@dataclass(frozen=True)
class WifiDevice:
    name: str
    state: str        # nmcli's device state, e.g. "connected", "disconnected"
    connection: str   # the active profile's name, "" when none


def real_runner(command: list[str], timeout: float) -> CompletedProcess[str]:
    # A fixed locale: device states are parsed, and nmcli translates them.
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "LANG": "C"}
    try:
        return subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=timeout, env=env
        )
    except subprocess.TimeoutExpired as exc:
        raise WifiError(f"{command[1] if len(command) > 1 else command[0]} timed out") from exc
    except OSError as exc:
        raise WifiError(f"cannot run {command[0]}: {exc.strerror or exc}") from exc


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _split_terse(line: str) -> list[str]:
    r"""Split an ``nmcli --terse`` line on unescaped colons, undoing ``\:``."""
    return [re.sub(r"\\(.)", r"\1", f) for f in re.split(r"(?<!\\):", line)]


def _short(text: str, limit: int = 60) -> str:
    # nmcli prefixes its errors with "Error: "; the panel has no room for it.
    text = re.sub(r"^Error:\s*", "", text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


class WifiReconnect:
    def __init__(self, runner: Runner | None = None, sleep: Callable[[float], None] = time.sleep):
        self._run = runner if runner is not None else real_runner
        self._sleep = sleep

    def _nmcli(self, *args: str, timeout: float = 20.0) -> CompletedProcess[str]:
        return self._run(["nmcli", *args], timeout)

    def devices(self) -> list[WifiDevice]:
        proc = self._nmcli("--terse", "--fields", "DEVICE,TYPE,STATE,CONNECTION",
                           "device", "status")
        if proc.returncode != 0:
            detail = _first_line(proc.stderr) or _first_line(proc.stdout)
            raise WifiError(_short(f"nmcli: {detail}" if detail else "nmcli failed"))
        found: list[WifiDevice] = []
        for line in proc.stdout.splitlines():
            fields = _split_terse(line)
            if len(fields) < 4 or fields[1] != "wifi":
                continue
            connection = fields[3] if fields[3] not in ("", "--") else ""
            found.append(WifiDevice(fields[0], fields[2], connection))
        return found

    def run(self) -> str:
        """Reconnect; return the panel's success line or raise WifiError."""
        devices = self.devices()
        if not devices:
            raise WifiError("no Wi-Fi device")
        connected = [d for d in devices if d.state == "connected"]
        if connected:
            return f"already connected: {connected[0].connection or connected[0].name}"
        if any(d.state == "unavailable" for d in devices):
            # Usually the radio is off (rfkill or `nmcli radio wifi off`).
            radio = self._nmcli("radio", "wifi")
            if radio.returncode == 0 and _first_line(radio.stdout) != "enabled":
                on = self._nmcli("radio", "wifi", "on")
                if on.returncode != 0:
                    raise WifiError(_short(_first_line(on.stderr) or "cannot enable Wi-Fi radio"))
                # The device needs a moment to leave "unavailable".
                self._sleep(3.0)
        reasons: list[str] = []
        for device in devices:
            if device.state == "unmanaged":
                reasons.append(f"{device.name} unmanaged")
                continue
            # A fresh scan, waited for, so an access point that came up after
            # boot is a candidate. A refused rescan (too soon after the last
            # one) still leaves a usable list, so failure here is not fatal.
            self._nmcli("--wait", str(RESCAN_WAIT_SECONDS), "device", "wifi", "list",
                        "ifname", device.name, "--rescan", "yes",
                        timeout=RESCAN_WAIT_SECONDS + 5)
            proc = self._nmcli("--wait", str(CONNECT_WAIT_SECONDS), "device", "connect",
                               device.name, timeout=CONNECT_WAIT_SECONDS + 10)
            if proc.returncode == 0:
                now = {d.name: d for d in self.devices()}.get(device.name)
                name = (now.connection if now is not None else "") or device.name
                return f"connected: {name}"
            reasons.append(_short(_first_line(proc.stderr) or _first_line(proc.stdout)
                                  or f"exit {proc.returncode}"))
        raise WifiError(reasons[0] if reasons else "no Wi-Fi device")


def _arm_deadline(seconds: int) -> None:
    if not hasattr(signal, "alarm"):
        return

    def expired(signum: int, frame: Any) -> None:
        raise WifiError(f"gave up after {seconds}s")

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        print("usage-dashboard-wifi-reconnect takes no arguments", file=sys.stderr)
        return 2
    if getattr(os, "geteuid", lambda: 0)() != 0:
        print("must run as root (use sudo)", file=sys.stderr)
        return 2
    _arm_deadline(HELPER_DEADLINE_SECONDS)
    try:
        print(WifiReconnect().run())
    except WifiError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        if hasattr(signal, "alarm"):
            signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
