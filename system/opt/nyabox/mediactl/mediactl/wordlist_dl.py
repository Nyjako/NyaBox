"""Downloads a wordlist from a URL (e.g. a weakpass.com direct link) straight into
hashcat_wordlists_dir. Tracked in wordlist_downloads and run by the worker the same way a hashcat
job is, so a multi-gigabyte pull over a slow connection survives a web restart and shows live
progress instead of blocking a request. A compressed download (.gz/.bz2/.xz/.zst) is kept exactly
as it arrived - see hashcat.py's _prepared_wordlist for how a job later reads it straight through a
pipe, with no decompressed copy ever written to disk.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Callable

import httpx

from . import db

log = logging.getLogger("mediactl.hashcat")

_CHUNK = 1024 * 1024


def run_download(row: dict, settings: dict, should_cancel: Callable[[], bool]) -> None:
    """Runs one download to completion, updating its DB row. Raises nothing."""
    rid = row["id"]
    dest_dir = Path(settings["hashcat_wordlists_dir"])
    dest = dest_dir / row["filename"]
    part = dest.with_name(dest.name + ".part")
    db.ex("UPDATE wordlist_downloads SET status='downloading', started=? WHERE id=?", (time.time(), rid))
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        with httpx.stream("GET", row["url"], follow_redirects=True, timeout=30) as r:
            r.raise_for_status()
            total = r.headers.get("content-length")
            total = int(total) if total and total.isdigit() else None
            db.ex("UPDATE wordlist_downloads SET bytes_total=? WHERE id=?", (total, rid))
            done = 0
            last_update = 0.0
            with open(part, "wb") as f:
                for chunk in r.iter_bytes(_CHUNK):
                    if should_cancel():
                        db.ex("UPDATE wordlist_downloads SET status='canceled', finished=? WHERE id=?",
                              (time.time(), rid))
                        part.unlink(missing_ok=True)
                        return
                    f.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if now - last_update > 1:  # DB write every ~1s, not every chunk
                        last_update = now
                        db.ex("UPDATE wordlist_downloads SET bytes_done=? WHERE id=?", (done, rid))
        part.replace(dest)
        db.ex("UPDATE wordlist_downloads SET status='done', bytes_done=?, finished=? WHERE id=?",
              (dest.stat().st_size, time.time(), rid))
    except Exception as e:  # noqa: BLE001 - must never take the worker thread down
        log.warning("wordlist download %s (%s) failed: %s", rid, row["url"], e)
        part.unlink(missing_ok=True)
        db.ex("UPDATE wordlist_downloads SET status='failed', message=?, finished=? WHERE id=?",
              (str(e)[:500], time.time(), rid))
