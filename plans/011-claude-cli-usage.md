# Plan 011: Claude CLI usage (`claude -p /usage`) and CLI pin bumps

**Status:** implemented 2026-12-04 (WI-044)
**Depends on:** Plan 009 (Claude CLI-owned credentials under `/data/claude-personal` and `/data/claude-work`)

## Goal

Eliminate the dashboard's last two undocumented Anthropic dependencies by
reading Claude quota directly from the official `claude` CLI's structured
`stream-json` output, reusing Plan 009's existing persistent CLI profiles on
the PVC with **zero re-enrolment required**:

- Replace direct `GET https://api.anthropic.com/api/oauth/usage` calls and
  `.credentials.json` parsing (`fetch_claude.py`, `claude_credentials.py`)
  with per-fetch zero-turn
  `claude -p /usage --output-format stream-json --verbose --no-session-persistence --setting-sources "" --strict-mcp-config --tools ""`.
- Disambiguate missing `usage_report.rate_limits` via `claude auth status --json`
  (~0.2 s) so `loggedIn: false` raises `FetchAuthError` while `loggedIn: true`
  (transient 429/network blip) raises plain `FetchError` for normal backoff.
- Prune empty `session-env/<uuid>/` directories created per run under the
  profile lock.
- Bump all three pinned vendor CLIs in `Dockerfile.server` to live-verified
  builds: `claude 2.1.322`, `codex 0.169.0`, and `agy 1.5.23`.

## Verified CLI facts (2026-12-04, linux x64)

- **`claude 2.1.322`:** `claude -p /usage --output-format stream-json --verbose --no-session-persistence --setting-sources "" --strict-mcp-config --tools ""`
  runs in ~1.7 s (~308 MB peak RSS), `num_turns == 0`, `duration_api_ms == 0`,
  `total_cost_usd == 0`, `local_command == "usage"`, emitting
  `usage_report.rate_limits.limits[]` (`session`, `weekly_all`, `weekly_scoped`
  including `Fable` + `is_active`). `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`
  must never be set (verified live to suppress `rate_limits`).
- **`codex 0.169.0`:** Verified signed-out (`CodexLoginRequired`) and signed-in
  (`account/read` + `account/rateLimits/read` → `rateLimitsByLimitId["codex"]`).
- **`agy 1.5.23` (build `4790387785728000`):** Verified signed-out
  (`AUTH_REQUIRED_MARKER` → `FetchAuthError`) and signed-in (`agy -p /usage`).
