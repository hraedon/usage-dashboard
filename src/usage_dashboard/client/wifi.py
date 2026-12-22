"""The GUI's side of the "Reconnect Wi-Fi" button (WI-043).

The GUI is unprivileged; it runs the root-owned helper
(:mod:`usage_dashboard.deploy.wifi_reconnect`, installed by
``deploy/pi/install.sh``) through ``sudo -n`` with no arguments and turns the
outcome into one short line for the overlay. Free of pygame so it is tested
without a display.
"""
from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from usage_dashboard.deploy.wifi_reconnect import GUI_TIMEOUT_SECONDS

DEFAULT_HELPER = "/usr/local/bin/usage-dashboard-wifi-reconnect"

Runner = Callable[..., subprocess.CompletedProcess[str]]

# What sudo says when the rule is missing (an older install.sh, or a helper
# that arrived through auto-redeploy alone).
_NOT_PERMITTED = (
    "a password is required",
    "a terminal is required",
    "is not allowed",
    "not in the sudoers",
    "may not run sudo",
)


@dataclass(frozen=True)
class WifiResult:
    ok: bool
    text: str


def available_helper(path: str = DEFAULT_HELPER) -> str | None:
    """*path* if the helper is installed on this unit, else None (no button)."""
    return path if os.path.isfile(path) else None


def _first_line(text: str | None) -> str:
    return next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")


def reconnect(helper: str, runner: Runner = subprocess.run) -> WifiResult:
    """Run the helper once and describe the outcome. Never raises."""
    try:
        proc = runner(
            ["sudo", "-n", helper],
            capture_output=True, text=True, check=False, timeout=GUI_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return WifiResult(False, "Wi-Fi: timed out")
    except OSError as exc:
        return WifiResult(False, f"Wi-Fi: cannot run sudo ({exc.strerror or exc})")
    if proc.returncode == 0:
        return WifiResult(True, f"Wi-Fi {_first_line(proc.stdout) or 'connected'}")
    reason = _first_line(proc.stderr) or _first_line(proc.stdout) or f"exit {proc.returncode}"
    if any(marker in reason for marker in _NOT_PERMITTED):
        return WifiResult(False, "Wi-Fi: not permitted (re-run install.sh)")
    return WifiResult(False, f"Wi-Fi failed: {reason}")
