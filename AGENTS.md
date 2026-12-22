# AGENTS.md

Conventions and quick reference for agents (and humans) working on usage-dashboard.

For requests to check harness usage, start with [Harness usage](docs/harness-usage.md).
It links the five workspace skills and maps each harness to the read-only usage API.

## What this is

A two-component system for monitoring AI usage across Claude, z.ai, Ollama, Codex, OpenCode Go, and Google Antigravity (Gemini / Gemini 4 Argon) providers:

- **Server** (k8s Deployment): Fetches usage data from all providers, normalizes into unified readings, stores in SQLite, serves via authenticated FastAPI endpoint. Also serves `/dashboard`, an unauthenticated mobile-friendly HTML view (private-network use; shows nothing beyond what the display shows — `/readings` keeps bearer auth)
- **Clients**: The touch GUI polls the server API and uses colour/threshold + countdown logic from `client/format.py`. **Touch GUI** (`usage-dashboard-gui`, `client/gui.py`) — the primary target: a fullscreen pygame app for a **Pi 4B + Touch Display 2** (720×1280), run under a minimal X server (`xinit`+`xrandr`), *not* bare KMS/DRM (which presents black on this panel). Optional scheduled backlight-sleep + tap-to-wake (`BACKLIGHT_SLEEP`/`UNIT_ID`, server `/schedule`) and a tap-the-status-line overlay: unit diagnostics on the left (`client/diagnostics.py` — hostname/IPs, server, running commit, updater health read from the two status files `deploy/pi/update.sh` writes under the state dir) + brightness `+`/`-` on the right (`BRIGHTNESS_STEPS`, persisted to `BRIGHTNESS_STATE_FILE`; `client/brightness.py`). See `deploy/pi/` for the install + auto-update tooling. Off-peak windows (`shared/offpeak.py`) drive display hints: the z.ai tile title tints green off-peak / orange during peak hours, with a countdown to the next boundary

Key modules:
- `src/usage_dashboard/server/capacity.py` — Read-only account-capacity projection
  for `/api/v1/agent/capacity`; see `docs/agent-api.md`. It evaluates cached
  observations only. The optional `AGENT_API_KEY` cannot refresh providers or
  access operator endpoints. `usage-dashboard capacity` is the thin JSON client.
- `src/usage_dashboard/shared/models.py` — Normalized reading schema (Provider enum, Reading dataclass)
- `src/usage_dashboard/server/` — Fetchers (Claude, z.ai, Ollama, Codex, OpenCode Go, Antigravity), SQLite DB, API, scheduler
- `src/usage_dashboard/server/codex_app_server.py` — client for the official `codex app-server` (JSONL over stdio). **Protocol facts in its docstring were verified against a real binary, not docs** — keep it that way. **One long-lived child** (`persistent=True`) — not one per fetch. Latency would allow per-fetch (~0.7s vs a 300s poll), but each *start* leaks ~29 kB of uncheckpointed SQLite WAL plus a `.tmp/git-*` dir into `CODEX_HOME`: ~8.3 MB/day, which fills the 1 GiB PVC — and the readings DB with it — in ~4 months. Growth is per-start, not per-request. Resident cost is ~92 MB RSS in production (plugins disabled). Plugins are disabled in the default args because an authenticated App Server otherwise downloads ~50 MB of plugin catalog and Office templates this client can never reach (55.9 MB → 3.1 MB). Never bound a read with `select()` here: the child writes notifications and responses together, and `select()` cannot see lines already in Python's buffer
- `src/usage_dashboard/server/fetch_antigravity.py` — Google Antigravity via the official `agy` CLI (Plan 007): a **per-fetch** subprocess running the documented zero-turn `agy -p /usage --output-format json`. Facts in its docstring were **verified against agy 1.4.12, not docs**. Load-bearing flags: `--log-file /dev/null` (otherwise a new ~34 kB log per run, never pruned per run: ~10 MB/day; a fixed path *appends*), `AGY_CLI_DISABLE_AUTO_UPDATE=true` (`1` is silently ignored), `--disable-slash-commands=false` plus a `num_turns == 0` check (a saved setting can turn `/usage` into a model prompt). The child gets a minimal env allowlist, never the pod's secrets. Signed out, the CLI blocks 60 s on a paste prompt, so the fetch kills it on the prompt and reports an auth failure. Untouched buckets report a sliding "now + window" reset, which is dropped so the idle ladder can widen
- `src/usage_dashboard/claude_credentials.py` — quarantined parser for Claude Code's `.credentials.json`. Fails closed and names the installed CLI version; it is the only place that knows that (undocumented) schema
- `src/usage_dashboard/server/claude_profile.py` — Claude on the CLI ownership model (Plan 009). Each account has a persistent `CLAUDE_CONFIG_DIR` (`/data/claude-personal`, `/data/claude-work`); the fetcher reads the access token from the CLI's file per poll and **never refreshes**. At/near expiry or on a 401 it runs the zero-turn `claude -p /usage --output-format json --no-session-persistence` once (the CLI refreshes, rotates, rewrites atomically) and re-reads. Facts in its docstring were **verified against Claude Code 2.1.276 in the pod, not docs**: `claude auth status` does NOT refresh; `--bare` disables OAuth; `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` breaks `/usage`; a signed-out CLI also "succeeds", so the trigger's verdict is the re-read file, never its output. Throwaway `HOME` per run (~6 kB cache otherwise accumulates); `num_turns == 0` enforced
- `src/usage_dashboard/server/cli_home.py` — shared one-owner lock + staging swap for CLI state dirs (Antigravity `HOME`, Claude `CLAUDE_CONFIG_DIR`)
- `src/usage_dashboard/client/` — HTTP fetcher with adaptive refresh, pygame touch GUI
- `src/usage_dashboard/deploy/` — `redeploy.py`: opt-in self-redeploy of the Pi's installer-managed components (units/scripts) from the pulled checkout (`AUTO_REDEPLOY=1`); driven by `deploy/pi/update.sh` via the root `usage-dashboard-redeploy` helper. Content-addressed + atomic-write + unit-verify + GUI rollback
- `k8s/` — Kubernetes manifests for deployment
- `docs/spec.md` — Full specification with acceptance criteria (AC-01 through AC-16)

## Build / test / lint

```bash
uv venv && uv pip install -e ".[dev]"
.venv/bin/pytest -q
.venv/bin/ruff check .
.venv/bin/mypy src
```

## Provider authentication (Plan 005)

The dashboard implements **no OAuth flow of its own**. Enrolment happens inside
the server pod, via each vendor's official CLI (both pinned into the image):

- `usage-dashboard login codex` — device-code login against the official App
  Server. Codex owns the tokens under `CODEX_HOME` (`/data/codex`). Nothing here
  mints, stores or refreshes an OpenAI token. Never run two App Server processes
  against one `CODEX_HOME`.
- `usage-dashboard login claude --account personal|work` — Plan 009: runs the
  official Claude Code login in a **staging** sibling of the account's
  persistent `CLAUDE_CONFIG_DIR`, verifies scope + a live usage read, then swaps
  it into place (`cli_home.install_home`). The profile **stays** — it is the
  credential, and the pod's CLI is the family's one refresher. (Plan 005 did the
  opposite: imported into the token store and deleted the profile, making the
  dashboard the refresher; that broke on 2026-11-07 when the token endpoint
  began requiring `client_id`.) Never copy a desktop Claude credential in.

`/data/tokens.json` holds only scraped cookies and the OpenCode workspace id. A
leftover pre-009 Claude entry is never used. Without a profile it keeps the
account configured ("login required"). With one, startup deletes it only after
the CLI has rotated the refresh token, never before, since until then it is the
last good copy (`scripts/migrate_claude_store_to_profile.py` was the one-off
upgrade, run after the rollout).
The token store takes an advisory file lock because enrolment mutates it from a
second process, and it fails closed on corrupt content rather than replacing it.

## Browser enrolment pane (Plan 006)

`/login` (internal ingress only) drives the same ceremonies over HTTP:
`/internal/v1/login/*` is INTERNAL_ONLY and bearer-gated — it mints
credentials, so it is deliberately not under the externally-routed `/api`.
Claude runs the CLI on a PTY and streams the transcript (token-shaped output
redacted); Codex surfaces the device-code URL/code and pauses the runtime App
Server for the ceremony (`scheduler.pause_codex`/`resume_codex` — one
CODEX_HOME owner, always); ollama/opencode verify-then-store a pasted session
cookie (plus the OpenCode `wrk_…` workspace id, now store-side metadata).
After any successful enrolment the scheduler adopts the new credential
in-memory (`update_credentials`) and fetches — no rollout restart needed.
`kubectl exec` remains the fallback path.

Antigravity (Plan 007) is the Claude interaction on the Codex ownership model:
`login antigravity` runs the official `agy` sign-in (Google URL → paste the
code within its **fixed 60 s** window) inside a **staging** `HOME` beside
`/data/antigravity`. The same run answers `/usage`, so it doubles as the
verification, and only then is the staging dir renamed into place (file lock
shared with the fetcher). A failed, timed-out or cancelled ceremony is deleted
and never displaces a working login. The pane lifts the Google link into
`verification_url` (an anchored Google-OAuth match, so ceremony output can't
steer the button elsewhere) and shows a countdown. Enabled by `ANTIGRAVITY_MODE=cli`; never copy a desktop token in.

Claude usage remains an **unsupported** dependency (undocumented
`GET /api/oauth/usage` plus reading that credential file); Codex usage is
supported. Claude token *refresh* is no longer ours: the CLI owns it (Plan 009).

## Hard rules

- **Spec acceptance criteria are the boundary.** Don't add features beyond the spec without a tracked breadcrumb or plan entry.
- **Don't reintroduce an OpenAI OAuth surface.** A test asserts no runtime string in `src/` contains the Codex client id, `auth.openai.com`, `codex_cli_rs` or `backend-api/wham/usage`.
- **Don't reintroduce a Claude token refresh.** The official CLI is the only refresher (Plan 009). A test asserts no runtime string in `src/` contains the Claude Code client id, `oauth/token`, `grant_type` or `refresh_token` (token store excepted). Nothing in `src/` writes `.credentials.json` either.

## Work items / breadcrumbs

Tracking lives in the **agent-notes** DB (the canonical store), not the
`breadcrumbs/` dir (which is legacy scaffold, empty, and safe to delete). Use the
CLI, resolving the project by path:

```bash
agent-notes orient --path .                 # open work items, recent changes, memories
agent-notes work-item find --path .         # list/search work items
agent-notes work-item file  --path . --title "…" --type bug --severity medium
agent-notes work-item get   WI-XXX --path . --with-body
agent-notes work-item close WI-XXX --path .
```

Don't add features beyond the spec without a tracked work item or `plans/` entry.
