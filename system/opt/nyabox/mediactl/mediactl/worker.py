"""Background worker: periodic library scans, the encode queue, trash cleanup."""
from __future__ import annotations

import datetime as dt
import logging
import signal
import sys
import threading
import time

from . import db, hashcat, logsetup, notify, remote_hashcat, wordlist_dl
from .bench import BenchmarkError, compare as bench_compare
from .clients import Jellyfin
from .dedup import run_dedup_scan
from .encoder import clean_scratch, purge_trash, run_job
from .remote import release_expired_leases
from .scanner import scan

log = logging.getLogger("mediactl.worker")
jellyfin = Jellyfin()
_stop = False


def in_window(settings: dict, now: dt.datetime | None = None) -> bool:
    if settings["schedule_mode"] != "window":
        return True
    now = now or dt.datetime.now()

    def parse(s: str) -> dt.time:
        h, m = s.split(":")
        return dt.time(int(h), int(m))
    start, end, t = parse(settings["window_start"]), parse(settings["window_end"]), now.time()
    if start <= end:
        return start <= t < end
    return t >= start or t < end  # window crosses midnight, e.g. 22:00-07:00


def blocked_reason(settings: dict) -> str | None:
    if db.get_state("encoding_paused", False):
        return "paused from dashboard"
    if not in_window(settings):
        return f"outside encode window {settings['window_start']}-{settings['window_end']}"
    if settings["pause_while_streaming"]:
        n = jellyfin.active_streams(settings["jellyfin_api_key"])
        if n:
            return f"{n} active Jellyfin stream(s)"
    return None


def _encode_job_waiting() -> bool:
    """Passed into run_dedup_scan as should_yield: an oversized duration cluster's fingerprinting
    pass can run long enough to otherwise starve the encode queue for hours, so it checks this
    periodically and breaks off early (resuming next cycle - see run_dedup_scan) whenever there's
    an encode job actually ready to go, rather than one that's just sitting there blocked anyway."""
    return blocked_reason(db.get_settings()) is None and db.q1(
        "SELECT 1 FROM jobs WHERE status='queued' LIMIT 1") is not None


def _notify_dedup_done(settings: dict, stats: dict) -> None:
    """A full dedup scan pass just finished - not one that'll resume later (see run_dedup_scan's
    `yielded`), which isn't really "done" yet."""
    if stats.get("yielded"):
        return
    found = sum(stats.get(k, 0) for k in ("folder", "exact", "name", "visual"))
    notify.send(settings["notify_webhook_url"], "NyaBox",
               f"Duplicate scan finished - {found} duplicate group(s), "
               f"{stats.get('stray', 0)} misplaced file(s) found")


def _check_queue_finished(queue_was_busy: bool, settings: dict) -> bool:
    """Returns the updated queue_was_busy flag, notifying once per transition from busy to
    actually empty - independent of blocked_reason, which only means nothing was claimed THIS
    tick (paused, outside the encode window, someone's streaming), not that the queue is done."""
    if db.q1("SELECT 1 FROM jobs WHERE status='queued' LIMIT 1"):
        return True
    if queue_was_busy:
        notify.send(settings["notify_webhook_url"], "NyaBox", "Encode queue finished")
    return False


# The dashboard's Overview considers the worker "down" once its heartbeat is a couple of
# minutes old (see web.py's overview()), but the main loop below only writes one right before
# dispatching a scan or a job - either of which can run far longer than that (a big library
# scan, a multi-hour encode), making a perfectly healthy worker look dead for its whole
# duration. Refresh it on its own schedule instead, independent of whatever the main thread is
# doing (db's sqlite connection is thread-local - see db.py - so this is safe from a thread).
def _heartbeat_loop() -> None:
    while not _stop:
        cur = db.get_state("worker", {}) or {}
        cur["heartbeat"] = time.time()
        db.set_state("worker", cur)
        time.sleep(15)


def _detect_devices() -> None:
    """hashcat -I can only see the GPU from in here - /dev/dri is passed through to the worker
    container, not to web (see stack.sh's gpu.yaml) - so web.py's /api/hashcat/devices reads this
    back from the "worker" state instead of running hashcat -I itself. Detected once at startup
    since the hardware doesn't change while the worker is running."""
    cur = db.get_state("worker", {}) or {}
    cur["devices"] = hashcat.list_devices()
    db.set_state("worker", cur)


def _hashcat_blocked_reason(settings: dict) -> str | None:
    """None means a queued hashcat job may start, or an already-running one may keep going at
    normal priority, right now. "pause" is the only thing that can block/suspend a job outright -
    "low_priority" is handled by _hashcat_should_nice instead, and "always" never blocks or nices."""
    if settings["hashcat_during_dedup"] == "pause" and db.get_state("dedup_scan", {}).get("running"):
        return "paused: dedup scan active"
    if settings["hashcat_during_encode"] == "pause" and db.q1(
            "SELECT 1 FROM jobs WHERE status='running' LIMIT 1"):
        return "paused: encode job active"
    return None


def _hashcat_should_nice(settings: dict) -> bool:
    if settings["hashcat_during_dedup"] == "low_priority" and db.get_state("dedup_scan", {}).get("running"):
        return True
    if settings["hashcat_during_encode"] == "low_priority" and db.q1(
            "SELECT 1 FROM jobs WHERE status='running' LIMIT 1"):
        return True
    return False


def _hashcat_run_local_slice(settings: dict) -> bool:
    """The local box's own share of a distributable job (see remote_hashcat.py) - claims one
    keyspace slice exactly the way a remote worker does over HTTP, "local" being just another
    worker name, and runs it without ever blocking on a whole job the way the plain path below
    does. Returns True if a slice was actually claimed and run."""
    claim = remote_hashcat.claim_next_slice("local")
    if not claim:
        return False
    job = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (claim["job_id"],))

    def on_cracked(pairs: list[tuple[str, str]]) -> None:
        remote_hashcat.report_cracked(claim["job_id"], "local", pairs)

    def on_status(status: dict) -> None:
        remote_hashcat.heartbeat(claim["job_id"], claim["slice_id"], "local",
                                  status.get("progress"), status.get("speed"), status.get("devices"))

    def is_canceled() -> bool:
        row = db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (claim["job_id"],))
        return bool(row) and row["status"] == "canceling"

    outcome, message = hashcat.run_slice(
        job, settings, claim["skip"], claim["limit"],
        should_pause=lambda: _hashcat_blocked_reason(db.get_settings()) is not None,
        should_nice=lambda: _hashcat_should_nice(db.get_settings()),
        is_canceled=is_canceled, on_cracked=on_cracked, on_status=on_status)
    if outcome == "done":
        remote_hashcat.slice_done(claim["job_id"], claim["slice_id"], "local")
    elif outcome == "canceled":
        remote_hashcat.release_slice(claim["job_id"], claim["slice_id"], "local")
    else:
        remote_hashcat.slice_failed(claim["job_id"], claim["slice_id"], "local", message)
    return True


def _hashcat_loop() -> None:
    """Hashcat gets its own thread rather than a slot in the main loop above: the whole point of
    the during_dedup/during_encode="always" setting is for it to run genuinely concurrently with
    a dedup scan or an encode job, which the main loop's one-thing-at-a-time design can't express."""
    while not _stop:
        try:
            settings = db.get_settings()
            if settings["hashcat_enabled"] and _hashcat_blocked_reason(settings) is None:
                if settings["hashcat_remote_workers_enabled"]:
                    if _hashcat_run_local_slice(settings):
                        continue
                else:
                    job = db.q1("SELECT * FROM hashcat_jobs WHERE status='queued' "
                                "ORDER BY priority DESC, id LIMIT 1")
                    if job:
                        hashcat.run_job(
                            job, settings,
                            should_pause=lambda: _hashcat_blocked_reason(db.get_settings()) is not None,
                            should_nice=lambda: _hashcat_should_nice(db.get_settings()))
                        continue
        except Exception:  # noqa: BLE001 - must never take the thread down
            log.exception("hashcat loop iteration failed")
        time.sleep(2)


def _wordlist_download_loop() -> None:
    while not _stop:
        try:
            row = db.q1("SELECT * FROM wordlist_downloads WHERE status='queued' ORDER BY id LIMIT 1")
            if row:
                def is_canceled() -> bool:
                    r = db.q1("SELECT status FROM wordlist_downloads WHERE id=?", (row["id"],))
                    return bool(r) and r["status"] == "canceling"
                wordlist_dl.run_download(row, db.get_settings(), is_canceled)
                continue
        except Exception:  # noqa: BLE001 - must never take the thread down
            log.exception("wordlist download loop iteration failed")
        time.sleep(2)


def main() -> None:
    logsetup.configure()
    signal.signal(signal.SIGTERM, _on_term)
    _detect_devices()
    threading.Thread(target=_heartbeat_loop, daemon=True).start()
    threading.Thread(target=_hashcat_loop, daemon=True).start()
    threading.Thread(target=_wordlist_download_loop, daemon=True).start()

    # Jobs left "running" by a crash/reboot go back to the queue.
    db.ex("UPDATE jobs SET status='queued', progress=0 WHERE status IN ('running','paused')")
    db.ex("UPDATE jobs SET status='canceled' WHERE status='canceling'")
    db.ex("UPDATE hashcat_jobs SET status='queued', progress=0 WHERE status IN ('running','paused')")
    db.ex("UPDATE hashcat_jobs SET status='canceled' WHERE status='canceling'")
    db.ex("UPDATE wordlist_downloads SET status='queued' WHERE status='downloading'")
    db.ex("UPDATE wordlist_downloads SET status='canceled' WHERE status='canceling'")
    db.set_state("scan", {"running": False})
    clean_scratch(db.get_settings())
    last_housekeeping = 0.0
    queue_was_busy = db.q1("SELECT 1 FROM jobs WHERE status='queued' LIMIT 1") is not None
    log.info("worker started")

    while not _stop:
        settings = db.get_settings()
        # Cheap enough to run every cycle rather than on the hourly housekeeping timer below - a
        # remote worker that vanished mid-job shouldn't leave it stuck for up to an hour.
        release_expired_leases()

        if time.time() - last_housekeeping > 3600:
            last_housekeeping = time.time()
            n = purge_trash(settings)
            if n:
                log.info("purged %d old originals from trash", n)

        last_scan = db.get_state("last_scan", 0) or 0
        if db.get_state("scan_requested", False) or time.time() - last_scan > settings["scan_interval_hours"] * 3600:
            db.set_state("scan_requested", False)
            try:
                scan(settings)
            except Exception:  # noqa: BLE001
                log.exception("scan failed")
                db.set_state("scan", {"running": False, "error": "scan failed, see worker logs"})
                db.set_state("last_scan", time.time())

        # Much heavier than the regular scan (hashes whole files, eventually samples frames), so
        # it gets its own slower cadence rather than piggybacking on scan_interval_hours - but the
        # dashboard's "Scan now" button can still request one immediately regardless of that.
        last_dedup = db.get_state("last_dedup_scan", 0) or 0
        interval = settings["dedup_scan_interval_hours"]
        dedup_requested = db.get_state("dedup_scan_requested", False)
        # Separate from dedup_requested (the dashboard's own "Scan now" button): set by
        # run_dedup_scan itself when a previous attempt yielded to an encode job partway through an
        # oversized cluster, so the retry it needs happens promptly instead of waiting out the rest
        # of dedup_scan_interval_hours - and, unlike dedup_requested, never forces a scan to ignore
        # should_yield (see run_dedup_scan's `force` parameter).
        resume_pending = db.get_state("dedup_scan_resume_pending", False)
        if dedup_requested or resume_pending or (interval > 0 and time.time() - last_dedup > interval * 3600):
            db.set_state("dedup_scan_requested", False)
            db.set_state("dedup_scan_resume_pending", False)
            try:
                stats = run_dedup_scan(settings, force=dedup_requested, should_yield=_encode_job_waiting)
                db.set_state("dedup_scan_resume_pending", stats.get("yielded", False))
                _notify_dedup_done(settings, stats)
            except Exception:  # noqa: BLE001
                log.exception("dedup scan failed")
                db.set_state("last_dedup_scan", time.time())
                db.set_state("dedup_scan", {"running": False, "error": "dedup scan failed, see worker logs"})

        bench_path = db.get_state("benchmark_requested")
        if bench_path:
            db.set_state("benchmark_requested", None)
            db.set_state("benchmark", {"running": True, "path": bench_path})
            try:
                result = dict(bench_compare(bench_path, settings), running=False, ok=True)
            except BenchmarkError as e:
                result = {"running": False, "ok": False, "path": bench_path, "error": str(e)}
            except Exception as e:  # noqa: BLE001 - must never crash the worker
                log.exception("benchmark of %s failed", bench_path)
                result = {"running": False, "ok": False, "path": bench_path, "error": str(e)[:300]}
            db.set_state("benchmark", result)
            continue

        reason = blocked_reason(settings)
        db.set_state("worker", {"heartbeat": time.time(), "blocked": reason})
        job = None if reason else db.q1(
            "SELECT * FROM jobs WHERE status='queued' ORDER BY priority DESC, id LIMIT 1")
        if job:
            queue_was_busy = True
            run_job(job, settings, should_pause=lambda: blocked_reason(db.get_settings()) is not None)
            continue

        queue_was_busy = _check_queue_finished(queue_was_busy, settings)

        if db.get_state("library_changed", False) and not reason:
            db.set_state("library_changed", False)
            if jellyfin.refresh_library(settings["jellyfin_api_key"]):
                log.info("asked Jellyfin to rescan libraries")

        for _ in range(5):
            if _stop or db.get_state("scan_requested", False):
                break
            time.sleep(1)


def _on_term(*_):
    global _stop
    _stop = True
    log.info("stopping")
    # A running ffmpeg child gets SIGTERM from Docker too; the job is re-queued on next start.
    sys.exit(0)


if __name__ == "__main__":
    main()
