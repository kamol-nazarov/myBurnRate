# myBurnRate

**The local-first cost meter for AI coding agents.** See what Claude Code, Codex, OpenCode, Grok Build, Antigravity, Muse Code, and the rest are worth at published API rates, which plan window runs out first, and what each repository costs — in one compact desktop window or a `40 px` floating corner pill.

myBurnRate reads the usage your tools already record on your computer, prices it against effective-dated official rate cards, and tracks what is left of every plan window or prepaid balance. It listens on `127.0.0.1` only — no proxy, no telemetry, and no prompts, code, or responses are ever stored.

[![CI](https://github.com/kamol-nazarov/myBurnRate/actions/workflows/ci.yml/badge.svg?branch=prod)](https://github.com/kamol-nazarov/myBurnRate/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/kamol-nazarov/myBurnRate?sort=semver&label=release)](https://github.com/kamol-nazarov/myBurnRate/releases/latest)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Platforms](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-4c566a)](#install)

> **Current release:** `v0.6.21` · [Release notes](docs/releases/RELEASE-0.6.21.md) · [Changelog](CHANGELOG.md)

**Start here:**
- **Connect a provider or API key:** [Providers & Sources](docs/providers.md#connecting-sources)
- **Where a displayed number came from:** [Pricing, Plans & Value](docs/pricing.md#methodology)
- **Diagnose stale or missing data:** [Troubleshooting & Diagnostics](docs/troubleshooting.md)

<p align="center">
  <img src="docs/images/native-desktop.png" width="760" alt="The myBurnRate desktop window in Light and Dark themes: daily-spend header with Limits, Spend and Plans tabs, urgency-sorted pace timelines, two-column provider cards, an expanded Claude Code breakdown, and a docked bottom utility bar">
</p>

<p align="center"><sub>Screenshots use synthetic sample data from <code>burnrate desktop --demo</code>.</sub></p>

## Why myBurnRate

- **One window — or a `40 px` corner pill — for every tool.** Claude Code, Codex, OpenCode, ZCode, Grok Build, Antigravity, Muse Code, and prepaid balances sit side by side, each isolated so one experimental outage never breaks the rest.
- **Published API value, not just tokens.** Recorded tokens are valued at effective-dated official list prices (including cache reads, 5m/1h cache writes, long-context tiers, and peak hours) alongside your configured subscriptions.
- **Plan headroom & run-dry alerts.** Every 5-hour, weekly, and monthly window shows remaining share, reset countdown, and pace timelines, with desktop alerts before a window runs dry.
- **Defensible numbers.** Exact, derived (`≈`), partial (`≥`), and unavailable (`—`) stay strictly separated — missing data never renders as `$0.00`.
- **Local-first privacy.** Loopback-only listener (`127.0.0.1:17331`), read-only harness readers (`mode=ro`), OS keychain for optional keys, offline-bundled **Inter** and **JetBrains Mono** fonts, and zero telemetry.

<p align="center">
  <img src="docs/images/corner-pill.png" width="740" alt="The myBurnRate floating corner pill in Light and Dark themes: a compact 40 px capsule showing today's spend and most urgent limit, unfurling a hover-to-peek card with burn rate, cache hit share, at-risk limits, and calm providers">
</p>

See the [native desktop guide](docs/native-app.md) for everyday HUD features, the floating corner pill, pace forecasts, and desktop notifications.

## Install

### Windows 10 or 11 — native desktop app (recommended)

Run in PowerShell (installs per user into `%LOCALAPPDATA%\Programs\BURNRATE`, no admin prompt; data lives separately in `%LOCALAPPDATA%\BURNRATE`):

```powershell
irm https://github.com/kamol-nazarov/myBurnRate/releases/latest/download/install-native.ps1 | iex
```

The script verifies `native-latest.json`, release URL, byte size, SHA-256 digest, and Ed25519 minisign signature against the pinned key before installing silently. You can also download `myBurnRate_<version>_x64-setup.exe` directly from the [latest release](https://github.com/kamol-nazarov/myBurnRate/releases/latest). Installed copies and managed Python installs support verified one-click **Install & restart** updates under **Settings → General → Check for updates**.

### Every platform (Python 3.12 wheel)

myBurnRate is not published on PyPI (do not run `pip install burnrate`). Install the release wheel directly, replacing `<version>` with the [latest release](https://github.com/kamol-nazarov/myBurnRate/releases/latest):

```bash
python -m pip install "https://github.com/kamol-nazarov/myBurnRate/releases/download/v<version>/burnrate-<version>-py3-none-any.whl"
```

**First launch on Windows:** while the SignPath Foundation code-signing application is pending, SmartScreen may warn on unsigned installers — choose **More info → Run anyway**, or verify the download first:

```bash
gh attestation verify myBurnRate_<version>_x64-setup.exe --repo kamol-nazarov/myBurnRate
gh attestation verify burnrate-<version>-py3-none-any.whl --repo kamol-nazarov/myBurnRate
sha256sum -c --ignore-missing SHA256SUMS
```

## Supported tools

| Tool | Usage & API-rate value | Plan or balance meter |
| --- | --- | --- |
| Claude Code *(+ extra accounts)* | Yes (local transcripts) | 5-hour & weekly (cached plan usage / Desktop history / Traycer) |
| Codex | Yes (local JSONL) | Weekly |
| OpenCode (Z.AI Coding Plan) & ZCode | Yes | Shared Z.AI 5-hour & weekly credits |
| OpenCode Go *(+ extra profiles)* | Yes | 5-hour, weekly & monthly |
| Grok Build | Yes | Weekly |
| Google Antigravity | Yes | Gemini & 3P 5-hour / weekly |
| Muse Code | Yes | 5-hour & weekly |
| Traycer *(experimental)* | Yes (OpenRouter / historical Grok) | — |
| OpenRouter *(via Traycer)* | Yes | Prepaid USD balance (management key) |
| DeepSeek | — | Prepaid USD balance (API key) |
| OpenAI & Anthropic Organizations | Opt-in (admin API key) | — |

Full file paths, network hosts, multi-account setup, and double-count rules live in [docs/providers.md](docs/providers.md).

## How the numbers work

| Label | Meaning | Display |
| --- | --- | --- |
| **Exact** | Invoice-authoritative source *and* `exactness: exact` YAML rate card | Plain currency |
| **Derived** | Published API-rate attribution of plan usage (not a bill) | `≈` (or `≥` when partial) |
| **Unavailable** | Missing file, skipped key, incomplete telemetry, or unpriced model | `—` (never `$0`) |
| **Partial** | Window contains both priced and unpriced/incomplete events | Named partial + unpriced models |

Configured subscriptions are prorated separately and compared in Plans & Value without ever mixing into API-equivalent totals. See [docs/pricing.md](docs/pricing.md#plans-and-value) for the full methodology, cache counterfactuals, and proration rules.

## Privacy, security & multi-computer sync

- **Loopback & read-only:** Binds `127.0.0.1:17331` by default; opens harness SQLite stores with `mode=ro` + `PRAGMA query_only=ON`; never stores prompts, responses, diffs, code, or credentials in SQLite; stores optional keys in your OS credential store. See [docs/privacy.md](docs/privacy.md) and [SECURITY.md](SECURITY.md).
- **Verified updates:** Signed with a pinned Ed25519 minisign key (`BURNRATE_NO_UPDATE_CHECK=1` disables update checks completely).
- **Multi-computer hubs:** Sync laptops and desktops to your own tailnet hub (`ghcr.io/kamol-nazarov/myburnrate-hub` or systemd — see [docs/self-hosting.md](docs/self-hosting.md)) or deploy multi-tenant Cloud mode ([docs/cloud-deployment.md](docs/cloud-deployment.md)). Spokes fall back transparently to a labeled **Local copy** when a hub is offline.

## Command line

```text
burnrate desktop [--demo] [--port PORT]       Native desktop window
burnrate serve [--host H] [--port P]          Local API & collection service
burnrate demo                                 Synthetic API service in a temp folder
burnrate init | doctor                        Initialize DB / read-only health check
burnrate sync --token-file PATH               Push local usage to configured hub
burnrate machines list|revoke|delete-data     Manage connected computers on a hub
burnrate subscription add|list|apply          Effective-dated plans
burnrate backfill <source>                    Advanced historical import (CLI-only)
burnrate pricing-refresh | pricing-audit      Review rate cards and unpriced models
burnrate hub update --ssh HOST --tag vX.Y.Z   Update a self-hosted hub to a signed tag
burnrate wipe --credentials --data --yes      Erase local credentials, DB & caches
```

See [docs/configuration.md](docs/configuration.md) for all environment variables and CLI flags.

## Upgrade, uninstall & build from source

- **Upgrade:** Use **Settings → General → Check for updates → Install & restart** (backs up local data automatically), or upgrade the wheel with `python -m pip install --upgrade <wheel-url>`.
- **Uninstall:** Remove **myBurnRate** from Windows Installed Apps (leaves `%LOCALAPPDATA%\BURNRATE` intact unless you explicitly opt in), or run `burnrate wipe --credentials --data --yes`.
- **Build from source (CPython 3.12):**

```powershell
git clone https://github.com/kamol-nazarov/myBurnRate.git
cd myBurnRate
python -m pip install -e ".[dev]"
burnrate desktop --demo
python -m pytest
```

For Windows background service scripts, UI building (`python -m spend_app.ui.build`), and test gates, see [CONTRIBUTING.md](CONTRIBUTING.md). For PyInstaller/NSIS packaging, see [docs/native-app.md](docs/native-app.md#build-the-portable-app-and-installer).

## Documentation

| Document | What it covers |
| --- | --- |
| [Providers & sources](docs/providers.md) | Connecting local sources & API keys, multi-account setup, stability matrix & double-count rules |
| [Pricing, plans & value](docs/pricing.md) | Methodology, exact vs. derived vs. unpriced, 13 rate cards, subscriptions & value multiples |
| [Troubleshooting & diagnostics](docs/troubleshooting.md) | Freshness pills, `burnrate doctor`, status legend, backfill & backup/restore |
| [Native desktop app](docs/native-app.md) | Everyday HUD, corner pill, pace forecasts, notifications, verified updates & packaging |
| [Privacy](docs/privacy.md) · [Security](SECURITY.md) | Column/host disclosure, data wipe & vulnerability reporting |
| [Configuration & CLI](docs/configuration.md) | CLI commands and environment variables |
| [Self-hosting](docs/self-hosting.md) · [Cloud deployment](docs/cloud-deployment.md) | Tailnet hubs, Tailscale Serve, Docker backups & multi-tenant Cloud mode |
| [Architecture](docs/architecture.md) | Runtime flow, HTTP API surface, persistence & scheduler |
| [Contributing](CONTRIBUTING.md) · [Releasing](docs/releasing.md) | Dev setup, Windows scripts, test/UI gates & release workflow |
| [Code signing](docs/code-signing.md) · [Changelog](CHANGELOG.md) | Supply-chain signing policy and full version history |

## Support, supply chain & license

- **Issues:** Open an [issue](https://github.com/kamol-nazarov/myBurnRate/issues) with paths, hostnames, and secrets redacted.
- **Security:** Report privately via [GitHub security advisories](https://github.com/kamol-nazarov/myBurnRate/security/advisories/new) ([SECURITY.md](SECURITY.md)). Conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
- **Code signing:** Free signing via [SignPath.io](https://about.signpath.io/) / [SignPath Foundation](https://signpath.org/) (pending approval; committers/approvers: [kamol-nazarov](https://github.com/kamol-nazarov); policy in [docs/code-signing.md](docs/code-signing.md)). Releases build on GitHub Actions from signed tags with `SHA256SUMS`, build provenance attestations, and pinned Ed25519 update signatures.
- **License:** [Apache License 2.0](LICENSE) (third-party notices and bundled fonts in [NOTICE](NOTICE)). myBurnRate is not affiliated with, endorsed by, or sponsored by OpenAI, Anthropic, Cursor, xAI, Google, Z.AI, OpenRouter, DeepSeek, Requesty, Traycer, or Muse.
