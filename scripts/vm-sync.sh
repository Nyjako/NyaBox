#!/usr/bin/env bash
# Push your working copy into a running VM (or the real server) and apply it - no ISO rebuild.
#
#   scripts/vm-sync.sh                     live VM (root, ISO built with --dev-key)
#   scripts/vm-sync.sh media@localhost     installed VM (your user, asks for the sudo password)
#   SSH_PORT=22 scripts/vm-sync.sh media@mediaserver.local     the real server
#
# What happens: rsync repo -> /opt/mediaserver/src, then deploy.sh / + `mediaserver apply`
# (which rebuilds the dashboard container if its code changed).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
TARGET=${1:-root@localhost}
SSH_PORT=${SSH_PORT:-${PORT_SSH:-2222}}
ssh_opts=(-p "$SSH_PORT" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR)
SUDO=""; [[ ${TARGET%%@*} != root ]] && SUDO="sudo"

command -v rsync >/dev/null || { echo "install rsync"; exit 1; }
echo ">> syncing to $TARGET:/opt/mediaserver/src"
# shellcheck disable=SC2029
ssh "${ssh_opts[@]}" "$TARGET" "$SUDO mkdir -p /opt/mediaserver/src && $SUDO chown \$(id -u) /opt/mediaserver/src"
rsync -az --delete -e "ssh ${ssh_opts[*]}" \
    --exclude=.git --exclude=out --exclude=.vm --exclude=site --exclude=__pycache__ --exclude=.pytest_cache \
    ./ "$TARGET:/opt/mediaserver/src/"
echo ">> deploying + applying"
ssh -t "${ssh_opts[@]}" "$TARGET" \
    "$SUDO /opt/mediaserver/src/deploy.sh / && $SUDO systemctl daemon-reload && $SUDO udevadm control --reload && $SUDO mediaserver apply"
