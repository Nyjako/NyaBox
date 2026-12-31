# NyaBox

```
                                      /\_/\
                                     ( o.o )  nya~
                                      > ^ <
███╗   ██╗██╗   ██╗ █████╗ ██████╗  ██████╗ ██╗  ██╗
████╗  ██║╚██╗ ██╔╝██╔══██╗██╔══██╗██╔═══██╗╚██╗██╔╝
██╔██╗ ██║ ╚████╔╝ ███████║██████╔╝██║   ██║ ╚███╔╝
██║╚██╗██║  ╚██╔╝  ██╔══██║██╔══██╗██║   ██║ ██╔██╗
██║ ╚████║   ██║   ██║  ██║██████╔╝╚██████╔╝██╔╝ ██╗
╚═╝  ╚═══╝   ╚═╝   ╚═╝  ╚═╝╚═════╝  ╚═════╝ ╚═╝  ╚═╝
 home media server                         by Nyjako
```

**NyaBox** is a home media server built on Arch Linux, kept as a git repository. From it you build a bootable USB image. The installed server keeps a clone of the repo and updates itself from it.

- **Jellyfin** with Intel Quick Sync hardware transcoding already switched on
- **qBittorrent** with RSS auto-download (each feed saves to its own folder), managed from the dashboard
- **Auto-encoder**: re-encodes H.264 and other old codecs to HEVC on the iGPU (or the CPU with x265 -
  your choice in Settings → Encoding). It verifies every result, keeps originals for 7 days, pauses
  while someone watches, and can be paused by hand or restricted to a time window (e.g. only overnight)
  from the dashboard's Queue page.
- **Admin dashboard** at `http://<server>/`: storage-savings stats (saved so far + estimated future
  savings), library, an encode queue grouped by drive (handles thousands of queued files without
  turning into one giant scroll, and lets you prioritize one drive to free up its space first), RSS,
  downloads, qBittorrent settings, disk health, live logs, power off/reboot/update, and a file browser
  for anything under /srv or /mnt with rename/move/delete (including moving across drives) - plus a
  list of folders Jellyfin couldn't identify, so you can rename them by hand (online metadata
  auto-suggestion is a planned feature)
- **Duplicate detection**: checks files the library scan already found (no re-scanning of its own)
  for byte-identical copies, different-quality copies of the same episode/movie by name (even
  across different folders/drives) and close duration, and - for anything left with no name in
  common - the same source re-encoded under an unrecognizable name, by comparing a handful of
  sampled frames directly (match threshold configurable in Settings). Runs on its own weekly
  schedule, or on demand with a "Scan now" button and progress bar. Pick which copy to keep -
  optionally moving it to a different copy's location, e.g. keep the better encode but leave it at
  the name/location you already use - with the loser going through the same originals-kept safety
  net as an encode, and a best-quality suggestion based on resolution/bitrate. Many duplicate files
  found between the same two folders (e.g. a whole show backed up elsewhere) collapse into one
  entry, with a single "resolve all as a group" action: pick which of the two folders to keep
  everything at, and each file ends up there with whichever copy is actually better quality (or
  whichever one needed no move, if they're the same) - no need to click through every episode.
- **Hashcat cracking panel** (off by default): queue CPU or GPU (Intel iGPU via OpenCL) hashcat jobs
  against one or more hashes at once - any algorithm/attack mode, not just one preset - with live
  progress/speed/device stats and a history of cracked hash:plaintext pairs. Configurable to pause,
  run at lower priority, or run fully concurrently with an active duplicate scan or encode job.
- **Storage**: SMB and NFS shares, extra disks, USB drives auto-mounted, set up in the installer or any time later
- **File sharing**: re-share any combination of local/mounted folders over SMB and/or FTP for other devices on the LAN, from the dashboard's Settings page
- **Firewall**: only the ports you choose are open, LAN-only by default. It also covers Docker's published ports, which a plain firewall misses.
- **Remote access** via `nyabox vpn`: dials out to a WireGuard relay (e.g. a cheap cloud VPS) so you can reach it from outside even without a static IP or port forwarding.

```
┌──────────────── Arch Linux host (live USB or installed) ───────────────────────┐
│  nyabox CLI · systemd · nftables firewall · /mnt/<storage> · /srv (data)       │
│  ┌───────────────── Docker Compose (pinned versions) ─────────────────┐        │
│  │ jellyfin :8096   qbittorrent :8080/:6881   web :80   worker       │ ← iGPU  │
│  └────────────────────────────────────────────────────────────────────┘        │
└────────────────────────────────────────────────────────────────────────────────┘
```

Every command works as `nyabox <command>` or with the short alias **`nya <command>`** (`nya up`, `nya storage add`, `nya help`). `nya banner` shows the logo.

## Repository layout

```
system/                          everything that ends up on the server
  bin/nyabox                  CLI dispatcher -> lib/nyabox/commands/<name>.sh
  bin/nyabox-install          install wizard (live USB -> disk)
  lib/nyabox/common.sh        shared helpers (config, prompts, compose)
  lib/nyabox/{stack,storage,firewall}.sh
  lib/nyabox/commands/*.sh    one file per `nyabox <command>`  <- add yours here
  lib/nyabox/usb-automount    udev helper for USB drives
  share/nyabox/               default config, package list for the installer
  etc/                             systemd units, udev rules, docker config
  opt/nyabox/                 compose.yaml + dashboard/encoder (mediactl, Python/FastAPI)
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
git clone <your repo> nyabox && cd nyabox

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

These ports are chosen so they don't clash with the Jellyfin already on your PC. The dashboard, qBittorrent and Jellyfin (username `nyabox`) all start with a default password (`changeme`) - no setup wizard to click through, but the dashboard will force you to change it before letting you do anything else. `nyabox creds show` displays the current ones, `nyabox creds set` (or the dashboard's Settings page) changes them. Jellyfin's API key (for the "Now Playing" card and pausing encodes during playback) is created automatically too.

When you're happy: `dd` the ISO to a USB stick, boot the mini PC from it (HP: F9), test, then run `nyabox install`.

## Developing

The ISO only needs rebuilding for package or boot changes. For everything else, push your working copy into the running VM:

```bash
make vm           # terminal 1
# edit scripts / dashboard ...
make sync         # rsync -> /opt/nyabox/src in the VM, deploy, `nyabox apply` (rebuilds the dashboard container)
```

Other useful targets:

```bash
make dashboard    # dashboard on http://localhost:8000 against fake qBittorrent/Jellyfin (password: dev)
make test         # shellcheck + CLI tests + dashboard/encoder tests (needs ffmpeg)
```

Both create a local `.venv` (git-ignored) with the dashboard's Python deps on first run - no system-wide pip install needed.

VM options: `VM_MEDIA=~/Videos make vm` shares a folder read-only (inside the VM: `nyabox storage add 9p`). `VM_USB=1 make vm` plugs in a virtual USB stick to test auto-mounting. `scripts/vm.sh disk` boots the VM's disk after installing. `make vm-reset` starts over.

The VM has no Intel GPU, so Jellyfin transcodes on the CPU and the encoder automatically uses x265. Everything else behaves like the real thing, and the VM can reach your NAS on the LAN.

### Adding a command

Create `system/lib/nyabox/commands/backup.sh`:

```bash
# help: copy Jellyfin's config to the NAS
main() {
    need_root
    rsync -a /srv/nyabox/jellyfin/config/ /mnt/nas/backup/jellyfin/
    info "done"
}
```

It's now `nyabox backup` and shows up in `nyabox help`. You get the helpers from `common.sh`: `need_root`, `info`, `warn`, `die`, `ask`, `ask_yn`, `load_conf`, `conf_set`, `compose` and more. Commit, push, and run `sudo nyabox self-update` on the server.

For quick one-off additions on the server itself (not in git), use `/etc/nyabox/commands/<name>.sh`. Executable scripts in `/etc/nyabox/hooks/{pre-up,post-up}.d/` run on every `nyabox up`.

## Configuration

### Ports and firewall: `/etc/nyabox/nyabox.conf`

```bash
DASHBOARD_PORT="80"   JELLYFIN_PORT="8096"   QBIT_WEBUI_PORT="8080"   TORRENT_PORT="6881"
FIREWALL="yes"
LAN_SUBNETS="192.168.1.0/24"     # set by the installer; add VPN ranges here
SSH_FROM="lan"  DASHBOARD_FROM="lan"  JELLYFIN_FROM="lan"  QBIT_WEBUI_FROM="lan"  TORRENT_FROM="any"
EXTRA_TCP_LAN=""  EXTRA_TCP_ANY=""  ...
USB_AUTOMOUNT="yes"
```

Each `*_FROM` is `lan`, `any` or `off`. After editing, run `sudo nyabox apply`. That regenerates the firewall and the container port mappings and restarts what changed, so ports, firewall and qBittorrent always agree.

```bash
nyabox firewall status           # what's open to whom
sudo nyabox firewall open 9000 lan
sudo nyabox firewall close 9000
```

The installer asks the main questions: firewall on/off, SSH, Jellyfin from the internet, torrent port, USB auto-mount. **Router side:** qBittorrent asks your router to open the torrent port via UPnP/NAT-PMP. If your router doesn't support that, forward it manually (TCP+UDP). Jellyfin from the internet is off by default; `nyabox vpn` (below) is the safer way to watch away from home.

### Storage: `/etc/nyabox/storage/<name>.conf`

```bash
sudo nyabox storage add          # asks: smb / nfs / disk / 9p, mounts it right away to check
nyabox storage list
sudo nyabox storage edit nas     # change settings, re-mounts
sudo nyabox storage remove nas   # unmounts; files on the share are untouched
```

An SMB/CIFS share can also be added from the dashboard's Settings page: it tests the connection
(wrong address/credentials/share are rejected before anything is written), then mounts it with
the right permissions for the media server, same as the CLI does.

Each storage is a small file, mounted at `/mnt/<name>` by a generated systemd unit:

```bash
# /etc/nyabox/storage/nas.conf           (+ nas.cred with username=/password=)
TYPE="smb"  SERVER="192.168.1.110"  SHARE="Konrad"  SMB_VERSION="3.0"  LIBRARY="yes"
# others:  TYPE="nfs" EXPORT="/volume1/video"  |  TYPE="disk" UUID="..." FSTYPE="ext4"  |  TYPE="9p" TAG="hostmedia"
```

`LIBRARY="yes"` adds it to the encoder's scan folders. Also add it in Jellyfin → Dashboard → Libraries.

USB drives you plug in get mounted at `/mnt/usb/<label>` automatically. NTFS and exFAT are writable by the media server. A disk you want permanently is better added with `storage add disk`: it gets a fixed name and doesn't block boot when unplugged.

### Sharing folders out over SMB and/or FTP: dashboard → Settings → Sharing

The dashboard can go the other way too: pick any combination of local and mounted folders
(`/srv/media`, a NAS share you've mounted at `/mnt/nas_kacper_anime`, a USB drive, ...) and they
show up to other devices on your LAN as one shared tree, each folder appearing under its own name
(so `/mnt/nas_kacper_anime` shows up as `nas_kacper_anime`). Connect with this dashboard's own
login - Windows: `\\<server-ip>\nyabox`, macOS/Linux: `smb://<server-ip>/nyabox`. It's read-write
and off by default; a change in Settings reaches Samba in a second or two, no restart needed.

There's an FTP toggle right next to it, serving those exact same folders - turn it on too if a
file's name has something SMB can't carry as a literal path component (a colon especially: it's
the NTFS alternate-data-stream separator at the wire level, so Samba mangles it into an unreadable
short name instead of just showing it). FTP has no such restriction and shows every name exactly
as it is on disk: `ftp://<server-ip>/`, same login. LAN only - for remote access use `nyabox vpn`
instead, same as Jellyfin.

```bash
nyabox share status   # on/off and what's currently shared
sudo nyabox share apply   # re-apply by hand (the dashboard does this for you)
```

### Disk health: `nyabox disks`

```bash
sudo nyabox disks   # SMART health of every physical disk, also written to the dashboard
```

Runs on its own every 30 minutes (`nyabox-smart.timer`) and shows up as a "Disk health" card on
the dashboard's Overview page - model, pass/fail, temperature, power-on time, and early-warning
attributes (reallocated/pending sectors, SSD wear, media errors) even when the drive still
reports an overall PASS.

### Remote access without a static IP: `nyabox vpn`

If your home connection has no static IP / port forwarding, a small relay VPS (e.g. Oracle Cloud's free tier) with a public IP solves it: NyaBox dials *out* to the relay over WireGuard (no inbound port needed at home), and your phone/laptop also connects to the relay, which forwards between the two. NyaBox is just one peer here - it never runs a WireGuard server itself.

```bash
sudo nyabox vpn setup   # asks for the relay's public key, endpoint and the tunnel subnet; prints this box's public key
sudo nyabox vpn status  # wg show + whether the tunnel is up
sudo nyabox vpn edit    # edit /etc/nyabox/vpn.conf by hand, then re-applies
```

`vpn setup` writes `/etc/wireguard/wg0.conf`, starts `wg-quick@wg0`, and adds the tunnel subnet to `LAN_SUBNETS` in `nyabox.conf` so the dashboard/Jellyfin/qBittorrent firewall rules (which default to `lan`) treat anyone tunneled in through the relay as LAN. Run `nyabox apply` afterwards to pick that up.

On the relay VPS itself (not managed by NyaBox - it's a separate machine), run WireGuard as the hub:

```ini
# /etc/wireguard/wg0.conf on the relay
[Interface]
PrivateKey = <relay's private key>
Address = 10.66.0.1/24
ListenPort = 51820

[Peer]   # NyaBox - PublicKey printed by `nyabox vpn setup`
PublicKey = <nyabox's public key>
AllowedIPs = 10.66.0.2/32

[Peer]   # your phone/laptop - one block per device
PublicKey = <phone's public key>
AllowedIPs = 10.66.0.3/32
```

Then on the relay: `sysctl -w net.ipv4.ip_forward=1` (persist it in `/etc/sysctl.d/`) and allow forwarding + the WireGuard port in its firewall (e.g. `ufw allow 51820/udp` and `ufw route allow in on wg0 out on wg0`). Each phone/laptop's own WireGuard client config points its `Endpoint` at the relay, with `AllowedIPs = 10.66.0.0/24` so it can reach NyaBox through it.

Once you can reach the dashboard this way, dashboard → Settings → Account has a second, optional
**limited/VPN login** - a separate password that can read everything (status, library, queue,
torrents, RSS feeds, files) and add new torrents/RSS feeds, but can't change settings, credentials,
or delete/pause anything. Hand that password to whoever (or whatever device) connects over the
VPN instead of the real admin password; disabled by default, and `nyabox creds show` prints
whether it's currently set.

### Preconfiguring the ISO: `site/`

```bash
cp -r site.example site    # git-ignored, so your NAS password never lands in git
nano site/nyabox.conf site/storage/nas.conf site/storage/nas.cred
make dev-iso
```

The ISO then boots with your NAS mounted and your settings in place. That's handy when rebuilding often.

### Installing: `nyabox install`

A four-step wizard:
1. **System:** disk, hostname, user, timezone, keymap, and whether to also install the extras trimmed from the live ISO (Wi-Fi, disk-recovery tools, a few more editors - see `iso/packages.exclude`; skipped by default, nothing here is needed to run NyaBox)
2. **Network & firewall**
3. **Storage:** add shares and disks now, each one mounted and checked immediately
4. **Confirm**

Everything set up on the live USB is carried over: passwords, storage, firewall, Jellyfin, qBittorrent and dashboard settings. For an unattended install use `nyabox install --config install.conf [--yes]` (see `install.conf.example`).

## qBittorrent

- **Dashboard → Downloads:** live speeds, connection status (shows *firewalled* if the port isn't reachable), the 🐢 *slow mode* toggle, adding magnets with a target folder, pausing and removing.
- **Dashboard → Settings → qBittorrent:** speed limits, slow-mode schedule (e.g. 18:00–23:30 while people stream), queue size, seeding limits (stop or remove at a ratio or time), encryption, UPnP/DHT/PeX.
- **Dashboard → RSS:** feeds with a target folder and filters, editable after the fact. A feed can
  also auto-move the finished download to a second folder, auto-queue it for encoding (if it's
  worth it), and/or remove it from qBittorrent once done (keeps the file, just stops seeding/
  tracking it - the safe way to let the encoder touch a file that just finished downloading,
  rather than rewriting it in place while it's still part of a torrent). **Feed presets** save a
  reusable `/path/%Name%`-style template (for both the download folder and the optional move-to
  folder) plus filters, so adding a new show's feed is just a name and a URL.
- **qBittorrent's own web UI** at `:8080` for everything else. Change its username/password from the dashboard's Settings page, `sudo nyabox creds set`, or just the password with `sudo nyabox qbit password` - all three keep the dashboard in sync.

## Updating the server

The server has a git clone at `/opt/nyabox/src`. If your ISO was built from a clone of your GitHub repo, `origin` already points there. Otherwise run `git -C /opt/nyabox/src remote set-url origin https://github.com/<you>/nyabox.git` once.

```bash
sudo nyabox self-update     # git pull --ff-only, deploy.sh /, packages sync, nyabox apply
sudo nyabox update          # newer container images (Jellyfin is pinned in /etc/nyabox/versions.env)
```

`self-update` never touches your config (`/etc/nyabox`) or data (`/srv`). It also runs `nyabox packages sync`, which installs anything newly required (e.g. `samba`, once sharing was added) straight from `system/share/nyabox/install-packages.txt` - it only ever installs what's missing, never removes or upgrades anything already there. Run it by hand any time with `nyabox packages check` (just reports) or `sudo nyabox packages sync`.

To try changes without pushing, use `SSH_PORT=22 scripts/vm-sync.sh nyabox@nyabox.local` from your PC.

The dashboard's Settings page also has power off, reboot and update buttons - "update" runs the same `self-update` above and shows whether it succeeded once the stack comes back.

## Commands

```
nyabox up | down | restart | status | logs [svc] | apply
nyabox creds show|set
nyabox storage add|list|edit|remove|apply
nyabox disks
nyabox firewall status|apply|off|open|close|show
nyabox vpn setup|status|up|down|apply|edit
nyabox qbit password|url|logs
nyabox update | self-update | test-hw | install | compose <args>
nyabox power poweroff|reboot|update
nyabox share status|apply
nyabox packages check|sync
```

## How the encoder protects your files

1. It only bothers with files worth re-encoding: wrong codec, big enough, and not already sitting at
   an efficient bitrate for their resolution (configurable in Settings → Encoding) - a well-compressed
   300 MB H.264 episode is left alone.
2. It encodes to `/srv/scratch`; the original isn't touched meanwhile.
3. It verifies the result: readable, HEVC, same duration (±1%), no audio tracks lost.
4. If the saving is under 10%, it discards the result and marks the file "no gain".
5. It moves the original to `<library>/.mediactl-trash/` and deletes it after 7 days. You can restore it
   from the dashboard's Queue page - one at a time, or select several ("Kept originals") and restore or
   delete them in bulk.
6. Output is MKV. Audio, subtitles (ASS stays ASS), fonts and chapters are copied untouched, and 10-bit and HDR stay 10-bit/HDR.

`nyabox test-hw` checks Quick Sync on the real hardware. Give it a file
(`nyabox test-hw /srv/media/show/ep01.mkv`) to benchmark the iGPU against the CPU on a real ~30s clip
of it, using your current quality/preset settings - the same comparison is one click away in the
dashboard's Library view (select a file, "Test iGPU vs CPU").

## Files on the server

| Path | |
|---|---|
| `/etc/nyabox/nyabox.conf` | ports, firewall, USB auto-mount |
| `/etc/nyabox/storage/` | one `.conf` (+ `.cred`) per share/disk |
| `/etc/nyabox/.env` | dashboard + qBittorrent credentials (`nyabox creds show\|set`) |
| `/etc/nyabox/versions.env` | container versions |
| `/srv/nyabox/` | Jellyfin, qBittorrent and dashboard data |
| `/srv/media`, `/srv/downloads`, `/srv/scratch` | local library, downloads, encoder temp |
| `/opt/nyabox/src` | git clone of this repo |

## Notes

- UEFI only (every EliteDesk/ThinkCentre from the last 8 years).
- The live USB runs from RAM, so changes are lost on reboot until you install. Live mode never writes to the internal disk.
- Builds also work on GitHub: the *Build ISO* workflow produces the ISO as an artifact, and *CI* runs the tests on every push.
