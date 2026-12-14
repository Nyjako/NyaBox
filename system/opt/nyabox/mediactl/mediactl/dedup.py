"""Finds duplicate copies of the same video across all library folders.

Four signals, cheapest first - each later one only looks at files the earlier ones didn't already
cover (see run_dedup_scan):
  * folder: two folders anywhere in the library with the same normalized name and the same number
    of files - presumed to be one show backed up in a second place without even opening a file
  * exact: byte-identical files (hash files that collide on size, flag the ones that collide on
    hash too)
  * name: same normalized title + close enough duration, anywhere in the library (different
    folders, different library roots) - catches re-encodes/different-quality copies that aren't
    byte-identical
  * visual: files with no usable name match but a close enough duration get a handful of sampled
    frames compared with ffmpeg's own SSIM filter - the slowest, most expensive check, so it only
    runs on whatever's left after the cheaper three have already claimed their matches, and skips
    any duration cluster too large to be worth comparing pairwise (see _MAX_VISUAL_CLUSTER)

Runs on its own schedule (dedup_scan_interval_hours), separate from the regular library scan:
hashing/comparing a whole NAS library is much heavier than probing codec/bitrate, so it needs a
slower cadence and must never block encoding or the regular scan.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
import time
from typing import Callable

from . import db
from .scanner import normalized_kbps

log = logging.getLogger("mediactl.dedup")

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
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


def quality_score(f: dict) -> tuple[int, float]:
    """Comparable quality key for one file: resolution first, then normalized bitrate (same scale
    the Library view and encoder use) as a tiebreak. Higher is better."""
    pixels = (f.get("width") or 0) * (f.get("height") or 0)
    kbps = normalized_kbps(f.get("bitrate") or 0, f.get("width") or 1, f.get("height") or 1,
                            f.get("fps"), f.get("codec"))
    return (pixels, kbps)


def recommend_best(files: list[dict]) -> str | None:
    """Which member of a duplicate group looks like the best quality to keep. Only a suggestion -
    the UI always has the user pick, nothing acts on this by itself."""
    return max(files, key=quality_score)["path"] if files else None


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


def _is_ancestor_or_same(a: str, b: str) -> bool:
    return a == b or b.startswith(a + "/") or a.startswith(b + "/")


def _normalize_folder_name(path: str) -> str:
    """Folder-name key for find_folder_duplicates - deliberately lighter-touch than
    normalize_name(): a folder stands for a whole show, so stripping bracketed suffixes or
    quality/release noise words (fine for one episode's filename) risks erasing a distinction a
    human gave it on purpose - a season number, a translator/release variant - rather than actual
    noise. Only case and separator differences are treated as insignificant.

    Also, unlike normalize_name(), this never runs os.path.splitext: a folder has no real
    extension, but plenty of anime titles contain a literal period as part of the title itself
    (e.g. "Komi-san wa, Komyushou Desu."), and splitext would treat whatever comes after that
    period - including a trailing season number - as a bogus "extension" and silently drop it,
    merging two different seasons' folders into the same key."""
    stem = os.path.basename(path.rstrip("/"))
    stem = re.sub(r"[._]+", " ", stem)
    return re.sub(r"\s+", " ", stem).strip().lower()


def find_folder_duplicates(progress: Callable[[int, int], None] | None = None) -> int:
    """Whole-folder duplicates: two folders anywhere in the library with the same normalized name
    (see _normalize_folder_name) and exactly the same number of files are presumed to be the same
    show backed up in a second (or third) place - cheaper and far more robust than per-episode
    name/duration/visual matching for a library organized as one folder per show, and runs first
    so the slower per-file passes can skip everything it already covers (see run_dedup_scan).
    Like every other pass here, this only ever produces a suggestion a human reviews before
    anything is moved or deleted - a same-named folder that happens to have the same episode
    count by coincidence just means one unnecessary group to dismiss, never a wrong file silently
    acted on."""
    busy = _busy_paths()
    by_dir: dict[str, list[str]] = {}
    for r in db.q("SELECT path FROM files"):
        if r["path"] in busy:
            continue
        by_dir.setdefault(os.path.dirname(r["path"]), []).append(r["path"])

    by_name: dict[str, list[str]] = {}
    for d in by_dir:
        key = _normalize_folder_name(d)
        if len(key) >= 3:
            by_name.setdefault(key, []).append(d)

    if progress:
        progress(0, len(by_name))
    found = 0
    for checked, candidates in enumerate(by_name.values(), 1):
        if progress and checked % 5 == 0:
            progress(checked, len(by_name))
        # Folders nested inside one another (a show's own "Extras" subfolder, say) never count as
        # a second copy of their own parent.
        candidates = [d for d in candidates
                      if not any(other != d and _is_ancestor_or_same(d, other) for other in candidates)]
        if len(candidates) < 2:
            continue
        parent = list(range(len(candidates)))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for i in range(len(candidates)):
            for j in range(i + 1, len(candidates)):
                if len(by_dir[candidates[i]]) == len(by_dir[candidates[j]]):
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[ri] = rj
        components: dict[int, list[int]] = {}
        for idx in range(len(candidates)):
            components.setdefault(find(idx), []).append(idx)
        for members in components.values():
            if len(members) < 2:
                continue
            paths = [p for idx in members for p in by_dir[candidates[idx]]]
            if _record_group("folder", paths):
                found += 1
    if progress:
        progress(len(by_name), len(by_name))
    return found


def find_exact_duplicates(progress: Callable[[int, int], None] | None = None,
                           exclude: set[str] | None = None) -> int:
    """Group files already in the library (the regular scan's results - this never walks the
    filesystem or re-probes anything itself) by size (cheap), hash the ones that collide, and
    record any that come out byte-identical. Returns how many groups were found. `exclude` is
    normally whatever find_folder_duplicates already matched this scan - no point re-hashing a
    whole folder's files to confirm something a folder-level match already settled."""
    busy = _busy_paths()
    exclude = exclude or set()
    rows = [r for r in db.q("SELECT path, size, content_hash FROM files")
            if r["path"] not in busy and r["path"] not in exclude and r["size"]]
    by_size: dict[int, list[dict]] = {}
    for r in rows:
        by_size.setdefault(r["size"], []).append(r)
    total = sum(len(g) for g in by_size.values() if len(g) > 1)
    done = 0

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
                    done += 1
                    continue
                db.ex("UPDATE files SET content_hash=? WHERE path=?", (h, r["path"]))
            by_hash.setdefault(h, []).append(r["path"])
            done += 1
            if progress and done % 5 == 0:
                progress(done, total)
        for paths in by_hash.values():
            if len(paths) > 1 and _record_group("exact", paths):
                found += 1
    if progress:
        progress(done, total)
    return found


_DURATION_TOLERANCE_PCT = 0.02
_DURATION_TOLERANCE_FLOOR_S = 3.0


def find_name_duplicates(progress: Callable[[int, int], None] | None = None,
                          exclude: set[str] | None = None) -> int:
    """Group files with the same normalized name anywhere in the library, split into clusters
    whose durations are all close to their neighbour's (catches different-quality copies of the
    same episode/movie; requiring duration closeness on top of the name match is what keeps two
    unrelated files that happen to share a generic title from being flagged). Pure in-memory over
    what the regular scan already found - no filesystem access of its own. `exclude` is normally
    whatever find_folder_duplicates already matched this scan."""
    busy = _busy_paths()
    exclude = exclude or set()
    rows = [r for r in db.q("SELECT path, duration FROM files")
            if r["path"] not in busy and r["path"] not in exclude and r["duration"]]
    if progress:
        progress(0, len(rows))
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
            # Tolerance is measured from the cluster's first (anchor) member, not its last - a
            # chain of durations each one tolerance-step apart from its neighbour (common with
            # many near-identical episode lengths) would otherwise drift the cluster's effective
            # duration window arbitrarily far from where it started, one small step at a time.
            tol = max(_DURATION_TOLERANCE_FLOOR_S, cluster[0]["duration"] * _DURATION_TOLERANCE_PCT)
            if abs(r["duration"] - cluster[0]["duration"]) <= tol:
                cluster.append(r)
                continue
            if len(cluster) > 1 and _record_group("name", [c["path"] for c in cluster]):
                found += 1
            cluster = [r]
        if len(cluster) > 1 and _record_group("name", [c["path"] for c in cluster]):
            found += 1
    if progress:
        progress(len(rows), len(rows))
    return found


VISUAL_SIMILARITY_THRESHOLD = 90.0  # average SSIM %, below which two files are treated as unrelated
# A same-duration cluster this big is almost certainly a generic episode-length coincidence (lots
# of unrelated ~24-minute anime episodes land within a few seconds of each other) rather than real
# duplicates - comparing every pair would be a few hundred ffmpeg calls at best, tens of millions at
# worst, for a group that was never going to turn out to be duplicates anyway.
_MAX_VISUAL_CLUSTER = 60
# Proportional timestamps - work regardless of the two files' durations/frame rates differing.
# Split in two: a couple of cheap QUICK points are always sampled first, and the pricier EXTRA
# points only get probed when those already look like a plausible match - most pairs in a library
# are unrelated, so this turns what used to be 5 ffmpeg calls per pair into 2 for the common case.
_QUICK_FRACTIONS = (0.3, 0.7)
_EXTRA_FRACTIONS = (0.15, 0.5, 0.85)
_QUICK_MARGIN = 10.0  # allowance below the real threshold before bothering with the full sample
_SSIM_RE = re.compile(r"All:([\d.]+)")


def _frame_ssim(path_a: str, t_a: float, path_b: str, t_b: float, timeout: int = 30) -> float | None:
    """SSIM (0-1) between one frame of each file at its own given timestamp - scaled down and
    grayscaled first so resolution/color differences between encodes don't skew the comparison."""
    # Deliberately not "-v error": the ssim filter prints its "All:" score at info level, which
    # that would silently swallow.
    cmd = [FFMPEG, "-nostdin", "-hide_banner",
           "-ss", f"{t_a:.2f}", "-i", path_a, "-ss", f"{t_b:.2f}", "-i", path_b,
           "-lavfi", "[0:v]scale=160:90,format=gray[a];[1:v]scale=160:90,format=gray[b];[a][b]ssim",
           "-f", "null", "-frames:v", "1", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("ssim compare of %s vs %s failed: %s", path_a, path_b, e)
        return None
    m = _SSIM_RE.search(out.stderr)
    return float(m.group(1)) if m else None


def frame_similarity(path_a: str, duration_a: float, path_b: str, duration_b: float,
                      threshold: float = VISUAL_SIMILARITY_THRESHOLD) -> float | None:
    """Average SSIM across a handful of sample points, as a 0-100 percentage - or None if ffmpeg
    couldn't produce a score at any sample point (unreadable file, timeout, ...).

    Checks the cheap QUICK points first; only pays for the EXTRA ones when the quick points already
    look close enough to `threshold` (minus a margin, so a pair that would end up matching isn't
    rejected over one unlucky sample point) to be worth confirming with the full set."""
    scores = []
    for frac in _QUICK_FRACTIONS:
        s = _frame_ssim(path_a, duration_a * frac, path_b, duration_b * frac)
        if s is not None:
            scores.append(s)
    if not scores or sum(scores) / len(scores) * 100 < threshold - _QUICK_MARGIN:
        return sum(scores) / len(scores) * 100 if scores else None
    for frac in _EXTRA_FRACTIONS:
        s = _frame_ssim(path_a, duration_a * frac, path_b, duration_b * frac)
        if s is not None:
            scores.append(s)
    return sum(scores) / len(scores) * 100 if scores else None


def _match_cluster_visually(cluster: list[dict], threshold: float = VISUAL_SIMILARITY_THRESHOLD,
                             on_pair: Callable[[], None] | None = None) -> int:
    """Pairwise-compares every file in a duration cluster, unions pairs over the similarity
    threshold into connected components (a transitive match: A~B and B~C groups all three even if
    A and C weren't compared directly... they will have been, since every pair in a cluster is
    compared, but this also tolerates one borderline pair that individually just missed), and
    records each resulting component of 2+ files as one group."""
    n = len(cluster)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    scores: dict[tuple[int, int], float] = {}
    for a in range(n):
        for b in range(a + 1, n):
            s = frame_similarity(cluster[a]["path"], cluster[a]["duration"], cluster[b]["path"], cluster[b]["duration"],
                                  threshold=threshold)
            if on_pair:
                on_pair()
            if s is None:
                continue
            scores[(a, b)] = s
            if s >= threshold:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[ra] = rb

    components: dict[int, list[int]] = {}
    for idx in range(n):
        components.setdefault(find(idx), []).append(idx)

    found = 0
    for members in components.values():
        if len(members) < 2:
            continue
        pair_scores = [scores[(a, b)] for a in members for b in members if a < b and (a, b) in scores]
        confidence = sum(pair_scores) / len(pair_scores) if pair_scores else None
        if _record_group("visual", [cluster[i]["path"] for i in members], confidence):
            found += 1
    return found


def find_visual_duplicates(exclude: set[str] | None = None, threshold: float = VISUAL_SIMILARITY_THRESHOLD,
                            progress: Callable[[int, int], None] | None = None) -> int:
    """Frame-similarity comparison for files with no usable name match. `exclude` is normally
    every path the exact/name passes already matched this scan - no point running the slowest,
    most expensive check on files already resolved by a cheaper one. Pairs scoring below
    `threshold` are simply never grouped - never shown, never acted on."""
    busy = _busy_paths()
    exclude = exclude or set()
    rows = [r for r in db.q("SELECT path, duration FROM files")
            if r["path"] not in busy and r["path"] not in exclude and r["duration"]]
    rows.sort(key=lambda r: r["duration"])

    clusters: list[list[dict]] = []
    cluster: list[dict] = []
    for r in rows:
        if cluster:
            # Measured from the cluster's first (anchor) member - see find_name_duplicates for
            # why chaining off the last member instead lets duration drift unboundedly and can
            # merge most of a large library into one cluster.
            tol = max(_DURATION_TOLERANCE_FLOOR_S, cluster[0]["duration"] * _DURATION_TOLERANCE_PCT)
            if r["duration"] - cluster[0]["duration"] > tol:
                if len(cluster) > 1:
                    clusters.append(cluster)
                cluster = []
        cluster.append(r)
    if len(cluster) > 1:
        clusters.append(cluster)

    for c in clusters:
        if len(c) > _MAX_VISUAL_CLUSTER:
            log.warning("dedup: skipping a duration cluster of %d files around %.0fs - too generic to "
                        "visually compare pairwise", len(c), c[0]["duration"])
    clusters = [c for c in clusters if len(c) <= _MAX_VISUAL_CLUSTER]

    total_pairs = sum(len(c) * (len(c) - 1) // 2 for c in clusters)
    done = 0

    def on_pair() -> None:
        nonlocal done
        done += 1
        if progress:
            progress(done, total_pairs)

    if progress:
        progress(0, total_pairs)
    found = 0
    for c in clusters:
        found += _match_cluster_visually(c, threshold=threshold, on_pair=on_pair)
    return found


def run_dedup_scan(settings: dict | None = None, force: bool = False) -> dict:
    """Clears out the previous run's (unresolved, non-dismissed) groups and rebuilds them fresh -
    simpler and safer than trying to reconcile incremental changes, and cheap enough at a weekly
    cadence. Dismissed groups stay dismissed via dup_ignored regardless.

    `force` runs the scan even if dedup_scan_interval_hours is 0 (automatic scanning off) - set by
    the dashboard's manual "Scan now" button, as opposed to the worker's own periodic check."""
    settings = settings or db.get_settings()
    stats = {"started": time.time()}
    if force or settings.get("dedup_scan_interval_hours", 0) > 0:
        db.ex("DELETE FROM dup_members")
        db.ex("DELETE FROM dup_groups")

        def report(stage: str, checked: int, total: int) -> None:
            db.set_state("dedup_scan", {"running": True, "stage": stage, "checked": checked, "total": total})

        db.set_state("dedup_scan", {"running": True, "stage": "folder", "checked": 0, "total": 0})
        stats["folder"] = find_folder_duplicates(lambda c, t: report("folder", c, t))
        covered = {r["path"] for r in db.q("SELECT path FROM dup_members")}

        db.set_state("dedup_scan", {"running": True, "stage": "exact", "checked": 0, "total": 0})
        stats["exact"] = find_exact_duplicates(lambda c, t: report("exact", c, t), exclude=covered)
        stats["name"] = find_name_duplicates(lambda c, t: report("name", c, t), exclude=covered)
        covered = {r["path"] for r in db.q("SELECT path FROM dup_members")}
        threshold = settings.get("dedup_similarity_threshold", VISUAL_SIMILARITY_THRESHOLD)
        stats["visual"] = find_visual_duplicates(exclude=covered, threshold=threshold,
                                                 progress=lambda c, t: report("visual", c, t))
    stats["finished"] = time.time()
    db.set_state("last_dedup_scan", stats["finished"])
    db.set_state("dedup_scan", {"running": False, **stats})
    log.info("dedup scan done: %s", stats)
    return stats
