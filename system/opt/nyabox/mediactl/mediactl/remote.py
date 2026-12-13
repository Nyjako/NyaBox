"""Lets a separate machine on the LAN claim and run queued encode jobs - a "powerful PC" lending
a hand to a server that would otherwise encode alone, whenever that PC happens to be on.

Deliberately reuses what's already there instead of adding a parallel auth/sharing story:
  * file access is the existing SMB share (share.py / share.sh) - a remote worker mounts
    //<server>/nyabox with the same "nyabox" account the dashboard's admin password already
    unlocks, so turning this on just needs the library roots and the scratch dir to be among the
    shared folders (ensure_shared() below adds them automatically).
  * the job API (see web.py's /api/remote/*) is authenticated with that same admin password too,
    over HTTP Basic - one password for everything, nothing new to set up or remember.

A claimed job gets a short lease (LEASE_SECONDS) instead of a goodbye handshake: the worker
renews it with every heartbeat while it's actually working, and if it stops - closed, network
blip, PC shut down to go back to gaming - the lease just expires and release_expired_leases()
puts the job back in the queue for the local worker or another remote one to pick up. Stopping
a remote worker is always as simple as closing it; nothing needs to be told "I'm leaving".
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from . import db, share
from .encoder import Skip, finalize_job
from .probe import probe

LEASE_SECONDS = 180  # generous margin for a slow download of a large file before the first heartbeat


class RemoteError(Exception):
    pass


def release_expired_leases() -> None:
    db.ex("UPDATE jobs SET status='queued', worker=NULL, lease_expires=NULL "
          "WHERE status='running' AND worker IS NOT NULL AND lease_expires < ?", (time.time(),))


def _share_relative(path: str, shared_paths: list[str]) -> str | None:
    """`path` as seen through the SMB share: each shared folder is exported under its own
    basename (see share.sh), so a path under one of them translates to basename + the remainder
    of the path. None if `path` isn't under any currently-shared folder."""
    path = os.path.normpath(path)
    for p in shared_paths:
        p = p.rstrip("/")
        if path == p:
            return os.path.basename(p)
        if path.startswith(p + "/"):
            return os.path.basename(p) + path[len(p):]
    return None


def ensure_shared(settings: dict) -> dict:
    """Makes sure every library root and the scratch dir are exported over the dashboard's
    existing SMB share and that sharing is switched on, so enabling remote workers is enough by
    itself - no separate "share this folder" step for the user. Applying a share.conf change is
    done by a host-side watcher (nyabox-share-watch.path), so there can be a brief delay between
    this call and the share actually being reachable."""
    try:
        os.makedirs(settings["scratch_dir"], exist_ok=True)
    except OSError as e:
        raise RemoteError(f"could not create the scratch folder {settings['scratch_dir']}: {e}") from e
    current = share.get_settings()
    wanted = [*settings["library_roots"], settings["scratch_dir"]]
    missing = [p for p in wanted if p not in current["paths"]]
    if not missing and current["enabled"]:
        return current
    try:
        return share.set_settings(True, [*current["paths"], *missing])
    except share.ShareError as e:
        raise RemoteError(f"could not share the files remote workers need: {e}") from e


def claim_next_job(worker_name: str) -> dict | None:
    """Claims the next queued job for `worker_name`, or None if there's nothing to do (or the
    one job that IS queued isn't reachable over the share right now - left queued for the local
    worker instead of failing it outright)."""
    release_expired_leases()
    job = db.q1("SELECT * FROM jobs WHERE status='queued' ORDER BY priority DESC, id LIMIT 1")
    if not job:
        return None
    settings = db.get_settings()
    shared = ensure_shared(settings)["paths"]
    source_rel = _share_relative(job["path"], shared)
    scratch_rel = _share_relative(settings["scratch_dir"], shared)
    if source_rel is None or scratch_rel is None:
        return None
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
        "source_rel": source_rel,
        "output_rel": f"{scratch_rel}/job{job['id']}.mkv",
        "source_size": source_size,
        "quality": settings["quality"], "preset": settings["preset"], "ten_bit": settings["ten_bit"],
        "skip_codecs": settings["skip_codecs"], "lease_seconds": LEASE_SECONDS,
    }


def _own_job(job_id: int, worker_name: str) -> dict:
    job = db.q1("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job or job["worker"] != worker_name:
        raise RemoteError("not your job (its lease expired, or it was claimed by someone else)")
    return job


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
    """The worker reports its encoded output already sitting at the scratch path claim_next_job
    told it to use - finalize_job does the same verify/trash/swap a local job would, right here on
    the server, so the result is checked the same way no matter who ran ffmpeg."""
    job = _own_job(job_id, worker_name)
    settings = db.get_settings()
    src = job["path"]
    tmp = str(Path(settings["scratch_dir"]) / f"job{job_id}.mkv")
    started = job["started"] or time.time()
    try:
        if not os.path.exists(src):
            raise Skip("file no longer exists")
        if not os.path.exists(tmp):
            raise RemoteError("no output found on the share at the expected path - upload incomplete?")
        info = probe(src)
        finalize_job(job_id, src, tmp, info, settings, started)
    except Skip as e:
        db.ex("UPDATE jobs SET status='skipped', finished=?, message=? WHERE id=?",
              (time.time(), str(e), job_id))
    except Exception as e:  # noqa: BLE001 - a bad report from a worker must never leave the job stuck
        mark_failed(job_id, worker_name, str(e)[:500])


def mark_failed(job_id: int, worker_name: str, message: str) -> None:
    job = db.q1("SELECT * FROM jobs WHERE id=?", (job_id,))
    if job and job["worker"] == worker_name:
        db.ex("UPDATE jobs SET status='failed', finished=?, message=? WHERE id=?",
              (time.time(), message[:500], job_id))
    tmp = Path(db.get_settings()["scratch_dir"]) / f"job{job_id}.mkv"
    if tmp.exists():
        tmp.unlink(missing_ok=True)


__all__ = ["RemoteError", "release_expired_leases", "ensure_shared", "claim_next_job",
           "heartbeat", "mark_done", "mark_failed", "LEASE_SECONDS"]
