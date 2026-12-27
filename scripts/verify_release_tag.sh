#!/bin/bash
# Only a new release dispatched from a branch may create a missing tag.
set -euo pipefail
tag="${1:?missing release tag}"
commit="${2:?missing build commit}"
ref="refs/tags/$tag"
if [ "$(git rev-parse HEAD)" != "$commit" ]; then
    echo "Publish checkout differs from the build commit $commit" >&2
    exit 1
fi
remote="$(git ls-remote --refs origin "$ref")"
if [ "${3:-}" = --allow-create ] && [ -z "$remote" ]; then
    # A concurrent tag creation may win. Never move an existing tag here.
    git push origin "$commit:$ref"
fi
git fetch --no-tags origin "$ref"
if [ "$(git rev-parse 'FETCH_HEAD^{commit}')" != "$commit" ]; then
    echo "Remote tag $tag does not match the build commit $commit" >&2
    exit 1
fi
