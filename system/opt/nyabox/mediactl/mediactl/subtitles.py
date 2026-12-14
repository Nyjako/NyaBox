"""Keeps subtitles attached to the video they belong with when a duplicate is resolved.

Two independent concerns:
  * sidecar files: an external .srt/.ass/... next to a video, matched by filename stem. Trashing
    or deleting a duplicate's video file never touches files sitting next to it, so without this
    they'd silently become orphaned in a directory whose video is gone.
  * embedded MKV subtitle tracks: a duplicate about to be discarded may carry a subtitle track the
    kept copy doesn't have (or a different translation of one it does) - merged in with an ffmpeg
    stream copy (no re-encoding) before that duplicate is trashed. Only attempted when the kept
    file is actually an MKV, and only for tracks whose codec can go into one unchanged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile

from .dedup import file_hash
from .probe import FFPROBE

log = logging.getLogger("mediactl.subtitles")

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")

SIDECAR_EXTS = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx")
# Subtitle codecs matroska can hold via a plain stream copy - anything else (e.g. mov_text, which
# only exists inside mp4) would need a re-encode, which this deliberately never attempts.
MKV_COPYABLE_SUBTITLE_CODECS = {
    "subrip", "srt", "ass", "ssa", "webvtt", "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle",
}


def _stem(video_path: str) -> str:
    return os.path.splitext(os.path.basename(video_path))[0]


def sidecar_subtitles(video_path: str) -> list[str]:
    """External subtitle files that belong to `video_path`: same directory, filename starting
    with its stem (covers a plain "Movie.srt" as well as a language-tagged "Movie.en.srt")."""
    d = os.path.dirname(video_path)
    stem = _stem(video_path)
    if not stem or not os.path.isdir(d):
        return []
    own_name = os.path.basename(video_path)
    out = []
    for name in os.listdir(d):
        if name == own_name:
            continue
        base, ext = os.path.splitext(name)
        if ext.lower() in SIDECAR_EXTS and (base == stem or base.startswith(stem + ".")):
            out.append(os.path.join(d, name))
    return out


def _free_name(path: str) -> str:
    """`path` with a numeric suffix inserted before its extension until it names nothing that
    already exists - so an incoming file never overwrites, and never has to be dropped in favor
    of, whatever's already sitting at its first-choice name."""
    base, ext = os.path.splitext(path)
    n = 1
    candidate = f"{base}.{n}{ext}"
    while os.path.exists(candidate):
        n += 1
        candidate = f"{base}.{n}{ext}"
    return candidate


def relocate_subtitles(old_video_path: str, new_video_path: str, undo: list | None = None) -> int:
    """Moves every sidecar subtitle file of `old_video_path` to sit next to `new_video_path`
    instead, renamed to match its stem. The common case this has to handle isn't rare: the new
    location is often a discarded duplicate's own former path, which very often has its own
    matching sidecar already sitting there. One already there with identical content means this
    sidecar is already accounted for, so the incoming copy is just dropped; one with *different*
    content gets a numeric suffix instead of being skipped - a duplicate's video is about to be
    trashed, so leaving its subtitle in the old directory would silently strand it instead of
    just risking an extra, oddly-named file. Returns how many were moved.

    If `undo` is given, a zero-arg callable that reverses each physical change (moving a file
    back, or re-creating one this call dropped because an identical copy already existed at the
    destination) is appended to it, in the order the changes happened - letting a caller that
    later decides to cancel put every subtitle file back exactly where it found it."""
    if old_video_path == new_video_path:
        return 0
    old_stem = _stem(old_video_path)
    new_dir = os.path.dirname(new_video_path)
    new_stem = _stem(new_video_path)
    moved = 0
    for src in sidecar_subtitles(old_video_path):
        suffix = os.path.basename(src)[len(old_stem):]  # keeps ".en.srt" etc, extension included
        dst = os.path.join(new_dir, new_stem + suffix)
        if os.path.exists(dst):
            try:
                same = file_hash(src) == file_hash(dst)
            except OSError:
                same = False
            if same:
                os.remove(src)
                if undo is not None:
                    # dst is still needed (it's the kept copy) so this re-creates src by copying
                    # it, rather than moving it, which would strand dst empty-handed.
                    undo.append(lambda s=src, d=dst: shutil.copy2(d, s))
                continue
            dst = _free_name(dst)
        os.makedirs(new_dir, exist_ok=True)
        shutil.move(src, dst)
        moved += 1
        if undo is not None:
            undo.append(lambda s=src, d=dst: shutil.move(d, s))
    return moved


def probe_subtitle_streams(path: str, timeout: int = 15) -> list[dict]:
    """[{"index": int, "codec_name": str}, ...] for every subtitle stream in `path`, or [] if it
    can't be probed (not media, ffprobe missing/times out, ...)."""
    cmd = [FFPROBE, "-v", "error", "-print_format", "json", "-show_entries", "stream=index,codec_name",
           "-select_streams", "s", path]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("could not probe subtitle streams of %s: %s", path, e)
        return []
    try:
        data = json.loads(out.stdout or "{}")
    except json.JSONDecodeError:
        return []
    return data.get("streams", [])


def _extract_subtitle_hash(path: str, stream_index: int, timeout: int = 30) -> str | None:
    """Content hash of one subtitle stream on its own, independent of anything else in the file -
    lets two tracks be compared for being truly identical regardless of their position/index.
    Uses ffmpeg's framemd5 muxer, which checksums packet payloads only: remuxing the same stream
    into a real container (e.g. matroska) isn't byte-for-byte reproducible between two separate
    extractions - ffmpeg writes a fresh random SegmentUID into every file it muxes - so hashing
    that container would call two extractions of an identical track "different"."""
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-v", "error",
           "-i", path, "-map", f"0:{stream_index}", "-c", "copy", "-f", "framemd5", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if out.returncode != 0 or not out.stdout:
        return None
    return hashlib.sha256(out.stdout).hexdigest()


_MIN_COPY_MBPS = 1  # see merge_missing_subtitles - deliberately pessimistic: a genuinely slow
# NAS/external drive, not a typical one, so this doesn't time out and fail a resolve job over
# nothing more than a slow disk.


def merge_missing_subtitles(keep_path: str, donor_path: str, timeout: int | None = None) -> int:
    """Copies any subtitle track from `donor_path` into `keep_path` that isn't already there, by
    content rather than by language - two different translations tagged with the same language
    both get kept, only a byte-identical track is skipped. A plain stream copy, no re-encoding of
    anything. Only runs when `keep_path` is actually an MKV; a donor track whose codec can't go
    into one unchanged is skipped. Modifies `keep_path` only once ffmpeg has produced a complete
    replacement, and raises (leaving the original file untouched) rather than ever leave a
    half-written one in its place. Returns how many tracks were added.

    `timeout` defaults to scaling with `keep_path`'s size: "stream copy, no re-encoding" still
    means reading the whole file and writing an equally-sized one back out, which on a slow NAS or
    external drive is bounded by disk/network throughput rather than CPU - a fixed timeout sized
    for a typical drive doesn't fit a slow one, and a timeout generous enough for a slow drive
    would make a genuinely stuck ffmpeg process hang around needlessly long on a fast one."""
    if timeout is None:
        try:
            size_mb = os.path.getsize(keep_path) / 1e6
        except OSError:
            size_mb = 0
        timeout = 120 + int(size_mb / _MIN_COPY_MBPS)
    if os.path.splitext(keep_path)[1].lower() != ".mkv":
        return 0
    donor_streams = [s for s in probe_subtitle_streams(donor_path)
                      if (s.get("codec_name") or "").lower() in MKV_COPYABLE_SUBTITLE_CODECS]
    if not donor_streams:
        return 0
    kept_streams = probe_subtitle_streams(keep_path)
    kept_hashes = {h for s in kept_streams
                   if (h := _extract_subtitle_hash(keep_path, s["index"])) is not None}

    to_add = []
    for s in donor_streams:
        h = _extract_subtitle_hash(donor_path, s["index"])
        if h is not None and h in kept_hashes:
            continue  # identical to one already in the kept file
        to_add.append(s["index"])
        if h is not None:
            kept_hashes.add(h)  # also skip a second identical track donated in this same pass
    if not to_add:
        return 0

    fd, tmp_path = tempfile.mkstemp(suffix=".mkv", dir=os.path.dirname(keep_path) or ".")
    os.close(fd)
    try:
        cmd = [FFMPEG, "-y", "-nostdin", "-hide_banner", "-v", "error",
               "-i", keep_path, "-i", donor_path, "-map", "0", "-c", "copy"]
        for idx in to_add:
            cmd += ["-map", f"1:{idx}"]
        cmd.append(tmp_path)
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0 or not os.path.getsize(tmp_path):
            raise RuntimeError(f"subtitle merge failed for {keep_path}: {(result.stderr or '').strip()[-300:]}")
        os.replace(tmp_path, keep_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return len(to_add)
