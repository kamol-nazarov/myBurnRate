# Releasing

Releases are built only on GitHub Actions
([release workflow](../.github/workflows/release.yml)), never on a
maintainer's computer, so every download traces back to a tagged commit.

## Branches

- **`prod`** is the default branch. It always contains the latest published
  release, and may also carry documentation-only commits that change no
  shipped code, so the repository's front page, the README and the links in
  release notes describe what people actually download.
- **`release/<version>`** collects the work for one release, for example
  `release/0.5.8`. Cut it from `prod`; feature and fix branches merge into it,
  and the release is tagged from it. There is no long-lived `main` branch.
- `prod` only moves forward: to a published release tag (step 9 below), or to a
  documentation or metadata commit that changes no shipped code. A release
  branch merges into `prod` only once its release is ready.

## Two commands

Everything that can be checked before the owner decides runs ahead of time. The owner's decision is
then one instruction.

1. **Prepare.** Do steps 1–3 below on a branch named `release-prep/<version>`, then run:

   ```powershell
   pwsh scripts/deploy-prod.ps1 -Version <version> -PrepareCandidate
   ```

   This runs the local security, packaging and secret-scan gates. It builds the hub image
   candidate from `release/<version>`, pins it in `deploy/hub/compose.yaml`, dates the changelog,
   and opens the release pull request to `prod`. It waits until every required check has passed
   and the pull request can merge. It verifies the image's build attestation and pulls the image
   onto the hub host. Nothing that runs changes. It ends with `ready`.
2. **Deploy.** The owner's instruction:

   ```powershell
   pwsh scripts/deploy-prod.ps1 -Version <version> -Deploy
   ```

   `scripts/release_deploy.py` then does the following, timing every wait from the moment it
   starts:

   1. **Refuses before anything changes** unless all of these hold:
      - the pull request is open, not a draft, up to date, and every check has passed;
      - the pinned image is attested by this repository's hub image workflow;
      - the hub answers;
      - this computer can sign a tag with a key listed in `.github/release-allowed-signers` on
        `prod` (checked with a throwaway tag that is never pushed).
   2. **Merges** the pull request and checks that the merge commit's tree is the reviewed one.
   3. **Signs** `v<version>` on the merge commit, verifies the signature against the trusted keys,
      and pushes it.
   4. **Runs three things in parallel:**
      - the desktop release build, approving its protected `release` environment only for runs on
        that exact commit;
      - the hub image promotion;
      - the hub rollout (see [hub container](hub-container.md)), which verifies the signed tag on
        the host, switches the hub to the pinned digest, and rolls back by itself when the hub is
        not healthy.
   5. **Publishes** the release as Latest only when all three succeeded and the hub runs the
      digest and is healthy. Then it waits until the public update feed serves the new version.

   It prints one result: the public update link, the hub's running digest and health, and the
   elapsed seconds against a 300-second budget (`-BudgetSeconds` changes it). Exit codes: 0 done,
   2 refused before anything changed, 1 failed. With the hub image on disk and checks green ahead
   of time, the longest part is the desktop build, about three minutes.

| If this happens | What deploy does |
| --- | --- |
| `gh`, `git` or the registry fails briefly | retries with a pause; an image already on the hub is not pulled again |
| the ssh connection to the hub drops | the rollout carries on as its own systemd unit on the hub; deploy asks again with the same request id and gets that rollout's result |
| a desktop release job fails | re-runs the failed jobs once |
| GitHub already had the approval, or still shows the failed attempt after a re-run | treated as approved, or waited out, not counted as a failure |
| the hub is not healthy on the new image | the rollout puts the previous image back, and the pre-rollout database backup too if the new image raised the schema version; nothing is published |
| the desktop half fails after the hub moved | puts the hub's previous image back (refused, and the healthy hub left alone, if the release raised the schema version); nothing is published |
| the run is interrupted | run `-Deploy` again. A merged pull request, a pushed tag, a finished run and a hub already on the digest all count as done; the hub still remembers the image it replaced. A tag signed locally but never pushed is signed again. |

The deploy also refuses a release pull request that changes the release machinery:
`.github/`, `deploy/hub/rollout.sh`, `scripts/release_deploy.py` or `scripts/deploy-prod.ps1`.
Those land through their own reviewed pull request first. It also refuses a pinned hub image built
from a commit the release has since changed beyond the pin, the changelog or `docs/`; `prepare`
builds a new candidate in that case. The merge names the exact commit whose checks passed.

### The release signing key

Version tags are signed with an SSH release key. Every workflow that builds or promotes from a tag
runs `.github/scripts/verify_release_tag.sh` first. Nothing is built unless the tag:

- is annotated;
- points at the commit the workflow runs;
- is on `prod`;
- is signed by a key listed in `.github/release-allowed-signers` as it was on `prod` *before* the
  release merged (the tagged commit's first parent).

So neither a tag nor the release it is on can add the key it is signed with. The deploy checks its
own tag the same way before pushing it. The hub checks the signature again against its own copy of
the list (`/etc/burnrate/release-allowed-signers`) before it switches.

To set the key up on the computer that deploys (repository-local, so other repositories are not
affected), point `user.signingkey` at the private key. A key with a passphrase needs an ssh-agent
that already holds it, because the deploy signs without asking.

```sh
git config gpg.format ssh
git config user.signingkey ~/.ssh/<release key>
```

To add or rotate a key, change `.github/release-allowed-signers` in its own reviewed pull request to
`prod`, and add it to the hub's copy. A key added that way signs releases from the next one on.

## Steps

The manual steps, which the two commands above automate from step 4 onwards.

1. If dependencies changed, refresh `uv.lock` and the three hash-locked
   exports (`requirements-build.txt`, `requirements-dev.txt`,
   `requirements-ci.txt`) with `uv lock` and `uv export --locked` (see
   [contributing](../CONTRIBUTING.md#dependency-locks)). CI refuses a stale
   lock.
2. Bump the version in these files:
   - `pyproject.toml` (PEP 440, for example `0.4.0b2`);
   - `spend_app/__init__.py`;
   - the current-release line and release-notes link in the README.
3. Write `docs/releases/RELEASE-<version>.md` (it becomes the release notes),
   remove superseded `docs/releases/RELEASE-*.md` files from prior releases
   (full history lives in `CHANGELOG.md` and GitHub Releases), and move the
   changelog's `[Unreleased]` entries under `## [<version>] - Unreleased`.
4. Commit on `release/<version>` and push it. CI runs on its pull request
   to `prod` in step 6; to see a result earlier, run the **CI** workflow by
   hand from the Actions tab on the release branch. Keep
   `deploy/hub/compose.yaml` on its tag-only `:<version>` pin while
   `CHANGELOG.md` still says `- Unreleased`, then manually dispatch
   [`.github/workflows/hub-image.yml`](../.github/workflows/hub-image.yml)
   from `release/<version>` with `version=<version>`. The workflow validates
   `spend_app.__version__`, publishes `ghcr.io/kamol-nazarov/myburnrate-hub:<version>-rc.<run_number>`,
   and prints its digest.
5. Pin `deploy/hub/compose.yaml` (`publish-check` and `hub`) to the published
   candidate `<version>-rc.<run_number>@sha256:<digest>` (for example
   `0.5.9-rc.<run_number>@sha256:<digest>`), then date `CHANGELOG.md`
   (`## [<version>] - YYYY-MM-DD`) and commit on `release/<version>`. The
   security tests allow a tag-only pin only while the changelog heading is
   still `- Unreleased`, and forbid dating the changelog without a digest pin.
6. Open a pull request from the release branch to prod and wait for the required checks.
   After merging, the owner signs the exact reviewed commit using their release signing key
   and publishes the signed version tag. Both tag workflows refuse a tag that is not signed by a
   key in `.github/release-allowed-signers` on prod. The release jobs require the protected
   release environment.
   On the tag push, [`.github/workflows/hub-image.yml`](../.github/workflows/hub-image.yml)
   verifies that the candidate image's digest matches the digest pinned in
   `deploy/hub/compose.yaml`, re-tags that identical digest as `:<version>` and
   `:latest`, verifies the re-tagged `:<version>` digest matches, and attests
   build provenance.
7. The release workflow:
   - checks that the tag matches the version in `spend_app/__init__.py`;
   - builds the native Windows app's installer
     (`myBurnRate_<version>_x64-setup.exe`), has SignPath sign it when
     configured (which needs an approver; see [code signing](code-signing.md)),
     then makes its update signature for those final bytes and checks that the
     `.sig` names exactly that file and verifies against the key pinned in the
     app;
   - signs and verifies the release wheel with the same updater key. The optional
     `wheel` entry in `native-latest.json` serves managed Python desktop installs;
   - writes `native-latest.json` and `SHA256SUMS` and attests the build
     provenance;
   - creates a **draft** release with the installer, wheel and sdist.
8. Check the draft and publish it as the latest release. Installed native apps
   find the update after launch or daily, or at once from **Settings → General →
   Check for updates**.
9. Verify the Hub promotion matches the pinned image digest. The Hub image
   is built from the reviewed release branch candidate and promoted by digest
   on the signed tag. The release workflow's Windows and Python assets are built
   from the tag commit. A hub that runs from the image moves to the new digest
   with `deploy/hub/rollout.sh` (see [hub container](hub-container.md)).

## Hub address in builds

Public release workflows set `BURNRATE_PUBLIC_BUILD=1`. Their desktop builds
contain no built-in hub address. Set `BURNRATE_HUB_URL` in the per-user settings
on each device that should connect to a particular hub.

Private builds may still set `BURNRATE_BUILTIN_HUB_URL` to a bare HTTPS origin.
The packaging helper rejects credentials, paths, query strings, and fragments.

## The update-signing key

In-app updates and `scripts/install-native.ps1` are verified with an Ed25519
minisign updater key. The private key and its password are secrets in the protected release environment
`TAURI_SIGNING_PRIVATE_KEY` and `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`. The
corresponding public key is pinned in `spend_app/native_update.py`
(`PUBLIC_KEY_B64`) and `scripts/minisign-verify.ps1` (`$MinisignPublicKey`).

Keep an offline backup of the private key: if it is lost, installed apps
cannot verify any later update, and people would have to reinstall.

Rotating the key requires updating `PUBLIC_KEY_B64` in
`spend_app/native_update.py` and `$MinisignPublicKey` in
`scripts/minisign-verify.ps1` together. The app reads `native-latest.json`
(`{version, notes, pub_date, platforms: {"windows-x86_64": {url, signature, sha256, size}}}`)
from the release marked Latest, and accepts an installer only when its signature, size, SHA-256,
file name and version all match (see [native app](native-app.md#install-and-update)). The
signature records the installer's file name, so the workflow signs the installer under its final
name and the file must not be renamed afterwards. The release's `publish` job needs the
`native-windows` job to succeed, so a release is never missing its native feed.

Verify a download with:

- `gh attestation verify <file> --repo kamol-nazarov/myBurnRate`; or
- `sha256sum -c SHA256SUMS`.
