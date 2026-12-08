#!/usr/bin/env bash
# deploy.sh ROOT [--with-src]
#
# Installs the files from system/ into ROOT. One script for every way the code gets onto a machine:
#   build.sh            -> deploy.sh <iso airootfs> --with-src
#   mediaserver-install -> deploy.sh /install-target --with-src
#   mediaserver self-update / scripts/vm-sync.sh -> deploy.sh /
#
# Never touches your configuration (/etc/mediaserver) or data (/srv).
set -euo pipefail
REPO=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
ROOT=${1:?usage: deploy.sh ROOT [--with-src]}
ROOT=${ROOT%/}
WITH_SRC=0; [[ ${2:-} == --with-src ]] && WITH_SRC=1
S=$REPO/system

# CLI + libraries
install -d "$ROOT/usr/local/bin" "$ROOT/usr/local/lib" "$ROOT/usr/local/share/mediaserver"
install -m 755 "$S"/bin/* "$ROOT/usr/local/bin/"
rm -rf "$ROOT/usr/local/lib/mediaserver"
cp -r "$S/lib/mediaserver" "$ROOT/usr/local/lib/mediaserver"
find "$ROOT/usr/local/lib/mediaserver" -type d -exec chmod 755 {} + -o -type f -exec chmod 644 {} +
chmod 755 "$ROOT/usr/local/lib/mediaserver/usb-automount"
install -m 644 "$S"/share/mediaserver/* "$ROOT/usr/local/share/mediaserver/"

# /etc: systemd units, docker daemon config, udev rules, console banner
(cd "$S/etc" && find . -type f) | while read -r f; do
    install -D -m 644 "$S/etc/$f" "$ROOT/etc/${f#./}"
done

# The container stack + dashboard source
install -d "$ROOT/opt/mediaserver"
install -m 644 "$S/opt/mediaserver/compose.yaml" "$ROOT/opt/mediaserver/compose.yaml"
rm -rf "$ROOT/opt/mediaserver/mediactl"
cp -r "$S/opt/mediaserver/mediactl" "$ROOT/opt/mediaserver/mediactl"
find "$ROOT/opt/mediaserver/mediactl" -name __pycache__ -prune -exec rm -rf {} +

# A copy of this repo (with git history) so the server can `mediaserver self-update`.
if [[ $WITH_SRC == 1 ]]; then
    rm -rf "$ROOT/opt/mediaserver/src"
    install -d "$ROOT/opt/mediaserver/src"
    tar -C "$REPO" --exclude=./out --exclude=./.vm --exclude=./site --exclude='__pycache__' \
        --exclude='.pytest_cache' -cf - . | tar -C "$ROOT/opt/mediaserver/src" -xf -
fi

echo "deployed to ${ROOT:-/}"
