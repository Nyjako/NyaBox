#!/usr/bin/env bash
# deploy.sh ROOT [--with-src]
#
# Installs the files from system/ into ROOT. One script for every way the code gets onto a machine:
#   build.sh            -> deploy.sh <iso airootfs> --with-src
#   nyabox-install -> deploy.sh /install-target --with-src
#   nyabox self-update / scripts/vm-sync.sh -> deploy.sh /
#
# Never touches your configuration (/etc/nyabox) or data (/srv).
set -euo pipefail
REPO=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
ROOT=${1:?usage: deploy.sh ROOT [--with-src]}
ROOT=${ROOT%/}
WITH_SRC=0; [[ ${2:-} == --with-src ]] && WITH_SRC=1
S=$REPO/system

# CLI + libraries
install -d "$ROOT/usr/local/bin" "$ROOT/usr/local/lib" "$ROOT/usr/local/share/nyabox"
install -m 755 "$S"/bin/* "$ROOT/usr/local/bin/"
rm -rf "$ROOT/usr/local/lib/nyabox"
cp -r "$S/lib/nyabox" "$ROOT/usr/local/lib/nyabox"
find "$ROOT/usr/local/lib/nyabox" -type d -exec chmod 755 {} + -o -type f -exec chmod 644 {} +
chmod 755 "$ROOT/usr/local/lib/nyabox/usb-automount"
install -m 644 "$S"/share/nyabox/* "$ROOT/usr/local/share/nyabox/"

# /etc: systemd units, docker daemon config, udev rules, console banner
(cd "$S/etc" && find . -type f) | while read -r f; do
    install -D -m 644 "$S/etc/$f" "$ROOT/etc/${f#./}"
done

# Console login screen, generated from the banner. agetty reads \-escapes: backslashes are doubled,
# \e{color} sets colors, \4 is the machine's IPv4 address.
install -d "$ROOT/etc/issue.d"
{
    # The console only understands agetty's 16 named colors (see issue(5)), not the 256-color
    # gradient `nya banner`/the dashboard use over SSH - this is the closest approximation.
    colors=(lightmagenta lightmagenta magenta magenta magenta blue blue lightblue lightblue)
    i=0
    while IFS= read -r line; do
        printf '\\e{%s}%s\n' "${colors[i]:-lightblue}" "${line//\\/\\\\}"
        i=$((i + 1))
    done < "$S/share/nyabox/banner.txt"
    printf '\\e{reset}\n'
    printf '  Dashboard: http://\\4/    Jellyfin: http://\\4:8096/    qBittorrent: http://\\4:8080/\n'
    printf '  Log in, then: nya help\n\n'
} > "$ROOT/etc/issue.d/50-nyabox.issue"
chmod 644 "$ROOT/etc/issue.d/50-nyabox.issue"

# The container stack + dashboard source
install -d "$ROOT/opt/nyabox"
install -m 644 "$S/opt/nyabox/compose.yaml" "$ROOT/opt/nyabox/compose.yaml"
rm -rf "$ROOT/opt/nyabox/mediactl"
cp -r "$S/opt/nyabox/mediactl" "$ROOT/opt/nyabox/mediactl"
find "$ROOT/opt/nyabox/mediactl" -name __pycache__ -prune -exec rm -rf {} +

# A copy of this repo (with git history) so the server can `nyabox self-update`.
if [[ $WITH_SRC == 1 ]]; then
    rm -rf "$ROOT/opt/nyabox/src"
    install -d "$ROOT/opt/nyabox/src"
    # --no-same-owner: without it, root's tar restores the *source* checkout's recorded uid/gid
    # (whatever incidental user owns $REPO - e.g. a CI runner's unprivileged UID) onto the copy
    # instead of leaving it owned by whoever's actually running this script. That then makes the
    # copy's owner disagree with id -u, which git treats as "dubious ownership" and refuses to
    # touch at all (as of git's CVE-2022-24765 fix) - the git config two lines down would fail
    # with "fatal: not in a git directory" otherwise, not a clearer ownership-specific message.
    tar -C "$REPO" --exclude=./out --exclude=./.vm --exclude=./site --exclude='__pycache__' \
        --exclude='.pytest_cache' -cf - . | tar -C "$ROOT/opt/nyabox/src" --no-same-owner -xf -
    # mkarchiso resets the executable bit on every file not explicitly listed in build.sh's
    # file_permissions (which only covers the *deployed* copies, not this whole source tree) -
    # without this, `git pull`/self-update refuses to fast-forward past any commit that touches
    # a script whose mode it tracks as 755, since the mode-only diff looks like a local edit.
    git -C "$ROOT/opt/nyabox/src" config core.fileMode false
fi

echo "deployed to ${ROOT:-/}"
