# Configuration & CLI Reference

## Command line

```powershell
burnrate --version
burnrate init                                        # Create %LOCALAPPDATA%\BURNRATE\spend.db
burnrate doctor                                      # Read-only Python, DB, pricing, asset & bind check
burnrate serve [--host 127.0.0.1] [--port 17331]     # Local API & collection service
burnrate desktop [--demo] [--check-only] [--port P]  # Native desktop window
burnrate demo [--port 17377] [--data-root DIR]       # Synthetic API data on 127.0.0.1; no collection

# Multi-computer sync & hub operations
burnrate sync --token-file <path> [--once]           # Push local usage (or set BURNRATE_SYNC_TOKEN)
burnrate machines list
burnrate machines revoke --id <machine_id>
burnrate machines delete-data --id <id> --confirm <id> [--keep-backup]
burnrate hub update --ssh <host> --tag vX.Y.Z [--require-host-preflight] [--dry-run]
burnrate hub create-owner <email>
burnrate hub reset-password <email>
burnrate hub delete-owner <email> --yes

# Subscriptions, pricing & advanced tools
burnrate subscription list
burnrate subscription add --tool-key codex --name "Codex" --amount-usd 20 --cadence monthly --start-date 2026-09-01
burnrate subscription apply --json '<payload>'
burnrate pricing-refresh | pricing-audit
burnrate backfill <source>                           # Advanced historical import (CLI-only)
burnrate wipe --credentials --data --yes             # Erase local credentials, DB, logs & WebView cache
```

## Environment variables

All optional keys are empty by default (copy `.env.example` to `.env` if needed; never commit a populated `.env`). Desktop installs also read `%LOCALAPPDATA%\BURNRATE\.env`.

| Variable | Role |
| --- | --- |
| `SPEND_DATABASE_PATH` | SQLite path (default `%LOCALAPPDATA%\BURNRATE\spend.db`) |
| `SPEND_PRICING_PATH` | YAML rate-card directory (packaged default) |
| `SPEND_TIMEZONE` | IANA timezone for local midnight and calendar windows (default: host zone / `UTC`) |
| `BURNRATE_PORT` | Default local API port (`17331`) |
| `OPENAI_ADMIN_KEY` | OpenAI organization usage & cost reporting |
| `ANTHROPIC_ADMIN_KEY` | Anthropic organization usage & cost reporting |
| `OPENROUTER_MANAGEMENT_KEY` | OpenRouter credits balance (dedicated management key, not inference key) |
| `DEEPSEEK_BALANCE_KEY` | DeepSeek USD balance key (prefer connecting in **Settings → Sources**) |
| `BURNRATE_ENABLE_ZAI_QUOTA` | Default-on Z.AI quota meter (`0` disables in desktop & CLI) |
| `BURNRATE_ENABLE_OPENCODE_GO_QUOTA` | Default-on OpenCode Go quota meter (`0` disables) |
| `BURNRATE_ENABLE_MUSE_QUOTA` | Default-on Muse Code quota meter (`0` disables) |
| `BURNRATE_ENABLE_TRAYCER_CLI` | Set `0` to disable local `traycer.exe` spawns |
| `BURNRATE_ENABLE_CLAUDE_STATUSLINE` | Set `1` to read Claude Code status-line snapshots instead of cached plan files |
| `BURNRATE_CLAUDE_ACCOUNT_DIRS` / `BURNRATE_CLAUDE_HARNESS_DIRS` | Extra Claude profile / harness roots (`;`-separated on Windows) |
| `BURNRATE_OPENCODE_PROFILE_DIRS` | Extra OpenCode profile roots (`;`-separated on Windows) |
| `BURNRATE_DESKTOP_NOTIFICATIONS` | Set `0` to disable all native Windows notifications |
| `BURNRATE_NO_UPDATE_CHECK` | Set `1` to disable automatic and manual GitHub update checks |
| `BURNRATE_WEBVIEW_LOW_MEMORY` | Set `0` to opt out of WebView2 low-memory browser flags and native memory management for hidden windows |
| `BURNRATE_WEBVIEW_GPU` | Set `1` before opening the desktop to keep WebView2’s graphics acceleration defaults. The standard low-memory mode uses software rendering to save RAM. Existing graphics switches take precedence. |
| `BURNRATE_HIDE_LOCAL_TITLES` | Set `1` to store fixed tool labels instead of session titles in local `agent_runs` |
| `BURNRATE_HUB_URL` | Hub origin override (takes precedence over build-time `spend_app/_build_config.py`) |
| `BURNRATE_CENTRAL_SERVER` | Set `1` to run as a self-hosted central hub |
| `BURNRATE_SETUP_TOKEN` | One-time token authorizing first-owner registration on a self-hosted hub |
| `BURNRATE_ACCESS_TOKEN` | Hub bootstrap/recovery credential (restricted to registration, bootstrap & rotation unless `BURNRATE_ALLOW_ADMIN_BEARER=1`) |
| `BURNRATE_HUB_ALLOW_PUBLIC` | Hub mode only: set `1` to allow binding outside loopback / RFC 1918 / Tailscale |
| `BURNRATE_TRUSTED_PROXIES` | Comma-separated proxy IPs/CIDRs trusted for `X-Forwarded-For` / `X-Forwarded-Proto` (default `127.0.0.1,::1`; wildcards rejected; `none` disables) |
| `BURNRATE_ALLOWED_HOSTS` / `BURNRATE_ALLOWED_ORIGINS` | Exact external hostnames / origins permitted behind a reverse proxy |
| `BURNRATE_HUB_SSH` / `BURNRATE_HUB_PATH` / `BURNRATE_HUB_SERVICE` / `BURNRATE_HUB_BRANCH` | Defaults for `burnrate hub update` |
| `BURNRATE_REQUIRE_SIGNED_NATIVE` / `BURNRATE_NATIVE_THUMBPRINTS` | Require Authenticode-signed desktop launches matching pinned SHA-1 thumbprints |

## Hub address resolution & remote access

myBurnRate resolves a hub URL from `BURNRATE_HUB_URL` (environment or `%LOCALAPPDATA%\BURNRATE\.env`, skipped under `pytest`) first, then build-time `spend_app._build_config.BUILTIN_HUB_URL` (absent in public builds and source checkouts). Resolved hub URLs are redacted from logs, API responses, error messages, and diagnostics.

When neither is set, the desktop app uses the address typed into its self-hosted sign-in form, stored with the pairing and cleared on sign-out. Sign-out ends the session on the issuing hub; if it is unreachable, the sign-out is delivered, only to that hub, at the next sign-in.

For Docker/systemd self-hosting, Tailscale Serve, and hub auth migration/rollback procedures, see [self-hosting.md](self-hosting.md#auth-model-upgrade-and-rollback) and [Tailscale Serve](self-hosting.md#with-tailscale-serve-instead-of-caddy).
