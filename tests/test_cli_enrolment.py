"""Enrolment flows: official Claude Code login, Codex device code.

The dashboard implements neither OAuth flow (Plans 005, 009, 011), so what is
worth testing is the fail-closed staging swap (a failed ceremony never
displaces a working login) and the promise that no token is ever printed.
"""
from __future__ import annotations

import signal
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

import pytest

from usage_dashboard.cli import CLAUDE_ACCOUNT_KEYS, login_claude, login_codex
from usage_dashboard.server.fetch_types import FetchAuthError, FetchError
from usage_dashboard.shared.models import Provider, Reading, ReadingStatus

try:
    import fcntl  # noqa: F401
except ModuleNotFoundError as exc:  # these ceremonies run on Linux only
    pytest.skip(f"requires the POSIX locking backend: {exc}", allow_module_level=True)


def _ok_reading(provider: Provider = Provider.CLAUDE) -> Reading:
    return Reading(
        provider=provider,
        status=ReadingStatus.CURRENT,
        session_percent=12.0,
        session_resets_at=None,
        weekly_percent=34.0,
        weekly_resets_at=None,
        fetched_at=datetime(2026, 12, 4, 2, 0),
        stale=False,
    )


class TestClaudeEnrolment:
    """Plans 009 & 011: the official login lands in a staging sibling of the
    account's persistent profile and is swapped in only once live `/usage` succeeds."""

    def test_personal_and_work_enrol_into_separate_profiles(self, tmp_path: Path) -> None:
        assert CLAUDE_ACCOUNT_KEYS == {"personal": "claude", "work": "claude_work"}

        for account, marker in (("personal", "p-ok"), ("work", "w-ok")):
            profile = tmp_path / f"claude-{account}"

            def fake_login(claude_bin: str, config_dir: str, _m: str = marker) -> None:
                (Path(config_dir) / "enrolled").write_text(_m, encoding="utf-8")

            with (
                patch("usage_dashboard.cli._run_official_claude_login", fake_login),
                patch(
                    "usage_dashboard.server.claude_profile.fetch_claude_profile_usage",
                    return_value=_ok_reading(),
                ),
            ):
                login_claude(account=account, config_dir=str(profile))

            assert (profile / "enrolled").read_text(encoding="utf-8") == marker

    def test_failed_login_preserves_existing_profile_and_cleans_staging(
        self, tmp_path: Path
    ) -> None:
        profile = tmp_path / "claude-personal"
        profile.mkdir()
        (profile / "enrolled").write_text("existing", encoding="utf-8")

        def fails(claude_bin: str, config_dir: str) -> None:
            raise FetchError("Claude Code login exited with status 1")

        with (
            patch("usage_dashboard.cli._run_official_claude_login", fails),
            pytest.raises(SystemExit) as exc,
        ):
            login_claude(account="personal", config_dir=str(profile))

        assert exc.value.code == 1
        assert (profile / "enrolled").read_text(encoding="utf-8") == "existing"
        assert not list(tmp_path.glob("claude-personal.enrol-*"))

    def test_failed_usage_verification_preserves_existing_profile(
        self, tmp_path: Path
    ) -> None:
        profile = tmp_path / "claude-personal"
        profile.mkdir()
        (profile / "enrolled").write_text("existing", encoding="utf-8")

        def fake_login(claude_bin: str, config_dir: str) -> None:
            (Path(config_dir) / "enrolled").write_text("new", encoding="utf-8")

        with (
            patch("usage_dashboard.cli._run_official_claude_login", fake_login),
            patch(
                "usage_dashboard.server.claude_profile.fetch_claude_profile_usage",
                side_effect=FetchAuthError("Claude CLI is signed out"),
            ),
            pytest.raises(SystemExit) as exc,
        ):
            login_claude(account="personal", config_dir=str(profile))

        assert exc.value.code == 1
        assert (profile / "enrolled").read_text(encoding="utf-8") == "existing"
        assert not list(tmp_path.glob("claude-personal.enrol-*"))

    def test_staging_lock_file_is_cleaned_up_after_enrolment(self, tmp_path: Path) -> None:
        profile = tmp_path / "claude-personal"

        def fake_login(claude_bin: str, config_dir: str) -> None:
            (Path(config_dir) / "enrolled").write_text("ok", encoding="utf-8")
            Path(f"{config_dir}.lock").write_text("", encoding="utf-8")

        with (
            patch("usage_dashboard.cli._run_official_claude_login", fake_login),
            patch(
                "usage_dashboard.server.claude_profile.fetch_claude_profile_usage",
                return_value=_ok_reading(),
            ),
        ):
            login_claude(account="personal", config_dir=str(profile))

        assert not list(tmp_path.glob("claude-personal.enrol-*.lock"))

    def test_sigterm_handler_is_restored_on_failure(self, tmp_path: Path) -> None:
        before = signal.getsignal(signal.SIGTERM)
        profile = tmp_path / "claude-personal"

        def fails(claude_bin: str, config_dir: str) -> None:
            raise FetchError("boom")

        with (
            patch("usage_dashboard.cli._run_official_claude_login", fails),
            pytest.raises(SystemExit),
        ):
            login_claude(account="personal", config_dir=str(profile))
        assert signal.getsignal(signal.SIGTERM) is before

    def test_unknown_account_selector_exits(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit) as exc:
            login_claude(account="nope", config_dir=str(tmp_path / "x"))
        assert exc.value.code == 1


class _FakeCodexClient:
    """Stand-in for CodexAppServerClient in the enrolment CLI."""

    def __init__(
        self,
        *,
        login_error: Exception | None = None,
        verify_error: Exception | None = None,
    ) -> None:
        self.login_error = login_error
        self.verify_error = verify_error
        self.closed = 0
        self.verified = False

    def device_code_login(
        self, present_code: Callable[[str, str], None], timeout: float = 900.0
    ) -> None:
        if self.login_error is not None:
            raise self.login_error
        present_code("https://auth.openai.com/codex/device", "L1G2-RW770")

    def read_account_and_rate_limits(self) -> tuple[dict[str, Any], dict[str, Any]]:
        if self.verify_error is not None:
            raise self.verify_error
        self.verified = True
        return (
            {"account": {"type": "chatgpt", "planType": "pro"}},
            {"rateLimitsByLimitId": {"codex": {"primary": {"usedPercent": 93}}}},
        )

    def close(self) -> None:
        self.closed += 1


class TestCodexEnrolment:
    def _patch(self, clients: list[_FakeCodexClient]) -> Any:
        created = iter(clients)
        return patch(
            "usage_dashboard.cli.CodexAppServerClient",
            side_effect=lambda *a, **k: next(created),
        )

    def test_prints_the_code_and_verifies(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        login, verify = _FakeCodexClient(), _FakeCodexClient()
        with self._patch([login, verify]):
            login_codex(codex_home=str(tmp_path), codex_bin="codex")
        out = capsys.readouterr().out
        assert "https://auth.openai.com/codex/device" in out
        assert "L1G2-RW770" in out
        assert verify.verified
        assert login.closed == 1 and verify.closed == 1

    def test_no_token_material_is_printed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with self._patch([_FakeCodexClient(), _FakeCodexClient()]):
            login_codex(codex_home=str(tmp_path), codex_bin="codex")
        out = capsys.readouterr().out.lower()
        for forbidden in ("access_token", "refresh_token", "bearer ", "eyj"):
            assert forbidden not in out

    def test_login_failure_exits_nonzero_and_closes(self, tmp_path: Path) -> None:
        login = _FakeCodexClient(login_error=FetchError("device code expired"))
        with self._patch([login]), pytest.raises(SystemExit) as exc:
            login_codex(codex_home=str(tmp_path), codex_bin="codex")
        assert exc.value.code == 1
        assert login.closed == 1

    def test_verification_failure_exits_nonzero(self, tmp_path: Path) -> None:
        verify = _FakeCodexClient(verify_error=FetchError("still not authenticated"))
        with (
            self._patch([_FakeCodexClient(), verify]),
            pytest.raises(SystemExit) as exc,
        ):
            login_codex(codex_home=str(tmp_path), codex_bin="codex")
        assert exc.value.code == 1
        assert verify.closed == 1
