"""Background worker: periodic library scans, the encode queue, trash cleanup."""
from __future__ import annotations

import datetime as dt
import logging
import signal
import sys
import threading
import time

from . import db, logsetup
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


def main() -> None:
    logsetup.configure()
    signal.signal(signal.SIGTERM, _on_term)
    threading.Thread(target=_heartbeat_loop, daemon=True).start()

    # Jobs left "running" by a crash/reboot go back to the queue.
    db.ex("UPDATE jobs SET status='queued', progress=0 WHERE status IN ('running','paused')")
    db.ex("UPDATE jobs SET status='canceled' WHERE status='canceling'")
    db.set_state("scan", {"running": False})
    clean_scratch(db.get_settings())
    last_housekeeping = 0.0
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
        if dedup_requested or (interval > 0 and time.time() - last_dedup > interval * 3600):
            db.set_state("dedup_scan_requested", False)
            try:
                run_dedup_scan(settings, force=dedup_requested)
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
            run_job(job, settings, should_pause=lambda: blocked_reason(db.get_settings()) is not None)
            continue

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
