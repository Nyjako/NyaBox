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
