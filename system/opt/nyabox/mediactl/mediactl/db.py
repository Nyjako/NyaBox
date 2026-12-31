"""SQLite storage shared by the web app and the worker (WAL mode, one connection per thread)."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DATA_DIR = Path(os.environ.get("MEDIACTL_DATA", "/srv/nyabox/mediactl"))
DB_PATH = DATA_DIR / "mediactl.db"

DEFAULT_SETTINGS: dict[str, Any] = {
    # Library scanning
    "library_roots": ["/srv/media"],
    "video_exts": [".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".m2ts", ".wmv", ".webm", ".mpg", ".mpeg", ".flv"],
    "scan_interval_hours": 6,
    # What counts as an encode candidate
    "skip_codecs": ["hevc", "av1"],
    "min_size_mb": 200,
    "skip_efficient_kbps_1080p": 2500,  # skip files already this efficient (bitrate, normalized to 1080p); 0 = off
    "auto_queue": False,
    # Encoding
    "encoder": "qsv",          # qsv (Intel Quick Sync) | x265 (CPU, slow, best quality per bit)
    "quality": 23,             # qsv: global_quality (ICQ), x265: CRF. Lower = better/bigger.
    "preset": "slow",          # veryfast .. veryslow
    "ten_bit": "auto",         # auto (match source) | always | never
    "min_saving_pct": 10,      # discard result if it saves less than this
    "keep_originals_days": 7,  # originals go to <library>/.mediactl-trash; 0 = delete immediately
    "scratch_dir": "/srv/scratch",
    # Duplicate detection (runs on its own schedule, separate from the library scan - hashing and
    # frame comparison are much heavier than a probe, 0 = off
    "dedup_scan_interval_hours": 168,
    "dedup_similarity_threshold": 90,  # frame-comparison similarity (%) below which a pair is left ungrouped
    "dedup_parallel_workers": 0,  # ffmpeg comparisons to run at once during the visual pass; 0 = auto (cpu_count - 1)
    # Folders no dedup scan may flag and no resolve/move may touch - distinct from library_roots
    # (which only controls what's scanned for ENCODING candidates): a folder stays fully scanned
    # and encoded as normal, it just never shows up as (or inside) a duplicate/stray suggestion.
    "dedup_excluded_dirs": [],
    # When to encode
    "schedule_mode": "always",  # always | window
    "window_start": "01:00",
    "window_end": "08:00",
    "pause_while_streaming": True,
    # Remote encode workers: a separate machine on the LAN can claim queued encode jobs over
    # /api/remote/* (see remote.py), reusing the dashboard's own admin password and SMB share.
    "remote_workers_enabled": False,
    # Hashcat (see hashcat.py) - opt-in, off by default: a resource-hungry feature most installs
    # never touch. "_during_dedup"/"_during_encode" each control what a hashcat job does while
    # that OTHER workload is active: pause (don't start / SIGSTOP if already running), low_priority
    # (keep running, but reniced/ioniced down so it stays out of the way) or always (full priority,
    # genuinely concurrent).
    "hashcat_enabled": False,
    "hashcat_during_dedup": "low_priority",   # pause | low_priority | always
    "hashcat_during_encode": "low_priority",  # pause | low_priority | always
    "hashcat_wordlists_dir": "/srv/wordlists",
    "hashcat_rules_dir": "/srv/wordlists/rules",
    # A separate machine can help crack a job's keyspace too (see remote_hashcat.py) - its own flag,
    # not reusing remote_workers_enabled, since a box might want one without the other.
    "hashcat_remote_workers_enabled": False,
    # Integrations
    "jellyfin_api_key": "",
    "default_save_root": "/srv/media",
    # Push notification (ntfy-compatible webhook - see notify.py) for a finished dedup scan or an
    # emptied encode queue, either of which can now run for hours unattended. Empty = off.
    "notify_webhook_url": "",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY, root TEXT, size INTEGER, mtime REAL,
    codec TEXT, pix_fmt TEXT, bit_depth INTEGER, width INTEGER, height INTEGER,
    duration REAL, bitrate INTEGER, fps REAL, audio TEXT, subs TEXT,
    probed_at REAL, error TEXT, note TEXT, content_hash TEXT, phash TEXT
);
CREATE INDEX IF NOT EXISTS files_codec ON files(codec);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued running paused canceling done failed canceled skipped
    priority INTEGER NOT NULL DEFAULT 0, progress REAL DEFAULT 0, speed TEXT, eta REAL,
    message TEXT, size_before INTEGER, size_after INTEGER, output_path TEXT,
    created REAL, started REAL, finished REAL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS trash (
    id INTEGER PRIMARY KEY AUTOINCREMENT, original_path TEXT, trash_path TEXT,
    size INTEGER, size_after INTEGER, created REAL,
    kind TEXT NOT NULL DEFAULT 'encode',  -- 'encode' (an original superseded by its encode) or
                                           -- 'dedup' (a duplicate trashed by a resolve job) - lets
                                           -- excluding a directory from dedup revert only ITS trash
                                           -- entries without touching unrelated encode history.
    peer_path TEXT  -- kind='dedup' only: where the copy that replaced this one ended up living.
                     -- original_path is wherever THIS file happened to be (could be any drive);
                     -- peer_path is the OTHER side of the same resolve, the survivor's final
                     -- location - needed because excluding the DESTINATION directory must still
                     -- revert a duplicate that was trashed from some other, unrelated folder.
);
CREATE TABLE IF NOT EXISTS dup_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, confidence REAL, created REAL
);
CREATE TABLE IF NOT EXISTS dup_members (
    group_id INTEGER NOT NULL REFERENCES dup_groups(id), path TEXT NOT NULL,
    PRIMARY KEY (group_id, path)
);
CREATE TABLE IF NOT EXISTS dup_ignored (key TEXT PRIMARY KEY, created REAL);
-- One row per file pair the visual dedup pass has ever scored (see dedup.py's _match_cluster_
-- visually) - whether or not the pair matched. A duration cluster too large to finish in one
-- scan attempt (see _MAX_VISUAL_CLUSTER) gets revisited across many yields/resumes and even many
-- separate weekly scans; without this, every one of those re-examines every pair from scratch,
-- which for a big enough cluster can mean the slow visual pass effectively never finishes. size_*/
-- mtime_* and threshold are part of the cache key (not just path) so a changed file, or a changed
-- dedup_similarity_threshold setting, invalidates only the rows it actually affects.
CREATE TABLE IF NOT EXISTS dup_pair_scores (
    path_a TEXT NOT NULL, path_b TEXT NOT NULL,
    size_a INTEGER, mtime_a REAL, size_b INTEGER, mtime_b REAL,
    threshold REAL, score REAL NOT NULL, checked REAL,
    PRIMARY KEY (path_a, path_b)
);
CREATE TABLE IF NOT EXISTS resolve_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued running canceling done failed canceled
    step TEXT, message TEXT, created REAL, started REAL, finished REAL
);
CREATE INDEX IF NOT EXISTS resolve_jobs_status ON resolve_jobs(status);
CREATE TABLE IF NOT EXISTS stray_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL UNIQUE, home_dir TEXT NOT NULL, created REAL
);
CREATE TABLE IF NOT EXISTS stray_ignored (key TEXT PRIMARY KEY, created REAL);
-- RSS feed presets: reusable path/filter templates (see web.py's RSS section). %Name% in the
-- templates is substituted with the feed's own rule name when a preset is applied.
CREATE TABLE IF NOT EXISTS feed_presets (
    name TEXT PRIMARY KEY, save_template TEXT NOT NULL DEFAULT '', finish_template TEXT NOT NULL DEFAULT '',
    must_contain TEXT NOT NULL DEFAULT '', must_not_contain TEXT NOT NULL DEFAULT '',
    use_regex INTEGER NOT NULL DEFAULT 0
);
-- NyaBox-side metadata for an RSS rule that qBittorrent's own rule JSON has no room for (and
-- doesn't persist across a rule edit, which replaces the whole rule). save_path is kept here too
-- (duplicating what's pushed to qBittorrent) so the completion watcher can match a finished
-- torrent back to the rule that downloaded it, by save_path, without needing a qBittorrent
-- category round-trip.
CREATE TABLE IF NOT EXISTS feed_rules (
    name TEXT PRIMARY KEY, save_path TEXT NOT NULL DEFAULT '', finish_path TEXT NOT NULL DEFAULT '',
    preset TEXT NOT NULL DEFAULT '',
    auto_move INTEGER NOT NULL DEFAULT 0, auto_encode INTEGER NOT NULL DEFAULT 0, auto_remove INTEGER NOT NULL DEFAULT 0
);
-- Torrent hashes the RSS completion watcher has already handled, so a torrent left behind after
-- auto_move/auto_encode without auto_remove isn't moved/queued again on the next poll.
CREATE TABLE IF NOT EXISTS feed_handled (hash TEXT PRIMARY KEY, handled REAL NOT NULL);
-- One hashcat job can target many hashes at once (all of the same algorithm - a hashcat
-- constraint, not ours), tracked together: hashes is newline-joined, written to a scratch file
-- only when the job actually runs (see hashcat.py). wordlist2 is only used by attack_mode 1
-- (combinator); mask is only used by 3/6/7; rules/username are optional on any mode.
CREATE TABLE IF NOT EXISTS hashcat_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    hash_mode INTEGER NOT NULL,               -- hashcat -m
    attack_mode INTEGER NOT NULL DEFAULT 0,   -- hashcat -a (0,1,3,6,7)
    hashes TEXT NOT NULL,
    wordlist TEXT, wordlist2 TEXT, rules TEXT, mask TEXT,
    username INTEGER NOT NULL DEFAULT 0,      -- hashcat --username
    device_mode TEXT NOT NULL DEFAULT 'auto', -- auto | cpu | gpu
    extra_args TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued',    -- queued running paused canceling done failed canceled
    progress REAL DEFAULT 0, speed TEXT, eta REAL,
    total_hashes INTEGER DEFAULT 0, cracked_count INTEGER DEFAULT 0,
    devices_json TEXT,                        -- latest per-device name/speed/temp/util snapshot
    keyspace INTEGER,                         -- total candidate count (hashcat --keyspace), set
                                               -- once on first slice claim - see remote_hashcat.py
    message TEXT, created REAL, started REAL, finished REAL
);
CREATE INDEX IF NOT EXISTS hashcat_jobs_status ON hashcat_jobs(status);
-- A distributable job's whole keyspace is carved into these up front, the first time any worker
-- claims a slice of it (see remote_hashcat.py's _plan_slices) - every row for a job always exists
-- from that point on, covering its keyspace with no gaps or overlaps. A row then just moves
-- pending -> running -> done; an expired lease, a failed attempt, or a worker releasing cleanly
-- all just reset a 'running' row back to 'pending' so its range is immediately claimable again,
-- rather than tracking retries separately. The job is "done" once every one of its slices is.
CREATE TABLE IF NOT EXISTS hashcat_slices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES hashcat_jobs(id),
    skip INTEGER NOT NULL, limit_ INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending running done
    worker TEXT, lease_expires REAL, created REAL
);
CREATE INDEX IF NOT EXISTS hashcat_slices_job ON hashcat_slices(job_id, status);
-- Kept separate from hashcat_jobs so a cracked result survives clearing job history.
CREATE TABLE IF NOT EXISTS hashcat_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES hashcat_jobs(id),
    hash TEXT NOT NULL, plaintext TEXT NOT NULL, cracked REAL
);
CREATE INDEX IF NOT EXISTS hashcat_results_job ON hashcat_results(job_id);
-- A wordlist pulled in from a URL (e.g. a weakpass.com direct link) - tracked the same way a
-- hashcat job is (polled and run by the worker, one row per download) so a multi-gigabyte pull
-- over a slow connection survives a web restart and shows live progress instead of blocking a
-- request. filename is the name it lands under in hashcat_wordlists_dir; a compressed download
-- (gzip/bzip2/xz/zstd) is kept exactly as downloaded - see hashcat.py's _prepared_wordlist, which
-- feeds it to hashcat through a pipe instead of ever decompressing a copy to disk.
CREATE TABLE IF NOT EXISTS wordlist_downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    filename TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',  -- queued downloading done failed canceled
    bytes_done INTEGER NOT NULL DEFAULT 0, bytes_total INTEGER,
    message TEXT, created REAL, started REAL, finished REAL
);
CREATE INDEX IF NOT EXISTS wordlist_downloads_status ON wordlist_downloads(status);
"""

_local = threading.local()

# Columns added after initial release: CREATE TABLE IF NOT EXISTS above only covers a brand-new
# DB, so an on-disk DB from an earlier version needs an explicit ALTER TABLE.
_MIGRATIONS = [
    "ALTER TABLE files ADD COLUMN fps REAL",
    "ALTER TABLE trash ADD COLUMN size_after INTEGER",
    "ALTER TABLE files ADD COLUMN content_hash TEXT",
    # worker: NULL = run by the local worker; otherwise the name a remote worker claimed it with
    # (see remote.py). lease_expires: that claim is abandoned and the job goes back to 'queued'
    # if it isn't renewed by then - lets a remote worker disappear without a goodbye handshake.
    "ALTER TABLE jobs ADD COLUMN worker TEXT",
    "ALTER TABLE jobs ADD COLUMN lease_expires REAL",
    # Perceptual-hash fingerprint for the visual dedup pass's large-cluster path (see dedup.py's
    # file_fingerprint/_match_cluster_visually_large) - cached the same way content_hash is, so a
    # weekly rescan doesn't re-extract and re-hash frames for files that haven't changed.
    "ALTER TABLE files ADD COLUMN phash TEXT",
    # Live "what's happening right now" text for a running resolve job (see web.py's
    # _resolve_group/_move_stray) - distinct from `message`, which is only ever set once the job
    # reaches a terminal state (failed/canceled).
    "ALTER TABLE resolve_jobs ADD COLUMN step TEXT",
    # See the trash table comment above - lets excluding a directory revert only its own dedup-
    # resolve trash, never an unrelated encode's.
    "ALTER TABLE trash ADD COLUMN kind TEXT NOT NULL DEFAULT 'encode'",
    # See the trash table comment above - the OTHER side of a dedup resolve, so excluding the
    # destination directory can still find and revert a duplicate trashed from elsewhere.
    "ALTER TABLE trash ADD COLUMN peer_path TEXT",
]


def _migrate(c: sqlite3.Connection) -> None:
    for stmt in _MIGRATIONS:
        try:
            c.execute(stmt)
        except sqlite3.OperationalError:
            pass  # column already there


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        c.executescript(SCHEMA)
        _migrate(c)
        _local.conn = c
    return c


def q(sql: str, args: tuple | list = ()) -> list[dict]:
    return [dict(r) for r in conn().execute(sql, args).fetchall()]


def q1(sql: str, args: tuple | list = ()) -> dict | None:
    r = conn().execute(sql, args).fetchone()
    return dict(r) if r else None


def ex(sql: str, args: tuple | list = ()) -> int:
    cur = conn().execute(sql, args)
    return cur.lastrowid or cur.rowcount


# ------------------------------------------------------------------ settings
def get_settings() -> dict[str, Any]:
    s = dict(DEFAULT_SETTINGS)
    for row in q("SELECT key, value FROM settings"):
        if row["key"] in DEFAULT_SETTINGS:
            s[row["key"]] = json.loads(row["value"])
    return s


def get_setting(key: str) -> Any:
    row = q1("SELECT value FROM settings WHERE key=?", (key,))
    return json.loads(row["value"]) if row else DEFAULT_SETTINGS.get(key)


def set_settings(values: dict[str, Any]) -> dict[str, Any]:
    clean = validate_settings(values)
    for k, v in clean.items():
        ex("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
           (k, json.dumps(v)))
    return get_settings()


def validate_settings(values: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in values.items():
        if k not in DEFAULT_SETTINGS:
            continue
        d = DEFAULT_SETTINGS[k]
        if isinstance(d, bool):
            v = bool(v)
        elif isinstance(d, int):
            v = int(v)
            if v < 0:
                raise ValueError(f"{k} must be >= 0")
        elif isinstance(d, list):
            if isinstance(v, str):
                v = [x.strip() for x in v.replace("\n", ",").split(",") if x.strip()]
            v = [str(x) for x in v]
        else:
            v = str(v).strip()
        out[k] = v
    enums = {"encoder": {"qsv", "x265"}, "ten_bit": {"auto", "always", "never"},
             "schedule_mode": {"always", "window"},
             "preset": {"veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"},
             "hashcat_during_dedup": {"pause", "low_priority", "always"},
             "hashcat_during_encode": {"pause", "low_priority", "always"}}
    for k, allowed in enums.items():
        if k in out and out[k] not in allowed:
            raise ValueError(f"{k} must be one of {sorted(allowed)}")
    for k in ("window_start", "window_end"):
        if k in out:
            hh, _, mm = out[k].partition(":")
            if not (hh.isdigit() and mm.isdigit() and int(hh) < 24 and int(mm) < 60):
                raise ValueError(f"{k} must look like 01:30")
    if "quality" in out and not 1 <= out["quality"] <= 51:
        raise ValueError("quality must be 1-51")
    if "dedup_similarity_threshold" in out and not 0 <= out["dedup_similarity_threshold"] <= 100:
        raise ValueError("dedup_similarity_threshold must be 0-100")
    for k in ("library_roots",):
        if k in out:
            for p in out[k]:
                if not p.startswith(("/srv", "/mnt")):
                    raise ValueError("library folders must be under /srv or /mnt")
    if out.get("notify_webhook_url") and not out["notify_webhook_url"].startswith(("http://", "https://")):
        raise ValueError("notify_webhook_url must be an http(s) URL")
    return out


# ------------------------------------------------------------------ small state values (not user settings)
def get_state(key: str, default: Any = None) -> Any:
    row = q1("SELECT value FROM settings WHERE key=?", ("_state:" + key,))
    return json.loads(row["value"]) if row else default


def set_state(key: str, value: Any) -> None:
    ex("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
       ("_state:" + key, json.dumps(value)))


def now() -> float:
    return time.time()
