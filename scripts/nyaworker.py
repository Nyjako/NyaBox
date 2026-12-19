#!/usr/bin/env python3
"""nyaworker - lets this computer help a NyaBox server encode, whenever it happens to be running.

Run it on any other machine on the same network as your NyaBox server:

    python3 nyaworker.py --server <server-ip-or-hostname>

It then asks for the dashboard's password (the same one you log into the dashboard with - no
separate account needed) and starts asking the server for queued encode jobs. Stop it any time
with Ctrl+C; whatever it was working on just goes back into the server's queue.

Requirements on THIS machine: just Python 3.9+ and ffmpeg + ffprobe on PATH - source/result files
move over the same plain HTTP connection as everything else, so there's no SMB client, no share to
mount, nothing OS-specific to install.

Software (libx265) encoding by default - add --encoder vaapi to use this machine's own GPU
(AMD or Intel, Linux only) instead; the quality/preset numbers still come from the server either
way, only the encoder backend is a local, per-machine choice.

Before this works, turn on "Remote encode workers" in the server dashboard's Settings page.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")
RENDER_DEVICE = os.environ.get("RENDER_DEVICE", "/dev/dri/renderD128")
MKV_INCOMPATIBLE_SUBS = {"mov_text", "eia_608"}
_CHUNK = 4 * 1024 * 1024


class WorkerError(Exception):
    """Something this script can't recover from on its own - reported back as a failed job."""


# ---------------------------------------------------------------------- dashboard API + transfer
# File transfer is just two more calls on this same HTTP connection/credentials - no share to
# mount, no OS-specific client, nothing to clean up if this script is killed mid-job.
class Api:
    def __init__(self, server: str, port: int, name: str, password: str):
        self.base = f"http://{server}:{port}"
        self.name = name
        auth = base64.b64encode(f"{name}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {auth}", "Content-Type": "application/json"}

    def _open(self, req: urllib.request.Request, timeout: float):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            raise WorkerError(f"{req.get_method()} {req.full_url} -> {e.code}: {detail[:300]}") from e
        except urllib.error.URLError as e:
            raise WorkerError(f"can't reach {self.base}: {e}") from e
        except TimeoutError as e:
            # Raised directly by the socket layer (not wrapped in URLError) when the connection
            # itself succeeded but the server just never answered in time - a slow/overloaded
            # server, not something this script can do anything about beyond retrying later, same
            # as the URLError case just above.
            raise WorkerError(f"{req.full_url} timed out waiting for a response: {e}") from e

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers=self.headers, method=method)
        with self._open(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")

    def next_job(self) -> dict | None:
        return self._call("GET", "/api/remote/jobs/next").get("job")

    def heartbeat(self, jid: int, progress: float | None, speed: str | None, eta: float | None) -> None:
        self._call("POST", f"/api/remote/jobs/{jid}/heartbeat",
                   {"progress": progress, "speed": speed, "eta": eta})

    def download_source(self, jid: int, dest_path: str) -> None:
        req = urllib.request.Request(self.base + f"/api/remote/jobs/{jid}/source",
                                     headers=self.headers, method="GET")
        with self._open(req, timeout=1800) as r, open(dest_path, "wb") as f:
            while chunk := r.read(_CHUNK):
                f.write(chunk)

    def upload_result(self, jid: int, local_path: str) -> None:
        headers = {**self.headers, "Content-Type": "application/octet-stream",
                   "Content-Length": str(os.path.getsize(local_path))}
        with open(local_path, "rb") as f:
            req = urllib.request.Request(self.base + f"/api/remote/jobs/{jid}/result",
                                         data=f, headers=headers, method="POST")
            with self._open(req, timeout=1800) as r:
                r.read()

    def done(self, jid: int) -> None:
        self._call("POST", f"/api/remote/jobs/{jid}/done")

    def failed(self, jid: int, message: str) -> None:
        self._call("POST", f"/api/remote/jobs/{jid}/failed", {"message": message})

    def release(self, jid: int) -> None:
        self._call("POST", f"/api/remote/jobs/{jid}/release")


# ---------------------------------------------------------------------- probing + encoding
# A trimmed copy of mediactl.probe.probe() / encoder.build_command() - this script runs on a
# different machine with no access to that package, and only needs libx265 (no QSV), so it's not
# worth sharing code across the two rather than keeping this one small and self-contained.
def probe(path: str) -> dict:
    cmd = [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise WorkerError((out.stderr or "ffprobe failed").strip().splitlines()[-1][:300])
    data = json.loads(out.stdout or "{}")
    streams, fmt = data.get("streams", []), data.get("format", {})
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise WorkerError("no video stream")

    def fnum(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    bit_depth = 8
    raw = video.get("bits_per_raw_sample")
    if raw and str(raw).isdigit() and int(raw) > 0:
        bit_depth = int(raw)
    else:
        for depth in (16, 14, 12, 10):
            if str(depth) in (video.get("pix_fmt") or ""):
                bit_depth = depth
                break
    return {
        "codec": video.get("codec_name"), "bit_depth": bit_depth, "video_index": video.get("index", 0),
        "color_transfer": video.get("color_transfer"),
        "duration": fnum(fmt.get("duration")) or fnum(video.get("duration")) or 0.0,
        "subs": [s.get("codec_name", "?") for s in streams if s.get("codec_type") == "subtitle"],
    }


def want_10bit(info: dict, mode: str) -> bool:
    if mode == "always":
        return True
    if mode == "never":
        return False
    return (info.get("bit_depth") or 8) >= 10


def build_command(src: str, dst: str, info: dict, job: dict, encoder: str = "cpu") -> list[str]:
    """`job`'s quality/preset/ten_bit come straight from the server's own encode settings (same
    numbers it'd use locally) - only the encoder BACKEND is a local choice (`encoder`), since
    that's a property of whatever's plugged into this machine, not the server's. "vaapi" is VA-API
    hardware encode (works for either an AMD or an Intel GPU on Linux, unlike QSV which is
    Intel-only); there's no well-defined mapping from libx265's named presets to VA-API's own
    speed/quality knob, so preset is only applied for the "cpu" (libx265) backend."""
    ten = want_10bit(info, job["ten_bit"])
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1"]
    if encoder == "vaapi":
        cmd += ["-vaapi_device", RENDER_DEVICE]
    cmd += ["-i", src, "-map", f"0:{info.get('video_index', 0)}", "-map", "0:a?", "-map", "0:s?", "-map", "0:t?"]
    if encoder == "vaapi":
        pix = "p010" if ten else "nv12"
        cmd += ["-vf", f"format={pix},hwupload",
                "-c:v", "hevc_vaapi", "-qp", str(job["quality"]), "-profile:v", "main10" if ten else "main"]
    else:
        cmd += ["-c:v", "libx265", "-preset", job["preset"], "-crf", str(job["quality"]),
                "-pix_fmt", "yuv420p10le" if ten else "yuv420p", "-x265-params", "log-level=error"]
    if info.get("color_transfer") in ("smpte2084", "arib-std-b67"):
        cmd += ["-color_primaries", "bt2020", "-color_trc", info["color_transfer"], "-colorspace", "bt2020nc"]
    cmd += ["-c:a", "copy", "-c:t", "copy"]
    cmd += ["-c:s", "srt" if set(info.get("subs") or []) & MKV_INCOMPATIBLE_SUBS else "copy"]
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-max_muxing_queue_size", "4096", "-f", "matroska", dst]
    return cmd


def run_encode(cmd: list[str], duration: float, on_progress) -> None:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out_time, speed = 0.0, ""
    errlines: list[str] = []
    stderr_thread = threading.Thread(target=lambda: errlines.extend(proc.stderr), daemon=True)
    stderr_thread.start()
    last_report = 0.0
    for raw in proc.stdout:
        line = raw.strip()
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k in ("out_time_us", "out_time_ms"):
            try:
                out_time = max(0.0, int(v) / 1_000_000)
            except ValueError:
                pass
        elif k == "speed":
            speed = v
        if time.time() - last_report > 10:
            last_report = time.time()
            pct = min(99.9, out_time / duration * 100) if duration else None
            sp = speed.rstrip("x")
            eta = None
            try:
                if sp and float(sp) > 0 and duration:
                    eta = (duration - out_time) / float(sp)
            except ValueError:
                pass
            on_progress(pct, speed, eta)
    proc.wait()
    stderr_thread.join(5)
    if proc.returncode != 0:
        raise WorkerError("ffmpeg failed: " + " | ".join(errlines[-3:])[-400:])


_HEARTBEAT_INTERVAL = 60  # comfortably under the server's lease (remote.py's LEASE_SECONDS, 180s)


class _HeartbeatKeeper:
    """Keeps this job's lease alive with a background heartbeat every _HEARTBEAT_INTERVAL seconds
    for as long as the `with` block runs - for the download/upload phases, which (unlike the
    encode itself, already heartbeat via on_progress) are each a single blocking network call with
    no natural point to check in partway through. Without this, a large file over a slow/home
    network can take longer than the lease to download (or, for a big result, to upload) and the
    server releases it back to the queue mid-transfer - the job then finishes locally but the
    server no longer considers it this worker's, so reporting the result fails and the job silently
    never completes, even though nothing was actually wrong with it."""
    def __init__(self, api: Api, jid: int):
        self.api, self.jid = api, jid
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(_HEARTBEAT_INTERVAL):
            try:
                self.api.heartbeat(self.jid, None, None, None)
            except WorkerError:
                pass  # transient - the lease still has margin, and the next tick tries again

    def __enter__(self) -> "_HeartbeatKeeper":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join(5)


# ---------------------------------------------------------------------- main loop
def run_job(api: Api, job: dict, encoder: str = "cpu") -> None:
    jid = job["job_id"]
    print(f"[{jid}] claimed {job.get('name', jid)}")
    with tempfile.TemporaryDirectory(prefix="nyaworker-") as tmp:
        src = os.path.join(tmp, "source" + os.path.splitext(job.get("name", ""))[1])
        out = os.path.join(tmp, f"job{jid}.mkv")
        # The downloaded source and the encoded output sit side by side in the same tmp dir at
        # once - checked here, before touching the network, so a job that can't possibly fit
        # fails instantly instead of burning a long download+encode only to fail at upload time.
        # Nothing has been created yet at this point, so failing here deletes nothing.
        size = job.get("source_size")
        if size is not None and shutil.disk_usage(tmp).free < size * 2.2:
            raise WorkerError(f"not enough free space here for this job ({size / 1e9:.1f} GB source)")
        print(f"[{jid}] downloading…")
        with _HeartbeatKeeper(api, jid):
            api.download_source(jid, src)
        info = probe(src)
        # No "already skip_codecs" bail-out here on purpose - see encoder.py's run_job for why:
        # the server's own min_saving_pct check on the result is the real safety net, not this.
        cmd = build_command(src, out, info, job, encoder)

        def on_progress(pct, speed, eta):
            print(f"[{jid}] {pct:.1f}%  {speed}  eta {eta}" if pct is not None else f"[{jid}] encoding…")
            api.heartbeat(jid, pct, speed, eta)
        print(f"[{jid}] encoding…")
        run_encode(cmd, info["duration"], on_progress)
        print(f"[{jid}] uploading result…")
        with _HeartbeatKeeper(api, jid):
            api.upload_result(jid, out)
    api.done(jid)
    print(f"[{jid}] done")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", required=True, help="NyaBox server's address (IP or hostname)")
    ap.add_argument("--port", type=int, default=80, help="dashboard port (default: 80)")
    ap.add_argument("--name", default=socket.gethostname(), help="label shown on the dashboard (default: this hostname)")
    ap.add_argument("--password", help="dashboard password (omit to be prompted - not saved anywhere)")
    ap.add_argument("--poll-interval", type=float, default=5, help="seconds between checks when idle")
    ap.add_argument("--encoder", choices=["cpu", "vaapi"], default="cpu",
                    help="cpu = libx265 software encode (default, works anywhere); vaapi = this "
                         "machine's own GPU over VA-API (AMD or Intel, Linux only - needs "
                         "ffmpeg built with vaapi support and read/write access to the render "
                         "node, usually /dev/dri/renderD128 - override with $RENDER_DEVICE)")
    args = ap.parse_args()

    password = args.password or getpass.getpass(f"Dashboard password for {args.server}: ")
    api = Api(args.server, args.port, args.name, password)
    print(f"nyaworker '{args.name}' watching {args.server}:{args.port} - Ctrl+C to stop")

    while True:
        try:
            job = api.next_job()
        except WorkerError as e:
            print(f"(couldn't reach the server: {e})")
            time.sleep(args.poll_interval * 2)
            continue
        if not job:
            time.sleep(args.poll_interval)
            continue
        try:
            run_job(api, job, args.encoder)
        except KeyboardInterrupt:
            print(f"\n[{job['job_id']}] stopping - releasing this job back to the queue")
            try:
                api.release(job["job_id"])
            except WorkerError as e:
                print(f"  (couldn't tell the server - it'll expire on its own in a few minutes: {e})")
            raise
        except WorkerError as e:
            print(f"[{job['job_id']}] failed: {e}")
            try:
                api.failed(job["job_id"], str(e))
            except WorkerError:
                pass  # the lease will just expire instead
        except Exception as e:  # noqa: BLE001 - one bad job must never kill the worker
            print(f"[{job['job_id']}] unexpected error: {e}")
            try:
                api.failed(job["job_id"], str(e)[:500])
            except WorkerError:
                pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nstopping")
        sys.exit(0)
