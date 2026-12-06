# Troubleshooting & Diagnostics

Start with **Diagnostics → Freshness** in the desktop app (or `burnrate doctor` in a terminal) whenever a card looks stale, dimmed, or empty.

## Diagnosing stale or missing data

### 1. Check the status pill & Diagnostics → Freshness

- **Amber status pill** (for example `MUSE WEEKLY HELD`, `TRAYCER FAILED`, or `Local copy`): a source, quota meter, or hub sync on *this* computer needs attention. Click the pill or open **Diagnostics** in the docked utility bar.
- **Diagnostics → Freshness** shows every local collector, quota lane, and hub sync target with its last-success timestamp, age, redacted error reason, and one-click recovery actions (**Retry now**, **Open Sources**, or **Restart service**).
- **Inspect over HTTP:** `GET http://127.0.0.1:17331/api/spend/freshness` returns the same per-source freshness report for *this* computer and is never proxied to a hub.
- **Export diagnostics safely:** Click **Copy diagnostics** (or export a redacted `.zip` support bundle in Diagnostics). Keys, emails, hub URLs, and home paths are stripped before copying; nothing is sent anywhere.
- **Service logs:** `%LOCALAPPDATA%\BURNRATE\logs\dashboard.log` (API/scheduler, rotates at 5 MB × 3 backups), `collector.log` (collection worker), and `watchdog.log`.

### 2. Run `burnrate doctor`

```powershell
burnrate doctor
```

`burnrate doctor` is read-only: it never creates or migrates `spend.db`, never ingests, never contacts provider APIs, and never prints secrets. Run `burnrate init` first on a brand-new install.

| Check | Pass means |
| --- | --- |
| Python | Interpreter is CPython 3.12 |
| Imports | Required runtime packages (`fastapi`, `uvicorn`, `yaml`, …) import |
| tzdata | IANA timezone data loads for `SPEND_TIMEZONE` |
| Database | `spend.db` exists and read-only `PRAGMA integrity_check` returns `ok` |
| Pricing | Packaged `pricing/*.yaml` cards load and pass validation |
| Desktop assets | Packaged `wealthfront_ui.html` and bundled fonts exist |
| Bind | Default listener is `127.0.0.1:17331` (loopback only) |

Redact any remaining local paths before pasting doctor output into an issue.

## Status legend

| Status | Meaning | What to do |
| --- | --- | --- |
| `skipped` | Source did not run for a named reason (usually not installed or empty optional API key) | Optional: connect it in **Settings → Sources**, or ignore |
| `failed` | Source ran and hit an error (message redacted) | Check path/permissions, network reachability, or key type (OpenRouter requires a *management* key) |
| `unavailable` | No trustworthy reading (missing file, expired/idle quota, or experimental interface down) | Wait for next completed turn or check the tool; UI renders `—`, never `$0` |
| `partial` | Some events priced, others unpriced or telemetry-incomplete | Expand the card or run `python -m spend_app.pricing_audit` to see named unpriced models |
| `success` | Events written or quota stored | — |

## Common situations

### Empty HUD right after install

Expected until at least one supported tool records a completed turn. Opening an editor without finishing a turn does not create events. Finish a turn, wait ~15 seconds (or click refresh), and check **Settings → Sources** to confirm your tools were detected.

### A meter is dimmed, held, or shows `—`

- **Dimmed meter:** The newest poll returned no value (provider hiccup or lane between samples). The card holds its last valid reading (hover for timestamp) until a fresh sample arrives, and flips to `—` once the window's reset time passes.
- **Claude Code reading missing:** Claude meters read cached local plan usage (or Claude Desktop history / Traycer) without ever touching Claude's sign-in. Use Claude Code once so it refreshes its cache; if you run a second profile (e.g. `~/.claude-work`), ensure it is signed in and listed under **Settings → Sources**.
- **Experimental lane down:** Antigravity localhost RPC, Traycer CLI, Grok Build log parsing, Muse Code, and OpenCode Go isolate their own failures so the rest of myBurnRate keeps running.
- **Paired spoke showing `Local copy`:** When a hub is slow or unreachable, the spoke displays its cached hub snapshot (up to 5 minutes) while renewing in the background, then falls back cleanly to local data instead of showing another computer as `$0`.

### Missing OpenRouter / OpenAI / Anthropic / DeepSeek data

- **OpenRouter:** Local usage comes from Traycer `chat.db` without a key; the prepaid balance card requires a dedicated `OPENROUTER_MANAGEMENT_KEY` (not an inference key) connected in **Settings → Sources**.
- **DeepSeek:** Requires an API key connected in **Settings → Sources** (balance only, USD; CNY-only balances show as unavailable).
- **OpenAI / Anthropic Admin:** Optional org API keys; empty keys record `skipped` (not an error).
- **Cursor / Direct xAI / Requesty:** Cursor is retired (duplicates SuperGrok; old rows were backed up to `backups/pre-cursor-removal-*.db` and removed). Direct xAI and Requesty are not connected.

### `/api/spend/limits` vs. live polling

The desktop app reads persisted SQLite data from `/api/spend/usage`, `/api/spend/summary`, `/api/spend/entity`, `/api/spend/hud`, `/api/spend/hud/usage`, `/api/spend/freshness`, and `/api/spend/health`. `GET /api/spend/limits` likewise serves **persisted SQLite quota snapshots only**; live quota polling runs in the background scheduler or on explicit `POST /api/spend/quotas/refresh`.

### Port `17331` already in use

Another myBurnRate process already owns `127.0.0.1:17331`. Check liveness with:

```powershell
Invoke-RestMethod http://127.0.0.1:17331/healthz
```

You should see `status: ok` (non-API paths return `404` JSON `REQ-404`). If Windows service scripts are installed, use `.\scripts\status-burnrate.ps1` and `.\scripts\stop-burnrate.ps1`, or stop the `BURNRATE Dashboard` scheduled task before restarting.

### Python version or pricing YAML load failure

- **Python:** myBurnRate requires **CPython 3.12**. Recreate the venv with `py -3.12 -m venv .venv` and reinstall.
- **Pricing YAML:** Missing cards, non-HTTPS `source_url`, or invalid `exactness` fail closed so spend is never invented. Reinstall the package or verify `SPEND_PRICING_PATH`.

## Advanced backfill (CLI-only)

`burnrate backfill <source>` is a CLI-only historical import tool (not needed for normal setup). Supported sources:

`codex-local`, `claude-local`, `traycer-local`, `opencode-local`, `openai-admin`, `anthropic-admin`.

A source that errors writes a redacted reason and uses exit `2` on `failed`. `partial` writes a reason and exits `0`. Empty keys `skip` and exit `0`. Missing keys are skips, not failures.

## Backup and restore

- **Live online backup (recommended):** Use SQLite's online backup API (`sqlite3.Connection.backup()` via `spend_app.db.backup_database`), which captures committed WAL writes without stopping the service. For a Docker hub, see [self-hosting.md](self-hosting.md#back-up-the-running-hub).
- **Manual file copy:** Stop myBurnRate completely first, then copy `spend.db` together with any `spend.db-wal` and `spend.db-shm` files from `%LOCALAPPDATA%\BURNRATE`.
- **Restore:** Stop myBurnRate, replace those files, run `burnrate doctor`, and restart.

## What not to do

- Do not curl Grafana, Prometheus, or a tailnet hostname as a local health check.
- Do not paste `.env`, API keys, raw provider JSON, or prompts into public issues.
- Do not enable Tailscale Funnel on myBurnRate (see [self-hosting.md](self-hosting.md#with-tailscale-serve-instead-of-caddy)).
- Do not treat `≈` published-rate value as a provider invoice, or `—` as `$0`.
