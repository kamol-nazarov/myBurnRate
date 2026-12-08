# Contributing to myBurnRate

Bug reports, provider adapters, price cards, UI work, tests and docs are welcome. This project follows the [Code of Conduct](CODE_OF_CONDUCT.md). Contributions are licensed under [Apache-2.0](LICENSE); no CLA.

Found a vulnerability or a credential in the tree? Stop and follow [SECURITY.md](SECURITY.md). Never put a secret, real prompt, live database or personal path in a public issue or pull request.

## Before you start

- **Small fixes** (typos, docs, a clipped layout) can go straight to a pull request.
- **Anything behavioral** (new provider, pricing rule, schema change, setting): open an issue first.
- **Versions, release notes and tags** belong to maintainers. Do not bump the version or edit released changelog sections.
- One logical change per pull request; no formatting churn mixed with behavior.

## Development setup

Reference environment: Windows 10/11, CPython 3.12, PowerShell. CI also runs Windows, macOS and Linux, so keep code portable (use `.venv/bin/python` there).

```powershell
git clone https://github.com/kamol-nazarov/myBurnRate.git
cd myBurnRate
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
python -m pytest
```

Keep the listener on `127.0.0.1:17331`; never bind `0.0.0.0` in tests or examples. Set `BURNRATE_DEV=1` to keep dev data repo-relative.

| Command | Does |
| --- | --- |
| `burnrate doctor` | Checks Python, timezone data, database, pricing, desktop assets, loopback bind |
| `burnrate demo` | Local API with a month of synthetic data, in a temp folder (`--data-root DIR` keeps it) |
| `burnrate desktop --demo` | Native window on the same synthetic data |
| `burnrate desktop --check-only` | Verifies native widget support |

Clone install and lifecycle scripts (Windows): `.\install.ps1` creates `.venv`, initializes the database, registers the auto-start and watchdog scheduled tasks and opens the window. Then use `scripts\{start,status,restart,stop}-burnrate.ps1`, and `scripts\uninstall-burnrate.ps1` (keeps `spend.db` unless `-PurgeData`).

### Where things live

| Path | Contents |
| --- | --- |
| `spend_app/` | API service, aggregation, pricing, desktop window; `adapters/` has one reader per source |
| `spend_app/ui/` | CSS/HTML/JS partials compiled into `spend_app/wealthfront_ui.html` (never edit that file) |
| `pricing/` | Effective-dated YAML rate cards |
| `tests_spend/` | Hermetic pytest suite and fixtures |
| `packaging/`, `scripts/` | Installer, release tooling, lifecycle and smoke scripts |
| `deploy/hub/`, `deploy/cloud/` | Compose deployments for the self-hosted hub and Cloud |
| `docs/` | User, provider, privacy, architecture and release docs |

## Checks to run

CI enforces the same gates.

```powershell
.\.venv\Scripts\python.exe -m pytest                       # full hermetic suite
.\.venv\Scripts\python.exe -m spend_app.ui.build           # rebuild UI bundle after editing spend_app/ui/
.\.venv\Scripts\python.exe -m spend_app.ui.build --check
python -m pytest tests_spend/test_ui_bundle_freshness.py tests_spend/test_wealthfront_ui.py tests_spend/test_wealthfront_layout.py -q
python -m ruff check --select E9,F63,F7,F82 spend_app tests_spend
python -m ruff check spend_app\your_module.py
python -m ruff format --check spend_app\your_module.py
python scripts/validate-browser.py                         # browser contracts, rejects skips
```

UI rules enforced by those tests: no literal colors outside `:root` and `html[data-theme="dark"]` in `00_tokens.css`; text at least 10.5 px; WCAG AA contrast (4.5:1) in Light and Dark; no clipping or overlap at widths 304, 320, 336, 364, 380 and 480. Keep existing element IDs and classes, and update the UI tests with UI changes.

### Dependency locks

`uv.lock` is the source of truth (`uv lock --check` in CI). After a dependency change, commit the lock and the three exports, with these flags exactly:

```powershell
uv lock
uv export --locked --no-dev --extra build --no-emit-project --format requirements.txt -o requirements-build.txt
uv export --locked --extra dev --no-emit-project --format requirements.txt -o requirements-dev.txt
uv export --locked --extra dev --extra build --no-emit-project --format requirements.txt -o requirements-ci.txt
```

CI fails if a committed export differs. Actions are pinned to commit SHAs; Dependabot proposes updates (comment `@dependabot rebase` to refresh one).

## Rules

**Privacy.** Store usage metadata only: no telemetry, prompts, responses, diffs, tool payloads, credentials, hostnames or personal paths. Never commit `.env`, credential files, databases or transcripts. Fixtures, screenshots and docs use synthetic Northwind-style names. Never log credentials or return them from the API. Local adapters stay read-only (`mode=ro`) and never read or refresh another tool's sign-in. Opening an editor is not a live session. Redact `burnrate doctor` output before pasting.

**Measurement.** Missing data stays missing; never estimate a measured value.

- Keep token classes (fresh input, cache read, cache write, output, reasoning) separate; do not double-count reasoning.
- `exact` needs an invoice-authoritative usage source **and** an `exactness: exact` price card. Published-rate math is `derived`, never a bill.
- Incomplete token components must not invent a cache rate; cache savings is null or partial when any cached event is unpriced.
- Unavailable, unknown, unpriced and `$0` are distinct; missing quotas and spend render as unavailable.
- Keep raw provider and harness identity on stored events. Cross-provider duplicate suppression must be deterministic and tested.

**Providers.** BURNRATE reads local files and documented APIs; it is never on the inference path. Do not proxy provider requests, add logos or "official" language, or invent an allowance for pay-as-you-go providers. Prefer documented local files and official HTTPS hosts; allowlist hosts on credential-bearing clients and set `trust_env=False`. Adapters fail independently; no per-provider conditionals in core aggregation. Bundled third-party assets need license text in `NOTICE`. Undocumented interfaces (Claude `cachedUsageUtilization`, Antigravity localhost RPC, Traycer readers, Grok log scraping) stay labelled **experimental** everywhere, isolate their failures, and never let an outage look like zero usage.

**Tests are hermetic.** No live network except `127.0.0.1`, no live credentials, no reads of `%USERPROFILE%` provider trees without a `tmp_path` home, no wall-clock dependence; inject clock, filesystem and HTTP. Cover success, skip/unavailable, partial/unpriced and idempotent re-ingest. Tests marked `real_db` and `browser` run through their own gates.

**CI.** Open pull requests as drafts: nothing runs on a draft. Marking ready runs every check, and each later push does too. Nothing runs on `prod` after a merge; it takes a pull request only when up to date and green. To check earlier, run the **CI** workflow by hand. The Windows suite is four parallel jobs; `.github/scripts/shard_tests.py` assigns each test file automatically, balanced by `shard_weights.json` (refresh with `--weights-from <pytest-windows-shard-* reports>`).

## Adding a provider

1. Add `spend_app/adapters/<name>.py` with a stable `SOURCE` and an `ingest(...)` returning persisted rows or a skipped/unavailable result, with content-derived `raw_id`s. Keep no prompt or response bodies.
2. Register it with the provider framework (ingest, quota, activity, admin). Do not branch on providers in aggregation.
3. Add `pricing/<provider>.yaml` (below). If the source is invoice-authoritative, mark it an exact usage source.
4. Register display metadata; pay-as-you-go sources set `isPayg`.
5. Add an offline fixture under `tests_spend/fixtures/` and tests for success, skip, partial and idempotent re-ingest.
6. Label experimental sources in [docs/providers.md](docs/providers.md), the README matrix and the UI.

## Adding a price revision

Each row in `pricing/*.yaml` needs `model_key`, per-million-token `input`, `cached_input`, `cache_write` and `output` rates, `effective_from` and an official `https://` `source_url` (no resellers). Optional: `aliases`, `effective_to`, long-context multipliers, cache-write variants. Revisions of one `model_key` must not overlap: set the old card's `effective_to` (exclusive) to the next `effective_from`. Events before the first `effective_from` stay unpriced; do not back-date. `exact` is billed math; `derived` is published-rate attribution of included-plan usage. For an unpriced model, store the event as unpriced; never invent spend.

## Documentation

A user-visible change updates the relevant `docs/` page or README matrix in the same pull request. Keep relative links valid, document behavior as shipped (including what is unavailable), and regenerate screenshots from `burnrate demo` / `burnrate desktop --demo`.

## Commits and pull requests

Use [Conventional Commits](https://www.conventionalcommits.org/) with a short scope (`feat(desktop):`, `fix(hub):`, `docs(readme):`). Imperative subject under about 72 characters; the body explains why. A pull request describes the problem and approach, states how it was verified, includes tests, passes CI, has no secrets or unrelated formatting, and links its issue. Do not push to `prod`.

Questions go in [issues](https://github.com/kamol-nazarov/myBurnRate/issues), without secrets.
