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

import logging
import os
import shutil
import time
from pathlib import Path

from . import db, share
from .encoder import Skip, finalize_job, library_root_for
from .probe import probe

log = logging.getLogger("mediactl.remote")

LEASE_SECONDS = 180  # generous margin for a slow download of a large file before the first heartbeat

REMOTE_XFER_DIR = ".nyabox-remote-xfer"  # staged SMB-safe copies, see _stage_for_smb - one
# per library root, same "dotfolder next to the data" idea as encoder.TRASH_DIR.

# Characters/forms the SMB protocol itself can never carry as a literal path component, for ANY
# client, regardless of Samba's own name-mangling settings - `:` especially is the NTFS alternate-
# data-stream separator at the wire level, not just a Windows display convention, so a mangled
# short name doesn't save it either. See _stage_for_smb for what happens instead.
_SMB_RESERVED_CHARS = set('<>:"\\|?*') | {chr(c) for c in range(32)}
_SMB_RESERVED_NAMES = ({"con", "prn", "aux", "nul"} | {f"com{d}" for d in "123456789"}
                        | {f"lpt{d}" for d in "123456789"})


def _smb_safe_component(name: str) -> bool:
    if not name or name != name.rstrip(" ."):  # a trailing space/period - Windows can't address it
        return False
    if any(c in _SMB_RESERVED_CHARS for c in name):
        return False
    return name.rsplit(".", 1)[0].lower() not in _SMB_RESERVED_NAMES


def _smb_safe(rel_path: str) -> bool:
    """Whether every component of a share-relative path is addressable over SMB at all - checked
    independently of Samba's mangling settings, since illegal characters are a protocol-level
    restriction a mangled short name can't work around (see _SMB_RESERVED_CHARS)."""
    return all(_smb_safe_component(part) for part in rel_path.split("/"))


def _xfer_path(job_id: int, src: str, settings: dict) -> Path:
    root = library_root_for(src, settings["library_roots"])
    ext = os.path.splitext(src)[1]
    return Path(root) / REMOTE_XFER_DIR / f"job{job_id}{ext}"


def _cleanup_xfer_copy(job: dict) -> None:
    """Removes this job's staged SMB-safe copy (see _stage_for_smb below), if it ever needed one -
    a harmless no-op otherwise. Called once a job leaves 'running' one way or another (done,
    failed, skipped, or its lease simply expiring) so a staged copy never outlives the job it was
    made for."""
    try:
        _xfer_path(job["id"], job["path"], db.get_settings()).unlink(missing_ok=True)
    except OSError as e:
        log.warning("could not remove staged SMB-safe copy for job %s: %s", job["id"], e)


def _stage_for_smb(job: dict, settings: dict) -> str | None:
    """Makes a plain, sanitized copy of `job["path"]` - at `job{id}<ext>`, directly under its own
    library root, bypassing every original (possibly illegal) folder/file name component at once -
    and returns ITS path, for claim_next_job to hand to the worker instead of the real one. Only
    called once _smb_safe has already said the real share-relative path can't go over SMB as-is;
    every bit of local bookkeeping (verify/install/trash, in finalize_job) still acts on the
    ORIGINAL job["path"] once the worker reports done - this copy only ever matters for the
    download step itself. Returns None (leaving the job queued for the local worker instead, which
    never goes over SMB at all) if the copy itself can't be made.

    Copies to a `.partial` name first, then renames into place - this can run from
    stage_worker_loop's own background thread well ahead of any claim, concurrently with
    claim_next_job checking (from a request) whether a copy already exists; a reader must never be
    able to see (and hand a worker) a copy that's still only half written."""
    staging = _xfer_path(job["id"], job["path"], settings)
    partial = staging.with_suffix(staging.suffix + ".partial")
    try:
        staging.parent.mkdir(parents=True, exist_ok=True)
        (staging.parent / ".ignore").touch(exist_ok=True)  # tells Jellyfin to skip this folder
        shutil.copy2(job["path"], partial)
        os.replace(partial, staging)
    except OSError as e:
        log.warning("could not stage an SMB-safe copy of %s: %s", job["path"], e)
        partial.unlink(missing_ok=True)
        return None
    return str(staging)


def stage_pending_copies(limit: int = 1) -> int:
    """Proactively makes the SMB-safe staged copy (see _stage_for_smb) for queued jobs whose real
    path can't go over SMB as-is, so claim_next_job (see its own comment) never has to make one
    inline. Looks at the same front-of-the-queue window claim_next_job would actually hand out
    next; a job further back than that has plenty of local-encoding time ahead of it for a later
    call to catch up, as the queue drains and it moves up. Returns how many copies were made this
    call - stage_worker_loop uses that to pace itself."""
    settings = db.get_settings()
    if not settings.get("remote_workers_enabled"):
        return 0
    staged = 0
    for job in db.q("SELECT * FROM jobs WHERE status='queued' ORDER BY priority DESC, id LIMIT 50"):
        if staged >= limit:
            break
        if _smb_safe(job["path"]):
            continue
        if _xfer_path(job["id"], job["path"], settings).exists() or not os.path.exists(job["path"]):
            continue
        if _stage_for_smb(job, settings) is not None:
            staged += 1
    return staged


def stage_worker_loop() -> None:
    """Runs stage_pending_copies forever on its own background thread (started by web.py's
    lifespan, entirely independent of request handling) - see claim_next_job and
    stage_pending_copies for why the actual copying can never happen inline in an HTTP request."""
    while True:
        try:
            n = stage_pending_copies()
        except Exception:  # noqa: BLE001 - must never kill this loop
            log.exception("staging an SMB-safe copy failed")
            n = 0
        time.sleep(0.2 if n else 5)


class RemoteError(Exception):
    pass


def release_expired_leases() -> None:
    expired = db.q("SELECT * FROM jobs WHERE status='running' AND worker IS NOT NULL AND lease_expires < ?",
                    (time.time(),))
    for job in expired:
        _cleanup_xfer_copy(job)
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

    if not _smb_safe(source_rel):
        # The actual copy has no business happening inline in this request - it can be a multi-GB
        # file, and this is serving an HTTP response a worker expects back in seconds (it used to
        # be made right here, which worked but could make claim_next_job itself time out a
        # worker's request). stage_worker_loop keeps these topped up ahead of time from its own
        # background thread (see web.py's lifespan), so this only ever has to check whether one is
        # already sitting there - if it isn't (yet, or ever - sharing off, disk full, ...), the job
        # is simply left queued for the local worker instead, which needs no SMB at all.
        staged = _xfer_path(job["id"], job["path"], settings)
        if not staged.exists():
            return None
        source_rel = _share_relative(str(staged), shared)
        if source_rel is None:
            return None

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
    finally:
        _cleanup_xfer_copy(job)


def mark_failed(job_id: int, worker_name: str, message: str) -> None:
    job = db.q1("SELECT * FROM jobs WHERE id=?", (job_id,))
    if job and job["worker"] == worker_name:
        db.ex("UPDATE jobs SET status='failed', finished=?, message=? WHERE id=?",
              (time.time(), message[:500], job_id))
        _cleanup_xfer_copy(job)
    tmp = Path(db.get_settings()["scratch_dir"]) / f"job{job_id}.mkv"
    if tmp.exists():
        tmp.unlink(missing_ok=True)


__all__ = ["RemoteError", "release_expired_leases", "ensure_shared", "claim_next_job",
           "heartbeat", "mark_done", "mark_failed", "LEASE_SECONDS",
           "stage_pending_copies", "stage_worker_loop", "REMOTE_XFER_DIR"]
