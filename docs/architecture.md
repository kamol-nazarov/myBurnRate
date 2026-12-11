# Architecture

myBurnRate is a local-first desktop and API stack: a FastAPI service (`127.0.0.1:17331`), a SQLite WAL database, an in-process scheduler with a lightweight collector worker, and a frameless desktop window (`spend_app/wealthfront/` loading `spend_app/wealthfront_ui.html`, built from `spend_app/ui/` by `python -m spend_app.ui.build`). It is not an inference proxy. The package is `spend_app`; the CLI is `burnrate`.

## Runtime data flow

```text
  Codex / Claude Code / OpenCode / ZCode / Muse Code /
  Grok Build / Antigravity / Traycer
        │  inference path unchanged
        ▼
  Read-only local files              Optional HTTPS (opt-in / switches)
  JSONL, SQLite mode=ro, logs        provider-owned admin / quota hosts
        │
        ▼
  Adapters  →  persist_rows()  →  PricingEngine (pricing/*.yaml)
        │
        ▼
  SQLite WAL  (%LOCALAPPDATA%\BURNRATE, or repo-relative with BURNRATE_DEV=1)
        │
        ├─ APScheduler (FastAPI lifespan)
        │    local ingest 15s · admin ingest 15m · subscriptions 15m
        │    quota tick 15s (per-lane cadence) · activity 4s
        ▼
  FastAPI  127.0.0.1:17331  (/api/*, /healthz)
        │
        ▼
  Native desktop window & floating corner pill  (wealthfront_window.py + tab_window.py)
```

`burnrate serve` launches only the service.

## HTTP surface

| Path | Role |
| --- | --- |
| `GET /healthz` | Public liveness `{"status": "ok"}` (`?supervisor=1` detailed probe is owner-only on hubs, loopback-local for the watchdog) |
| `GET /api/spend/hud` | Persisted live meters, pace forecasts, and active runs |
| `GET /api/spend/hud/usage` | Recorded usage stats and open-window token burn |
| `GET /api/spend/usage` | Period usage report (`today`, `week`, `month`, `all`) with timeline and plan comparison |
| `GET /api/spend/summary` | Windowed aggregation (`15m`..`all` plus legacy `7d`, `30d`, `MTD`, `YTD`, `All`) |
| `GET /api/spend/entity` | Per-tool or per-model drill-down |
| `GET /api/spend/freshness` | Local collection, quota, and sync freshness (never proxied to a hub) |
| `GET /api/spend/health` | Persisted ingest/quota run health |
| `GET /api/spend/limits` | Persisted SQLite quota snapshots only (`POST /api/spend/quotas/refresh` triggers live polling) |
| `GET /api/subscriptions/value` | Plans & Value comparable-interval comparison |
| `GET /api/attention` | Persisted source-health and unpriced-coverage attention items |
| `/api/connections*`, `/api/auth*`, `/api/sync*`, `/api/machines*` | Source bindings, hub/cloud auth, spoke sync, and machine management |

Non-API paths return `404` JSON (`REQ-404`); no HTML is served over HTTP. Responses set `Cache-Control: no-store`, `nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` and a `default-src 'none'` CSP.

On a paired spoke, HUD reads serve the cached hub snapshot immediately (up to `HUD_HUB_STALE_SECONDS = 300 s`) and renew in the background so a slow or offline hub never stalls rendering.

## Persistence

| Table | Stored data (usage metadata only — never prompts or credentials) |
| --- | --- |
| `usage_events` | Source, tool, model, UTC time, opaque session/raw IDs, project folder basename, token classes, optional `cost_usd`, `computed_cost_usd`, `is_exact` |
| `unpriced_usage_events` | Same identity/token fields + `unclassified_tokens` and `telemetry_complete` (no invented spend) |
| `provider_cost_buckets` | Organization admin billing buckets (OpenAI / Anthropic) |
| `sessions` | Opaque session metadata for local harnesses |
| `quotas` | `used`, `allowance`, `unit`, `pct`, `resets_at`, `is_payg`, `source`, `polled_at` |
| `agent_runs` | Active turn cards (fixed tool labels synced to hubs; local titles redacted) |
| `ingest_runs` | Per-source status, event counts, redacted error; a scheduled run that repeats a source's latest row only moves that row's `finished_at` |
| `usage_changes` | Transactional change journal (Schema 12) for idempotent spoke → hub upserts, corrections, and deletions |
| `subscriptions` / `subscription_daily_costs` | Effective-dated plans and materialized `Decimal` daily cache |
| `pricing_gaps` / `coverage_gap_events` | Named unpriced/incomplete coverage gaps |

Backups use SQLite's online backup API (`spend_app.db.backup_database()`); see [troubleshooting.md](troubleshooting.md#backup-and-restore).

## Scheduler & provider boundary

- **Local ingest (a pass every 15 s, `max_instances=1`):** Runs serially across Codex, Claude Code, Traycer, OpenCode, ZCode, Grok Build, Antigravity, and Muse Code. Adapters skip unchanged files cheaply and isolate experimental failures. Each source, and each extra profile lane, runs on its own cadence: on every pass while it wrote rows in the last 10 minutes, every 60 s for a day after its last row, then every 5 minutes. The first pass after a start and the pass after a refresh run everything; a start also reads back when each source last wrote, so a tool used an hour ago is still read every minute.
- **Admin ingest (every 15 m):** OpenAI and Anthropic org usage/cost APIs (7-day UTC revisit when keys are configured).
- **Quota lanes (15 s tick, per-lane active/idle cadence):** Codex `15/15s`; OpenCode/Z.AI, OpenCode Go, Muse, Grok `30/300s`; OpenRouter, DeepSeek `60/300s`; Claude Code, Antigravity `90/300s` (with HTTP 429 and exponential failure backoff).
- **Activity (every 4 s):** In-progress turn detection only.
- **Provider contract (`spend_app/adapters/`):** Adapters read local files read-only (`mode=ro`), allowlist HTTPS hosts with `trust_env=False`, redact errors before persistence, and report `exact` | `derived` | `partial` | `unavailable` without per-provider branching in core aggregation. See [providers.md](providers.md).

Windows scheduled-task and watchdog scripts live in `scripts/` ([CONTRIBUTING.md](../CONTRIBUTING.md)); remote tailnet access uses [Tailscale Serve](self-hosting.md#with-tailscale-serve-instead-of-caddy); Cloud mode is in `spend_app/cloud/` ([cloud-deployment.md](cloud-deployment.md)).
