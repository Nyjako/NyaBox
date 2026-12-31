#!/usr/bin/env python3
"""nyahashworker - lets this computer help a NyaBox server crack a hashcat job, whenever it
happens to be running.

Run it on any other machine on the same network as your NyaBox server:

    python3 nyahashworker.py --server <server-ip-or-hostname>

It then asks for the dashboard's password (the same one you log into the dashboard with - no
separate account needed) and starts asking the server for a keyspace slice to work on. A
distributable job's whole keyspace is split into several slices, so this machine, the server's own
local worker, and any other nyahashworker instances can each crack a different slice of the SAME
job at once - that's where the actual speed-up comes from (unlike nyaworker.py's encode jobs,
which are always claimed by exactly one worker at a time). Stop it any time with Ctrl+C; whatever
slice it was working on just goes back up for grabs.

Requirements on THIS machine: just Python 3.9+ and hashcat on PATH, with whatever OpenCL backend
you want it to use (CPU-only is fine) already set up. A hashcat job's own inputs are tiny compared
to an encode job's source video - the hash list is a few bytes to a few KB, and a wordlist/rules
file is static and only ever downloaded once per name, then cached locally under
~/.cache/nyahashworker/ (see WORDLIST_CACHE_DIR below) for every future slice that reuses it.

Pick --device-mode (cpu/gpu/auto, default auto) for THIS machine's own hardware - a local choice,
same spirit as nyaworker.py's own --encoder flag; the job's mode/attack settings still come from
the server.

Before this works, turn on both "Hashcat cracking panel" and its "Remote hashcat workers" setting
in the server dashboard's Settings page.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HASHCAT = os.environ.get("HASHCAT", "hashcat")
WORDLIST_CACHE_DIR = Path(os.environ.get("NYAHASHWORKER_CACHE_DIR", "~/.cache/nyahashworker")).expanduser()
_CHUNK = 4 * 1024 * 1024


class WorkerError(Exception):
    """Something this script can't recover from on its own - reported back as a failed slice."""


# ---------------------------------------------------------------------- dashboard API + transfer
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
            raise WorkerError(f"{req.full_url} timed out waiting for a response: {e}") from e

    def _call(self, method: str, path: str, query: dict | None = None, body: dict | None = None) -> dict:
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self.headers, method=method)
        with self._open(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")

    def next_slice(self) -> dict | None:
        return self._call("GET", "/api/remote/hashcat/next-slice").get("slice")

    def wordlist_info(self, kind: str, name: str) -> dict:
        return self._call("GET", "/api/remote/hashcat/wordlist-info", {"kind": kind, "name": name})

    def download_wordlist(self, kind: str, name: str, dest_path: str) -> None:
        url = self.base + "/api/remote/hashcat/wordlist?" + urllib.parse.urlencode({"kind": kind, "name": name})
        req = urllib.request.Request(url, headers=self.headers, method="GET")
        tmp = dest_path + ".part"
        with self._open(req, timeout=1800) as r, open(tmp, "wb") as f:
            while chunk := r.read(_CHUNK):
                f.write(chunk)
        os.replace(tmp, dest_path)

    def heartbeat(self, jid: int, slice_id: int, progress: float | None, speed: str | None,
                  devices: list | None) -> None:
        self._call("POST", f"/api/remote/hashcat/{jid}/heartbeat", {"slice_id": slice_id},
                   {"progress": progress, "speed": speed, "devices": devices})

    def report_cracked(self, jid: int, pairs: list[tuple[str, str]]) -> None:
        if pairs:
            self._call("POST", f"/api/remote/hashcat/{jid}/cracked", body={"pairs": pairs})

    def slice_done(self, jid: int, slice_id: int) -> None:
        self._call("POST", f"/api/remote/hashcat/{jid}/slice-done", {"slice_id": slice_id})

    def slice_failed(self, jid: int, slice_id: int, message: str) -> None:
        self._call("POST", f"/api/remote/hashcat/{jid}/slice-failed", {"slice_id": slice_id},
                   {"message": message})

    def slice_release(self, jid: int, slice_id: int) -> None:
        self._call("POST", f"/api/remote/hashcat/{jid}/slice-release", {"slice_id": slice_id})


# ---------------------------------------------------------------------- wordlist caching
def cached_path(kind: str, name: str) -> Path:
    return WORDLIST_CACHE_DIR / kind / name


def ensure_cached(api: Api, kind: str, name: str) -> str:
    """Downloads a wordlist/rules file only if this machine doesn't already have a byte-identical
    copy cached under its name - the whole point of running this script instead of nyaworker.py is
    that these files, unlike an encode job's source video, are the same for every job that reuses
    them, so they're worth fetching exactly once per machine."""
    dest = cached_path(kind, name)
    info = api.wordlist_info(kind, name)
    if dest.exists():
        st = dest.stat()
        if st.st_size == info["size"] and abs(st.st_mtime - info["mtime"]) < 1:
            return str(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"  fetching {kind} '{name}' ({info['size'] / 1e6:.1f} MB)…")
    api.download_wordlist(kind, name, str(dest))
    os.utime(dest, (info["mtime"], info["mtime"]))
    return str(dest)


# ---------------------------------------------------------------------- hashcat
# A trimmed, intentionally duplicated copy of mediactl.hashcat's device/status/results handling -
# this script runs on a different machine with no access to that package (same precedent as
# nyaworker.py not importing mediactl.encoder).
def device_args(mode: str) -> list[str]:
    if mode == "gpu":
        return ["-D", "2"]
    if mode == "cpu":
        return ["-D", "1"]
    return []


def parse_status_line(line: str) -> dict | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        data = json.loads(line)
    except ValueError:
        return None
    devices = [{"name": d.get("device_name"), "speed": d.get("speed"), "temp": d.get("temp"),
                "util": d.get("util")} for d in data.get("devices", [])]
    total_speed = sum(d.get("speed") or 0 for d in data.get("devices", []))
    progress = data.get("progress") or [0, 1]
    pct = (progress[0] / progress[1] * 100) if len(progress) == 2 and progress[1] else 0.0
    return {"progress": pct, "speed": f"{total_speed / 1e6:.1f} MH/s" if total_speed else "",
            "devices": devices, "recovered": (data.get("recovered_hashes") or [0, 0])[0]}


def show_results(mode: int, hash_file: str, potfile: str, username: bool) -> list[tuple[str, str]]:
    cmd = [HASHCAT, "-m", str(mode), "--show", "--potfile-path", potfile]
    if username:
        cmd.append("--username")
    cmd.append(hash_file)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    pairs = []
    maxsplit = 2 if username else 1
    for line in out.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split(":", maxsplit)
        if len(parts) <= maxsplit:
            continue
        h, plain = (parts[1], parts[2]) if username else (parts[0], parts[1])
        pairs.append((h, plain))
    return pairs


def build_command(sl: dict, hash_file: str, potfile: str, device_mode: str) -> list[str]:
    cmd = [HASHCAT, "-m", str(sl["hash_mode"]), "-a", str(sl["attack_mode"]), *device_args(device_mode),
           "--status", "--status-json", "--status-timer=2", "--potfile-path", potfile]
    if sl.get("rules"):
        cmd += ["-r", sl["rules"]]
    if sl.get("username"):
        cmd.append("--username")
    if sl.get("extra_args"):
        cmd += sl["extra_args"].split()
    cmd.append(hash_file)
    mode = sl["attack_mode"]
    if mode == 0:
        cmd.append(sl["wordlist"])
    elif mode == 1:
        cmd += [sl["wordlist"], sl["wordlist2"]]
    elif mode == 3:
        cmd.append(sl["mask"])
    elif mode == 6:
        cmd += [sl["wordlist"], sl["mask"]]
    elif mode == 7:
        cmd += [sl["mask"], sl["wordlist"]]
    cmd += ["--skip", str(sl["skip"])]
    if sl["limit"]:
        cmd += ["--limit", str(sl["limit"])]
    return cmd


_HEARTBEAT_INTERVAL = 60  # comfortably under the server's lease (remote_hashcat.LEASE_SECONDS, 180s)


def run_slice(api: Api, sl: dict, tmp_dir: str, device_mode: str) -> None:
    jid, slice_id = sl["job_id"], sl["slice_id"]
    print(f"[{jid}/{slice_id}] claimed {sl.get('name') or jid} "
          f"(skip={sl['skip']} limit={sl['limit'] or 'all'})")
    wordlist = ensure_cached(api, "wordlist", sl["wordlist"]) if sl.get("wordlist") else None
    wordlist2 = ensure_cached(api, "wordlist", sl["wordlist2"]) if sl.get("wordlist2") else None
    rules = ensure_cached(api, "rules", sl["rules"]) if sl.get("rules") else None
    run_sl = {**sl, "wordlist": wordlist, "wordlist2": wordlist2, "rules": rules}

    hash_file = os.path.join(tmp_dir, f"job{jid}.hashes")
    potfile = os.path.join(tmp_dir, "hashcat.potfile")
    with open(hash_file, "w") as f:
        f.write(sl["hashes"])
        if not sl["hashes"].endswith("\n"):
            f.write("\n")

    cmd = build_command(run_sl, hash_file, potfile, device_mode)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    errlines: list[str] = []
    stderr_thread = threading.Thread(target=lambda: errlines.extend(proc.stderr), daemon=True)
    stderr_thread.start()
    seen: set[str] = set()
    last_report, last_heartbeat = 0.0, 0.0

    def report_new() -> None:
        pairs = [(h, p) for h, p in show_results(sl["hash_mode"], hash_file, potfile, bool(sl.get("username")))
                  if h not in seen]
        if pairs:
            seen.update(h for h, _ in pairs)
            print(f"[{jid}/{slice_id}] cracked {len(pairs)} new")
            api.report_cracked(jid, pairs)

    for raw in proc.stdout:
        status = parse_status_line(raw)
        if status and time.time() - last_report > 10:
            last_report = time.time()
            print(f"[{jid}/{slice_id}] {status['progress']:.1f}%  {status['speed']}")
            report_new()
        if time.time() - last_heartbeat > _HEARTBEAT_INTERVAL:
            last_heartbeat = time.time()
            api.heartbeat(jid, slice_id, status["progress"] if status else None,
                         status["speed"] if status else None, status["devices"] if status else None)
    proc.wait()
    stderr_thread.join(5)
    report_new()
    if proc.returncode not in (0, 1):
        raise WorkerError("hashcat failed: " + " | ".join(errlines[-3:])[-400:])
    api.slice_done(jid, slice_id)
    print(f"[{jid}/{slice_id}] done")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", required=True, help="NyaBox server's address (IP or hostname)")
    ap.add_argument("--port", type=int, default=80, help="dashboard port (default: 80)")
    ap.add_argument("--name", default=socket.gethostname(), help="label shown on the dashboard (default: this hostname)")
    ap.add_argument("--password", help="dashboard password (omit to be prompted - not saved anywhere)")
    ap.add_argument("--poll-interval", type=float, default=5, help="seconds between checks when idle")
    ap.add_argument("--device-mode", choices=["auto", "cpu", "gpu"], default="auto",
                    help="which of THIS machine's own hashcat backends to use (default: auto)")
    args = ap.parse_args()

    password = args.password or getpass.getpass(f"Dashboard password for {args.server}: ")
    api = Api(args.server, args.port, args.name, password)
    print(f"nyahashworker '{args.name}' watching {args.server}:{args.port} - Ctrl+C to stop")

    while True:
        try:
            sl = api.next_slice()
        except WorkerError as e:
            print(f"(couldn't reach the server: {e})")
            time.sleep(args.poll_interval * 2)
            continue
        if not sl:
            time.sleep(args.poll_interval)
            continue
        with tempfile.TemporaryDirectory(prefix="nyahashworker-") as tmp:
            try:
                run_slice(api, sl, tmp, args.device_mode)
            except KeyboardInterrupt:
                print(f"\n[{sl['job_id']}/{sl['slice_id']}] stopping - releasing this slice")
                try:
                    api.slice_release(sl["job_id"], sl["slice_id"])
                except WorkerError as e:
                    print(f"  (couldn't tell the server - it'll expire on its own in a few minutes: {e})")
                raise
            except WorkerError as e:
                print(f"[{sl['job_id']}/{sl['slice_id']}] failed: {e}")
                try:
                    api.slice_failed(sl["job_id"], sl["slice_id"], str(e))
                except WorkerError:
                    pass  # the lease will just expire instead
            except Exception as e:  # noqa: BLE001 - one bad slice must never kill the worker
                print(f"[{sl['job_id']}/{sl['slice_id']}] unexpected error: {e}")
                try:
                    api.slice_failed(sl["job_id"], sl["slice_id"], str(e)[:500])
                except WorkerError:
                    pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nstopping")
        sys.exit(0)
