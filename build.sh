#!/usr/bin/env bash
# Build the bootable ISO -> out/nyabox-YYYY.MM.DD-x86_64.iso
#
# Runs mkarchiso inside an official Arch Linux container, so it works the same on Manjaro,
# Ubuntu or anything else with Docker.
#
#   ./build.sh                       normal build
#   ./build.sh --dev-key [PUBKEY]    + your SSH key for root on the live system (VM testing, vm-sync)
#   sudo ./build.sh --native         build directly on an Arch host with archiso installed
#
# Optional ./site/ directory (git-ignored) is copied to /etc/nyabox on the ISO: put a
# preconfigured nyabox.conf and storage/*.conf (+ .cred) there - see site.example/.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

# shellcheck disable=SC2016  # $repo/$arch are pacman variables
ARCH_MIRROR=${ARCH_MIRROR:-'https://geo.mirror.pkgbuild.com/$repo/os/$arch'}
MODE=docker
while [[ $# -gt 0 ]]; do
    case $1 in
        --native) MODE=native; shift ;;
        --inside) MODE=inside; shift ;;
        --dev-key)
            key=${2:-}
            if [[ -z $key || $key == --* ]]; then
                # shellcheck disable=SC2012
                key=$(ls ~/.ssh/id_ed25519.pub ~/.ssh/id_ecdsa.pub ~/.ssh/id_rsa.pub 2>/dev/null | head -1 || true)
                [[ -n $key ]] || { echo "no ~/.ssh/id_*.pub found - create one with ssh-keygen"; exit 1; }
                shift
            else
                shift 2
            fi
            DEV_SSH_KEY=$(cat "$key"); export DEV_SSH_KEY
            echo "dev build: root SSH login with $key" ;;
        *) echo "unknown option $1"; exit 1 ;;
    esac
done

if [[ $MODE != inside ]]; then
    if [[ -t 1 ]]; then printf '\e[38;5;212m'; cat system/share/nyabox/banner.txt; printf '\e[0m\n'; else cat system/share/nyabox/banner-ascii.txt; fi
fi

if [[ $MODE == docker ]]; then
    command -v docker >/dev/null || { echo "Docker is required (or run: sudo ./build.sh --native on Arch)"; exit 1; }
    mkdir -p out
    exec docker run --rm --privileged \
        -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" -e ARCH_MIRROR="$ARCH_MIRROR" -e DEV_SSH_KEY="${DEV_SSH_KEY:-}" \
        -v "$PWD":/build -w /build \
        archlinux:latest /build/build.sh --inside
fi

if [[ $MODE == inside ]]; then
    echo "Server = ${ARCH_MIRROR}" > /etc/pacman.d/mirrorlist   # official mirrors whatever the host uses
    pacman -Syu --noconfirm --needed archiso git
    git config --global --add safe.directory /build
fi
[[ $EUID -eq 0 ]] || { echo "mkarchiso needs root"; exit 1; }

PROFILE=/tmp/nyabox-profile
WORK=/tmp/nyabox-work
AIR=$PROFILE/airootfs
rm -rf "$PROFILE" "$WORK"

# 1. Official releng profile from the installed archiso.
cp -r /usr/share/archiso/configs/releng "$PROFILE"

# 2. Our system files (same deploy script the server uses for self-update) + live-only extras.
./deploy.sh "$AIR" --with-src
cp -rT iso/airootfs "$AIR"

# 3. Optional site config and dev SSH key.
if [[ -d site ]]; then
    echo "including ./site/ as /etc/nyabox"
    install -d -m 700 "$AIR/etc/nyabox"
    cp -rT site "$AIR/etc/nyabox"
    chmod -R go-rwx "$AIR/etc/nyabox"
fi
if [[ -n ${DEV_SSH_KEY:-} ]]; then
    install -d -m 700 "$AIR/root/.ssh"
    printf '%s\n' "$DEV_SSH_KEY" > "$AIR/root/.ssh/authorized_keys"
    chmod 600 "$AIR/root/.ssh/authorized_keys"
fi

# 4. Enable units (links created here so the repo has no symlinks that zip/Windows could break).
sysd="$AIR/etc/systemd/system"
mkdir -p "$sysd/multi-user.target.wants" "$sysd/local-fs.target.wants"
# Globs for our own *.path/*.timer units instead of naming each one, so a new one doesn't need
# remembering here too.
for u in "$sysd/nyabox.service" "$sysd/nyabox-firewall.service" "$sysd"/nyabox-*.path "$sysd"/nyabox-*.timer; do
    [[ -e $u ]] || continue
    ln -sf "/etc/systemd/system/$(basename "$u")" "$sysd/multi-user.target.wants/$(basename "$u")"
done
for u in docker.service sshd.service; do
    ln -sf "/usr/lib/systemd/system/$u" "$sysd/multi-user.target.wants/$u"
done
ln -sf /etc/systemd/system/var-lib-docker.mount "$sysd/local-fs.target.wants/var-lib-docker.mount"

# 5. Packages: drop what this project never uses from the official releng list (see
# iso/packages.exclude for why each one), then add what it does.
grep -vxFf <(grep -vE '^\s*(#|$)' iso/packages.exclude) "$PROFILE/packages.x86_64" > "$PROFILE/packages.x86_64.tmp"
mv "$PROFILE/packages.x86_64.tmp" "$PROFILE/packages.x86_64"
grep -vE '^\s*(#|$)' iso/packages.extra >> "$PROFILE/packages.x86_64"
sort -u -o "$PROFILE/packages.x86_64" "$PROFILE/packages.x86_64"

# 6. ISO identity, file permissions, boot parameters.
sed -i \
    -e 's/^iso_name=.*/iso_name="nyabox"/' \
    -e 's/iso_label="ARCH_/iso_label="NYABOX_/' \
    -e 's/^iso_publisher=.*/iso_publisher="nyabox <local build>"/' \
    -e 's/^iso_application=.*/iso_application="Jellyfin media server live\/install medium"/' \
    "$PROFILE/profiledef.sh"
perms=(
    '["/usr/local/bin/nyabox"]="0:0:755"'
    '["/usr/local/bin/nya"]="0:0:755"'
    '["/usr/local/bin/nyabox-install"]="0:0:755"'
    '["/usr/local/lib/nyabox/usb-automount"]="0:0:755"'
    '["/opt/nyabox/src/deploy.sh"]="0:0:755"'
    '["/opt/nyabox/src/build.sh"]="0:0:755"'
    '["/etc/nyabox"]="0:0:700"'
)
[[ -n ${DEV_SSH_KEY:-} ]] && perms+=('["/root/.ssh"]="0:0:700"' '["/root/.ssh/authorized_keys"]="0:0:600"')
for p in "${perms[@]}"; do
    sed -i "/^file_permissions=(/a \\  ${p}" "$PROFILE/profiledef.sh"
done
# More copy-on-write space for the live system (configs, Jellyfin metadata).
grep -rlE 'archisobasedir=%INSTALL_DIR%' "$PROFILE"/{efiboot,grub,syslinux} 2>/dev/null \
    | xargs -r sed -i 's/archisobasedir=%INSTALL_DIR%/& cow_spacesize=3G/'
grep -rl 'Arch Linux install medium' "$PROFILE"/{efiboot,grub,syslinux} 2>/dev/null \
    | xargs -r sed -i 's/Arch Linux install medium/NyaBox live (Arch Linux)/g'

[[ ${PROFILE_ONLY:-0} == 1 ]] && { echo "profile prepared in $PROFILE (PROFILE_ONLY=1, not building)"; exit 0; }

# 7. Build.
mkdir -p out
mkarchiso -v -w "$WORK" -o out "$PROFILE"
rm -rf "$WORK"
if [[ -n ${HOST_UID:-} ]]; then chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" out; fi
echo
echo "Done:"; ls -lh out/*.iso
