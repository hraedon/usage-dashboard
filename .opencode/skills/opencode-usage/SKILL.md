---
name: opencode-usage
description: Check OpenCode Go quota and resets or report OpenCode CLI activity, tokens, cost, and model usage as JSON.
---

For OpenCode Go account quota, run this from the usage-dashboard checkout.

```sh
uv run --locked --no-dev usage-dashboard capacity --account opencode
```

For activity recorded by the configured OpenCode server, run
`opencode stats --days 7 --models --json`. Use `--project .` when the request is
about the current OpenCode project. Report the date range and source with the
result. The [harness usage guide](../../../docs/harness-usage.md) explains the two
sources and dashboard authentication.
