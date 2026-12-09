"""ffprobe wrapper."""
from __future__ import annotations

import json
import os
import subprocess
from fractions import Fraction

FFPROBE = os.environ.get("FFPROBE", "ffprobe")


class ProbeError(Exception):
    pass


def bit_depth_of(pix_fmt: str | None, raw: str | int | None = None) -> int:
    if raw and str(raw).isdigit() and int(raw) > 0:
        return int(raw)
    p = pix_fmt or ""
    for depth in (16, 14, 12, 10):
        if str(depth) in p:
            return depth
    return 8


def parse_fps(rate: str | None) -> float | None:
    """ffprobe gives frame rates as a fraction string, e.g. "24000/1001"; sometimes "0/0"."""
    if not rate:
        return None
    try:
        f = float(Fraction(rate))
    except (ValueError, ZeroDivisionError):
        return None
    return f if f > 0 else None


def probe(path: str, timeout: int = 120) -> dict:
    cmd = [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise ProbeError("ffprobe timed out") from e
    if out.returncode != 0:
        raise ProbeError((out.stderr or "ffprobe failed").strip().splitlines()[-1][:300])
    data = json.loads(out.stdout or "{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video = None
    for s in streams:
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic"):
            video = s
            break
    if video is None:
        raise ProbeError("no video stream")

    def fnum(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    duration = fnum(fmt.get("duration")) or fnum(video.get("duration")) or 0.0
    bitrate = int(fnum(fmt.get("bit_rate")) or 0)
    # avg_frame_rate (frame count / duration) reflects the real rate on VFR sources;
    # r_frame_rate (container-declared nominal rate) is the fallback when avg comes back "0/0".
    fps = parse_fps(video.get("avg_frame_rate")) or parse_fps(video.get("r_frame_rate"))
    audio = [s.get("codec_name", "?") for s in streams if s.get("codec_type") == "audio"]
    subs = [s.get("codec_name", "?") for s in streams if s.get("codec_type") == "subtitle"]
    return {
        "codec": video.get("codec_name"),
        "profile": video.get("profile"),
        "pix_fmt": video.get("pix_fmt"),
        "bit_depth": bit_depth_of(video.get("pix_fmt"), video.get("bits_per_raw_sample")),
        "width": video.get("width"),
        "height": video.get("height"),
        "video_index": video.get("index", 0),
        "color_transfer": video.get("color_transfer"),
        "duration": duration,
        "bitrate": bitrate,
        "fps": fps,
        "audio": audio,
        "subs": subs,
        "format": fmt.get("format_name", ""),
    }
