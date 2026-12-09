# Privacy

BURNRATE is local-first. The listener binds to `127.0.0.1`. Quota meters can read existing sign-ins and contact the provider when their switch is on. Pairing a computer enables metadata sync to the hub you configure. This page is the disclosure; [providers.md](providers.md) has hosts and file patterns.

## What SQLite stores

Column-level, in the BURNRATE database only:

| Kind | Fields |
| --- | --- |
| Identity | `source`, `tool_key`, `model_key`, opaque `session_id` / `raw_id`, project **name** (folder basename) |
| Live cards | `agent_runs.name` may hold a harness session title on the originating computer; a paired hub stores the fixed tool label |
| Time | `occurred_at`, `ingested_at`, quota `resets_at`, session start/end |
| Tokens | `input_tokens`, `cached_input_tokens`, `cache_write_tokens`, `cache_write_1h_tokens`, `output_tokens`, optional `reasoning_tokens`, `unclassified_tokens` |
| Money | optional `cost_usd`, YAML `computed_cost_usd`, `is_exact`, subscription amounts you entered |
| Coverage | `telemetry_complete`, priced/unpriced flags, gap issue codes |
| Quota | `used`, `allowance`, `unit`, `pct`, `is_payg`; NULL when unknown |
| Operations | ingest `status`, redacted `error`, event counts |
| Hub access | Owner account, password and credential hashes, paired computers, audit action/target/outcome, caller address for relevant audit events |

## What a paired computer sends to its hub

| Data | Fields |
| --- | --- |
| Computer | Display name (may start as the host name), OS label, persistent device ID |
| Usage and sessions | Source, tool, model, project/folder name, opaque event and session IDs, times, token counts, coverage flags, reported or calculated costs |
| Activity | Opaque run ID, fixed tool label, model, state, start/last-seen times |
| Provider billing | Provider/organization and bucket identifiers, project/model/line item, period, amount, reported time |
| Quotas | Provider, limit, label, used/allowed, unit, percentage, pay-as-you-go flag, reset and poll times, reading source |
| Sync progress | Journal positions and proofs, including event IDs for acknowledging changes or deletions |
| Account and plan actions | Sign-in or registration inputs (HTTPS, to the selected hub); plan IDs, names, dates, amounts, cadence and terms during owner plan sync |

Session titles stay in the desktop's local activity store. An upgraded hub replaces titles received from older desktops and cleans its active database; existing backup archives follow their own retention.

## What is excluded from usage records and sync

- Prompts, responses, reasoning text, diffs, attachments; tool names with arguments or results
- File contents, source code, clipboard
- Environment variables, `.env` values, API keys, OAuth refresh tokens, CSRF tokens
- Raw admin API bodies, trajectory JSON, Composer documents
- Credential-shaped strings (`bearer`, `basic`, `sk-…`, `x-api-key`, `Authorization`, `zai_…`, `xai-…`, `or-v1-…`, JWTs) are stripped before `ingest_runs.error` is written

Some adapters parse a larger record in memory (a Claude JSONL line, a Traycer projection, an Antigravity trajectory) and keep only the metadata above.

## Local file access

Harness stores are read-only: SQLite via `file:<path>?mode=ro` plus `PRAGMA query_only=ON` (also the Claude, OpenCode, quota and saved-profile readers, pricing audit and subscription-upgrade reader); JSONL, logs and CSV opened for read. Nothing is written to Codex, Claude, OpenCode, ZCode, Grok, Traycer or Antigravity files.

Discovery reads only metadata: Claude account IDs, plan tiers and cached usage from `.claude.json` (never sign-in tokens or credential files); Codex `tokens.account_id` from `~/.codex*/auth.json`; OpenCode `opencode.db` / `auth.json` key metadata, hashed with an install-scoped HMAC-SHA256 key and never shown in API JSON. Claude meters come from cached plan usage or the Traycer CLI.

The Traycer CLI (`profile-rate-limits`, `agent list`) is a local process spawn that captures stdout JSON and feeds no prompts. Its internal side effects are outside BURNRATE's control; it is **experimental** and off with `BURNRATE_ENABLE_TRAYCER_CLI=0`.

## Network

Z.AI, OpenCode Go and Muse quota meters are on by default, each with its own switch in Sources or the per-user `.env`; reused-sign-in meters need an existing local sign-in. Other lanes need their own configuration or a running local tool.

| When | Host | Credential |
| --- | --- | --- |
| `OPENAI_ADMIN_KEY` set | `api.openai.com` | Bearer admin key |
| `ANTHROPIC_ADMIN_KEY` set | `api.anthropic.com` | `x-api-key` |
| `OPENROUTER_MANAGEMENT_KEY` set | `openrouter.ai` | dedicated management key |
| DeepSeek balance account connected or `DEEPSEEK_BALANCE_KEY` set | `api.deepseek.com` | dedicated balance key |
| Z.AI quota enabled by default with `BURNRATE_ENABLE_ZAI_QUOTA` | `api.z.ai` | existing Coding Plan key found in OpenCode/ZCode, `~/.config/glm-acp-agent/credentials.json`, or `Z_AI_API_KEY` |
| OpenCode Go quota enabled by default with `BURNRATE_ENABLE_OPENCODE_GO_QUOTA` | `opencode.ai` | OpenCode Console key from the selected profile |
| Muse quota enabled by default with `BURNRATE_ENABLE_MUSE_QUOTA` | `api.meta.ai` (`POST /muse-code/key` every 30–300s) | saved Muse Code session (`~/.config/muse/auth.json`) |
| Antigravity running (experimental) | `127.0.0.1` over HTTPS on its local language-server port | ephemeral localhost CSRF |
| Traycer installed and `BURNRATE_ENABLE_TRAYCER_CLI` not `0` | Local Traycer CLI process | Traycer manages its own sign-in |
| Hub paired or sign-in requested | The HTTPS origin of your configured hub | Machine bearer for sync; owner credentials for account actions |
| Native update checks and release asset downloads | `github.com`, `objects.githubusercontent.com`, `release-assets.githubusercontent.com` | Release requests and app version identifier |

Empty admin keys skip with a named reason, exit 0 and are never logged. Credential-bearing clients set `trust_env=False` so `HTTP_PROXY` cannot redirect secrets. BURNRATE never posts prompts or chat completions to a model endpoint.

## Update checks (native app)

- **Who checks.** Only a copy installed with `myBurnRate_<version>_x64-setup.exe` checks on its own, about a minute after start and daily. Portable zip, source install, `--demo` and the smoke test contact GitHub only if you press **Check for updates** in Settings → General.
- **What is sent.** An HTTPS `GET` of `https://github.com/kamol-nazarov/myBurnRate/releases/latest/download/native-latest.json` (redirected to GitHub's release-asset host) with only the header `User-Agent: BURNRATE/<app version>`. GitHub sees your IP as for any web request.
- **Installing is separate.** Nothing is downloaded or run until you click **Install & restart**. The installer is checked (size, SHA-256, signature against a key built into the app, and for a signed app the publisher's Authenticode signature) before it starts.
- **Turn it off.** `BURNRATE_NO_UPDATE_CHECK=1` stops all update contact, automatic or manual.

## Bind and browser

- Listener: `127.0.0.1:17331`, never `0.0.0.0`. No third-party analytics, Google Fonts CDN, or browser calls to provider APIs.
- CSP (`default-src 'none'`) and standard security headers are on; no HTML is served over HTTP. The desktop app reads persisted SQLite (or the hub's copy on a paired spoke), not live probes; only explicit refresh actions poll quota collectors.

Tailscale Serve is an operator choice, never enabled by BURNRATE; Funnel is not a feature. See [self-hosting.md](self-hosting.md#with-tailscale-serve-instead-of-caddy).

## Credentials

| Rule | Detail |
| --- | --- |
| Provider keys | In-app keys use the OS credential store; keys in the per-user `.env` stay plaintext there |
| Paired credentials | Machine token and owner session live in the OS credential store and go only to their issuing hub origin |
| Never in SQLite | Not in `usage_events`, `quotas` or `ingest_runs` |
| Never in API JSON | Including `/api/spend/limits` errors (redacted) |
| Never in doctor output | Secrets are not echoed |
| OpenRouter | Inference key ≠ `OPENROUTER_MANAGEMENT_KEY` |
| Claude | Cached plan usage and account metadata, Desktop history and the Traycer CLI; sign-in tokens and credential files are outside the read path |

`GET /api/spend/limits` serves persisted snapshots only; live polling runs in the scheduler or on `POST /api/spend/quotas/refresh`. Local `agent_runs.name` titles pass through `redact()`, non-live (`no_data`) rows expire after 24 hours, and `BURNRATE_HIDE_LOCAL_TITLES=1` stores fixed tool labels locally too.

## How to wipe

1. Stop BURNRATE (the `burnrate` process, or `scripts/stop-burnrate.ps1` / `scripts/uninstall-burnrate.ps1`).
2. Run `burnrate wipe --credentials --data --yes`. It deletes BURNRATE-owned Credential Manager / Keychain secrets, the local database, `.burnrate-auth\access.key`, logs, backups and `%TEMP%\burnrate-wv2-sessions`.
3. Windows: ticking **Also delete my myBurnRate data** in the uninstaller, or `scripts/uninstall-burnrate.ps1 -PurgeData`, clears those credentials, `%LOCALAPPDATA%\BURNRATE` and the temp sessions. Uninstalling without them keeps your data.
4. Hub, one computer: `burnrate machines delete-data --id <id> --confirm <id>` (or `POST /api/machines/{id}/data/delete`) deletes a revoked computer's usage, sessions, quotas and gaps (`PRAGMA secure_delete = ON` + `VACUUM`); a minimal revocation tombstone stays in `machines.v1`.
   - BURNRATE's own copies in `backups/` (daily `auto-verified-*`, pre-update and pre-repair copies) still hold those rows, so the delete removes them and takes one fresh verified backup; recovery then restores a copy without that data.
   - `--keep-backup` / `keep_backup=true` saves a pre-delete copy to `backups/before-machine-data-delete-*/`. Recovery never reads it, and it stays until retention (newest 5 BURNRATE-made backups) removes it. Without the option, copies kept by earlier deletes are removed too.
   - Not touched: files you put in `backups/` under your own names, `backups/corrupt-*`, and copies elsewhere (your exports, Docker snapshots, cloud snapshot folders); remove those yourself. The output lists any backup that could not be removed. Cloud mode applies the same rule to each user's `backups/` folder.
   - Remove the hub owner account and sessions locally with `burnrate hub delete-owner <email> --yes`.
5. Cloud mode (off until you sign in via Settings): each verified user's metadata lives in an isolated `users/<user_id>/spend.db`. Signup, password reset and email change use 6-digit codes sent via Resend; extra computers pair with one-time 8-character codes (`br_cs_*` / `br_cm_*` tokens in your OS keychain). Deleting your account in Settings (`POST /api/cloud/account/delete`) immediately removes your rows, sessions, machine tokens and database; local usage on your computers is untouched.

Deleting BURNRATE's database does not delete Codex, Claude or other harness history; those files were only read.
