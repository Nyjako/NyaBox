"""Walks library folders, probes new/changed video files and caches the results."""
from __future__ import annotations

import logging
import os
import time

from . import db
from .probe import ProbeError, probe

log = logging.getLogger("mediactl.scan")
TRASH_DIR = ".mediactl-trash"


def iter_videos(root: str, exts: set[str]):
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # skip hidden dirs (incl. our trash) and Synology/QNAP metadata dirs
        dirnames[:] = [d for d in dirnames if not d.startswith((".", "@")) and d != "#recycle"]
        for f in filenames:
            if f.startswith("."):
                continue
            if os.path.splitext(f)[1].lower() in exts:
                yield os.path.join(dirpath, f)


def is_candidate(row: dict, settings: dict) -> bool:
    return bool(
        row.get("codec")
        and not row.get("error")
        and row["codec"] not in settings["skip_codecs"]
        and (row.get("size") or 0) >= settings["min_size_mb"] * 1024 * 1024
        and not row.get("note")  # "no gain (..)" or "restored by you"
    )


def upsert_file(path: str, root: str, st: os.stat_result) -> dict:
    row = {"path": path, "root": root, "size": st.st_size, "mtime": st.st_mtime, "probed_at": time.time(),
           "codec": None, "pix_fmt": None, "bit_depth": None, "width": None, "height": None,
           "duration": None, "bitrate": None, "audio": None, "subs": None, "error": None}
    try:
        info = probe(path)
        row.update({k: info[k] for k in ("codec", "pix_fmt", "bit_depth", "width", "height", "duration", "bitrate")})
        row["audio"] = ",".join(info["audio"])
        row["subs"] = ",".join(info["subs"])
    except ProbeError as e:
        row["error"] = str(e)
    db.ex("""INSERT INTO files(path,root,size,mtime,codec,pix_fmt,bit_depth,width,height,duration,bitrate,
                               audio,subs,probed_at,error)
             VALUES(:path,:root,:size,:mtime,:codec,:pix_fmt,:bit_depth,:width,:height,:duration,:bitrate,
                    :audio,:subs,:probed_at,:error)
             ON CONFLICT(path) DO UPDATE SET root=excluded.root,size=excluded.size,mtime=excluded.mtime,
               codec=excluded.codec,pix_fmt=excluded.pix_fmt,bit_depth=excluded.bit_depth,width=excluded.width,
               height=excluded.height,duration=excluded.duration,bitrate=excluded.bitrate,audio=excluded.audio,
               subs=excluded.subs,probed_at=excluded.probed_at,error=excluded.error""", row)
    return row


def scan(settings: dict | None = None) -> dict:
    settings = settings or db.get_settings()
    exts = {e.lower() for e in settings["video_exts"]}
    stats = {"seen": 0, "probed": 0, "removed": 0, "queued": 0, "errors": 0, "started": time.time()}
    db.set_state("scan", {"running": True, **stats})

    known = {r["path"]: r for r in db.q("SELECT path, size, mtime FROM files")}
    seen: set[str] = set()
    scanned_roots = []
    for root in settings["library_roots"]:
        if not os.path.isdir(root):
            log.warning("library folder %s does not exist (NAS not mounted?)", root)
            continue
        scanned_roots.append(root.rstrip("/") + "/")
        for path in iter_videos(root, exts):
            seen.add(path)
            stats["seen"] += 1
            try:
                st = os.stat(path)
            except OSError:
                continue
            k = known.get(path)
            if k and k["size"] == st.st_size and abs((k["mtime"] or 0) - st.st_mtime) < 1:
                continue
            row = upsert_file(path, root, st)
            stats["probed"] += 1
            if row["error"]:
                stats["errors"] += 1
            elif settings["auto_queue"] and is_candidate(row, settings):
                if queue_paths([path]):
                    stats["queued"] += 1
            if stats["probed"] % 10 == 0:
                db.set_state("scan", {"running": True, "current": path, **stats})

    # forget files that vanished from roots we could actually read
    for path in set(known) - seen:
        if any(path.startswith(r) for r in scanned_roots) or not any(
                path.startswith(r.rstrip("/") + "/") for r in settings["library_roots"]):
            db.ex("DELETE FROM files WHERE path=?", (path,))
            stats["removed"] += 1

    stats["finished"] = time.time()
    db.set_state("scan", {"running": False, **stats})
    db.set_state("last_scan", stats["finished"])
    log.info("scan done: %s", stats)
    return stats


def queue_paths(paths: list[str], priority: int = 0) -> int:
    added = 0
    for p in paths:
        busy = db.q1("SELECT id FROM jobs WHERE path=? AND status IN ('queued','running','paused','canceling')", (p,))
        if busy:
            continue
        db.ex("INSERT INTO jobs(path,status,priority,created) VALUES(?,?,?,?)", (p, "queued", priority, time.time()))
        added += 1
    return added
