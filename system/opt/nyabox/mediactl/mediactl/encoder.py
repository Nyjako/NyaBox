"""Encodes one file to HEVC, verifies the result and swaps it in safely.

Safety rules:
  * the original is never touched until the new file is fully written and verified
  * verification: ffprobe works, video is HEVC, duration matches within 1% (min 2 s)
  * if the result saves less than `min_saving_pct`, it is thrown away
  * the original goes to <library root>/.mediactl-trash/ (same filesystem = instant rename)
    and is deleted after `keep_originals_days`
"""
from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import db
from .probe import FFPROBE, ProbeError, probe
from .scanner import TRASH_DIR, upsert_file

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
RENDER_DEVICE = os.environ.get("RENDER_DEVICE", "/dev/dri/renderD128")
log = logging.getLogger("mediactl.encode")

# Subtitle codecs that cannot be copied into Matroska as-is.
MKV_INCOMPATIBLE_SUBS = {"mov_text": "srt", "eia_608": None}


class EncodeError(Exception):
    pass


class Skip(Exception):
    pass


def want_10bit(info: dict, settings: dict) -> bool:
    mode = settings["ten_bit"]
    if mode == "always":
        return True
    if mode == "never":
        return False
    return (info.get("bit_depth") or 8) >= 10


def build_command(src: str, dst: str, info: dict, settings: dict) -> list[str]:
    ten = want_10bit(info, settings)
    q = str(settings["quality"])
    preset = settings["preset"]
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1"]

    if settings["encoder"] == "qsv":
        # Software decode (robust: handles 10-bit H.264 "Hi10P" anime, odd codecs) -> upload to GPU -> QSV encode.
        cmd += ["-init_hw_device", f"vaapi=va:{RENDER_DEVICE}", "-init_hw_device", "qsv=qs@va",
                "-filter_hw_device", "qs"]
    cmd += ["-i", src]
    cmd += ["-map", f"0:{info.get('video_index', 0)}", "-map", "0:a?", "-map", "0:s?", "-map", "0:t?"]

    if settings["encoder"] == "qsv":
        pix = "p010le" if ten else "nv12"
        cmd += ["-vf", f"format={pix},hwupload=extra_hw_frames=64,format=qsv",
                "-c:v", "hevc_qsv", "-preset", preset, "-global_quality", q,
                "-profile:v", "main10" if ten else "main"]
    else:
        cmd += ["-c:v", "libx265", "-preset", preset, "-crf", q,
                "-pix_fmt", "yuv420p10le" if ten else "yuv420p",
                "-x265-params", "log-level=error"]

    # Keep HDR10 signalling when present.
    if info.get("color_transfer") in ("smpte2084", "arib-std-b67"):
        cmd += ["-color_primaries", "bt2020", "-color_trc", info["color_transfer"], "-colorspace", "bt2020nc"]

    cmd += ["-c:a", "copy", "-c:t", "copy"]
    subs = set(info.get("subs") or [])
    if subs & set(MKV_INCOMPATIBLE_SUBS):
        cmd += ["-c:s", "srt"]
    else:
        cmd += ["-c:s", "copy"]
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-max_muxing_queue_size", "4096",
            "-f", "matroska", dst]
    return cmd


@dataclass
class Progress:
    out_time: float = 0.0
    speed: str = ""
    ended: bool = False
    lines: list[str] = field(default_factory=list)


def _read_progress(stream, prog: Progress) -> None:
    for raw in stream:
        line = raw.strip()
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k in ("out_time_us", "out_time_ms"):  # both are microseconds in ffmpeg
            try:
                prog.out_time = max(0.0, int(v) / 1_000_000)
            except ValueError:
                pass
        elif k == "speed":
            prog.speed = v
        elif k == "progress" and v == "end":
            prog.ended = True


def verify_output(path: str, src_info: dict) -> dict:
    try:
        info = probe(path)
    except ProbeError as e:
        raise EncodeError(f"output unreadable: {e}") from e
    if info["codec"] != "hevc":
        raise EncodeError(f"output codec is {info['codec']}, expected hevc")
    src_d, out_d = src_info.get("duration") or 0, info.get("duration") or 0
    if src_d > 0 and abs(src_d - out_d) > max(2.0, src_d * 0.01):
        raise EncodeError(f"duration mismatch: source {src_d:.1f}s, output {out_d:.1f}s")
    if len(info["audio"]) < len(src_info.get("audio") or []):
        raise EncodeError("audio tracks missing in output")
    return info


def library_root_for(path: str, roots: list[str]) -> str:
    best = ""
    for r in roots:
        r = r.rstrip("/")
        if path.startswith(r + "/") and len(r) > len(best):
            best = r
    return best or os.path.dirname(path)


def move_to_trash(path: str, settings: dict, size_after: int | None = None, kind: str = "encode",
                   peer_path: str | None = None) -> str | None:
    if settings["keep_originals_days"] <= 0:
        os.remove(path)
        return None
    root = library_root_for(path, settings["library_roots"])
    rel = os.path.relpath(path, root)
    tdir = Path(root) / TRASH_DIR
    dest = tdir / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    (tdir / ".ignore").touch(exist_ok=True)  # tells Jellyfin to skip this folder
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}.{int(time.time())}{dest.suffix}")
    shutil.move(path, dest)
    db.ex("INSERT INTO trash(original_path,trash_path,size,size_after,created,kind,peer_path) VALUES(?,?,?,?,?,?,?)",
          (path, str(dest), dest.stat().st_size, size_after, time.time(), kind, peer_path))
    return str(dest)


def install_output(tmp: str, src: str, settings: dict) -> str:
    """Put the encoded file in place of `src`. Returns the final path."""
    # Recorded on the trash row too (not just the job row) so the % saved for a kept original
    # survives clearing the encode history, which deletes the job row but not the trash one.
    size_after = os.path.getsize(tmp)
    final = str(Path(src).with_suffix(".mkv"))
    if final != src and os.path.exists(final):
        raise EncodeError(f"{os.path.basename(final)} already exists next to the source")
    staging = final + ".mediactl-partial"
    try:
        if _same_fs(tmp, src):
            os.replace(tmp, staging)
        else:
            shutil.copyfile(tmp, staging)
    except Exception:
        if os.path.exists(staging):
            os.remove(staging)
        raise
    trashed = None
    try:
        trashed = move_to_trash(src, settings, size_after)
        os.replace(staging, final)
    except Exception:
        # roll back: restore the original if we moved it
        if trashed and not os.path.exists(src):
            shutil.move(trashed, src)
            db.ex("DELETE FROM trash WHERE trash_path=?", (trashed,))
        if os.path.exists(staging):
            os.remove(staging)
        raise
    if os.path.exists(tmp):
        os.remove(tmp)
    return final


def _same_fs(a: str, b: str) -> bool:
    try:
        return os.stat(os.path.dirname(a)).st_dev == os.stat(os.path.dirname(b)).st_dev
    except OSError:
        return False


def finalize_job(jid: int, src: str, tmp: str, info: dict, settings: dict, started: float,
                  size_before: int | None = None) -> None:
    """Verifies the freshly-encoded `tmp`, discards it if it didn't save enough, otherwise installs
    it in place of `src` and updates the jobs/files tables. Shared by the local worker (run_job
    below) and a remote one's /api/remote/jobs/{id}/done (remote.py) - same safety checks either
    way, regardless of which machine actually ran ffmpeg. Raises Skip if discarded for too little
    gain, EncodeError if the output doesn't check out."""
    verify_output(tmp, info)
    if size_before is None:
        size_before = os.path.getsize(src)
    size_after = os.path.getsize(tmp)
    saving = 100 * (1 - size_after / size_before) if size_before else 0
    if saving < settings["min_saving_pct"]:
        os.remove(tmp)
        db.ex("UPDATE files SET note=? WHERE path=?", (f"no gain ({saving:.0f}%)", src))
        raise Skip(f"no gain: only {saving:.0f}% smaller, kept original")

    final = install_output(tmp, src, settings)
    db.ex("DELETE FROM files WHERE path=?", (src,))
    upsert_file(final, library_root_for(final, settings["library_roots"]), os.stat(final))
    # size_before is written here too, not just by run_job's own pre-encode UPDATE - a remote
    # worker's job (see remote.py's mark_done) never goes through run_job at all, so without this
    # its jobs row would keep size_before NULL forever, silently dropping it from both the Storage
    # savings total (web.py's overview()) and savings_ratio()'s average, which both key off it.
    db.ex("""UPDATE jobs SET status='done', progress=100, finished=?, size_before=?, size_after=?,
             output_path=?, message=? WHERE id=?""",
          (time.time(), size_before, size_after, final,
           f"saved {saving:.0f}% in {(time.time()-started)/60:.0f} min", jid))
    db.set_state("library_changed", True)


def run_job(job: dict, settings: dict, should_pause: Callable[[], bool]) -> None:
    """Runs one job to completion, updating its DB row. Raises nothing."""
    jid, src = job["id"], job["path"]
    started = time.time()
    db.ex("UPDATE jobs SET status='running', started=?, progress=0, message=NULL WHERE id=?", (started, jid))
    tmp = None
    try:
        if not os.path.exists(src):
            raise Skip("file no longer exists")
        info = probe(src)
        # No "already skip_codecs" bail-out here on purpose: is_candidate() already keeps a file
        # like that from being auto-queued in the first place, but a job can still get here from a
        # deliberate manual override (an already-hevc file re-encoded smaller at a different
        # quality/preset, say) - the real safety net against a pointless re-encode either way is
        # finalize_job's own min_saving_pct check just below, which looks at what actually came out
        # rather than assuming anything from the codec name alone.
        size_before = os.path.getsize(src)
        scratch = Path(settings["scratch_dir"])
        scratch.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(scratch).free < size_before * 1.1:
            raise EncodeError(f"not enough free space in {scratch}")
        tmp = str(scratch / f"job{jid}.mkv")
        # install_output() only needs a cheap rename when scratch and the source share a
        # filesystem; otherwise the final swap is a real copy (e.g. local scratch, NAS library),
        # which needs its own room on the destination - check that up front too, rather than
        # running the whole encode only to fail at the very last step.
        if not _same_fs(tmp, src) and shutil.disk_usage(os.path.dirname(src)).free < size_before * 1.1:
            raise EncodeError(f"not enough free space in {os.path.dirname(src)}")
        if settings["encoder"] == "qsv" and not os.path.exists(RENDER_DEVICE):
            settings = dict(settings, encoder="x265")
            log.warning("no %s (no Intel GPU / VM): encoding job %s with x265 on the CPU", RENDER_DEVICE, jid)
            db.ex("UPDATE jobs SET message='no Intel GPU found - using x265 on the CPU (slow)' WHERE id=?", (jid,))
        cmd = build_command(src, tmp, info, settings)
        log.info("job %s: %s", jid, " ".join(cmd))
        db.ex("UPDATE jobs SET size_before=? WHERE id=?", (size_before, jid))

        errlog = scratch / f"job{jid}.log"
        with open(errlog, "w") as ef:
            proc = subprocess.Popen(["nice", "-n", "19", "ionice", "-c", "3", *cmd],
                                    stdout=subprocess.PIPE, stderr=ef, text=True)
            prog = Progress()
            reader = threading.Thread(target=_read_progress, args=(proc.stdout, prog), daemon=True)
            reader.start()
            paused = False
            last_check = 0.0
            while proc.poll() is None:
                time.sleep(1)
                status = (db.q1("SELECT status FROM jobs WHERE id=?", (jid,)) or {}).get("status")
                if status == "canceling":
                    if paused:
                        proc.send_signal(signal.SIGCONT)
                    proc.terminate()
                    proc.wait(30)
                    raise Skip("canceled")
                if time.time() - last_check > 10:
                    last_check = time.time()
                    want_pause = should_pause()
                    if want_pause and not paused:
                        proc.send_signal(signal.SIGSTOP)
                        paused = True
                        db.ex("UPDATE jobs SET status='paused', message='paused: someone is watching / outside schedule' WHERE id=?", (jid,))
                    elif not want_pause and paused:
                        proc.send_signal(signal.SIGCONT)
                        paused = False
                        db.ex("UPDATE jobs SET status='running', message=NULL WHERE id=?", (jid,))
                if not paused and info["duration"]:
                    pct = min(99.9, prog.out_time / info["duration"] * 100)
                    sp = prog.speed.rstrip("x")
                    eta = None
                    try:
                        if float(sp) > 0:
                            eta = (info["duration"] - prog.out_time) / float(sp)
                    except ValueError:
                        pass
                    db.ex("UPDATE jobs SET progress=?, speed=?, eta=? WHERE id=?", (pct, prog.speed, eta, jid))
            reader.join(5)

        if proc.returncode != 0:
            tail = errlog.read_text(errors="replace").strip().splitlines()[-3:]
            raise EncodeError("ffmpeg failed: " + " | ".join(tail)[-400:])
        errlog.unlink(missing_ok=True)

        finalize_job(jid, src, tmp, info, settings, started, size_before)
        tmp = None
    except Skip as e:
        st = "canceled" if str(e) == "canceled" else "skipped"
        db.ex("UPDATE jobs SET status=?, finished=?, message=? WHERE id=?", (st, time.time(), str(e), jid))
    except Exception as e:  # noqa: BLE001 - job must never crash the worker
        log.exception("job %s failed", jid)
        db.ex("UPDATE jobs SET status='failed', finished=?, message=? WHERE id=?", (time.time(), str(e)[:500], jid))
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
        log_file = Path(settings["scratch_dir"]) / f"job{jid}.log"
        if log_file.exists() and db.q1("SELECT status FROM jobs WHERE id=?", (jid,))["status"] != "failed":
            log_file.unlink(missing_ok=True)


def clean_scratch(settings: dict) -> None:
    """Remove leftovers of jobs interrupted by a crash or reboot."""
    d = Path(settings["scratch_dir"])
    if d.is_dir():
        for f in d.glob("job*.mkv"):
            f.unlink(missing_ok=True)


def purge_trash(settings: dict) -> int:
    days = settings["keep_originals_days"]
    cutoff = time.time() - max(days, 0) * 86400
    n = 0
    for row in db.q("SELECT * FROM trash WHERE created < ?", (cutoff,)):
        try:
            if os.path.exists(row["trash_path"]):
                os.remove(row["trash_path"])
            db.ex("DELETE FROM trash WHERE id=?", (row["id"],))
            n += 1
        except OSError as e:
            log.warning("could not purge %s: %s", row["trash_path"], e)
    return n


def restore_from_trash(trash_id: int) -> str:
    row = db.q1("SELECT * FROM trash WHERE id=?", (trash_id,))
    if not row:
        raise EncodeError("not in trash")
    orig, tp = row["original_path"], row["trash_path"]
    if not os.path.exists(tp):
        raise EncodeError("trashed file is gone")
    # The encoded replacement always sits at <original name>.mkv - remove it first.
    enc = str(Path(orig).with_suffix(".mkv"))
    if os.path.exists(enc):
        os.remove(enc)
        db.ex("DELETE FROM files WHERE path=?", (enc,))
    if os.path.exists(orig):
        raise EncodeError("a file already exists at the original location")
    shutil.move(tp, orig)
    db.ex("DELETE FROM trash WHERE id=?", (trash_id,))
    roots = db.get_settings()["library_roots"]
    upsert_file(orig, library_root_for(orig, roots), os.stat(orig))
    # don't immediately offer it for encoding again
    db.ex("UPDATE files SET note='restored by you' WHERE path=?", (orig,))
    db.set_state("library_changed", True)
    return orig


__all__ = ["build_command", "run_job", "finalize_job", "purge_trash", "restore_from_trash", "verify_output", "FFPROBE"]
