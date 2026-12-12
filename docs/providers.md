# Providers & Sources

Every source separates **usage**, **quota**, **reported charges**, **credentials** and **mutation risk**. Local readers are read-only (`mode=ro` + `PRAGMA query_only=ON` for SQLite, read-only opens for JSONL and logs). myBurnRate never modifies another tool's files and never reads, reuses or refreshes Claude's sign-in.

Paths use Windows conventions (`~` is `%USERPROFILE%`).

## Connecting sources

Configure sources, quota switches and API keys in **Settings → Sources** (or the first-run scan), or via `/api/connections`. Setup is optional and can be reopened anytime.

1. Choose **Auto-detect (recommended)** or **Choose manually**.
2. Review the detected location, capabilities and bounded verification result.
3. Click **Connect** (or **Connect selected**). Changes apply on the next collection cycle, no restart.
4. Manage a saved binding with **Recheck**, **Change location**, **Disable** or **Reconnect**. Disabling never deletes recorded history, harness files or external keys.

Auto-detect runs only on request, on the computer running myBurnRate, without scanning drives, reading credentials or launching commands. Manual paths accept absolute or `~/` paths; uploads, URLs, network shares, device paths and wildcards are rejected, and symlinks escaping the approved root are skipped. Verification checks existence, permissions, expected shape and a bounded sample (at most 3 files, 256 directory entries). `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `GROK_HOME` and `XDG_DATA_HOME` take precedence as externally managed locations.

### Default vs. custom local locations

| Source | Accepted locations | Default location gives | Custom location gives |
| --- | --- | --- | --- |
| Codex | `~/.codex`, `sessions`, `archived_sessions`, or a `.jsonl` or `.jsonl.zst` file | Usage, activity, weekly quota | Usage only |
| Claude Code | `~/.claude`, `projects`, `transcripts`, or a `.jsonl` file | Usage, activity, cached plan quota | Usage only |
| OpenCode | `~/.local/share/opencode`, `opencode*.db`, or `storage/message` JSON | Usage, Z.AI / Go quota | Usage only |
| ZCode | `~/.zcode`, `cli/db/db.sqlite`, or `projects` transcripts | Usage, activity, shared Z.AI quota | Usage only |
| Grok Build *(experimental)* | `~/.grok`, `unified.jsonl`, or session `updates.jsonl` / `signals.json` | Usage, activity, weekly quota | Usage only |
| Traycer *(experimental)* | `~/.traycer`, `host/epic-state`, or `chat.db` | Usage, activity | Usage only |
| Antigravity *(experimental)* | Localhost RPC + T3 Code ACP (`~/.t3/.../antigravity-acp/conversations/*.db`), or manual cache | Usage, activity, quota via RPC; T3 ACP usage even when desktop IDE is closed | Usage only (cache replaces RPC) |
| GitHub Copilot CLI *(experimental)* | `~/.copilot`, `session-state`, or `events.jsonl` | Per-call usage + metered nano-AIU cost | Usage only |
| Qoder *(experimental)* | `~/.qoder`, `projects`, or a `.jsonl` file | Token-bearing & credit-only usage (`$20 / 1,500 credits` list rate) | Usage only |
| MiniMax Agent *(experimental)* | `~/.minimax`, or `v2/sqlite/runtime-state.sqlite` | Per-call token usage (`local_runtime_token_usage`) | Usage only |

A **custom** or disabled binding suppresses the default-profile quota and activity readers, so another profile's readings are never mixed in.

### Connecting documented provider APIs

**Settings → Sources → Add provider API** takes official read-only reporting keys, never consumer logins:

| Connection | Credential | Capability | Reference |
| --- | --- | --- | --- |
| OpenAI Admin | Org Admin key (`OPENAI_ADMIN_KEY`) | Org usage + reported charges | [OpenAI Admin API](https://platform.openai.com/docs/api-reference/admin-api-keys) |
| Anthropic Admin | Console Org Admin key (`ANTHROPIC_ADMIN_KEY`) | Org usage + reported charges | [Anthropic Usage & Cost](https://platform.claude.com/docs/en/manage-claude/usage-cost-api) |
| OpenRouter | **Management** key (`OPENROUTER_MANAGEMENT_KEY`) | Prepaid USD balance | [OpenRouter Credits](https://openrouter.ai/docs/api/api-reference/credits/get-remaining-credits) |
| DeepSeek | API key (`DEEPSEEK_BALANCE_KEY`) | Prepaid USD balance (CNY-only reports unavailable) | [DeepSeek Balance](https://api-docs.deepseek.com/api/get-user-balance) |

**Test and connect** makes at most two bounded requests to the fixed official endpoint: no inference, redirects, history pagination or auth retries. Keys entered in the app live only in the OS credential store (Credential Manager, Keychain or Secret Service); SQLite holds opaque references. Credential-bearing clients use 15–30 s timeouts, `trust_env=False` and `follow_redirects=False`.

## Check what was counted

Open **Diagnostics → What was counted?** for seven days of usage on this computer. Each source shows its latest check and recorded event, incomplete readings and any models awaiting a rate. The last update counts rows changed by the latest retained batch for that source, across its profiles. Repricing alone does not count. Older runs cannot supply this figure. For Copilot and Qoder, the last changed-file read also separates new and corrected calls, repeated observations, and previously stored duplicates removed. These read counts cover the files parsed in that pass. They are separate from the seven-day event totals. Claude shows a breakdown of historical read issues as files are parsed. Older counts may be unclassified until the next read.

Qoder can supply original and billed credits separately on the same call at the same time. Conflicting readings leave the billed amount unknown until a later complete measurement arrives. The list value remains available.

For a read-only preview, use the following commands. They never start collection, reprice history or push data. Use `--database` to specify a different existing tracker database.

```powershell
burnrate coverage --days 7
burnrate coverage --compare-source codex --location "~/.codex"
burnrate coverage --compare-source claude --location "~/.claude/projects"
burnrate coverage --compare-source copilot --location "~/.copilot/session-state"
burnrate coverage --compare-source qoder --location "~/.qoder/projects"
```

The date window applies to the local totals and pricing preview. The optional comparison examines the selected default profile's files across dates. It stops after a bounded scan and reports `limited` when it cannot cover everything. Unmatched transcript identities are candidates for review. Unsupported origins, historic IDs and sessions without reported usage can prevent a match. Keep organization feeds and synced computers separate when reconciling a provider statement.

The default Codex home includes active and archived sessions. Selecting a single file or subfolder limits collection to that selection. Packed copies use the same event identities as plain JSONL. The decoder limits each archive to a 64 MiB window, 32 MiB per line and 1 GiB of decoded data. Incomplete or oversized archives are retried without storing a partial prefix.

For Copilot CLI, an itemized token count takes precedence for its class. Missing classes can be filled from the same call's top-level measurements. The metered charge remains separate. Qoder shows list credits and billed credits separately when available. A missing billing flag stays unknown. A promotion with an explicit non-billable flag has zero billed credits. A call with tokens and credit evidence is valued only once.

## Supported sources matrix

**Supported** = official local files. **Experimental** = undocumented files, localhost RPC or CLI; each fails independently. **Opt-in official** = vendor API, skipped until you add a key.

| Source | Stability | Interface | Network host | Usage & spend | Quota / balance |
| --- | --- | --- | --- | --- | --- |
| **Codex Desktop** | Supported | `~\.codex\sessions\**\*.jsonl`, `state_5.sqlite`, `thread_history_1.sqlite` | None | Per-turn tokens exact; spend `exact` when card is `exact` | Weekly `pct` + reset from verified `limit_id=codex` (6 h freshness) |
| **Claude Code** | Supported (quota experimental) | `~\.claude\projects\**\*.jsonl`; quota from `.claude.json` cache, Claude Desktop `plan-usage-history.json` or Traycer CLI | None | Per-request tokens exact (incl. 5m/1h cache writes); spend `exact` | 5h + weekly `pct` (resets from cache or Traycer; Desktop history has none) |
| **OpenCode** | Supported | `~\.local\share\opencode\opencode.db` (v1/v2 `session_v2`+`session_message`, legacy JSON) and extra profiles (`~\.opencode-*`) | `api.z.ai` (if Z.AI quota on) | Granular tokens (project from `session_v2`/`session`; OpenRouter/DeepSeek/Go add separate reasoning); spend `derived` | Shared Z.AI 5h + weekly `credits` |
| **ZCode** | Supported | `~\.zcode\cli\db\db.sqlite` (`model_usage`, `turn_usage`), `.zcode/projects` | Shares Z.AI quota | Per-request tokens exact; spend `derived` | Shared Z.AI 5h + weekly `credits` |
| **OpenCode Go** | Experimental (default on) | `opencode.db` (`providerID=opencode-go`) + OpenCode credential store (read-only) | `opencode.ai` (`/zen/go/v1/usage`) | Per-message tokens (reasoning added to output); `derived` | 5h + weekly + monthly `pct` + reset (no card without Go plan) |
| **Muse Code** | Experimental (default on) | Local Muse files + `~/.config/muse/auth.json` | `api.meta.ai` (`/muse-code/key`) | Local tokens; `derived` (`pricing/meta.yaml`) | 5h + weekly `pct` + reset |
| **Grok Build CLI** | Experimental (default on) | `~\.grok\logs\unified.jsonl`, session `updates.jsonl`, `active_sessions.json` | None (Traycer CLI fallback) | Per-call / completed-turn tokens exact; `costUsdTicks` or `derived` | Weekly `pct` + reset (15 min local freshness) |
| **Google Antigravity** | Experimental (default on) | `%APPDATA%\Antigravity\logs\main.log` (port + ephemeral CSRF) and T3 Code ACP `~\.t3\userdata\providers\antigravity\*\antigravity-acp\conversations\*.db` | `https://127.0.0.1:<port>/` gRPC-Web (none for T3 ACP SQLite) | Generator tokens exact; `derived` (`pricing/google.yaml`); T3 ACP uses distinct `antigravity-acp:` IDs | Gemini + 3P 5h & weekly `pct` |
| **GitHub Copilot CLI** | Experimental (default on) | `~\.copilot\session-state\**\events.jsonl` (`session.start` + `session.usage_record`) | None | Per-call tokens exact; metered `totalNanoAiu / 1e11` USD or `derived` (`pricing/copilot.yaml`) | None |
| **Qoder** | Experimental (default on) | `~\.qoder\projects\**\*.jsonl` (deduplicated by `sessionId` + `request_id`/`message.id`) | None | Direct tokens (`derived` card) or credit-only rows (`original_credits × $20/1,500` derived list value; `billable` tracked separately) | None |
| **MiniMax Agent** | Experimental (default on) | `~\.minimax\v2\sqlite\runtime-state.sqlite` (`local_runtime_token_usage` + `local_runtime_sessions`) | None | Per-call tokens exact; `derived` (`pricing/openrouter.yaml` MiniMax list rates) | None |
| **Traycer** | Experimental (default on) | `~\.traycer\host\epic-state\**\chat\chat.db`, `app-assets.db`, optional `traycer.exe` | None (local CLI spawn) | OpenRouter & historical Grok projections only | Activity + fallback Claude/Grok limits |
| **OpenRouter** | Opt-in official (balance); usage via Traycer | Traycer `chat.db`; balance via Management key | `openrouter.ai` (`/api/v1/credits`) | Tokens via Traycer; provider cost or `derived` | Prepaid USD (`is_payg=1`, no invented cap) + runway |
| **DeepSeek** | Opt-in official | Connected API key | `api.deepseek.com` (`/user/balance`) | None | Prepaid USD (`is_payg=1`) + runway |
| **OpenAI Admin** | Opt-in official | Connected Org Admin key | `api.openai.com` (`/v1/organization/usage/completions`, `/costs`) | Exact org tokens + reported charges (7-day UTC revisit) | None |
| **Anthropic Admin** | Opt-in official | Connected Org Admin key | `api.anthropic.com` (`/v1/organizations/usage_report/messages`, `/cost_report`, `/me`) | Exact org tokens + reported charges (7-day UTC revisit) | None |
| **Direct xAI / Requesty** | **Not connected** | None | None | Not ingested (Requesty is never a rate authority) | Unavailable by design |

**Retired — Cursor:** no longer collected (its usage duplicates SuperGrok). On first run each database saves a verified backup to `backups/pre-cursor-removal-*.db` before removing Cursor rows, and hubs ignore Cursor rows from older spokes.

## Multiple accounts, profiles & balances

**Claude Code accounts.** Give a second account its own `CLAUDE_CONFIG_DIR` (for example `~\.claude-work`). `~/.claude-*` profiles (plus directories in `BURNRATE_CLAUDE_ACCOUNT_DIRS`, `;`-separated on Windows) are discovered and shown as separate cards (**Claude Code · Work**).

- Profiles signed in to the same account as the default lane are deduplicated; email addresses are never shown.
- A Traycer-managed profile of the same account (`~/.traycer/host/harness-accounts/claude-code`, or roots in `BURNRATE_CLAUDE_HARNESS_DIRS`) is also read, and the newest valid cached reading wins so an idle folder never freezes the meter.
- Transcripts in shared `~/.claude/projects` are attributed to the matching account through that profile's `session-env/<sessionId>` markers (created by a Claude `SessionStart` hook). Sub-agent transcripts follow the session that started them.

**Claude reading age.** The meter is whatever Claude Code, Claude Desktop or Traycer last fetched, cached for up to seven days with its real timestamp.

- The card shows its age (`last reading 3m ago`; `reading age unknown` for older records or computers on an older version), and each bar's tooltip does too.
- A reading over 24 hours old on a tool used in the last five minutes gets an `Old reading` warning, and Diagnostics lists the meter as held. (A day, because Claude Code often goes 30+ minutes without refreshing while in use.) An idle tool's reading just ages.
- On a hub, the reading taken last wins once every computer reading that limit is updated; until then the row polled last is shown.

**OpenCode profiles.** Start OpenCode with a separate `XDG_DATA_HOME` (for example `~\.opencode-work`, or directories in `BURNRATE_OPENCODE_PROFILE_DIRS`); each Console account becomes its own Go lane with separate quota polling (`BURNRATE_ENABLE_OPENCODE_GO_QUOTA`). Usage is grouped by the provider recorded on each request (**OpenCode · Isoquant**, Z.AI Coding Plan, OpenCode Go); a shared model name never merges providers. Legacy cumulative records without clear provider evidence stay as **OpenCode · Unknown provider** or **OpenCode · Go (profile unknown)** until message records refine them.

**Pay-as-you-go balances.** OpenRouter and DeepSeek cards show remaining prepaid USD, never a fake percentage. After a day of hourly snapshots the card estimates **runway** (*about 12 days at your current spend*) from the last 14 days, ignoring top-ups.

## Double-count & attribution rules

| Pair | Rule |
| --- | --- |
| Codex Desktop vs. Traycer | Local ingest accepts known Codex CLI/Desktop originators; Traycer-launched Codex is excluded from `traycer_local`. |
| OpenCode vs. Traycer OpenRouter | OpenCode skips `providerID=traycer-openrouter`; Traycer is the per-turn authority. |
| Grok Build vs. Traycer Grok | Native `unified.jsonl` wins from the earlier of the log head and the earliest persisted `grok_local` timestamp; older Traycer rows stay, overlapping newer ones are skipped. |
| Grok calls vs. completed turns | Calls fold into a completed `updates.jsonl` turn only when timing places them inside it and token components reconcile. |
| OpenCode vs. ZCode quota | One shared Z.AI Coding Plan card (`provider_key=opencode`). |
| Reasoning tokens | Detail only when the harness already includes them in output (Claude, Codex, Grok, Antigravity, Copilot CLI); added to output only when reported separately (OpenCode Go, DeepSeek API, OpenRouter in OpenCode). |
| Antigravity IDE vs. T3 ACP | IDE RPC events use `antigravity-local:` IDs; T3 Code Antigravity ACP conversation DBs use distinct `antigravity-acp:` IDs so neither collides with the other. |
| Copilot CLI usage vs. shutdown | Per-call `session.usage_record` events are ingested immediately by `(sourceSessionId, sequence)`; `session.shutdown` summaries are skipped to prevent double-counting. |
| Qoder streaming & credits | Repeated assistant frames deduplicate by `(sessionId, request_id)` / `message.id`. Credit-only proxied calls (`qmodel_latest`, `mmodel_latest`, `xmodel`) are accepted without quarantine and valued at `$20 / 1,500 credits` list rate. |
| Organization admin streams | Combined across computers only when the organization ID matches; kept apart from personal sessions. If a pass does not confirm the organization, buckets go to the one last confirmed for that key, or the pass is retried; a bucket is never stored twice. |

## Optional Claude status-line snapshot

Claude Code's [status line](https://code.claude.com/docs/en/statusline) exposes `rate_limits.five_hour` and `rate_limits.seven_day`. To use it instead of cached plan files, set `BURNRATE_ENABLE_CLAUDE_STATUSLINE=1` in both processes and point Claude's status-line command at:

```text
<python> -m spend_app.claude_statusline --database "C:\path\to\BURNRATE\spend.sqlite3"
```

The helper never opens SQLite: it keeps only allowlisted rate-limit metadata from bounded stdin and writes it atomically to the adjacent `snapshots` folder. Snapshots expire after 15 minutes or at reset.

## Per-source behavior & live-session rules

- **Live sessions.** An open editor or idle shell is never live. Codex: active non-archived thread (`completed_at IS NULL`, updated within 6 h). Claude: trailing `user` event without a terminal assistant `stop_reason`. Grok: running PID **and** session-folder activity within 5 min. ZCode: `turn_usage.status='running'`. Antigravity: `BUSY`/`RUNNING`. Traycer: `turn.started` + active CLI (15 s cache, or 90 s lifecycle fallback; `turn.stopped` without usage is diagnostics-only `no_data`).
- **Codex.** The Limits card shows the default profile's saved `config.toml` speed (`Standard`, `Fast`, `Ultrafast`) without changing historical pricing. Quota accepts only explicit `limit_id=codex` 10,080-minute weekly snapshots; model-specific pools and snapshots older than 6 hours or past reset become unavailable.
- **Traycer CLI.** `traycer.exe agent profile-rate-limits|list` runs hidden with a 15-minute failure circuit breaker; disable with `BURNRATE_ENABLE_TRAYCER_CLI=0`.
- **Antigravity.** The localhost call (`verify=False` on `127.0.0.1`) keeps only model, timing, opaque IDs and numeric usage. See [privacy.md](privacy.md).

myBurnRate is not affiliated with these vendors; interfaces change and experimental lanes can fail independently.
