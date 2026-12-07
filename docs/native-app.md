# Native Desktop App

myBurnRate's desktop window renders a compact, frameless interface using Edge WebView2 on Windows (with an automatic Tk/ttk fallback when WebView2 is unavailable) and offline-bundled **Inter** and **JetBrains Mono** fonts — no CDN or font network calls.

## Opening & CLI flags

From a Windows release install, launch **myBurnRate** from the Start Menu or Desktop shortcut. From a Python 3.12 install:

```powershell
burnrate desktop                  # Normal native window (starts local service if needed)
burnrate desktop --demo           # Synthetic 30-day dataset; no local collection or network
burnrate desktop --check-only     # Verify native desktop widget support
burnrate desktop --port 17331     # Target a specific local port (default BURNRATE_PORT or 17331)
```

On Windows source installs where a security product blocks an unsigned frozen binary, run `pythonw -m spend_app desktop` inside your Python 3.12 environment instead of adding antivirus exclusions.

Closing the window leaves the local service collecting in the background and minimizes to the system tray (reopen from the tray or Start Menu). If an older background service is already running after an upgrade, restart it so the desktop connects to the matching backend. *(Setting `BURNRATE_USAGE_ONLY=1` manually disables quota polling, live-agent polling, forecasts, and notifications; the normal desktop launch runs the full local collector.)*

## First-run setup

On first launch, myBurnRate opens a guided setup (click **Set up later** to skip and reopen anytime from Settings):

1. **This computer:** Name this machine and choose **Just this computer** (local-only, no account), **Join my hub** (sign in to a self-hosted hub or Cloud account), or **Make this the hub**.
2. **What we found:** Shows each detected tool, whether usage and plan meters are live, and switches for default-on quota endpoints (Z.AI, OpenCode Go, Muse Code). Extra Claude accounts and OpenCode profiles appear on their own rows.
3. **Plans & balances:** Review auto-suggested plans (confirm prices before adding) and connect optional OpenRouter or DeepSeek API keys in **Settings → Sources** (stored in your OS credential store).
4. **Check:** Preview HUD cards, configure desktop notifications (**Send a test**), **Copy diagnostics**, and finish. Collection runs asynchronously in the background while you review setup.

## Everyday use

- **Navigation (`Limits | Spend | Plans`):** Jump between urgency-sorted plan headroom, spend analytics, and per-plan value multiples.
- **Limits view:** Tight and at-risk plan windows rise to the top with refill timelines (`usable at this pace` vs. `dry before refill`). Healthy and pay-as-you-go balance cards pack into a two-column grid at `410 px+`. Click any card to expand all windows, reset countdowns, saved Codex speed (`Standard`, `Fast`, `Ultrafast`), and a token ledger (fresh input, cached input, cache writes, output, reasoning, and API-equivalent value). Reorder cards by dragging or with `Alt+↑` / `Alt+↓`; reset order in **Settings**.
- **Spend view:** Switch between `Today`, `7 days`, `Month`, and `All`, filtered to **All computers** or a single machine. Inspect interval bars and cumulative spend by hovering or using arrow keys. The summary strip displays burn rate, cache hit share, and value vs. configured plans (account-wide on **All computers**). Selecting a tool narrows the headline, its bars, burn rate and cache hit to that tool over the same span (`Today` still starts at local midnight); value vs. plans then shows `—` with `all tools`, because plans are compared across every tool, and **Where money leaks** stays an account-wide figure. Organization API feeds stay separate from local tool sessions.
- **Plans view:** Compares accrued configured subscription cost against API-equivalent usage; manage terms under **Settings → Plans**.
- **Docked bottom bar:** One-click access to **Diagnostics** (freshness, recovery CTAs, redacted support bundle), **Share week** (copies a 7-day summary image without repository names), **Keep on top**, **Density** (Compact / Comfortable), and **Settings** (General, Sources, Plans, Computers/Account, Appearance).
- **Offline & missing data:** Loading states never fake `$0.00`. Missing rates stay **Unpriced** (`—`), partial totals show a known-subtotal floor (`≥`), and if a hub is unreachable the app explicitly labels **Local copy** rather than showing another machine as zero.

## Floating corner pill (Shrink to tab)

Click **Shrink to tab** in the title bar (or **Show tab** in the tray menu) to collapse myBurnRate into a `40 px` always-on-top corner capsule with no taskbar button:

- Shows today's live spend, the `#1` most urgent limit (or lowest balance), a `+N` badge for remaining calm providers, and an in-place refresh button.
- Hover or focus to unfurl a peek card with burn rate, cache reuse share, at-risk bars, and an expandable **All fine** list.
- Drag from anywhere to dock on any screen edge; optional auto-fade hides it softly when not hovered. Click the launch arrow to restore the full window. myBurnRate remembers whichever surface you left open.

## Pace forecasts & desktop notifications

Quota windows with a known reset and fresh samples add a pace forecast (`hours remaining = (100 − percent used) / percent per hour`):

- Pace samples record at most once a minute and are kept for 48 hours. Velocity uses the last 60 minutes (falling back to 24 hours if flat, or measured token burn inside the open window when quota polling is stale so active warnings never vanish). Idle minutes never trigger false run-dry alerts.
- **States:** runs dry after reset → **comfortable**; within 12 hours of reset → **tight** (amber); earlier than that → **will run dry** (red, e.g., `dry in ~38h (6h before reset)`). Windows without resets (OpenRouter/DeepSeek balances, Desktop-only Claude history) are excluded.

The desktop service sends native Windows notifications (`spend_app/notify.py`) even when the window is closed:

- Triggers: a window crosses its alert threshold (default **90%**, optional **97%** second tier), a window is projected to run dry before reset (once ≥50% used), a meter is held/stale for over 1 hour (excluding closed Antigravity / idle Muse), or hub sync fails for over 15 minutes.
- Each trigger fires once per window or outage stretch. Quiet hours default to **22:00–07:00** in `SPEND_TIMEZONE` (bypassed only if run-dry is under 2 hours away).
- Toggle individual kinds in Settings/Setup, or disable all notifications with `BURNRATE_DESKTOP_NOTIFICATIONS=0`.

## Install and update

Windows releases ship `myBurnRate_<version>_x64-setup.exe`. It installs per user (no admin prompt) into `%LOCALAPPDATA%\Programs\BURNRATE` with Start Menu and Desktop shortcuts, keeping your data separate in `%LOCALAPPDATA%\BURNRATE`. `/S` installs silently. Uninstalling leaves your data untouched unless you explicitly opt in interactively.

Installed copies (marked by `BURNRATE.installed` beside `BURNRATE.exe`) check `https://github.com/kamol-nazarov/myBurnRate/releases/latest/download/native-latest.json` about a minute after launch and daily thereafter, or on demand via **Settings → General → Check for updates**. Clicking **Install & restart** downloads into `%LOCALAPPDATA%\BURNRATE\updates` and runs silently (`/S /UPDATE`) **only** after every check passes:

- Exact release URL on `github.com` (redirects limited to GitHub release-asset hosts over HTTPS);
- Download size ≤ 300 MiB matching feed `size` and `sha256` exactly;
- Ed25519 minisign signature matches the pinned app key and signs the exact installer filename;
- Version is strictly newer than the running build;
- When the running executable is Authenticode-signed, the installer carries a valid signature from the same publisher.

Managed Python installs under `%LOCALAPPDATA%\BURNRATE\native-python` support the same verified **Install & restart** flow for signed release wheels, backing up both the database and runtime first and rolling back automatically if installation fails. Any file that fails verification is deleted immediately. Set `BURNRATE_NO_UPDATE_CHECK=1` to disable all update checks (see [privacy.md](privacy.md#update-checks-native-app)).

## Build the portable app and installer

```powershell
python -m pip install pyinstaller==6.22.3
python packaging/build_native.py                      # portable zip (+ installer if makensis is on PATH)
python packaging/build_native.py --require-installer  # fail if NSIS is missing
```

Outputs land in `packaging/build/`: `native/BURNRATE/BURNRATE.exe` (keep `_internal` beside it), `BURNRATE-native.zip`, and `myBurnRate_<version>_x64-setup.exe` (via [NSIS](https://nsis.sourceforge.io/) or `BURNRATE_MAKENSIS`). Signing is documented in [code-signing.md](code-signing.md#signing-a-local-native-build). Verify a frozen build with `BURNRATE.exe --demo --smoke-test` or `python scripts/smoke-native.py`.
