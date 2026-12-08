#!/usr/bin/env bash
# shellcheck disable=SC2054,SC2012  # commas belong to QEMU option values; ISO file names are ours
# Test the ISO in a QEMU/KVM virtual machine on your PC.
#
#   scripts/vm.sh            boot the newest ISO from out/ (live mode) with an empty virtual disk attached
#   scripts/vm.sh disk       boot the virtual disk (after `nyabox install` inside the VM)
#   scripts/vm.sh ssh [user] ssh into the VM (needs an ISO built with --dev-key, or a password set)
#   scripts/vm.sh reset      delete the virtual disk + UEFI vars and start over
#
# From your PC the VM's services are at:
#   dashboard  http://localhost:8800     Jellyfin  http://localhost:18096     qBittorrent  http://localhost:18081
# (non-default ports so they don't clash with a Jellyfin/qBittorrent already running on your PC)
#
# Options (environment variables):
#   VM_RAM=8G VM_CPUS=4 VM_DISK_SIZE=40G   VM_ISO=path/to.iso
#   VM_MEDIA=~/Videos     share a folder read-only into the VM (inside: nyabox storage add 9p)
#   VM_USB=1              plug in a 2 GB virtual USB stick (ext4, label TESTUSB) to test auto-mount
#   VM_DISPLAY=none       headless (use `scripts/vm.sh ssh`), default: a window
#   PORT_DASH=8800 PORT_JF=18096 PORT_QB=18081 PORT_SSH=2222
#
# Needs on Manjaro/Arch:  sudo pacman -S qemu-desktop edk2-ovmf     (Ubuntu: qemu-system-x86 ovmf)
# The VM has no Intel GPU, so Jellyfin transcodes and the encoder works on the CPU - fine for testing.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."

VM_DIR=${VM_DIR:-.vm}
VM_RAM=${VM_RAM:-8G}
VM_CPUS=${VM_CPUS:-4}
VM_DISK_SIZE=${VM_DISK_SIZE:-40G}
PORT_DASH=${PORT_DASH:-8800} PORT_JF=${PORT_JF:-18096} PORT_QB=${PORT_QB:-18081} PORT_SSH=${PORT_SSH:-2222}
DISK=$VM_DIR/disk.qcow2
VARS=$VM_DIR/OVMF_VARS.fd
mode=${1:-live}

die() { echo "error: $*" >&2; exit 1; }

if [[ $mode == reset ]]; then
    rm -f "$DISK" "$VARS" "$VM_DIR/usb.img"
    echo "VM reset"; exit 0
fi
if [[ $mode == ssh ]]; then
    exec ssh -p "$PORT_SSH" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
        "${2:-root}@localhost"
fi

command -v qemu-system-x86_64 >/dev/null || die "install QEMU: sudo pacman -S qemu-desktop edk2-ovmf"
mkdir -p "$VM_DIR"

# UEFI firmware (the installer only supports UEFI, same as the real mini PC)
CODE=""
for pair in \
    /usr/share/edk2/x64/OVMF_CODE.4m.fd:/usr/share/edk2/x64/OVMF_VARS.4m.fd \
    /usr/share/OVMF/OVMF_CODE_4M.fd:/usr/share/OVMF/OVMF_VARS_4M.fd \
    /usr/share/OVMF/OVMF_CODE.fd:/usr/share/OVMF/OVMF_VARS.fd \
    /usr/share/edk2/ovmf/OVMF_CODE.fd:/usr/share/edk2/ovmf/OVMF_VARS.fd \
    /usr/share/edk2-ovmf/x64/OVMF_CODE.fd:/usr/share/edk2-ovmf/x64/OVMF_VARS.fd; do
    if [[ -f ${pair%%:*} ]]; then CODE=${pair%%:*}; [[ -f $VARS ]] || cp "${pair##*:}" "$VARS"; break; fi
done
[[ -n $CODE ]] || die "UEFI firmware not found: sudo pacman -S edk2-ovmf"

# Fail early with a useful message if a forwarded port is taken (e.g. Jellyfin already runs on this PC).
port_in_use() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
for v in PORT_DASH PORT_JF PORT_QB PORT_SSH; do
    if port_in_use "${!v}"; then
        die "port ${!v} is already in use on this PC - pick another, e.g.: $v=$(( ${!v} + 1 )) scripts/vm.sh $mode"
    fi
done

[[ -f $DISK ]] || qemu-img create -q -f qcow2 "$DISK" "$VM_DISK_SIZE"

accel=(-machine q35,accel=kvm -cpu host)
if [[ ! -w /dev/kvm ]]; then
    echo "warning: /dev/kvm not usable - VM will be VERY slow (add yourself to the kvm group)" >&2
    accel=(-machine q35,accel=tcg -cpu max)
fi

args=(
    "${accel[@]}" -smp "$VM_CPUS" -m "$VM_RAM" -name nyabox-test
    -drive "if=pflash,format=raw,readonly=on,file=$CODE"
    -drive "if=pflash,format=raw,file=$VARS"
    -drive "file=$DISK,if=none,id=hd0,format=qcow2,discard=unmap" -device virtio-blk-pci,drive=hd0,bootindex=1
    -nic "user,model=virtio-net-pci,hostfwd=tcp::$PORT_DASH-:80,hostfwd=tcp::$PORT_JF-:8096,hostfwd=tcp::$PORT_QB-:8080,hostfwd=tcp::$PORT_SSH-:22"
    -device virtio-rng-pci
    -device qemu-xhci,id=xhci
)

if [[ $mode == live ]]; then
    iso=${VM_ISO:-$(ls -t out/*.iso 2>/dev/null | head -1 || true)}
    [[ -f $iso ]] || die "no ISO in out/ - build one first: ./build.sh --dev-key"
    echo "booting $iso"
    args+=(-drive "file=$iso,media=cdrom,readonly=on,if=none,id=cd0" -device ide-cd,drive=cd0,bootindex=0)
elif [[ $mode != disk ]]; then
    die "usage: scripts/vm.sh [live|disk|ssh|reset]"
fi

if [[ -n ${VM_MEDIA:-} ]]; then
    [[ -d $VM_MEDIA ]] || die "VM_MEDIA=$VM_MEDIA is not a folder"
    args+=(-virtfs "local,path=$VM_MEDIA,mount_tag=hostmedia,security_model=none,readonly=on")
    echo "sharing $VM_MEDIA as 'hostmedia' (inside the VM: nyabox storage add 9p)"
fi

if [[ ${VM_USB:-0} == 1 ]]; then
    usb=$VM_DIR/usb.img
    if [[ ! -f $usb ]]; then
        command -v mkfs.ext4 >/dev/null || die "mkfs.ext4 missing (e2fsprogs)"
        truncate -s 2G "$usb"
        mkfs.ext4 -q -F -L TESTUSB "$usb"
    fi
    args+=(-drive "if=none,id=usbstick,format=raw,file=$usb" -device usb-storage,bus=xhci.0,drive=usbstick)
    echo "virtual USB stick attached (should appear at /mnt/usb/testusb)"
fi

case ${VM_DISPLAY:-gtk} in
    none) args+=(-display none -daemonize -pidfile "$VM_DIR/qemu.pid")
          echo "running headless - stop with: kill \$(cat $VM_DIR/qemu.pid)" ;;
    *) args+=(-display "${VM_DISPLAY:-gtk}") ;;
esac

printf '\e[38;5;212m=^.^= NyaBox test VM\e[0m\n'
cat <<EOF
  dashboard   http://localhost:$PORT_DASH
  Jellyfin    http://localhost:$PORT_JF
  qBittorrent http://localhost:$PORT_QB
  ssh         scripts/vm.sh ssh          (live, ISO built with --dev-key)
              scripts/vm.sh ssh <user>   (installed system)
EOF
exec qemu-system-x86_64 "${args[@]}"
