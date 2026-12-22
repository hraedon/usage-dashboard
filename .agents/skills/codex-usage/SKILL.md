---
name: codex-usage
description: Check Codex ChatGPT plan usage, remaining quota, and reset times from the usage dashboard or Codex App Server.
---

From the usage-dashboard checkout, run
`uv run --locked --no-dev usage-dashboard capacity --account codex`.
Use the [harness usage guide](../../../docs/harness-usage.md) for credentials and
response interpretation.

For the active Codex login, use `account/rateLimits/read` if you already have
access to its Codex App Server connection. Identify the metered bucket and the
actual window duration. See the guide for the App Server contract and the
interactive fallback.
