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


def _is_hidden_dir(path: str) -> bool:
    name = os.path.basename(path)
    return name.startswith((".", "@")) or name == "#recycle"


def find_empty_dirs(roots: list[str]) -> list[str]:
    """Folders anywhere under a library root with nothing left in them - not just directly empty,
    but also one that only contains other now-empty folders (the common leftover after moving or
    deleting the last episode out of a season/show folder). A library root itself is never flagged
    even if it's empty - there's nothing useful to do about deleting that. Hidden/metadata dirs
    (same ones iter_videos skips) are never flagged themselves, and don't count as "real" content
    that would keep their parent from being flagged - os.walk's dirnames-pruning trick only works
    topdown, so this walks bottom-up and just skips/ignores them by name instead."""
    empty: set[str] = set()
    result: list[str] = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        root = root.rstrip("/")
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False, topdown=False):
            if dirpath == root or _is_hidden_dir(dirpath):
                continue
            real_dirnames = [d for d in dirnames if not _is_hidden_dir(d)]
            if not filenames and all(os.path.join(dirpath, d) in empty for d in real_dirnames):
                empty.add(dirpath)
                result.append(dirpath)
    return sorted(result)


# Reference point the "efficient" threshold is expressed in: h264 at 1080p24. Resolution and
# frame rate requirements scale sub-linearly with bits (per-title-encoding is well established on
# this), hence the fractional exponents rather than a straight ratio.
REF_W, REF_H, REF_FPS = 1920, 1080, 24
PIXEL_EXP, FPS_EXP = 0.75, 0.5
# Bits needed relative to h264 for similar visual quality (rough). hevc/av1 never reach this
# function in practice - skip_codecs already excludes them earlier in is_candidate - kept here so
# this stays correct if that list is ever edited.
CODEC_FACTOR = {"h264": 1.0, "hevc": 0.6, "av1": 0.5, "vp9": 0.65, "mpeg4": 1.5, "mpeg2video": 2.0}


def normalized_kbps(bitrate: float, width: int, height: int, fps: float | None, codec: str | None) -> float:
    """`bitrate` expressed on a common h264-at-1080p24 scale, correcting for this file's actual
    resolution, frame rate and source codec efficiency - so files of different shapes can be
    compared against one fixed threshold fairly."""
    fps = min(max(fps or REF_FPS, 10), 60)  # clamp slideshows / weird VFR outliers
    pix_ratio = (REF_W * REF_H) / (width * height)
    fps_ratio = REF_FPS / fps
    return (bitrate / 1000) * pix_ratio ** PIXEL_EXP * fps_ratio ** FPS_EXP / CODEC_FACTOR.get(codec or "", 1.0)


def is_already_efficient(row: dict, settings: dict) -> bool:
    """True if the file's bitrate, normalized for resolution/fps/codec, is already at or below the
    configured target - re-encoding a file like that would not meaningfully shrink it (e.g. a
    23-minute 1080p episode already sitting at 300 MB has nothing worth saving)."""
    threshold = settings.get("skip_efficient_kbps_1080p") or 0
    if threshold <= 0:
        return False
    w, h, bitrate = row.get("width"), row.get("height"), row.get("bitrate")
    if not w or not h or not bitrate:
        return False
    return normalized_kbps(bitrate, w, h, row.get("fps"), row.get("codec")) <= threshold


def is_candidate(row: dict, settings: dict) -> bool:
    return bool(
        row.get("codec")
        and not row.get("error")
        and row["codec"] not in settings["skip_codecs"]
        and (row.get("size") or 0) >= settings["min_size_mb"] * 1024 * 1024
        and not row.get("note")  # "no gain (..)" or "restored by you"
        and not is_already_efficient(row, settings)
    )


def upsert_file(path: str, root: str, st: os.stat_result) -> dict:
    row = {"path": path, "root": root, "size": st.st_size, "mtime": st.st_mtime, "probed_at": time.time(),
           "codec": None, "pix_fmt": None, "bit_depth": None, "width": None, "height": None,
           "duration": None, "bitrate": None, "fps": None, "audio": None, "subs": None, "error": None}
    try:
        info = probe(path)
        row.update({k: info[k] for k in
                    ("codec", "pix_fmt", "bit_depth", "width", "height", "duration", "bitrate", "fps")})
        row["audio"] = ",".join(info["audio"])
        row["subs"] = ",".join(info["subs"])
    except ProbeError as e:
        row["error"] = str(e)
    db.ex("""INSERT INTO files(path,root,size,mtime,codec,pix_fmt,bit_depth,width,height,duration,bitrate,
                               fps,audio,subs,probed_at,error)
             VALUES(:path,:root,:size,:mtime,:codec,:pix_fmt,:bit_depth,:width,:height,:duration,:bitrate,
                    :fps,:audio,:subs,:probed_at,:error)
             ON CONFLICT(path) DO UPDATE SET root=excluded.root,size=excluded.size,mtime=excluded.mtime,
               codec=excluded.codec,pix_fmt=excluded.pix_fmt,bit_depth=excluded.bit_depth,width=excluded.width,
               height=excluded.height,duration=excluded.duration,bitrate=excluded.bitrate,fps=excluded.fps,
               audio=excluded.audio,subs=excluded.subs,probed_at=excluded.probed_at,error=excluded.error,
               content_hash=NULL,phash=NULL""", row)  # only reached when size/mtime actually changed - old hashes no longer valid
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


# The flat 50% guess used before any job has ever completed - replaced by the real average as
# soon as there's history to learn from.
DEFAULT_SAVINGS_RATIO = 0.5


def savings_ratio() -> float:
    """Average fraction of size saved by completed encodes so far (e.g. 0.4 = 40% smaller on
    average), or the default guess if nothing has completed yet. Used to estimate how much a
    still-queued candidate is likely to save, both in the dashboard's stats and the Library view."""
    row = db.q1("SELECT AVG(1.0 - CAST(size_after AS REAL) / size_before) r "
                "FROM jobs WHERE status='done' AND size_before > 0")
    r = row["r"] if row else None
    return r if r is not None else DEFAULT_SAVINGS_RATIO


def queue_paths(paths: list[str], priority: int = 0) -> int:
    added = 0
    for p in paths:
        busy = db.q1("SELECT id FROM jobs WHERE path=? AND status IN ('queued','running','paused','canceling')", (p,))
        if busy:
            continue
        db.ex("INSERT INTO jobs(path,status,priority,created) VALUES(?,?,?,?)", (p, "queued", priority, time.time()))
        added += 1
    return added
