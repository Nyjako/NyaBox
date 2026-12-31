"""Runs hashcat jobs against one or more target hashes of the same algorithm, on CPU or GPU
(hashcat's own OpenCL backend), reporting live progress/stats into hashcat_jobs/hashcat_results.

Unlike an encoder job (one file in, one file out), the thing worth persisting here is cracked
hash:plaintext pairs - and hashcat finds those out-of-band via its own potfile, not necessarily
through whatever this particular run's -o/--outfile would show. In particular, a run whose targets
are ALL already in the potfile exits instantly without even starting the status-JSON engine (see
_show_results) - so results are captured by periodically asking hashcat `--show` what it already
knows, not by tailing an outfile. The potfile itself lives under each job's own scratch_dir
(--potfile-path), not $HOME, so it survives a container rebuild the same way everything else under
scratch_dir does, and gets the same benefit as an encode job's content_hash caching: a hash cracked
once is instant on every later job that happens to include it again.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from . import db

log = logging.getLogger("mediactl.hashcat")

HASHCAT = os.environ.get("HASHCAT", "hashcat")

# hashcat's stdout is fully (block) buffered whenever it isn't a tty, so if it crashes mid-run -
# as it does on at least one box, SIGSEGV while probing the OpenCL backend - whatever it had
# printed since the last flush is lost with it, leaving only the startup banner to show for a
# crash. Prepending this to every hashcat invocation forces line buffering instead, so each line
# it prints survives even if the next one never comes.
_UNBUFFERED = ["stdbuf", "-oL", "-eL"]

# A curated convenience list, not a hard limit - the UI also accepts a raw numeric -m mode for
# anything not listed here.
ALGORITHMS: list[tuple[int, str]] = [
    (0, "MD5"), (10, "md5($pass.$salt)"), (20, "md5($salt.$pass)"),
    (100, "SHA1"), (110, "sha1($pass.$salt)"), (120, "sha1($salt.$pass)"),
    (1400, "SHA2-256"), (1700, "SHA2-512"), (17400, "SHA3-256"), (17600, "SHA3-512"),
    (600, "BLAKE2b-512"),
    (500, "md5crypt, MD5(Unix), Cisco-IOS $1$"),
    (1800, "sha512crypt $6$, SHA512(Unix)"),
    (7400, "sha256crypt $5$, SHA256(Unix)"),
    (1500, "DES (Unix Crypt)"),
    (3200, "bcrypt $2*$"),
    (8900, "scrypt"),
    (1000, "NTLM"), (3000, "LM"),
    (5500, "NetNTLMv1"), (5600, "NetNTLMv2"),
    (2100, "Domain Cached Credentials 2 (DCC2)"),
    (13100, "Kerberos 5 TGS-REP etype 23"), (18200, "Kerberos 5 AS-REP etype 23"),
    (22000, "WPA-PBKDF2-PMKID+EAPOL (WPA/WPA2)"), (16800, "WPA-PMKID-PBKDF2"),
    (11600, "7-Zip"), (13000, "RAR5"), (12500, "RAR3-hp"),
    (17200, "PKZIP (Compressed)"), (17210, "PKZIP (Uncompressed)"),
    (10500, "PDF 1.4-1.6 (Acrobat 5-8)"), (10700, "PDF 1.7 Level 8 (Acrobat 10-11)"),
    (9400, "MS Office 2007"), (9500, "MS Office 2010"), (9600, "MS Office 2013"),
    (9700, "MS Office <= 2003 MD5+RC4"), (9800, "MS Office <= 2003 SHA1+RC4"),
    (14600, "LUKS v1 (PBKDF2-SHA1)"), (14700, "LUKS v1 (PBKDF2-SHA256)"),
    (6211, "TrueCrypt/VeraCrypt"),
    (122, "macOS v10.4-10.6 (salted SHA1)"), (7100, "macOS v10.8+ (PBKDF2-SHA512)"),
    (400, "phpass, WordPress, phpBB3"),
    (2611, "vBulletin < v3.8.5"),
    (5800, "Android PIN"), (13800, "Windows Phone 8+ PIN/Password"),
]
ALGORITHM_NAMES = dict(ALGORITHMS)

# hashcat attack modes this UI exposes - 9 (Association) is left out, it's rarely used and needs a
# hash-per-candidate mapping this form has no good place for.
ATTACK_MODES = {0, 1, 3, 6, 7}
NEEDS_WORDLIST = {0, 1, 6, 7}   # 1 (combinator) needs a second one too - see NEEDS_WORDLIST2
NEEDS_WORDLIST2 = {1}
NEEDS_MASK = {3, 6, 7}

_DEVICE_HEADER_RE = re.compile(r"Backend Device ID #(\d+)")


def list_devices() -> list[dict]:
    """Parses `hashcat -I`'s device list into [{id, name, type}, ...] (type is hashcat's own
    "CPU"/"GPU"/... label). Never raises - no backend found (or hashcat missing entirely) just
    means an empty list, which the UI shows as "no devices found" and a `device_mode="gpu"` job
    will fail with hashcat's own error instead of silently running on the wrong hardware."""
    try:
        out = subprocess.run([*_UNBUFFERED, HASHCAT, "-I"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("hashcat -I failed: %s", e)
        return []
    devices: list[dict] = []
    cur: dict | None = None
    for line in out.stdout.splitlines():
        m = _DEVICE_HEADER_RE.search(line)
        if m:
            if cur:
                devices.append(cur)
            cur = {"id": int(m.group(1)), "name": "", "type": ""}
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("Type"):
            cur["type"] = s.split(":", 1)[1].strip()
        elif s.startswith("Name"):
            cur["name"] = s.split(":", 1)[1].strip()
    if cur:
        devices.append(cur)
    if not devices:
        # hashcat ran (no exception above) but found nothing to parse - log what it actually
        # said, since otherwise "no devices" and "hashcat is broken/can't see the GPU" look
        # identical from the dashboard's /api/hashcat/devices response.
        reason = f"exit {out.returncode}"
        if out.returncode < 0:
            try:
                reason = f"killed by {signal.Signals(-out.returncode).name}"
            except ValueError:
                pass
        log.warning("hashcat -I found no devices (%s): %s", reason,
                    " | ".join((out.stdout + out.stderr).strip().splitlines()) or "<empty output>")
    return devices


def device_args(mode: str) -> list[str]:
    """-D/--opencl-device-types: 1=CPU, 2=GPU. "auto" leaves it unset entirely - verified against
    a real hashcat 6.2.6 run that a CPU-only OpenCL backend (no GPU at all) is used just fine with
    no -D given at all, so there's no CPU-skipped-by-default behavior here to work around."""
    if mode == "cpu":
        return ["-D", "1"]
    if mode == "gpu":
        return ["-D", "2"]
    return []


def build_command(job: dict, hash_file: str, potfile: str) -> list[str]:
    """Assembles the hashcat command line for one job. `job` is a hashcat_jobs row (or equivalent
    dict) - assumed already validated (see web.py's job-creation endpoint): attack_mode in
    ATTACK_MODES, wordlist/wordlist2/mask present wherever NEEDS_WORDLIST/NEEDS_WORDLIST2/
    NEEDS_MASK call for them."""
    cmd = [HASHCAT, "-m", str(job["hash_mode"]), "-a", str(job["attack_mode"])]
    cmd += device_args(job["device_mode"])
    cmd += ["--status", "--status-json", "--status-timer=2", "--potfile-path", potfile]
    if job.get("rules"):
        cmd += ["-r", job["rules"]]
    if job.get("username"):
        cmd.append("--username")
    if job.get("extra_args"):
        cmd += job["extra_args"].split()
    cmd.append(hash_file)
    cmd += attack_positional_args(job)
    return cmd


def attack_positional_args(job: dict) -> list[str]:
    """The attack-mode-specific positional args that come after the hash file: wordlist for
    straight/hybrid modes, mask for brute-force/hybrid, both wordlists for combinator. Split out of
    build_command so remote_hashcat.py's `--keyspace` probe (which takes the same args but no hash
    file at all) can reuse it instead of duplicating this mapping."""
    mode = job["attack_mode"]
    if mode == 0:
        return [job["wordlist"]]
    if mode == 1:
        return [job["wordlist"], job["wordlist2"]]
    if mode == 3:
        return [job["mask"]]
    if mode == 6:
        return [job["wordlist"], job["mask"]]
    if mode == 7:
        return [job["mask"], job["wordlist"]]
    return []


def _parse_status_line(line: str) -> dict | None:
    """Parses one line of hashcat --status-json output into {progress, speed, devices}, or None if
    the line isn't a status object at all (hashcat prints plenty of banner/progress-bar text to
    the SAME stream too, not just JSON)."""
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    progress = obj.get("progress") or [0, 0]
    pct = min(99.9, 100 * progress[0] / progress[1]) if progress[1] else 0.0
    devices_in = obj.get("devices") or []
    devices = [{"name": d.get("device_name"), "type": d.get("device_type"),
                "speed": d.get("speed"), "temp": d.get("temp"), "util": d.get("util")}
               for d in devices_in]
    total_speed = sum(d.get("speed") or 0 for d in devices_in)
    return {"progress": pct, "speed": f"{total_speed} H/s" if total_speed else "", "devices": devices}


def _read_status(stream, status: dict) -> None:
    for raw in stream:
        parsed = _parse_status_line(raw)
        if parsed:
            status.update(parsed)
        elif raw.strip():
            # Not a status line - could just be banner/progress-bar noise, but hashcat also puts
            # some of its own fatal-error text here rather than on stderr (confirmed: a backend
            # init failure prints "You are probably missing the OpenCL..." on stdout and only the
            # terser "ATTENTION!..." line on stderr) - keep a tail of it so a failure with nothing
            # useful in errlog still has something to show instead of an empty message.
            status["_stdout_tail"].append(raw.strip())


def _failure_tail(errlog: Path, status: dict) -> str:
    """Builds the "hashcat failed: ..." message for a non-zero exit from whatever's actually
    available: errlog (stderr) first, falling back to the last non-JSON lines hashcat printed to
    stdout (see _read_status) when errlog is empty or unhelpful - hashcat splits its own error
    text across both streams, and for some failures (confirmed: a missing/broken OpenCL backend)
    stderr alone is just one terse line while the explanation is on stdout."""
    tail = errlog.read_text(errors="replace").strip().splitlines()[-3:]
    if not tail:
        tail = list(status.get("_stdout_tail", []))[-3:]
    return ("hashcat failed: " + " | ".join(tail))[:500] if tail else "hashcat failed (no output captured)"


def _show_results(job: dict, hash_file: str, potfile: str) -> list[tuple[str, str]]:
    """Asks hashcat what it already knows about hash_file's targets, straight from the potfile -
    this is what actually reveals a crack, whether it happened moments ago in THIS run or was
    already known from a previous one (see module docstring)."""
    cmd = [HASHCAT, "-m", str(job["hash_mode"]), "--show", "--potfile-path", potfile]
    if job.get("username"):
        cmd.append("--username")
    cmd.append(hash_file)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("hashcat --show failed: %s", e)
        return []
    pairs: list[tuple[str, str]] = []
    maxsplit = 2 if job.get("username") else 1
    for line in out.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split(":", maxsplit)
        if len(parts) <= maxsplit:
            continue
        h, plain = (parts[1], parts[2]) if job.get("username") else (parts[0], parts[1])
        pairs.append((h, plain))
    return pairs


def _record_results(jid: int, job: dict, hash_file: str, potfile: str) -> int:
    """Pulls in any newly-revealed hash:plaintext pairs (see _show_results) not already recorded
    for this job, and returns the job's total cracked count so far."""
    pairs = _show_results(job, hash_file, potfile)
    existing = {r["hash"] for r in db.q("SELECT hash FROM hashcat_results WHERE job_id=?", (jid,))}
    for h, plain in pairs:
        if h not in existing:
            db.ex("INSERT INTO hashcat_results(job_id, hash, plaintext, cracked) VALUES(?,?,?,?)",
                  (jid, h, plain, time.time()))
    return len(pairs)


def _renice(pid: int, niced: bool) -> None:
    """Flips an already-running hashcat process's priority - unlike encoder.run_job, which only
    ever needs to decide niceness once (at spawn), a hashcat job can sit running for a long time
    while hashcat_during_dedup/_during_encode's "low_priority" condition comes and goes, so this is
    re-applied periodically (see run_job) rather than fixed for the process's whole lifetime."""
    try:
        subprocess.run(["renice", "-n", "19" if niced else "0", "-p", str(pid)],
                       capture_output=True, timeout=5)
        subprocess.run(["ionice", "-c", "3" if niced else "2", "-p", str(pid)],
                       capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass


class Canceled(Exception):
    pass


# Extension -> decompressor binary. gzip/bzip2/xz/zstd only - whatever a wordlist a user actually
# downloads (e.g. from weakpass.com) tends to come as; anything else (plain text, or an unknown
# extension) is left alone and used as a normal file.
_DECOMPRESSORS = {".gz": "gzip", ".bz2": "bzip2", ".xz": "xz", ".zst": "zstd"}
# Exposed for web.py's job validation: a distributed (remote-workers) job can't use one of these -
# see _prepared_wordlist below for why.
COMPRESSED_EXTS = frozenset(_DECOMPRESSORS)


@contextmanager
def _prepared_wordlist(job: dict):
    """A compressed wordlist/wordlist2 (by extension - see _DECOMPRESSORS) is never decompressed to
    disk: each one gets its own named pipe, fed by the matching decompressor binary in a background
    process, and hashcat is pointed at the pipe instead of the real file - so a multi-gigabyte
    download never needs a second, uncompressed copy sitting next to it. Reading from a FIFO blocks
    once nothing more has been produced, so hashcat's own pause (SIGSTOP) and the decompressor's
    pipe backpressure line up for free; nothing extra to pause/resume here.

    Only used by run_job, which always reads a wordlist once, start to finish - run_slice's
    --skip/--limit needs to seek within the file, which a pipe can't do, so a compressed wordlist is
    refused upfront when distributed/remote workers are in play (see web.py's _validate_hashcat_job)
    rather than silently mishandled here.

    Yields a shallow copy of `job` with wordlist/wordlist2 swapped to their pipe, for build_command
    to consume - the original `job` dict (and its real paths) is left untouched for every other use
    (recording results, re-displaying the job, etc)."""
    patched = dict(job)
    procs: list[subprocess.Popen] = []
    tmpdir: str | None = None
    try:
        for field in ("wordlist", "wordlist2"):
            src = job.get(field)
            tool = _DECOMPRESSORS.get(Path(src).suffix.lower()) if src else None
            if not tool:
                continue
            if tmpdir is None:
                tmpdir = tempfile.mkdtemp(prefix="hc-fifo-")
            fifo = os.path.join(tmpdir, field)
            os.mkfifo(fifo)
            # The shell - in its own child process, not this one - does the `>` open on the FIFO:
            # opening a FIFO for write blocks until a reader shows up, so doing that open here
            # instead would block this worker thread until hashcat gets around to reading it.
            procs.append(subprocess.Popen(
                ["sh", "-c", f"exec {tool} -dc {shlex.quote(src)} > {shlex.quote(fifo)}"]))
            patched[field] = fifo
        yield patched
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def run_job(job: dict, settings: dict, should_pause: Callable[[], bool],
            should_nice: Callable[[], bool]) -> None:
    """Runs one hashcat_jobs row to completion, updating its DB row and hashcat_results as it
    goes. Raises nothing - same contract as encoder.run_job."""
    jid = job["id"]
    started = time.time()
    db.ex("UPDATE hashcat_jobs SET status='running', started=?, progress=0, message=NULL WHERE id=?",
          (started, jid))
    scratch = Path(settings["scratch_dir"])
    scratch.mkdir(parents=True, exist_ok=True)
    hash_file = str(scratch / f"hashcat_job{jid}.hashes")
    potfile = str(scratch / "hashcat.potfile")
    errlog = scratch / f"hashcat_job{jid}.log"
    with open(hash_file, "w") as f:
        f.write(job["hashes"])
        if not job["hashes"].endswith("\n"):
            f.write("\n")

    proc = None
    try:
        with _prepared_wordlist(job) as runjob:
            cmd = build_command(runjob, hash_file, potfile)
            log.info("hashcat job %s: %s", jid, " ".join(cmd))
            niced = should_nice()
            spawn_cmd = ["nice", "-n", "19", "ionice", "-c", "3", *_UNBUFFERED, *cmd] if niced else [*_UNBUFFERED, *cmd]
            with open(errlog, "w") as ef:
                proc = subprocess.Popen(spawn_cmd, stdout=subprocess.PIPE, stderr=ef, text=True, bufsize=1)
                status: dict = {"progress": 0.0, "speed": "", "devices": [], "_stdout_tail": deque(maxlen=10)}
                reader = threading.Thread(target=_read_status, args=(proc.stdout, status), daemon=True)
                reader.start()
                paused = False
                last_check = 0.0
                while proc.poll() is None:
                    time.sleep(1)
                    row = db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))
                    if row and row["status"] == "canceling":
                        if paused:
                            proc.send_signal(signal.SIGCONT)
                        proc.terminate()
                        try:
                            proc.wait(30)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        raise Canceled("canceled")
                    if time.time() - last_check > 10:
                        last_check = time.time()
                        want_pause = should_pause()
                        if want_pause and not paused:
                            proc.send_signal(signal.SIGSTOP)
                            paused = True
                            db.ex("UPDATE hashcat_jobs SET status='paused', "
                                  "message='paused: dedup/encode active' WHERE id=?", (jid,))
                        elif not want_pause and paused:
                            proc.send_signal(signal.SIGCONT)
                            paused = False
                            db.ex("UPDATE hashcat_jobs SET status='running', message=NULL WHERE id=?", (jid,))
                        want_nice = should_nice()
                        if want_nice != niced:
                            niced = want_nice
                            _renice(proc.pid, niced)
                        cracked = _record_results(jid, job, hash_file, potfile)
                        db.ex("UPDATE hashcat_jobs SET cracked_count=? WHERE id=?", (cracked, jid))
                    if not paused:
                        db.ex("UPDATE hashcat_jobs SET progress=?, speed=?, devices_json=? WHERE id=?",
                              (status["progress"], status["speed"], json.dumps(status["devices"]), jid))
                reader.join(5)

        returncode = proc.returncode
        cracked = _record_results(jid, job, hash_file, potfile)
        total = job.get("total_hashes") or 0
        if returncode == 0:
            db.ex("UPDATE hashcat_jobs SET status='done', progress=100, finished=?, cracked_count=?, "
                  "message=? WHERE id=?", (time.time(), cracked, f"cracked {cracked}/{total}", jid))
        elif returncode == 1:
            db.ex("UPDATE hashcat_jobs SET status='done', finished=?, cracked_count=?, "
                  "message=? WHERE id=?",
                  (time.time(), cracked, f"exhausted - cracked {cracked}/{total}", jid))
        else:
            db.ex("UPDATE hashcat_jobs SET status='failed', finished=?, cracked_count=?, message=? "
                  "WHERE id=?", (time.time(), cracked, _failure_tail(errlog, status), jid))
    except Canceled:
        cracked = _record_results(jid, job, hash_file, potfile)
        db.ex("UPDATE hashcat_jobs SET status='canceled', finished=?, cracked_count=?, "
              "message='canceled' WHERE id=?", (time.time(), cracked, jid))
    except Exception as e:  # noqa: BLE001 - a bad job must never crash the worker
        log.exception("hashcat job %s failed", jid)
        db.ex("UPDATE hashcat_jobs SET status='failed', finished=?, message=? WHERE id=?",
              (time.time(), str(e)[:500], jid))
    finally:
        if os.path.exists(hash_file):
            os.remove(hash_file)
        row = db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))
        if errlog.exists() and row and row["status"] != "failed":
            errlog.unlink(missing_ok=True)


def run_slice(job: dict, settings: dict, skip: int, limit: int, should_pause: Callable[[], bool],
              should_nice: Callable[[], bool], is_canceled: Callable[[], bool],
              on_cracked: Callable[[list[tuple[str, str]]], None],
              on_status: Callable[[dict], None] | None = None) -> tuple[str, str]:
    """Runs one --skip/--limit keyspace slice of a distributable job (see remote_hashcat.py) -
    used by the local worker thread's own share of one. Deliberately separate from run_job rather
    than a parameterized variant of it: run_job owns a hashcat_jobs row outright and writes
    straight to it and to hashcat_results, while a slice is one of possibly several workers (local
    and remote) sharing a job, so it never touches either table directly - new cracks go through
    on_cracked instead, letting the caller decide where they land (hashcat_results, for the local
    slice - see worker.py; POSTed back to the server for a remote one, see scripts/nyahashworker.py).
    on_status, if given, is called every ~10s with this slice's own {"progress", "speed",
    "devices"} - just this one slice's view, not a true job-wide aggregate across every worker,
    but still live-ish feedback for the common case of one worker at a time touching a job.
    Returns (outcome, message): outcome is "done" (this slice's range is exhausted, cracked or
    not), "canceled", or "failed"."""
    jid = job["id"]
    scratch = Path(settings["scratch_dir"])
    scratch.mkdir(parents=True, exist_ok=True)
    hash_file = str(scratch / f"hashcat_job{jid}.hashes")
    potfile = str(scratch / "hashcat.potfile")
    errlog = scratch / f"hashcat_job{jid}_slice.log"
    with open(hash_file, "w") as f:
        f.write(job["hashes"])
        if not job["hashes"].endswith("\n"):
            f.write("\n")

    proc = None
    failed = False
    seen: set[str] = set()

    def report_new() -> None:
        pairs = [(h, p) for h, p in _show_results(job, hash_file, potfile) if h not in seen]
        if pairs:
            seen.update(h for h, _ in pairs)
            on_cracked(pairs)

    try:
        # limit=0 means "to the end of the keyspace" (see remote_hashcat._plan_slices) - hashcat
        # itself refuses a literal "--limit 0" ("Invalid --limit value specified"), so it's only
        # passed when there's an actual upper bound.
        cmd = build_command(job, hash_file, potfile) + ["--skip", str(skip)]
        if limit:
            cmd += ["--limit", str(limit)]
        niced = should_nice()
        spawn_cmd = ["nice", "-n", "19", "ionice", "-c", "3", *_UNBUFFERED, *cmd] if niced else [*_UNBUFFERED, *cmd]
        with open(errlog, "w") as ef:
            proc = subprocess.Popen(spawn_cmd, stdout=subprocess.PIPE, stderr=ef, text=True, bufsize=1)
            status: dict = {"progress": 0.0, "speed": "", "devices": [], "_stdout_tail": deque(maxlen=10)}
            reader = threading.Thread(target=_read_status, args=(proc.stdout, status), daemon=True)
            reader.start()
            paused = False
            last_check = 0.0
            while proc.poll() is None:
                time.sleep(1)
                if is_canceled():
                    if paused:
                        proc.send_signal(signal.SIGCONT)
                    proc.terminate()
                    try:
                        proc.wait(30)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    raise Canceled("canceled")
                if time.time() - last_check > 10:
                    last_check = time.time()
                    want_pause = should_pause()
                    if want_pause and not paused:
                        proc.send_signal(signal.SIGSTOP)
                        paused = True
                    elif not want_pause and paused:
                        proc.send_signal(signal.SIGCONT)
                        paused = False
                    want_nice = should_nice()
                    if want_nice != niced:
                        niced = want_nice
                        _renice(proc.pid, niced)
                    report_new()
                    if on_status:
                        on_status(dict(status))
            reader.join(5)
        returncode = proc.returncode
        report_new()
        if returncode in (0, 1):
            return "done", ""
        failed = True
        return "failed", _failure_tail(errlog, status)
    except Canceled:
        return "canceled", "canceled"
    except Exception as e:  # noqa: BLE001 - a bad slice must never crash the worker
        log.exception("hashcat slice of job %s failed", jid)
        failed = True
        return "failed", str(e)[:500]
    finally:
        # Kept on failure (same as run_job's own errlog) - the "failed" message is only ever a
        # truncated 3-line tail (see _failure_tail), and a GPU/OpenCL backend crash is exactly the
        # kind of failure where the full output actually matters for diagnosing it afterward.
        if errlog.exists() and not failed:
            errlog.unlink(missing_ok=True)


__all__ = ["ALGORITHMS", "ALGORITHM_NAMES", "ATTACK_MODES", "NEEDS_WORDLIST", "NEEDS_WORDLIST2",
           "NEEDS_MASK", "list_devices", "device_args", "build_command", "attack_positional_args",
           "run_job", "run_slice"]
