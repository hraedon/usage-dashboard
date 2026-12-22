---
name: claude-code-usage
description: Check Claude Code subscription usage, remaining quota, and reset times for the personal or work account.
---

Use the [harness usage guide](../../../docs/harness-usage.md) to choose the
dashboard or the locally signed-in Claude Code account.

From the usage-dashboard checkout, read cached dashboard quota with
`uv run --locked --no-dev usage-dashboard capacity --account claude` for personal
or `uv run --locked --no-dev usage-dashboard capacity --account claude_work` for
work. If the user did not specify an account, ask the API for all configured
accounts by omitting `--account` and return the Claude entries separately.

For the local CLI login, see the guide's Claude Code command and validation
checks. The headless `/usage` result carries its report in `result` as text.
