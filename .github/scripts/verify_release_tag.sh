#!/usr/bin/env bash
# Refuse a release tag unless a trusted key signed it. Used by release.yml and hub-image.yml.
#
#   verify_release_tag.sh TAG EXPECTED_COMMIT
#
# The trusted keys are read from the default branch (prod), never from the tagged commit, so a tag
# cannot bring its own key. The tagged commit must also be on prod: releases are tagged on the merge
# of a reviewed release pull request. Run from a checkout whose origin is this repository.
set -euo pipefail

TAG=${1:?tag}
EXPECTED=${2:?commit}
SIGNERS_PATH=${RELEASE_ALLOWED_SIGNERS_PATH:-.github/release-allowed-signers}
DEFAULT_BRANCH=${RELEASE_DEFAULT_BRANCH:-prod}

git fetch --quiet --no-tags --force origin \
    "refs/tags/$TAG:refs/tags/$TAG" \
    "refs/heads/$DEFAULT_BRANCH:refs/remotes/origin/$DEFAULT_BRANCH"

if [ "$(git cat-file -t "refs/tags/$TAG")" != tag ]; then
    echo "$TAG is not an annotated tag." >&2
    exit 1
fi
COMMIT=$(git rev-parse --verify "refs/tags/$TAG^{commit}")
if [ "$COMMIT" != "$EXPECTED" ]; then
    echo "$TAG points at $COMMIT, not at $EXPECTED." >&2
    exit 1
fi
if ! git merge-base --is-ancestor "$COMMIT" "refs/remotes/origin/$DEFAULT_BRANCH"; then
    echo "$TAG points at a commit that is not on $DEFAULT_BRANCH." >&2
    exit 1
fi

SIGNERS=$(mktemp)
trap 'rm -f "$SIGNERS"' EXIT
git show "refs/remotes/origin/$DEFAULT_BRANCH:$SIGNERS_PATH" > "$SIGNERS"
if ! git -c gpg.ssh.allowedSignersFile="$SIGNERS" -c gpg.minTrustLevel=fully verify-tag "refs/tags/$TAG"; then
    echo "$TAG is not signed by a key listed in $SIGNERS_PATH on $DEFAULT_BRANCH." >&2
    exit 1
fi
echo "$TAG is signed by a trusted key and points at $COMMIT on $DEFAULT_BRANCH."
