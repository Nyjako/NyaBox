# mediaserver-iso

A bootable Arch Linux USB image for a home media server. Boot it and everything runs:

- **Jellyfin** with Intel Quick Sync hardware transcoding already switched on
- **qBittorrent** with RSS auto-download (each feed saves into its own folder)
- **Auto-encoder**: scans your library and re-encodes H.264 and other old codecs to HEVC on the iGPU. It verifies every result, keeps originals for 7 days and pauses while someone is watching.
- **Admin dashboard** at `http://<server-ip>/`: system stats, library, encode queue, RSS feeds, downloads, settings

The USB runs everything **live from RAM without touching the internal disk**. That makes it a safe test of a new mini PC while you can still return it. When you're happy, `mediaserver install` puts the same system on the internal SSD and carries over your settings.

```
┌──────────────── host: Arch Linux (archiso live / installed) ────────────────┐
│  mediaserver CLI · systemd · NAS mounts (/mnt/<name>) · /srv (data)          │
│  ┌──────────── Docker Compose (pinned versions) ────────────┐                │
│  │ jellyfin :8096   qbittorrent :8080   web :80   worker    │ ← /dev/dri (QSV)│
│  └──────────────────────────────────────────────────────────┘                │
└──────────────────────────────────────────────────────────────────────────────┘
```

## 1. Build the ISO (on your Manjaro PC)

You need Docker (`sudo pacman -S docker && sudo systemctl start docker`).

```bash
./build.sh            # ~10-15 min, result in out/mediaserver-YYYY.MM.DD-x86_64.iso
```

The build runs inside an official `archlinux` container, so it doesn't matter that Manjaro uses different mirrors.
**No Docker?** Push this repo to GitHub and run the *Build ISO* workflow (Actions tab). The ISO appears as a downloadable artifact.

## 2. Flash it

```bash
sudo dd if=out/mediaserver-*.iso of=/dev/sdX bs=4M status=progress oflag=sync   # sdX = the USB stick!
```
(or use Ventoy, balenaEtcher, Impression…)

## 3. Boot the mini PC from USB

BIOS boot menu (HP: **F9**, Lenovo: **F12**). Pick the UEFI USB entry. You need wired network. On the first boot it downloads the containers (~1.5 GB, a few minutes).

The console shows the URLs. Log in as `root` (no password on the live USB) and run:

```bash
mediaserver creds     # dashboard + qBittorrent passwords
mediaserver status    # containers, IP, disks
mediaserver test-hw   # does Quick Sync work? (vainfo + 10 s HEVC 10-bit test encode)
```

Then open `http://<ip>/` (dashboard) and `http://<ip>:8096/` (Jellyfin first-run wizard).

### Testing a new mini PC before the return window ends
- **Live mode doesn't write to the internal SSD at all**, so Windows stays untouched.
- `mediaserver test-hw` checks Quick Sync. Watch temperatures under load in the dashboard.
- Add a NAS share (`mediaserver nas-add`), play something in Jellyfin on 2–3 devices at once, queue a few encodes.
- Live mode keeps everything in RAM: it's lost on reboot, and big downloads won't fit. That's fine for testing.

## 4. Connect your NAS

```bash
mediaserver nas-add       # asks for address, share, user, password, SMB version
```
It mounts at `/mnt/<name>` and comes back automatically after reboots. Then:
- Jellyfin → Dashboard → Libraries → add `/mnt/<name>/...`
- Dashboard → Settings → *Library folders* → add `/mnt/<name>` so the encoder scans it

For a very old NAS, try SMB version `2.0` or `1.0` if `3.0` fails.

## 5. Install to the internal disk

```bash
mediaserver install       # asks for disk, hostname, user, password; types YES to wipe
```
This creates a GPT layout (1 GB EFI + ext4) and boots with systemd-boot. It copies everything set up on the live USB: passwords, NAS mounts, Jellyfin/qBittorrent config and dashboard settings. Remove the USB stick, reboot, done. Afterwards: `ssh <user>@mediaserver.local`.

Non-interactive: `mediaserver install --disk /dev/nvme0n1 --user media --hostname mediaserver --yes`

## Using it

| Where | What |
|---|---|
| Dashboard → **RSS** | Add a feed URL + target folder + filters (`1080p`, exclude `720p`). Use **Preview** to see what it would grab. qBittorrent checks feeds every 15 min. |
| Dashboard → **Library** | Everything scanned, filtered to "worth encoding" (not HEVC/AV1, >200 MB). Tick files → *Encode selected*. |
| Dashboard → **Encoding** | Queue with progress, pause/resume, history, and *kept originals* with one-click **restore**. |
| Dashboard → **Settings** | Quality, preset, schedule window (e.g. 01:00–08:00), auto-queue, Jellyfin API key. |

**Paste a Jellyfin API key** in Settings (Jellyfin → Dashboard → API Keys → +). With it, the dashboard shows who's watching, encoding pauses during playback (ffmpeg is frozen with SIGSTOP and resumed afterwards), and Jellyfin rescans after encodes.

### How the encoder protects your files
1. Encodes to `/srv/scratch` first. The original isn't touched while ffmpeg runs.
2. Verifies the result: readable, HEVC, same duration (±1%), no lost audio tracks.
3. If it saves less than 10%, it throws the result away and marks the file "no gain".
4. Moves the original to `<library>/.mediactl-trash/` (on the same disk, so it's instant; Jellyfin ignores it). It's deleted after 7 days, and you can restore it from the dashboard.
5. Output is always `.mkv`. Audio, subtitles (ASS stays ASS), fonts and chapters are copied untouched, and 10-bit and HDR10 sources stay 10-bit/HDR.

Defaults: Quick Sync `hevc_qsv`, ICQ quality 23, preset slow. Expect 40–60% smaller files from typical H.264. If QSV ever misbehaves, switch Settings → Encoder to **x265 (CPU)**: slower, but the smallest files.

## Commands

```
mediaserver up | down | restart | status | logs [jellyfin|qbittorrent|web|worker]
mediaserver creds | update | test-hw | install
mediaserver nas-add | nas-list | nas-remove <name>
```

## Files

| Path | Content |
|---|---|
| `/etc/mediaserver/secrets.env` | dashboard + qBittorrent passwords (generated on first start) |
| `/etc/mediaserver/versions.env` | container versions: Jellyfin pinned to `10.11.11`, change and run `mediaserver update` |
| `/etc/mediaserver/nas/` | NAS credentials (root-only) |
| `/srv/mediaserver/` | Jellyfin config/metadata, qBittorrent config, dashboard database |
| `/srv/media`, `/srv/downloads`, `/srv/scratch` | local library, default downloads, encoder temp |
| `/opt/mediaserver/` | compose file + dashboard source (`mediactl/`) |

## Repo layout

```
build.sh                         builds the ISO (Docker or native Arch)
profile/packages.extra           packages added to the official releng profile
profile/airootfs/                files overlaid onto the live system
  usr/local/bin/mediaserver          management CLI
  usr/local/bin/mediaserver-install  disk installer
  opt/mediaserver/compose.yaml       the container stack
  opt/mediaserver/mediactl/          dashboard + worker (FastAPI, SQLite, plain JS UI)
tests/                           pytest suite + mock qBittorrent/Jellyfin for UI development
```

Developing the dashboard without the server:
```bash
pip install fastapi uvicorn httpx psutil python-multipart pytest
pytest -q tests
uvicorn tests.mock_services:qbit --port 18080 & uvicorn tests.mock_services:jf --port 18096 &
cd profile/airootfs/opt/mediaserver/mediactl
MEDIACTL_DATA=/tmp/mc ADMIN_PASSWORD=dev QBIT_URL=http://127.0.0.1:18080 QBIT_PASSWORD=qbitpw \
  JELLYFIN_URL=http://127.0.0.1:18096 uvicorn mediactl.web:app --reload --port 8000
```

## Notes
- **UEFI only**. Legacy BIOS boot of the installed system isn't supported (every EliteDesk/ThinkCentre from the last 8 years is UEFI).
- The live USB uses DHCP on Ethernet. For Wi‑Fi, use `iwctl` (it's included), but wired is strongly recommended for a server.
- SSH on the live USB: set a root password with `passwd` first.
- Ports: 80 dashboard, 8096 Jellyfin, 8080 qBittorrent WebUI, 6881 torrents. Don't expose 80/8080 to the internet. For remote access use WireGuard (`wireguard-tools` is installed) or Tailscale.
