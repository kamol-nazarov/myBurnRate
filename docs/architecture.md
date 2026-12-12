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
| `GET /api/spend/coverage` | Local measurement counts, missing rates, parser evidence and sync age for a rolling 1–366 days |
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
| `usage_keys` | Local identity and alias records, separated by source and kind |
| `usage_cache_revisions` | Per-hour revisions for inserts, corrections, moves and deletions across both usage tables |
| `quotas` | `used`, `allowance`, `unit`, `pct`, `resets_at`, `is_payg`, `source`, `polled_at` |
| `agent_runs` | Active turn cards (fixed tool labels synced to hubs; local titles redacted) |
| `ingest_runs` | Per-source status, event counts, redacted error; a scheduled run that repeats a source's latest row only moves that row's `finished_at` |
| `usage_changes` | Transactional change journal (Schema 12) for idempotent spoke → hub upserts, corrections, and deletions |
| `subscriptions` / `subscription_daily_costs` | Effective-dated plans and materialized `Decimal` daily cache |
| `pricing_gaps` / `coverage_gap_events` | Named unpriced/incomplete coverage gaps |

Backups use SQLite's online backup API (`spend_app.db.backup_database()`); see [troubleshooting.md](troubleshooting.md#backup-and-restore).

Schema 15 added an optional `credit_usage` field to both usage tables. Qoder list credits and reported billed credits are separate measures. Only the three allowed numeric or boolean fields cross the sync boundary. Schema 16 encodes common identity-table source names as one-byte SQLite BLOBs. Unknown names stay TEXT. The code registry is append-only. A single lookup reads either representation during conversion. Key changes and the resume cursor commit together. The existing backup and space-reclaim checks still apply. Only the original single-column project index is retired. Session records retain their project names. A dedicated verification connection uses a temporary 32 MiB cache for the full integrity check.

### Interrupted creation and recovery

The operating system owns the first byte of the startup lock while a process initializes a database. During first creation the rest of that file can hold a temporary file identity. Restarting a partial creation requires the same identity and a schema matching the application’s own definitions. A completed store keeps only the lock byte.

Before moving a damaged database into quarantine, the tracker records the original, staging and quarantine identities in a `.restoring` file. After an interruption, a published replacement keeps any later commits. An incomplete swap rolls the originals back and repeats normal validation. A missing required backup or an unrecognized file leaves the restore pending. Writers reopening a known store use SQLite’s read-write mode without implicit creation.

### Report reuse

Readers take a SQLite snapshot for each revision list and the matching usage slices. The cache is process-local and bounded by both entry count and content size. A time slice is split at chart, calendar or price boundaries as needed. Complete hour revisions change on both sides of a moved event. The report cache includes the price-card digest, computer and time zone. Session counts combine distinct identifiers. Cache savings preserve event order across changes in rates. A range containing a shared organization or Cursor identity uses whole-range reconciliation.

For analytical reports, recent usage stays in hours. Beyond the last two UTC days, six-hour groups cover the next month, followed by daily groups and then complete weeks older than 120 days. A moving chart boundary splits out its own hour. Readers save references to matching cache entries before filling gaps, so a long scan cannot evict its next hit. The most recent history stays available to shorter queries.

Diagnostics and pricing share the source inventory. When at least 32 slices are cold and none match, the first reader groups a sequential pass over each table. High cardinality falls back to indexed reads. Subsequent clock changes or corrections use indexed reads for changed slices only.

The desktop reads project totals and cache usage over separate calendar-day and rolling-day boundaries. Quota windows reuse compact counts at each reset boundary and keep unclassified tokens separate. The seven-day pace uses closed local days with observations. If a required amount is unknown, the dollar average stays unavailable and token counting continues. Opening Spend can reuse the same pace and opening a weekly card can reuse the analytical groups.

A matching summary can supply up to 256 row IDs for a model in each slice and table. Larger groups use the existing time index. IDs are valid only inside the original time range, scope and revision. A priced row takes precedence over a legacy staged copy with the same raw ID. Inserts, deletions and renames invalidate the other copy’s hour too.

## Scheduler & provider boundary

- **Local ingest (a pass every 15 s, `max_instances=1`):** Runs serially across Codex, Claude Code, Traycer, OpenCode, ZCode, Grok Build, Antigravity, Muse Code, Copilot CLI, Qoder and MiniMax Agent. Adapters skip unchanged files cheaply and isolate experimental failures. Each source and extra profile runs on every pass for 10 minutes after a write, then once a minute for a day, then every five minutes. On Windows, two successful checks with no writes let a primary Codex or Claude folder with working change notifications fall back to a one-minute check. A change or loss of monitoring restores the active cadence. The first pass after startup and manual refresh still run every source. Heartbeats and sync continue even when no source is due.
- **Codex append handling.** For large plain JSONL files, the collector keeps bounded, in-memory reducer state after the database transaction commits. It hashes the saved prefix before decoding the suffix. This still reads earlier bytes so that edits in the middle cannot silently change the total. Corrections to earlier identities, truncation, replacement, unresolved forks, unterminated tails and cache eviction can require full replay. Compressed copies keep the archive reader and share the same event identities. A restart can skip unchanged files through the persisted signature cache.
- **Admin ingest (every 15 m):** OpenAI and Anthropic org usage/cost APIs (7-day UTC revisit when keys are configured).
- **Quota lanes (15 s tick, per-lane active/idle cadence):** Codex `15/15s`; OpenCode/Z.AI, OpenCode Go, Muse, Grok `30/300s`; OpenRouter, DeepSeek `60/300s`; Claude Code, Antigravity `90/300s` (with HTTP 429 and exponential failure backoff).
- **Activity (every 4 s):** In-progress turn detection only.
- **Provider contract (`spend_app/adapters/`):** Adapters read local files read-only (`mode=ro`), allowlist HTTPS hosts with `trust_env=False`, redact errors before persistence, and report `exact` | `derived` | `partial` | `unavailable` without per-provider branching in core aggregation. See [providers.md](providers.md).

On Windows, supported transcript folders use [directory change notifications](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-findfirstchangenotificationw) with a [zero-timeout check](https://learn.microsoft.com/en-us/windows/win32/api/synchapi/nf-synchapi-waitforsingleobject) on each pass. The scheduler needs only a signal that something changed. It does not request the names of changed files. A selected file stays file-scoped. SQLite hints also check the write-ahead log. Up to 64 targets can provide early hints. Periodic collection still handles all eligible sources, including unsupported paths and missed signals. Only a recorded write changes a source's activity tier.

Collector results use `usageRowsChanged` for activity. This counts distinct local usage IDs inserted, corrected or deleted within each batch, including unpriced and incomplete readings. A move between tables counts once. Batch counts add across a pass. They measure database changes, not the number of unique calls over time. Local run history stores it in `ingest_runs.usage_rows_changed` so a correction cannot fold into an idle check. Older runs keep a null value and use the legacy insertion count. `repricedEvents` counts historical rows that gained a price during the global sweep. The legacy `eventsWritten` field continues to include those rows. Pricing work cannot wake an unrelated source.

The collector repeats full initialization on the first use of a database in each pass. Further uses verify the file identity, schema and migration markers. The first startup log separates time waiting for the lock, checking integrity and recovery, and preparing the schema. Optional precomputation uses one replaceable scheduler job for up to two recently watched windows of a week or less, after sync and event publication.

Windows scheduled-task and watchdog scripts live in `scripts/` ([CONTRIBUTING.md](../CONTRIBUTING.md)); remote tailnet access uses [Tailscale Serve](self-hosting.md#with-tailscale-serve-instead-of-caddy); Cloud mode is in `spend_app/cloud/` ([cloud-deployment.md](cloud-deployment.md)).
