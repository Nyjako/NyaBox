#!/usr/bin/env python3
"""nyaworker - lets this computer help a NyaBox server encode, whenever it happens to be running.

Run it on any other machine on the same network as your NyaBox server:

    python3 nyaworker.py --server <server-ip-or-hostname>

It then asks for the dashboard's password (the same one you log into the dashboard with - no
separate account needed) and starts asking the server for queued encode jobs. Stop it any time
with Ctrl+C; whatever it was working on just goes back into the server's queue.

Requirements on THIS machine: Python 3.9+, ffmpeg + ffprobe on PATH, and (on Linux/macOS) the
`smbclient` command (Debian/Ubuntu: `apt install smbclient`, Arch: `pacman -S smbclient`, macOS:
`brew install samba`) to reach the server's SMB share. Windows has everything it needs built in.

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
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

SHARE_NAME = "nyabox"
SHARE_USER = "nyabox"
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")
RENDER_DEVICE = os.environ.get("RENDER_DEVICE", "/dev/dri/renderD128")
MKV_INCOMPATIBLE_SUBS = {"mov_text", "eia_608"}


class WorkerError(Exception):
    """Something this script can't recover from on its own - reported back as a failed job."""


# ---------------------------------------------------------------------- dashboard API
class Api:
    def __init__(self, server: str, port: int, name: str, password: str):
        self.base = f"http://{server}:{port}"
        self.name = name
        auth = base64.b64encode(f"{name}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {auth}", "Content-Type": "application/json"}

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers=self.headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            raise WorkerError(f"{method} {path} -> {e.code}: {detail[:300]}") from e
        except urllib.error.URLError as e:
            raise WorkerError(f"can't reach {self.base}: {e}") from e
        except TimeoutError as e:
            # Raised directly by the socket layer (not wrapped in URLError) when the connection
            # itself succeeded but the server just never answered in time - a slow/overloaded
            # server, not something this script can do anything about beyond retrying later, same
            # as the URLError case just above.
            raise WorkerError(f"{self.base}{path} timed out waiting for a response: {e}") from e

    def next_job(self) -> dict | None:
        return self._call("GET", "/api/remote/jobs/next").get("job")

    def heartbeat(self, jid: int, progress: float | None, speed: str | None, eta: float | None) -> None:
        self._call("POST", f"/api/remote/jobs/{jid}/heartbeat",
                   {"progress": progress, "speed": speed, "eta": eta})

    def done(self, jid: int) -> None:
        self._call("POST", f"/api/remote/jobs/{jid}/done")

    def failed(self, jid: int, message: str) -> None:
        self._call("POST", f"/api/remote/jobs/{jid}/failed", {"message": message})


# ---------------------------------------------------------------------- SMB file transfer
# No persistent mount, no root/admin privileges needed: each transfer is its own short-lived
# connection, which also means there's nothing to clean up if this script is killed mid-job.
def smb_get(server: str, password: str, rel_path: str, local_path: str) -> None:
    if platform.system() == "Windows":
        _net_use(server, password)
        shutil.copyfile(_unc(server, rel_path), local_path)
    else:
        _smbclient(server, password, f'get "{rel_path}" "{local_path}"')


def smb_put(server: str, password: str, local_path: str, rel_path: str) -> None:
    if platform.system() == "Windows":
        _net_use(server, password)
        shutil.copyfile(local_path, _unc(server, rel_path))
    else:
        _smbclient(server, password, f'put "{local_path}" "{rel_path}"')


def _unc(server: str, rel_path: str) -> str:
    return f"\\\\{server}\\{SHARE_NAME}\\" + rel_path.replace("/", "\\")


def _net_use(server: str, password: str) -> None:
    subprocess.run(["net", "use", f"\\\\{server}\\{SHARE_NAME}", password, f"/user:{SHARE_USER}"],
                    capture_output=True, text=True)  # ignore errors - e.g. "already connected"


def _smbclient(server: str, password: str, command: str) -> None:
    if not shutil.which("smbclient"):
        raise WorkerError("smbclient not found - install it (see the top of this script) or run this on Windows")
    env = {**os.environ, "PASSWD": password}
    r = subprocess.run(["smbclient", f"//{server}/{SHARE_NAME}", "-U", SHARE_USER, "-c", command],
                        capture_output=True, text=True, env=env, timeout=1800)
    if r.returncode != 0:
        raise WorkerError(f"smbclient {command.split()[0]} failed: {(r.stderr or r.stdout).strip()[-300:]}")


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


# ---------------------------------------------------------------------- main loop
def run_job(api: Api, server: str, password: str, job: dict, encoder: str = "cpu") -> None:
    jid = job["job_id"]
    print(f"[{jid}] claimed {job['source_rel']}")
    with tempfile.TemporaryDirectory(prefix="nyaworker-") as tmp:
        src = os.path.join(tmp, "source" + os.path.splitext(job["source_rel"])[1])
        out = os.path.join(tmp, f"job{jid}.mkv")
        # The downloaded source and the encoded output sit side by side in the same tmp dir at
        # once - checked here, before touching the network, so a job that can't possibly fit
        # fails instantly instead of burning a long download+encode only to fail at upload time.
        # Nothing has been created yet at this point, so failing here deletes nothing.
        size = job.get("source_size")
        if size is not None and shutil.disk_usage(tmp).free < size * 2.2:
            raise WorkerError(f"not enough free space here for this job ({size / 1e9:.1f} GB source)")
        print(f"[{jid}] downloading…")
        smb_get(server, password, job["source_rel"], src)
        api.heartbeat(jid, 0.0, None, None)  # renew the lease - the download alone can take a while
        info = probe(src)
        if info["codec"] in job["skip_codecs"]:
            api.failed(jid, f"already {info['codec']}")
            return
        cmd = build_command(src, out, info, job, encoder)

        def on_progress(pct, speed, eta):
            print(f"[{jid}] {pct:.1f}%  {speed}  eta {eta}" if pct is not None else f"[{jid}] encoding…")
            api.heartbeat(jid, pct, speed, eta)
        print(f"[{jid}] encoding…")
        run_encode(cmd, info["duration"], on_progress)
        print(f"[{jid}] uploading result…")
        smb_put(server, password, out, job["output_rel"])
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
            run_job(api, args.server, password, job, args.encoder)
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
        print("\nstopping - any job in progress goes back to the server's queue")
        sys.exit(0)
