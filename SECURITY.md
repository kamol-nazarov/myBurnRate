# Security Policy

myBurnRate reads AI coding tools' local telemetry, stores usage metadata in SQLite and serves a local API on `127.0.0.1`. That boundary is the product, so reports about it are taken seriously.

## Supported versions

| Version | Supported |
| --- | --- |
| `0.6.x` | Yes. Fixes ship in the next `0.6.x` release. |
| `0.5.x` and earlier | No. Upgrade. |

Pre-release tags and unreleased branches are best-effort. Every packaged release is built by the tagged release workflow; there are no private hotfix builds. Confirm your version in **Settings → General** or `burnrate --version` before reporting.

## Reporting a vulnerability

Use GitHub private reporting: <https://github.com/kamol-nazarov/myBurnRate/security/advisories/new>. It is the only intake channel; there is no security mailbox. Never put exploit details, credentials, tokens, session files, `.env` contents, database dumps, real telemetry or real prompts in a public issue, pull request or discussion.

Include: what the issue is and who it affects; reproduction steps that need no live credentials or other people's data; the affected version or asset; the security property broken (credential exposure, cross-machine leakage, signature bypass, file read, code execution); and whether a secret may be exposed (say what kind, **do not paste it**, and rotate it).

| Stage | Target |
| --- | --- |
| Acknowledgement | 3 business days |
| Initial assessment and severity | 10 business days |
| Fix or mitigation for confirmed high severity | next release, normally within 30 days |
| Coordinated disclosure | by agreement, normally within 90 days |

These are volunteer targets, not contractual deadlines. We publish a GitHub security advisory and credit you unless you prefer anonymity. There is no bug bounty. If the issue is already public, say so.

**Safe harbor.** Good-faith research is authorized if you test only your own installation, hub or a copy you control, avoid other people's data, avoid degrading service, stop once the issue is shown, and allow reasonable time to fix before publishing. We will not pursue legal action for it. This does not authorize testing third-party services, provider APIs, GitHub, or anyone else's computer.

## Scope

**In scope:**

- The loopback service and API (authentication, authorization, CSRF, DNS rebinding, path handling, injection).
- The native window: the WebView2/pywebview bridge, local file loading, settings persistence.
- Hub and spoke: machine tokens, account authentication, sync ingestion, per-machine isolation, upgrades.
- Credential handling: OS keychain storage, redaction in logs, API responses, `burnrate doctor` and copied diagnostics.
- Installer and updater: manifest parsing, URL/redirect allowlists, size, SHA-256, minisign and Authenticode checks, staging.
- The guarantee that prompts, responses, reasoning, diffs, tool payloads and code are neither stored nor transmitted.
- Vulnerable dependencies as shipped in a release artifact.

**Out of scope:**

- Provider outages, billing, rate limits, account suspension.
- Breakage when an undocumented provider format changes (file a normal bug; security only if it leaks data or crosses a boundary above).
- Deployments you exposed yourself (non-loopback bind, proxy, tunnel, Tailscale Funnel).
- Reports needing another person's credentials, session files or machine; local denial of service, physical access, a compromised account or malware already running as the user.
- Missing hardening headers, scanner output or version bumps with no demonstrated impact; social engineering; third-party infrastructure.

## Properties we rely on

These are invariants; a change that breaks one is a security bug.

- **Loopback by default.** The service binds `127.0.0.1:17331`. On a desktop, API requests need the local installation credential (except minimal hub discovery; `/healthz` stays open for supervision). A hub (`BURNRATE_CENTRAL_SERVER=1`) requires authentication for protected routes. Its first owner is created with `BURNRATE_SETUP_TOKEN`, a recovery bearer, or locally with `burnrate hub create-owner`. Hub ingress must be an HTTP reverse proxy that carries the client address; a raw TCP forward makes every client look like loopback.
- **Read-only harness access.** Local adapters and schema inspection open SQLite with `mode=ro` and `PRAGMA query_only=ON`; JSONL and logs are opened for reading. Claude discovery reads account IDs, plan tiers and cached usage from `.claude.json`, never sign-in tokens. Codex and OpenCode discovery read `auth.json` / `opencode.db` metadata (OpenCode key fingerprints are install-keyed HMAC-SHA256, never in API JSON). The Traycer CLI is invoked for quota metadata unless `BURNRATE_ENABLE_TRAYCER_CLI=0`.
- **Conversation handling.** Usage is extracted without retaining prompts, responses, reasoning, diffs, attachments, code or tool arguments/results. Local rows may carry redacted titles and short summaries from the source tool (fixed labels when `BURNRATE_HIDE_LOCAL_TITLES=1`) and expire after 24 hours when not live. Synced activity always carries a fixed tool label.
- **Credentials stay out of SQLite and API responses.** Keys added in BURNRATE use Windows Credential Manager, macOS Keychain or Secret Service. Keys from a per-user `.env` are plaintext in that file. Recognized credential formats are scrubbed from ingest errors.
- **Explicit principals.** The desktop installation key authorizes local API access. The hub separates owner sessions, paired machine credentials and unauthenticated callers; protected routes need a principal with the matching permission.
- **Machine tokens are read-isolated and expire.** They push only as themselves and read only their own usage projection and registry entry, never hub aggregates, plans, accounts or settings. They expire after **90 days**, are stored as SHA-256 hashes, and refresh once (the old token is invalidated). Expired, revoked or unknown credentials get 401; scope violations get 403. Revoking a computer invalidates its token and device-bound owner sessions; a new password sign-in re-enrolls it.
- **Owner sessions expire.** Sessions last **30 days**, rotate within a **90-day** limit from password sign-in (or issuance for recovery sessions), and are stored as hashes with device binding, timestamps and revocation. Repeated failed passwords throttle the account and caller address together. `/api/account/*` and `/api/auth/*` handle sign-in, session listing/revocation, logout and rotation. A spoke's loopback API needs its local key or an issued session; hub owner sessions are managed through the desktop bridge.
- **Break-glass token.** `BURNRATE_ACCESS_TOKEN` is for recovery and explicit automation only. By default it works only on `/api/auth/bootstrap`, `/api/auth/rotate` and first-owner registration; `BURNRATE_ALLOW_ADMIN_BEARER=1` enables legacy bearer automation. Rotation stores a new hash in SQLite, returns the value once, and the old environment value cannot regain access. Rotate on the hub, never through a connected computer.
- **Admin audit.** `admin_audit` records actor, action, target, outcome, UTC time and (for HTTP events) source address; SQLite triggers reject UPDATE/DELETE. It never holds tokens, hashes, passwords, request bodies or conversation content. It is a local append-only record, not a tamper-proof ledger against a database administrator; archive it periodically on long-lived hubs.
- **Owner view on spokes.** The owner signs in on each spoke; the OS credential store holds the owner session and machine token for the issuing hub, and the hub stores hashes. On sign-out, expiry or rejection the spoke shows only its own recorded usage plus a sign-in notice; a rejection purges the credential's cache, and offline fallback stops at a recorded session expiry. BURNRATE applies owner-only ACLs/modes to its data root (`spend.db`, `.burnrate-auth/`, `backups/`, `logs/`, `run/`, `updates/`, `snapshots/`); protect the spoke's OS account. A stolen active machine token can refresh itself until revoked, so revoke the computer after exposure.
- **Allowlisted egress.** Provider meters use HTTPS, destination allowlists, timeouts and `trust_env=False`. The default-on Z.AI, OpenCode Go and Muse meters reuse those tools' sign-ins and can be disabled in Sources. Hosts and credentials are in the [privacy disclosure](docs/privacy.md).
- **Verified updates and launch.** Updates check URL, byte size, SHA-256, minisign signature and version; Windows installers also check the publisher when the running app is signed; failed downloads are deleted. `/api/hud/native` starts only the installed `BURNRATE.exe` after Authenticode validation and a certificate thumbprint match against `BURNRATE_NATIVE_BUILD_THUMBPRINTS` / `BURNRATE_NATIVE_THUMBPRINTS`. With no pins, `untrusted` and `unsigned` dev builds can launch unless `BURNRATE_REQUIRE_SIGNED_NATIVE=1`; `foreign`, tampered and unknown results are always refused.
- **Release provenance.** Desktop assets are built from the release tag. The Compose hub image is built from the release branch and promoted by digest in the signed release; Compose operators verify the digest's attestation and the release tag, and source-based operators also verify the exact commit. The repository owner must configure the release environment, rulesets and trusted signers first.
- **Optional Cloud mode (`BURNRATE_CLOUD_SERVER=1`, `deploy/cloud/`).** Authentication uses a central WAL SQLite `auth.db` (append-only `cloud_audit`); each account gets an isolated `users/<user_id>/spend.db`, provisioned only after 6-digit email OTP. Owner sessions (`br_cs_*`) and machine tokens (`br_cm_*`) follow the hub's hashing, expiry and read-isolation rules. Devices paired by 8-character code get device-bound sessions that cannot change password or email, delete the account, revoke another computer or delete its synced data (a device can disconnect itself). Deleting a revoked computer's data requires `confirm` set to its id; `keep_backup=true` saves a copy first.
- **Continuous checks.** CI runs the hermetic suite on Windows, macOS and Linux, Python and npm dependency audits, and a secret scan on every push.

## If a secret is exposed

1. Rotate it with the provider immediately; treat any key pasted into an issue, log or commit as compromised.
2. Do not open a public issue to ask whether it matters.
3. Report it privately (above): the kind of secret, the version and where it appeared, never the value.
4. If it is in repository history, maintainers coordinate cleanup and advisory publication.
