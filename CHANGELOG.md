# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

This project is licensed under Apache-2.0.

## [Unreleased]

### Added

- **One deploy instruction ships the desktop update and the hub together.** `scripts/release_deploy.py` (behind `scripts/deploy-prod.ps1 -PrepareCandidate` and the new `-Deploy`) splits a release in two:
  - `prepare` runs ahead of time. It builds and pins the hub image candidate, opens the release pull request, waits until its checks pass, verifies the image's attestation, and pulls the image onto the hub host.
  - `deploy` is the owner's instruction. It refuses before changing anything unless the pull request is green and up to date, the image is attested, the hub answers, and this computer can sign with a trusted key. Then it merges the pull request and signs and pushes the version tag. The desktop build and the hub rollout run in parallel. The release is published as Latest only when the hub runs the pinned digest and is healthy; if not, the hub's previous image goes back. It prints one result: the update link, the hub's running digest and health, and the elapsed time against a 300-second budget. Running it again resumes.

  The deploy also guards its own inputs. It refuses a release pull request that changes the release machinery, and a pinned image built from code the release has since changed; `prepare` rebuilds the image in that case. The merge names the exact commit whose checks passed, and a local tag left by an interrupted run no longer blocks the next. The script goes to the hub byte for byte; Windows text mode would have sent CRLF.

  `tests_spend/test_release_deploy.py` covers every refusal, the retries (including a dropped connection, a late approval and a stale re-run read), a resume that can still undo the hub, and both rollback paths, with a fake clock.
- **Hub rollout by image digest with automatic rollback.** `deploy/hub/rollout.sh` runs as root on the hub host and has four commands: `prepare`, `rollout`, `restore` and `status`.
  - A rollout first checks that the version tag is annotated, signed by a key in the host's trusted list, on the expected commit, and pins exactly the digest being deployed. It then backs up the database (keeping the newest five copies), records what it replaces, switches the compose project's image, and waits until the hub is healthy on that digest.
  - If the hub does not turn healthy, it puts the previous image back. If the new image had raised the database's schema version, it first puts the backup back too. A restore after a release that raised the schema version is refused, and the healthy hub is left alone.
  - `rollout` and `restore` run as their own systemd unit, so a dropped ssh connection cannot stop a switch halfway; a retry with the same request id gets that rollout's result.
  - Docker calls are time-limited, an image already on the host is not pulled again, and the last line is JSON.
  - `deploy/hub/compose.loopback.yaml` runs the container behind Tailscale Serve on `127.0.0.1:17331`, with the limits of a hardened systemd unit. It can keep an existing hub's data folder, owner and paths in place.
  - `docs/hub-container.md` is the migration runbook. The project's own hub was moved with it: about 6 seconds without the hub, and a switch now takes about 6 seconds on that host.
  - `tests_spend/test_hub_rollout.py` drives the script with stand-ins for Docker and systemd.
  - `tests_spend/test_hub_rollout_docker.py`, run by the new `.github/workflows/hub-rollout.yml`, rehearses it on real Docker with the published 0.6.20 and 0.6.21 images, including the detached unit.

### Security

- **Version tags must be signed by a trusted key before anything is built or promoted from them.** `release.yml` and the tag path of `hub-image.yml` now start with `.github/scripts/verify_release_tag.sh`. It requires an annotated tag on the workflow's commit and on `prod`. The tag must be signed by a key in `.github/release-allowed-signers` as the list stood before the release merged, read from the tagged commit's first parent, even in a shallow checkout. Neither a tag nor the release it is on can add the key it is signed with. `tests_spend/test_release_tag_trust.py` runs the check with real git and throwaway keys.
- **The old `-DeployHub` path is gone.** It verified the tag without a trusted key list and edited the compose file with `sed`. `-NoPublish` is gone too: publishing is now gated on a healthy hub.

## [0.6.21] - 2026-12-07

### Changed

- **CI: one run per pull request commit, and the Windows tests split across four runners.** `.github/workflows/ci.yml` and `native-desktop.yml` started on every push and on every pull request, so each pull request commit ran all ten required checks twice and a merge waited for both. They now start on pull requests, on pushes to `prod` and `release/**`, and by hand (`workflow_dispatch`). The Windows test job, about 27 minutes on one runner against about 2 on Linux and macOS, now runs as four `pytest-windows-shard` jobs side by side. `.github/scripts/shard_tests.py` puts every test file in exactly one shard, and a `pytest (windows-latest)` job reports their combined result, so the required check names are unchanged. `tests_spend/test_ci_shards.py` checks that no test file is left out, that the reporting job fails when a shard fails, is cancelled or is skipped, and that each workflow keeps a single trigger per pull request commit. Test job time limits drop from 45 to 20 minutes.
- **CI runs only when a pull request is ready to merge.** Every job in `ci.yml` and `native-desktop.yml` now skips on a draft pull request, marking it ready for review runs them all, and so does each push after that. The push triggers on `prod` and `release/**` added above are gone: `prod` takes a pull request only when its branch is up to date and every required check has passed, so a run after the merge repeated one that had just passed. Manual runs (`workflow_dispatch`) stay. Dependabot no longer rebases its pull requests by itself (`rebase-strategy: disabled` in `.github/dependabot.yml`), because each rebase started a full run. `tests_spend/test_ci_shards.py` checks the triggers and that every job carries the draft condition. `CONTRIBUTING.md` and step 4 of `docs/releasing.md` say how to work with it.

### Fixed

- **A hub refused most HUD usage reads.** A hub runs one heavy read at a time and answered `503` at once to any other that arrived meanwhile. A paired computer asks its hub for the HUD limits (`/api/spend/hud`) and the HUD usage (`/api/spend/hud/usage`) back to back on every refresh, so the second was refused while the first was still running, about 0.2 seconds on a production hub. That hub's log showed 53% of HUD usage reads refused in one day and 89 to 98% in the week before; after five minutes without a successful read a computer falls back to showing only its own usage. `BoundedReadExecutor` in `spend_app/bounded_reads.py` now lets up to eight reads wait up to three seconds for their turn (`BOUNDED_READ_QUEUE` and `BOUNDED_READ_WAIT_SECONDS` in `spend_app/api.py`). A read still waiting after that, or one that finds the waiting places full, gets the same `503` with `Retry-After: 1` as before, and a read that has started is never cut short. Both limits are fixed, so read work still cannot pile up without bound. The fix is on the hub: computers already installed need no update.
- **Claude Code workflow sub-agent usage not counted since 0.6.20.** The folder skip list added to `spend_app/adapters/claude_local.py` in 0.6.20 matched every folder named `workflows`, so the transcripts Claude Code writes under `<session>/subagents/workflows/<run>/agent-*.jsonl` were never read while each pass still reported success, understating Claude spend, tokens and burn rate for anyone running workflows. Removed `workflows` from the list (a run's `journal.jsonl` is not a transcript and is skipped by path instead), and `session_id_for_path` in `spend_app/claude_session_lanes.py` now attributes a workflow sub-agent to its parent session, so its usage lands on the same account lane. Usage missed since the upgrade is still on disk and is stored by the next pass. Added regression coverage in `tests_spend/test_claude_workflow_usage.py` and `tests_spend/test_claude_session_lanes.py`.
- **The CI lockfile check could not fail.** The required `supply chain (lock, npm)` step in `.github/workflows/ci.yml` runs several commands in one PowerShell step, and PowerShell reports only the last command's exit code, so a failing `uv lock --check` was discarded and a pull request that changed dependency ranges in `pyproject.toml` without regenerating `uv.lock` went green. The step now stops at the first failing command and exports with `--locked` instead of `--frozen`, which refuses a stale lock; the headers of the four `requirements-*.txt` exports and the commands in `CONTRIBUTING.md` name the new flag. The hash-locked install steps in `.github/workflows/release.yml` and `.github/workflows/native-desktop.yml` stop at the first failure too. Added a regression test in `tests_spend/test_ci_fail_fast.py`.
- **Anthropic and OpenAI organization usage and reported charges stored twice after one failed identity lookup.** A reporting pass on which the provider did not confirm the organization (Anthropic's `/v1/organizations/me` timing out or returning an error, or OpenAI omitting the `openai-organization` header) stored the same buckets a second time under unscoped ids, which doubled organization tokens, value and provider-reported charges for the 7-day window for good. `spend_app/adapters/report_pages.py` now files such a pass under the organization the same key was last confirmed for: the unchanged key earlier in the same run, or the same saved key after a restart, recognised by its credential reference and never by anything made from the key. When nothing vouches for the key, for example right after it is replaced, the pass is retried at the next cadence instead of being stored. An install that never saw an organization identity stores and reports as before. A one-time repair (`spend_app/organization_store.py`, run from `spend_app/db.py` after a verified backup to `backups/pre-organization-twin-repair-*.db`) removes already-doubled unscoped rows from `usage_events`, `unpriced_usage_events` and `provider_cost_buckets` on every database including a hub; the removal reaches a paired hub through the usage journal, and `spend_app/provider_cost_sync.py` lets a scoped charge replace the same computer's unscoped copy. Added regression coverage in `tests_spend/test_organization_accounting.py` and `tests_spend/test_organization_twin_repair.py`.
- **Deleting a revoked computer's data left it in the automatic backups, and corruption recovery could bring it back.** `delete_machine_data` in `spend_app/machine_data.py` (behind `burnrate machines delete-data` and `POST /api/machines/{id}/data/delete`, on a hub and in Cloud mode) now removes every database copy BURNRATE itself had put in `backups/` (daily `auto-verified-*`, pre-update and pre-repair copies) once the live delete has committed, then takes one fresh verified backup, so recovery restores a copy without the deleted rows and with the deletion marker. `--keep-backup` still keeps its explicit pre-delete copy; without it, copies kept by earlier deletes are removed too. `maybe_create_verified_backup` in `spend_app/db.py` discards a daily backup that was still being copied when a delete committed, the result and the CLI report any backup that could not be removed, and `docs/privacy.md` says what happens to backups. Added regression coverage in `tests_spend/test_audit_0620_deleted_data_backups.py`.
- **Three wrong figures computed in the desktop page.** Fixed in `spend_app/ui/js/10_hero_chart.js`, `20_limits_cards.js`, `50_settings_connections.js` and `90_h9_analytics.js` (rebuilt `spend_app/wealthfront_ui.html`), with regression tests in `tests_spend/test_page_math.py` that run the page's own functions under Node and the built page in headless Chrome.
  - **Headline for usage that has no price:** when every call in the selected period is on a model without a price card, the main total now reads `Unpriced` instead of counting to `$0.00` beside a real token count.
  - **Burn rate on the `15m` and `30m` ranges:** the hourly rate and the `of plan cost` multiple now use the range's real length. A one-hour floor meant for a range that has only just begun understated both by 4× on `15m` and 2× on `30m`; it now applies to calendar ranges only.
  - **Per-plan value chip:** the `N× · $X value` chip in the Plans card and in Settings now divides by the plan cost accrued over the selected span (the figure behind `of plan cost`, split between plans by monthly price) in every period. All time no longer compares everything ever used with a single month's fee, This month agrees with the headline figure, and a plan whose usage is all unpriced shows `—` instead of `0× · unused`.
- **A hub address typed into the app survives re-sign-in, and sign-out now reaches the hub (0.6.20 audit findings T7c-1, G7-extra-1 and T7c-2).** On builds without `BURNRATE_HUB_URL` or a built-in hub, a later sign-in that sends no address no longer deletes the stored one (`spend_app/wealthfront/account_bridge.py`), so listing or removing computers and changing the password keep working; an install that already lost its address recovers it from the origin that issued its credentials. Sign-out now ends the owner session and removes this computer on the hub or Cloud account that issued them, using the address captured before local state is cleared, instead of returning `NET-001` without contacting it. A queued sign-out revocation is only ever sent to the origin recorded on it (`spend_app/connection_secrets.py`): sign-out records the issuing origin on every entry it queues, and an older entry with no recorded origin is dropped with a log line instead of being sent to whichever server is signed in to next. When the hub cannot be reached, the account card now says this computer is signed out but the hub was not told (`spend_app/ui/js/60_h5_cloud.js`, rebuilt `spend_app/wealthfront_ui.html`). Added regression coverage in `tests_spend/test_audit_0620_hub_address_sign_out.py` and `tests_spend/test_h5_desktop_account_ui.py`.
- **The in-place updater is now run by the test suite, and its pip check works under Windows PowerShell 5.1.** Added `tests_spend/test_wheel_update_worker.py` (Windows only), which runs the real `spend_app/wheel_update.ps1` against a throwaway runtime and synthetic wheels, without the network: one update that installs and relaunches, and one release that fails its startup check and must put the previous runtime back. Running it showed that the worker's check for an installed pip always failed, because PowerShell 5.1 dropped the double quotes from its inline Python. Every update therefore re-ran `ensurepip` and left a traceback in the update diagnostics; the check now uses single quotes.
- **Computers catch a hub up by themselves after it is restored from a backup.** A hub rolled back to an older database is behind the position each computer remembers, so every sync was refused, yet recorded as a success, until the computer was signed out and in again. `sync_once` in `spend_app/sync.py` now goes back to the hub's position and sends again what the hub lost: only the later changes when the computer's journal still holds that position (`prune_usage_changes` in `spend_app/db.py` keeps the last 20,000 acknowledged checkpoints for this), otherwise the whole usage history on a new branch, as signing in again does. Provider-reported charges are sent again too. Limit readings and the live-run list stay in each request until the hub applies one, so they arrive in the cycle that recovers and are no longer dropped after a lost reply. A cycle the hub refuses is recorded as a failed sync (`maybe_run_configured_spoke_sync` in `spend_app/setup_wizard.py`; `burnrate sync --once` exits with 2), and Diagnostics describes that problem instead of advising a hub update (`spend_app/freshness.py`). Nothing sent to or returned by a hub changed, so 0.6.20 hubs and computers keep syncing. Added `tests_spend/test_sync_hub_restore.py`.
- **One folder that could not be read stopped a whole source, and the Codex weekly meter stopped working past 5,000 session files (0.6.20 audit findings T1b-2 and T4a-2).** Fixed in `spend_app/connection_paths.py`, `spend_app/limits.py` and the Claude Code, Codex and Muse collectors, with regression tests in `tests_spend/test_audit_0620_folder_scans.py`.
  - **Unreadable folder:** a sub-folder that could not be listed (access denied, for example) failed the whole pass for that source, so nothing from the readable folders was collected either. `source_file_entries` now skips such a folder when its caller can report it. The Claude Code, Codex and Muse collectors keep everything else and record a partial pass with the issue `claude_folder_permission_denied` or `claude_folder_unavailable` (`codex_` and `muse_` for the other two), which names the kind of problem and never the folder. The check that runs before each pass of a connected source no longer fails on such a folder either, unless nothing at all could be read. A folder deleted in the middle of a scan is now skipped on macOS and Linux, as it already was on Windows, for every source. OpenCode, ZCode, Grok, Traycer and Antigravity still fail the pass on an unreadable folder, because their collectors have no way yet to report a skipped one.
  - **Codex weekly meter:** `_codex_limits` listed the whole Codex sessions folder against a cap of 5,000 files and folders, and showed the meter as unavailable for good once a history outgrew it. It now walks the dated folders newest first and reads as far as those 5,000 entries, so a larger history leaves only its oldest folders unlisted, and a history under the cap is read exactly as before. An empty or unreadable recent folder no longer hides a reading in an older one.
- **No test ran the Cloud account routes or the sign-in lockouts over HTTP (0.6.20 audit findings T10a-1 and T10a-2).** A mistake in who may sign a session out, rotate a token, delete a computer's synced data or change plans in Cloud mode, or in the wiring of the lockouts that stop repeated wrong passwords and codes, would not have turned CI red. Added `tests_spend/test_cloud_account_routes.py` for the session list and revoke, log out, session and machine token rotation, revoke-this-computer, data delete and plan routes in `spend_app/cloud/app.py`: each test checks who may call the route, that one account cannot reach another's, and what is stored afterwards. Added `tests_spend/test_cloud_signin_lockouts.py` for the lockouts in `spend_app/cloud/router.py` on sign-in, sign-up verification, pairing and password-reset confirmation, and for the password reset that disconnects every computer. It moves the throttles' clock by hand, so no test waits for a lockout to pass. Tests only: nothing in the product changed.
- **Selecting a tool changed more than the tool: Today became the last 24 hours, and Waste counted every other plan as unused (0.6.20 audit findings G8-extra-1, T3-1 and T8b-2).** With a tool selected on Today, the headline, its bars and Cache hit came from the `1d` summary, which is the last 24 hours, under the title Today, so in the morning one tool could show more than all tools together. A tool-filtered `1d` summary (`aggregate_summary` in `spend_app/aggregate.py`) now also carries that tool's figures since local midnight in a `today` block, and the headline reads those; `1d` itself still means the last 24 hours, and no request changed. A hub that is not updated yet sends no such block, and the page then titles those figures `Last 24 hours` instead of Today. "Where money leaks" and the summary's capacity cards are account figures and are now worked out from every tool's usage whichever tool is selected: Waste no longer adds another plan's daily cost with "$0.00 of reference usage this month", its cache item no longer shrinks to the selected tool, and a pay-as-you-go card keeps its month-to-date figure. On Today, 7 days, Month and All, Burn rate now follows the selected tool and Value vs plans shows `—` with `all tools`, as the More ranges already did; both used to keep the all-tools figures with no label. Page changes are in `spend_app/ui/js/10_hero_chart.js` and `90_h9_analytics.js` (rebuilt `spend_app/wealthfront_ui.html`); added `tests_spend/test_audit_0620_tool_filter.py`.
- **On Windows, signing out failed with `APP-903` once three undelivered sign-out revocations were waiting (0.6.20 audit finding T5b-1).** Revocations the hub has not confirmed yet were kept as one entry in the operating system's credential store, and Windows Credential Manager refuses an entry over 2,560 bytes, so the queue held 3 revocations instead of its designed 64. A full sign-out queues 2 before it contacts the hub, so once older ones were stuck (a hub that was retired or moved, or one that keeps refusing them) every sign-out on that PC failed with the keychain error and the user stayed signed in, and a token that rotation clean-up could not revoke was kept in memory only and lost on restart. `spend_app/connection_secrets.py` now gives each queued revocation a credential entry of its own (`burnrate-pending-revoke-00` to `-63`, 320 to 430 characters each against a limit of 1,280) and lists them in one small index entry (`burnrate-pending-revoke-index`). New entries are written first and the index last, so a crash or a refused write part-way leaves the queue holding what it held before. A queue stored by an earlier version is moved over with every entry intact the first time the queue is used; an earlier version installed again does not see the new entries and leaves them alone. A revocation that has waited 210 days is dropped, because no hub keeps a token valid for more than 180. `burnrate wipe --credentials` removes all of the new entries. The test vault in `tests_spend/conftest.py` now refuses entries over 2,560 bytes on every system, so the suite catches this kind of fault; regression tests are in `tests_spend/test_audit_0620_revoke_queue_storage.py`.
- **A Claude limit reading that was days old was stored and shown as if it had just been taken, and a hub showed whichever computer had polled last (0.6.20 audit finding T4a-1).** BURNRATE reads the plan percentage Claude Code last cached and accepts it for up to seven days, but it kept only the time of the latest poll. Nothing could tell a five-day-old number from a live one, and with two computers on one hub an idle computer's old number replaced the live one whenever it polled last. The time the source gives for a reading is now stored with it, in a new `observed_at` column of `quotas`, and survives every re-read (`spend_app/quotas.py`). `ensure_quota_observed_at` in `spend_app/db.py` adds the column once: a database from 0.6.20 upgrades in place, an interrupted upgrade runs again, and readings stored earlier have an unknown age until the next poll. The Claude card now always says how old its reading is (`last reading 3m ago`), says `reading age unknown` when it does not know, and shows an `Old reading` warning when the reading is more than 24 hours old while the tool is in use, which means usage recorded in the last five minutes; Diagnostics lists such a meter as held (`spend_app/freshness.py`). The warning waits a day because Claude Code often goes half an hour or more without refreshing its cached usage while it is in use, so a younger reading is its ordinary state. A hub, a paired computer choosing between its own reading and its hub's, and `/api/spend/limits` now show the reading taken last when every computer's reading for that limit has a known time, and a computer with no reading no longer hides it (`spend_app/reading_age.py`, `spend_app/aggregate.py`, `spend_app/sync.py`, `spend_app/limits.py`). While any of those readings has no known time, the row polled last is shown exactly as before, so a hub with a computer still on 0.6.20, or a computer paired to a hub that is not updated yet, behaves as it did until both are updated. A push carries the time in one optional field, `observed_at`, on Claude readings only. A hub that has not been updated ignores it, a value that is not a time is ignored without refusing the push, and a reading from a computer still on 0.6.20 shows `reading age unknown`. A hub keeps the age a computer measured on its own clock, so a computer whose clock runs ahead cannot keep an old reading on top; a time later than now is never shown as fresh; and a reading sent again after a hub restore keeps its original time. A Claude reading supplied by Traycer follows the same rule and is dropped when it is over a week old (`spend_app/limits.py`). The seven-day acceptance window and other providers' meters are unchanged. Page changes are in `spend_app/ui/js/20_limits_cards.js` and `spend_app/ui/css/70_d2_pulse_overrides.css` (rebuilt `spend_app/wealthfront_ui.html`); added `tests_spend/test_audit_0620_limit_reading_age.py`.
- **Fixing the price or name of an ended plan reopened it (0.6.20 audit finding T4b-1).** `End plan` keeps the last active day on the plan and leaves the last term's own date empty. The `Correct` form filled `Last active day` from the term, so for such a plan it opened empty and sent an empty date, which the server copied onto the plan: the plan was active again and accrued cost from its old last day onward, with the preview's end date as the only hint. The form (`spend_app/ui/js/50_settings_connections.js`, rebuilt `spend_app/wealthfront_ui.html`) now shows the plan's last active day and sends it back. On the server, `apply_mutation` in `spend_app/plan_service.py` now moves a plan's end only when a correction changes the date stored on the last term, so the empty date a 0.6.20 form still sends leaves the plan ended, and the preview says so. Emptying the date in the form still reopens the plan. For a plan ended with `End plan` that is the same request as a price fix, so the preview answer now also carries a `reopen` preview, and confirming with that preview's `preview_token` is what clears the end. No request field was added, so the new form works unchanged against a hub that is not updated yet. Two things change for callers: a script that reopened such a plan by sending an empty `end_date` must now confirm with the `reopen` token, and a 0.6.20 form on an updated hub reopens one in two saves (type the last active day and save, then empty it). Added `tests_spend/test_audit_0620_ended_plan.py`.

### Security

- **Cloud: a paired computer can no longer revoke or wipe other computers.** In `spend_app/cloud/app.py`, revoking another computer (`POST /api/machines`) and deleting a computer's synced data (`POST /api/machines/{id}/data/delete`) now need a session that signed in with the account password, the same rule that already guards password change, email change and account deletion. Sessions created by a pairing code get a 403 instead, and a paired computer can still disconnect itself. Deleting a revoked computer's synced data now also requires `confirm` set to that computer's id and accepts `keep_backup=true`, as the self-hosted hub route does. Documented both limits in `SECURITY.md` and added `tests_spend/test_cloud_paired_device_limits.py`.
- **Cloud sign-up, password reset and sign-in hardening.** A second sign-up request for an email that is still waiting for its verification code can no longer replace the pending password: the first password keeps the email until its code expires, the same password can ask for a fresh code, any other password gets `429 AUTH-102`, and wrong guesses at the code no longer free the email (`spend_app/cloud/auth_store.py`). Password reset is now limited per account whatever address asks, to 5 codes an hour and 10 a day and to 10 wrong codes an hour and 20 a day; the counts live in `auth.db`, so a new code or a restart does not clear them, and the matching per-email `429` responses in `spend_app/cloud/router.py` are the same for an address with no account. Sign-in checks the password before it takes the `auth.db` write lock, so password hashing no longer queues every other account write behind it, and each client address (one IPv6 /64) gets 30 sign-in attempts per 15 minutes. Added regression coverage in `tests_spend/test_cloud_auth_hardening.py`.

## [0.6.20] - 2026-12-06

### Changed

- **>90% reduction in collector file I/O, Windows kernel-pool pressure, and background RAM.**
  - **SQLite indexes & trigger-backed invalidation:** Added five covering indexes (`idx_usage_events_traycer_session`, `idx_unpriced_usage_traycer_session`, `idx_quotas_polled_at`, `idx_quotas_lane_polled`, `idx_ingest_runs_source_status_finished`), selective schema checks (`schema_is_current`, `has_usage_cache_revisions`), and trigger-backed cache fingerprints across `traycer_local.py`, `hud_data.py`, `aggregate.py`, `plans_value_store.py`, and `attention_store.py` so background passes no longer full-scan hundreds of megabytes of SQLite tables.
  - **Eliminated repeated filesystem & ACL churn:** Replaced recursive `protect_data_tree()` calls in `spend_app/profile_detect.py` (`_opencode_hmac_key`) with read-only key reads, avoided redundant Windows `WIN32_FIND_DATA` / symlink `stat()` calls in `connection_paths.py`, `claude_session_lanes.py`, and `claude_accounts.py`, skipped irrelevant subdirectories in `claude_local.py`, cached parent directory resolution and file-signature state in `claude_local.py`, `codex_local.py`, and `limits.py`, and consolidated quota activity checks in `quotas.py`.
  - **Streaming JSONL, bounded caches & working-set trims:** Streamed Claude JSONL transcripts line-by-line with bounded tail state, bounded enrichment/memo/lifecycle caches in `aggregate.py`, `capacity_forecast.py`, and `limits.py`, throttled retention pruning, and trimmed Windows working set periodically in `collector.py` and `scheduler.py`.
- **18–84× faster period and analytics switching (local and Hub).**
  - Added settled-hour caching to `spend_app/native_usage.py` (`usage_report`) and `spend_app/aggregate.py` (`_month_usage`, `_heatmap_cells`), parallelized desktop bridge fan-out with a 30s `/api/spend/health` cache in `spend_app/wealthfront_window.py`, and added short 10s Hub proxy caching for `/api/spend/summary` and `/api/spend/usage` in `spend_app/api.py`.

### Fixed

- **Broken `More` time-range selectors and slow period switching (`7 days`, `Month`, `All`, `12h`–`15m`, `1mo`, `YTD`).** Wired `More` window selections in the desktop UI (`spend_app/ui/js/10_hero_chart.js`, `20_limits_cards.js`, `40_drag_load.js`, `85_controls_wiring.js`, `90_h9_analytics.js`, `95_h10_ops_boot.js`, `60_h9_analytics.css`, rebuilt `spend_app/wealthfront_ui.html`) so choosing any `More` range updates the Hero card title, spend, tokens, chart, and metrics, mutes the primary period pills (`Today` no longer stays highlighted), skips redundant `fetch_usage` round-trips, prevents the 15s background poller from stomping in-flight range switches, and caches recent period/summary responses client-side. Added regression coverage in `tests_spend/test_io_ram_efficiency.py` and `tests_spend/test_h9_desktop_analytics.py`.

## [0.6.19] - 2026-12-06

### Fixed

- **Claude Code secondary account (`Work`) quota readings stuck at `100% left`.** Updated `_harness_children()` in `spend_app/claude_accounts.py` to skip empty harness directories before applying the `MAX_HARNESS_CHILDREN` (128) cap, preventing hundreds of empty Traycer UUID folders from crowding out live `.claude.json` profiles. Added a regression test in `tests_spend/test_claude_accounts.py`.
- **Exact `Decimal` day-overlap proration in Plans & Value.** Replaced IEEE-754 float division (`overlap / day_len`) with exact `Decimal` division in `spend_app/plans_value_periods.py` (`accrue_term_cost`).
- **Windows test hermeticity.** Isolated `USERPROFILE`/`APPDATA`/`LOCALAPPDATA` in `tests_spend/test_ram_optimization.py` and `BURNRATE_DATA_ROOT`/`LOCALAPPDATA` in `tests_spend/test_desktop_self_healing.py` so local runs never scan or inspect the host user's profile or live PID files.

### Changed

- **Production code simplification (−2,258 net lines across `spend_app/`, −2 orphaned files).**
  - **Pricing & aggregation:** Removed orphaned `spend_app/plan_math.py` and `spend_app/reference_rates.py`, unified `aggregate_summary` and `aggregate_entity` event loops and subscription accrual onto `accrue_term_cost`, removed 3 redundant `_cost_buckets` SQL queries, and cached `attention_store.pricing_revision`.
  - **Ingestion, storage & sync:** Unified `opencode_granular.py` watermarked/full-scan orchestration, factored `db.py` repair/upsert/cache-clear helpers, eliminated `ParsedEvent` double-conversion in `claude_local.py` and `codex_local.py`, extracted `report_pages` admin collection helpers, and deduplicated `connection_paths.py`, `profile_store.py`, `connection_secrets.py`, and `sync.py`.
  - **Desktop, UI, API, quotas & cloud:** Removed dead `#glanceBar`/`.preview-mode` CSS/JS (rebuilt `spend_app/wealthfront_ui.html`), pruned 49 dead re-exports in `spend_app/wealthfront_window.py`, removed unreachable duplicate `host_boundary` middleware in `spend_app/api.py`, and deduplicated `account_bridge.py`, `ops_bridge.py`, Win32 DLL loaders, `quotas.py`, `limits.py`, `hud_data.py`, and `spend_app/cloud/`.
- **Documentation consolidation (−53 files / −30,726 words in `docs/`, −70.1%).** Consolidated overlapping provider, pricing/plans, troubleshooting, desktop, self-hosting, and contributor guides into a 12-file `docs/` tree with a "Start here" guide in `README.md`, fixed 6 factual drift items, repaired all internal links and anchors, and pruned 44 superseded `docs/releases/*.md` files.

## [0.6.18] - 2026-12-05

### Changed

- **Lower desktop, collector, SQLite, and Hub RAM usage without sacrificing responsiveness.**
  - **WebView2 low-memory lifecycle:** Added `spend_app/native_memory.py` to set `CoreWebView2.MemoryUsageTargetLevel = Low`, append conservative Chromium memory flags (`--disable-extensions --disable-background-networking --disable-sync --js-flags=--max-old-space-size=128`, opt-out via `BURNRATE_WEBVIEW_LOW_MEMORY=0`), suspend hidden WebView2 windows via `TrySuspendAsync()` after an 8s grace delay and `Resume()` immediately on show, defer tab JS pushes while suspended, pause 15s DOM usage polling while `document.hidden` (refreshing immediately on `visibilitychange`), and keep the corner pill refreshed via a lightweight Python timer only while the pill is visible and the main window is hidden.
  - **Leaner `CollectorWorker` & GUI host imports (~48 MB Python RAM saved):** Extracted `spend_app/ingest_runner.py` so `CollectorWorker` no longer loads `fastapi`, `starlette`, `pydantic`, `apscheduler`, or `httpx` (dropping worker RSS from ~52 MB to ~25 MB), lazily resolved adapter imports in `spend_app/providers.py`, lazy-loaded `httpx` in `connection_secrets.py` and `antigravity_local.py`, defined `SETUP_META_KEY` in `db.py`, and moved `JSONResponse` inside `error_codes.error_response` (dropping GUI host RSS from ~50 MB to ~31 MB).
  - **Bounded caches, SQLite memory cap & Linux Hub allocator tuning:** Capped SQLite `PRAGMA cache_size=-2000` (2 MB/connection) with `PRAGMA shrink_memory` during maintenance, bounded `traycer_local._PROJECTION_CACHE` (512-entry LRU) and `antigravity_local._TRAJECTORY_SIGNATURES` (4,096-entry LRU), added periodic `gc.collect()` / `malloc_trim(0)` in `CollectorWorker`, and set `MALLOC_ARENA_MAX=2` and `MALLOC_TRIM_THRESHOLD_=65536` in `Dockerfile`, `deploy/hub/compose.yaml`, and `deploy/cloud/compose.yaml`.

### Fixed

- **SQLite recovery and concurrent sync hardening.** Guarded the read-only recovery read-write fallback in `spend_app/subscription_schema.py` under `_recovery_lock()` with an explicit `path.is_file()` + `?mode=rw` check, narrowed `_inspect_source`'s unknown-schema fallback to missing-table/column `OperationalError`s so real I/O and corruption errors propagate cleanly, and serialized shared test-client cookie-jar isolation in `spend_app/sync.py` with `_HUB_TEST_CLIENT_LOCK`.
- **Leaner, faster, de-flaked test suite.** Consolidated redundant pricing, accounting, and provider tests into parametrized fixture tables with independent literal expected totals, pruned brittle UI styling/markup assertions while preserving all accounting, security, and `"Unpriced"` ≠ `$0` invariants, batched Windows PowerShell test invocations, and fixed recurring Windows/Ubuntu CI flakes.

## [0.6.17] - 2026-12-05

### Added

- **GLM 5.4 pricing.** Added official derived pricing cards and display labels for GLM 5.4 across Z.AI / ZCode / OpenCode (`zcode:glm-5.4`, `opencode:glm-5.4`, `opencode:z-ai/glm-5.4`, `opencode:zhipuai/glm-5.4`, `zai:glm-5.4`, `glm-5.4` at $1.40 / $0.26 / $4.40 per MTok), OpenCode Go (`opencode-go:glm-5.4` at $1.40 / $0.26 / $4.40 per MTok), and OpenRouter (`openrouter:z-ai/glm-5.4`, `openrouter:glm-5.4` at $1.20 / $0.22 / $4.00 per MTok).

### Fixed

- **Managed Python (`wheel`) in-app updater reliability.** Fixed Windows PowerShell 5.1 terminating `wheel_update.ps1` on benign `pip` stderr warnings (such as PATH notices) under `$ErrorActionPreference = 'Stop'`, added `--no-warn-script-location`, moved the `opentelemetry-api` cap to `[tool.uv] constraint-dependencies`, bundled the hash-pinned `requirements-runtime.txt` inside the signed wheel with a `--require-hashes` fallback when `pip check` detects updated runtime dependencies, broadened verified collector matching to include scheduled-task launches (`--host`/`--app`) and fallback ports (`run/burnrate.port`), paused the watchdog via `run/stopped` during replacement, retried rollback moves, and preserved failure logs in `updates/last-wheel-update.log`.
- **NSIS installed-app updater & UI polish.** Added post-stop executable unlock settling in `native-install-guard.ps1`, retried `_internal` cleanup with `ClearErrors`/`IfErrors` verification in `burnrate-native.nsi`, hardened `powershell_authenticode` with explicit PS5 `PSModulePath`, `-InputFormat None`, and preamble-tolerant JSON parsing, and cleared stale update progress indicators (including late async progress callbacks) after failed installs.

## [0.6.16] - 2026-12-05

### Added

- **Broader first-run local harness detection, one-click Connect All & inline plan confirmation.** First-run onboarding now probes 8 local harnesses with strict existence-only checks (no credential reads or network calls), separates default-folder connections from non-default profile candidates and manual-only tools, supports one-click **Connect all detected**, and adds inline plan confirmation with strict `Decimal` validation and dirty-input preservation.
- **Actionable one-click recovery buttons & live pricing refresh.** Added direct recovery CTAs across the HUD and Settings for `hub_rejected` (Sign in again), `hub_unreachable` (Retry sync now with pending unsynced event counts and next-retry ETA), `APP-901` (Restart service), rejected or expired API keys (Update API key), and unpriced models (`POST /api/spend/pricing/refresh` with immutable `PricingEngine` snapshots, atomic table swaps, cache invalidation, and `CollectorWorker` pricing reload).
- **Opt-in global quick-peek hotkey, Diagnostics repair & redacted support bundle export.** Added an opt-in (off by default) global quick-peek shortcut (`spend_app/native_hotkey.py`), one-click Diagnostics health checks and safe repair actions (`spend_app/diagnostics_repair.py`), and a strictly read-only, offline `.zip` support bundle export with symlink/traversal guards and percent-decoded cross-line, prefixed environment variable, camelCase auth field, and self-hosted hub URL redaction.
- **Cloud `/readyz` readiness probe & graceful pre-drain shutdown.** Added `GET`/`HEAD /readyz` verifying strict read-only non-empty `auth.db` schema, `spend_app.cloud.serve` (`DrainingServer`) for `SIGTERM` pre-drain with `503 Retry-After: 5` on non-probe traffic, Caddy `/readyz` health checks, `stop_grace_period: 45s`, and bounded idempotent `CollectionScheduler.shutdown()`.

### Changed

- **Sync backoff & circuit breaker.** Added exponential backoff (`30s`–`900s`) with jitter, strict `429`/`503 Retry-After` honoring, `hub_rejected` circuit breaking with token-fingerprinted state and automatic reset on credential updates or `POST /api/sync/backoff/reset`, and lock-protected manual sync backoff resets.
- **Parallel quota polling & thread-safe caching.** Moved quota polling to per-lane daemon threads with per-provider deadlines, hung-lane deduplication, healthy overlap coalescing, exponential failure backoff preserved across automatic background nudges and cleared on manual refreshes, lock-free profile lookups, and bounded Traycer/Z.AI caching.
- **SQLite read/write separation, WAL maintenance & corrupt-DB recovery.** Added `connect_readonly()` with post-crash WAL/hot-journal fallback, periodic `PASSIVE` WAL checkpoints + `PRAGMA optimize`, verified daily backups skipping empty databases, leaf-locked atomic corrupt-DB quarantine/backup restore with baseline schema seeding, and mid-process adapter cache invalidation.
- **Desktop self-healing & local listener security.** Added pre-bound dual-stack socket ownership (`SO_REUSEADDR` on POSIX, `SO_EXCLUSIVEADDRUSE` on Windows, IPv6-disabled `localhost` fallback), dynamic loopback port discovery (`run/burnrate.port`) with non-IPv4-loopback `"0"` sentinel, default-root-normalized service mutexes, fail-closed PID + explicit `127.0.0.1` + Windows `iphlpapi` verification before sending local Bearer tokens, verified-PID `restart_service()`, Windows `PowerResumeWatcher`, `WebViewCrashGuard`, and 64-bit Win32 `WinDLL` prototypes.
- **Modularized UI & desktop window monoliths and parallel CI tests.** Decomposed `spend_app/wealthfront_ui.html` into 27 LF-enforced partials under `spend_app/ui/` with a deterministic `spend_app/ui/build.py --check` bundler, modularized `spend_app/wealthfront_window.py` into `spend_app/wealthfront/*` with a monkeypatch-safe façade, and parallelized CI pytest with `pytest-xdist` (`-n auto --dist loadscope`).

## [0.6.15] - 2026-12-04

### Fixed

- **Local adapters, connections & storage.** Fixed Traycer source inspection crashing on string paths or misreporting corrupt SQLite ledgers, symlinked path slicing in `adapter_files()`, OpenCode multi-profile session cache collisions and mid-transaction `executescript()` commits, connection error handling (`UnboundLocalError` and missing `location_missing` reason), Grok `updates.jsonl` blank-line/UTF-8 tolerance and single-file model recovery, Claude empty-session quarantine cache persistence, SQLite connection cleanup across local readers/audits, and content-based pricing cache digests replacing `id(pricing)`.
- **Quotas, forecasts, plans & aggregation.** Preserved Codex quota verification across transient unavailable polls and backward clock steps; clamped and validated non-finite values in pace/runway forecasts, Plans & Value valuation, and Grok/Claude quota parsers; resolved single-tool `reportedChargesUsd`, unavailable PAYG balance `/health` status, OpenRouter 429 backoff, `zcode` MTD completeness, profile-aware stale cadences, DST-safe Plans & Value date ranges, `$0` plan payloads, scheduled tier change forecasts, and entity-level MTD capacity spend and exactness markers.
- **API, database, exposure & sync.** Preserved `sessions.ended_at` in `upsert_session()`, closed DB handles on PRAGMA errors, normalized naive timestamps during retention pruning, forwarded paired spoke `POST /api/machines` strictly to the Hub, prevented slow Hub reads from starving `BoundedReadExecutor`, filtered out-of-range timestamps on exported usage/sessions/agent runs/quotas, synchronized `_MACHINE_LAST_SEEN_MEM` and bounded `_HUB_PROXY_CACHE`, rejected empty userinfo and invalid ports in origin/Host validation, added security headers to machine-scoped reads, and ignored `ws`/`wss` `X-Forwarded-Proto` values on HTTP scopes.
- **Desktop UI & native window.** Resolved duplicate `state.diagnostics` corruption between H10 Diagnostics and H11 Settings, prefixed Cloud password reset input IDs per context, fixed `syncPillLimitFromHost` tab matching and `submitPlanEdit` `toolKey` preservation, guarded floating tab async expand/show/drag-click races, deferred provider list re-renders during card drag, serialized host-to-page JS calls (including `set_pill_limit`) on one worker thread, and throttled installer download progress updates.

## [0.6.14] - 2026-11-28

### Added

- **Glass window (Settings → General, off by default).** Turns on real Windows Acrylic blur behind the main 440 × 640 window, in dark and light themes, and keeps it when another window has the focus. The edge tab is unchanged. While glass is on, Auto-fade does not fade the main window (it would wash the blur out); Auto-fade resumes when glass is turned off. Needs Windows 11 22H2 or later with transparency effects on; otherwise the window keeps today's solid look.

### Changed

- **Provider cards on the Overview.** Each provider is now one card: logo, name, profile tag and plan on the left; on the right the most urgent limit's share left and when it runs dry or resets; one bar per limit. Pay-as-you-go providers show their balance. The shared time axis and the forecast text under each bar are gone; each limit's forecast stays in the bar's hover text and accessible label, and click-to-expand, drag-to-sort and Alt+Up/Down are unchanged.

## [0.6.13] - 2026-11-28

### Added

- **Multi-User Hosted Cloud Mode (`BURNRATE_CLOUD_SERVER=1`).** Added `spend_app/cloud/` with central `auth.db` (email + 6-digit OTP registration, password login, 8-character single-use device pairing codes, password reset OTP, verified email change, self-service account deletion, append-only `cloud_audit`), physical per-user SQLite isolation (`users/<user_id>/spend.db`, provisioned only after verification), Resend transactional email client, and portable Docker Compose / Caddy / Litestream deployment stack under `deploy/cloud/` and `docs/cloud-deployment.md`.
- **Smooth, zero-reload Settings & Cloud Desktop UI.** Added myBurnRate Cloud and Advanced Self-Hosted Hub account screens in **Settings → Computers** with spring-eased transitions, gliding segmented pills, in-place zero-reload state patching across both **Computers** and **General** tabs, accordion drawers, and full Keychain-backed desktop bridge integration (`cloud_*` methods).
- **Safe online Cloud backup module.** Added `python -m spend_app.cloud.backup` (with tenant ID validation, symlink/junction protection, and SQLite `PRAGMA quick_check`).

### Security

- **0.6.13 Usage & Account Data Audit hardening.** Completed 15 privacy, credential, retention, and exposure fixes: tightened local SQLite permissions and atomic key protection, added secret redaction on local agent run titles with opt-in `BURNRATE_HIDE_LOCAL_TITLES=1`, added `burnrate hub delete-owner` with `secure_delete` + `VACUUM`, extended uninstall cleanup to remove Keychain credentials and runtime caches, and added `br_cs_*` / `br_cm_*` token redaction patterns.
- **Cloud & API hardening.** Enforced a 512-character password length cap before PBKDF2 hashing, added per-device rate limiting (60 pushes/min) before payload reads on cloud `/api/sync/push`, blocked CRLF header injection in outbound emails, evicted deleted tenant/machine data from in-memory aggregate and plans-value caches, and bounded in-memory throttle and machine last-seen caches against high-cardinality memory exhaustion.

### Changed

- **Cloud read performance.** Quantized live cloud summary/usage timestamps to 15-second cache slots, bounded concurrent analytics reads with `BoundedReadExecutor`, switched auth read connections to lightweight `PRAGMA query_only=ON`, and cached resolved tenant directory paths.

### Fixed

- **Settings General tab layout & reload behavior.** Fixed `.sheet-tabs::before` pill overflow, aligned all General tab switches cleanly without wrapping drift, eliminated full-tab DOM reloads when toggling General settings or switches, cleared stale `lastSyncError` banners on fresh cloud sign-in, and resynced segmented pills on window resize.
- **Cloud Docker stack permissions.** Mounted `cloud_data` at `/data` to match the non-root `burnrate` user ownership and explicitly disabled `BURNRATE_CENTRAL_SERVER` in `deploy/cloud/compose.yaml`.

## [0.6.12] - 2026-11-27

### Fixed

- **Hub sync validation for unavailable quota labels.** Raised the sync quota `label` text limit from 128 to 512 characters (and bounded exported labels defensively) so BURNRATE's own diagnostic quota status labels no longer fail `POST /api/sync/push` with `422`.
- **Claude Work profile usage & Fable weekly tokens.** Matched extra profile lanes (such as `claude-code-work` and `opencode-go-2`) to their family plan groups in Plans & Value instead of dumping them into Unassigned, marked Claude extra profiles as `receiving_usage` when their sessions are split by `claude_session_lanes`, recognized extra profile lanes in Traycer native-session deduplication, and wired model-scoped `weekly-fable` window tokens without double-counting into weekly burn.
- **Windows PowerShell installer (`install-native.ps1`).** Decoded `byte[]` responses from `Invoke-WebRequest` before `ConvertFrom-Json` so `install-native.ps1` works cleanly when GitHub serves `native-latest.json` as `application/octet-stream`.

## [0.6.11] - 2026-11-25

### Security

- Bind hub session and machine credentials to their issuing context and enforce first-owner setup proof.
- Validate and bound sync inputs, preserve provider billing authority, and keep activity titles on the originating desktop.
- Require a private installation credential for the local API and verify versioned hub releases before deployment.

### Fixed

- Report zero coverage writes on a cached ingest replay and harden desktop handling of credentials and local media.

## [0.6.10] - 2026-11-25

### Added

- **Keep desktop pill visible when closing the taskbar icon & optional hide-from-taskbar mode.** Closing BURNRATE from the Windows taskbar or X button now shrinks to the floating desktop pill by default (`closeToTab`), removing the taskbar button while keeping BURNRATE visible on your desktop. Added an optional **Hide full window from Windows taskbar** (`hideFromTaskbar`) switch in **Settings → General**, and hardened `TabHost.hide_taskbar_button()` with `SWP_FRAMECHANGED` so the floating pill never leaks onto the taskbar.
- **One-command production deploy script & faster release pipeline.** Added `scripts/deploy-prod.ps1`, BuildKit/pip/npm caching across `Dockerfile`, `hub-image.yml`, and `release.yml`, and parallel wheel + Windows installer release jobs.

### Changed

- **Major local ingest and dashboard query speedups.** Added lightweight per-session watermarks for large OpenCode SQLite databases (skipping multi-GB `data` JSON scans on unchanged sessions), incremental tail parsing for active Claude Code `.jsonl` logs, unchanged-pass replay for Traycer with native-duplicate invalidation, no-op write skipping in `usage_keys`, latest-row quota loading, indexed `active_provider_keys` and day-coverage lookups, single-pass pricing enrichment, and shared event slices in `aggregate_summary`.

### Fixed

- **Fix Windows Settings wheel auto-update errors.** Added `pyvenv.cfg`'s `home` and `sys.base_prefix` to `basePythonDirs` so `uv`-managed Python junctions match running collectors, fixed post-kill WAL recovery during SQLite backups in `wheel_update.ps1`, accepted `-I` on collector command lines, increased the worker ready timeout to 45s, and cleared stale update errors on fresh checks.

## [0.6.9] - 2026-11-25

### Changed

- **Copilot Pulse desktop redesign.** Upgraded the main desktop window (`wealthfront_ui.html`), 40px corner edge-tab (`tab_ui.html`), and native window chrome with bundled offline **Inter** and **JetBrains Mono** fonts, WCAG AA Copilot Pulse Light and Dark palettes, a frameless topbar, a glowing Hero spend card first on Overview, stacked floating provider cards, and a floating frosted-glass bottom capsule dock with true **Overview**, **Spend**, and **Plans** tab views.
- **Custom frosted dropdowns, opaque FLIP drag-and-drop, and depth transitions.** Replaced native `<select>` menus with custom keyboard-accessible frosted dropdowns, upgraded provider card drag-and-drop so grabbed cards stay 100% solid with spring FLIP reorder and velocity tilt, added depth push on slide-over Settings, and removed the redundant Compact/Comfy density toggle.

## [0.6.8] - 2026-11-24

### Fixed

- **A Claude account's limits follow the account, not one config folder.** When the same Claude account is signed in at more than one place on this computer (for example `~/.claude-work` and a Traycer-managed profile under `~/.traycer/host/harness-accounts/claude-code`), its lane now shows the newest valid plan-usage reading Claude Code cached in any of them, instead of a days-old reading from a folder that has gone idle. The lane's own folder wins ties, readings cached for a different account are ignored, and folders that are symlinks or junctions are never followed. These extra folders never create lanes of their own. More roots can be listed in `BURNRATE_CLAUDE_HARNESS_DIRS`.
- **Claude spend written by another tool's profile lands on the right account lane.** Claude Code transcripts written by a Traycer-managed (or other) profile whose transcripts end up in `~/.claude/projects` are now attributed to the matching account lane using that profile's own `session-env/<sessionId>` folders. An attribution is sticky once made, and whatever `session-env` still lists (about 30 days) is backfilled. This relies on Claude Code creating `session-env` entries, which it does when a SessionStart hook is configured.

## [0.6.7] - 2026-11-19

### Added

- **Pin any usage limit to the floating corner pill.** Choose a specific provider usage limit (such as `Claude Code · Primary (Fable weekly)` or `Codex (Weekly)`) or stay on **Auto (most urgent)** from the inline **Pill limit** picker inside the hover card or from **Settings → Floating pill limit**. Selection persists across restarts.
- **Claude Fable weekly usage limits across all Claude accounts.** Reads the `weekly_scoped` Fable quota bucket from each Claude profile's cached plan usage (and Traycer's model-scoped limits), displaying **Fable weekly** in Limits, forecasts, and the floating pill limit picker.

### Fixed

- **Fix floating pill hover card scrollbars and bottom footer clipping.** Removed negative horizontal margins inside `.ov-rest-list` that triggered native horizontal scrollbars, replaced default bright Win32 scrollbars with a slim theme-matched 5px borderless scrollbar, prevented flex-shrink row squishing in long lists, and re-verified settled card height after paint so `Open full BURNRATE ↗` and `Refresh now` stay unclipped.

## [0.6.6] - 2026-11-19

### Added

- **Expanded official & open-source model pricing (267 cards / 761 keys & aliases).** Added verified official API rates for Claude Mythos 5–5.2 and Opus/Sonnet 4–4.7, Gemini 2.5–4 (including Gemini 4 Neon, `-xhigh`, and `-tiered` aliases), OpenAI GPT-4o/4.1, o3/o4-mini, and GPT-5–6.2, xAI Grok 4.20–4.7/Build, DeepSeek V4.1 Flash and V4 Pro, Z.AI GLM 4.5–5.3, plus 120 popular open-source & OpenRouter models (Qwen 3/3.5–4 & Qwen3-Coder, DeepSeek V3/R1/V4, Kimi K2–K3.1, MiniMax M2.5–M3.1, Llama 3/4 Maverick & Scout, Mistral/Devstral/Codestral, Gemma 3/4, GPT-OSS 120B/20B, Nemotron, MiMo, and StepFun).

### Fixed

- **Prevent right-edge clipping inside expanded provider drawers.** Locked single-column CSS grid containers (`.drawer-collapse`, `.drawer-box`, `.breakdown-box`, `.model-rows`, and companion panels) to `minmax(0, 1fr)` with `min-width: 0` so long model names cleanly ellipsis-truncate with hover tooltips instead of pushing stats, breakdown figures, and prices past the drawer border.
- **Polish recent model display names.** Added clean labels for Gemini 4 Neon/Hydrogen/Carbon/Argon, Claude Mythos & Fable 5–5.2, GPT-5.6 & GPT-6.2 models, and removed the duplicate `Muse Muse` prefix on Muse variants.

## [0.6.5] - 2026-11-19

### Fixed

- **Unblock multi-computer hub sync across legacy-to-v2 upgrades.** Recover cleanly when a hub's acknowledged `usage_changes` sequence is ahead of a spoke's saved legacy hint (for example after an interrupted batch during a `0.6.3` → `0.6.4` upgrade), rebasing and verifying overlapping rows against hub storage instead of looping indefinitely.
- **Fix managed Python desktop Install & restart on Windows.** Launch `wheel_update.ps1` with `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP` instead of `DETACHED_PROCESS` (under which Windows PowerShell 5.1 exits silently without running the script), recognize `uv`-managed Python junctions alongside resolved base paths, wait for the venv launcher stub on exit, and surface worker error messages if startup fails.

## [0.6.4] - 2026-11-18

### Added

- **Ultra-compact floating corner pill with hover-to-peek overview.** Shrink to tab now parks as a `40 px` corner capsule showing today's live `$` spend, your most urgent provider limit, a `+N` overflow badge, and an in-place `↻` quick refresh button. Hovering smoothly unfurls an overview card at 120 Hz with burn rate, cache reuse, at-risk limits, and an inline toggle for healthy and pay-as-you-go providers.
- **Sticky KPI glance bar and compact desktop layout.** The main window adds a pinned daily-spend header with `Limits | Spend | Plans` jump tabs, a two-column grid for calm providers at `410 px+`, a permanently docked bottom utility bar, and per-plan ROI progress bars in Plans and Settings.
- **Smooth spring motion across pill and desktop.** Cohesive spring transitions for hover card reveal/retract, fuel bars, rotating chevrons, sliding segmented tab thumbs, and hover micro-interactions, honoring `prefers-reduced-motion`.

### Fixed

- **Audit remediation across collectors, hub sync, profiles, and plans.** Integrates full 0.6.0 audit hardening (`BR-01`–`BR-42`), separates ended plans into collapsible history, keeps removed profiles hidden cleanly, and guards source disconnect/remove actions.

## [0.6.3] - 2026-11-18

### Added

- **See the configured Codex speed in Limits.** The local Codex card shows the saved Standard, Fast,
  or Ultrafast preference for this computer. Historical usage keeps its existing pricing basis.
- **Update the managed Python desktop from Settings.** Check for updates, then choose **Install & restart**
  to install a verified release wheel. The updater backs up local data and can restore the previous runtime.

### Fixed

- **Price more recorded usage.** Add Standard API-equivalent rates for GPT-6.2 Astra and Sol, cover missing
  Gemini model IDs, and apply documented historical rates for DeepSeek V4.1 Flash and Grok 4.7.
- **Recognize stale Windows taskbar entries on launch.** BURNRATE can reopen after an update when Explorer
  still holds an entry for the previous window.

## [0.6.2] - 2026-11-18

### Added

- **Manage plans from the desktop.** Add plans, schedule price changes, record the last
  active day, and preview and confirm corrections from **Settings → Plans**.

### Fixed

- **The desktop Plans card lists active configured plans.** Disabled sources disappear from
  the desktop's current readings for that computer, and their recorded usage stays available.

## [0.6.1] - 2026-11-18

### Fixed

- **Settings → Sources scrolls through the complete provider list and tool scan status.**
  The Settings header and tabs stay in view, and refreshing the scan keeps your place.

## [0.6.0] - 2026-11-17

### Added

- **A small always-on-top tab for glancing at your limits.** It is a frameless strip with no taskbar
  button that replaces the old in-page Mini mode. Open it with **Shrink to tab** in the full window
  (`#tabBtn`) or **Show tab** in the tray menu. Clicking a provider, the open button or **Open
  BURNRATE** in a hover card brings the full window back. It lives in `spend_app/tab_window.py` and
  `spend_app/tab_ui.html`.
- **Each provider shows the window that runs out first.** The tab picks the window that will dry up
  soonest at your current pace (or, with no pace forecast, the one with the least left) and shows
  its % left, a fuel bar and a short status such as `dry in ~1h` or `resets in 5d`. A prepaid or
  pay-as-you-go balance shows its dollar figure. Usage-only feeds, which have no limit or balance to
  watch, are left off.
- **Colour says how urgent it is.** Red means about to run out: dry within about 2 hours at your
  current pace, 10% or less left, or a balance under $1. Amber means the window will run dry before
  it refills, or a balance is under $5. The badge on the brand icon counts the providers about to
  run out.
- **Real provider logos and profile names.** The tab reuses the full window's logo sprite and brand
  colours, so the two always match. A provider with several profiles gets one segment per profile,
  labelled like `Primary · 5-hour` or `Work · weekly`.
- **A hover card with every window.** Hover a segment, or focus it with the keyboard, to see each
  window with its % left, % used, reset time and a pace line such as "At this pace: dry in ~1h, 1h
  before it resets", plus an **Open BURNRATE** button. The window is clipped to the strip plus the
  card, so the rest of the screen stays clickable.
- **It fits the monitor it is on.** The tab shows up to five providers and folds calm ones into
  **+N fine**; providers that need attention are never folded just to make room. If the monitor's
  usable width cannot hold all of them, the rest fold into **+N to watch** (amber) or **+N urgent**
  (red). It is planned against that width at any
  display scaling, with compact fallbacks: the error chip shortens to its code, secondary labels
  drop, the controls tighten, and large balances are abbreviated (`$2.0K`) while the exact amount
  stays in the tooltip and the hover card.
- **Drag it from anywhere.** Press and move more than about 4 px to drag; a click without movement
  still opens the full window. The position is remembered (as `tabWindow`, separate from the full
  window) and kept on screen across monitor and display-scaling changes.
- **The tab follows Auto-fade.** With **Transparent when not hovered** on, it fades to your idle
  opacity about 1.5 seconds after the pointer leaves, and stays solid while the pointer is over the
  strip or its card, or keyboard focus is inside. With that setting off, it never fades.
- **Every state is covered.** Loading shows the brand mark and "Loading…" with no placeholder
  values. With no sources or limits it reads "No limits yet · Open BURNRATE to add a source". After
  a failed refresh the last values are dimmed and a chip shows the plain message with its code, for
  example "Can't reach your hub · NET-001". A provider with no reading yet is muted and says
  "Awaiting reading" (or a short reason such as "No key").
- **Keyboard accessible.** Segments, the overflow pills and the card's button are all reachable with
  Tab, focus opens the hover card and **Esc** closes it. Focus stays on the same provider or action
  when the tab refreshes.
- **The app remembers which window you left open.** The last surface (the tab or the full window)
  is saved as `surface` and restored on launch. A second launch asks the running app, through a
  named event (`spend_app/native_activation.py`), to open its full window. Switching is
  transactional: the tab appears first and the full window hides only once the tab is really
  showing, so a failure leaves the full window up rather than no window at all.
- **Limits first, with a refill timeline for every window.** The full window groups providers most
  urgent first and tags them **About to run out**, **Dry before refill** or **Out of quota**. Each
  window gets a timeline from now to its reset: usable time at your pace, the stretch where it is
  dry before refilling, and a refill marker, with a note like "Dry in ~1h · refills in 2h". A window
  with no pace forecast shows a soft level bar of what is left ("Refills in 3h"), and an exhausted
  one reads "Out · refills in 2h". The time ruler and its legend appear only while at least one lane
  is drawn on the time axis. Balances show the amount, "balance left" and the runway.
- **Pace and urgency data, computed once.** `merge_provider_entries` now adds a `pace` object to
  every window (`state`, `hoursToDry`, `hoursDryBeforeReset`, `runsDryAt`; `null` when there is no
  fresh forecast) and `urgency`, `profile`, `fundsRunwayInfo` and `displayRank` to every provider.
  `spend_app/provider_urgency.py` holds the one rule. The tab and the full window use the same
  Python-computed order (`displayRank`), and the page has no JavaScript copy of the rule. Profiles
  of one provider sit together only when they are exactly tied. The existing `forecast` and
  `runway` text lines are unchanged.
- **A desktop log.** The desktop app now writes
  `%LOCALAPPDATA%\BURNRATE\logs\desktop.log` with its warnings and window transitions (such as
  Shrink to tab), rotating at 512 KB with three backups and redacted like the other logs. It is not
  written in `--demo` or `--smoke-test` runs.

### Changed

- **The full window is 440 × 640.** It opens at 440 × 640 (it was 380 × 556) with a minimum of
  380 × 520 (it was 336 × 440), set by `DEFAULT_SIZE` and `MIN_SIZE` in
  `spend_app/native_geometry.py`. Today, Running now, cost by model with its drilldown, token mix,
  the activity heatmap and plans are all still there, restyled for the new size and the limits-first
  layout. Plans show prices such as `$200/mo` from the analytics summary's subscriptions.
- **Window actions moved to the footer.** The footer holds Diagnostics, Share week, **Keep on top**
  (moved out of the title bar), the density toggle and Settings. The title bar keeps the
  live/Sample/Offline pill, the computer selector, refresh, **Shrink to tab** and close.
- **Clearer full-window states.** When no source has reported yet, the limits card says "Waiting for
  the first readings" with an **Add a source** link. A failed refresh shows a banner with the plain
  message and its error code, keeps the last values and marks them stale. An unavailable provider is
  a muted lane that says why.
- **Urgency order, unless you chose your own.** The full window sorts most urgent first. A saved
  drag-to-sort order still wins there (the hint reads "your order"); the tab always uses urgency
  order.
- **The tab never refreshes on its own.** It shows what the full window last fetched and updates
  when that changes, so the two agree and the hub gets no extra requests.
- **Tray menu.** **Show BURNRATE** is now **Open BURNRATE**, and there is a new **Show tab** item.
  Clicking the tray icon hides whichever window is up, or brings back the one you used last.
- **The sample data shows the new design.** `burnrate desktop --demo` now has Claude Code about to
  run out (54% left on its 5-hour window), Codex and OpenCode Go drying before they refill, Grok
  Build healthy and OpenRouter on a $23.40 balance.
- **`burnrate doctor` checks the tab page.** Its `desktop_assets` check now also looks for
  `tab_ui.html`.

### Fixed

- **The window opens at its true default size.** The frameless window used to come up a little
  smaller than its default size when nothing had been saved. It is now sized before it is shown.

### Removed

- **The in-page Mini mode.** The mini bar and the Full/Mini toggle are gone from the full window,
  replaced by the tab. An old saved `hudMini` preference moves to the tab surface and is removed.
  The bridge method `set_hud_mini` stays as a no-op so an old page can't fail.

### Upgrade notes

- **The window opens at the new size unless you saved one.** A saved size is kept, except that
  anything below the new 380 × 520 minimum is raised to it.
- **If you left the app in Mini mode, it opens as the tab.** The old `hudMini` preference becomes
  the tab surface on first start. Otherwise it opens as the full window; use **Shrink to tab** once
  and the app remembers.
- **A saved provider order keeps overriding urgency order in the full window.** Dragging providers
  defines your own order. To go back to most urgent first, use **Reset** under Settings → Custom
  provider order (it shows only while a custom order is saved). The tab is not affected: it always
  sorts by urgency.
- **No hub or protocol change.** The protocol version stays at 2, the same as 0.5.9, and no hub
  code, setting or database migration changed. A 0.6.0 desktop works with a 0.5.9 hub.

## [0.5.9] - 2026-11-17

### Added

- **One hub account per hub, email and password only.** Your hub account is your email address and a
  password of at least 12 characters. The first account can register without a setup token, and
  registration then closes for good (`AUTH-103`), so nobody else can claim your hub. You can change
  your password from the desktop app (it needs the current one and signs your other sessions out),
  and a forgotten password is reset on the hub's own machine with
  `burnrate hub reset-password <email>`. Account creation, sign-in, password changes and computer
  removal are written to the hub's audit log. `BURNRATE_SETUP_TOKEN` and
  `BURNRATE_ALLOW_REGISTRATION` are no longer used.
- **Each computer registers once.** Every install creates its own device id, so signing in again on
  the same computer reconnects the same entry (with a fresh machine token) instead of adding a
  duplicate. A name already used by a different computer is refused (`DEV-302`). Machine tokens
  refresh themselves before they expire.
- **The hub address is built into the app.** Release builds embed it from
  `BURNRATE_BUILTIN_HUB_URL` at build time (`https://` only; the build fails otherwise) through the
  generated `spend_app/_build_config.py`. For testing, `BURNRATE_HUB_URL` in the environment or in
  `%LOCALAPPDATA%\BURNRATE\.env` overrides it. The address is never shown or asked for in the app,
  and it is redacted from API responses, `syncCommand`, logs, error messages and the diagnostics
  copy. A hub address already saved in an older install moves to the resolved address on start.
- **Plain-English errors with a code.** Sign-in and sync failures now read like "That email and
  password don't match. Error AUTH-101" instead of raw server text. The codes live in
  `spend_app/error_codes.py` and fall into seven families: `NET` (can't reach the hub), `AUTH`
  (sign-in), `DEV` (this computer), `SYNC`, `HUB`, `APP` and `REQ`. `/api/hub/info` and the
  `X-BURNRATE-Protocol` header report protocol version 2, so an app and hub that no longer match
  say so (`HUB-502` or `APP-902`) instead of failing in odd ways.
- **Hub exposure guard.** In hub mode the hub refuses to start on a public or wildcard address
  unless you set `BURNRATE_HUB_ALLOW_PUBLIC=1`. Loopback, private (RFC 1918) and Tailscale
  addresses are fine. The hub trusts `X-Forwarded-For` and `X-Forwarded-Proto` only from the
  proxies listed in `BURNRATE_TRUSTED_PROXIES` (default loopback), and sign-in and registration are
  throttled per real client instead of one shared bucket behind the proxy.
- **Hub account screen in the desktop app.** Settings → Hub account lets you sign in or create the
  account, see your Computers with **Remove**, **Change password**, and **Sign out**. Removing a
  computer revokes its machine sync token only; any existing owner session on that device stays
  valid until signed out there or revoked by changing your password. Signing in
  returns as soon as this computer is registered; the first sync runs in the background, and if it
  fails you see `SYNC-201` and it retries by itself.
- **Credentials live only in your OS keychain.** The owner session and machine token are no longer
  kept in the SQLite database. Copies from older installs move to the keychain on first start
  (and are removed from the database only once the keychain read-back matches). If the keychain
  can't save a sign-in, you get `APP-903` instead of a silent fallback.
- **Dashboard features now in the desktop app.** Everything from the old web dashboard that you
  asked to keep:
  - **Analytics.** Time ranges from 15m to YTD and a tool filter, token-activity charts
    (stacked or cumulative), a weekday-by-hour heatmap, the "What a million costs" ladder, cost by
    model with a per-model and per-tool drilldown, "Where money leaks", forecast against plans, and
    a pricing-coverage banner for unpriced models.
  - **Running now and Diagnostics.** A live list of active agent sessions, and a Diagnostics view
    with per-computer freshness, ingest passes, quota pollers, unpriced models and
    provider-versus-computed variance.
  - **Compact mode extras.** A mini bar, a compact or comfortable density toggle, a weekly share
    card you can copy as an image, and a one-click quick plan suggestion.
  - **Setup and settings.** A full setup scan across every tool, with the experimental quota
    consent switches for Z.AI and OpenCode Go, per-kind notification toggles with **Send a test**,
    **Copy diagnostics**, and **Sync now**.

### Changed

- **Desktop commands replace the browser.** `burnrate demo` no longer opens a browser (use
  `burnrate desktop --demo` for the desktop app), and `burnrate serve` and `demo` now run only the
  JSON API. `burnrate doctor` checks the packaged `desktop_assets`.
- **Hub setup is leaner.** Signing in with your hub account is the only way to join a hub, and the
  hub must be reachable only over your tailnet or private network (see `docs/self-hosting.md`).
- **Upgrade migration drops `pairing_grants`.** Existing databases drop the obsolete
  `pairing_grants` table on startup (discarding any unused pairing codes). Computers that were
  already paired keep their machine tokens and keep syncing without signing in again.
- **Icons moved.** App icons now live in `assets/icons/` (they were in `src-tauri/icons/`).

### Security

- **Public hubs need a deliberate choice.** The bind guard (`BURNRATE_HUB_ALLOW_PUBLIC=1`), the
  trusted-proxy rule and per-client throttling above keep an open first-registration hub from being
  exposed or brute-forced by accident. Deploy it on your tailnet and create the account right
  away.
- **Credentials leave the database.** Owner sessions and machine tokens sit in the OS keychain
  only, not in SQLite. After an upgrade moves old copies to the keychain, the database is
  securely vacuumed (retried until it completes) and the moved credentials are rotated on the
  next hub contact, so a copy of the old database file can't be used to sign in.
- **Signing out revokes on the hub, not just locally.** **Sign out** clears this computer first,
  then revokes its owner session and machine token on the hub. A computer can revoke its own
  machine token (`POST /api/machines/self/revoke`) when no owner session is available. If the hub
  can't be reached, the revocations wait in the keychain and run on the next hub contact.
  Credentials minted by a sign-in or rotation that lost a race are revoked the same way.
- **Password and email changes share the sign-in guess limit.** While sign-in is locked out
  (`AUTH-102`), changing the password or email is refused without checking the current password.
- **Compose refuses public addresses.** The hub Compose file runs a `publish-check` step before
  Caddy and the hub start, and refuses wildcard, public or hostname addresses unless
  `BURNRATE_HUB_ALLOW_PUBLIC=1`.
- **Fewer ways in from the app window.** The legacy owner-session bridge methods and the
  `/api/setup/owner-session` and `/api/setup/rotate-machine` routes are gone; the desktop app's
  callable methods are fixed by a test.
- **No hub address in the app's output.** The built-in address is redacted from the UI, API,
  logs and diagnostics.
- **Errors never carry server text.** The desktop app shows fixed messages and codes, not raw
  responses from the hub.

### Removed

- **Browser HTML pages and asset pipeline removed.** Removed `/`, `/hud`, `/setup`, `/auth`,
  `/connections`, `spend_app/auth_page.py`, `spend_app/hud.py`, `spend_web/` (including
  `starting.html`), `frontend_src/`, and browser asset-build/preview scripts. All non-API paths
  now return `404` JSON (`REQ-404`), while `/api/*`, `/healthz`, and the native desktop window
  (`spend_app/wealthfront_ui.html`) remain intact; spoke owner sessions are held by the desktop
  bridge instead of the removed `burnrate_local` cookie.
- **Features that left with the pages.** The attention incidents panel, Repos today, the plan
  manager screens, the live-push (SSE) consumer, probe mode, the standalone/hub role switcher with
  LAN addresses, the Plans & Balances setup step, and the HUD preview cards are gone and have no
  replacement.
- **Pairing codes and pairing routes removed.** Computers now join the hub solely by signing in
  to your hub account. Removed `spend_app/pairing.py` (keeping `hub_origin` in
  `spend_app/hub_origin.py`), `/api/pairing/redeem`, `/api/setup/pair-hub`,
  `/api/setup/connect-spoke`, `PAIRING_PREFIX`, `encode_pairing_code`, `decode_pairing_code`,
  `ensure_tailscale_hub_proxy`, `detect_network_addresses`, `PAIRING_MINUTES`, desktop pairing UI
  and bridge methods (`create_pairing_code`, `join_with_code`), and CLI `machines register`,
  `sync --hub --token`, and `desktop --hub --token`. Redaction keeps masking historical `brpair_`
  tokens in old logs.
- **The Tauri HUD is retired.** `src-tauri/` is gone, along with `.github/workflows/desktop.yml`
  and the Tauri bundle, `latest.json` and update-signing steps in the release workflow. The native
  installer and `native-latest.json` are unchanged.
- **Scoop and winget manifests are no longer published.** They pointed at the Tauri bundle;
  `packaging/render_manifests.py` is removed.

### Upgrade notes

- **Retire the old Tauri HUD and stop any old background service.** The 0.5.9 installer leaves the
  old Tauri HUD installation in place: quit the old Tauri HUD from the system tray and uninstall it
  from Windows **Apps & features**. Also stop any running older BURNRATE background service before
  starting 0.5.9 so the new protocol-v2 service can take over cleanly.
- **Already-paired computers keep syncing.** Their machine tokens and sync cursors are unchanged,
  with no need to sign in again. An older hub account whose name isn't an email address keeps
  working, and the desktop app asks you once to add an email.
- **Put the hub on your tailnet and create the account right after deploying.** The first
  registration needs no setup token, so anyone who can reach a new hub can claim it. See
  `docs/self-hosting.md`.
- **Hub env vars.** Remove `BURNRATE_SETUP_TOKEN` and `BURNRATE_ALLOW_REGISTRATION` from the hub's
  environment (they are ignored now). Behind Caddy or another proxy, set
  `BURNRATE_TRUSTED_PROXIES` to its address, and set `BURNRATE_HUB_ALLOW_PUBLIC=1` only if you
  really must bind a public address.
- **Anything that opened a page in a browser** (links to `/`, `/hud`, `/setup`, `/auth`) now gets
  a `404`. Use the desktop app, or `burnrate desktop --demo` for sample data.

## [0.5.8] - 2026-11-16

### Security

- **The source installer only starts a verified desktop app.** `install.ps1` no longer downloads
  `burnrate-desktop.exe` from the `origin` remote with only a size check. It installs through
  `install-native.ps1`, which checks the pinned URL, size, SHA-256 and minisign signature. Local
  `target` builds and the cargo fallback require `-Dev`. `install-native.ps1` now embeds its
  verifier and public key, so the `irm | iex` one-liner never fetches a verifier.
- **Native HUD launch trusts a pinned certificate, not a subject name.** A signed file counts as
  BURNRATE only when its thumbprint is pinned (`BURNRATE_NATIVE_THUMBPRINTS`); any other SignPath
  signature is untrusted. A failed Authenticode check (`UnknownError`) is always refused.
  `/api/hud/native` launches only the installed app (plus dev builds with `BURNRATE_DEV=1`) and
  returns reason codes, not paths or exception text.
- **Login, registration and pairing redemption require a same-origin JSON request.** These routes
  no longer skip the cross-site check, and request bodies need `Content-Type: application/json` and
  `X-BURNRATE-Request`, so a cross-site form post cannot create the first owner.
- **Session secrets stay out of URLs and response bodies.** A break-glass `?token=` link redirects to
  the same page without the token and reuses an existing session. Session tokens are delivered only
  as the HttpOnly cookie, and login/registration no longer return machine tokens.
- **Hubs must use HTTPS** (loopback excepted). Every setup, pairing, sync and relay path checks the
  hub address before sending credentials; a saved `http://` hub fails closed.
- **The first-owner setup token is hardened.** Comparison is by digest, failures count toward the
  login throttle, and a hub refuses to start with a `BURNRATE_SETUP_TOKEN` under 32 characters.
- **Stored errors no longer carry raw exception text.** Collection errors use fixed messages by
  default, including the default local collection and the scheduler. One shared redactor now
  covers every stored error, source reason and diagnostics copy. Existing error rows and saved
  spoke sync errors are scrubbed once on upgrade.
- **Pairing and machine identity.** A name-only pairing code binds only when exactly one active
  machine has that name, can no longer revive a revoked machine, and is cancelled when that machine
  is revoked. Machine names stay unique, and pending codes from before this release are expired.
- **Legacy machine tokens marked for rotation are refused after a 14-day grace period.**
- **The spoke HUD stops showing a hub view after the hub rejects its session,** and never serves a
  cached owner view older than its limit.
- **Smaller attack surface.** `/docs`, `/redoc` and `/openapi.json` are disabled; unexpected
  `ValueError`s return a fixed `invalid_request`; the CSP adds `base-uri 'none'` and
  `object-src 'none'`; web pages can no longer call the desktop update-install command.
- **Local hardening.** The update client ignores proxy environment variables; the NSIS hook calls
  `taskkill` from System32; a failed junction check is treated as a link; agent-run names are
  capped at 120 characters; `burnrate doctor` prints home-relative paths.

### Added

- **Several profiles per local tool.** Claude Code, Codex, OpenCode, ZCode, Grok Build,
  Antigravity and Muse can each track more than one profile folder. Every profile's usage is kept
  under its own card, and profiles signed in to the same account share one limit reading instead
  of being counted twice. Traycer and API-key providers stay single-profile.
- **Profile auto-detection.** BURNRATE finds Claude Code (`~/.claude-*`), Codex (`~/.codex-*`)
  and OpenCode (`~/.opencode-*`) profile folders, plus folders listed in
  `BURNRATE_CLAUDE_ACCOUNT_DIRS`, `BURNRATE_CODEX_PROFILE_DIRS` and
  `BURNRATE_OPENCODE_PROFILE_DIRS`. Each tool's default folder is tracked automatically; other
  folders are shown as **detected** and are read only after you add them. Detection reads each
  folder's sign-in file only, never transcripts, and stores account ids as SHA-256 digests.
- **Usage limits per signed-in profile**, including Codex: each extra Codex profile gets its own
  weekly window.
- **Grouped sources in Settings.** Sources are grouped by provider, with **+ Add profile**,
  **Add** and **Dismiss** for detected folders, and **Rename** and **Remove** (**Stop tracking**
  for the default) on each profile.

### Changed

- The HUD no longer shows an "update available" button. Install updates from the tray menu or
  Settings.
- `BURNRATE_NATIVE_PUBLISHERS` is replaced by `BURNRATE_NATIVE_THUMBPRINTS`.
- The admin audit table and its triggers are recreated on start if missing.
- "Claude Code (second instance)" is replaced by profiles. A configured second instance becomes a
  Claude Code profile; usage it recorded before the upgrade stays with the main Claude Code card,
  and only new usage is kept separate.
- Source status reflects what is actually found: `receiving`, `added`, `detected`, `not found`,
  `disabled` or `error`, replacing "already monitored".
- Connection settings move to `connections.v2`. The previous `connections.v1` is left in place,
  including its credential references, so an older binary can still read it after a rollback.
- If a profile's approved folder is moved or replaced by a junction, BURNRATE stops reading it and
  marks it as needing attention until you reconnect it.

## [0.5.7] - 2026-11-14

### Security

- **Paired-computer session management now requires a local sign-in.** The spoke's loopback API
  previously relayed hub session listing, revocation, rotation and sign-out using the stored owner
  session without checking the caller. A new `burnrate_local` HttpOnly cookie, issued when the owner
  signs in on the spoke, gates those routes; break-glass rotation is refused on a spoke and must be
  done on the hub. Anonymous local requests now get 401.
- **The static bearer is restricted by default.** `BURNRATE_ALLOW_ADMIN_BEARER` now defaults to `0`,
  so `BURNRATE_ACCESS_TOKEN` only works on `/api/auth/bootstrap` and `/api/auth/rotate` unless
  automation explicitly opts in with `1`.
- **Desktop launch checks resist local tampering.** PowerShell is resolved by absolute system path
  instead of `PATH`/CWD, and the binary is held without write or delete sharing across the
  signature check and launch.
- **Machine registration no longer prints a token on a command line.** The suggested sync command
  uses `--token-file`; the token is still shown once in the response.
- **Hub shell pages redirect anonymous visitors to `/auth`,** and `/healthz?supervisor=1` is
  owner-only on a hub. Liveness stays public for the watchdog and `burnrate hub update`.

### Fixed

- `burnrate hub update` checks public service health after restart and reads the installed
  build over SSH, avoiding a false update failure from the protected `/api/spend` endpoint.

## [0.5.6] - 2026-11-14

### Added

- OpenCode provider rows: Isoquant and other custom providers now have separate usage rows,
  alongside the existing Z.AI and OpenCode Go plan rows. Historical message events are reassigned
  in place; ambiguous legacy provider attribution stays explicit, and unpriced tokens remain counted.
  Provider rows have stable chart colors, retain Grok route evidence, and preserve earlier attribution
  when a session switches provider. The cumulative-history backfill runs once.
  Legacy Go totals without matching message evidence stay on a recorded-usage row; matching messages
  refine them onto the source profile's plan. Provider switches before upgrade retain the stored
  historical provider.

### Security

- **Authorization model replaced (V2-M01, V2-M02, V2-L05).** Explicit owner/machine/anonymous
  principals; isolated own-machine usage reads; hashed 90-day machine tokens and one-time refresh;
  hashed 30-day owner sessions with HttpOnly SameSite=Lax cookies, device labels, revocation and
  credential controls at `/auth`; 15-minute, Host-bound, one-use pairing invitations; append-only
  admin audit. Spokes use a separate owner session for All computers and show scoped usage when
  owner access ends. Legacy machine records migrate once to creation + 180-day expiry and require
  rotation. Existing owners keep their passwords without repeating the setup-token step.
- **Static bearer deprecated for the UI.** `BURNRATE_ACCESS_TOKEN` remains break-glass and explicitly
  configured legacy automation; `BURNRATE_ALLOW_ADMIN_BEARER=0` limits it to bootstrap/rotation.
  Credential rotation persists a replacement hash, so the old environment value cannot revive.

- **Hub authentication now fails closed.** With `BURNRATE_CENTRAL_SERVER=1`,
  every API read and write requires a valid principal (owner session, explicitly configured
  bearer automation, or a scoped machine token). The Docker reference deployment requires the token,
  sets `BURNRATE_ALLOWED_HOSTS`/`BURNRATE_ALLOWED_ORIGINS`, and documents the
  owner session flow.
- **First-account takeover fixed.** Creating the first account on a hub also
  requires `BURNRATE_SETUP_TOKEN`; registration and login are rate-limited and
  answer unknown users and wrong passwords identically. Passwords now use
  PBKDF2-SHA256 at 600,000 iterations with transparent migration from 120,000.
- **Reads are Host-checked.** An exact Host allowlist now covers GETs and pages,
  closing the DNS-rebinding read path; test hostnames are accepted only under
  pytest.
- **Bearer handling fixed.** Any `Authorization: Bearer` value no longer skips
  the origin/CSRF guard; only an authenticated admin or machine token does.
- **Supply chain.** GitHub Actions are pinned to commit SHAs, the Tauri CLI and
  PyInstaller are pinned, Python dependencies install from hash-locked exports
  of `uv.lock`, and CI adds `cargo audit`/`npm audit` with Cargo and npm
  Dependabot coverage.
- **Installer verification.** The one-line installer now verifies the
  installer's Ed25519 minisign signature against the pinned update key in
  addition to its SHA-256.
- **Desktop and tokens.** The Tauri shell has a concrete CSP and grants commands
  only on port 17331; sync tokens can come from a file or environment instead of
  a command line. POSIX data, `.env` and database files are private, and
  `br_m_`/`brpair_` values are redacted from copied diagnostics.
- **Low-finding hardening.** `/api/hud/native` verifies the desktop binary's
  Authenticode signature and publisher before launching it, and
  `BURNRATE_REQUIRE_SIGNED_NATIVE=1` refuses unsigned builds. The reference
  compose file pins the hub and Caddy images by digest, the weekly price job
  installs from the hash-locked export, and a hub that already has an owner
  warns when `BURNRATE_SETUP_TOKEN` is still set.

### Changed

- Rewrote the README for the 0.5.5 native app: public installers, current
  provider coverage, the exact/derived/unavailable accuracy model, privacy
  guarantees and supply-chain verification.
- Replaced the beta-era security policy with a supported-version table, private
  advisory intake, response targets, scope and the invariants the product
  relies on.
- Modernized `CONTRIBUTING.md` for the native window, the three-OS CI matrix and
  the UI/layout guardrails, aligned the Code of Conduct's enforcement channel,
  and completed the Apache-2.0 appendix copyright line.

## [0.5.5] - 2026-11-14

### Added

- `scripts/install-native.ps1`: a one-line per-user Windows PowerShell installer
  (`irm https://raw.githubusercontent.com/kamol-nazarov/myBurnRate/prod/scripts/install-native.ps1 | iex`)
  that fetches `native-latest.json` from the latest GitHub Release, validates the
  release URL, byte size and SHA-256 digest before running anything, installs into
  `%LOCALAPPDATA%\Programs\BURNRATE`, and launches `myBurnRate`.

### Changed

- Redesigned the native desktop window for higher density and calmer scanning:
  a compact split hero pairing the API-equivalent figure with an inline interval
  timeline, an integrated three-column summary strip (`Burn rate`, `Cache hit`,
  `Value vs plans`), a tactile segmented period control (`Today`, `7 days`,
  `Month`, `All`), a compact computer-scope selector, and a two-column provider
  tile grid that expands full-width for window meters and an aligned two-column
  token breakdown ledger (`Alt+Arrow` and 2D pointer drag-and-drop supported,
  stacking cleanly to one column at narrow widths).
- Switched the native desktop window's offline embedded variable font to
  **Manrope** (`spend_app/fonts/manrope-latin.woff2`, SIL OFL 1.1).
- Updated `README.md` and `docs/native-app.md` with direct public release
  install instructions and screenshots for the published native installer.

### Fixed

- Kept the computer-scope popover inside narrow viewports and ensured hero,
  timeline, and summary metrics distinguish measured zero from missing history.
- Included `src-tauri/icons` in `.dockerignore` and `Dockerfile` so the
  multi-arch `ghcr.io/kamol-nazarov/myburnrate-hub` container image builds
  cleanly on release tags.

## [0.5.4] - 2026-11-13

### Added

- A native desktop usage window for Windows. It shows API-equivalent value and
  recorded tokens for today, the last 7 days, this month or all time, with a
  provider logo, a drawer of limits and token detail per tool, a chart, and a
  filter for each paired computer. It is frameless, with its own minimize and
  close buttons and resize edges, and uses the embedded Plus Jakarta Sans font.
  Source connections and computer pairing are in its Settings. A portable
  Windows build and CI smoke checks exercise both the interface and collector.
- Remaining usage, not just usage. Each row shows what is left of a plan window
  or prepaid balance. Several accounts of one tool (for example two Claude Code
  profiles) are separate rows with their own tag. Hovering a row shows that
  day's token burn, rows can be dragged into your own order, and the window can
  fade when the pointer leaves it, with pinning on top kept independent of the
  fade.
- Sign in to a hub from Settings -> Computers: enter the hub address, your
  account and this computer's name, and the computer joins "All computers"
  without a pairing code.
- Dark and System themes for the native window, a guided first-run screen that
  finds local tools and takes an API key in place, keyboard navigation with
  focus rings and Alt+Up/Down row reordering, and reduced-motion support.
- The native window remembers its position and size, and closing it keeps
  BURNRATE in the notification area, with Show, Refresh, Settings and Quit on
  the tray icon. The tray warns when a prepaid balance runs low; plan-limit
  alerts still come from the background service, and one Settings switch
  controls both.
- A per-user Windows installer for the native app (`myBurnRate_<version>_x64-setup.exe`)
  with in-app updates: an installed copy checks `native-latest.json` on GitHub
  once after it starts and then daily, and installs only after you click, once the
  download's size, SHA-256, update signature and (for a signed app) publisher
  match. Portable and source copies never check on their own, and
  `BURNRATE_NO_UPDATE_CHECK=1` turns every check off. See the privacy notes.
- Optional Authenticode signing for local native builds through `BURNRATE_SIGN_*`
  environment variables, and a native release job that signs the installer through
  SignPath when it is configured.
- Gemini 4 Carbon (Antigravity, every effort level) is priced: $2.00 input,
  $0.10 cached input and $10.00 output per million tokens until 1 December 2026,
  then $4.00, $0.20 and $20.00.

### Changed

- The hub bounds its expensive reads. The summary and HUD endpoints run on one
  dedicated worker and answer 503 with `Retry-After` when it is busy, so health
  checks stay responsive while a large read is running. `burnrate hub update`
  now needs a clean checkout, installs the Python dependencies, checks the
  installed certificate bundle and runs a host security gate before it restarts
  the service. Keep `BURNRATE_SUMMARY_PREWARM=0` on the central hub.
- Tauri command permissions, an app-wide CSRF and DNS-rebinding guard, a single
  rotating service log, SQLite retention pruning, and a lighter start (the HUD
  starts alone and the main window loads only when opened) from the security
  and resource audit.
- The native app uses distinct marks for ZCode and Antigravity.
- Python installs and source distributions now include the native app's icons.

### Fixed

- Reject invalid and revoked machine bearer tokens, preserve pairing identity
  during offline fallback, and retry source changes with the same mutation ID
  after a lost response.
- Keep imported usage corrections visible in cached summaries without rescanning
  settled history after unrelated recent activity or empty synchronization runs.
- Preserve hub errors when changing plans from a paired computer. Correct plan
  boundaries, quarterly costs, telemetry timestamps, and invalid pricing inputs.
- A paired computer can edit and add plans that live only on the hub, forwards
  the hub's rejection or conflict instead of saving locally, and fails an
  offline save without writing anything. A correction preview comes from the hub.
- A quarterly plan accrues its exact calendar quarter, and the preview of a
  plan term that has not ended respects the plan's end date.
- Timestamps outside the valid range are quarantined, telemetry without a time
  zone is read as UTC, price cards with non-finite rates are rejected, an
  explicit free one-hour cache-write rate is respected, and negative usage is
  quarantined without losing the valid rows beside it.
- An ingestion source that keeps failing no longer loses the record of its last
  success to retention pruning. A settled model correction moves tokens to the
  right meter in the HUD.
- Muse tokens are no longer counted twice, and an idle Muse weekly window is
  informational until Muse is used again.
- On Windows the single-instance lock is scoped to each desktop, and clicking
  the shortcut brings an open BURNRATE window forward.
- The native window keeps "unavailable" when it is resized, waits for a cold
  full-history read before declaring a hub unavailable, and no longer lets
  Windows repaint a caption over the frameless window.

## [0.5.3] - 2026-10-28

### Fixed

- Grok calls keep their model when the Grok CLI trims its log. The CLI cuts
  the head of `unified.jsonl`, and the next pass read the remaining calls
  again without their "model changed" line: calls already priced as
  `grok-4.7-build-fast` moved to unknown, and the HUD showed the day as a
  floor with "2.19M tokens have no published price (unknown)". A call read
  again without a model keeps the one it was stored with. A call with no
  model in a session with no completed turn takes the one model its
  `updates.jsonl` records (`_meta.modelId` on each prompt), which also
  prices calls already stored as unknown.

## [0.5.2] - 2026-10-26

### Fixed

- Installing an update from the HUD works. The HUD page comes from the local
  service, which Tauri treats as a remote origin, and no capability allowed
  the app's own commands for it: the HUD offered each update, and every click
  was refused with "Command install_update not allowed by ACL". The two
  update commands are now declared in `build.rs` and allowed in the default
  capability, and a test checks both.
- A failed update stays offered, so "try again" retries it. Before, the first
  attempt removed it and every retry failed with "No update is waiting".
- The HUD says why an update failed, and so does the tray menu item, which
  then retries.
- The HUD card is all but opaque. At 80% opacity, text in the window behind
  read through it.
- On Windows, the service no longer starts a program to list processes. It
  found Antigravity's language server by running PowerShell on every
  collection pass, about every six seconds; it now reads the process list
  and command lines through the Windows API, in about 12 ms. The
  no-console-window test also covers helpers handed `run=subprocess.run`, and
  a new test fails if process discovery starts any program.

## [0.5.1] - 2026-10-26

### Fixed

- On Windows, a terminal window no longer flashes each time setup loads. The
  installed service has no console, and the two `tailscale serve` calls in
  setup started a console program without hiding it. A test now fails on any
  background command started without `creationflags` or `startupinfo`.

## [0.5.0] - 2026-10-26

### Added

- A real installer. The desktop app now ships its own copy of the BURNRATE
  service (built with PyInstaller), so a download needs no Python, git or
  PowerShell. The Windows installer installs per user, stops the app and
  service before replacing files, and its "delete app data" box also removes
  BURNRATE's database, settings and logs.
- The desktop app starts the service itself, restarts it when it dies or stops
  answering, and stops it on quit; on Windows a job object ends it even if the
  app crashes. Windows open on a "Starting BURNRATE" page instead of waiting.
- An installed app starts at sign-in (a tray switch turns it off) and checks
  GitHub Releases for signed updates; the HUD and tray offer to install one.
- `BURNRATE_DATA_ROOT` moves the database, settings and logs together, and a
  service on another data root gets its own process lock.
- macOS and Linux. The service runs there (file lock instead of a Windows
  mutex, notifications through `osascript` or `notify-send`, keys in the
  Keychain or the Secret Service), and releases include a `.dmg` for Apple
  Silicon plus a Linux AppImage and `.deb`. Tests run on all three systems.
- Releases are built on GitHub Actions from a version tag, with build
  provenance attestations, a `SHA256SUMS` file and a signed `latest.json` for
  in-app updates. The Windows installer is signed through SignPath once the
  project is approved (see `docs/code-signing.md`); the release stays a draft
  until it is published by hand.
- Scoop and winget manifests with every release.
- A Docker image and Compose file (with Caddy for HTTPS) to run a hub on a
  server; see `docs/self-hosting.md`.
- Cost per repository: the HUD lists today's value by the repository each
  session ran in. T3, Claude Code and Orca worktrees count toward their
  repository.
- A share button in the HUD copies the last seven days as an image: value at
  API rates against the plans, tokens, cache hit, sessions and top tools. It
  never names a repository.
- `burnrate demo` serves a month of made-up usage on `127.0.0.1:17377` without
  reading anything from the computer it runs on.
- A weekly workflow lists price cards that need a person's attention (a price
  window ending soon, or an OpenRouter price that moved) in one open issue. It
  never edits a card.
- A rate card for GPT-6.1 Terra ($1 input, $0.05 cached, $1.25 cache write,
  $5 output per million tokens; 2x / 1.5x above 272K input tokens).

### Changed

- BURNRATE no longer reuses Claude's sign-in. It never reads or refreshes
  `~/.claude/.credentials.json` and never calls Anthropic's plan-usage
  endpoint; setup's Claude switch is gone. Claude meters come from the plan
  usage Claude Code caches in `.claude.json` (now kept for up to a week and
  shown with its age, with a passed reset read as reset), Claude Desktop's
  history, or Traycer, whichever is newest.
- Release notes moved to `docs/releases/`.
- Code and tests no longer name a private hub host or checkout path.
- A shorter README with screenshots, downloads and first-open steps; the
  detail moved to `docs/user-guide.md`, `docs/configuration.md` and
  `docs/development.md`.
- One stated methodology for every token count and API-rate value
  (`docs/pricing.md`, "Methodology"). A tool's own cost estimate (OpenCode's
  `cost`) no longer outranks the published card; a provider's own charge still
  does. Rate cards can price peak hours, and the DeepSeek V4.1 Flash and V4
  Pro cards do.
- The HUD and dashboard show a capacity card only for a tool in use: one that
  has given a real meter reading, recorded usage in the last 30 days, or has
  an active plan. A tool that is not installed no longer shows an empty
  "quota unavailable" card; a used tool whose meter is missing still does.

### Fixed

- Grok Build usage was counted twice: once per model call and once per
  completed turn. Each turn now counts once, at Grok Build's own charge
  (`costUsdTicks`); calls of a turn that never completed still count. Every
  database, a hub included, removes its stored duplicates once at start-up
  after a backup to `backups/pre-grok-dedupe-*.db`, and a hub drops them from
  computers on older versions as they push.
- GPT-6 Sol, Grok 4.7, Grok 4.7 Fast and the DeepSeek API's `deepseek-flash`
  had no rate card, so their tokens counted toward today but their value did
  not. Claude Sonnet 5.5's cache hits were priced at $0.20 per million instead
  of the published $0.10. DeepSeek API reasoning tokens were dropped.
- The HUD's today figure marks a partial day with `≥` and says how many tokens
  have no published price. See `docs/burnrate-pricing-reconciliation-oct26.md`.

## [0.4.0-beta.1] - 2026-10-26

- Start the 0.4 line. The code is 0.3.0-beta.19's; the version moves because
  the HUD-first desktop app, hub and spoke sync, native shell and rebuilt setup
  are a different application from the dashboard the 0.3.0 betas began as.
  Production (the hub) now tracks the `release/0.4.0-beta.1` branch.

## [0.3.0-beta.19] - 2026-10-26

- Give each extra OpenCode profile (`~/.opencode-<name>`, or a directory in
  `BURNRATE_OPENCODE_PROFILE_DIRS`) its own OpenCode Go quota lane, such as
  **OpenCode Go · Profile 2**, read with that profile's own Console key. A
  profile on the same account as the default one is ignored.
- Add a DeepSeek balance lane. Connect a DeepSeek API key in Connections; the
  official `/user/balance` endpoint reports the USD balance left.
- Show the money left on pay-as-you-go lanes (OpenRouter, DeepSeek) on the HUD
  row itself instead of "PAYG", and carry a fresher local balance over the
  Hub's on a Spoke.
- Explain a rejected OpenRouter key: the credits endpoint needs a management
  key, not an inference key.
- Rebuild setup around the HUD in four steps: **This computer** (just this
  computer, join my hub with a pairing code or account, or make this the hub
  and create pairing codes), **What we found** (one honest row per HUD card:
  usage, meter, the fix, and the three sign-in-reuse switches), **Plans &
  balances** (plans suggested from the meters, OpenRouter/DeepSeek keys), and
  **Check** (live HUD preview and anything still needing you).
- **Set up later** stops the desktop app reopening setup on every launch; the
  HUD's new gear button and the tray reopen it. `/connections` opens the keys
  step, so keys work without the dashboard.
- Signing in to a hub account never creates one; registration needs at least
  8 characters. Setup changes require BURNRATE's own request header, so another
  web page cannot repoint this computer at a different hub.
- Connecting a tool's default location (Auto-detect) no longer switches off its
  activity and plan meter; only custom or disabled locations do.
- The wizard's first check answers in milliseconds: it reads the ingest log
  instead of running full diagnostics, and its scan only asks the scheduler to
  collect now instead of running a second import inside the request.
- Remember which session files were already read across restarts
  (`ingest_file_cache`), so the first pass after a restart skips unchanged
  Claude, Codex and Muse files instead of re-reading every one (Claude: about
  6 minutes down to under 2 seconds on a large history). OpenCode skips
  sessions whose fingerprint has not changed.
- Save long first reads in batches of 5,000 events, so a cold read no longer
  holds the database write lock for minutes.
- Move the usage de-duplication map out of `app_meta` into a compact
  `usage_keys` table. Existing entries move over in small background steps;
  reads fall back to the old rows until each step lands.
- A quota poll whose save fails (for example "database is locked") retries in
  a minute instead of waiting a whole interval with nothing recorded.
- Collection runs in its own worker process in the desktop service, so a long
  read never slows the HUD or the API. A stuck worker is replaced.
- Count usage from extra profiles: an extra Claude account's `projects` folder
  and an extra OpenCode profile's sessions are recorded under that card's key
  (`claude-code-work`, `opencode-go-2`), so each card gets its own burn rate.
- Setup lists plans that need a look (a plan for a retired tool, or a custom
  plan that matches a known card) and fixes them in one click, on the hub when
  this computer is a spoke.
- Muse Code's meter says it is idle when Meta's endpoint stops reporting a few
  hours after the last use, instead of looking broken. Antigravity's says the
  app is closed when its language server is not running.
- Hubs: a hub that has an account accepts no new ones unless
  `BURNRATE_ALLOW_REGISTRATION=1` (computers join with pairing codes); there
  is no built-in hub address; the hub check compares builds (version plus
  commit), not just version numbers; and `burnrate hub update` updates a
  self-hosted hub over ssh and reports the build it now runs.
- The docs now match the defaults: the desktop service turns the sign-in-reuse
  reads on at first start, and setup shows each as a switch.
- Balance runway: OpenRouter and DeepSeek cards say how long the balance lasts
  at the recent spend ("about 12 days at your current spend ($3.40/day)"),
  from the last 14 days of readings. Top-ups are not spend. The HUD shows the
  days left in the reset column, with the daily spend in its tooltip.
- Desktop notifications from the service as Windows toasts: a plan passes its
  alert level, a plan will run out before it resets, a meter has not updated
  for over an hour, or hub sync keeps failing. Each is sent once per window or
  stretch and waits out quiet hours unless a run-out is under two hours away.
  Setup's Check step has a switch for each and a test button;
  `BURNRATE_DESKTOP_NOTIFICATIONS=0` turns them all off.
- **Copy diagnostics** in setup's Check step: versions, freshness, meters,
  recent failed runs and the tail of the service logs, with keys, e-mail
  addresses and the home folder removed. Nothing is sent anywhere.

## [0.3.0-beta.18] - 2026-10-24

- Kill HUD staleness at the root: local collection no longer waits for a
  viewer, so a hidden window, a sleeping laptop or a wedged poll can never
  stop ingestion. A stalled collection loop is always reported as an alarm
  instead of being masked as "deferred".
- Show the data's age in the HUD (`Updated 12s ago`) and alarm when the data,
  the live-meter poll or the recorded-usage poll goes quiet. Every HUD fetch
  now has a 12-second abort, so one hung request cannot freeze later polls.
- Forecast run-dry from measured token burn when quota pace is stale or
  missing (`basis: usage`), including 5-hour and weekly windows. A quiet last
  hour is zero burn, not the window's historical average.
- Refresh HUD payloads with `lastIngestAt`, `lastIngestAgeSeconds` and
  `stale`, computed from the newest successful ingest pass.
- Keep provider data read-only; provider schema selection is unchanged.
- Update the stale test fixtures that still expected Cursor collection, and
  drop configured-but-never-attempted lanes from a group whose other sources
  have real evidence.

## [0.3.0-beta.17] - 2026-10-22

- Fix "today" counting from UTC midnight when `SPEND_TIMEZONE` is unset.
  The default timezone is now this computer's own IANA zone, so every
  since-local-midnight total covers the local calendar day; an evening in
  New York previously showed only the usage after 00:00Z (20:00 local).
  `SPEND_TIMEZONE` still overrides, and UTC remains the fallback when the
  system zone cannot be detected.
- Count interactive Codex CLI sessions again. Current CLI builds write
  originator `codex-tui`, which the rollout reader rejected as unsupported,
  silently dropping those sessions from the ledger.

- Stop the HUD's recorded usage flipping between this computer and the hub.
  A spoke keeps the last hub copy across a sync and answers a HUD poll at
  once while that copy renews, and a window-token total follows a row whose
  tokens were revised in place. The computer filter keeps each computer's
  own spend, and this computer's filter still counts the usage collected
  here when the hub has not answered.
- Show tokens burned inside each quota window when hovering a HUD meter, split
  into fresh input, output and cache reads, from the usage already collected for
  that plan (`windowTokens` on `/api/spend/hud/usage`). Weekly meters also list
  today's tokens since local midnight by model. Z.AI counts OpenCode and ZCode
  usage only, Antigravity splits Gemini from its other models, and extra Claude
  accounts show no figure because only the default profile's sessions are
  collected.
- Rebuild the HUD tooltips: one card layout (title, figure, label/value rows,
  footer), short labels on the icon buttons, a single pace verdict per meter,
  and tips that close when the pointer leaves the window, follow the hovered
  row through a data refresh, and are swept if their row is no longer hovered.
- Make the native HUD window transparent. The card is see-through at rest and
  firms up under the pointer; tooltips stay solid. A tall tooltip grows the
  window downward instead of being clipped.
- Animate collapse/expand between the full and mini HUD, and fix the mini
  button drawing both of its icons at once: one icon now turns between
  "collapse" and "expand".
- Fix Z.AI quota readings freezing after a key change: every stored Coding Plan
  key is tried (OpenCode 1 and 2, ZCode, and now glm-acp-agent or
  `Z_AI_API_KEY`), the one Z.AI accepts is remembered, and a rejected key is
  reported as an authentication error instead of an empty reading.

## [0.3.0-beta.16] - 2026-10-22

- Add OpenCode Go. OpenCode messages served by Go (`providerID=opencode-go`)
  are now their own tool instead of counting toward the Z.AI Coding Plan, with
  reasoning billed as output, and are valued with a new `pricing/opencode-go.yaml`
  card built from the official Go rates (it reproduces OpenCode's recorded Go
  cost). A new OpenCode Go card shows the 5-hour, weekly and monthly limits from
  OpenCode's usage endpoint, using the Console key OpenCode already stores
  (consent `BURNRATE_ENABLE_OPENCODE_GO_QUOTA`, on by default; no card without a
  Go subscription). OpenCode Go and Go Plus are plan presets, and the HUD shows
  a pace tick for monthly windows.
- Read the Z.AI Coding Plan key from OpenCode 2's credential store when the
  OpenCode 1 `auth.json` has none.
- Keep usage collection active while the HUD is open, including on paired
  spokes and hubs, so spend and tokens continue updating after midnight.
  Quota meters still load independently of collection and dashboard summaries.
- Give resumed collection its own watchdog grace period after idle time, and
  show collection failures in the active HUD's freshness report.
- Make the HUD the product. The full dashboard is off by default and returns
  with `BURNRATE_ENABLE_DASHBOARD=1`; otherwise `/` opens the HUD, the desktop
  app starts with its main window hidden (shown only for setup), and the tray
  menu no longer offers the dashboard. In Mini mode, clicking a plan lists all
  of its windows.
- Keep HUD numbers on screen while polling. A meter whose newest poll returns
  no value holds its last reading (dimmed, explained in its tooltip) until
  that window resets, a plan missing from one response stays for up to 15
  minutes, and spend figures hold until the date changes. A manual poll's
  result shows as soon as it lands.
- On a paired spoke, serve the HUD's last hub copy at once and renew it in the
  background, so a slow or unreachable hub no longer stalls each refresh. New
  local quota data marks the copy stale instead of discarding it, and a failed
  hub read falls back to that copy rather than a local-only view.
- Cut the Grok Build collection pass from about 15 seconds to about 3 while
  a session is active: unchanged `updates.jsonl` files reuse their parse,
  only sessions whose rows changed are reconciled again (every session is
  fully reconciled at least every five minutes), and the session files are
  listed once per pass. Stored rows are identical to a full pass.
- Fix a Grok reconcile crash when a session had both unified-log rows and a
  recorded signal total.
- Remove Cursor: its local, usage-service, Admin API and CSV collectors, the
  Cursor quota and activity readers, the `network-ingest` job, the
  `cursor-local`/`cursor-csv`/`cursor-admin` backfill commands, and the
  `CURSOR_API_KEY`, `CURSOR_IMPORT_PATH` and
  `BURNRATE_ENABLE_CURSOR_USAGE_SERVICE` settings. Traycer runs launched in
  Cursor are skipped. Cursor usage duplicates SuperGrok usage, so it is no
  longer counted: each database (local and Hub) removes its recorded Cursor
  rows once, after a verified backup in `backups/pre-cursor-removal-*.db`,
  without changing the schema version, and a Hub drops Cursor rows pushed by
  computers on an older version. A saved Cursor plan groups with SuperGrok.

## [0.3.0-beta.15] - 2026-10-20

- Start HUD quota and activity polling without importing transcript history or
  computing the full dashboard summary. Recorded spend statistics load through
  a separate endpoint so they cannot hold up the live meters.
- Request historical collection only from a visible full dashboard. After two
  minutes without dashboard requests, finish the current source and defer
  further scans. Quota polling, activity polling, and spoke sync keep running.
- Keep deferred history separate from HUD freshness and watchdog stall checks.
- Move live-stream database and hub reads off the web server's event loop.
  Detect committed database changes with SQLite's change counter instead of
  scanning usage history for every viewer every two seconds.

## [0.3.0-beta.14] - 2026-10-19

- Stop the console window that opened every 5 minutes. uv had written the
  console launcher as `.venv\Scripts\pythonw.exe`, so the watchdog (and the
  dashboard at sign-in) each opened a console, and closing it ended the
  service. Install now swaps in the base interpreter's windowless venv launcher
  whenever it finds a console one.
- Track every signed-in Claude Code account. Each extra profile (for example
  `~/.claude-work`, or any directory in `BURNRATE_CLAUDE_ACCOUNT_DIRS`) gets its
  own quota lane, "Claude Code · Work", in the dashboard, Sidecar HUD, and Mini
  HUD. The lane reads the plan usage Claude Code cached for that account (no
  network) and falls back to that profile's own OAuth usage when the cache is
  older than 20 minutes. A spoke shows the lane even before its hub knows it.

## [0.3.0-beta.13] - 2026-10-19

- Redesign the dashboard, Sidecar HUD, and setup wizard as one "Instrument"
  system: a graphite (dark) or paper (light) ground that follows the OS until
  you pick one with the new theme button, Bahnschrift (DIN) numerals and labels,
  hairline grids instead of pastel cards, numbered sections, and a single ember
  accent for what needs attention.
- Show every quota window as a segmented meter with an even-pace tick, colored by
  that window's own pressure (neutral, ember from 60%, red from 85%), so a hot
  weekly window is flagged even when the card's lead window is quiet.
- Rebuild the Sidecar HUD around one large "today" readout, a three-cell strip
  (burn rate, cache, tokens), and aligned per-window meter rows. Mini mode is now
  a glance strip: today's spend plus one line per plan showing its tightest window.
- Replace the brand mark and native app icons with a gauge whose redline is ember.
- Show each provider's real logo wherever it appears: capacity gauges, live
  agents, tool filters, the chart legend and tooltip (tinted in the tool's chart
  color), model and subscription rows, the price ladder, tool detail pages, data
  health, every dialog, the Sidecar HUD (including Mini), and the setup wizard.
  The marks ship as one cached sprite, `/logos.svg`.
- Render the weekday-by-hour heatmap on an ember ramp with a square-root scale so
  quiet hours stay distinguishable from empty ones.
- Stop the dashboard from scrolling itself down on load at phone widths.
- Keep usage meters current: Cursor's usage service now fetches only the recent
  tail on its own scheduler job instead of re-downloading the whole history in
  the shared local pass, which had held every other source behind it for
  minutes. On a spoke, a fresher local quota reading now replaces the hub's
  older one.
- Skip re-reconciling OpenCode, ZCode, and Grok stores whose files have not
  changed since the last clean pass (a full pass still runs every 5 minutes).
- Stop re-reading every Grok session `updates.jsonl` on each pass. An unchanged
  file reuses its parse, so this step drops from about 6 s (777 MB across 446
  files here) to under 1 s.
- Stop re-reading idle Claude Code transcripts on every pass. A transcript with
  any permanently unusable record (an older revision, a conflicting cache
  duration) was never cached, so about 1 GB of days-old transcripts was parsed
  and reconciled every 30 seconds. The Claude pass drops from about 20 s to
  about 4 s, and those files are still reported as partial.
- Fix the Traycer source, which failed on every pass with "A source link points
  outside the approved location": its duplicate check opened BURNRATE's own
  database through the provider-file confinement. Usage that only Traycer
  recorded (Codex, Claude Code and pre-log Grok runs it launched) is now
  counted; Cursor runs it launched are left to Cursor's own local store.
- Add a freshness alarm. `GET /api/spend/freshness` reports, for this computer
  only, every source that failed or went stale, quota meters holding a reading
  that newer polls could not confirm (with the provider's reason), hub sync
  failures, a stalled collection loop, quiet synced computers, and a hub running
  a different BURNRATE version. The Sidecar HUD status pill (and the Mini HUD)
  and the dashboard status pill name the first issue in amber, and Diagnostics
  lists them all.
- Add a watchdog: `install-burnrate.ps1` registers `BURNRATE Watchdog`, which runs
  `pythonw -m spend_app.watchdog` every 5 minutes and restarts the service through
  the new `restart-burnrate.ps1` when it stops answering or its collection loop
  stalls (10 minutes without a finished pass; 30 for the first pass after a
  start). An explicit `stop-burnrate.ps1` is respected; restarts are capped at
  3 an hour.
- Rotate `dashboard.log` at 5 MB with three backups, and drop per-request HTTP
  and per-job scheduler chatter, which had grown the log to about 150 MB. Each
  local collection pass now logs one line with its duration and slowest sources.

## [0.3.0-beta.9] - 2026-10-14

- Add central account server hosting on `tk-server` (`/api/account/register`,
  `/api/account/login`, `/api/account/subscriptions`) so any computer logged into
  the account automatically syncs usage, live provider quotas, and subscriptions.
- Simplify the Application Setup Wizard (`/setup`) to a 2-step flow: Step 1
  logs in (or creates an account with subscription presets), and Step 2 connects
  the AI coding providers installed on that computer.

## [0.3.0-beta.8] - 2026-10-14

- Add interactive 5-step Application Setup Wizard (`/setup` and `/api/setup/*`)
  for configuring computer identity, multi-computer Hub/Spoke topology with
  1-click `brpair_...` pairing codes, live local AI harness scanning, subscription
  presets, and Sidecar HUD preferences.
- Add single-account multi-computer sync hub (`/api/machines`, `/api/sync/push`,
  `/api/spend/stream`, and automatic background spoke-to-hub sync) with per-machine
  dashboard filtering.
- Add Tauri v2 native desktop shell (`src-tauri/`) with system tray controls,
  background process supervision, and frameless Always-on-Top Sidecar HUD (`/hud`).
- Redesign the dashboard so overview, dialogs, and the tool page share one
  layout, and replace the visible hour grid with the price of a million tokens
  by model.
- Read Antigravity's current language-server token from the running process when
  the desktop log no longer records it, so the quota call is not sent with a
  token from an older startup.
- Keep scanning a local source when one directory sits on Windows' 259-character
  path limit. Cursor local was failing the whole ingest on an empty agent folder.
- Price Claude Opus 5.5, Claude Sonnet 5.5, and GPT-6.1 Sol from their published
  October 2026 cards. The Haiku 4.5 snapshot id and OpenCode GLM 5.3 resolve to
  cards already on file. Cursor Grok Bot stays unpriced: neither Cursor nor xAI
  publishes a token rate for that usage row.
- Price Claude Haiku 5.5 from the published October 7, 2026 card. Prompts over
  100,000 tokens, counting cache writes, use the 5x rates.
- Project a run-dry pace on each capacity lane from the last hour of quota
  samples, using the last 24 hours when that hour is flat. Sort "what runs
  out first" by that time. Alert once per quota window when usage crosses the
  threshold and the pace runs dry before reset, through an in-app banner and
  one browser notification. Quiet hours, a 97% escalation, and per-subscription
  thresholds are configurable. Phone push is not included.

## [0.3.0-beta.6] - 2026-09-20

- Add dated published-rate aliases for current Cursor, OpenCode, ZCode, xAI and
  OpenAI model identifiers. Preserve explicit gaps where a provider uses
  time-of-day pricing that the current card format cannot represent faithfully.

## [0.3.0-beta.5] - 2026-09-10

- Add in-app Action Center v1 for proven quota thresholds, monitored-source
  failures and missing applicable model pricing. Persist acknowledgment, elapsed
  snooze, stable episodes, replay watermarks, compact preferences and bounded history.
- Show evaluator lag, ineligible evidence and distinct closure outcomes. Reuse
  existing diagnostics/actions; no external notifications, provider permission
  changes, price edits or automatic fixes. This feature candidate is not deployed.
- Share pure source-reason redaction between ingestion compatibility and the
  Plans & Value loader/report projections, preserving their distinct status and
  wording policies. Remove temporary period-helper fallbacks now that the helper
  ships in the required package; clarify the full suite's test boundaries.

## [0.3.0-beta.4] - 2026-09-09

- Scope collection evidence to relevant sources, preserve prior-success dates
  alongside failed attempts, and distinguish current freshness from historical
  capture. Explain safe source reasons and structured record exclusions.
- Fix row-level connection-help focus restoration, including hidden or replaced
  openers and parent-dialog reopen races, without discarding plan drafts.

- Add Plans & Value beside subscription management: calendar-prorated configured
  cost, recorded API-equivalent usage, qualified reference multiples, shared-tool
  grouping, unassigned usage, and separate pricing and collection evidence.
- Explain active intervals, cost formulas, missing prices and attribution limits;
  discard stale period responses and refresh comparisons after plan changes.
- Bundle optional dialogs together to retain the existing total asset budgets.
  Tool association is an assumption, not provider-account identity; actual charges
  are never added to reference value. This is a beta prerelease.

## [0.3.0-beta.3] - 2026-09-08

- Keep model-specific Codex quota pools separate from the main weekly capacity
  card; accept genuine zero/downward corrections without guessing legacy IDs.
- Preserve Codex source observation freshness independently of polling, hide
  expired/unverified quota values, and honor configured scope and managed
  usage-only/disabled bindings without changing measured usage history.

## [0.3.0-beta.2] - 2026-09-08

- Treat absent automatic harness defaults as not detected, while missing
  configured locations and real access/schema errors remain visible failures.
- Preserve OpenCode child-result counters, unpriced models and partial status
  across cumulative and mixed-format collection; restore optional ZCode project labels.
- Restore incremental Grok append reads and per-projection Traycer caching;
  correct duplicate-removal accounting and retain contradictory Codex totals
  as incomplete evidence rather than discarding them.

- Correct Codex request/counter identity transitions across files and replay;
  retain explicit-request equivalence and existing historical aliases.
- Persist OpenCode message start evidence for reverse cumulative reconciliation;
  defer ambiguous older checkpoints without advancing their progress.
- Merge Claude partial usage by field revision across files and persisted state,
  preserving omitted one-hour writes and exposing conflicting evidence.
- Conserve ZCode transcript totals; contradictory or missing component splits
  retain a trustworthy reported total as unclassified usage.

- Repair OpenCode v1/v2/legacy message selection, scoped cumulative remainder
  handling and unsupported-schema reporting without changing source event IDs.
- Support evidenced Codex CLI/Desktop roots and counter forms, Claude message
  revisions, Grok process/session metadata and native totals, and ZCode metadata
  alternatives. Preserve old IDs through exact alias records where provable.
- Add manual populated Antigravity cache and selected Cursor JSON export input;
  neither starts cache producers nor borrows their credentials.
- Bound admin reporting pagination, retain closed-hour/day reporting windows,
  revisit seven days for delayed reports, and honor longer quota Retry-After.
- Add an optional, explicitly enabled Claude status-line snapshot bridge using
  provider percentages only. Managed local connections remain usage-only.
- Retain third-party MIT notices and document ambiguous identity/coverage limits
  and the separately authorized release checks still required.

## [0.3.0-beta.1] - 2026-09-08

- Add an optional Connect harness wizard with bounded local discovery, manual
  verification, revisioned bindings, per-source retries and connection lifecycle.
- Resolve managed locations and credentials on collection cycles; preserve
  measured history when disabled and keep current-binding health separate.
- Add explicit documented provider API setup using Windows Credential Manager,
  with protected requests and no automatic native-credential borrowing.
- Redesign subscription management as a list and step wizard; add navbar and
  panel entry points and a read-only harness/integration status dialog.

## [0.2.0-beta.3] - 2026-09-07

- Fix summary crashes when a heatmap event has unavailable pricing. Unknown
  values are excluded from dollar totals; known values, including zero, remain.

## [0.2.0-beta.2] - 2026-09-07

- Separate usage value, configured plan accrual, and provider-reported charges.
- Preserve UTC ordering through schema 11 and improve malformed-record isolation.
- Require explicit consent for native credential usage and serve persisted limits on GET.
- Correct heatmap units, partial-value labels, and keyboard interactions.
- See [release notes and upgrade guidance](https://github.com/kamol-nazarov/myBurnRate/releases/tag/v0.2.0-beta.2).

## [0.2.0-beta.1] - 2026-09-06

- Added effective-dated browser subscription management, historical correction previews,
  edit conflicts, idempotent retries and backup-gated schema 10 migration.
- Added optional onboarding and persisted actionable source diagnostics.
- Required browser/race execution, isolated wheel smoke and deterministic LF assets.
- Preserved request ownership, provider isolation and read-only doctor.

See [complete release notes](https://github.com/kamol-nazarov/myBurnRate/releases/tag/v0.2.0).

## [0.1.2-beta.1] - 2026-09-06

- Fix stuck refresh state and overlapping detail/diagnostics polling.
- Guard request success, failure, cancellation, cleanup, and delayed scroll restoration.
- Keep selected-range validity independent of loading; recover through Retry.
- Preserve current navigation and range on Back/Home, with matching-cache reuse.
- Keep health requests independent of summary rendering and retain startup prefetch.
- Add deterministic browser regressions and helper-asset integrity checks.

See [hotfix patch notes](https://github.com/kamol-nazarov/myBurnRate/releases/tag/v0.1.2).

## [0.1.1-beta.1] - 2026-09-06

### Fixed

- Reject stale or mismatched time-range snapshots and show a loading chart until the selected range arrives.
- Render summaries without waiting for diagnostics; reuse startup prefetch and prevent overlapping automatic summary refreshes.
- Reuse historical event pricing with bounded caches that invalidate on event or pricing changes.
- Add the official GPT-6 Astra Standard API rate card and display name, including the long-context threshold.

This patch retains the public beta designation and does not change provider routing or database schema.

## [0.1.0-beta.1] - 2026-09-04

Initial public beta of BURNRATE: a local-first Windows dashboard for AI
coding-agent token usage, cache efficiency, subscription capacity, and
published-rate cost equivalents. BURNRATE reads harness-local files and
optional read-only provider APIs. It does not sit on the inference path, does
not require a BURNRATE account, and does not ship Grafana.

### Added

- Installable `burnrate` CLI on CPython 3.12 with `init`, `doctor`, `serve`,
  `subscription add`, and `subscription list`.
- FastAPI + SQLite dashboard bound to `127.0.0.1:17331` by default.
- Empty subscription list on a fresh database. Users add their own plan
  amounts; proration is not provider billing.
- Local, read-only adapters for Codex, Claude Code, OpenCode, and ZCode
  files/SQLite stores. Prompts and responses are not retained.
- Optional, opt-in provider admin and quota readers. Missing credentials skip
  with a named reason and never render as `$0`.
- Experimental adapters for undocumented interfaces, isolated so one failure
  cannot zero out other providers: Cursor usage service, Anthropic OAuth
  usage, Antigravity localhost RPC, Traycer readers, and Grok Build log
  scrape.
- Effective-dated `pricing/*.yaml` cards with `exact`, `derived`, unpriced,
  incomplete, and unavailable kept distinct.
- System/UI font stack. Google Fonts are not bundled and are not loaded from a
  CDN.
- Windows helpers that start, stop, status, install, and uninstall the
  dashboard only. Uninstall does not delete the user database unless
  `-PurgeData` is passed.
- Community files: `LICENSE` (Apache-2.0), `NOTICE`, `SECURITY.md`,
  `CONTRIBUTING.md`, and `CODE_OF_CONDUCT.md`.

### Security

- Default listener is localhost only.
- Credentials are not logged, not returned by the API, and not copied into
  SQLite.
- Claude OAuth credential-file refresh is off unless an explicit opt-in
  environment variable is set.
- Report vulnerabilities privately; see `SECURITY.md`. Do not file public
  issues with secrets.

### Notes

- This is an unreleased public beta. Experimental provider interfaces may
  change without a major version bump.
- Grafana, Prometheus, and the OpenTelemetry Collector are not part of
  BURNRATE and are not distributed with this beta.
- Licensed under Apache-2.0.
