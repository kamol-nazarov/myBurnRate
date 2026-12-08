# Providers & Sources

Every source in myBurnRate separates **usage**, **quota**, **reported charges**, **credentials**, and **mutation risk**. All local readers are read-only (`mode=ro` + `PRAGMA query_only=ON` for SQLite; read-only file opens for JSONL and logs). myBurnRate never modifies another tool's files and never reads, reuses, or refreshes Claude's sign-in.

Paths below use Windows conventions (`%USERPROFILE%` is `~`, `%APPDATA%` is typically `~\AppData\Roaming`, `%LOCALAPPDATA%` is typically `~\AppData\Local`).

## Connecting sources

Configure local sources, optional quota switches, and provider API keys in the desktop app (**Settings → Sources**, or the first-run scan) or via `/api/connections`. Setup is optional and can be reopened anytime.

1. Choose **Auto-detect (recommended)** or **Choose manually**.
2. Review the detected location, capabilities, and bounded verification result.
3. Click **Connect** (or **Connect selected**) to save. Changes apply on the next collection cycle without restarting the service.
4. Use **Recheck**, **Change location**, **Disable**, or **Reconnect** to manage a saved binding. Disabling or disconnecting always preserves recorded history and never deletes harness files or revokes external keys.

Auto-detect runs only when requested. It checks known local locations on the **computer running myBurnRate** without scanning drives, reading credentials, or launching commands. Manual paths accept absolute or `~/` paths (spaces and Unicode supported; uploads, URLs, network shares, device paths, and wildcards are rejected; symlinks/junctions escaping the approved root are skipped).

### Default vs. custom local locations

| Source | Accepted local locations | Default location | Custom location |
| --- | --- | --- | --- |
| Codex | `~/.codex`, `sessions`, `archived_sessions`, or a `.jsonl` file | Usage + activity + weekly quota | Usage only |
| Claude Code | `~/.claude`, `projects`, `transcripts`, or a `.jsonl` file | Usage + activity + cached plan quota | Usage only |
| OpenCode | `~/.local/share/opencode`, `opencode*.db`, or `storage/message` JSON | Usage + Z.AI / Go quota | Usage only |
| ZCode | `~/.zcode`, `cli/db/db.sqlite`, or `projects` transcripts | Usage + activity + shared Z.AI quota | Usage only |
| Grok Build *(experimental)* | `~/.grok`, `unified.jsonl`, or session `updates.jsonl` / `signals.json` | Usage + activity + weekly quota | Usage only |
| Traycer *(experimental)* | `~/.traycer`, `host/epic-state`, or `chat.db` | Usage + activity | Usage only |
| Antigravity *(experimental)* | Localhost RPC (default) or manual Tokscale sync cache (`antigravity-cache/sessions` / `.jsonl`) | Usage + activity + quota via RPC | Usage only (cache replaces RPC; never runs producer) |

Connecting a tool's **default** location keeps its activity and plan meters running. Binding a **custom** location grants **usage only** and suppresses default-profile quota/activity readers so readings from another profile are never mixed in. A disabled binding also suppresses them.

Verification inspects existence, read permissions, expected schema/shape, and a bounded sample (at most 3 files and 256 directory entries) without importing full history. Environment overrides (`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `GROK_HOME`, `XDG_DATA_HOME`) take precedence as externally managed locations; myBurnRate never rewrites `.env`.

### Connecting documented provider APIs

Add official reporting keys under **Settings → Sources → Add provider API** (read-only reporting endpoints, never consumer logins):

| Connection | Credential required | Capability | Reference |
| --- | --- | --- | --- |
| OpenAI Admin | Organization Admin API key (`OPENAI_ADMIN_KEY`) | Org API usage + reported charges | [OpenAI Admin API](https://platform.openai.com/docs/api-reference/admin-api-keys) |
| Anthropic Admin | Console Org Admin API key (`ANTHROPIC_ADMIN_KEY`) | Org API usage + reported charges | [Anthropic Usage & Cost](https://platform.claude.com/docs/en/manage-claude/usage-cost-api) |
| OpenRouter | Dedicated **Management** key (`OPENROUTER_MANAGEMENT_KEY`) | Prepaid USD balance only | [OpenRouter Credits](https://openrouter.ai/docs/api/api-reference/credits/get-remaining-credits) |
| DeepSeek | DeepSeek API key (`DEEPSEEK_BALANCE_KEY`) | Prepaid USD balance only (CNY-only reports unavailable) | [DeepSeek Balance](https://api-docs.deepseek.com/api/get-user-balance) |

**Test and connect** makes at most two bounded requests to the fixed official endpoint (no inference, no redirects, no history pagination, no automatic auth retries). Keys entered in the app are stored only in your OS credential store (Windows Credential Manager, macOS Keychain, or Linux Secret Service); SQLite holds only opaque references. Credential-bearing HTTP clients use 15–30 s timeouts, `trust_env=False`, and `follow_redirects=False`.

## Supported sources matrix

Stability labels describe the **interface myBurnRate reads**: **Supported** = official local files; **Experimental** = undocumented local files, localhost RPC, or CLI (each fails independently without affecting other tools); **Opt-in official** = official vendor API skipped until you add a key.

| Source | Stability | Local files / interface | Network host | Usage & spend | Quota / balance |
| --- | --- | --- | --- | --- | --- |
| **Codex Desktop** | Supported | `%USERPROFILE%\.codex\sessions\**\*.jsonl`, `state_5.sqlite`, `thread_history_1.sqlite` | None | Per-turn tokens exact; spend `exact` when card is `exact` | Weekly `pct` + reset from verified `limit_id=codex` telemetry (6 h freshness window) |
| **Claude Code** | Supported (quota experimental) | `%USERPROFILE%\.claude\projects\**\*.jsonl`; quota from `.claude.json` cache, Claude Desktop `plan-usage-history.json`, or Traycer CLI | None | Per-request tokens exact (incl. 5m/1h cache writes); spend `exact` | 5h + weekly `pct` (reset from cache or Traycer; Desktop history has no resets) |
| **OpenCode** | Supported | `%USERPROFILE%\.local\share\opencode\opencode.db` (v1/v2/legacy JSON) | `api.z.ai` (if Z.AI quota enabled) | Granular message / session tokens; spend `derived` | Shared Z.AI 5h + weekly `credits` |
| **ZCode** | Supported | `%USERPROFILE%\.zcode\cli\db\db.sqlite` (`model_usage`, `turn_usage`), `.zcode/projects` | Shares Z.AI quota | Per-request tokens exact; spend `derived` | Shared Z.AI 5h + weekly `credits` |
| **OpenCode Go** | Experimental (on by default) | `opencode.db` (`providerID=opencode-go`) + OpenCode credential store (read-only) | `opencode.ai` (`/zen/go/v1/usage`) | Per-message tokens (reasoning added to output); spend `derived` | 5h + weekly + monthly `pct` + reset (no card without Go plan) |
| **Muse Code** | Experimental (on by default) | Local Muse Code files + `~/.config/muse/auth.json` | `api.meta.ai` (`/muse-code/key`) | Local tokens; spend `derived` (`pricing/meta.yaml`) | 5h + weekly `pct` + reset |
| **Grok Build CLI** | Experimental (on by default) | `%USERPROFILE%\.grok\logs\unified.jsonl`, session `updates.jsonl`, `active_sessions.json` | None (Traycer CLI fallback) | Per-call / completed-turn tokens exact; `costUsdTicks` or `derived` | Weekly `pct` + reset (15 min local freshness; older snapshots become unavailable) |
| **Google Antigravity** | Experimental (on by default) | `%APPDATA%\Antigravity\logs\main.log` (port + ephemeral CSRF) | `https://127.0.0.1:<port>/` gRPC-Web | Generator tokens exact; spend `derived` (`pricing/google.yaml`) | Gemini + 3P 5h & weekly `pct` |
| **Traycer** | Experimental (on by default) | `%USERPROFILE%\.traycer\host\epic-state\**\chat\chat.db`, `app-assets.db`, optional `traycer.exe` | None (local CLI spawn) | OpenRouter & historical Grok projections only | Activity + fallback Claude/Grok rate limits |
| **OpenRouter** | Opt-in official (balance); Traycer usage | Usage via Traycer `chat.db`; balance via Management key | `openrouter.ai` (`/api/v1/credits`) | Tokens via Traycer; provider cost or `derived` | Prepaid USD remaining (`is_payg=1`, no invented cap) + runway |
| **DeepSeek** | Opt-in official | Connected API key (balance only) | `api.deepseek.com` (`/user/balance`) | None | Prepaid USD remaining (`is_payg=1`) + runway |
| **OpenAI Admin** | Opt-in official | Connected Org Admin key | `api.openai.com` (`/v1/organization/usage/completions`, `/costs`) | Exact org tokens + reported charges (7-day UTC revisit) | None |
| **Anthropic Admin** | Opt-in official | Connected Org Admin key | `api.anthropic.com` (`/v1/organizations/usage_report/messages`, `/cost_report`, `/me`) | Exact org tokens + reported charges (7-day UTC revisit) | None |
| **Direct xAI / Requesty** | **Not connected** | None | None | Not ingested (Requesty is forbidden as a rate authority) | Unavailable by design |

**Retired source — Cursor:** myBurnRate no longer collects Cursor usage, quota, or live sessions because Cursor usage duplicates SuperGrok usage. On first run, each database saves a verified backup to `backups/pre-cursor-removal-*.db` before removing old Cursor rows, and hubs ignore Cursor rows pushed by older spokes.

## Multiple accounts, profiles & balances

### Multiple Claude Code accounts

Run a second Claude Code account with its own `CLAUDE_CONFIG_DIR` (for example `%USERPROFILE%\.claude-work`). myBurnRate automatically discovers `~/.claude-*` profiles (plus any directories in `BURNRATE_CLAUDE_ACCOUNT_DIRS`, `;`-separated on Windows) and displays each distinct account as its own tagged card (e.g., **Claude Code · Work**).

- Profiles signed in to the same account as the default lane are deduplicated automatically; account email addresses are never shown.
- If the same account also has a Traycer-managed profile under `~/.traycer/host/harness-accounts/claude-code` (or any root in `BURNRATE_CLAUDE_HARNESS_DIRS`), myBurnRate picks the newest valid cached reading across all matching folders so an idle folder never freezes the meter.
- Transcripts written into shared `~/.claude/projects` are attributed to the matching account lane via that profile's `session-env/<sessionId>` markers (created when a Claude `SessionStart` hook is configured). Sub-agent transcripts, including those of a workflow run, follow the session that started them.

### How old a Claude limit reading is

The Claude meter is whatever Claude Code, Claude Desktop or Traycer last fetched, so it can be older than the last time myBurnRate looked. myBurnRate keeps a cached reading for up to seven days and stores the time it was really taken with it.

- The Claude card always says how old its reading is, for example `last reading 3m ago`, and each bar's tooltip says the same for that limit. When the age is not known (a reading stored before this was recorded, or one from a computer on an older version) it says `reading age unknown`.
- A reading more than 24 hours old on a tool that is in use (usage recorded in the last five minutes) gets an `Old reading` warning on the card, and Diagnostics lists that meter as held. The threshold is a day because Claude Code often goes half an hour or more without refreshing its cached usage while it is in use, so a younger reading is normal and only its age is shown. An idle tool's last reading simply ages.
- With several computers on one hub, the hub shows the reading taken last, not the one polled last, once every computer that reads that limit is updated. While one of them is still on an older version its reading has no known time, and the hub then shows the row polled last, as it did before; the same holds for a computer paired to a hub that has not been updated.

### Multiple OpenCode profiles & provider rows

- **Multiple OpenCode Go profiles:** Start OpenCode with a separate `XDG_DATA_HOME` (such as `%USERPROFILE%\.opencode-work` or directories in `BURNRATE_OPENCODE_PROFILE_DIRS`). Distinct Console accounts appear as their own Go lanes with separate quota polling (under `BURNRATE_ENABLE_OPENCODE_GO_QUOTA`) and session token tracking.
- **OpenCode provider rows:** Usage is grouped by the recorded provider on each request (e.g., **OpenCode · Isoquant**, Z.AI Coding Plan, OpenCode Go). A shared model name never merges usage across different providers. Legacy cumulative records without unambiguous provider/profile evidence stay visible as **OpenCode · Unknown provider** or **OpenCode · Go (profile unknown)** until matching message records refine them.

### Pay-as-you-go balances & runway

OpenRouter and DeepSeek cards show remaining prepaid USD (never a fake quota percentage). After a day of hourly balance snapshots, the card estimates **runway** (for example, *about 12 days at your current spend*) using the last 14 days of snapshots while ignoring top-ups.

## Double-count & attribution rules

| Pair | Rule |
| --- | --- |
| **Codex Desktop vs. Traycer** | Local ingest accepts known Codex CLI/Desktop originators; Traycer-launched Codex is excluded from `traycer_local`. |
| **OpenCode vs. Traycer OpenRouter** | OpenCode skips `providerID=traycer-openrouter`; Traycer is the per-turn authority. |
| **Grok Build vs. Traycer Grok** | Native `unified.jsonl` wins from the earlier of the log head and the earliest persisted `grok_local` timestamp. Older Traycer Grok rows stay; overlapping newer ones are skipped. |
| **Grok calls vs. completed turns** | Calls in `unified.jsonl` fold into a completed `updates.jsonl` turn only when recorded timing places them inside the turn and token components reconcile; incomplete turns keep their call rows. |
| **OpenCode vs. ZCode quota** | Both harnesses share one Z.AI Coding Plan card (`provider_key=opencode`). |
| **Reasoning tokens** | Shown as detail without double-counting when the harness includes reasoning inside output; added to output only when reported separately (OpenCode Go, DeepSeek API). |
| **Organization admin streams** | Combined across computers only when the reported organization ID matches; kept separate from personal tool sessions so overlapping API keys do not double-count. When a provider does not confirm the organization on a pass, the buckets are filed under the organization last confirmed for the same key, or the pass is retried; a bucket is never stored a second time. |

## Optional Claude status-line snapshot

Claude Code's [status-line schema](https://code.claude.com/docs/en/statusline) exposes `rate_limits.five_hour` and `rate_limits.seven_day`. To use it instead of cached plan files, set `BURNRATE_ENABLE_CLAUDE_STATUSLINE=1` in both processes and point Claude's status-line command at:

```text
<python> -m spend_app.claude_statusline --database "C:\path\to\BURNRATE\spend.sqlite3"
```

The helper never opens SQLite and emits no display text: it reads bounded stdin, strips everything except allowlisted rate-limit metadata, and writes atomically into the adjacent `snapshots` folder. Snapshots expire after 15 minutes or at reset, and managed custom usage-only Claude bindings still suppress quota.

## Per-source behavior & live-session rules

- **Live-session exclusions:** Opening an editor or idle shell is never counted as live. Codex requires an active non-archived thread (`completed_at IS NULL`, updated within 6 h); Claude requires a trailing `user` event without a terminal assistant `stop_reason`; Grok requires a running PID **and** session-folder activity within 5 min; ZCode requires `turn_usage.status='running'`; Antigravity requires `BUSY`/`RUNNING` status; Traycer requires `turn.started` + active CLI (15 s cache, or 90 s lifecycle fallback; `turn.stopped` without usage is diagnostics-only `no_data`).
- **Codex speed badge & quota guard:** The Limits card displays the default profile's saved `config.toml` speed (`Standard`, `Fast`, `Ultrafast`) without altering historical pricing. Codex quota accepts only explicit `limit_id=codex` 10,080-minute weekly snapshots; model-specific pools and snapshots older than 6 hours or past reset become unavailable.
- **Traycer CLI circuit breaker:** Local invocations (`traycer.exe --json --quiet --no-progress --no-bootstrap agent profile-rate-limits|list`) run hidden with a 15-minute failure circuit breaker and can be disabled entirely with `BURNRATE_ENABLE_TRAYCER_CLI=0`.
- **Antigravity privacy note:** The localhost gRPC-Web call uses `verify=False` on `127.0.0.1` and reduces trajectory responses in memory to model, timing, opaque IDs, and numeric usage — prompts and file contents are never persisted. See [privacy.md](privacy.md) for the full retained-column inventory.

myBurnRate is not affiliated with any of these vendors; interfaces change and experimental lanes can fail independently.
