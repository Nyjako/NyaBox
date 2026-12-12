"""Finds duplicate copies of the same video across all library folders.

Two signals so far:
  * exact: byte-identical files (hash files that collide on size, flag the ones that collide on
    hash too)
  * name: same normalized title + close enough duration, anywhere in the library (different
    folders, different library roots) - catches re-encodes/different-quality copies that aren't
    byte-identical

Frame-similarity comparison for re-encodes that don't even share a recognizable name is layered on
top of this same scan in later work - it'll record its findings the same way, as rows in
dup_groups/dup_members, so the review/resolve API and UI don't need to change when it lands.

Runs on its own schedule (dedup_scan_interval_hours), separate from the regular library scan:
hashing/comparing a whole NAS library is much heavier than probing codec/bitrate, so it needs a
slower cadence and must never block encoding or the regular scan.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time

from . import db
from .scanner import normalized_kbps

log = logging.getLogger("mediactl.dedup")

_HASH_CHUNK = 4 * 1024 * 1024

# Scene/release noise stripped before comparing names - deliberately conservative (an unrecognized
# release-group tag just means a pair goes unmatched, never a wrong match) since everything found
# this way is only ever acted on after a human picks which copy to keep.
_BRACKETED = re.compile(r"[\[(][^\])]*[\])]")
_NOISE_WORDS = {
    "1080p", "720p", "480p", "2160p", "4k", "uhd", "hdr", "hdr10", "hdr10plus", "dv", "dolby",
    "vision", "x264", "x265", "h264", "h265", "hevc", "avc", "av1", "vp9", "10bit", "8bit",
    "bluray", "blu", "ray", "bdrip", "brrip", "webrip", "web", "webdl", "dl", "dvdrip", "dvd",
    "hdtv", "remux", "proper", "repack", "internal", "uncensored", "dual", "multi", "audio",
    "sub", "subs", "subbed", "dubbed", "dub", "aac", "ac3", "eac3", "dts", "flac", "opus", "truehd",
    "atmos", "mkv", "mp4",
}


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


def normalize_name(path: str) -> str:
    """A rough, best-effort title key for matching possible duplicates by name across the whole
    library. Deliberately simple: strip bracketed/parenthesized release tags and known quality/
    codec/source noise words, keep everything else (including season/episode and year numbers,
    which is what keeps different episodes of the same show from colliding into one key)."""
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = _BRACKETED.sub(" ", stem)
    stem = re.sub(r"[._]+", " ", stem)
    words = [w.lower() for w in re.split(r"[\s-]+", stem) if w]
    words = [w for w in words if w not in _NOISE_WORDS]
    return " ".join(words)


def recommend_best(files: list[dict]) -> str | None:
    """Which member of a duplicate group looks like the best quality to keep, by resolution first
    and normalized bitrate (same scale the Library view and encoder use) as a tiebreak. Only a
    suggestion - the UI always has the user pick, nothing acts on this by itself."""
    def score(f: dict) -> tuple[int, float]:
        pixels = (f.get("width") or 0) * (f.get("height") or 0)
        kbps = normalized_kbps(f.get("bitrate") or 0, f.get("width") or 1, f.get("height") or 1,
                                f.get("fps"), f.get("codec"))
        return (pixels, kbps)
    return max(files, key=score)["path"] if files else None


def _busy_paths() -> set[str]:
    """Files mid-encode or queued right now - never flagged as duplicate candidates, since
    they're about to change (or already have a job that will handle them)."""
    return {r["path"] for r in db.q(
        "SELECT path FROM jobs WHERE status IN ('queued','running','paused','canceling')")}


def _signature_exists(sig: str) -> bool:
    """True if some other detection pass already recorded this exact set of paths this scan -
    no point showing the same files twice under two different "kind" labels."""
    for g in db.q("SELECT id FROM dup_groups"):
        members = [r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (g["id"],))]
        if group_signature(members) == sig:
            return True
    return False


def _record_group(kind: str, paths: list[str], confidence: float | None = None) -> bool:
    """Returns False (and records nothing) if this exact set of paths was previously dismissed, or
    already recorded by another detection pass this same scan."""
    sig = group_signature(paths)
    if db.q1("SELECT 1 FROM dup_ignored WHERE key=?", (sig,)) or _signature_exists(sig):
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


_DURATION_TOLERANCE_PCT = 0.02
_DURATION_TOLERANCE_FLOOR_S = 3.0


def find_name_duplicates() -> int:
    """Group files with the same normalized name anywhere in the library, split into clusters
    whose durations are all close to their neighbour's (catches different-quality copies of the
    same episode/movie; requiring duration closeness on top of the name match is what keeps two
    unrelated files that happen to share a generic title from being flagged)."""
    busy = _busy_paths()
    rows = [r for r in db.q("SELECT path, duration FROM files") if r["path"] not in busy and r["duration"]]
    by_key: dict[str, list[dict]] = {}
    for r in rows:
        key = normalize_name(r["path"])
        if len(key) >= 3:  # too short to mean anything (e.g. everything stripped as noise)
            by_key.setdefault(key, []).append(r)

    found = 0
    for group in by_key.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda r: r["duration"])
        cluster = [group[0]]
        for r in group[1:]:
            tol = max(_DURATION_TOLERANCE_FLOOR_S, cluster[-1]["duration"] * _DURATION_TOLERANCE_PCT)
            if abs(r["duration"] - cluster[-1]["duration"]) <= tol:
                cluster.append(r)
                continue
            if len(cluster) > 1 and _record_group("name", [c["path"] for c in cluster]):
                found += 1
            cluster = [r]
        if len(cluster) > 1 and _record_group("name", [c["path"] for c in cluster]):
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
        stats["name"] = find_name_duplicates()
    stats["finished"] = time.time()
    db.set_state("last_dedup_scan", stats["finished"])
    log.info("dedup scan done: %s", stats)
    return stats
