"""Finds duplicate copies of the same video across all library folders, and single misplaced files
that don't belong to any duplicate at all (see find_stray_episodes).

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
    runs on whatever's left after the cheaper three have already claimed their matches. A duration
    cluster small enough gets every pair compared directly; a cluster too large for that (see
    _MAX_VISUAL_CLUSTER - a single very common episode length can mean thousands of otherwise
    unrelated files) is instead fingerprinted per file and only the resulting candidate pairs are
    compared - see _fingerprint_candidates. Every pair's score, once computed, is cached in
    dup_pair_scores (keyed to each file's own size/mtime) - see _cached_pair_score - so a scan that
    keeps getting interrupted partway through a big cluster (see run_dedup_scan/should_yield) picks
    up where it left off instead of re-running the same ffmpeg comparisons over and over

Runs on its own schedule (dedup_scan_interval_hours), separate from the regular library scan:
hashing/comparing a whole NAS library is much heavier than probing codec/bitrate, so it needs a
slower cadence and must never block encoding or the regular scan.
"""
from __future__ import annotations

import concurrent.futures as cf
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


def busy_paths() -> set[str]:
    """Files mid-encode or queued right now - never flagged as duplicate candidates, since
    they're about to change (or already have a job that will handle them). Also re-checked by
    web.py right before actually resolving/moving a file - it's one thing to exclude a busy file
    when first looking for duplicates, another for it to stay excluded if it only became busy
    (queued for encoding) sometime between that scan and a human getting around to clicking
    Resolve."""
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


def under_excluded_dir(path: str, excluded_dirs: list[str] | None) -> bool:
    """True if `path` sits at or under any of `excluded_dirs` - settings["dedup_excluded_dirs"],
    folders no scan may flag and no resolve/move may touch (see web.py's add/remove endpoints).
    Shared with web.py so a scan's own notion of "excluded" always matches what the dashboard
    already hid/blocked."""
    for d in excluded_dirs or ():
        d = d.rstrip("/")
        if path == d or path.startswith(d + "/"):
            return True
    return False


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


def find_folder_duplicates(progress: Callable[[int, int], None] | None = None,
                            excluded_dirs: list[str] | None = None) -> int:
    """Whole-folder duplicates: two folders anywhere in the library with the same normalized name
    (see _normalize_folder_name) and exactly the same number of files are presumed to be the same
    show backed up in a second (or third) place - cheaper and far more robust than per-episode
    name/duration/visual matching for a library organized as one folder per show, and runs first
    so the slower per-file passes can skip everything it already covers (see run_dedup_scan).

    Once two (or more) folders look like a match, their files are still paired up one episode at a
    time by normalized file name (same idea as find_name_duplicates) and recorded as one group PER
    episode - not one giant group for the whole folder. A folder match is a stack of N distinct
    episodes that each happen to have a second copy, not N interchangeable copies of each other;
    lumping them into a single group would mean "keep" could only ever pick one file out of all of
    them, discarding the rest. A file with no same-named counterpart in the other folder (a rename,
    a one-off extra) is simply left out of this pass rather than guessed at.

    Like every other pass here, this only ever produces a suggestion a human reviews before
    anything is moved or deleted - a same-named folder that happens to have the same episode
    count by coincidence just means one unnecessary group to dismiss, never a wrong file silently
    acted on."""
    busy = busy_paths()
    by_dir: dict[str, list[str]] = {}
    for r in db.q("SELECT path FROM files"):
        if r["path"] in busy or under_excluded_dir(r["path"], excluded_dirs):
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
            by_file_key: dict[str, list[str]] = {}
            for idx in members:
                for p in by_dir[candidates[idx]]:
                    key = normalize_name(p)
                    if key:
                        by_file_key.setdefault(key, []).append(p)
            for paths in by_file_key.values():
                if len(paths) > 1 and _record_group("folder", paths):
                    found += 1
    if progress:
        progress(len(by_name), len(by_name))
    return found


def _title_prefix_match(file_key: str, folder_key: str) -> bool:
    """True if `file_key` (a normalized file name) starts with `folder_key` (a normalized folder
    name) at a word boundary - not just a character prefix, which would wrongly match e.g. a file
    for "Yurucamp" against a folder named "Yuru" just because one string starts with the other."""
    return file_key == folder_key or file_key.startswith(folder_key + " ")


def find_stray_episodes(progress: Callable[[int, int], None] | None = None,
                         excluded_dirs: list[str] | None = None) -> int:
    """A single loose file whose name matches a show that otherwise lives together in one other
    folder - normally because it was downloaded straight into a staging/"to watch" folder (or
    anywhere else) and never got filed away with the rest of its show. Judged purely by path and
    file name, the same cheap signal as find_folder_duplicates, so this is one of the fast passes.
    Unlike the dup_* tables, a stray isn't a duplicate of anything to pick between - it's presumed
    simply misplaced, so it gets its own stray_files table and a plain "move it home" action (see
    web.py) rather than the trash-the-rest semantics duplicate groups have."""
    busy = busy_paths()
    by_dir: dict[str, list[str]] = {}
    for r in db.q("SELECT path FROM files"):
        if r["path"] in busy or under_excluded_dir(r["path"], excluded_dirs):
            continue
        by_dir.setdefault(os.path.dirname(r["path"]), []).append(r["path"])

    # A folder only counts as a believable "home" for a show once it holds more than one of its
    # episodes - a lone file's own folder is never itself a home (there's nothing there to compare
    # it against), which conveniently also keeps a folder from ever nominating itself as the
    # destination for its own lone file.
    homes: dict[str, list[str]] = {}
    for d, paths in by_dir.items():
        if len(paths) < 2:
            continue
        key = _normalize_folder_name(d)
        if len(key) >= 3:
            homes.setdefault(key, []).append(d)

    if progress:
        progress(0, len(by_dir))
    found = 0
    for checked, (d, paths) in enumerate(by_dir.items(), 1):
        if progress and checked % 5 == 0:
            progress(checked, len(by_dir))
        for p in paths:
            if db.q1("SELECT 1 FROM stray_ignored WHERE key=?", (p,)):
                continue
            file_key = normalize_name(p)
            if len(file_key) < 3:
                continue
            # The longest (most specific) matching home wins - a short, generic folder name could
            # otherwise coincidentally prefix-match a file that has nothing to do with it.
            matched_key = max((key for key in homes if _title_prefix_match(file_key, key)),
                               key=len, default=None)
            if matched_key is None:
                continue
            candidate_homes = [home for home in homes[matched_key]
                                if home != d and not _is_ancestor_or_same(d, home)]
            if not candidate_homes:
                continue
            # Another file in this SAME folder also matching this show means a second copy living
            # here together, not a lone straggler - that's find_folder_duplicates' or find_name_
            # duplicates' territory, not a simple "move it home".
            if any(other != p and _title_prefix_match(normalize_name(other), matched_key) for other in paths):
                continue
            home_dir = max(candidate_homes, key=lambda h: len(by_dir[h]))  # the most established copy
            db.ex("INSERT INTO stray_files(path, home_dir, created) VALUES(?,?,?)", (p, home_dir, time.time()))
            found += 1
    if progress:
        progress(len(by_dir), len(by_dir))
    return found


def find_exact_duplicates(progress: Callable[[int, int], None] | None = None,
                           exclude: set[str] | None = None, excluded_dirs: list[str] | None = None) -> int:
    """Group files already in the library (the regular scan's results - this never walks the
    filesystem or re-probes anything itself) by size (cheap), hash the ones that collide, and
    record any that come out byte-identical. Returns how many groups were found. `exclude` is
    normally whatever find_folder_duplicates already matched this scan - no point re-hashing a
    whole folder's files to confirm something a folder-level match already settled."""
    busy = busy_paths()
    exclude = exclude or set()
    rows = [r for r in db.q("SELECT path, size, content_hash FROM files")
            if r["path"] not in busy and r["path"] not in exclude and r["size"]
            and not under_excluded_dir(r["path"], excluded_dirs)]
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
                          exclude: set[str] | None = None, excluded_dirs: list[str] | None = None) -> int:
    """Group files with the same normalized name anywhere in the library, split into clusters
    whose durations are all close to their neighbour's (catches different-quality copies of the
    same episode/movie; requiring duration closeness on top of the name match is what keeps two
    unrelated files that happen to share a generic title from being flagged). Pure in-memory over
    what the regular scan already found - no filesystem access of its own. `exclude` is normally
    whatever find_folder_duplicates already matched this scan."""
    busy = busy_paths()
    exclude = exclude or set()
    rows = [r for r in db.q("SELECT path, duration FROM files")
            if r["path"] not in busy and r["path"] not in exclude and r["duration"]
            and not under_excluded_dir(r["path"], excluded_dirs)]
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
# Above this size, a duration cluster switches from comparing every pair directly to fingerprinting
# instead (see _match_cluster_visually_large) - comparing every pair would be a few hundred ffmpeg
# calls at best, tens of millions at worst, for a cluster this big (often just a generic episode-
# length coincidence: lots of unrelated ~24-minute anime episodes land within a few seconds of each
# other).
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


_HASH_SIZE = 8  # an 8x8 grayscale downsample -> a 64-bit average hash per sample frame
# The combined per-file fingerprint (one _HASH_SIZE**2-bit hash per _QUICK_FRACTIONS point) split
# into this many equal bit-slices for _fingerprint_candidates - see there for why.
_HASH_BANDS = 8


def _frame_ahash(path: str, t: float, timeout: int = 30) -> int | None:
    """64-bit "average hash" of one frame at `t`: downsample to an 8x8 grayscale image and set each
    bit to whether that pixel is brighter than the image's own mean. A classic, simple perceptual
    hash - two frames of visually similar content (the same scene re-encoded at a different
    resolution/quality) end up with hashes close in Hamming distance, even though the frames are
    never byte-identical."""
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-ss", f"{t:.2f}", "-i", path,
           "-vf", f"scale={_HASH_SIZE}:{_HASH_SIZE}:flags=area,format=gray", "-vframes", "1",
           "-f", "rawvideo", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("frame hash of %s failed: %s", path, e)
        return None
    pixels = out.stdout
    if out.returncode != 0 or len(pixels) != _HASH_SIZE * _HASH_SIZE:
        return None
    if max(pixels) - min(pixels) < 4:
        # A flat/solid frame (a black title card, a letterboxed bar, a loading screen) has no
        # texture to hash meaningfully - every pixel ties against the mean, so it would otherwise
        # always collapse to the same degenerate all-1s pattern regardless of the frame's actual
        # color, falsely "matching" any other flat frame in a completely unrelated file.
        return None
    avg = sum(pixels) / len(pixels)
    bits = 0
    for p in pixels:
        bits = (bits << 1) | (1 if p >= avg else 0)
    return bits


_FINGERPRINT_BITS = len(_QUICK_FRACTIONS) * _HASH_SIZE * _HASH_SIZE


def file_fingerprint(path: str, duration: float, timeout: int = 30) -> int | None:
    """Combined perceptual-hash fingerprint for a whole file: one _frame_ahash per
    _QUICK_FRACTIONS sample point (the same points frame_similarity checks first), concatenated
    into a single _FINGERPRINT_BITS-bit integer. None if any sample point couldn't be read."""
    bits = 0
    for frac in _QUICK_FRACTIONS:
        h = _frame_ahash(path, duration * frac, timeout)
        if h is None:
            return None
        bits = (bits << (_HASH_SIZE * _HASH_SIZE)) | h
    return bits


def _fingerprint_candidates(fingerprints: dict[int, int]) -> list[tuple[int, int]]:
    """Locality-sensitive-hashing-style candidate generation: splits each fingerprint into
    _HASH_BANDS equal bit-slices and pairs up any two files that share an EXACT band value in at
    least one slice. A real near-duplicate pair (a handful of bits differing anywhere across the
    whole fingerprint, from re-encoding noise) is overwhelmingly likely to still match exactly in
    at least one of the OTHER, unaffected slices - narrow enough bands make an accidental collision
    between two unrelated files rare, and the real SSIM check right after this filters out any that
    slip through anyway, same as it always has. This is what turns a duration cluster of thousands
    of files from an all-pairs O(n^2) comparison into one that's roughly linear in file count."""
    band_width = _FINGERPRINT_BITS // _HASH_BANDS
    band_mask = (1 << band_width) - 1
    buckets: dict[tuple[int, int], list[int]] = {}
    for idx, fp in fingerprints.items():
        for band in range(_HASH_BANDS):
            key = (band, (fp >> (band * band_width)) & band_mask)
            buckets.setdefault(key, []).append(idx)
    candidates: set[tuple[int, int]] = set()
    for members in buckets.values():
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                candidates.add((members[i], members[j]) if members[i] < members[j] else (members[j], members[i]))
    return sorted(candidates)


def _canonical_pair(path_a: str, size_a, mtime_a, path_b: str, size_b, mtime_b):
    """dup_pair_scores is keyed regardless of which file was passed as `a` vs `b` - a vs b and b vs
    a must land on the same row, so always store/look up under the lexicographically smaller path
    first."""
    if path_a <= path_b:
        return path_a, size_a, mtime_a, path_b, size_b, mtime_b
    return path_b, size_b, mtime_b, path_a, size_a, mtime_a


def _cached_pair_score(path_a: str, size_a, mtime_a, path_b: str, size_b, mtime_b,
                        threshold: float) -> float | None:
    """A previously computed frame_similarity score for this exact pair, still good as long as
    neither file's size/mtime has changed since and the same similarity threshold was used (a
    different threshold can sample a different number of frames - see frame_similarity's quick-
    reject). None means "not cached, go compute it" - never confused with a real 0% score."""
    a, sa, ma, b, sb, mb = _canonical_pair(path_a, size_a, mtime_a, path_b, size_b, mtime_b)
    row = db.q1("SELECT score FROM dup_pair_scores WHERE path_a=? AND path_b=? AND size_a IS ? AND "
                "mtime_a IS ? AND size_b IS ? AND mtime_b IS ? AND threshold IS ?",
                (a, b, sa, ma, sb, mb, threshold))
    return row["score"] if row else None


def _store_pair_score(path_a: str, size_a, mtime_a, path_b: str, size_b, mtime_b,
                       threshold: float, score: float) -> None:
    a, sa, ma, b, sb, mb = _canonical_pair(path_a, size_a, mtime_a, path_b, size_b, mtime_b)
    db.ex("INSERT INTO dup_pair_scores(path_a, path_b, size_a, mtime_a, size_b, mtime_b, threshold, "
          "score, checked) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(path_a, path_b) DO UPDATE SET "
          "size_a=excluded.size_a, mtime_a=excluded.mtime_a, size_b=excluded.size_b, "
          "mtime_b=excluded.mtime_b, threshold=excluded.threshold, score=excluded.score, "
          "checked=excluded.checked", (a, b, sa, ma, sb, mb, threshold, score, time.time()))


def _parallel_workers() -> int:
    """How many ffmpeg comparisons/fingerprints to run at once. Defaults to one less than all
    cores - this is CPU-bound subprocess work (SSIM/frame decode), so a scan that used to run
    single-threaded for a full day can now use the rest of the machine, while still leaving a
    core free for whatever else is running (the dashboard itself, an active encode).
    settings.dedup_parallel_workers overrides this with an explicit cap (0 = auto, the default)."""
    override = db.get_setting("dedup_parallel_workers")
    if override:
        return max(1, int(override))
    return max(1, (os.cpu_count() or 4) - 1)


def _parallel_map(fn: Callable, items: list, workers: int,
                   should_yield: Callable[[], bool] | None = None) -> tuple[list, bool]:
    """Runs fn(*item) for each item in `items` on a thread pool (CPU-bound subprocess calls, which
    release the GIL while ffmpeg itself is running, so threads - not processes - already get real
    parallelism here with none of multiprocessing's pickling/startup overhead). should_yield() is
    checked once per batch of `workers` items rather than per item - a thread pool already has a
    batch's worth in flight together, so that's the natural (and only meaningful) place to stop
    submitting more. Returns (results in the same order as `items`, whether it stopped early) -
    results past the stop point are omitted, same as a sequential loop breaking early would."""
    results = []
    yielded = False
    with cf.ThreadPoolExecutor(max_workers=min(workers, len(items)) or 1) as ex:
        for start in range(0, len(items), workers):
            if should_yield and should_yield():
                yielded = True
                break
            batch = items[start:start + workers]
            results.extend(ex.map(lambda item: fn(*item), batch))
    return results, yielded


def _match_cluster_visually(cluster: list[dict], threshold: float = VISUAL_SIMILARITY_THRESHOLD,
                             on_pair: Callable[[], None] | None = None,
                             pairs: list[tuple[int, int]] | None = None,
                             should_yield: Callable[[], bool] | None = None) -> tuple[int, bool]:
    """Compares pairs of files in a duration cluster, unions pairs over the similarity threshold
    into connected components (a transitive match: A~B and B~C groups all three even if A and C
    weren't compared directly), and records each resulting component of 2+ files as one group.
    Returns (groups found, whether it stopped early because should_yield() said to - see
    find_visual_duplicates).

    `pairs` restricts which indices actually get compared: every pair in the cluster by default,
    or just the fingerprint-matched candidates for a cluster too large to compare exhaustively (see
    find_visual_duplicates) - comparing fewer pairs just means a transitive match has fewer paths
    to be found through, never a wrong one recorded. Stopping early for the same reason, partway
    through, only costs a few more missed paths - it never records a wrong group either.

    Each pair's score is looked up in (and, once computed, saved to) dup_pair_scores - see
    _cached_pair_score - so a pair already compared in an earlier attempt (a previous yield/resume,
    or even last week's scan, if neither file has changed since) is never re-run through ffmpeg.
    Without this, a cluster that keeps getting interrupted before it fully resolves - a steady
    trickle of encode jobs preempting it via should_yield, say - would redo most of its comparisons
    from scratch every time, since only fully-confirmed groups (not individual pair scores)
    otherwise survive a yield."""
    n = len(cluster)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    if pairs is None:
        pairs = [(a, b) for a in range(n) for b in range(a + 1, n)]

    def compare(a: int, b: int) -> float | None:
        fa, fb = cluster[a], cluster[b]
        cached = _cached_pair_score(fa["path"], fa.get("size"), fa.get("mtime"),
                                     fb["path"], fb.get("size"), fb.get("mtime"), threshold)
        if cached is not None:
            return cached
        score = frame_similarity(fa["path"], fa["duration"], fb["path"], fb["duration"], threshold=threshold)
        if score is not None:
            _store_pair_score(fa["path"], fa.get("size"), fa.get("mtime"),
                               fb["path"], fb.get("size"), fb.get("mtime"), threshold, score)
        return score

    scores_list, yielded = _parallel_map(compare, pairs, _parallel_workers(), should_yield)
    scores: dict[tuple[int, int], float] = {}
    for (a, b), s in zip(pairs, scores_list):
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
    return found, yielded


def _match_cluster_visually_large(cluster: list[dict], threshold: float,
                                   on_pair: Callable[[], None], bump_total: Callable[[int], None],
                                   should_yield: Callable[[], bool] | None = None) -> tuple[int, bool]:
    """A duration cluster too large for _match_cluster_visually's default all-pairs comparison (see
    _MAX_VISUAL_CLUSTER): computes one fingerprint per file instead (cached in files.phash, same
    idea as files.content_hash for the exact pass - re-hashing is only needed if the file itself
    changes), narrows the field down to candidate pairs via _fingerprint_candidates, and runs the
    exact same SSIM confirmation as any other cluster on just those. `on_pair` is called once per
    fingerprint computed and again once per candidate confirmed, so progress keeps moving
    throughout; `bump_total` grows the running total once this cluster's real candidate count is
    known (it can't be known upfront, unlike a plain pairwise count). Returns (groups found,
    whether it stopped early for should_yield()) - a cluster this size is exactly where a scan can
    otherwise run for hours, so an encode job waiting for its turn needs a chance to interrupt
    mid-cluster, not just between clusters. Any fingerprint already computed is cached in
    files.phash regardless of where this stops, so nothing already done here is wasted on the next
    attempt."""
    fingerprints: dict[int, int] = {}
    to_compute: list[tuple[int, dict]] = []
    for i, f in enumerate(cluster):
        fp = int(f["phash"], 16) if f.get("phash") else None
        if fp is not None:
            fingerprints[i] = fp
            on_pair()
        else:
            to_compute.append((i, f))

    items = [(f["path"], f["duration"]) for _, f in to_compute]
    computed, yielded = _parallel_map(file_fingerprint, items, _parallel_workers(), should_yield)
    # computed only covers however many batches ran before a yield - zip just stops there too.
    for (i, f), fp in zip(to_compute, computed):
        if fp is not None:
            fingerprints[i] = fp
            db.ex("UPDATE files SET phash=? WHERE path=?", (f"{fp:0{_FINGERPRINT_BITS // 4}x}", f["path"]))
        on_pair()
    if yielded:
        return 0, True
    candidates = _fingerprint_candidates(fingerprints)
    bump_total(len(candidates))
    return _match_cluster_visually(cluster, threshold=threshold, on_pair=on_pair, pairs=candidates,
                                    should_yield=should_yield)


def find_visual_duplicates(exclude: set[str] | None = None, threshold: float = VISUAL_SIMILARITY_THRESHOLD,
                            progress: Callable[[int, int], None] | None = None,
                            should_yield: Callable[[], bool] | None = None,
                            yield_state: dict | None = None,
                            excluded_dirs: list[str] | None = None) -> int:
    """Frame-similarity comparison for files with no usable name match. `exclude` is normally
    every path the exact/name passes already matched this scan - no point running the slowest,
    most expensive check on files already resolved by a cheaper one. Pairs scoring below
    `threshold` are simply never grouped - never shown, never acted on.

    `should_yield`, if given, is checked periodically while working through a large (fingerprinted)
    duration cluster - these are the only clusters big enough that a scan could otherwise run for
    hours, so they're the only place a long-waiting encode job gets a chance to interrupt. Nothing
    already recorded gets undone if it does; `yield_state["yielded"]` (when `yield_state` is given)
    is set so the caller (run_dedup_scan) knows to pick up the remaining clusters on its next
    attempt instead of treating this one as a complete pass."""
    busy = busy_paths()
    exclude = exclude or set()
    rows = [r for r in db.q("SELECT path, duration, phash, size, mtime FROM files")
            if r["path"] not in busy and r["path"] not in exclude and r["duration"]
            and not under_excluded_dir(r["path"], excluded_dirs)]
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

    small_clusters = [c for c in clusters if len(c) <= _MAX_VISUAL_CLUSTER]
    large_clusters = [c for c in clusters if len(c) > _MAX_VISUAL_CLUSTER]
    for c in large_clusters:
        log.info("dedup: duration cluster of %d files around %.0fs - fingerprinting instead of "
                 "comparing every pair", len(c), c[0]["duration"])

    # A large cluster's real candidate-pair count can't be known until its files are fingerprinted,
    # so its contribution starts as one unit per file (the fingerprinting itself) and bump_total
    # grows the estimate once that cluster's actual candidates are known.
    total_pairs = sum(len(c) * (len(c) - 1) // 2 for c in small_clusters) + sum(len(c) for c in large_clusters)
    done = 0

    def on_pair() -> None:
        nonlocal done
        done += 1
        if progress:
            progress(done, total_pairs)

    def bump_total(n: int) -> None:
        nonlocal total_pairs
        total_pairs += n

    if progress:
        progress(0, total_pairs)
    found = 0
    for c in small_clusters:
        n, _ = _match_cluster_visually(c, threshold=threshold, on_pair=on_pair)
        found += n
    for c in large_clusters:
        n, yielded = _match_cluster_visually_large(c, threshold=threshold, on_pair=on_pair,
                                                    bump_total=bump_total, should_yield=should_yield)
        found += n
        if yielded:
            if yield_state is not None:
                yield_state["yielded"] = True
            break
    return found


RESUME_WINDOW_S = 86400  # see run_dedup_scan: how long a yielded scan may keep resuming before a
# stale duplicate list is forced to refresh instead of resuming forever


def run_dedup_scan(settings: dict | None = None, force: bool = False,
                    should_yield: Callable[[], bool] | None = None) -> dict:
    """Clears out the previous run's (unresolved, non-dismissed) groups and rebuilds them fresh -
    simpler and safer than trying to reconcile incremental changes, and cheap enough at a weekly
    cadence. Dismissed groups stay dismissed via dup_ignored regardless.

    `force` runs the scan even if dedup_scan_interval_hours is 0 (automatic scanning off) - set by
    the dashboard's manual "Scan now" button, as opposed to the worker's own periodic check. A
    forced scan also always runs to completion, ignoring `should_yield` - a person who just clicked
    "Scan now" wants an answer, not an encode job cutting in line.

    `should_yield`, passed through to find_visual_duplicates, lets a long pass over an oversized
    duration cluster stop partway and make way for something more time-sensitive (see worker.py) -
    otherwise the only two choices for a library with tens of thousands of files in one duration
    bucket are "block encoding for hours" or "never check them at all". Groups already found this
    attempt are kept; the NEXT call resumes from where this one left off (the cheap folder/exact/
    name passes just rerun - fast either way - while the slow visual pass skips every file already
    covered by a kept group) rather than starting over, as long as that next call comes within
    RESUME_WINDOW_S of the first yield in this sequence. Past that window a scan that's been
    yielding for too long just starts fresh instead, so a stale duplicate list can never linger
    forever even if encode jobs keep arriving back to back."""
    settings = settings or db.get_settings()
    stats = {"started": time.time()}
    if force or settings.get("dedup_scan_interval_hours", 0) > 0:
        resuming = (not force and db.get_state("dedup_scan_yielded", False)
                    and time.time() - db.get_state("dedup_scan_resume_since", 0) < RESUME_WINDOW_S)
        if resuming:
            # Only the cheap, always-redone-from-scratch passes get cleared - whatever the visual
            # pass already confirmed last attempt stays, so find_visual_duplicates (via `exclude`,
            # same as any other already-covered file) never re-examines it.
            db.ex("DELETE FROM dup_members WHERE group_id IN (SELECT id FROM dup_groups WHERE kind != 'visual')")
            db.ex("DELETE FROM dup_groups WHERE kind != 'visual'")
        else:
            db.ex("DELETE FROM dup_members")
            db.ex("DELETE FROM dup_groups")
            # Garbage-collect dup_pair_scores rows for files that no longer exist (deleted, moved,
            # renamed) - harmless to leave around (a stale row just never matches on lookup, since
            # it's keyed on the file's own size/mtime too), but otherwise accumulates forever. Only
            # worth doing here, at the start of a fresh scan - a resume is meant to be cheap, and
            # the library's file list won't have meaningfully changed since the attempt it's
            # resuming.
            db.ex("DELETE FROM dup_pair_scores WHERE path_a NOT IN (SELECT path FROM files) "
                  "OR path_b NOT IN (SELECT path FROM files)")
            db.set_state("dedup_scan_resume_since", time.time())

        def report(stage: str, checked: int, total: int) -> None:
            db.set_state("dedup_scan", {"running": True, "stage": stage, "checked": checked, "total": total})

        excluded_dirs = settings.get("dedup_excluded_dirs", [])
        db.set_state("dedup_scan", {"running": True, "stage": "folder", "checked": 0, "total": 0})
        stats["folder"] = find_folder_duplicates(lambda c, t: report("folder", c, t), excluded_dirs=excluded_dirs)
        covered = {r["path"] for r in db.q("SELECT path FROM dup_members")}

        # Cheap (no ffmpeg) like the folder pass, and unrelated to duplicate-matching, so it's
        # always rebuilt fresh regardless of resuming - nothing here needs preserving across a
        # yielded visual pass. Dismissals persist via stray_ignored, same idea as dup_ignored.
        db.ex("DELETE FROM stray_files")
        db.set_state("dedup_scan", {"running": True, "stage": "stray", "checked": 0, "total": 0})
        stats["stray"] = find_stray_episodes(lambda c, t: report("stray", c, t), excluded_dirs=excluded_dirs)

        db.set_state("dedup_scan", {"running": True, "stage": "exact", "checked": 0, "total": 0})
        stats["exact"] = find_exact_duplicates(lambda c, t: report("exact", c, t), exclude=covered,
                                                excluded_dirs=excluded_dirs)
        stats["name"] = find_name_duplicates(lambda c, t: report("name", c, t), exclude=covered,
                                              excluded_dirs=excluded_dirs)
        covered = {r["path"] for r in db.q("SELECT path FROM dup_members")}
        threshold = settings.get("dedup_similarity_threshold", VISUAL_SIMILARITY_THRESHOLD)
        yield_state = {"yielded": False}
        stats["visual"] = find_visual_duplicates(exclude=covered, threshold=threshold,
                                                 progress=lambda c, t: report("visual", c, t),
                                                 should_yield=None if force else should_yield,
                                                 yield_state=yield_state, excluded_dirs=excluded_dirs)
        stats["yielded"] = yield_state["yielded"]
        db.set_state("dedup_scan_yielded", yield_state["yielded"])
    stats["finished"] = time.time()
    if not stats.get("yielded"):
        db.set_state("last_dedup_scan", stats["finished"])
    db.set_state("dedup_scan", {"running": False, **stats})
    log.info("dedup scan done: %s", stats)
    return stats
