# Plan 012: Ollama usage from the documented `/api/balance` endpoint

**Status:** implemented 2026-12-10
**Depends on:** Plan 005 (token store on the PVC), Plan 006 (enrolment pane)

## Why

The Ollama tile scraped `https://ollama.com/settings` with a pasted WorkOS
browser session cookie. On 2026-12-10 the session died (02:02 UTC) and no
pasted replacement verified: every request was answered `303 → /signin →
signin.ollama.com`. Three defects made that worse than it had to be:

- the fetcher followed the redirect and looked for "signed out" text the
  WorkOS page does not contain, so an expired cookie surfaced as a generic
  "settings page missing usage data" instead of the re-login message;
- the pane forwarded the paste verbatim as the `Cookie:` header, so a bare
  cookie *value* (what devtools shows under `__Secure-session`) was sent with
  no name and could never authenticate;
- `usage-dashboard login ollama` still printed `kubectl patch secret` steps
  from before Plans 005/006.

Ollama now documents a usage endpoint, which makes the scraper unnecessary:

```
GET https://ollama.com/api/balance
Authorization: Bearer <API key from ollama.com/settings/keys>
```

(https://docs.ollama.com/api/balance.md; confirmed live 2026-12-10: 401
without a key.) It returns, under `included`, one of two shapes:

- **legacy plans** (session + weekly limits): `session` / `weekly`, each
  `{remaining_percent, resets_at}` — exactly the two bars the tile shows;
- **current plans** (since the 2026-08-31 pricing change): a monthly dollar
  allowance, `{balance_usd, allowance_usd, period: {from, until}}`.

`purchased.balance_usd` (unexpired bought credit) sits beside it. Rate limit:
10 requests/minute per user, `429` + `Retry-After`.

## Design

- **Credential.** An Ollama API key, the same class as z.ai and Umans: static,
  revocable on its own, no browser, no WorkOS. Source of truth is Vault
  (`homelab/apps/usage-dashboard/server-secrets`, key `ollama-api-key`) →
  ExternalSecret → `OLLAMA_API_KEY`. It seeds the token store under
  `ollama_api` with the existing seed-marker rule, so a key pasted into the
  `/login` pane (verify-then-store, as before) also persists across restarts.
- **Fetcher** (`fetch_ollama.py`, rewritten). One JSON GET, redirects not
  followed. Legacy shape → `session_percent` / `weekly_percent` as *used*
  (`100 − remaining_percent`) with exact `resets_at`, so the coarse-countdown
  tolerance (WI-026) no longer applies to Ollama. Dollar shape → a
  `ScopedLimit("Monthly")` (the OpenCode precedent) at
  `(allowance − balance) / allowance`, reset at `period.until`. Purchased
  credit and the dollar balance go in `detail`. 401/403 → `FetchAuthError`
  ("API key rejected — update ollama-api-key"), 429 → `FetchRateLimitError`
  with `Retry-After`, anything else → `FetchError`.
- **Removed.** The HTML scraper and its parsers, the per-model segment
  breakdown it produced (the API does not expose it; `/api/usage` can group by
  model if it is ever wanted back), `login ollama` (Playwright),
  `OLLAMA_COOKIE` / `ollama-cookie`. A leftover `ollama` cookie entry in
  `tokens.json` is pruned at startup.
- **OpenCode** keeps its cookie scraper (opencode.ai still has no API), but
  gets the fixes the Ollama incident exposed: a pasted cookie is normalised
  (a bare `auth` value, `auth=…`, or a whole `Cookie:` header all work), and
  `login opencode` points at the `/login` pane's OpenCode card instead of the
  pre-Plan-005 `kubectl patch secret` + rollout steps (a pane-stored cookie
  wins over the Secret seed anyway). Its redirect-to-sign-in detection was
  already correct.

## Rollout

1. Merge → image `sha-<short>`.
2. homelab `apps/usage-dashboard/workloads.yaml`: add `OLLAMA_API_KEY` from
   `server-secrets` key `ollama-api-key` (optional), drop `OLLAMA_COOKIE`, pin
   the image.
3. Confirm the tile reads; then delete `ollama-cookie` from the Vault entry.
