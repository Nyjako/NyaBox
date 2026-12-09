#!/usr/bin/env bash
# Tag and push a release. Pushing a "vX.Y.Z" tag is the only manual step: the "Build ISO" GitHub
# Action then builds the ISO and publishes/updates a matching GitHub release with it attached -
# there is nothing left to create by hand once the tag is pushed.
#
#   scripts/release.sh             propose the next version (patch bump), confirm, tag + push, watch the build
#   scripts/release.sh v0.1.0      use this version instead of the proposed one
#   scripts/release.sh --no-watch  tag + push and exit immediately, don't wait for the build
#
# Needs: gh (GitHub CLI), logged in (gh auth status) and a clean working tree.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."

WATCH=1
args=()
for a in "$@"; do
    if [[ $a == --no-watch ]]; then WATCH=0; else args+=("$a"); fi
done
set -- "${args[@]:-}"

command -v gh >/dev/null || { echo "install the GitHub CLI first: https://cli.github.com/"; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "not logged in - run: gh auth login"; exit 1; }
[[ -z $(git status --porcelain) ]] || { echo "working tree isn't clean - commit or stash first"; exit 1; }

echo ">> fetching tags"
git fetch --tags --quiet origin

last=$(git tag --list 'v*' --sort=-v:refname | head -n1)
if [[ -n $last ]]; then
    IFS=. read -r major minor patch <<<"${last#v}"
    proposed="v$major.$minor.$((patch + 1))"
    echo "latest release: $last"
else
    proposed="v0.0.1"
    echo "no releases yet"
fi

version=${1:-}
if [[ -z $version ]]; then
    read -rp "Version to release [$proposed]: " version
    version=${version:-$proposed}
fi
[[ $version =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "version must look like v1.2.3"; exit 1; }
git rev-parse "$version" >/dev/null 2>&1 && { echo "$version already exists"; exit 1; }

branch=$(git rev-parse --abbrev-ref HEAD)
if [[ $branch != master ]]; then
    read -rp "You're on '$branch', not master - tag it anyway? [y/N] " ok
    [[ ${ok,,} == y* ]] || exit 1
fi

commit=$(git rev-parse --short HEAD)
read -rp "Tag $version at $commit on $branch and push it? [y/N] " ok
[[ ${ok,,} == y* ]] || exit 1

echo ">> tagging"
git tag -a "$version" -m "NyaBox $version"
git push origin "$version"

repo=$(gh repo view --json nameWithOwner -q .nameWithOwner)
echo ">> pushed $version - https://github.com/$repo/actions"

if [[ $WATCH == 0 ]]; then
    echo "not watching (--no-watch). The release will appear once the Build ISO workflow finishes:"
    echo "  https://github.com/$repo/releases/tag/$version"
    exit 0
fi

echo ">> waiting for the Build ISO run to start"
run_id=""
for _ in $(seq 1 30); do
    run_id=$(gh run list --workflow=build-iso.yml --limit 5 --json databaseId,headBranch \
             --jq ".[] | select(.headBranch==\"$version\") | .databaseId" | head -n1)
    [[ -n $run_id ]] && break
    sleep 2
done
if [[ -z $run_id ]]; then
    echo "run didn't show up after a minute - check the Actions tab yourself:"
    echo "  https://github.com/$repo/actions"
    exit 1
fi

gh run watch "$run_id" --exit-status
echo ">> release: https://github.com/$repo/releases/tag/$version"
