---
name: antigravity-usage
description: Check Google Antigravity quota and resets for the Gemini pool, Gemini Argon, or other Antigravity model pools.
---

From the usage-dashboard checkout, run
`uv run --locked --no-dev usage-dashboard capacity --account antigravity` for
the dashboard's cached Gemini and Argon limits.

For the locally signed-in Antigravity CLI or additional model pools, follow the
native `agy` recipe in the [harness usage guide](../../../docs/harness-usage.md).
It produces JSON quota groups. Keep the pools separate and read
`remaining_fraction` in its original direction.
