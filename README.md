# mediaserver

A home media server built on Arch Linux, kept as a git repository. From it you build a bootable USB image. The installed server keeps a clone of the repo and updates itself from it.

- **Jellyfin** with Intel Quick Sync hardware transcoding already switched on
- **qBittorrent** with RSS auto-download (each feed saves to its own folder), managed from the dashboard
- **Auto-encoder**: re-encodes H.264 and other old codecs to HEVC on the iGPU. It verifies every result, keeps originals for 7 days and pauses while someone watches.
- **Admin dashboard** at `http://<server>/`: stats, library, encode queue, RSS, downloads, qBittorrent settings
- **Storage**: SMB and NFS shares, extra disks, USB drives auto-mounted, set up in the installer or any time later
- **Firewall**: only the ports you choose are open, LAN-only by default. It also covers Docker's published ports, which a plain firewall misses.

```
┌──────────────── Arch Linux host (live USB or installed) ─────────────────────┐
│ mediaserver CLI · systemd · nftables firewall · /mnt/<storage> · /srv (data)   │
│ ┌──────────────── Docker Compose (pinned versions) ─────────────────┐          │
│ │ jellyfin :8096   qbittorrent :8080/:6881   web :80   worker       │ ← iGPU   │
│ └────────────────────────────────────────────────────────────────────┘          │
└────────────────────────────────────────────────────────────────────────────────┘
```

## Repository layout

```
system/                          everything that ends up on the server
  bin/mediaserver                  CLI dispatcher -> lib/mediaserver/commands/<name>.sh
  bin/mediaserver-install          install wizard (live USB -> disk)
  lib/mediaserver/common.sh        shared helpers (config, prompts, compose)
  lib/mediaserver/{stack,storage,firewall}.sh
  lib/mediaserver/commands/*.sh    one file per `mediaserver <command>`  <- add yours here
  lib/mediaserver/usb-automount    udev helper for USB drives
  share/mediaserver/               default config, package list for the installer
  etc/                             systemd units, udev rules, docker config
  opt/mediaserver/                 compose.yaml + dashboard/encoder (mediactl, Python/FastAPI)
iso/                             live-USB-only bits (packages, RAM-backed Docker storage)
deploy.sh                        copies system/ onto a machine (used by build, install, self-update, vm-sync)
build.sh                         builds the ISO
scripts/vm.sh, scripts/vm-sync.sh   test in QEMU, push changes into a running VM
site.example/                    template for your own baked-in config (NAS, ports) -> site/ (git-ignored)
install.conf.example             answers for an unattended install
tests/                           shell tests for the CLI, pytest for the dashboard/encoder, mock services
```

## Quick start

On your Manjaro PC:

```bash
sudo pacman -S docker qemu-desktop edk2-ovmf rsync shellcheck   # build + VM tools
sudo systemctl enable --now docker
git clone <your repo> mediaserver && cd mediaserver

make dev-iso      # ./build.sh --dev-key : ISO + your SSH key for root (≈10-15 min) -> out/
make vm           # boot it in QEMU
```

From your PC the VM is reachable at:

| | |
|---|---|
| dashboard | http://localhost:8800 |
| Jellyfin | http://localhost:18096 |
| qBittorrent | http://localhost:18081 |
| ssh | `make vm-ssh` |

These ports are chosen so they don't clash with the Jellyfin already on your PC. Inside the VM, run `mediaserver creds` for the passwords.

When you're happy: `dd` the ISO to a USB stick, boot the mini PC from it (HP: F9), test, then run `mediaserver install`.

## Developing

The ISO only needs rebuilding for package or boot changes. For everything else, push your working copy into the running VM:

```bash
make vm           # terminal 1
# edit scripts / dashboard ...
make sync         # rsync -> /opt/mediaserver/src in the VM, deploy, `mediaserver apply` (rebuilds the dashboard container)
```

Other useful targets:

```bash
make dashboard    # dashboard on http://localhost:8000 against fake qBittorrent/Jellyfin (password: dev)
make test         # shellcheck + CLI tests + dashboard/encoder tests (needs ffmpeg)
```

VM options: `VM_MEDIA=~/Videos make vm` shares a folder read-only (inside the VM: `mediaserver storage add 9p`). `VM_USB=1 make vm` plugs in a virtual USB stick to test auto-mounting. `scripts/vm.sh disk` boots the VM's disk after installing. `make vm-reset` starts over.

The VM has no Intel GPU, so Jellyfin transcodes on the CPU and the encoder automatically uses x265. Everything else behaves like the real thing, and the VM can reach your NAS on the LAN.

### Adding a command

Create `system/lib/mediaserver/commands/backup.sh`:

```bash
# help: copy Jellyfin's config to the NAS
main() {
    need_root
    rsync -a /srv/mediaserver/jellyfin/config/ /mnt/nas/backup/jellyfin/
    info "done"
}
```

It's now `mediaserver backup` and shows up in `mediaserver help`. You get the helpers from `common.sh`: `need_root`, `info`, `warn`, `die`, `ask`, `ask_yn`, `load_conf`, `conf_set`, `compose` and more. Commit, push, and run `sudo mediaserver self-update` on the server.

For quick one-off additions on the server itself (not in git), use `/etc/mediaserver/commands/<name>.sh`. Executable scripts in `/etc/mediaserver/hooks/{pre-up,post-up}.d/` run on every `mediaserver up`.

## Configuration

### Ports and firewall: `/etc/mediaserver/mediaserver.conf`

```bash
DASHBOARD_PORT="80"   JELLYFIN_PORT="8096"   QBIT_WEBUI_PORT="8080"   TORRENT_PORT="6881"
FIREWALL="yes"
LAN_SUBNETS="192.168.1.0/24"     # set by the installer; add VPN ranges here
SSH_FROM="lan"  DASHBOARD_FROM="lan"  JELLYFIN_FROM="lan"  QBIT_WEBUI_FROM="lan"  TORRENT_FROM="any"
EXTRA_TCP_LAN=""  EXTRA_TCP_ANY=""  ...
USB_AUTOMOUNT="yes"
```

Each `*_FROM` is `lan`, `any` or `off`. After editing, run `sudo mediaserver apply`. That regenerates the firewall and the container port mappings and restarts what changed, so ports, firewall and qBittorrent always agree.

```bash
mediaserver firewall status           # what's open to whom
sudo mediaserver firewall open 9000 lan
sudo mediaserver firewall close 9000
```

The installer asks the main questions: firewall on/off, SSH, Jellyfin from the internet, torrent port, USB auto-mount. **Router side:** qBittorrent asks your router to open the torrent port via UPnP/NAT-PMP. If your router doesn't support that, forward it manually (TCP+UDP). Jellyfin from the internet is off by default; WireGuard or Tailscale is the safer way to watch away from home.

### Storage: `/etc/mediaserver/storage/<name>.conf`

```bash
sudo mediaserver storage add          # asks: smb / nfs / disk / 9p, mounts it right away to check
mediaserver storage list
sudo mediaserver storage edit nas     # change settings, re-mounts
sudo mediaserver storage remove nas   # unmounts; files on the share are untouched
```

Each storage is a small file, mounted at `/mnt/<name>` by a generated systemd unit:

```bash
# /etc/mediaserver/storage/nas.conf           (+ nas.cred with username=/password=)
TYPE="smb"  SERVER="192.168.1.110"  SHARE="Konrad"  SMB_VERSION="3.0"  LIBRARY="yes"
# others:  TYPE="nfs" EXPORT="/volume1/video"  |  TYPE="disk" UUID="..." FSTYPE="ext4"  |  TYPE="9p" TAG="hostmedia"
```

`LIBRARY="yes"` adds it to the encoder's scan folders. Also add it in Jellyfin → Dashboard → Libraries.

USB drives you plug in get mounted at `/mnt/usb/<label>` automatically. NTFS and exFAT are writable by the media server. A disk you want permanently is better added with `storage add disk`: it gets a fixed name and doesn't block boot when unplugged.

### Preconfiguring the ISO: `site/`

```bash
cp -r site.example site    # git-ignored, so your NAS password never lands in git
nano site/mediaserver.conf site/storage/nas.conf site/storage/nas.cred
make dev-iso
```

The ISO then boots with your NAS mounted and your settings in place. That's handy when rebuilding often.

### Installing: `mediaserver install`

A four-step wizard:
1. **System:** disk, hostname, user, timezone, keymap
2. **Network & firewall**
3. **Storage:** add shares and disks now, each one mounted and checked immediately
4. **Confirm**

Everything set up on the live USB is carried over: passwords, storage, firewall, Jellyfin, qBittorrent and dashboard settings. For an unattended install use `mediaserver install --config install.conf [--yes]` (see `install.conf.example`).

## qBittorrent

- **Dashboard → Downloads:** live speeds, connection status (shows *firewalled* if the port isn't reachable), the 🐢 *slow mode* toggle, adding magnets with a target folder, pausing and removing.
- **Dashboard → Settings → qBittorrent:** speed limits, slow-mode schedule (e.g. 18:00–23:30 while people stream), queue size, seeding limits (stop or remove at a ratio or time), encryption, UPnP/DHT/PeX.
- **Dashboard → RSS:** feeds with a target folder and filters.
- **qBittorrent's own web UI** at `:8080` for everything else. Change its password with `sudo mediaserver qbit password`, which keeps the dashboard in sync.

## Updating the server

The server has a git clone at `/opt/mediaserver/src`. If your ISO was built from a clone of your GitHub repo, `origin` already points there. Otherwise run `git -C /opt/mediaserver/src remote set-url origin https://github.com/<you>/mediaserver.git` once.

```bash
sudo mediaserver self-update     # git pull --ff-only, deploy.sh /, mediaserver apply
sudo mediaserver update          # newer container images (Jellyfin is pinned in /etc/mediaserver/versions.env)
```

`self-update` never touches your config (`/etc/mediaserver`) or data (`/srv`). To try changes without pushing, use `SSH_PORT=22 scripts/vm-sync.sh media@mediaserver.local` from your PC.

## Commands

```
mediaserver up | down | restart | status | logs [svc] | creds | apply
mediaserver storage add|list|edit|remove|apply
mediaserver firewall status|apply|off|open|close|show
mediaserver qbit password|url|logs
mediaserver update | self-update | test-hw | install | compose <args>
```

## How the encoder protects your files

1. It encodes to `/srv/scratch`; the original isn't touched meanwhile.
2. It verifies the result: readable, HEVC, same duration (±1%), no audio tracks lost.
3. If the saving is under 10%, it discards the result and marks the file "no gain".
4. It moves the original to `<library>/.mediactl-trash/` and deletes it after 7 days. You can restore it from the dashboard.
5. Output is MKV. Audio, subtitles (ASS stays ASS), fonts and chapters are copied untouched, and 10-bit and HDR stay 10-bit/HDR.

`mediaserver test-hw` checks Quick Sync on the real hardware.

## Files on the server

| Path | |
|---|---|
| `/etc/mediaserver/mediaserver.conf` | ports, firewall, USB auto-mount |
| `/etc/mediaserver/storage/` | one `.conf` (+ `.cred`) per share/disk |
| `/etc/mediaserver/secrets.env` | dashboard + qBittorrent passwords (`mediaserver creds`) |
| `/etc/mediaserver/versions.env` | container versions |
| `/srv/mediaserver/` | Jellyfin, qBittorrent and dashboard data |
| `/srv/media`, `/srv/downloads`, `/srv/scratch` | local library, downloads, encoder temp |
| `/opt/mediaserver/src` | git clone of this repo |

## Notes

- UEFI only (every EliteDesk/ThinkCentre from the last 8 years).
- The live USB runs from RAM, so changes are lost on reboot until you install. Live mode never writes to the internal disk.
- Builds also work on GitHub: the *Build ISO* workflow produces the ISO as an artifact, and *CI* runs the tests on every push.
