#!/usr/bin/env bash
# Refuse a release tag unless a trusted key signed it. Used by release.yml and hub-image.yml.
#
#   verify_release_tag.sh TAG EXPECTED_COMMIT
#
# The tagged commit must be on the default branch (prod): releases are tagged on the merge of a
# reviewed release pull request. The trusted keys are read from that commit's first parent, which is
# prod as it was before the release merged. Neither the tag nor the release it is on can add the key
# it is signed with. Run from a checkout whose origin is this repository.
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

# A workflow checkout is shallow: bring in the tagged commit's parents.
if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
    git fetch --quiet --no-tags --depth=2 origin "$COMMIT"
fi
if ! PARENT=$(git rev-parse --verify --quiet "$COMMIT^1"); then
    echo "$TAG points at a commit with no parent to read the trusted keys from." >&2
    exit 1
fi

SIGNERS=$(mktemp)
trap 'rm -f "$SIGNERS"' EXIT
git show "$PARENT:$SIGNERS_PATH" > "$SIGNERS"
if ! git -c gpg.ssh.allowedSignersFile="$SIGNERS" -c gpg.minTrustLevel=fully verify-tag "refs/tags/$TAG"; then
    echo "$TAG is not signed by a key listed in $SIGNERS_PATH on $DEFAULT_BRANCH before this release." >&2
    exit 1
fi
echo "$TAG is signed by a trusted key and points at $COMMIT on $DEFAULT_BRANCH."
