# External Benchmark Harness (`bench/`)

Reproducible collection and dashboard benchmark (`SEED = 20261208`). Drives `<repo>/.venv/Scripts/python.exe -m spend_app serve --host 127.0.0.1 --port <free_port>` (or `<repo>/.venv/bin/python` on POSIX) solely from outside via source fixtures, HTTP API with local bearer auth, and read-only SQL verification.

## How to run

```powershell
# Default single-checkout run (~7.5–8 min: 7 H reps + 1 dashboard rep capped at 6m, 15m hard budget)
.venv\Scripts\python.exe bench\run.py --repo <baseline-checkout> --label baseline-7c90b0d

# Opt in to 10H collection (10m cap per pass) or longer multi-rep dashboard runs
.venv\Scripts\python.exe bench\run.py --repo <candidate-checkout> --collection-10h --dashboard-reps 3 --time-budget-minutes 30

# Interleaved A/B comparison (ABABAB...)
.venv\Scripts\python.exe bench\run.py --ab <baseline-checkout> <candidate-checkout> --label ab-cand
```

Key flags:
- `--time-budget-minutes M` (default `15`): hard overall budget covering the entire run (including startup wait and load-guard retries). On expiry, the entire child process tree is killed immediately and the receipt records completed work with `"status": "truncated"`, `"truncated": true`, and `"truncatedPhase"`.
- `--reps N` (default `7`): `H` (100,000-event) collection repetitions.
- `--dashboard-reps N` (default `1`) and `--dashboard-cap-seconds S` (default `360` = 6 min): `10H` dashboard mix (10 warmup + up to 200 measured requests per rep). If a rep hits its cap, percentiles are computed from `completedRequests`.
- `--collection-10h` (default off), `--collection-10h-reps N` (default `1` when opted in), `--collection-10h-cap-seconds S` (default `600` = 10 min).
- `--skip-dashboard`, `--skip-collection-10h`, `--cache-dir <path>` (default: `BURNRATE_BENCH_CACHE` or `<tempdir>/burnrate-bench`), `--tmp-dir <path>` (default: system temp dir; cleaned up on every exit path), `--load-threshold-pct 15`, `--load-max-wait-seconds 300`, `--output <path>`.

## Fixtures & isolation

- **Cached histories** (`BURNRATE_BENCH_CACHE` or `<tempdir>/burnrate-bench`, overridable via `--cache-dir`): `H = 100,000` and `10H = 1,000,000` events over 400 days (3 computers, all 8 local providers, >40 models, priced + ~12–13% unpriced). Each run copies the cached DB to a fresh temp folder (`--tmp-dir` or system temp dir) and waits up to 180s (bounded by `--time-budget-minutes`) for `.burnrate-auth/access.key`.
- **Batch**: deterministic 5,000-event batch written as real collector inputs (`claude`, `codex`, `opencode`, `grok`, `zcode`, `traycer`, `antigravity`, `muse`).
- **Isolation**: `HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `XDG_DATA_HOME`, `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `BURNRATE_DATA_ROOT`, and `SPEND_DATABASE_PATH` point to temp dirs. `serve` keeps its 15s local ingest loop running against empty isolated sources.
- **CPU load guard**: samples system CPU and busy `python.exe`/`node.exe`/`chrome.exe` processes (excluding own tree, live BURNRATE, and standing background `traycer-host.exe`/`Traycer.exe`/`Antigravity.exe`/`msedgewebview2.exe`/`claude.exe`, recorded separately in `standingBackgroundCpuPct`) before, between, and during reps. Load-guard waiting counts toward `--time-budget-minutes`; if waiting would exceed the remaining budget or max wait, the runner stops immediately and writes `"status": "contended"` (exit `2`).

## Reading receipts

- **`loadGuard`**: all pre-run and inter-rep CPU samples, `budgetExhausted`, and busy process snapshots.
- **`collection.H_100k` / `10H_1m`**: `wallSeconds` (process start until `/healthz?supervisor=true` reports `ingest.passes >= 1`), `ingestPassSeconds`, `slowestCollectorSeconds`, and `perCollectorSeconds` (`ingest_runs` delta), aggregated as `median`, `min`, `max`, `iqr`, and `spreadPct` (`max(|x - med|) / med * 100`). Capped 10H runs record `> <cap>s (cap)` plus a linear `projection`.
- **`dashboard_10H`**: `completedRequests`/`plannedRequests`, `cappedCount`, and `p50`/`p95` across reps and pooled across `/api/spend/hud`, `hud/usage`, `usage?period=today`, `nav`, `summary` (`1d`, `7d`, `30d`, `all`), and `entity`, split into `memoHit`, `memoMiss`, and `unmemoized`.
