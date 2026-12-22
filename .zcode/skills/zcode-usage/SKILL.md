---
name: zcode-usage
description: Check ZCode's Z.ai Coding Plan quota and resets or return local ZCode App Usage statistics as JSON.
---

For the dashboard's Z.ai Coding Plan quota, run this from the usage-dashboard
checkout.

```sh
uv run --locked --no-dev usage-dashboard capacity --account zai
```

Use the [harness usage guide](../../../docs/harness-usage.md) to verify the
account and choose the Coding Plan or local App Usage source. ZCode can use
multiple providers. Use the `zai` result only for the Z.ai Coding Plan enrolled
in this dashboard.

For device-local sessions, run this from the checkout. `--range` accepts `7d`,
`30d`, and `all`.

```sh
python .zcode/skills/zcode-usage/scripts/zcode_app_usage.py --range 7d
```
