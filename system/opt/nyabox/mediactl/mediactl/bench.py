"""Benchmarks Intel Quick Sync (iGPU) against x265 (CPU) on a short real clip cut from one
actual library file, using the currently configured quality/preset - so the trade-off can be
checked on real content (grain, motion, resolution) before it's applied to the whole library.

Runs inside the `worker` container (the one with /dev/dri passed through). The dashboard
can't reach the GPU directly, so it hands this off via worker.py's main loop; `nyabox test-hw
<file>` runs it directly with `compose exec`.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

from .encoder import RENDER_DEVICE, build_command
from .probe import ProbeError, probe

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
CLIP_SECONDS = 30


class BenchmarkError(Exception):
    pass


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _extract_clip(src: str, dst: str, start: float, seconds: int) -> None:
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
           "-ss", f"{start:.2f}", "-i", src, "-t", str(seconds),
           "-map", "0:v:0", "-c", "copy", "-f", "matroska", dst]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-1:]
        raise BenchmarkError("could not cut a test clip: " + (tail[0] if tail else "ffmpeg failed"))


def _run_encoder(label: str, encoder: str, clip: str, info: dict, settings: dict, out_dir: Path) -> dict[str, Any]:
    out = out_dir / f"bench-{encoder}.mkv"
    out.unlink(missing_ok=True)
    cmd = build_command(clip, str(out), info, dict(settings, encoder=encoder))
    started = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        elapsed = time.time() - started
        if proc.returncode != 0:
            tail = (proc.stderr or "").strip().splitlines()[-1:]
            return {"label": label, "ok": False, "error": (tail[0] if tail else "ffmpeg failed")[:300]}
        size = out.stat().st_size
        duration = info["duration"] or 1
        return {"label": label, "ok": True, "seconds": round(elapsed, 1),
                "speed": round(duration / elapsed, 2) if elapsed else 0.0,
                "size": size, "kbps": round(size * 8 / duration / 1000)}
    finally:
        out.unlink(missing_ok=True)


def compare(path: str, settings: dict) -> dict[str, Any]:
    """Runs the comparison and returns a JSON-serializable report (no printing)."""
    if not os.path.isfile(path):
        raise BenchmarkError("file not found")
    try:
        src_info = probe(path)
    except ProbeError as e:
        raise BenchmarkError(f"could not read {path}: {e}") from e

    duration = src_info["duration"] or 0
    if duration < 3:
        raise BenchmarkError("file is too short for a meaningful test")
    clip_len = int(min(CLIP_SECONDS, duration))
    start = duration / 3 if duration > clip_len * 1.5 else 0.0  # skip intros/black frames when possible

    out_dir = Path(settings["scratch_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    clip = out_dir / "bench-clip.mkv"
    try:
        _extract_clip(path, str(clip), start, clip_len)
        info = probe(str(clip))

        results = []
        if os.path.exists(RENDER_DEVICE):
            results.append(_run_encoder("Intel Quick Sync (iGPU)", "qsv", str(clip), info, settings, out_dir))
        else:
            results.append({"label": "Intel Quick Sync (iGPU)", "ok": False, "error": "no Intel GPU found"})
        results.append(_run_encoder("x265 (CPU)", "x265", str(clip), info, settings, out_dir))

        return {
            "path": path,
            "source": {"codec": src_info["codec"], "width": src_info["width"], "height": src_info["height"],
                       "bit_depth": src_info["bit_depth"], "duration": duration, "bitrate": src_info["bitrate"]},
            "clip_seconds": clip_len, "quality": settings["quality"], "preset": settings["preset"],
            "results": results,
        }
    finally:
        clip.unlink(missing_ok=True)


def format_report(report: dict[str, Any]) -> str:
    src = report["source"]
    lines = [
        f"Source: {report['path']}",
        f"  {src['codec']}, {src['width']}x{src['height']}, {src.get('bit_depth', 8)}-bit, "
        f"{src['duration']/60:.1f} min, {(src.get('bitrate') or 0)/1000:.0f} kbps",
        f"Testing a {report['clip_seconds']}s clip (quality={report['quality']}, preset={report['preset']}):",
    ]
    for r in report["results"]:
        if not r["ok"]:
            lines.append(f"  {r['label']}: FAILED - {r.get('error', 'unknown error')}")
            continue
        lines.append(f"  {r['label']}: {r['seconds']}s for {report['clip_seconds']}s of video "
                     f"({r['speed']}x real-time) -> {r['kbps']} kbps ({human_bytes(r['size'])})")
    ok = [r for r in report["results"] if r["ok"]]
    if len(ok) == 2:
        faster = max(ok, key=lambda r: r["speed"])
        smaller = min(ok, key=lambda r: r["kbps"])
        if faster["label"] == smaller["label"]:
            lines.append(f"\n{faster['label']} wins on both speed and size at these settings.")
        else:
            lines.append(f"\n{faster['label']} is faster; {smaller['label']} is smaller at the same quality setting.")
    return "\n".join(lines)


def _main() -> int:
    import sys
    from . import db
    if len(sys.argv) != 2:
        print("usage: python3 -m mediactl.bench <file>", file=sys.stderr)
        return 2
    try:
        report = compare(sys.argv[1], db.get_settings())
    except BenchmarkError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())


__all__ = ["compare", "format_report", "BenchmarkError"]
