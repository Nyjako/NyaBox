"""Lets a separate machine on the LAN help crack a hashcat job's keyspace - same "lend a spare
machine a hand" idea as remote.py, reusing the exact same claim/lease/heartbeat shape and the same
admin-password HTTP Basic auth, but splittable: an encode job (remote.py) is claimed by exactly one
worker start-to-finish, while a hashcat job's keyspace is carved into slices up front (see
_plan_slices) so several workers - local and remote - can each hold a different --skip/--limit
range of the SAME job at once. That's where the actual speed-up comes from; unlike remote.py there
is no per-job "whole file" transfer either - a slice's inputs are the job's own (tiny) hash list
plus a wordlist/rules file a remote worker only ever needs to fetch once and can cache locally
(see scripts/nyahashworker.py).

The local worker thread (see worker.py's _hashcat_loop, only when hashcat_remote_workers_enabled is
on) calls claim_next_slice/report_cracked/slice_done/etc. exactly the same way a remote worker does
over HTTP (see web.py's /api/remote/hashcat/* routes) - "local" is just another worker name.
"""
from __future__ import annotations

import json
import logging
import subprocess
import time

from . import db
from .hashcat import HASHCAT, attack_positional_args

log = logging.getLogger("mediactl.remote_hashcat")

LEASE_SECONDS = 180
SLICES_PER_JOB = 16  # aim for this many slices across a job's whole keyspace


class RemoteHashcatError(Exception):
    pass


def release_expired_leases() -> None:
    """An expired slice goes back to 'pending' - its range is reclaimed by the next claim, same
    spirit as remote.py's job-lease expiry, just a state flip instead of a full requeue since a
    slice has no owning jobs-table row of its own to reset."""
    db.ex("UPDATE hashcat_slices SET status='pending', worker=NULL, lease_expires=NULL "
          "WHERE status='running' AND lease_expires < ?", (time.time(),))


def _keyspace(job: dict) -> int:
    """hashcat --keyspace for this job's mode/attack/wordlist/mask/rules - the same positional
    args build_command would pass, just with no hash file and no device/status flags at all (a
    keyspace is a property of the attack configuration alone, not of the target hashes or
    hardware). 0 means "couldn't be determined" (bad wordlist path, an attack mode/combination
    hashcat refuses to size up, ...) - the caller then plans a single unsplit slice covering
    "everything" instead of giving up on distributing it entirely."""
    cmd = [HASHCAT, "-m", str(job["hash_mode"]), "-a", str(job["attack_mode"]), "--keyspace"]
    if job.get("rules"):
        cmd += ["-r", job["rules"]]
    if job.get("username"):
        cmd.append("--username")
    cmd += attack_positional_args(job)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return int(out.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError) as e:
        log.warning("hashcat --keyspace failed for job %s: %s", job.get("id"), e)
        return 0


def _plan_slices(job_id: int, keyspace: int) -> None:
    """Carves a job's whole keyspace into SLICES_PER_JOB contiguous, non-overlapping 'pending'
    rows, once - the first time any worker claims a slice of it. keyspace <= 0 (see _keyspace)
    gets a single slice covering everything (skip=0, limit=0 - hashcat's own meaning for "no
    limit")."""
    if keyspace <= 0:
        db.ex("INSERT INTO hashcat_slices(job_id, skip, limit_, status, created) "
              "VALUES(?,0,0,'pending',?)", (job_id, time.time()))
        return
    chunk = max(1, -(-keyspace // SLICES_PER_JOB))  # ceil division - every slice but the last is this size
    skip = 0
    while skip < keyspace:
        limit = min(chunk, keyspace - skip)
        db.ex("INSERT INTO hashcat_slices(job_id, skip, limit_, status, created) "
              "VALUES(?,?,?,'pending',?)", (job_id, skip, limit, time.time()))
        skip += limit


def claim_next_slice(worker_name: str) -> dict | None:
    """Claims the next available keyspace range for `worker_name` - None if there's no
    distributable job with a 'pending' slice left to claim right now (nothing queued, or
    everything already claimed/done)."""
    release_expired_leases()
    job = db.q1("SELECT * FROM hashcat_jobs WHERE status IN ('queued','running') "
                "ORDER BY priority DESC, id LIMIT 1")
    if not job:
        return None
    if job["keyspace"] is None:
        ks = _keyspace(job)
        db.ex("UPDATE hashcat_jobs SET keyspace=? WHERE id=?", (ks, job["id"]))
        _plan_slices(job["id"], ks)
    if job["status"] == "queued":
        db.ex("UPDATE hashcat_jobs SET status='running', started=? WHERE id=?", (time.time(), job["id"]))

    lease = time.time() + LEASE_SECONDS
    row = db.q1(
        "UPDATE hashcat_slices SET status='running', worker=?, lease_expires=? "
        "WHERE id = (SELECT id FROM hashcat_slices WHERE job_id=? AND status='pending' "
        "ORDER BY id LIMIT 1) RETURNING *", (worker_name, lease, job["id"]))
    if not row:
        return None
    return {"slice_id": row["id"], "job_id": job["id"], "name": job["name"],
            "hash_mode": job["hash_mode"], "attack_mode": job["attack_mode"],
            "hashes": job["hashes"], "wordlist": job["wordlist"], "wordlist2": job["wordlist2"],
            "rules": job["rules"], "mask": job["mask"], "username": job["username"],
            "extra_args": job["extra_args"], "skip": row["skip"], "limit": row["limit_"],
            "lease_seconds": LEASE_SECONDS}


def _own_slice(job_id: int, slice_id: int, worker_name: str) -> dict:
    row = db.q1("SELECT * FROM hashcat_slices WHERE id=? AND job_id=?", (slice_id, job_id))
    if not row or row["worker"] != worker_name:
        raise RemoteHashcatError("not your slice (its lease expired, or someone else claimed it)")
    job = db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (job_id,))
    # 'queued' is also accepted here: a crash/restart resets a distributed job's own row back to
    # 'queued' (worker.py's startup recovery, same as any other hashcat_jobs row) even while a
    # remote worker is still genuinely, healthily running one of its slices - that worker must not
    # be told to stop just because the local server bounced. claim_next_slice flips it straight
    # back to 'running' on its own next claim either way.
    if not job or job["status"] not in ("running", "queued"):
        raise RemoteHashcatError("job is no longer active - stop and discard this slice")
    return row


def heartbeat(job_id: int, slice_id: int, worker_name: str, progress: float | None = None,
              speed: str | None = None, devices: list | None = None) -> None:
    """Also used to push this slice's own live progress/speed/devices onto the job row - not a
    true aggregate across every worker touching a distributed job, just the latest reporter's
    view, same simplification hashcat.run_slice's on_status makes for the local worker."""
    _own_slice(job_id, slice_id, worker_name)
    db.ex("UPDATE hashcat_slices SET lease_expires=? WHERE id=?", (time.time() + LEASE_SECONDS, slice_id))
    if progress is not None:
        db.ex("UPDATE hashcat_jobs SET progress=?, speed=?, devices_json=? WHERE id=?",
              (progress, speed, json.dumps(devices) if devices is not None else None, job_id))


def report_cracked(job_id: int, worker_name: str, pairs: list[tuple[str, str]]) -> int:
    """Inserts newly-cracked hash:plaintext pairs as soon as a worker (local or remote) finds them
    - not just at slice end - so a slice claimed just after already knows to skip them (there's no
    shared potfile across machines the way a single box's own runs get for free - see hashcat.py's
    module docstring). Returns the job's updated cracked_count."""
    existing = {r["hash"] for r in db.q("SELECT hash FROM hashcat_results WHERE job_id=?", (job_id,))}
    for h, plain in pairs:
        if h not in existing:
            db.ex("INSERT INTO hashcat_results(job_id, hash, plaintext, cracked) VALUES(?,?,?,?)",
                  (job_id, h, plain, time.time()))
            existing.add(h)
    cracked = len(existing)
    db.ex("UPDATE hashcat_jobs SET cracked_count=? WHERE id=?", (cracked, job_id))
    return cracked


def slice_done(job_id: int, slice_id: int, worker_name: str) -> None:
    _own_slice(job_id, slice_id, worker_name)
    db.ex("UPDATE hashcat_slices SET status='done' WHERE id=?", (slice_id,))
    _settle_job_if_finished(job_id)


def slice_failed(job_id: int, slice_id: int, worker_name: str, message: str) -> None:
    """A slice worker hit an error partway through - its range just goes back to 'pending' (same
    as an expired lease) rather than failing the whole job: another worker, or this one next pass,
    can still pick that range back up."""
    row = db.q1("SELECT * FROM hashcat_slices WHERE id=? AND job_id=?", (slice_id, job_id))
    if row and row["worker"] == worker_name:
        db.ex("UPDATE hashcat_slices SET status='pending', worker=NULL, lease_expires=NULL WHERE id=?",
              (slice_id,))
    log.warning("hashcat slice %s (job %s, worker %s) failed: %s", slice_id, job_id, worker_name, message)
    _settle_job_if_finished(job_id)


def release_slice(job_id: int, slice_id: int, worker_name: str) -> None:
    """The worker is stopping cleanly with this slice still claimed - same idea as
    remote.release_job: put the range back up for grabs right away rather than waiting out the
    lease."""
    row = db.q1("SELECT * FROM hashcat_slices WHERE id=? AND job_id=?", (slice_id, job_id))
    if row and row["worker"] == worker_name:
        db.ex("UPDATE hashcat_slices SET status='pending', worker=NULL, lease_expires=NULL WHERE id=?",
              (slice_id,))
    _settle_job_if_finished(job_id)


def cancel_job(job_id: int) -> None:
    """Called once (from web.py's cancel endpoint) right after a distributed job's status flips to
    'canceling' - settles it immediately if nothing is currently running (otherwise the next
    slice_done/slice_failed/release_slice call does it, once whatever's still running notices -
    see _own_slice, which starts rejecting calls for a job that isn't 'running' anymore)."""
    _settle_job_if_finished(job_id)


def _settle_job_if_finished(job_id: int) -> None:
    """Closes a distributed job out once nothing is left running: 'canceled' if it was being
    canceled, otherwise 'done' once every one of its planned slices has reached 'done'. A job with
    no hashcat_slices rows at all (not actually distributed) is left alone - its ordinary
    hashcat.run_job already owns that job's whole lifecycle by itself. 'queued' is accepted too -
    see _own_slice's comment on why a crash/restart can leave a still-distributing job there."""
    job = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (job_id,))
    if not job or job["status"] not in ("running", "queued", "canceling"):
        return
    if not db.q1("SELECT 1 FROM hashcat_slices WHERE job_id=?", (job_id,)):
        return
    running = db.q1("SELECT COUNT(*) n FROM hashcat_slices WHERE job_id=? AND status='running'",
                    (job_id,))["n"]
    if running:
        return
    if job["status"] == "canceling":
        db.ex("UPDATE hashcat_jobs SET status='canceled', finished=? WHERE id=?", (time.time(), job_id))
        return
    pending = db.q1("SELECT COUNT(*) n FROM hashcat_slices WHERE job_id=? AND status='pending'",
                    (job_id,))["n"]
    if pending:
        return
    cracked, total = job["cracked_count"] or 0, job["total_hashes"] or 0
    done = cracked >= total and total > 0
    message = f"cracked {cracked}/{total}" if done else f"exhausted - cracked {cracked}/{total}"
    db.ex("UPDATE hashcat_jobs SET status='done', finished=?, message=? WHERE id=?",
          (time.time(), message, job_id))


__all__ = ["RemoteHashcatError", "LEASE_SECONDS", "release_expired_leases", "claim_next_slice",
           "heartbeat", "report_cracked", "slice_done", "slice_failed", "release_slice",
           "cancel_job"]
