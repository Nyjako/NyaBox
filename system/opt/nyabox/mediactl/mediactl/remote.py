"""Lets a separate machine on the LAN claim and run queued encode jobs - a "powerful PC" lending
a hand to a server that would otherwise encode alone, whenever that PC happens to be on.

Deliberately reuses what's already there instead of adding a parallel auth story: the job API
(see web.py's /api/remote/*) is authenticated with the same admin password as the dashboard, over
HTTP Basic - one password for everything, nothing new to set up or remember. File transfer is
plain HTTP too (GET .../source, POST .../result - see web.py), served straight from the same
connection, which needs no separate share, mount, or account at all, and no illegal-character
restrictions the way SMB does (web.py's own filesystem access doesn't care what a path looks like
on the wire). The dashboard's own SMB share (share.py / share.sh) is a completely separate,
user-facing feature - this never turns it on or depends on it being on.

A claimed job gets a short lease (LEASE_SECONDS), renewed with every heartbeat while the worker is
actually working. If it just disappears - crash, network blip, PC shut down to go back to gaming -
the lease expires and release_expired_leases() puts the job back in the queue; nothing needs to be
told "I'm leaving" for that case. A worker stopped cleanly (Ctrl+C) instead calls release_job()
itself, so the job goes back to the queue immediately rather than making the server wait out the
lease - see nyaworker.py's main loop.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from . import db
from .encoder import Skip, finalize_job
from .probe import probe

LEASE_SECONDS = 180  # generous margin for a slow download of a large file before the first heartbeat


class RemoteError(Exception):
    pass


def release_expired_leases() -> None:
    db.ex("UPDATE jobs SET status='queued', worker=NULL, lease_expires=NULL "
          "WHERE status='running' AND worker IS NOT NULL AND lease_expires < ?", (time.time(),))


def claim_next_job(worker_name: str) -> dict | None:
    """Claims the next queued job for `worker_name`, or None if there's nothing to do right now."""
    release_expired_leases()
    job = db.q1("SELECT * FROM jobs WHERE status='queued' ORDER BY priority DESC, id LIMIT 1")
    if not job:
        return None
    settings = db.get_settings()
    try:
        # Lets the worker check it has room to even download the file before it starts - it has
        # no other way to know this size (unlike the local worker, which just calls
        # os.path.getsize on the file it's already sitting next to).
        source_size = os.path.getsize(job["path"])
    except OSError:
        return None  # vanished since being queued - leave it for the local worker to skip cleanly

    lease = time.time() + LEASE_SECONDS
    db.ex("""UPDATE jobs SET status='running', worker=?, lease_expires=?, started=?, progress=0,
             message=NULL WHERE id=?""", (worker_name, lease, time.time(), job["id"]))
    return {
        "job_id": job["id"],
        "name": os.path.basename(job["path"]),  # display/logging only - the real path never leaves the server
        "source_size": source_size,
        "quality": settings["quality"], "preset": settings["preset"], "ten_bit": settings["ten_bit"],
        "skip_codecs": settings["skip_codecs"], "lease_seconds": LEASE_SECONDS,
    }


def _own_job(job_id: int, worker_name: str) -> dict:
    job = db.q1("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job or job["worker"] != worker_name:
        raise RemoteError("not your job (its lease expired, or it was claimed by someone else)")
    return job


def job_source_path(job_id: int, worker_name: str) -> str:
    """The real on-disk path of a job `worker_name` currently owns - what GET
    /api/remote/jobs/{id}/source streams back, verbatim, no share/mount involved."""
    return _own_job(job_id, worker_name)["path"]


def job_result_path(job_id: int, worker_name: str) -> str:
    """Where POST /api/remote/jobs/{id}/result should write the uploaded encode - the same
    scratch path mark_done already expects to find it at once the upload finishes."""
    _own_job(job_id, worker_name)
    settings = db.get_settings()
    return str(Path(settings["scratch_dir"]) / f"job{job_id}.mkv")


def heartbeat(job_id: int, worker_name: str, progress: float | None, speed: str | None,
              eta: float | None) -> None:
    _own_job(job_id, worker_name)
    lease = time.time() + LEASE_SECONDS
    if progress is None:
        db.ex("UPDATE jobs SET lease_expires=? WHERE id=?", (lease, job_id))
    else:
        db.ex("UPDATE jobs SET lease_expires=?, progress=?, speed=?, eta=? WHERE id=?",
              (lease, progress, speed, eta, job_id))


def mark_done(job_id: int, worker_name: str) -> None:
    """The worker reports its encoded output already uploaded (see job_result_path) to the scratch
    path claim_next_job told it to use - finalize_job does the same verify/trash/swap a local job
    would, right here on the server, so the result is checked the same way no matter who ran
    ffmpeg."""
    job = _own_job(job_id, worker_name)
    settings = db.get_settings()
    src = job["path"]
    tmp = str(Path(settings["scratch_dir"]) / f"job{job_id}.mkv")
    started = job["started"] or time.time()
    try:
        if not os.path.exists(src):
            raise Skip("file no longer exists")
        if not os.path.exists(tmp):
            raise RemoteError("no uploaded result found at the expected path - upload incomplete?")
        info = probe(src)
        finalize_job(job_id, src, tmp, info, settings, started)
    except Skip as e:
        db.ex("UPDATE jobs SET status='skipped', finished=?, message=? WHERE id=?",
              (time.time(), str(e), job_id))
    except Exception as e:  # noqa: BLE001 - a bad report from a worker must never leave the job stuck
        mark_failed(job_id, worker_name, str(e)[:500])


def release_job(job_id: int, worker_name: str) -> None:
    """The worker is stopping cleanly (Ctrl+C) with this job still claimed - put it back in the
    queue right away instead of making the server wait out the lease. Silently a no-op if it's
    already not this worker's job (lease already expired, claimed by someone else, ...) - same
    tolerance as mark_failed, since there's nothing left here for this worker to undo."""
    job = db.q1("SELECT * FROM jobs WHERE id=?", (job_id,))
    if job and job["worker"] == worker_name:
        db.ex("""UPDATE jobs SET status='queued', worker=NULL, lease_expires=NULL, progress=0,
                 speed=NULL, eta=NULL WHERE id=?""", (job_id,))


def mark_failed(job_id: int, worker_name: str, message: str) -> None:
    job = db.q1("SELECT * FROM jobs WHERE id=?", (job_id,))
    if job and job["worker"] == worker_name:
        db.ex("UPDATE jobs SET status='failed', finished=?, message=? WHERE id=?",
              (time.time(), message[:500], job_id))
    tmp = Path(db.get_settings()["scratch_dir"]) / f"job{job_id}.mkv"
    if tmp.exists():
        tmp.unlink(missing_ok=True)


__all__ = ["RemoteError", "release_expired_leases", "claim_next_job", "job_source_path",
           "job_result_path", "heartbeat", "mark_done", "mark_failed", "release_job", "LEASE_SECONDS"]
