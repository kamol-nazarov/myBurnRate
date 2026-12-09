# Native Desktop App

The desktop window is a compact, frameless interface on Edge WebView2 (Tk/ttk fallback when WebView2 is unavailable) with offline-bundled **Inter** and **JetBrains Mono** fonts; no CDN or font network calls.

## Opening & CLI flags

Launch **myBurnRate** from the Start Menu or Desktop shortcut, or from a Python 3.12 install:

```powershell
burnrate desktop                  # Normal window (starts the local service if needed)
burnrate desktop --demo           # Synthetic 30-day dataset; no collection or network
burnrate desktop --check-only     # Verify native widget support
burnrate desktop --port 17331     # Specific local port (default BURNRATE_PORT or 17331)
```

If a security product blocks an unsigned frozen binary on a source install, run `pythonw -m spend_app desktop` instead of adding antivirus exclusions.

Closing the window keeps the service collecting and minimizes to the tray. After an upgrade, restart any older background service so the desktop connects to the matching backend. (`BURNRATE_USAGE_ONLY=1` disables quota polling, live-agent polling, forecasts and notifications.)

## First-run setup

A guided setup opens on first launch (**Set up later** skips it; reopen from Settings):

1. **This computer:** name it and choose **Just this computer** (no account), **Join my hub** (self-hosted hub or Cloud account) or **Make this the hub**.
2. **What we found:** detected tools, whether usage and plan meters are live, and switches for the default-on quota endpoints (Z.AI, OpenCode Go, Muse Code). Extra Claude accounts and OpenCode profiles get their own rows.
3. **Plans & balances:** confirm suggested plan prices; connect optional OpenRouter or DeepSeek keys in **Settings → Sources**.
4. **Check:** preview HUD cards, set notifications (**Send a test**), **Copy diagnostics**, finish. Collection runs in the background meanwhile.

## Everyday use

- **`Limits | Spend | Plans`.** *Limits*: tight and at-risk windows rise to the top with refill timelines (`usable at this pace` vs. `dry before refill`); cards expand to every window, reset countdown, saved Codex speed and a token ledger; reorder by dragging or `Alt+↑` / `Alt+↓` (reset in **Settings**). *Spend*: `Today`, `7 days`, `Month`, `All`, for **All computers** or one machine, with burn rate, cache hit share and value vs. plans; selecting a tool narrows the headline, bars, burn rate and cache hit to it (value vs. plans shows `—`, since plans span all tools). *Plans*: accrued plan cost vs. API-equivalent usage; manage terms in **Settings → Plans**.
- **Bottom bar:** **Diagnostics** (freshness, recovery actions, redacted support bundle), **Share week** (7-day image without repository names), **Keep on top**, **Density**, **Settings** (General, Sources, Plans, Computers/Account, Appearance).
- **Missing data:** loading never fakes `$0.00`. Missing rates stay **Unpriced** (`—`), partial totals show a floor (`≥`), and an unreachable hub is labeled **Local copy** rather than showing another machine as zero.

## Floating corner pill (Shrink to tab)

**Shrink to tab** in the title bar (or **Show tab** in the tray) collapses the app to a `40 px` always-on-top capsule with no taskbar button. It shows today's spend, the most urgent limit (or lowest balance), a `+N` badge for calm providers and a refresh button. Hover or focus unfurls a card with burn rate, cache share, at-risk bars and an **All fine** list. Drag to any screen edge; optional auto-fade; the launch arrow restores the window, and the app remembers which surface you left open.

## Pace forecasts & desktop notifications

Windows with a known reset and fresh samples get a forecast (`hours remaining = (100 − percent used) / percent per hour`). Samples record at most once a minute for 48 hours; velocity uses the last 60 minutes (24 hours if flat, or measured token burn when quota polling is stale); idle minutes never raise false alerts. **Comfortable** = runs dry after reset; **tight** (amber) = within 12 hours of reset; **will run dry** (red, e.g. `dry in ~38h (6h before reset)`) = earlier. Windows without resets (OpenRouter/DeepSeek balances, Desktop-only Claude history) are excluded.

Native Windows notifications (`spend_app/notify.py`) fire even with the window closed, once per window or outage, when:

- a window crosses its alert threshold (default **90%**, optional **97%**);
- a window is projected to run dry before reset (once ≥50% used);
- a meter is held or stale for over 1 hour (excluding closed Antigravity / idle Muse);
- hub sync has failed for over 15 minutes.

Quiet hours default to **22:00–07:00** in `SPEND_TIMEZONE` (bypassed if run-dry is under 2 hours away). Toggle kinds in Settings/Setup, or `BURNRATE_DESKTOP_NOTIFICATIONS=0` for none.

## Install and update

`myBurnRate_<version>_x64-setup.exe` installs per user (no admin prompt) into `%LOCALAPPDATA%\Programs\BURNRATE` with Start Menu and Desktop shortcuts; data stays in `%LOCALAPPDATA%\BURNRATE`. `/S` installs silently. Uninstalling keeps your data unless you opt in interactively.

Installed copies (`BURNRATE.installed` beside `BURNRATE.exe`) check `https://github.com/kamol-nazarov/myBurnRate/releases/latest/download/native-latest.json` a minute after launch and daily, or via **Settings → General → Check for updates**. **Install & restart** downloads to `%LOCALAPPDATA%\BURNRATE\updates` and runs silently (`/S /UPDATE`) **only** after every check passes:

- exact release URL on `github.com` (redirects only to GitHub release-asset hosts over HTTPS);
- size ≤ 300 MiB matching the feed's `size` and `sha256`;
- Ed25519 minisign signature from the pinned app key over the exact installer filename;
- version strictly newer than the running build;
- if the running executable is Authenticode-signed, a valid signature from the same publisher.

Managed Python installs (`%LOCALAPPDATA%\BURNRATE\native-python`) use the same flow for signed release wheels, backing up the database and runtime first and rolling back on failure. A file that fails verification is deleted at once. `BURNRATE_NO_UPDATE_CHECK=1` disables all checks (see [privacy.md](privacy.md#update-checks-native-app)).

## Build the portable app and installer

```powershell
python -m pip install pyinstaller==6.22.3
python packaging/build_native.py                      # portable zip (+ installer if makensis is on PATH)
python packaging/build_native.py --require-installer  # fail if NSIS is missing
```

Outputs land in `packaging/build/`: `native/BURNRATE/BURNRATE.exe` (keep `_internal` beside it), `BURNRATE-native.zip`, and `myBurnRate_<version>_x64-setup.exe` (via [NSIS](https://nsis.sourceforge.io/) or `BURNRATE_MAKENSIS`). Signing: [code-signing.md](code-signing.md#signing-a-local-native-build). Verify a frozen build with `BURNRATE.exe --demo --smoke-test` or `python scripts/smoke-native.py`.
