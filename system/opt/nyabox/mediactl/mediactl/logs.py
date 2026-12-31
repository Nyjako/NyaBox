"""Read-only tailing for the dashboard's live log viewer.

No Docker socket needed: web/worker's own logs (see logsetup.py) and Jellyfin/qBittorrent's
log files all already live under /srv, which every nyabox container already bind-mounts - so
this just reads plain files off disk.
"""
from __future__ import annotations

import os
from pathlib import Path

MEDIACTL_DIR = Path(os.environ.get("MEDIACTL_DATA", "/srv/nyabox/mediactl"))
JELLYFIN_LOG_DIR = Path(os.environ.get("NYABOX_JELLYFIN_LOG_DIR", "/srv/nyabox/jellyfin/config/log"))
QBIT_LOG = Path(os.environ.get("NYABOX_QBIT_LOG", "/srv/nyabox/qbittorrent/qBittorrent/logs/qbittorrent.log"))

TAIL_BYTES = 64 * 1024  # how much of the file to show on first load (offset=0)
SERVICES = ("web", "worker", "hashcat", "jellyfin", "qbittorrent")


def _latest_jellyfin_log() -> Path | None:
    files = [p for p in JELLYFIN_LOG_DIR.glob("log_*.log") if p.is_file()]
    return max(files, key=lambda p: p.stat().st_mtime, default=None)


def log_path(service: str) -> Path | None:
    if service == "web":
        return MEDIACTL_DIR / "web.log"
    if service == "worker":
        return MEDIACTL_DIR / "worker.log"
    if service == "hashcat":
        return MEDIACTL_DIR / "hashcat.log"
    if service == "jellyfin":
        return _latest_jellyfin_log()
    if service == "qbittorrent":
        return QBIT_LOG
    return None


def tail(service: str, offset: int = 0) -> dict:
    """New text since `offset` (bytes), or the last TAIL_BYTES if offset is 0/stale (the file
    was rotated/truncated under us, or this is the first call)."""
    path = log_path(service)
    if not path or not path.exists():
        return {"text": "", "offset": 0, "size": 0}
    size = path.stat().st_size
    start = offset if 0 < offset <= size else max(0, size - TAIL_BYTES)
    with open(path, encoding="utf-8", errors="replace") as f:
        f.seek(start)
        text = f.read()
        if start > 0 and offset != start:
            text = text.split("\n", 1)[-1]  # drop the partial first line from a mid-file seek
    return {"text": text, "offset": size, "size": size}
