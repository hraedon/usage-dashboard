"""Tests for Claude CLI quota fetching (Plans 009 & 011) and the no-OAuth-surface guard."""
from __future__ import annotations

import ast
import stat
from datetime import datetime
from pathlib import Path

import pytest

try:
    from usage_dashboard.server.claude_profile import (
        ClaudeProfileConfig,
        MissingRateLimitsError,
        cli_env,
        fetch_claude_profile_usage,
        is_enrolled,
        parse_stream_events,
        parse_usage,
        run_usage_command,
        usage_command,
    )
except ModuleNotFoundError as exc:  # fcntl on non-POSIX
    pytest.skip(f"requires POSIX fcntl backend: {exc}", allow_module_level=True)

from usage_dashboard.server.fetch_types import FetchAuthError, FetchError
from usage_dashboard.shared.models import Provider, ReadingStatus

FIXTURE = Path(__file__).parent / "fixtures" / "claude_usage_2.1.322.jsonl"
SRC_ROOT = Path(__file__).resolve().parent.parent / "src"


def _fixture_events() -> list[dict]:
    return parse_stream_events(FIXTURE.read_text(encoding="utf-8"))


def _runtime_string_constants(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add(id(first.value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


class TestParseClaudeCliUsage:
    def test_parses_live_2_1_322_fixture(self) -> None:
        reading = parse_usage(_fixture_events())
        assert reading.provider == Provider.CLAUDE
        assert reading.status == ReadingStatus.CURRENT
        assert reading.session_percent == 3.0
        assert reading.session_resets_at == datetime(2026, 12, 4, 6, 20, 0, 461556)
        assert reading.weekly_percent == 62.0
        assert reading.weekly_resets_at == datetime(2026, 12, 8, 6, 0, 0, 461578)
        assert reading.scoped_limits is not None
        assert len(reading.scoped_limits) == 1
        fable = reading.scoped_limits[0]
        assert fable.name == "Fable"
        assert fable.percent == 3.0
        assert fable.resets_at == datetime(2026, 12, 8, 6, 0, 0, 461711)
        assert fable.is_active is False

    def test_accepts_claude_work_provider(self) -> None:
        reading = parse_usage(_fixture_events(), provider=Provider.CLAUDE_WORK)
        assert reading.provider == Provider.CLAUDE_WORK

    def test_missing_rate_limits_raises_missing_rate_limits_error(self) -> None:
        events = [
            {"type": "system", "subtype": "init"},
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 0,
                "local_command": "usage",
                "result": "Total cost: $0.0000",
            },
        ]
        with pytest.raises(MissingRateLimitsError):
            parse_usage(events)

    def test_refuses_nonzero_model_turns(self) -> None:
        events = _fixture_events()
        events[-1]["num_turns"] = 1
        with pytest.raises(FetchError, match="model turn"):
            parse_usage(events)

    def test_refuses_non_usage_local_command(self) -> None:
        events = _fixture_events()
        events[-1]["local_command"] = "cost"
        with pytest.raises(FetchError, match="not a /usage answer"):
            parse_usage(events)

    def test_error_result_classifies_auth_vs_transport(self) -> None:
        with pytest.raises(FetchAuthError):
            parse_usage([{"type": "result", "is_error": True, "result": "Not logged in"}])
        with pytest.raises(FetchError) as excinfo:
            parse_usage([{"type": "result", "is_error": True, "result": "network timeout"}])
        assert not isinstance(excinfo.value, FetchAuthError)

    def test_idle_null_window_values_yield_none(self) -> None:
        events = _fixture_events()
        events[1]["usage_report"]["rate_limits"]["limits"] = [
            {"kind": "session", "percent": None, "resets_at": None, "is_active": False},
            {
                "kind": "weekly_all",
                "percent": 10,
                "resets_at": "2026-12-08T06:00:00Z",
                "is_active": True,
            },
        ]
        reading = parse_usage(events)
        assert reading.session_percent is None
        assert reading.session_resets_at is None
        assert reading.weekly_percent == 10.0


class TestClaudeCliProcessAndHygiene:
    def test_is_enrolled_requires_non_empty_dir(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing"
        assert not is_enrolled(str(missing))
        empty = tmp_path / "empty"
        empty.mkdir()
        assert not is_enrolled(str(empty))
        (empty / "state").write_text("ok", encoding="utf-8")
        assert is_enrolled(str(empty))

    def test_usage_command_includes_isolation_flags(self) -> None:
        cmd = usage_command("/usr/local/bin/claude")
        assert cmd[:3] == ["/usr/local/bin/claude", "-p", "/usage"]
        assert "--output-format" in cmd and "stream-json" in cmd
        assert "--verbose" in cmd
        assert "--no-session-persistence" in cmd
        assert "--setting-sources" in cmd
        assert "--strict-mcp-config" in cmd
        assert "--tools" in cmd

    def test_cli_env_strips_secrets_and_api_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("API_KEY", "secret-dashboard-key")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-secret")
        monkeypatch.setenv("ZAI_API_KEY", "secret-zai")
        env = cli_env("/data/claude-personal", "/tmp/home")
        assert "API_KEY" not in env
        assert "ANTHROPIC_API_KEY" not in env
        assert "ZAI_API_KEY" not in env
        assert env["CLAUDE_CONFIG_DIR"] == "/data/claude-personal"
        assert env["HOME"] == "/tmp/home"
        assert env["TZ"] == "UTC"
        assert env["DISABLE_AUTOUPDATER"] == "1"
        assert "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC" not in env

    def test_run_usage_command_and_prunes_empty_session_env(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "personal"
        fake_bin = tmp_path / "fake-claude"
        fixture_text = FIXTURE.read_text(encoding="utf-8")
        fake_bin.write_text(
            "#!/bin/sh\n"
            'mkdir -p "$CLAUDE_CONFIG_DIR/session-env/test-uuid-1"\n'
            f"cat <<'EOF'\n{fixture_text}\nEOF\n",
            encoding="utf-8",
        )
        fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

        reading = fetch_claude_profile_usage(
            ClaudeProfileConfig(config_dir=str(config_dir), binary=str(fake_bin))
        )
        assert reading.session_percent == 3.0
        assert reading.weekly_percent == 62.0
        assert list((config_dir / "session-env").iterdir()) == []

    def test_timeout_kills_wedged_child(self, tmp_path: Path) -> None:
        fake_bin = tmp_path / "hang-claude"
        fake_bin.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
        fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

        with pytest.raises(FetchError, match="timed out"):
            run_usage_command(
                ClaudeProfileConfig(
                    config_dir=str(tmp_path / "p"), binary=str(fake_bin), timeout=0.3
                )
            )

    def test_missing_rate_limits_disambiguates_signed_out_vs_transient(
        self, tmp_path: Path
    ) -> None:
        missing_usage = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"num_turns":0,"local_command":"usage","result":"Total cost: $0.0000"}\n'
        )
        # 1. loggedIn: false -> FetchAuthError
        signed_out_bin = tmp_path / "claude-signed-out"
        signed_out_bin.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "auth" ]; then echo \'{"loggedIn":false}\'; exit 1; fi\n'
            f"printf '%s' '{missing_usage}'\n",
            encoding="utf-8",
        )
        signed_out_bin.chmod(signed_out_bin.stat().st_mode | stat.S_IXUSR)
        with pytest.raises(FetchAuthError, match="signed out"):
            fetch_claude_profile_usage(
                ClaudeProfileConfig(config_dir=str(tmp_path / "c1"), binary=str(signed_out_bin))
            )

        # 2. loggedIn: true -> plain FetchError (transient, not FetchAuthError)
        transient_bin = tmp_path / "claude-transient"
        transient_bin.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "auth" ]; then echo \'{"loggedIn":true}\'; exit 0; fi\n'
            f"printf '%s' '{missing_usage}'\n",
            encoding="utf-8",
        )
        transient_bin.chmod(transient_bin.stat().st_mode | stat.S_IXUSR)
        with pytest.raises(FetchError, match="transient") as excinfo:
            fetch_claude_profile_usage(
                ClaudeProfileConfig(config_dir=str(tmp_path / "c2"), binary=str(transient_bin))
            )
        assert not isinstance(excinfo.value, FetchAuthError)

        # 3. auth status indeterminate -> plain FetchError (fail safe to backoff)
        broken_status_bin = tmp_path / "claude-broken-status"
        broken_status_bin.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "auth" ]; then echo "not json"; exit 2; fi\n'
            f"printf '%s' '{missing_usage}'\n",
            encoding="utf-8",
        )
        broken_status_bin.chmod(broken_status_bin.stat().st_mode | stat.S_IXUSR)
        with pytest.raises(FetchError, match="auth status") as excinfo2:
            fetch_claude_profile_usage(
                ClaudeProfileConfig(
                    config_dir=str(tmp_path / "c3"), binary=str(broken_status_bin)
                )
            )
        assert not isinstance(excinfo2.value, FetchAuthError)


class TestNoClaudeOAuthSurface:
    def test_no_direct_claude_oauth_or_usage_endpoint_remains(self) -> None:
        forbidden = (
            "/api/oauth/usage",
            "platform.claude.com/v1/oauth/token",
            ".credentials.json",
        )
        hits: list[str] = []
        for py_file in sorted(SRC_ROOT.rglob("*.py")):
            for literal in _runtime_string_constants(py_file):
                for needle in forbidden:
                    if needle in literal:
                        hits.append(f"{py_file.relative_to(SRC_ROOT)}: {needle!r}")
        assert not hits, f"Retired Claude OAuth/usage surface found in src/: {hits}"
