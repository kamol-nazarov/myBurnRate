# Troubleshooting & Diagnostics

Start with **Diagnostics → Freshness** in the desktop app (or `burnrate doctor`) whenever a card looks stale, dimmed or empty.

## Diagnosing stale or missing data

### 1. Check the status pill & Diagnostics → Freshness

- **Amber pill** (`MUSE WEEKLY HELD`, `TRAYCER FAILED`, `Local copy`): a source, quota meter or hub sync on *this* computer needs attention. Click it or open **Diagnostics** in the bottom bar.
- **Diagnostics → Freshness** lists every collector, quota lane and hub sync target with last success, age, redacted error and one-click recovery (**Retry now**, **Open Sources**, **Restart service**). The same report is `GET http://127.0.0.1:17331/api/spend/freshness`, never proxied to a hub.
- **Export safely:** **Copy diagnostics** or a redacted `.zip` support bundle; keys, emails, hub URLs and home paths are stripped and nothing is sent.
- **Logs** in `%LOCALAPPDATA%\BURNRATE\logs\`: `dashboard.log` (API/scheduler, rotates at 5 MB × 3), `collector.log`, `watchdog.log`.

### 2. Run `burnrate doctor`

```powershell
burnrate doctor
```

Read-only: it never creates or migrates `spend.db`, ingests, contacts providers or prints secrets. Run `burnrate init` first on a brand-new install. Redact local paths before pasting its output into an issue.

| Check | Pass means |
| --- | --- |
| Python | CPython 3.12 |
| Imports | Runtime packages (`fastapi`, `uvicorn`, `yaml`, …) import |
| tzdata | IANA data loads for `SPEND_TIMEZONE` |
| Database | `spend.db` exists and read-only `PRAGMA integrity_check` returns `ok` |
| Pricing | Packaged `pricing/*.yaml` cards load and validate |
| Desktop assets | `wealthfront_ui.html` and bundled fonts exist |
| Bind | Listener is `127.0.0.1:17331` (loopback only) |

## Status legend

| Status | Meaning | What to do |
| --- | --- | --- |
| `skipped` | Source did not run for a named reason (not installed, empty optional key) | Connect it in **Settings → Sources**, or ignore |
| `failed` | Source ran and errored (message redacted) | Check path/permissions, network, or key type (OpenRouter needs a *management* key) |
| `unavailable` | No trustworthy reading (missing file, expired/idle quota, experimental interface down) | Wait for the next completed turn or check the tool; the UI shows `—`, never `$0` |
| `partial` | Some events priced, others unpriced or incomplete | Expand the card or run `python -m spend_app.pricing_audit` |
| `success` | Events written or quota stored | — |

## Common situations

### Empty HUD right after install

Expected until a supported tool records a completed turn; opening an editor creates no events. Finish a turn, wait ~15 seconds while the tool is in use (up to 5 minutes after a day without use; Refresh reads every source at once), and confirm detection in **Settings → Sources**.

### A meter is dimmed, held, or shows `—`

- **Dimmed:** the newest poll returned no value, so the card holds its last valid reading (hover for the timestamp) until a fresh sample arrives, and flips to `—` once the window's reset passes.
- **Claude Code missing:** meters read cached local plan usage (or Claude Desktop history / Traycer), never Claude's sign-in. Use Claude Code once to refresh its cache; a second profile (`~/.claude-work`) must be signed in and listed in **Settings → Sources**.
- **Experimental lane down** (Antigravity RPC, Traycer CLI, Grok logs, Muse Code, OpenCode Go): each fails alone; the rest keeps running.
- **Paired spoke shows `Local copy`:** the hub is slow or unreachable, so the spoke shows its cached hub snapshot (up to 5 minutes) while renewing, then local data, never another computer as `$0`.

### Missing OpenRouter / OpenAI / Anthropic / DeepSeek data

- **OpenRouter:** usage comes from Traycer `chat.db` without a key; the balance card needs a dedicated `OPENROUTER_MANAGEMENT_KEY`, not an inference key.
- **DeepSeek:** needs an API key in **Settings → Sources** (balance only, USD; CNY-only is unavailable).
- **OpenAI / Anthropic Admin:** optional org keys; an empty key records `skipped`, not an error.
- **Cursor / Direct xAI / Requesty:** Cursor is retired (old rows backed up to `backups/pre-cursor-removal-*.db`, then removed); the others are not connected.

### Port `17331` already in use

Another myBurnRate process owns `127.0.0.1:17331`. Check:

```powershell
Invoke-RestMethod http://127.0.0.1:17331/healthz
```

`status: ok` means it is running (non-API paths return `404` JSON `REQ-404`). With the Windows scripts use `.\scripts\status-burnrate.ps1` and `.\scripts\stop-burnrate.ps1`, or stop the `BURNRATE Dashboard` scheduled task before restarting.

### Python version or pricing YAML load failure

- **Python:** CPython **3.12** is required; recreate the venv with `py -3.12 -m venv .venv` and reinstall.
- **Pricing YAML:** missing cards, non-HTTPS `source_url` or invalid `exactness` fail closed so spend is never invented. Reinstall or check `SPEND_PRICING_PATH`.

## Advanced backfill (CLI-only)

`burnrate backfill <source>` is a historical import, not needed for normal setup. Sources: `codex-local`, `claude-local`, `traycer-local`, `opencode-local`, `openai-admin`, `anthropic-admin`. A `failed` source writes a redacted reason and uses exit `2`; `partial` writes a reason and exits `0`; a missing key is a skip (exit `0`).

## Backup and restore

If the tracker stopped during an automatic restore, leave the database, its `.restoring` and `.init.lock` files, and the `backups` folder together. Close any external SQLite viewer and start the same version again. The tracker checks the interrupted operation before opening the database for writes. If it cannot verify the files or find a required backup, keep the entire folder intact for recovery. Do not delete the marker or initialize a blank database in its place.

- **Live online backup (recommended):** SQLite's online backup API (`spend_app.db.backup_database`) captures committed WAL writes without stopping the service. Docker hub: [self-hosting.md](self-hosting.md#back-up-the-running-hub).
- **Manual copy:** stop myBurnRate completely, then copy `spend.db` with any `spend.db-wal` and `spend.db-shm` from `%LOCALAPPDATA%\BURNRATE`.
- **Restore:** stop myBurnRate, replace those files, run `burnrate doctor`, restart.

## What not to do

- Do not curl Grafana, Prometheus or a tailnet hostname as a local health check.
- Do not paste `.env`, API keys, raw provider JSON or prompts into public issues.
- Do not enable Tailscale Funnel on myBurnRate ([self-hosting.md](self-hosting.md#with-tailscale-serve-instead-of-caddy)).
- Do not read `≈` as a provider invoice, or `—` as `$0`.
