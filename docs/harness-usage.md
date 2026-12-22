# Harness usage for agents

Open the `usage-dashboard` checkout as a workspace to discover its skills, or
give an agent this page directly. The skills use the same read-only dashboard
API for cached plan quota. Use the native commands below for a particular local
login, local activity, or additional provider pools.

## Cached dashboard quota

Set `USAGE_DASHBOARD_URL` to the dashboard origin and provide the
operator-issued read-only token in `USAGE_DASHBOARD_AGENT_TOKEN` through the
agent's environment. Run the capacity command from the checkout.

```sh
uv run --locked --no-dev usage-dashboard capacity
```

An installed `usage-dashboard capacity` command works from any directory.
With `uv` and a checkout, add `--project <path-to-checkout>` after `uv run`
to run from another directory. Agents with HTTP access can use
`GET /api/v1/agent/capacity` with the same bearer token. See the
[CLI guide](agent-cli.md) and [API contract](agent-api.md).

| Harness and workspace skill | `--account` | Cached quota scope |
| --- | --- | --- |
| [Claude Code](../.claude/skills/claude-code-usage/SKILL.md) | `claude`, `claude_work` | Personal and work accounts, independently enrolled |
| [Codex](../.agents/skills/codex-usage/SKILL.md) | `codex` | Enrolled ChatGPT plan's Codex bucket |
| [Antigravity](../.agents/skills/antigravity-usage/SKILL.md) | `antigravity` | Enrolled Google account's shared Gemini pool, plus scoped Argon where reported |
| [OpenCode](../.opencode/skills/opencode-usage/SKILL.md) | `opencode` | Enrolled OpenCode Go workspace |
| [ZCode](../.zcode/skills/zcode-usage/SKILL.md) | `zai` | Enrolled Z.ai Coding Plan, including usage from other clients sharing that plan |

Pass one `--account` for a single account, or omit it for all configured
accounts. Include `account_id`, `observed_at`, `freshness`, `assessment`, and
the relevant windows and reset times when summarizing. Treat stale, missing, or
unknown readings as unknown capacity. The reported percentages and model scopes
are specific to each plan. An unconfigured account returns HTTP 404.

## Native usage

### Claude Code

On the installed Claude Code 2.1.325, this command returned a zero-turn JSON
envelope for the active local CLI login.

```sh
claude -p /usage --output-format json --no-session-persistence
```

Use a bounded execution timeout. Accept a result with `local_command == "usage"`,
`num_turns == 0`, and `is_error == false`. The quota report is text in
`result`. The top-level `usage` describes the command's own token accounting.
If the report does not contain subscription limits, report them as unavailable
for that login. An existing [Claude Code status line](https://code.claude.com/docs/en/statusline)
can also receive structured `rate_limits` after the first API response on
eligible plans. For stable numeric JSON or a separately enrolled dashboard
account, use `capacity`.

### Codex

The dashboard already queries the supported
[Codex App Server](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt).
On an existing authorized App Server connection, send
`account/rateLimits/read` for plan limits. `rateLimitsByLimitId` identifies
metered buckets and `rateLimits` is the compatibility field. The values are
`usedPercent`, `windowDurationMins`, and `resetsAt` in Unix seconds. For token
activity, newer App Servers document `account/usage/read`, which has its own
authentication requirements. In the CLI, `/status` displays remaining limits
for the active ChatGPT login. Prefer the dashboard for unattended polling.

### Antigravity

For the local Google login and all pools returned by Antigravity, use the
[zero-turn `/usage` command](https://antigravity.google/docs/changelog).
Run from a trusted directory with a bounded timeout. Set the log path to the
platform's null device and disable auto-update for the query.

On POSIX, set the variable inline.

```sh
AGY_CLI_DISABLE_AUTO_UPDATE=true agy -p /usage --output-format json --disable-slash-commands=false --log-file /dev/null
```

In PowerShell, set the variable in the current shell.

```powershell
$env:AGY_CLI_DISABLE_AUTO_UPDATE = 'true'
agy -p /usage --output-format json --disable-slash-commands=false --log-file NUL
```

Use these recipes with a signed-in `agy` CLI. Accept `status == "SUCCESS"`,
`num_turns == 0`, `command.name == "usage"` and quota groups in
`command.data.groups`. Interpret `remaining_fraction` on a 0–1 scale and use
`reset_time` when present. A disabled bucket is exhausted. In the observed
schema an omitted fraction with a reset time represents zero remaining quota.
The dashboard's `used_percent` uses the opposite direction on a 0–100 scale.

### OpenCode

For activity recorded by the configured OpenCode server, use
[`opencode stats`](https://opencode.ai/docs/cli/commands#stats).

```sh
opencode stats --days 7 --models --json
```

Add `--project .` from the project to restrict the scope, or use `--all` in
place of `--days 7` for lifetime statistics. The report covers sessions,
tokens, model use, and recorded costs. For OpenCode Go subscription quota, use
the dashboard's `opencode` account. Bring-your-own provider quotas come from
those providers.

### ZCode

For device-local App Usage, run the skill's helper from the checkout with
Python 3.

```sh
python .zcode/skills/zcode-usage/scripts/zcode_app_usage.py --range 7d
```

The helper returns an aggregate JSON object with `range`, `generatedAt`,
`summary`, and model and tool breakdowns from ZCode's `v4/usage/stats` App
Server request. It accepts `7d`, `30d`, and `all`. It uses `zcode` on PATH or
the default Windows desktop installation with `node` on PATH. On the installed
desktop build (3.18.2), the response came from `agent-db` and included local
usage. See [ZCode Usage Stats](https://zcode.z.ai/en/docs/usage-stats) and the
[upstream App Server implementation](https://github.com/zai-org/ZCode/blob/fec975905a2abd4c07e35c40d51fa097a2258ec9/apps/zcode-cli/packages/bootstrap/src/zcode-protocol/server-operations.ts).

For Coding Plan quota, query dashboard account `zai` only if it is the intended
Z.ai account. For a different or team plan, use its Coding Plan view in ZCode
or its provider's authorized usage API.
