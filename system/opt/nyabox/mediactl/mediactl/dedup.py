"""Finds duplicate copies of the same video across all library folders.

Only exact, byte-identical matches so far (hash files that collide on size, flag the ones that
collide on hash too). Name-based matching across folders and frame-similarity comparison for
re-encoded duplicates are layered on top of this same scan in later work - both will record their
findings the same way, as rows in dup_groups/dup_members, so the review/resolve API and UI don't
need to change when they land.

Runs on its own schedule (dedup_scan_interval_hours), separate from the regular library scan:
hashing a whole NAS library is much heavier than probing codec/bitrate, so it needs a slower
cadence and must never block encoding or the regular scan.
"""
from __future__ import annotations

import hashlib
import logging
import time

from . import db

log = logging.getLogger("mediactl.dedup")

_HASH_CHUNK = 4 * 1024 * 1024


def file_hash(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_HASH_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def group_signature(paths: list[str]) -> str:
    """Stable identity for a set of member paths, used to remember a dismissed group across
    scans even though the paths/mtimes involved haven't changed."""
    return "|".join(sorted(paths))


def _busy_paths() -> set[str]:
    """Files mid-encode or queued right now - never flagged as duplicate candidates, since
    they're about to change (or already have a job that will handle them)."""
    return {r["path"] for r in db.q(
        "SELECT path FROM jobs WHERE status IN ('queued','running','paused','canceling')")}


def _record_group(kind: str, paths: list[str], confidence: float | None = None) -> bool:
    """Returns False (and records nothing) if this exact set of paths was previously dismissed."""
    if db.q1("SELECT 1 FROM dup_ignored WHERE key=?", (group_signature(paths),)):
        return False
    gid = db.ex("INSERT INTO dup_groups(kind, confidence, created) VALUES(?,?,?)", (kind, confidence, time.time()))
    for p in paths:
        db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, p))
    return True


def find_exact_duplicates() -> int:
    """Group files by size (cheap), hash the ones that collide, and record any that come out
    byte-identical. Returns how many groups were found."""
    busy = _busy_paths()
    rows = [r for r in db.q("SELECT path, size, content_hash FROM files") if r["path"] not in busy and r["size"]]
    by_size: dict[int, list[dict]] = {}
    for r in rows:
        by_size.setdefault(r["size"], []).append(r)

    found = 0
    for group in by_size.values():
        if len(group) < 2:
            continue
        by_hash: dict[str, list[str]] = {}
        for r in group:
            h = r["content_hash"]
            if not h:
                try:
                    h = file_hash(r["path"])
                except OSError as e:
                    log.warning("could not hash %s: %s", r["path"], e)
                    continue
                db.ex("UPDATE files SET content_hash=? WHERE path=?", (h, r["path"]))
            by_hash.setdefault(h, []).append(r["path"])
        for paths in by_hash.values():
            if len(paths) > 1 and _record_group("exact", paths):
                found += 1
    return found


def run_dedup_scan(settings: dict | None = None) -> dict:
    """Clears out the previous run's (unresolved, non-dismissed) groups and rebuilds them fresh -
    simpler and safer than trying to reconcile incremental changes, and cheap enough at a weekly
    cadence. Dismissed groups stay dismissed via dup_ignored regardless."""
    settings = settings or db.get_settings()
    stats = {"started": time.time()}
    if settings.get("dedup_scan_interval_hours", 0) > 0:
        db.ex("DELETE FROM dup_members")
        db.ex("DELETE FROM dup_groups")
        stats["exact"] = find_exact_duplicates()
    stats["finished"] = time.time()
    db.set_state("last_dedup_scan", stats["finished"])
    log.info("dedup scan done: %s", stats)
    return stats
