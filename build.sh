#!/usr/bin/env bash
# Build the mediaserver ISO.
#
# Runs mkarchiso inside an official Arch Linux container, so it works the same
# on Manjaro, Ubuntu or anything else with Docker. Result: ./out/mediaserver-*.iso
#
#   ./build.sh            # build with Docker (recommended)
#   sudo ./build.sh --native   # build directly on an Arch host with archiso installed
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

# shellcheck disable=SC2016  # $repo/$arch are pacman variables
ARCH_MIRROR=${ARCH_MIRROR:-'https://geo.mirror.pkgbuild.com/$repo/os/$arch'}

if [[ ${1:-} != --inside && ${1:-} != --native ]]; then
    command -v docker >/dev/null || { echo "Docker is required (or run: sudo ./build.sh --native on Arch)"; exit 1; }
    mkdir -p out
    exec docker run --rm --privileged \
        -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" -e ARCH_MIRROR="$ARCH_MIRROR" \
        -v "$PWD":/build -w /build \
        archlinux:latest /build/build.sh --inside
fi

if [[ ${1:-} == --inside ]]; then
    # Use official Arch mirrors no matter what the host distro uses.
    echo "Server = ${ARCH_MIRROR}" > /etc/pacman.d/mirrorlist
    pacman -Syu --noconfirm --needed archiso
fi

[[ $EUID -eq 0 ]] || { echo "mkarchiso needs root"; exit 1; }

PROFILE=/tmp/mediaserver-profile
WORK=/tmp/mediaserver-work
rm -rf "$PROFILE" "$WORK"

# 1. Start from the official releng profile shipped with the installed archiso.
cp -r /usr/share/archiso/configs/releng "$PROFILE"

# 2. Overlay our files on top of the live root filesystem.
cp -rT profile/airootfs "$PROFILE/airootfs"
# The installer needs the mediactl sources inside the ISO too (already under /opt).

# Enable our units (created here rather than stored as symlinks, so the repo survives zip/Windows copies).
sysd="$PROFILE/airootfs/etc/systemd/system"
mkdir -p "$sysd/multi-user.target.wants" "$sysd/local-fs.target.wants"
ln -sf /etc/systemd/system/mediaserver.service "$sysd/multi-user.target.wants/mediaserver.service"
ln -sf /usr/lib/systemd/system/docker.service "$sysd/multi-user.target.wants/docker.service"
ln -sf /usr/lib/systemd/system/sshd.service "$sysd/multi-user.target.wants/sshd.service"
ln -sf /etc/systemd/system/var-lib-docker.mount "$sysd/local-fs.target.wants/var-lib-docker.mount"

# 3. Extra packages.
grep -vE '^\s*(#|$)' profile/packages.extra >> "$PROFILE/packages.x86_64"
sort -u -o "$PROFILE/packages.x86_64" "$PROFILE/packages.x86_64"

# 4. Use our mirror inside the build too (releng's pacman.conf includes the mirrorlist).
echo "Server = ${ARCH_MIRROR}" > /etc/pacman.d/mirrorlist

# 5. ISO identity + file permissions for our scripts.
sed -i \
    -e 's/^iso_name=.*/iso_name="mediaserver"/' \
    -e 's/iso_label="ARCH_/iso_label="MEDIASRV_/' \
    -e 's/^iso_publisher=.*/iso_publisher="mediaserver <local build>"/' \
    -e 's/^iso_application=.*/iso_application="Jellyfin media server live\/install medium"/' \
    "$PROFILE/profiledef.sh"
perms=(
    '["/usr/local/bin/mediaserver"]="0:0:755"'
    '["/usr/local/bin/mediaserver-install"]="0:0:755"'
    '["/etc/mediaserver"]="0:0:700"'
)
for p in "${perms[@]}"; do
    sed -i "/^file_permissions=(/a \\  ${p}" "$PROFILE/profiledef.sh"
done

# 6. Kernel parameters: bigger copy-on-write space for the live system (configs, Jellyfin metadata).
grep -rlE 'archisobasedir=%INSTALL_DIR%' "$PROFILE"/{efiboot,grub,syslinux} 2>/dev/null \
    | xargs -r sed -i 's/archisobasedir=%INSTALL_DIR%/& cow_spacesize=3G/'
# Rename the boot menu entries so it's obvious which stick this is.
grep -rl 'Arch Linux install medium' "$PROFILE"/{efiboot,grub,syslinux} 2>/dev/null \
    | xargs -r sed -i 's/Arch Linux install medium/Mediaserver live (Arch Linux)/g'

# 7. Build.
mkdir -p out
mkarchiso -v -w "$WORK" -o out "$PROFILE"
rm -rf "$WORK"

if [[ -n ${HOST_UID:-} ]]; then chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" out; fi
echo
echo "Done:"; ls -lh out/*.iso
