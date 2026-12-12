# myBurnRate

**The local-first cost meter for AI coding agents.** See what Claude Code, Codex, OpenCode, Grok Build, Antigravity, Muse Code, and the rest are worth at published API rates, which plan window runs out first, and what each repository costs — in one compact desktop window or a `40 px` floating corner pill.

myBurnRate reads the usage your tools already record on your computer, prices it against effective-dated official rate cards, and tracks what is left of every plan window or prepaid balance. It listens on `127.0.0.1` only — no proxy, no telemetry, and no prompts, code, or responses are ever stored.

[![CI](https://github.com/kamol-nazarov/myBurnRate/actions/workflows/ci.yml/badge.svg?branch=prod)](https://github.com/kamol-nazarov/myBurnRate/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/kamol-nazarov/myBurnRate?sort=semver&label=release)](https://github.com/kamol-nazarov/myBurnRate/releases/latest)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Platforms](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-4c566a)](#install)

> **Current release:** `v0.6.26` (unreleased) · [Release notes](docs/releases/RELEASE-0.6.26.md) · [Changelog](CHANGELOG.md)

**Start here:** [connect a provider](docs/providers.md#connecting-sources) · [where a number came from](docs/pricing.md#methodology) · [stale or missing data](docs/troubleshooting.md)

<p align="center">
  <img src="docs/images/native-desktop.png" width="760" alt="The myBurnRate desktop window in Light and Dark themes: daily-spend header with Limits, Spend and Plans tabs, urgency-sorted pace timelines, two-column provider cards, an expanded Claude Code breakdown, and a docked bottom utility bar">
</p>

<p align="center"><sub>Screenshots use synthetic sample data from <code>burnrate desktop --demo</code>.</sub></p>

## Why myBurnRate

- **One window, or a `40 px` corner pill, for every tool**, each isolated so one experimental outage never breaks the rest.
- **Published API value, not just tokens:** effective-dated official list prices (cache reads, 5m/1h cache writes, long-context tiers, peak hours) beside your configured subscriptions.
- **Plan headroom and run-dry alerts** for every 5-hour, weekly and monthly window.
- **Defensible numbers:** exact, derived (`≈`), partial (`≥`) and unavailable (`—`) stay separate; missing data never renders as `$0.00`.
- **Local-first:** loopback-only listener (`127.0.0.1:17331`), read-only harness readers, OS keychain for optional keys, offline fonts, zero telemetry.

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

**Exact** (plain currency) needs an invoice-authoritative source *and* an exact rate card. **Derived** (`≈`) is published API-rate attribution of plan usage, not a bill; **partial** is `≥`; **unavailable** is `—`, never `$0`. Subscriptions are prorated separately in Plans & Value and never mixed into API-equivalent totals. Full methodology: [docs/pricing.md](docs/pricing.md).

## Privacy, security & multi-computer sync

- **Loopback and read-only:** binds `127.0.0.1:17331`, opens harness stores read-only, never stores prompts, responses, diffs, code or credentials in SQLite. See [docs/privacy.md](docs/privacy.md) and [SECURITY.md](SECURITY.md).
- **Verified updates:** signed with a pinned Ed25519 minisign key; `BURNRATE_NO_UPDATE_CHECK=1` disables update checks.
- **Multi-computer hubs:** sync computers to your own tailnet hub (`ghcr.io/kamol-nazarov/myburnrate-hub` or systemd; [docs/self-hosting.md](docs/self-hosting.md)) or run multi-tenant Cloud mode ([docs/cloud-deployment.md](docs/cloud-deployment.md)). A spoke falls back to a labeled **Local copy** when its hub is offline.

## Command line

`burnrate desktop [--demo]` opens the window, `burnrate serve` runs the API and collector, `burnrate doctor` checks health, and `burnrate wipe --credentials --data --yes` erases local credentials, database and caches. Every command and environment variable is in [docs/configuration.md](docs/configuration.md).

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

[Providers & sources](docs/providers.md) · [Pricing, plans & value](docs/pricing.md) · [Troubleshooting](docs/troubleshooting.md) · [Native desktop app](docs/native-app.md) · [Privacy](docs/privacy.md) · [Configuration & CLI](docs/configuration.md) · [Self-hosting](docs/self-hosting.md) · [Cloud deployment](docs/cloud-deployment.md) · [Architecture](docs/architecture.md) · [Contributing](CONTRIBUTING.md) · [Releasing](docs/releasing.md) · [Code signing](docs/code-signing.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md)

## Support, supply chain & license

- **Issues:** Open an [issue](https://github.com/kamol-nazarov/myBurnRate/issues) with paths, hostnames, and secrets redacted.
- **Security:** Report privately via [GitHub security advisories](https://github.com/kamol-nazarov/myBurnRate/security/advisories/new) ([SECURITY.md](SECURITY.md)). Conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
- **Code signing:** Free signing via [SignPath.io](https://about.signpath.io/) / [SignPath Foundation](https://signpath.org/) (pending approval; committers/approvers: [kamol-nazarov](https://github.com/kamol-nazarov); policy in [docs/code-signing.md](docs/code-signing.md)). Releases build on GitHub Actions from signed tags with `SHA256SUMS`, build provenance attestations, and pinned Ed25519 update signatures.
- **License:** [Apache License 2.0](LICENSE) (third-party notices and bundled fonts in [NOTICE](NOTICE)). myBurnRate is not affiliated with, endorsed by, or sponsored by OpenAI, Anthropic, Cursor, xAI, Google, Z.AI, OpenRouter, DeepSeek, Requesty, Traycer, or Muse.
