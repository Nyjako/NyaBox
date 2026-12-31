"""Logging setup shared by web.py and worker.py.

Both write to a rotating file under the data dir - already bind-mounted (read-write) into
every nyabox container via /srv, so the dashboard's log viewer can tail either process's log
from inside the web container without needing the Docker socket. Also keeps logging to stdout
(docker logs), which worker.py already had; web.py never configured a handler at all before
this, so its own log.info()/log.warning() calls went nowhere - not even docker logs.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("MEDIACTL_DATA", "/srv/nyabox/mediactl"))
MAX_BYTES = 5_000_000
BACKUP_COUNT = 2


def configure() -> None:
    role = os.environ.get("MEDIACTL_ROLE", "app")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(DATA_DIR / f"{role}.log", maxBytes=MAX_BYTES,
                                                         backupCount=BACKUP_COUNT)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                         handlers=[logging.StreamHandler(), file_handler])

    # hashcat gets its own log file instead of landing in worker.log (the encode queue's log,
    # named "Encoder" on the dashboard) - the two have nothing to do with each other, and a
    # cracking job's chatter would otherwise bury encode activity and vice versa. propagate=False
    # keeps it out of worker.log's handlers above; its own handlers (added once, since
    # configure() can run more than once e.g. under a reloader) cover both the file the
    # dashboard's log viewer tails (see logs.py) and stdout (docker logs).
    formatter = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    hashcat_file = logging.handlers.RotatingFileHandler(DATA_DIR / "hashcat.log", maxBytes=MAX_BYTES,
                                                         backupCount=BACKUP_COUNT)
    hashcat_file.setFormatter(formatter)
    hashcat_stream = logging.StreamHandler()
    hashcat_stream.setFormatter(formatter)
    for name in ("mediactl.hashcat", "mediactl.remote_hashcat"):
        logger = logging.getLogger(name)
        logger.handlers = [hashcat_file, hashcat_stream]
        logger.propagate = False
