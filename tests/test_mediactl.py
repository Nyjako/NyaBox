"""Tests for mediactl. Run from the repo root:  pytest -q tests
Needs ffmpeg/ffprobe with libx264 + libx265 for the end-to-end encode tests."""
import datetime as dt
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "system/opt/nyabox/mediactl"))

HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
HAVE_HASHCAT = shutil.which("hashcat")


@pytest.fixture()
def web_client(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ADMIN_PASSWORD=changeme\nQBIT_USERNAME=admin\nQBIT_PASSWORD=changeme\n"
        "JELLYFIN_USERNAME=nyabox\nJELLYFIN_PASSWORD=changeme\nSESSION_SECRET=testsecret\n"
    )
    monkeypatch.setenv("MEDIACTL_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("ADMIN_PASSWORD", "changeme")
    monkeypatch.setenv("QBIT_USERNAME", "admin")
    monkeypatch.setenv("QBIT_PASSWORD", "changeme")
    monkeypatch.setenv("JELLYFIN_USERNAME", "nyabox")
    monkeypatch.setenv("JELLYFIN_PASSWORD", "changeme")
    monkeypatch.setenv("SESSION_SECRET", "testsecret")
    monkeypatch.setenv("NYABOX_ENV_FILE", str(env_file))
    monkeypatch.setenv("NYABOX_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("NYABOX_MOUNT_ROOT", str(tmp_path / "mnt"))
    monkeypatch.setenv("NYABOX_JELLYFIN_LOG_DIR", str(tmp_path / "jellyfin_logs"))
    monkeypatch.setenv("NYABOX_QBIT_LOG", str(tmp_path / "qbit" / "qbittorrent.log"))
    monkeypatch.setenv("NYABOX_POWER_REQUEST", str(tmp_path / "power-request"))
    monkeypatch.setenv("NYABOX_SHARE_CONF", str(tmp_path / "share.conf"))
    for m in [m for m in sys.modules if m.startswith("mediactl")]:
        del sys.modules[m]
    from fastapi.testclient import TestClient
    from mediactl import web
    web.qbit.ensure_prefs = lambda: None  # no real qBittorrent to poll in the background
    web.qbit.set_preferences = lambda prefs: None  # no real qBittorrent to call either
    web.jellyfin.change_password = lambda user, cur, new: None  # no real Jellyfin to call
    web.storage._test_smb = lambda *a: None  # no real NAS to connect to in tests
    # lifespan starts _init_jellyfin as a background thread - neuter it here so it can't race
    # with a test's own mocks; tests that exercise it directly call real_init_jellyfin() instead.
    real_init_jellyfin = web._init_jellyfin
    web._init_jellyfin = lambda: None
    with TestClient(web.app) as client:
        yield client, web, env_file, real_init_jellyfin


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIACTL_DATA", str(tmp_path / "data"))
    for m in [m for m in sys.modules if m.startswith("mediactl")]:
        del sys.modules[m]
    from mediactl import db
    db._local.__dict__.clear()
    lib = tmp_path / "srv" / "media"
    lib.mkdir(parents=True)
    # library roots must live under /srv or /mnt; bypass validation for the temp dir
    db.ex("INSERT INTO settings(key,value) VALUES('library_roots', ?)", (f'["{lib}"]',))
    db.set_settings({"scratch_dir": str(tmp_path / "scratch"), "encoder": "x265", "preset": "veryfast",
                     "quality": 30, "min_size_mb": 0, "min_saving_pct": 1})
    return lib


@pytest.fixture()
def remote_env(tmp_path, monkeypatch):
    """Like `env`, but with remote workers turned on."""
    monkeypatch.setenv("MEDIACTL_DATA", str(tmp_path / "data"))
    for m in [m for m in sys.modules if m.startswith("mediactl")]:
        del sys.modules[m]
    from mediactl import db
    db._local.__dict__.clear()
    lib = tmp_path / "srv" / "media"
    lib.mkdir(parents=True)
    db.ex("INSERT INTO settings(key,value) VALUES('library_roots', ?)", (f'["{lib}"]',))
    db.set_settings({"scratch_dir": str(tmp_path / "scratch"), "encoder": "x265", "preset": "veryfast",
                     "quality": 30, "min_size_mb": 0, "min_saving_pct": 1, "remote_workers_enabled": True})
    return lib


def test_settings_validation(env):
    from mediactl import db
    with pytest.raises(ValueError):
        db.set_settings({"library_roots": ["/etc"]})
    with pytest.raises(ValueError):
        db.set_settings({"encoder": "nvenc"})
    with pytest.raises(ValueError):
        db.set_settings({"window_start": "25:00"})
    s = db.set_settings({"quality": "22", "auto_queue": 1, "unknown_key": 5})
    assert s["quality"] == 22 and s["auto_queue"] is True and "unknown_key" not in s
    with pytest.raises(ValueError):
        db.set_settings({"notify_webhook_url": "not-a-url"})
    assert db.set_settings({"notify_webhook_url": "https://ntfy.sh/x"})["notify_webhook_url"] == "https://ntfy.sh/x"
    assert db.set_settings({"notify_webhook_url": ""})["notify_webhook_url"] == ""


def test_efficient_skip():
    from mediactl.scanner import is_already_efficient, is_candidate
    settings = {"skip_efficient_kbps_1080p": 2500, "skip_codecs": ["hevc", "av1"], "min_size_mb": 0}
    efficient = {"codec": "h264", "width": 1920, "height": 1080, "bitrate": 2_000_000, "fps": 24,
                 "size": 300_000_000, "error": None, "note": None}
    assert is_already_efficient(efficient, settings)
    assert not is_candidate(efficient, settings)  # already small for its length - nothing to gain
    hd720_same_bitrate = {**efficient, "width": 1280, "height": 720}
    assert not is_already_efficient(hd720_same_bitrate, settings)  # fewer pixels -> actually inefficient
    assert not is_already_efficient(efficient, {**settings, "skip_efficient_kbps_1080p": 0})  # 0 = disabled
    assert not is_already_efficient({**efficient, "bitrate": None}, settings)  # missing data -> don't guess
    assert is_already_efficient({**efficient, "fps": None}, settings)  # missing fps -> assume the 24fps default

    above_threshold = {**efficient, "bitrate": 3_200_000}
    assert not is_already_efficient(above_threshold, settings)  # 3200 kbps at 1080p24 h264: still worth it
    assert is_already_efficient({**above_threshold, "fps": 60}, settings)  # same bits spread over more frames
    assert is_already_efficient({**above_threshold, "codec": "mpeg2video"}, settings)  # less efficient codec


def test_normalized_kbps():
    from mediactl.scanner import normalized_kbps
    base = normalized_kbps(2_000_000, 1920, 1080, 24, "h264")
    assert base == 2000  # the reference point (1080p, 24fps, h264) is a straight kbps conversion
    assert normalized_kbps(2_000_000, 1920, 1080, 24, "hevc") > base  # hevc needs fewer bits for the same look
    assert normalized_kbps(2_000_000, 1920, 1080, 24, "mpeg2video") < base  # mpeg2 needs more
    assert normalized_kbps(2_000_000, 1920, 1080, 60, "h264") < base  # same bits, more frames to cover
    assert normalized_kbps(2_000_000, 3840, 2160, 24, "h264") < base  # same bits, way more pixels


def test_migration_adds_fps_column(tmp_path, monkeypatch):
    """An on-disk DB from before the fps column existed should get it via ALTER TABLE, not just
    CREATE TABLE IF NOT EXISTS (which does nothing to a table that already exists)."""
    monkeypatch.setenv("MEDIACTL_DATA", str(tmp_path / "data"))
    for m in [m for m in sys.modules if m.startswith("mediactl")]:
        del sys.modules[m]
    from mediactl import db
    db._local.__dict__.clear()
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(tmp_path / "data" / "mediactl.db")
    old.execute("""CREATE TABLE files (path TEXT PRIMARY KEY, root TEXT, size INTEGER, mtime REAL,
        codec TEXT, pix_fmt TEXT, bit_depth INTEGER, width INTEGER, height INTEGER,
        duration REAL, bitrate INTEGER, audio TEXT, subs TEXT, probed_at REAL, error TEXT, note TEXT)""")
    old.execute("INSERT INTO files(path, size) VALUES ('x', 1)")
    old.commit()
    old.close()
    rows = db.q("SELECT * FROM files")
    assert rows[0]["path"] == "x" and rows[0]["fps"] is None
    db.ex("UPDATE files SET fps=23.976 WHERE path='x'")
    assert db.q1("SELECT fps FROM files WHERE path='x'")["fps"] == 23.976


def test_migration_adds_trash_size_after_column(tmp_path, monkeypatch):
    """An on-disk DB from before trash.size_after existed should get it via ALTER TABLE too."""
    monkeypatch.setenv("MEDIACTL_DATA", str(tmp_path / "data"))
    for m in [m for m in sys.modules if m.startswith("mediactl")]:
        del sys.modules[m]
    from mediactl import db
    db._local.__dict__.clear()
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(tmp_path / "data" / "mediactl.db")
    old.execute("""CREATE TABLE trash (id INTEGER PRIMARY KEY AUTOINCREMENT, original_path TEXT,
        trash_path TEXT, size INTEGER, created REAL)""")
    old.execute("INSERT INTO trash(original_path, trash_path, size, created) VALUES ('x', 'y', 100, 0)")
    old.commit()
    old.close()
    rows = db.q("SELECT * FROM trash")
    assert rows[0]["original_path"] == "x" and rows[0]["size_after"] is None


def test_time_window():
    from mediactl.worker import in_window
    night = {"schedule_mode": "window", "window_start": "22:00", "window_end": "07:00"}
    assert in_window(night, dt.datetime(2026, 1, 1, 23, 30))
    assert in_window(night, dt.datetime(2026, 1, 1, 6, 59))
    assert not in_window(night, dt.datetime(2026, 1, 1, 12, 0))
    assert in_window({"schedule_mode": "always"})


def test_qsv_command_shape(env):
    from mediactl import db
    from mediactl.encoder import build_command
    s = dict(db.get_settings(), encoder="qsv", preset="slow", quality=23)
    info = {"bit_depth": 10, "video_index": 1, "subs": ["mov_text"], "color_transfer": "smpte2084"}
    cmd = " ".join(build_command("in.mp4", "out.mkv", info, s))
    assert "-c:v hevc_qsv" in cmd and "-profile:v main10" in cmd and "format=p010le" in cmd
    assert "-map 0:1" in cmd and "-c:s srt" in cmd and "-color_trc smpte2084" in cmd
    info8 = {"bit_depth": 8, "video_index": 0, "subs": ["ass"]}
    cmd8 = " ".join(build_command("in.mkv", "out.mkv", info8, s))
    assert "format=nv12" in cmd8 and "-profile:v main " in cmd8 and "-c:s copy" in cmd8


def _make(path, args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args, str(path)], check=True)


def _wait_for_resolve_jobs(client, job_ids, timeout=5):
    """Duplicate-resolve jobs run on web._resolve_worker_loop's background thread (started by the
    app's lifespan, which the web_client fixture's `with TestClient(...)` triggers), so a test must
    wait for that real thread to pick up and finish the job instead of asserting results the
    instant the enqueueing POST returns. Returns the finished job dicts, in the given order."""
    deadline = time.time() + timeout
    while True:
        jobs = [client.get(f"/api/duplicates/resolve-jobs/{jid}").json() for jid in job_ids]
        if all(j["status"] in ("done", "failed", "canceled") for j in jobs):
            return jobs
        if time.time() > deadline:
            raise AssertionError(f"resolve job(s) {job_ids} did not finish in time: {jobs}")
        time.sleep(0.05)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_scan_encode_restore(env):
    from mediactl import db, encoder, scanner
    (env / "show").mkdir()
    src = env / "show" / "ep01.mp4"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24", "-f", "lavfi", "-i", "sine",
                "-t", "4", "-c:v", "libx264", "-crf", "5", "-c:a", "aac"])
    _make(env / "show" / "ep02.mkv", ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2",
                                      "-c:v", "libx265", "-x265-params", "log-level=error"])
    s = db.get_settings()
    stats = scanner.scan(s)
    assert stats["seen"] == 2
    cands = [r["path"] for r in db.q("SELECT * FROM files") if scanner.is_candidate(r, s)]
    assert cands == [str(src)]
    assert scanner.queue_paths(cands) == 1 and scanner.queue_paths(cands) == 0

    job = db.q1("SELECT * FROM jobs WHERE status='queued'")
    encoder.run_job(job, s, should_pause=lambda: False)
    job = db.q1("SELECT * FROM jobs WHERE id=?", (job["id"],))
    assert job["status"] == "done", job["message"]
    out = env / "show" / "ep01.mkv"
    assert out.exists() and not src.exists()
    assert db.q1("SELECT codec FROM files WHERE path=?", (str(out),))["codec"] == "hevc"
    trash = db.q1("SELECT * FROM trash")
    assert Path(trash["trash_path"]).exists() and ".mediactl-trash" in trash["trash_path"]
    # Recorded on the trash row itself (not just the job row), so the % saved still shows even
    # after the encode history is cleared.
    assert trash["size_after"] == job["size_after"] and 0 < trash["size_after"] < trash["size"]

    restored = encoder.restore_from_trash(trash["id"])
    assert restored == str(src) and src.exists() and not out.exists()
    row = db.q1("SELECT * FROM files WHERE path=?", (str(src),))
    assert row and not scanner.is_candidate(row, s)  # restored files are not offered again


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_run_job_does_not_skip_a_manually_queued_already_hevc_file(env):
    """Regression test: run_job used to bail out with "already hevc" on ANY file already in
    skip_codecs, even one manually queued on purpose (e.g. from the Files view's "add to encode
    queue" override, or the Library page's "Already HEVC/AV1" filter) specifically because it's
    poorly encoded and would still shrink a lot. is_candidate() already keeps a file like that out
    of auto-queuing - the worker itself should trust a job that got queued anyway and let
    finalize_job's min_saving_pct check decide from the real result, not assume from the codec
    name alone."""
    from mediactl import db, encoder, scanner
    (env / "show").mkdir()
    src = env / "show" / "ep01.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24", "-t", "3", "-c:v", "libx265",
                "-crf", "5", "-x265-params", "log-level=error"])  # inefficient - re-encoding shrinks it a lot
    s = db.get_settings()
    row = scanner.upsert_file(str(src), str(env), src.stat())
    assert row["codec"] == "hevc" and not scanner.is_candidate(row, s)  # correctly not an auto-candidate

    assert scanner.queue_paths([str(src)]) == 1  # queued anyway - the manual-override path
    job = db.q1("SELECT * FROM jobs WHERE status='queued'")
    encoder.run_job(job, s, should_pause=lambda: False)
    job = db.q1("SELECT * FROM jobs WHERE id=?", (job["id"],))
    assert job["status"] == "done", job["message"]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_verify_rejects_truncated_output(env, tmp_path):
    from mediactl.encoder import EncodeError, verify_output
    from mediactl.probe import probe
    src, short = tmp_path / "a.mkv", tmp_path / "b.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "10", "-c:v", "libx264"])
    _make(short, ["-i", str(src), "-t", "3", "-c:v", "libx265", "-x265-params", "log-level=error"])
    with pytest.raises(EncodeError, match="duration"):
        verify_output(str(short), probe(str(src)))


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_qsv_without_gpu_falls_back_to_cpu(env, monkeypatch):
    from mediactl import db, encoder, scanner
    monkeypatch.setattr(encoder, "RENDER_DEVICE", "/nonexistent/renderD128")
    src = env / "vm.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264", "-crf", "5"])
    scanner.scan()
    scanner.queue_paths([str(src)])
    job = db.q1("SELECT * FROM jobs WHERE status='queued'")
    encoder.run_job(job, dict(db.get_settings(), encoder="qsv"), should_pause=lambda: False)
    j = db.q1("SELECT * FROM jobs WHERE id=?", (job["id"],))
    assert j["status"] == "done", j["message"]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_failed_encode_keeps_original(env, monkeypatch, tmp_path):
    from mediactl import db, encoder, scanner
    fake_gpu = tmp_path / "renderD128"
    fake_gpu.write_text("")   # exists, but isn't a GPU -> ffmpeg QSV init fails
    monkeypatch.setattr(encoder, "RENDER_DEVICE", str(fake_gpu))
    src = env / "x.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])
    scanner.scan()
    scanner.queue_paths([str(src)])
    job = db.q1("SELECT * FROM jobs WHERE status='queued'")
    encoder.run_job(job, dict(db.get_settings(), encoder="qsv"), should_pause=lambda: False)
    assert db.q1("SELECT status FROM jobs WHERE id=?", (job["id"],))["status"] == "failed"
    assert src.exists() and os.path.getsize(src) > 0
    assert not list(Path(db.get_settings()["scratch_dir"]).glob("*.mkv"))


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_run_job_fails_cleanly_when_scratch_has_no_room(env, monkeypatch):
    from mediactl import db, encoder, scanner
    src = env / "x.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])
    scanner.scan()
    scanner.queue_paths([str(src)])
    job = db.q1("SELECT * FROM jobs WHERE status='queued'")
    scratch_dir = Path(db.get_settings()["scratch_dir"])

    real_disk_usage = shutil.disk_usage

    def fake_disk_usage(path):
        u = real_disk_usage(path)
        return u._replace(free=0) if Path(path) == scratch_dir else u
    monkeypatch.setattr(encoder.shutil, "disk_usage", fake_disk_usage)

    encoder.run_job(job, db.get_settings(), should_pause=lambda: False)
    row = db.q1("SELECT * FROM jobs WHERE id=?", (job["id"],))
    assert row["status"] == "failed" and "not enough free space" in row["message"]
    assert src.exists() and os.path.getsize(src) > 0
    assert not list(scratch_dir.glob("*.mkv"))


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_run_job_fails_cleanly_when_destination_has_no_room(env, monkeypatch):
    # scratch itself has plenty of room, but it's on a different filesystem from the library
    # (e.g. local scratch + NAS library) - the final swap needs a real copy there, so that side
    # needs checking too, before running the whole encode only to fail at the very last step.
    from mediactl import db, encoder, scanner
    src = env / "x.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])
    scanner.scan()
    scanner.queue_paths([str(src)])
    job = db.q1("SELECT * FROM jobs WHERE status='queued'")

    monkeypatch.setattr(encoder, "_same_fs", lambda a, b: False)
    real_disk_usage = shutil.disk_usage

    def fake_disk_usage(path):
        u = real_disk_usage(path)
        return u._replace(free=0) if Path(path) == src.parent else u
    monkeypatch.setattr(encoder.shutil, "disk_usage", fake_disk_usage)

    encoder.run_job(job, db.get_settings(), should_pause=lambda: False)
    row = db.q1("SELECT * FROM jobs WHERE id=?", (job["id"],))
    assert row["status"] == "failed" and "not enough free space" in row["message"]
    assert src.exists() and os.path.getsize(src) > 0
    assert not list(Path(db.get_settings()["scratch_dir"]).glob("*.mkv"))


def test_install_output_cleans_up_partial_on_cross_fs_copy_failure(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "system/opt/nyabox/mediactl"))
    for m in [m for m in sys.modules if m.startswith("mediactl")]:
        del sys.modules[m]
    from mediactl import encoder

    src = tmp_path / "orig.mkv"
    src.write_bytes(b"original content")
    tmp = tmp_path / "encoded.mkv"
    tmp.write_bytes(b"encoded content")
    monkeypatch.setattr(encoder, "_same_fs", lambda a, b: False)  # force the copy path

    def boom(*_a, **_kw):
        raise OSError("disk full")
    monkeypatch.setattr(encoder.shutil, "copyfile", boom)

    with pytest.raises(OSError):
        encoder.install_output(str(tmp), str(src), {"keep_originals_days": 7, "library_roots": [str(tmp_path)]})

    assert src.read_bytes() == b"original content"  # untouched
    assert not Path(f"{src}.mediactl-partial").exists()  # no stray partial left behind


# ------------------------------------------------------------------ remote encode workers
def _queue_one_file(lib_dir):
    from mediactl import db, scanner
    src = lib_dir / "ep01.mkv"
    src.write_bytes(b"fake video bytes")
    db.ex("""INSERT INTO files(path, root, size, codec) VALUES (?, ?, ?, 'h264')""",
          (str(src), str(lib_dir), src.stat().st_size))
    scanner.queue_paths([str(src)])
    return src


def test_claim_next_job_assigns_worker_and_lease(remote_env):
    from mediactl import db, remote
    src = _queue_one_file(remote_env)
    claimed = remote.claim_next_job("my-pc")
    assert claimed["name"] == "ep01.mkv"
    assert claimed["source_size"] == src.stat().st_size
    row = db.q1("SELECT * FROM jobs WHERE id=?", (claimed["job_id"],))
    assert row["status"] == "running" and row["worker"] == "my-pc" and row["lease_expires"] > time.time()
    assert row["path"] == str(src)
    # already claimed - nothing left to hand to a second worker
    assert remote.claim_next_job("another-pc") is None


def test_claim_next_job_returns_none_when_nothing_queued(remote_env):
    from mediactl import remote
    assert remote.claim_next_job("my-pc") is None


def test_heartbeat_renews_lease_and_updates_progress(remote_env):
    from mediactl import db, remote
    _queue_one_file(remote_env)
    jid = remote.claim_next_job("my-pc")["job_id"]
    first_lease = db.q1("SELECT lease_expires FROM jobs WHERE id=?", (jid,))["lease_expires"]
    time.sleep(0.01)
    remote.heartbeat(jid, "my-pc", 42.5, "1.8x", 120.0)
    row = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["progress"] == 42.5 and row["speed"] == "1.8x" and row["eta"] == 120.0
    assert row["lease_expires"] > first_lease


def test_heartbeat_rejects_a_worker_that_does_not_own_the_job(remote_env):
    from mediactl import remote
    _queue_one_file(remote_env)
    jid = remote.claim_next_job("my-pc")["job_id"]
    with pytest.raises(remote.RemoteError):
        remote.heartbeat(jid, "someone-else", 10.0, None, None)


def test_release_expired_leases_requeues_abandoned_job(remote_env):
    from mediactl import db, remote
    _queue_one_file(remote_env)
    jid = remote.claim_next_job("my-pc")["job_id"]
    db.ex("UPDATE jobs SET lease_expires=? WHERE id=?", (time.time() - 1, jid))
    remote.release_expired_leases()
    row = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "queued" and row["worker"] is None and row["lease_expires"] is None


def test_mark_failed_updates_job_and_cleans_scratch_file(remote_env):
    from mediactl import db, remote
    _queue_one_file(remote_env)
    jid = remote.claim_next_job("my-pc")["job_id"]
    scratch = Path(db.get_settings()["scratch_dir"]); scratch.mkdir(parents=True, exist_ok=True)
    leftover = scratch / f"job{jid}.mkv"; leftover.write_bytes(b"partial")
    remote.mark_failed(jid, "my-pc", "ffmpeg crashed")
    row = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "failed" and row["message"] == "ffmpeg crashed"
    assert not leftover.exists()


def test_mark_failed_from_the_wrong_worker_only_cleans_up(remote_env):
    from mediactl import db, remote
    _queue_one_file(remote_env)
    jid = remote.claim_next_job("my-pc")["job_id"]
    remote.mark_failed(jid, "someone-else", "nope")
    row = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "running"  # not this worker's job to fail - left alone


def _queue_file_with_a_weird_name(lib_dir):
    """A filename SMB could never carry as a literal path component (`:` is the NTFS alternate-
    data-stream separator at the wire level) - exactly the case that used to need a sanitized
    staged copy. Over plain HTTP (job_source_path/job_result_path, see remote.py), the path never
    goes over any wire protocol at all, so this is no longer special in any way."""
    from mediactl import db, scanner
    show = lib_dir / "Show: Subtitle"
    show.mkdir()
    src = show / "ep01.mkv"
    src.write_bytes(b"fake video bytes")
    db.ex("""INSERT INTO files(path, root, size, codec) VALUES (?, ?, ?, 'h264')""",
          (str(src), str(lib_dir), src.stat().st_size))
    scanner.queue_paths([str(src)])
    return src


def test_claim_next_job_handles_a_path_with_characters_illegal_over_smb(remote_env):
    from mediactl import remote
    src = _queue_file_with_a_weird_name(remote_env)
    claimed = remote.claim_next_job("my-pc")
    assert claimed is not None
    assert claimed["name"] == "ep01.mkv"
    assert remote.job_source_path(claimed["job_id"], "my-pc") == str(src)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_mark_done_finalizes_exactly_like_a_local_job(remote_env):
    from mediactl import db, remote
    src = remote_env / "ep01.mp4"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264", "-crf", "5"])
    db.ex("""INSERT INTO files(path, root, size) VALUES (?, ?, ?)""",
          (str(src), str(remote_env), src.stat().st_size))
    db.set_settings({"min_saving_pct": 1})
    jid = db.ex("""INSERT INTO jobs(path, status, priority, created) VALUES (?, 'queued', 0, ?)""",
                (str(src), time.time()))
    claimed = remote.claim_next_job("my-pc")
    assert claimed["job_id"] == jid
    scratch = Path(db.get_settings()["scratch_dir"]); scratch.mkdir(parents=True, exist_ok=True)
    out = scratch / f"job{jid}.mkv"
    _make(out, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2",
                "-c:v", "libx265", "-crf", "35", "-x265-params", "log-level=error"])

    src_size = src.stat().st_size
    remote.mark_done(jid, "my-pc")
    row = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "done"
    final = Path(src).with_suffix(".mkv")
    assert final.exists() and not src.exists()
    assert not out.exists()  # moved into place, not left behind in scratch
    # size_before must land in the jobs row from finalize_job itself, not just from run_job's own
    # pre-encode write (a remote job never goes through run_job) - otherwise it silently drops out
    # of both the Storage savings total and savings_ratio()'s average, which both key off it.
    assert row["size_before"] == src_size
    assert row["size_after"] and 0 < row["size_after"] < row["size_before"]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_mark_done_counts_toward_storage_savings(remote_env):
    """The actual, user-visible symptom this guards against: a job finished by a remote worker
    must contribute to the Overview page's Storage savings total and to savings_ratio()'s running
    average exactly like a local one does - not silently vanish from both because its jobs row
    never got a size_before."""
    from mediactl import db, remote, scanner
    src = remote_env / "ep01.mp4"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264", "-crf", "5"])
    db.ex("""INSERT INTO files(path, root, size) VALUES (?, ?, ?)""",
          (str(src), str(remote_env), src.stat().st_size))
    db.set_settings({"min_saving_pct": 1})
    jid = db.ex("""INSERT INTO jobs(path, status, priority, created) VALUES (?, 'queued', 0, ?)""",
                (str(src), time.time()))
    remote.claim_next_job("my-pc")
    scratch = Path(db.get_settings()["scratch_dir"]); scratch.mkdir(parents=True, exist_ok=True)
    out = scratch / f"job{jid}.mkv"
    _make(out, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2",
                "-c:v", "libx265", "-crf", "35", "-x265-params", "log-level=error"])
    remote.mark_done(jid, "my-pc")

    row = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    saved = db.q1("SELECT COALESCE(SUM(size_before-size_after),0) s, COUNT(*) n FROM jobs WHERE status='done'")
    assert saved["n"] == 1
    assert saved["s"] == row["size_before"] - row["size_after"] > 0
    assert scanner.savings_ratio() == pytest.approx(1 - row["size_after"] / row["size_before"])


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_mark_done_reports_skipped_for_too_small_a_gain(remote_env):
    from mediactl import db, remote
    src = remote_env / "ep01.mp4"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx265",
                "-crf", "40", "-x265-params", "log-level=error"])
    db.ex("""INSERT INTO files(path, root, size) VALUES (?, ?, ?)""",
          (str(src), str(remote_env), src.stat().st_size))
    db.set_settings({"min_saving_pct": 99})
    jid = db.ex("""INSERT INTO jobs(path, status, priority, created) VALUES (?, 'queued', 0, ?)""",
                (str(src), time.time()))
    remote.claim_next_job("my-pc")
    scratch = Path(db.get_settings()["scratch_dir"]); scratch.mkdir(parents=True, exist_ok=True)
    out = scratch / f"job{jid}.mkv"
    shutil.copyfile(src, out)

    remote.mark_done(jid, "my-pc")
    row = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "skipped"
    assert src.exists()  # original kept


def test_mark_done_fails_cleanly_when_the_upload_never_arrived(remote_env):
    from mediactl import db, remote
    src = remote_env / "ep01.mkv"; src.write_bytes(b"x")
    db.ex("""INSERT INTO files(path, root, size) VALUES (?, ?, ?)""", (str(src), str(remote_env), 1))
    jid = db.ex("""INSERT INTO jobs(path, status, priority, created) VALUES (?, 'queued', 0, ?)""",
                (str(src), time.time()))
    remote.claim_next_job("my-pc")
    remote.mark_done(jid, "my-pc")
    row = db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "failed"
    assert "upload incomplete" in row["message"]


# ------------------------------------------------------------------ /api/remote/* over HTTP
def test_remote_api_needs_the_right_password_and_the_feature_on(web_client):
    client, web, _env_file, _rij = web_client
    r = client.get("/api/remote/jobs/next")
    assert r.status_code == 401  # no credentials at all

    import base64
    def basic(user, pw):
        return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}

    r = client.get("/api/remote/jobs/next", headers=basic("pc1", "wrong"))
    assert r.status_code == 401

    r = client.get("/api/remote/jobs/next", headers=basic("pc1", "changeme"))
    assert r.status_code == 403  # remote_workers_enabled defaults to False

    web.db.set_settings({"remote_workers_enabled": True})
    r = client.get("/api/remote/jobs/next", headers=basic("pc1", "changeme"))
    assert r.status_code == 200 and r.json() == {"job": None}  # nothing queued yet


def _remote_auth(user="pc1", pw="changeme"):
    import base64
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def test_remote_source_streams_the_real_file_and_result_writes_to_scratch(web_client, tmp_path):
    """The actual replacement for SMB: both source and result are just an octet stream on this
    same HTTP connection - no share, no mount, and (see the next test) no restriction on what the
    path looks like."""
    client, web, *_ = web_client
    web.db.set_settings({"remote_workers_enabled": True, "scratch_dir": str(tmp_path / "scratch")})
    show = tmp_path / "Show: Subtitle"; show.mkdir()
    src = show / "ep01.mkv"; src.write_bytes(b"fake video bytes")
    web.db.ex("INSERT INTO files(path, root, size, codec) VALUES (?, ?, ?, 'h264')",
              (str(src), str(tmp_path), src.stat().st_size))
    from mediactl import scanner
    scanner.queue_paths([str(src)])
    headers = _remote_auth()

    claimed = client.get("/api/remote/jobs/next", headers=headers).json()["job"]
    jid = claimed["job_id"]
    assert claimed["name"] == "ep01.mkv"

    r = client.get(f"/api/remote/jobs/{jid}/source", headers=headers)
    assert r.status_code == 200 and r.content == b"fake video bytes"

    r = client.post(f"/api/remote/jobs/{jid}/result", headers=headers, content=b"fake encoded bytes")
    assert r.status_code == 200
    scratch = Path(web.db.get_settings()["scratch_dir"])
    assert (scratch / f"job{jid}.mkv").read_bytes() == b"fake encoded bytes"


def test_remote_source_404_once_the_file_is_gone(web_client, tmp_path):
    client, web, *_ = web_client
    web.db.set_settings({"remote_workers_enabled": True})
    src = tmp_path / "ep01.mkv"; src.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size, codec) VALUES (?, ?, ?, 'h264')", (str(src), str(tmp_path), 1))
    from mediactl import scanner
    scanner.queue_paths([str(src)])
    headers = _remote_auth()
    jid = client.get("/api/remote/jobs/next", headers=headers).json()["job"]["job_id"]
    src.unlink()
    r = client.get(f"/api/remote/jobs/{jid}/source", headers=headers)
    assert r.status_code == 404


def test_remote_source_and_result_refuse_a_worker_that_does_not_own_the_job(web_client, tmp_path):
    client, web, *_ = web_client
    web.db.set_settings({"remote_workers_enabled": True})
    src = tmp_path / "ep01.mkv"; src.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size, codec) VALUES (?, ?, ?, 'h264')", (str(src), str(tmp_path), 1))
    from mediactl import scanner
    scanner.queue_paths([str(src)])
    jid = client.get("/api/remote/jobs/next", headers=_remote_auth("pc1")).json()["job"]["job_id"]
    other = _remote_auth("someone-else")
    assert client.get(f"/api/remote/jobs/{jid}/source", headers=other).status_code == 409
    assert client.post(f"/api/remote/jobs/{jid}/result", headers=other, content=b"x").status_code == 409


def test_remote_release_puts_a_claimed_job_back_in_the_queue_immediately(web_client, tmp_path):
    """A worker stopped cleanly (Ctrl+C) calls this instead of making the server wait out the
    lease - see nyaworker.py's main loop / remote.release_job."""
    client, web, *_ = web_client
    web.db.set_settings({"remote_workers_enabled": True})
    src = tmp_path / "ep01.mkv"; src.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size, codec) VALUES (?, ?, ?, 'h264')", (str(src), str(tmp_path), 1))
    from mediactl import scanner
    scanner.queue_paths([str(src)])
    headers = _remote_auth("pc1")
    jid = client.get("/api/remote/jobs/next", headers=headers).json()["job"]["job_id"]
    assert web.db.q1("SELECT status, worker FROM jobs WHERE id=?", (jid,))["status"] == "running"

    r = client.post(f"/api/remote/jobs/{jid}/release", headers=headers)
    assert r.status_code == 200

    row = web.db.q1("SELECT status, worker, lease_expires FROM jobs WHERE id=?", (jid,))
    assert row == {"status": "queued", "worker": None, "lease_expires": None}


def test_remote_release_is_a_no_op_for_a_job_that_is_not_yours(web_client, tmp_path):
    client, web, *_ = web_client
    web.db.set_settings({"remote_workers_enabled": True})
    src = tmp_path / "ep01.mkv"; src.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size, codec) VALUES (?, ?, ?, 'h264')", (str(src), str(tmp_path), 1))
    from mediactl import scanner
    scanner.queue_paths([str(src)])
    jid = client.get("/api/remote/jobs/next", headers=_remote_auth("pc1")).json()["job"]["job_id"]

    r = client.post(f"/api/remote/jobs/{jid}/release", headers=_remote_auth("someone-else"))
    assert r.status_code == 200  # tolerant, like mark_failed - nothing for this worker to undo

    row = web.db.q1("SELECT status, worker FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "running" and row["worker"] == "pc1"  # untouched - still pc1's job


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_remote_worker_http_flow_handles_a_path_with_characters_illegal_over_smb(web_client, tmp_path):
    """End-to-end over the real HTTP endpoints: a colon in the path - something SMB could never
    carry as a literal path component - needs no special handling at all now that transfer is
    plain HTTP."""
    client, web, *_ = web_client
    web.db.set_settings({"remote_workers_enabled": True, "min_saving_pct": 1,
                          "scratch_dir": str(tmp_path / "scratch")})
    show = tmp_path / "Show: Subtitle"; show.mkdir()
    src = show / "ep01.mp4"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264", "-crf", "5"])
    web.db.ex("INSERT INTO files(path, root, size) VALUES (?, ?, ?)", (str(src), str(tmp_path), src.stat().st_size))
    web.db.ex("INSERT INTO jobs(path, status, priority, created) VALUES (?, 'queued', 0, ?)",
              (str(src), time.time()))
    headers = _remote_auth()

    claimed = client.get("/api/remote/jobs/next", headers=headers).json()["job"]
    jid = claimed["job_id"]
    assert claimed["name"] == "ep01.mp4"

    r = client.get(f"/api/remote/jobs/{jid}/source", headers=headers)
    assert r.status_code == 200
    downloaded = tmp_path / "downloaded.mp4"
    downloaded.write_bytes(r.content)

    encoded = tmp_path / "encoded.mkv"
    _make(encoded, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2",
                    "-c:v", "libx265", "-crf", "35", "-x265-params", "log-level=error"])
    assert client.post(f"/api/remote/jobs/{jid}/result", headers=headers,
                        content=encoded.read_bytes()).status_code == 200
    assert client.post(f"/api/remote/jobs/{jid}/done", headers=headers).status_code == 200

    row = web.db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
    assert row["status"] == "done"
    final = show / "ep01.mkv"
    assert final.exists() and not src.exists()


# ------------------------------------------------------------------ dashboard auth / credentials
def test_login_with_default_password_flags_must_change(web_client):
    client, _web, _env_file, _rij = web_client
    r = client.post("/api/login", json={"password": "changeme"})
    assert r.status_code == 200 and r.json()["must_change_password"] is True


def test_login_wrong_password_rejected(web_client):
    client, _web, _env_file, _rij = web_client
    assert client.post("/api/login", json={"password": "nope"}).status_code == 401


def test_account_status_reflects_defaults(web_client):
    client, _web, _env_file, _rij = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.get("/api/account")
    assert r.status_code == 200
    assert r.json() == {"role": "admin", "must_change_password": True, "qbit_username": "admin", "jellyfin_username": "nyabox"}


def test_change_credentials_persists_and_clears_must_change(web_client):
    client, web, env_file, _rij = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/account/credentials", json={
        "admin_password": "NewPass1234", "qbit_username": "bob", "qbit_password": "newqbitpw",
        "jellyfin_password": "newjfpw1",
    })
    assert r.status_code == 200 and r.json()["must_change_password"] is False
    assert web.ADMIN_PASSWORD == "NewPass1234"
    assert web.qbit.user == "bob" and web.qbit.password == "newqbitpw"
    assert web.jellyfin.password == "newjfpw1"
    saved = env_file.read_text()
    assert "ADMIN_PASSWORD=NewPass1234" in saved
    assert "QBIT_USERNAME=bob" in saved and "QBIT_PASSWORD=newqbitpw" in saved
    assert "JELLYFIN_PASSWORD=newjfpw1" in saved
    # the old password no longer works, the new one does
    assert client.post("/api/login", json={"password": "changeme"}).status_code == 401
    assert client.post("/api/login", json={"password": "NewPass1234"}).status_code == 200


def test_change_credentials_rejects_short_jellyfin_password(web_client):
    client, _web, _env_file, _rij = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.post("/api/account/credentials", json={"jellyfin_password": "short"}).status_code == 400


def test_change_credentials_rejects_short_passwords(web_client):
    client, _web, _env_file, _rij = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.post("/api/account/credentials", json={"admin_password": "short"}).status_code == 400
    assert client.post("/api/account/credentials", json={"qbit_password": "ab"}).status_code == 400


def test_change_credentials_only_updates_given_fields(web_client):
    client, web, env_file, _rij = web_client
    client.post("/api/login", json={"password": "changeme"})
    client.post("/api/account/credentials", json={"qbit_username": "bob", "qbit_password": "newqbitpw"})
    assert web.ADMIN_PASSWORD == "changeme"  # untouched
    assert "ADMIN_PASSWORD=changeme" in env_file.read_text()


# ------------------------------------------------------------------ qBittorrent client API compat
def test_qbit_login_accepts_both_api_response_shapes(monkeypatch):
    import httpx

    from mediactl.clients import QBit

    for status, body in [(200, "Ok."), (204, "")]:  # qBittorrent <= 4.x, and 5.x
        qbit = QBit(url="http://qbit.invalid", user="admin", password="changeme")
        monkeypatch.setattr(qbit._client, "post", lambda *a, s=status, b=body, **kw: httpx.Response(s, text=b))
        qbit._login()  # must not raise
        assert qbit._logged_in is True


def test_qbit_login_rejects_both_api_failure_shapes(monkeypatch):
    import httpx

    from mediactl.clients import QBit, ServiceError

    for status, body in [(200, "Fails."), (401, "Unauthorized")]:  # qBittorrent <= 4.x, and 5.x
        qbit = QBit(url="http://qbit.invalid", user="admin", password="wrong")
        monkeypatch.setattr(qbit._client, "post", lambda *a, s=status, b=body, **kw: httpx.Response(s, text=b))
        with pytest.raises(ServiceError):
            qbit._login()


# ------------------------------------------------------------------ Jellyfin auto-setup
def test_jellyfin_auto_setup_creates_user_and_api_key(web_client):
    client, web, _env_file, real_init_jellyfin = web_client
    calls = []
    web.jellyfin.public_info = lambda: {"StartupWizardCompleted": False}
    web.jellyfin.run_startup_wizard = lambda user, pw: calls.append(("wizard", user, pw))
    web.jellyfin.create_api_key = lambda user, pw: calls.append(("key", user, pw)) or "jf-api-key-123"
    real_init_jellyfin()
    assert calls == [("wizard", "nyabox", "changeme"), ("key", "nyabox", "changeme")]
    client.post("/api/login", json={"password": "changeme"})
    assert client.get("/api/settings").json()["jellyfin_api_key"] == "jf-api-key-123"


def test_jellyfin_auto_setup_retries_a_few_times_then_succeeds(web_client):
    from mediactl.clients import ServiceError

    _client, web, _env_file, real_init_jellyfin = web_client
    attempts = []

    def flaky_wizard(user, pw):
        attempts.append(1)
        if len(attempts) < 2:
            raise ServiceError("transient 404, routes not ready yet")

    web.jellyfin.public_info = lambda: {"StartupWizardCompleted": False}
    web.jellyfin.run_startup_wizard = flaky_wizard
    web.jellyfin.create_api_key = lambda user, pw: "jf-api-key-123"
    monkeypatch_time_sleep = web.time.sleep
    web.time.sleep = lambda *_: None  # don't actually wait between retries in the test
    try:
        real_init_jellyfin()
    finally:
        web.time.sleep = monkeypatch_time_sleep
    assert attempts == [1, 1]  # failed once, then succeeded on retry - not hammered endlessly


def test_jellyfin_auto_setup_gives_up_after_a_few_failures(web_client):
    from mediactl.clients import ServiceError

    _client, web, _env_file, real_init_jellyfin = web_client
    attempts = []

    def always_fails(user, pw):
        attempts.append(1)
        raise ServiceError("still 404")

    web.jellyfin.public_info = lambda: {"StartupWizardCompleted": False}
    web.jellyfin.run_startup_wizard = always_fails
    monkeypatch_time_sleep = web.time.sleep
    web.time.sleep = lambda *_: None
    try:
        real_init_jellyfin()  # must not raise, and must not retry forever
    finally:
        web.time.sleep = monkeypatch_time_sleep
    assert len(attempts) == 3  # one immediate try + the (5, 30) backoff retries, then it gave up


def test_jellyfin_auto_setup_skips_if_already_done(web_client):
    _client, web, _env_file, real_init_jellyfin = web_client
    web.jellyfin.public_info = lambda: {"StartupWizardCompleted": True}
    web.jellyfin.run_startup_wizard = lambda *a: (_ for _ in ()).throw(AssertionError("should not run"))
    real_init_jellyfin()  # must not raise


def test_overview_includes_smart_state(web_client):
    client, web, *_ = web_client
    web.db.set_state("smart", [{"device": "/dev/sda", "passed": True, "model": "Fake HDD"}])
    client.post("/api/login", json={"password": "changeme"})
    r = client.get("/api/overview")
    assert r.status_code == 200
    assert r.json()["smart"] == [{"device": "/dev/sda", "passed": True, "model": "Fake HDD"}]


def test_overview_smart_defaults_to_empty(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.get("/api/overview").json()["smart"] == []


def test_overview_includes_dedup_stats(web_client):
    client, web, *_ = web_client
    web.db.ex("INSERT INTO dup_groups(kind, confidence, created) VALUES('exact', NULL, 0)")
    web.db.set_state("last_dedup_scan", 123.0)
    web.db.set_state("dedup_scan", {"running": True, "stage": "visual", "checked": 3, "total": 10})
    client.post("/api/login", json={"password": "changeme"})
    dedup = client.get("/api/overview").json()["dedup"]
    assert dedup["groups"] == 1
    assert dedup["last_scan"] == 123.0
    assert dedup["scan"] == {"running": True, "stage": "visual", "checked": 3, "total": 10}


def test_storage_add_list_remove(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})

    assert client.get("/api/storage").json() == []

    r = client.post("/api/storage", json={"name": "nas", "server": "192.168.1.110", "share": "Videos",
                                           "username": "u", "password": "p"})
    assert r.status_code == 200, r.text

    listed = client.get("/api/storage").json()
    assert listed == [{"name": "nas", "type": "smb", "server": "192.168.1.110", "share": "Videos",
                        "smb_version": "3.0", "mounted": False}]

    conf = (web.storage.STORAGE_DIR / "nas.conf").read_text()
    assert 'SERVER="192.168.1.110"' in conf and 'SHARE="Videos"' in conf and 'LIBRARY="yes"' in conf
    cred = (web.storage.STORAGE_DIR / "nas.cred").read_text()
    assert cred == "username=u\npassword=p\n"

    assert client.delete("/api/storage/nas").status_code == 200
    assert client.get("/api/storage").json() == []
    assert not (web.storage.STORAGE_DIR / "nas.conf").exists()
    assert not (web.storage.STORAGE_DIR / "nas.cred").exists()


def test_storage_add_shows_mounted_once_the_host_mounts_it(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    client.post("/api/storage", json={"name": "nas", "server": "192.168.1.110", "share": "Videos"})
    assert client.get("/api/storage").json()[0]["mounted"] is False

    # the actual mount only ever happens on the host; fake what the host mounting it would mean
    # for this container's view of /mnt (can't make a real mountpoint in a test).
    web.storage._is_mounted = lambda name: name == "nas"
    assert client.get("/api/storage").json()[0]["mounted"] is True


def test_storage_rejects_duplicate_name(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    body = {"name": "nas", "server": "192.168.1.110", "share": "Videos"}
    assert client.post("/api/storage", json=body).status_code == 200
    r = client.post("/api/storage", json=body)
    assert r.status_code == 400 and "already exists" in r.json()["detail"]


def test_storage_rejects_shell_metacharacters(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/storage", json={"name": "nas", "server": "192.168.1.110",
                                           "share": 'Videos" ; rm -rf / #'})
    assert r.status_code == 400


def test_storage_rejects_bad_name(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/storage", json={"name": "Not Valid!", "server": "x", "share": "y"})
    assert r.status_code == 400


def test_storage_connection_test_failure_blocks_add(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})

    def fails(*a):
        raise web.storage.StorageError("couldn't connect: NT_STATUS_LOGON_FAILURE")
    web.storage._test_smb = fails

    r = client.post("/api/storage", json={"name": "nas", "server": "192.168.1.110", "share": "Videos"})
    assert r.status_code == 400 and "LOGON_FAILURE" in r.json()["detail"]
    assert client.get("/api/storage").json() == []  # nothing written on a failed test


def test_logs_unknown_service_404s(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.get("/api/logs/nope").status_code == 404


def test_logs_tail_reads_web_log(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.logs.MEDIACTL_DIR.mkdir(parents=True, exist_ok=True)
    (web.logs.MEDIACTL_DIR / "web.log").write_text("line one\nline two\n")

    r = client.get("/api/logs/web")
    assert r.status_code == 200
    body = r.json()
    assert body["text"] == "line one\nline two\n"
    assert body["offset"] == body["size"] == len("line one\nline two\n")


def test_logs_tail_only_returns_new_text_since_offset(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.logs.MEDIACTL_DIR.mkdir(parents=True, exist_ok=True)
    path = web.logs.MEDIACTL_DIR / "web.log"
    path.write_text("line one\n")
    first = client.get("/api/logs/web").json()
    assert first["text"] == "line one\n"

    with open(path, "a") as f:
        f.write("line two\n")
    second = client.get(f"/api/logs/web?offset={first['offset']}").json()
    assert second["text"] == "line two\n"


def test_logs_tail_resets_on_stale_offset(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.logs.MEDIACTL_DIR.mkdir(parents=True, exist_ok=True)
    path = web.logs.MEDIACTL_DIR / "web.log"
    path.write_text("short\n")
    # an offset far past the (rotated/truncated) file's current size must not 500 or hang
    r = client.get("/api/logs/web?offset=999999")
    assert r.status_code == 200 and r.json()["text"] == "short\n"


def test_logs_missing_file_returns_empty(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.get("/api/logs/worker")
    assert r.status_code == 200
    assert r.json() == {"text": "", "offset": 0, "size": 0}


def test_logs_jellyfin_picks_the_newest_log_file(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    d = web.logs.JELLYFIN_LOG_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / "log_20261201.log").write_text("old day\n")
    (d / "log_20261208.log").write_text("today\n")
    os.utime(d / "log_20261201.log", (1000, 1000))
    os.utime(d / "log_20261208.log", (2000, 2000))

    r = client.get("/api/logs/jellyfin")
    assert r.json()["text"] == "today\n"


def test_logs_qbittorrent_reads_its_own_log_path(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.logs.QBIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    web.logs.QBIT_LOG.write_text("qbit started\n")

    r = client.get("/api/logs/qbittorrent")
    assert r.json()["text"] == "qbit started\n"


def test_power_rejects_unknown_action(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/power", json={"action": "nope"})
    assert r.status_code == 400


def test_power_unavailable_without_the_request_file(web_client):
    # the file only exists on a system where ensure_conf has run and nyabox-power-watch.path is
    # wired up (see power.sh) - without it there's no host side to apply the request.
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/power", json={"action": "reboot"})
    assert r.status_code == 503


def test_power_writes_the_request_file(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    req_file = web.POWER_REQUEST_FILE
    req_file.parent.mkdir(parents=True, exist_ok=True)
    req_file.touch()

    r = client.post("/api/power", json={"action": "reboot"})
    assert r.status_code == 200
    assert req_file.read_text() == "reboot"


def test_power_update_sets_running_state_immediately(web_client):
    # the host (power.sh) also records this once it actually starts, but the dashboard shouldn't
    # have to wait for that round trip just to show "updating..." right after the click.
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    req_file = web.POWER_REQUEST_FILE
    req_file.parent.mkdir(parents=True, exist_ok=True)
    req_file.touch()
    assert client.get("/api/update").json() == {}

    r = client.post("/api/power", json={"action": "update"})
    assert r.status_code == 200
    assert client.get("/api/update").json()["running"] is True


def test_smb_protocol_mapped_to_smbclient_dialect(monkeypatch):
    # smbclient rejects the kernel cifs.ko `vers=` format (e.g. "SMB2.1") that SMB_VERSIONS and
    # storage.sh's mount option use - it needs its own dialect keywords. Caught a real bug where
    # every dashboard-added SMB share failed its preflight test regardless of the NAS itself.
    # Force a fresh import: a web_client-using test earlier in the run may have permanently
    # replaced storage._test_smb with a no-op (a plain attribute assignment, not monkeypatch.setattr,
    # so it's never reverted) on the module object sys.modules would otherwise hand back.
    for m in [m for m in sys.modules if m.startswith("mediactl")]:
        del sys.modules[m]
    from mediactl import storage
    monkeypatch.setattr(storage.shutil, "which", lambda name: "/usr/bin/smbclient")
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    monkeypatch.setattr(storage.subprocess, "run", fake_run)

    for vers in storage.SMB_VERSIONS:
        storage._test_smb("192.168.1.110", "Videos", "", "", vers)
        argv = captured["argv"]
        proto = argv[argv.index("-m") + 1]
        assert proto == storage._SMBCLIENT_PROTOCOL[vers]
        assert "." not in proto  # the old bug: f"SMB{vers}" produced e.g. "SMB2.1", which smbclient rejects


def test_browse_lists_dirs_and_files(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    (tmp_path / "Shows").mkdir()
    (tmp_path / "movie.mkv").write_text("x")
    (tmp_path / ".hidden").mkdir()

    r = client.get(f"/api/browse?path={tmp_path}")
    assert r.status_code == 200
    entries = {(e["name"], e["dir"]) for e in r.json()["entries"]}
    assert ("Shows", True) in entries
    assert ("movie.mkv", False) in entries
    assert not any(name.startswith(".") for name, _ in entries)


def test_browse_includes_file_size_and_mtime_but_not_for_folders(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    (tmp_path / "Shows").mkdir()
    (tmp_path / "movie.mkv").write_bytes(b"x" * 1234)

    entries = {e["name"]: e for e in client.get(f"/api/browse?path={tmp_path}").json()["entries"]}
    assert entries["movie.mkv"]["size"] == 1234 and entries["movie.mkv"]["mtime"] is not None
    assert entries["Shows"]["size"] is None  # folders: see GET /api/browse/size instead


def test_browse_size_sums_a_whole_subtree(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    show = tmp_path / "Show"
    (show / "Season 1").mkdir(parents=True)
    (show / "ep01.mkv").write_bytes(b"x" * 100)
    (show / "Season 1" / "ep02.mkv").write_bytes(b"x" * 250)
    (show / ".mediactl-trash").mkdir()
    (show / ".mediactl-trash" / "old.mkv").write_bytes(b"x" * 999)  # hidden - not counted

    r = client.get(f"/api/browse/size?path={show}")
    assert r.status_code == 200 and r.json()["size"] == 350


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_thumbnail_returns_a_real_jpeg(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    src = tmp_path / "ep01.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "3", "-c:v", "libx264"])
    # a known duration keeps the 30%-in seek inside this short test clip (unknown falls back to a
    # fixed 30s, well past the end of a 3-second clip)
    web.db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,?,3.0)",
             (str(src), str(tmp_path), src.stat().st_size))

    r = client.get(f"/api/thumbnail?path={src}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content[:2] == b"\xff\xd8"  # JPEG magic bytes


def test_thumbnail_404s_on_a_missing_file(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    r = client.get(f"/api/thumbnail?path={tmp_path}/nope.mkv")
    assert r.status_code == 404


def test_browse_rejects_paths_outside_allowed_roots(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.get("/api/browse?path=/etc")
    assert r.status_code == 400


def test_browse_404s_on_a_file(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    f = tmp_path / "video.mkv"
    f.write_text("x")

    r = client.get(f"/api/browse?path={f}")
    assert r.status_code == 404


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_browse_check_reports_a_candidate_as_worth_encoding(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"min_size_mb": 0, "min_saving_pct": 1})
    src = tmp_path / "ep01.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])

    r = client.post("/api/browse/check", json={"paths": [str(src)]})
    assert r.status_code == 200
    (result,) = r.json()["results"]
    assert result["codec"] == "h264" and result["worth_encoding"] is True and result["reason"] is None

    # the probe upserts a files row, so the path is now queueable via the regular /api/queue
    q = client.post("/api/queue", json={"paths": [str(src)]})
    assert q.status_code == 200 and q.json()["added"] == 1


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_browse_check_reports_an_already_efficient_codec_with_a_reason(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"min_size_mb": 0, "skip_codecs": ["hevc", "av1"]})
    src = tmp_path / "ep01.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx265"])

    (result,) = client.post("/api/browse/check", json={"paths": [str(src)]}).json()["results"]
    assert result["worth_encoding"] is False and "hevc" in result["reason"]


def test_browse_check_rejects_a_non_video_extension(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    f = tmp_path / "notes.txt"
    f.write_text("x")

    (result,) = client.post("/api/browse/check", json={"paths": [str(f)]}).json()["results"]
    assert result["worth_encoding"] is False and "extension" in result["error"]


def test_browse_check_requires_admin(viewer_client, tmp_path):
    client, web, _env = viewer_client
    client.post("/api/login", json={"password": "viewerpw123"})
    r = client.post("/api/browse/check", json={"paths": [str(tmp_path / "x.mkv")]})
    assert r.status_code == 403


def test_smb_share_with_subfolder_connects_to_top_share_only(monkeypatch):
    # smbclient has no share literally named "Videos/Anime" (NT_STATUS_BAD_NETWORK_NAME) - connect
    # to the real share ("Videos") and -D into the subfolder instead.
    for m in [m for m in sys.modules if m.startswith("mediactl")]:
        del sys.modules[m]
    from mediactl import storage
    monkeypatch.setattr(storage.shutil, "which", lambda name: "/usr/bin/smbclient")
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    monkeypatch.setattr(storage.subprocess, "run", fake_run)

    storage._test_smb("192.168.1.110", "Videos/Anime", "u", "p", "2.1")
    argv = captured["argv"]
    assert argv[1] == "//192.168.1.110/Videos"
    assert argv[argv.index("-D") + 1] == "Anime"

    storage._test_smb("192.168.1.110", "Videos", "u", "p", "2.1")
    assert "-D" not in captured["argv"]


def test_smb_share_strips_surrounding_slashes(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.storage._test_smb = lambda *a: None
    r = client.post("/api/storage", json={"name": "nas", "server": "192.168.1.110", "share": "Kacper/Anime/"})
    assert r.status_code == 200, r.text
    conf = (web.storage.STORAGE_DIR / "nas.conf").read_text()
    assert 'SHARE="Kacper/Anime"' in conf


def test_share_get_defaults_to_disabled(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.get("/api/share").json() == {"enabled": False, "ftp_enabled": False, "paths": []}


def test_share_set_persists_and_round_trips(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web.share, "SHARE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    (tmp_path / "anime").mkdir()
    (tmp_path / "media").mkdir()
    paths = [str(tmp_path / "anime"), str(tmp_path / "media")]

    r = client.put("/api/share", json={"enabled": True, "ftp_enabled": True, "paths": paths})
    assert r.status_code == 200, r.text
    assert r.json() == {"enabled": True, "ftp_enabled": True, "paths": paths}
    assert client.get("/api/share").json() == {"enabled": True, "ftp_enabled": True, "paths": paths}

    text = web.share.SHARE_CONF.read_text()
    assert 'ENABLED="yes"' in text
    assert 'FTP_ENABLED="yes"' in text
    assert f'"{tmp_path / "anime"}"' in text


def test_share_rejects_paths_outside_allowed_roots(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.put("/api/share", json={"enabled": False, "paths": ["/etc"]})
    assert r.status_code == 400


def test_share_rejects_nonexistent_folder(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web.share, "SHARE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    r = client.put("/api/share", json={"enabled": False, "paths": [str(tmp_path / "nope")]})
    assert r.status_code == 400


def test_share_rejects_duplicate_folder_names(web_client, tmp_path, monkeypatch):
    # two different source folders that happen to share a basename would collide once bind-mounted
    # side by side under the one combined share root (see share.sh) - reject it up front instead.
    client, web, *_ = web_client
    monkeypatch.setattr(web.share, "SHARE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    (tmp_path / "a" / "anime").mkdir(parents=True)
    (tmp_path / "b" / "anime").mkdir(parents=True)
    r = client.put("/api/share", json={"enabled": False,
                                        "paths": [str(tmp_path / "a" / "anime"), str(tmp_path / "b" / "anime")]})
    assert r.status_code == 400
    assert "collide" in r.json()["detail"]


def test_worker_heartbeat_keeps_blocked_reason_and_refreshes(env):
    # A full scan or encode can run far longer than the dashboard's "worker looks dead" window
    # (120s, see web.py's overview()) - the heartbeat has to keep refreshing on its own schedule,
    # independent of whatever the main loop is busy doing, or a perfectly healthy worker shows as
    # down in the dashboard for the whole scan/encode (this is exactly what happened in prod).
    import threading
    import time
    from mediactl import db, worker
    db.set_state("worker", {"heartbeat": 0, "blocked": "paused from dashboard"})

    worker._stop = False
    threading.Thread(target=worker._heartbeat_loop, daemon=True).start()
    time.sleep(0.2)  # the loop writes immediately on each pass, before its own 15s sleep
    worker._stop = True

    state = db.get_state("worker", {})
    assert state["heartbeat"] > 0
    assert state["blocked"] == "paused from dashboard"


def test_encode_job_waiting_false_with_nothing_queued(env):
    from mediactl import worker
    assert worker._encode_job_waiting() is False


def test_encode_job_waiting_true_once_a_job_is_queued(env):
    from mediactl import db, worker
    db.ex("INSERT INTO jobs(path, status, priority, created) VALUES(?, 'queued', 0, 0)", ("/x.mkv",))
    assert worker._encode_job_waiting() is True


def test_encode_job_waiting_false_when_encoding_is_blocked(env):
    from mediactl import db, worker
    db.ex("INSERT INTO jobs(path, status, priority, created) VALUES(?, 'queued', 0, 0)", ("/x.mkv",))
    db.set_state("encoding_paused", True)
    assert worker._encode_job_waiting() is False


def _hashcat_settings(during_dedup="pause", during_encode="pause"):
    return {"hashcat_enabled": True, "hashcat_during_dedup": during_dedup,
            "hashcat_during_encode": during_encode}


def test_hashcat_blocked_reason_none_when_nothing_else_is_active(env):
    from mediactl import worker
    assert worker._hashcat_blocked_reason(_hashcat_settings("pause", "pause")) is None


def test_hashcat_blocked_reason_pause_during_dedup(env):
    from mediactl import db, worker
    db.set_state("dedup_scan", {"running": True})
    assert worker._hashcat_blocked_reason(_hashcat_settings(during_dedup="pause")) is not None
    assert worker._hashcat_blocked_reason(_hashcat_settings(during_dedup="low_priority")) is None
    assert worker._hashcat_blocked_reason(_hashcat_settings(during_dedup="always")) is None


def test_hashcat_blocked_reason_pause_during_encode(env):
    from mediactl import db, worker
    db.ex("INSERT INTO jobs(path, status, priority, created) VALUES(?, 'running', 0, 0)", ("/x.mkv",))
    assert worker._hashcat_blocked_reason(_hashcat_settings(during_encode="pause")) is not None
    assert worker._hashcat_blocked_reason(_hashcat_settings(during_encode="low_priority")) is None
    assert worker._hashcat_blocked_reason(_hashcat_settings(during_encode="always")) is None


def test_hashcat_should_nice_during_dedup(env):
    from mediactl import db, worker
    db.set_state("dedup_scan", {"running": True})
    assert worker._hashcat_should_nice(_hashcat_settings(during_dedup="low_priority")) is True
    assert worker._hashcat_should_nice(_hashcat_settings(during_dedup="pause")) is False
    assert worker._hashcat_should_nice(_hashcat_settings(during_dedup="always")) is False


def test_hashcat_should_nice_during_encode(env):
    from mediactl import db, worker
    db.ex("INSERT INTO jobs(path, status, priority, created) VALUES(?, 'running', 0, 0)", ("/x.mkv",))
    assert worker._hashcat_should_nice(_hashcat_settings(during_encode="low_priority")) is True
    assert worker._hashcat_should_nice(_hashcat_settings(during_encode="pause")) is False
    assert worker._hashcat_should_nice(_hashcat_settings(during_encode="always")) is False


def test_hashcat_should_nice_false_when_nothing_else_is_active(env):
    from mediactl import worker
    assert worker._hashcat_should_nice(_hashcat_settings("low_priority", "low_priority")) is False


def test_notify_send_posts_message_as_body_with_title_header(monkeypatch):
    from mediactl import notify
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"], seen["data"], seen["headers"] = req.full_url, req.data, dict(req.header_items())

        class R:
            def read(self):
                return b""
        return R()
    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)

    notify.send("https://ntfy.sh/mytopic", "NyaBox", "hello world")
    assert seen["url"] == "https://ntfy.sh/mytopic"
    assert seen["data"] == b"hello world"
    assert seen["headers"]["Title"] == "NyaBox"


def test_notify_send_is_a_no_op_with_no_url(monkeypatch):
    from mediactl import notify
    called = []
    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda *a, **k: called.append(1))
    notify.send("", "NyaBox", "hello")
    assert called == []


def test_notify_send_swallows_a_failure_but_test_raises(monkeypatch):
    from mediactl import notify

    def raise_err(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(notify.urllib.request, "urlopen", raise_err)

    notify.send("https://example.invalid/x", "NyaBox", "hello")  # doesn't raise
    with pytest.raises(notify.NotifyError):
        notify.test("https://example.invalid/x")


def test_notify_dedup_done_skips_a_yielded_scan(monkeypatch):
    from mediactl import worker
    calls = []
    monkeypatch.setattr(worker.notify, "send", lambda *a: calls.append(a))
    worker._notify_dedup_done({"notify_webhook_url": "https://x"}, {"yielded": True, "visual": 5})
    assert calls == []


def test_notify_dedup_done_sends_a_summary_for_a_completed_scan(monkeypatch):
    from mediactl import worker
    calls = []
    monkeypatch.setattr(worker.notify, "send", lambda *a: calls.append(a))
    stats = {"yielded": False, "folder": 1, "exact": 2, "name": 0, "visual": 3, "stray": 4}
    worker._notify_dedup_done({"notify_webhook_url": "https://x"}, stats)
    assert len(calls) == 1
    url, title, message = calls[0]
    assert url == "https://x" and title == "NyaBox"
    assert "6 duplicate group(s)" in message and "4 misplaced file(s)" in message


def test_check_queue_finished_fires_once_on_the_empty_transition(env, monkeypatch):
    from mediactl import db, worker
    calls = []
    monkeypatch.setattr(worker.notify, "send", lambda *a: calls.append(a))
    settings = {"notify_webhook_url": "https://x"}

    db.ex("INSERT INTO jobs(path, status, priority, created) VALUES(?, 'queued', 0, 0)", ("/a.mkv",))
    assert worker._check_queue_finished(False, settings) is True  # became busy - no notification yet
    assert calls == []

    db.ex("UPDATE jobs SET status='done' WHERE path='/a.mkv'")
    assert worker._check_queue_finished(True, settings) is False  # now empty - fires once
    assert len(calls) == 1

    assert worker._check_queue_finished(False, settings) is False  # already reported - no repeat
    assert len(calls) == 1


def test_jobs_paginates_queued_and_keeps_running_full(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES('/srv/media/running.mkv','running',0,0)")
    for i in range(5):
        web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES(?,?,?,0)",
                  (f"/srv/media/q{i}.mkv", "queued", i))

    body = client.get("/api/jobs?queued_offset=0&queued_limit=2").json()
    assert len(body["running"]) == 1 and body["running"][0]["path"] == "/srv/media/running.mkv"
    assert body["queued_total"] == 5
    assert [j["path"] for j in body["queued"]] == ["/srv/media/q4.mkv", "/srv/media/q3.mkv"]

    page2 = client.get("/api/jobs?queued_offset=2&queued_limit=2").json()
    assert [j["path"] for j in page2["queued"]] == ["/srv/media/q2.mkv", "/srv/media/q1.mkv"]


def test_jobs_groups_queued_by_root(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"library_roots": ["/srv/media", "/mnt/nas"]})
    for i in range(3):
        web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES(?,'queued',0,0)", (f"/srv/media/q{i}.mkv",))
    for i in range(2):
        web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES(?,'queued',5,0)", (f"/mnt/nas/q{i}.mkv",))
    web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES('/srv/other/q.mkv','queued',0,0)")

    body = client.get("/api/jobs").json()
    by_root = {r["root"]: r["count"] for r in body["queued_by_root"]}
    assert by_root == {"/srv/media": 3, "/mnt/nas": 2, None: 1}
    assert body["library_roots"] == ["/srv/media", "/mnt/nas"]
    priorities = {r["root"]: r["priority"] for r in body["queued_by_root"]}
    assert priorities == {"/srv/media": 0, "/mnt/nas": 5, None: 0}


def test_jobs_root_filter_scopes_queued_list(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"library_roots": ["/srv/media", "/mnt/nas"]})
    for i in range(3):
        web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES(?,'queued',0,0)", (f"/srv/media/q{i}.mkv",))
    for i in range(2):
        web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES(?,'queued',0,0)", (f"/mnt/nas/q{i}.mkv",))

    body = client.get("/api/jobs?root=/mnt/nas").json()
    assert body["queued_total"] == 2
    assert {j["path"] for j in body["queued"]} == {"/mnt/nas/q0.mkv", "/mnt/nas/q1.mkv"}


def test_prioritize_root_bumps_only_that_drive(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"library_roots": ["/srv/media", "/mnt/nas"]})
    web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES('/srv/media/a.mkv','queued',5,0)")
    web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES('/mnt/nas/b.mkv','queued',0,0)")
    web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES('/mnt/nas/c.mkv','queued',0,0)")

    r = client.post("/api/jobs/queued/prioritize-root", json={"root": "/mnt/nas"})
    assert r.status_code == 200 and r.json()["prioritized"] == 2
    rows = {row["path"]: row["priority"] for row in web.db.q("SELECT path, priority FROM jobs")}
    assert rows["/mnt/nas/b.mkv"] == rows["/mnt/nas/c.mkv"] == 6
    assert rows["/srv/media/a.mkv"] == 5

    priorities = {r["root"]: r["priority"] for r in client.get("/api/jobs").json()["queued_by_root"]}
    assert priorities == {"/srv/media": 5, "/mnt/nas": 6}


def test_prioritize_root_rejects_unknown_root(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/jobs/queued/prioritize-root", json={"root": "/not/a/real/root"})
    assert r.status_code == 400


def test_cancel_all_queued(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES('/srv/media/running.mkv','running',0,0)")
    for i in range(3):
        web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES(?,'queued',0,0)", (f"/srv/media/q{i}.mkv",))

    r = client.delete("/api/jobs/queued")
    assert r.status_code == 200 and r.json()["canceled"] == 3
    assert {row["status"] for row in web.db.q("SELECT status FROM jobs")} == {"running", "canceled"}


def test_dismiss_job_removes_a_failed_row(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    jid = web.db.ex("INSERT INTO jobs(path,status,priority,created,finished,message) VALUES"
                     "('/srv/media/a.mkv','failed',0,0,0,'smb error')")

    r = client.delete(f"/api/jobs/{jid}")
    assert r.status_code == 200
    assert web.db.q("SELECT * FROM jobs") == []


def test_dismiss_job_refuses_a_done_row(web_client):
    """'done' is load-bearing for the Overview page's Storage savings total (see
    test_overview_includes_savings_stats) - a single stale job is dismissed this way, never a
    real one, which still needs the blunter "clear all" button if that's really what's wanted."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    jid = web.db.ex("INSERT INTO jobs(path,status,size_before,size_after,created,finished) "
                     "VALUES('/srv/media/a.mkv','done',1000,400,0,0)")

    r = client.delete(f"/api/jobs/{jid}")
    assert r.status_code == 409
    assert web.db.q1("SELECT * FROM jobs WHERE id=?", (jid,)) is not None


def test_dismiss_job_404_for_unknown_id(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.delete("/api/jobs/9999").status_code == 404


# ------------------------------------------------------------------ hashcat API
def test_hashcat_devices_and_algorithms_are_well_formed(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.get("/api/hashcat/devices")
    assert r.status_code == 200
    body = r.json()
    assert "devices" in body and "has_gpu" in body

    r = client.get("/api/hashcat/algorithms")
    assert r.status_code == 200
    algos = r.json()["algorithms"]
    assert {"mode": 0, "name": "MD5"} in algos


def test_hashcat_wordlists_lists_files_under_the_configured_dirs(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    wdir = tmp_path / "wordlists"; wdir.mkdir()
    rdir = tmp_path / "rules"; rdir.mkdir()
    (wdir / "rockyou.txt").write_text("a\n")
    (wdir / ".hidden").write_text("x\n")
    (rdir / "best64.rule").write_text(":\n")
    web.db.set_settings({"hashcat_wordlists_dir": str(wdir), "hashcat_rules_dir": str(rdir)})

    r = client.get("/api/hashcat/wordlists")
    assert r.status_code == 200
    assert r.json() == {"wordlists": ["rockyou.txt"], "rules": ["best64.rule"]}


def test_create_hashcat_job_rejects_unknown_attack_mode(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/hashcat/jobs", json={"hash_mode": 0, "attack_mode": 9, "hashes": "abc"})
    assert r.status_code == 400


def test_create_hashcat_job_rejects_empty_hashes(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/hashcat/jobs", json={"hash_mode": 0, "attack_mode": 0,
                                                "hashes": "  \n  ", "wordlist": "/w/a.txt"})
    assert r.status_code == 400


def test_create_hashcat_job_requires_mask_for_brute_force(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/hashcat/jobs", json={"hash_mode": 0, "attack_mode": 3, "hashes": "abc"})
    assert r.status_code == 400


def test_create_hashcat_job_requires_wordlist_for_straight_mode(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/hashcat/jobs", json={"hash_mode": 0, "attack_mode": 0, "hashes": "abc"})
    assert r.status_code == 400


def test_create_hashcat_job_requires_second_wordlist_for_combinator(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/hashcat/jobs", json={"hash_mode": 0, "attack_mode": 1, "hashes": "abc",
                                                "wordlist": "/w/a.txt"})
    assert r.status_code == 400


def test_hashcat_job_create_list_get_cancel_delete_round_trip(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})

    r = client.post("/api/hashcat/jobs", json={
        "name": "test job", "hash_mode": 0, "attack_mode": 0,
        "hashes": "aaa\nbbb\n\n", "wordlist": "/w/rockyou.txt"})
    assert r.status_code == 200
    jid = r.json()["id"]
    row = web.db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,))
    assert row["status"] == "queued" and row["total_hashes"] == 2 and row["hashes"] == "aaa\nbbb"

    listed = client.get("/api/hashcat/jobs").json()
    assert any(j["id"] == jid for j in listed["queued"])

    got = client.get(f"/api/hashcat/jobs/{jid}").json()
    assert got["job"]["id"] == jid and got["results"] == []

    assert client.post(f"/api/hashcat/jobs/{jid}/cancel").status_code == 200
    assert web.db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "canceled"

    assert client.delete(f"/api/hashcat/jobs/{jid}").status_code == 200
    assert web.db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,)) is None


def test_cancel_running_hashcat_job_marks_it_canceling_not_canceled(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    jid = web.db.ex("INSERT INTO hashcat_jobs(name, hash_mode, hashes, status) "
                     "VALUES('t', 0, 'x', 'running')")
    assert client.post(f"/api/hashcat/jobs/{jid}/cancel").status_code == 200
    assert web.db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "canceling"


def test_delete_running_hashcat_job_is_refused(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    jid = web.db.ex("INSERT INTO hashcat_jobs(name, hash_mode, hashes, status) "
                     "VALUES('t', 0, 'x', 'running')")
    r = client.delete(f"/api/hashcat/jobs/{jid}")
    assert r.status_code == 409
    assert web.db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,)) is not None


def test_hashcat_job_404_for_unknown_id(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.get("/api/hashcat/jobs/9999").status_code == 404
    assert client.post("/api/hashcat/jobs/9999/cancel").status_code == 404
    assert client.delete("/api/hashcat/jobs/9999").status_code == 404


def test_overview_includes_hashcat_only_when_enabled(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.get("/api/overview").json()["hashcat"] is None

    web.db.set_settings({"hashcat_enabled": True})
    web.db.ex("INSERT INTO hashcat_results(job_id, hash, plaintext, cracked) VALUES(1,'a','b',0)")
    body = client.get("/api/overview").json()["hashcat"]
    assert body["cracked_total"] == 1 and body["queued"] == 0 and body["running"] is None


def test_clear_history_scoped_to_one_status_leaves_the_rest(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.ex("INSERT INTO jobs(path,status,size_before,size_after,created,finished) "
              "VALUES('/srv/media/done.mkv','done',1000,400,0,0)")
    web.db.ex("INSERT INTO jobs(path,status,created,finished,message) "
              "VALUES('/srv/media/f1.mkv','failed',0,0,'smb error')")
    web.db.ex("INSERT INTO jobs(path,status,created,finished,message) "
              "VALUES('/srv/media/f2.mkv','failed',0,0,'smb error')")

    r = client.delete("/api/jobs/history?status=failed")
    assert r.status_code == 200
    rows = web.db.q("SELECT path, status FROM jobs")
    assert {row["status"] for row in rows} == {"done"}  # the 'done' row survives


def test_clear_history_rejects_an_unknown_status(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.delete("/api/jobs/history?status=queued").status_code == 400


def test_overview_includes_savings_stats(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.ex("INSERT INTO jobs(path,status,size_before,size_after,created,finished) VALUES(?,?,?,?,0,0)",
              ("/srv/media/done.mkv", "done", 1000, 400))
    web.db.ex("INSERT INTO files(path,root,size,codec) VALUES(?,?,?,?)",
              ("/srv/media/candidate.mkv", "/srv/media", 2000, "h264"))
    web.db.set_settings({"min_size_mb": 0})

    stats = client.get("/api/overview").json()["stats"]
    assert stats["saved_bytes"] == 600 and stats["saved_count"] == 1
    assert stats["savings_ratio"] == pytest.approx(0.6)
    assert stats["potential_count"] == 1
    assert stats["potential_bytes"] == pytest.approx(2000 * 0.6)


def test_library_includes_savings_ratio(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    # no completed jobs yet - falls back to the default guess
    assert client.get("/api/library").json()["savings_ratio"] == pytest.approx(0.5)


def test_trash_delete_batch(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    f1, f2 = tmp_path / "a.mkv", tmp_path / "b.mkv"
    f1.write_text("x"); f2.write_text("y")
    id1 = web.db.ex("INSERT INTO trash(original_path,trash_path,size,created) VALUES(?,?,1,0)", (f"{f1}.orig", str(f1)))
    id2 = web.db.ex("INSERT INTO trash(original_path,trash_path,size,created) VALUES(?,?,1,0)", (f"{f2}.orig", str(f2)))

    r = client.post("/api/trash/delete-batch", json={"ids": [id1, id2]})
    assert r.status_code == 200
    body = r.json()
    assert body["deleted"] == 2 and body["failed"] == []
    assert not f1.exists() and not f2.exists()
    assert web.db.q("SELECT * FROM trash") == []


def test_trash_restore_batch_reports_successes_and_failures(web_client, monkeypatch):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})

    def fake_restore(tid):
        if tid == 2:
            raise web.EncodeError("boom")
        return f"/srv/media/restored{tid}.mkv"
    monkeypatch.setattr(web, "restore_from_trash", fake_restore)

    r = client.post("/api/trash/restore-batch", json={"ids": [1, 2, 3]})
    body = r.json()
    assert body["restored"] == ["/srv/media/restored1.mkv", "/srv/media/restored3.mkv"]
    assert body["failed"] == [{"id": 2, "error": "boom"}]


def test_find_exact_duplicates_flags_byte_identical_files(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"same content" * 100)
    (env / "sub").mkdir()
    b = env / "sub" / "b.mkv"; b.write_bytes(b"same content" * 100)
    c = env / "c.mkv"; c.write_bytes(b"different content entirely, not a match")
    for p in (a, b, c):
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(env), p.stat().st_size))

    assert dedup.find_exact_duplicates() == 1
    groups = db.q("SELECT * FROM dup_groups")
    assert len(groups) == 1 and groups[0]["kind"] == "exact"
    members = {r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (groups[0]["id"],))}
    assert members == {str(a), str(b)}
    hashes = {r["path"]: r["content_hash"] for r in db.q("SELECT path, content_hash FROM files")}
    assert hashes[str(a)] == hashes[str(b)] and hashes[str(a)]
    assert hashes[str(c)] is None  # never collided on size, so never hashed


def test_find_exact_duplicates_ignores_busy_files(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 1000)
    b = env / "b.mkv"; b.write_bytes(b"x" * 1000)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(env), 1000))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(env), 1000))
    db.ex("INSERT INTO jobs(path, status, priority, created) VALUES(?, 'queued', 0, 0)", (str(a),))

    assert dedup.find_exact_duplicates() == 0


def test_find_folder_duplicates_matches_same_name_and_file_count(env):
    from mediactl import db, dedup
    (env / "backup").mkdir()
    show, backup = env / "Show A", env / "backup" / "Show A"
    show.mkdir(); backup.mkdir()
    for i in (1, 2, 3):
        a = show / f"ep{i:02d}.mkv"; a.write_bytes(b"a")
        b = backup / f"ep{i:02d}.mkv"; b.write_bytes(b"b")  # different bytes - not an exact match
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(a), str(env)))
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(b), str(env)))

    # One group per episode, not one group for the whole folder - each episode still needs its
    # own independent "which copy's better" choice when resolved.
    assert dedup.find_folder_duplicates() == 3
    groups = db.q("SELECT * FROM dup_groups")
    assert len(groups) == 3 and all(g["kind"] == "folder" for g in groups)
    for i in (1, 2, 3):
        gid = next(g["id"] for g in groups
                   if db.q1("SELECT 1 FROM dup_members WHERE group_id=? AND path LIKE ?",
                            (g["id"], f"%ep{i:02d}.mkv")))
        members = {r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (gid,))}
        assert members == {str(show / f"ep{i:02d}.mkv"), str(backup / f"ep{i:02d}.mkv")}


def test_find_folder_duplicates_requires_same_file_count(env):
    from mediactl import db, dedup
    (env / "backup").mkdir()
    show, backup = env / "Show A", env / "backup" / "Show A"
    show.mkdir(); backup.mkdir()
    for i in (1, 2, 3):
        a = show / f"ep{i:02d}.mkv"; a.write_bytes(b"a")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(a), str(env)))
    b = backup / "ep01.mkv"; b.write_bytes(b"b")  # only one file - an incomplete copy, not a match
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(b), str(env)))

    assert dedup.find_folder_duplicates() == 0


def test_find_folder_duplicates_ignores_unrelated_names(env):
    from mediactl import db, dedup
    show_a, show_b = env / "Show A", env / "Show B"
    show_a.mkdir(); show_b.mkdir()
    for i in (1, 2):
        a = show_a / f"ep{i:02d}.mkv"; a.write_bytes(b"a")
        b = show_b / f"ep{i:02d}.mkv"; b.write_bytes(b"b")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(a), str(env)))
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(b), str(env)))

    assert dedup.find_folder_duplicates() == 0  # same file count, but unrelated names


def test_find_folder_duplicates_ignores_different_seasons_with_a_period_in_the_title(env):
    from mediactl import db, dedup
    # A title that itself contains a period (common in official Western release titles) followed
    # by a season number - os.path.splitext would treat ". 2" as a bogus file extension and strip
    # it, wrongly merging season 2 into season 1's key.
    s1 = env / "Komi-san wa, Komyushou Desu"
    s2 = env / "Komi-san wa, Komyushou Desu. 2"
    s1.mkdir(); s2.mkdir()
    for i in (1, 2):
        a = s1 / f"ep{i:02d}.mkv"; a.write_bytes(b"a")
        b = s2 / f"ep{i:02d}.mkv"; b.write_bytes(b"b")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(a), str(env)))
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(b), str(env)))

    assert dedup.find_folder_duplicates() == 0  # same episode count, but different seasons


def test_find_folder_duplicates_ignores_different_translator_variants(env):
    from mediactl import db, dedup
    # Same show, two different translation groups kept side by side on purpose - the bracketed
    # suffix is a meaningful distinction here, not release-group noise to strip.
    t1 = env / "Show - (Tlumacz 1)"
    t2 = env / "Show - (Tlumacz 2)"
    t1.mkdir(); t2.mkdir()
    for i in (1, 2):
        a = t1 / f"ep{i:02d}.mkv"; a.write_bytes(b"a")
        b = t2 / f"ep{i:02d}.mkv"; b.write_bytes(b"b")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(a), str(env)))
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(b), str(env)))

    assert dedup.find_folder_duplicates() == 0


def test_find_folder_duplicates_ignores_ancestor_subfolder(env):
    from mediactl import db, dedup
    show = env / "Show A"
    extras = show / "Extras"
    extras.mkdir(parents=True)
    for i in (1, 2):
        a = show / f"ep{i:02d}.mkv"; a.write_bytes(b"a")
        b = extras / f"bonus{i}.mkv"; b.write_bytes(b"b")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(a), str(env)))
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(b), str(env)))

    assert dedup.find_folder_duplicates() == 0  # Extras is a subfolder of Show A, not a copy of it


def test_find_folder_duplicates_merges_three_matching_folders(env):
    from mediactl import db, dedup
    dirs = [env / f"loc{i}" / "Show A" for i in range(3)]
    for d in dirs:
        d.mkdir(parents=True)
        for ep in (1, 2):
            p = d / f"ep{ep:02d}.mkv"; p.write_bytes(b"x")
            db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(env)))

    # One group per episode (each spanning all 3 folders), not one group for everything.
    assert dedup.find_folder_duplicates() == 2
    members = {r["path"] for r in db.q("SELECT path FROM dup_members")}
    assert members == {str(p) for d in dirs for p in d.iterdir()}
    groups = db.q("SELECT * FROM dup_groups")
    assert len(groups) == 2
    for g in groups:
        assert len({r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (g["id"],))}) == 3


def test_find_stray_episodes_detects_a_loose_file_matching_a_home_folder(env):
    from mediactl import db, dedup
    home = env / "Show A"; home.mkdir()
    staging = env / "To Watch"; staging.mkdir()
    for ep in (1, 2, 3):
        p = home / f"Show A - {ep:02d}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(env)))
    stray = staging / "Show A - 04.mkv"; stray.write_bytes(b"x")
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(stray), str(env)))

    assert dedup.find_stray_episodes() == 1
    row = db.q1("SELECT * FROM stray_files")
    assert row["path"] == str(stray) and row["home_dir"] == str(home)


def test_find_stray_episodes_requires_a_word_boundary_match(env):
    from mediactl import db, dedup
    home = env / "Yuru"; home.mkdir()
    for ep in (1, 2):
        p = home / f"Yuru - {ep:02d}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(env)))
    other = env / "staging" / "Yurucamp - 01.mkv"
    other.parent.mkdir()
    other.write_bytes(b"x")
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(other), str(env)))

    assert dedup.find_stray_episodes() == 0  # "Yurucamp" is not "Yuru" + a word boundary


def test_find_stray_episodes_ignores_a_second_copy_sitting_together(env):
    from mediactl import db, dedup
    home = env / "Show A"; home.mkdir()
    for ep in (1, 2):
        p = home / f"Show A - {ep:02d}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(env)))
    other_copy = env / "backup"; other_copy.mkdir()
    for ep in (1, 2):
        p = other_copy / f"Show A - {ep:02d}.mkv"; p.write_bytes(b"y")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(env)))

    # two files of the same show sitting together in "backup" - a second copy, not a straggler
    assert dedup.find_stray_episodes() == 0


def test_find_stray_episodes_respects_dismissal(env):
    from mediactl import db, dedup
    home = env / "Show A"; home.mkdir()
    for ep in (1, 2):
        p = home / f"Show A - {ep:02d}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(env)))
    stray = env / "staging" / "Show A - 03.mkv"
    stray.parent.mkdir()
    stray.write_bytes(b"x")
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(stray), str(env)))
    db.ex("INSERT INTO stray_ignored(key, created) VALUES(?, 0)", (str(stray),))

    assert dedup.find_stray_episodes() == 0


def test_find_stray_episodes_prefers_the_more_established_home(env):
    from mediactl import db, dedup
    # Two folders sharing the show's name (the signal homes are keyed on - see
    # _normalize_folder_name) under different parents, same as a genuine folder-duplicate pair.
    small = env / "copy1" / "Show A"; small.mkdir(parents=True)
    big = env / "copy2" / "Show A"; big.mkdir(parents=True)
    for ep in (1, 2):
        p = small / f"Show A - {ep:02d}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(env)))
    for ep in (1, 2, 3, 4):
        p = big / f"Show A - {ep:02d}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(env)))
    stray = env / "staging" / "Show A - 05.mkv"
    stray.parent.mkdir()
    stray.write_bytes(b"x")
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(stray), str(env)))

    assert dedup.find_stray_episodes() == 1
    assert db.q1("SELECT home_dir FROM stray_files")["home_dir"] == str(big)


def test_find_stray_episodes_ignores_ancestor_subfolder(env):
    from mediactl import db, dedup
    home = env / "Show A"; home.mkdir()
    extras = home / "Extras"; extras.mkdir()
    for ep in (1, 2):
        p = home / f"Show A - {ep:02d}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(env)))
    bonus = extras / "Show A - OVA.mkv"; bonus.write_bytes(b"x")
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(bonus), str(env)))

    assert dedup.find_stray_episodes() == 0  # Extras is a subfolder of its own show, not misplaced


def test_run_dedup_scan_excludes_folder_matches_from_later_passes(env, monkeypatch):
    from mediactl import db, dedup
    calls = []
    monkeypatch.setattr(dedup, "find_exact_duplicates", lambda *a, exclude=None, **k: (calls.append(exclude), 0)[1])
    (env / "backup").mkdir()
    show, backup = env / "Show A", env / "backup" / "Show A"
    show.mkdir(); backup.mkdir()
    a = show / "ep01.mkv"; a.write_bytes(b"a")
    b = backup / "ep01.mkv"; b.write_bytes(b"b")
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(a), str(env)))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(b), str(env)))

    dedup.run_dedup_scan(db.get_settings())
    assert calls == [{str(a), str(b)}]  # the folder match already covered both files


def test_dismissed_duplicate_group_not_resurfaced(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 1000)
    b = env / "b.mkv"; b.write_bytes(b"x" * 1000)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(env), 1000))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(env), 1000))
    db.ex("INSERT INTO dup_ignored(key, created) VALUES(?, 0)", (dedup.group_signature([str(a), str(b)]),))

    assert dedup.find_exact_duplicates() == 0


def test_run_dedup_scan_disabled_at_zero_interval(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 1000)
    b = env / "b.mkv"; b.write_bytes(b"x" * 1000)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(env), 1000))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(env), 1000))
    settings = db.set_settings({"dedup_scan_interval_hours": 0})

    stats = dedup.run_dedup_scan(settings)
    assert "exact" not in stats and "name" not in stats and "folder" not in stats
    assert db.q("SELECT * FROM dup_groups") == []
    assert db.get_state("last_dedup_scan") == stats["finished"]


def test_run_dedup_scan_runs_all_five_passes_when_enabled(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 1000)
    b = env / "b.mkv"; b.write_bytes(b"x" * 1000)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(env), 1000))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(env), 1000))

    stats = dedup.run_dedup_scan(db.get_settings())
    assert stats["folder"] == 0  # both files are in the same directory - nothing for it to compare
    assert stats["stray"] == 0  # no other folder for either of these to be misplaced relative to
    assert stats["exact"] == 1 and stats["name"] == 0  # byte-identical already covers this pair
    assert stats["visual"] == 0  # no duration on these rows, so nothing for it to even cluster


def test_run_dedup_scan_force_ignores_zero_interval(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 1000)
    b = env / "b.mkv"; b.write_bytes(b"x" * 1000)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(env), 1000))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(env), 1000))
    settings = db.set_settings({"dedup_scan_interval_hours": 0})

    stats = dedup.run_dedup_scan(settings, force=True)
    assert stats["exact"] == 1
    assert db.get_state("dedup_scan")["running"] is False


def test_run_dedup_scan_tracks_progress_state(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 1000)
    b = env / "b.mkv"; b.write_bytes(b"x" * 1000)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(env), 1000))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(env), 1000))

    dedup.run_dedup_scan(db.get_settings())
    final = db.get_state("dedup_scan")
    assert final["running"] is False and final["exact"] == 1


def test_find_exact_duplicates_reports_progress(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 1000)
    b = env / "b.mkv"; b.write_bytes(b"x" * 1000)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(env), 1000))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(env), 1000))
    calls = []

    dedup.find_exact_duplicates(progress=lambda c, t: calls.append((c, t)))
    assert calls  # at least a final call
    assert calls[-1] == (2, 2)


def test_find_visual_duplicates_configurable_threshold(env, monkeypatch):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"a")
    b = env / "b.mkv"; b.write_bytes(b"b")
    db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,10.0)", (str(a), str(env)))
    db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,10.0)", (str(b), str(env)))

    # fake out frame_similarity to avoid needing real video/ffmpeg - just prove the threshold wires through
    monkeypatch.setattr(dedup, "frame_similarity", lambda *a, **k: 80.0)
    assert dedup.find_visual_duplicates(threshold=95.0) == 0  # 80% < 95% threshold - discarded
    assert dedup.find_visual_duplicates(threshold=70.0) == 1  # 80% >= 70% threshold - grouped


def test_normalize_name_strips_noise_keeps_episode_and_year():
    from mediactl import dedup
    a = dedup.normalize_name("/mnt/nas/Show (2020)/Show.S01E01.1080p.WEB-DL.mkv")
    b = dedup.normalize_name("/srv/media/Show/[SubsPlease] Show - S01E01 (1080p) [DEADBEEF].mkv")
    other_ep = dedup.normalize_name("/srv/media/Show/Show.S01E02.1080p.WEB-DL.mkv")
    assert a == b
    assert a != other_ep  # different episode numbers must not collide


def test_recommend_best_prefers_higher_resolution_then_bitrate():
    from mediactl import dedup
    low = {"path": "/a/low.mkv", "width": 1280, "height": 720, "bitrate": 2_000_000, "fps": 24, "codec": "h264"}
    high = {"path": "/a/high.mkv", "width": 1920, "height": 1080, "bitrate": 8_000_000, "fps": 24, "codec": "h264"}
    assert dedup.recommend_best([low, high]) == "/a/high.mkv"

    same_res_a = {"path": "/a/weak.mkv", "width": 1920, "height": 1080, "bitrate": 2_000_000, "fps": 24, "codec": "h264"}
    same_res_b = {"path": "/a/strong.mkv", "width": 1920, "height": 1080, "bitrate": 8_000_000, "fps": 24, "codec": "h264"}
    assert dedup.recommend_best([same_res_a, same_res_b]) == "/a/strong.mkv"


def test_find_name_duplicates_matches_across_folders_by_duration(env):
    from mediactl import db, dedup
    (env / "Show A").mkdir()
    (env / "Show A 1080p").mkdir()
    a = env / "Show A" / "Show.S01E01.720p.mkv"; a.write_bytes(b"a" * 100)
    b = env / "Show A 1080p" / "Show.S01E01.1080p.mkv"; b.write_bytes(b"b" * 200)
    for p, dur in [(a, 1200.0), (b, 1203.0)]:
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,?,?)", (str(p), str(env), p.stat().st_size, dur))

    assert dedup.find_name_duplicates() == 1
    groups = db.q("SELECT * FROM dup_groups WHERE kind='name'")
    assert len(groups) == 1
    members = {r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (groups[0]["id"],))}
    assert members == {str(a), str(b)}


def test_find_name_duplicates_requires_close_duration(env):
    from mediactl import db, dedup
    (env / "sub").mkdir()
    a = env / "Movie.2020.mkv"; a.write_bytes(b"a")
    b = env / "sub" / "Movie.2020.mkv"; b.write_bytes(b"b")
    # same normalized name, but durations far enough apart to not be the same cut/encode
    db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,?,?)", (str(a), str(env), 1, 1200.0))
    db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,?,?)", (str(b), str(env), 1, 2400.0))

    assert dedup.find_name_duplicates() == 0


def test_find_name_duplicates_skips_signature_already_found_exact(env):
    from mediactl import db, dedup
    a = env / "Show.S01E01.mkv"; a.write_bytes(b"same")
    b = env / "sub" / "Show.S01E01.mkv"
    (env / "sub").mkdir(); b.write_bytes(b"same")
    for p, dur in [(a, 1200.0), (b, 1200.0)]:
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,?,?)", (str(p), str(env), p.stat().st_size, dur))

    assert dedup.find_exact_duplicates() == 1
    assert dedup.find_name_duplicates() == 0  # identical pair already covered - no redundant group


def test_find_name_duplicates_duration_window_does_not_drift(env):
    from mediactl import db, dedup
    # Same name, six copies each 2.5s apart from its neighbour (under the 3s tolerance floor) but
    # 12.5s apart end to end - a chain anchored off the previous member instead of the first would
    # wrongly merge all six into one cluster.
    paths = []
    for i, dur in enumerate([150.0, 152.5, 155.0, 157.5, 160.0, 162.5]):
        p = env / f"sub{i}" / "Show.S01E01.mkv"
        p.parent.mkdir()
        p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,?)", (str(p), str(env), dur))
        paths.append(p)

    assert dedup.find_name_duplicates() == 3  # three 2-file clusters, not one 6-file chain
    sizes = sorted(
        len(db.q("SELECT path FROM dup_members WHERE group_id=?", (g["id"],)))
        for g in db.q("SELECT id FROM dup_groups WHERE kind='name'")
    )
    assert sizes == [2, 2, 2]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_frame_similarity_identifies_same_source_reencoded(tmp_path):
    from mediactl import dedup
    a = tmp_path / "a.mkv"
    _make(a, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264", "-crf", "5"])
    b = tmp_path / "b.mkv"
    _make(b, ["-i", str(a), "-vf", "scale=640:480", "-r", "30", "-c:v", "libx264", "-crf", "30"])

    score = dedup.frame_similarity(str(a), 2.0, str(b), 2.0)
    assert score is not None and score >= dedup.VISUAL_SIMILARITY_THRESHOLD


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_frame_similarity_low_for_different_content(tmp_path):
    from mediactl import dedup
    a = tmp_path / "a.mkv"
    _make(a, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])
    b = tmp_path / "b.mkv"
    _make(b, ["-f", "lavfi", "-i", "smptebars=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])

    score = dedup.frame_similarity(str(a), 2.0, str(b), 2.0)
    assert score is not None and score < dedup.VISUAL_SIMILARITY_THRESHOLD


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_frame_ahash_is_deterministic(tmp_path):
    from mediactl import dedup
    a = tmp_path / "a.mkv"
    _make(a, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])

    assert dedup._frame_ahash(str(a), 1.0) == dedup._frame_ahash(str(a), 1.0)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_frame_ahash_rejects_flat_frames_instead_of_a_degenerate_constant(tmp_path):
    from mediactl import dedup
    # Two different solid colors - every pixel ties its own mean, so without the flatness check
    # both would hash to the exact same degenerate all-1s pattern and falsely "match" each other.
    red = tmp_path / "red.mkv"
    _make(red, ["-f", "lavfi", "-i", "color=c=red:s=64x64:r=24", "-t", "1", "-c:v", "libx264"])
    blue = tmp_path / "blue.mkv"
    _make(blue, ["-f", "lavfi", "-i", "color=c=blue:s=64x64:r=24", "-t", "1", "-c:v", "libx264"])

    assert dedup._frame_ahash(str(red), 0.3) is None
    assert dedup._frame_ahash(str(blue), 0.3) is None


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_file_fingerprint_is_close_for_a_reencode_and_far_for_different_content(tmp_path):
    from mediactl import dedup

    def hamming(a: int, b: int) -> int:
        return bin(a ^ b).count("1")

    src = tmp_path / "src.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264", "-crf", "5"])
    reencode = tmp_path / "reencode.mkv"
    _make(reencode, ["-i", str(src), "-vf", "scale=640:480", "-r", "30", "-c:v", "libx264", "-crf", "30"])
    other = tmp_path / "other.mkv"
    _make(other, ["-f", "lavfi", "-i", "smptebars=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])

    fp_src = dedup.file_fingerprint(str(src), 2.0)
    fp_reencode = dedup.file_fingerprint(str(reencode), 2.0)
    fp_other = dedup.file_fingerprint(str(other), 2.0)
    assert fp_src is not None and fp_reencode is not None and fp_other is not None
    # a genuine re-encode of the same source should be close in Hamming distance, and a visually
    # unrelated file should be far - this is what makes the banding in _fingerprint_candidates work
    assert hamming(fp_src, fp_reencode) < hamming(fp_src, fp_other)


def test_frame_similarity_skips_full_sample_when_quick_points_are_dissimilar(monkeypatch):
    from mediactl import dedup
    calls = []
    monkeypatch.setattr(dedup, "_frame_ssim", lambda *a, **k: (calls.append(1), 0.1)[1])
    score = dedup.frame_similarity("a", 2.0, "b", 2.0)
    assert score == 10.0
    assert len(calls) == len(dedup._QUICK_FRACTIONS)  # never bothered with the expensive extra points


def test_frame_similarity_runs_full_sample_when_quick_points_look_promising(monkeypatch):
    from mediactl import dedup
    calls = []
    monkeypatch.setattr(dedup, "_frame_ssim", lambda *a, **k: (calls.append(1), 0.95)[1])
    score = dedup.frame_similarity("a", 2.0, "b", 2.0)
    assert score == 95.0
    assert len(calls) == len(dedup._QUICK_FRACTIONS) + len(dedup._EXTRA_FRACTIONS)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_find_visual_duplicates_matches_unnamed_reencodes(env):
    from mediactl import db, dedup
    a = env / "video1.mkv"
    _make(a, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264", "-crf", "5"])
    b = env / "video2.mkv"
    _make(b, ["-i", str(a), "-vf", "scale=640:480", "-r", "30", "-c:v", "libx264", "-crf", "30"])
    for p in (a, b):
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,?,2.0)", (str(p), str(env), p.stat().st_size))

    assert dedup.find_name_duplicates() == 0  # names share nothing in common
    assert dedup.find_visual_duplicates() == 1
    groups = db.q("SELECT * FROM dup_groups WHERE kind='visual'")
    assert len(groups) == 1 and groups[0]["confidence"] >= dedup.VISUAL_SIMILARITY_THRESHOLD
    members = {r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (groups[0]["id"],))}
    assert members == {str(a), str(b)}


def test_find_visual_duplicates_runs_comparisons_in_parallel_and_still_groups_correctly(env):
    """Regression test for the ThreadPoolExecutor rewrite of _match_cluster_visually (see
    _parallel_map): two unrelated reencode pairs in the same duration cluster means several real
    ffmpeg SSIM comparisons running at once - this checks the parallel dispatch still lines up each
    score with the right pair (zip(pairs, scores_list)) and finds both groups, not a merged or
    missing one."""
    from mediactl import db, dedup
    a1 = env / "showA_1.mkv"
    _make(a1, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264", "-crf", "5"])
    a2 = env / "showA_2.mkv"
    _make(a2, ["-i", str(a1), "-vf", "scale=640:480", "-r", "30", "-c:v", "libx264", "-crf", "30"])
    b1 = env / "showB_1.mkv"
    _make(b1, ["-f", "lavfi", "-i", "testsrc=size=320x240:rate=24", "-t", "2", "-c:v", "libx264", "-crf", "5"])
    b2 = env / "showB_2.mkv"
    _make(b2, ["-i", str(b1), "-vf", "scale=640:480", "-r", "30", "-c:v", "libx264", "-crf", "30"])
    for p in (a1, a2, b1, b2):
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,?,2.0)", (str(p), str(env), p.stat().st_size))

    assert dedup.find_visual_duplicates() == 2
    groups = db.q("SELECT id FROM dup_groups WHERE kind='visual'")
    member_sets = [{r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (g["id"],))} for g in groups]
    assert {str(a1), str(a2)} in member_sets
    assert {str(b1), str(b2)} in member_sets


def test_find_visual_duplicates_respects_exclude(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"a")
    b = env / "b.mkv"; b.write_bytes(b"b")
    db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,10.0)", (str(a), str(env)))
    db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,10.0)", (str(b), str(env)))

    # both excluded - never even reaches ffmpeg, so this doesn't need a real video or ffmpeg installed
    assert dedup.find_visual_duplicates(exclude={str(a), str(b)}) == 0


def test_find_visual_duplicates_duration_window_does_not_drift(env, monkeypatch):
    from mediactl import db, dedup
    calls = []
    monkeypatch.setattr(dedup, "frame_similarity", lambda *a, **k: (calls.append(1), 0.0)[1])
    # Six unrelated files, each 2.5s apart from its neighbour but 12.5s apart end to end - a chain
    # anchored off the previous member instead of the first would merge all six into one cluster
    # and pairwise-compare all 15 pairs instead of 3.
    for i, dur in enumerate([150.0, 152.5, 155.0, 157.5, 160.0, 162.5]):
        p = env / f"clip{i}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,?)", (str(p), str(env), dur))

    assert dedup.find_visual_duplicates() == 0  # frame_similarity always says "no match" here
    assert len(calls) == 3


def test_find_visual_duplicates_fingerprints_instead_of_skipping_oversized_cluster(env, monkeypatch):
    from mediactl import db, dedup
    sim_calls = []
    fp_calls = []
    monkeypatch.setattr(dedup, "frame_similarity", lambda *a, **k: (sim_calls.append(1), 0.0)[1])
    monkeypatch.setattr(dedup, "file_fingerprint", lambda path, duration: (fp_calls.append(path), None)[1])
    monkeypatch.setattr(dedup, "_MAX_VISUAL_CLUSTER", 5)
    # Ten unrelated files that all happen to share the same duration (a common episode length
    # coincidence) - above the cap, so fingerprinted (one call per file) rather than compared
    # pairwise. None of them produce a usable fingerprint here, so no candidate pairs come out of
    # it and frame_similarity is never reached - but every file still gets a fingerprint attempt.
    for i in range(10):
        p = env / f"clip{i}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,100.0)", (str(p), str(env)))

    assert dedup.find_visual_duplicates() == 0
    assert len(fp_calls) == 10
    assert sim_calls == []


def _fp(*bands: int) -> int:
    """Builds a fingerprint integer from eight explicit 16-bit band values (matching dedup's
    default _HASH_BANDS=8), for tests that need control over which bands two fingerprints share -
    see dedup._fingerprint_candidates."""
    assert len(bands) == 8
    return sum(b << (i * 16) for i, b in enumerate(bands))


def test_fingerprint_candidates_pairs_identical_fingerprints():
    from mediactl import dedup
    a = _fp(1, 2, 3, 4, 5, 6, 7, 8)
    b = _fp(1, 2, 3, 4, 5, 6, 7, 8)
    assert dedup._fingerprint_candidates({0: a, 1: b}) == [(0, 1)]


def test_fingerprint_candidates_pairs_despite_one_differing_band():
    from mediactl import dedup
    a = _fp(1, 2, 3, 4, 5, 6, 7, 8)
    b = _fp(1, 2, 3, 999, 5, 6, 7, 8)  # only band 3 differs - the other 7 still match exactly
    assert dedup._fingerprint_candidates({0: a, 1: b}) == [(0, 1)]


def test_fingerprint_candidates_skips_fully_different_fingerprints():
    from mediactl import dedup
    a = _fp(1, 2, 3, 4, 5, 6, 7, 8)
    b = _fp(11, 12, 13, 14, 15, 16, 17, 18)  # every band differs
    assert dedup._fingerprint_candidates({0: a, 1: b}) == []


def test_find_visual_duplicates_finds_match_in_oversized_cluster_via_fingerprint(env, monkeypatch):
    from mediactl import db, dedup
    sim_calls = []

    def fake_similarity(path_a, dur_a, path_b, dur_b, threshold=90.0):
        sim_calls.append((path_a, path_b))
        return 95.0

    paths = []
    for i in range(10):
        p = env / f"clip{i}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,100.0)", (str(p), str(env)))
        paths.append(str(p))

    # clip0 and clip1 share a fingerprint (same show, re-encoded); everyone else gets a fingerprint
    # that shares no band with any other file's, so only the one true pair becomes a candidate.
    shared = _fp(1, 2, 3, 4, 5, 6, 7, 8)
    fingerprints = {paths[0]: shared, paths[1]: shared}
    for i, p in enumerate(paths[2:], start=2):
        fingerprints[p] = _fp(*(100 + i * 10 + j for j in range(8)))
    monkeypatch.setattr(dedup, "file_fingerprint", lambda path, duration: fingerprints[path])
    monkeypatch.setattr(dedup, "frame_similarity", fake_similarity)
    monkeypatch.setattr(dedup, "_MAX_VISUAL_CLUSTER", 5)

    assert dedup.find_visual_duplicates() == 1
    assert sim_calls == [(paths[0], paths[1])]  # not all 45 pairs - just the one real candidate
    groups = db.q("SELECT * FROM dup_groups WHERE kind='visual'")
    members = {r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (groups[0]["id"],))}
    assert members == {paths[0], paths[1]}


def test_find_visual_duplicates_caches_fingerprint_in_phash_column(env, monkeypatch):
    from mediactl import db, dedup
    calls = []

    def counting_fingerprint(path, duration):
        calls.append(path)
        return _fp(1, 2, 3, 4, 5, 6, 7, 8)

    paths = []
    for i in range(6):
        p = env / f"clip{i}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,100.0)", (str(p), str(env)))
        paths.append(str(p))
    monkeypatch.setattr(dedup, "file_fingerprint", counting_fingerprint)
    monkeypatch.setattr(dedup, "frame_similarity", lambda *a, **k: 0.0)
    monkeypatch.setattr(dedup, "_MAX_VISUAL_CLUSTER", 5)

    dedup.find_visual_duplicates()
    assert len(calls) == 6
    stored = {r["path"]: r["phash"] for r in db.q("SELECT path, phash FROM files")}
    assert all(stored[p] for p in paths)

    db.ex("DELETE FROM dup_members")
    db.ex("DELETE FROM dup_groups")
    calls.clear()
    dedup.find_visual_duplicates()
    assert calls == []  # every fingerprint was already cached in files.phash


def test_find_visual_duplicates_caches_pair_scores_across_runs(env, monkeypatch):
    """Regression test: a scan that gets interrupted partway through a big cluster (should_yield)
    and resumes later - or even a brand new weekly scan, if nothing changed - must not redo ffmpeg
    comparisons it already has an answer for. Without dup_pair_scores, only fully-confirmed GROUPS
    survived a yield/resume, so an in-progress cluster that was mostly done but hadn't yet produced
    a group would lose almost all of that work and restart near zero - see dedup.py's module
    docstring and _match_cluster_visually."""
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"a")
    b = env / "b.mkv"; b.write_bytes(b"b")
    db.ex("INSERT INTO files(path, root, size, mtime, duration) VALUES(?,?,1,100.0,10.0)", (str(a), str(env)))
    db.ex("INSERT INTO files(path, root, size, mtime, duration) VALUES(?,?,1,100.0,10.0)", (str(b), str(env)))

    calls = []
    monkeypatch.setattr(dedup, "frame_similarity", lambda *a, **k: (calls.append(1), 95.0)[1])

    assert dedup.find_visual_duplicates() == 1
    assert len(calls) == 1

    # Simulate a fresh attempt reconsidering the same pair (a resumed scan skips its exclude set the
    # same way; wiping the group here isolates just the pair-score cache for this test).
    db.ex("DELETE FROM dup_members")
    db.ex("DELETE FROM dup_groups")
    assert dedup.find_visual_duplicates() == 1
    assert len(calls) == 1  # still just the one real comparison - the second run hit the cache


def test_find_visual_duplicates_pair_cache_invalidated_by_file_change(env, monkeypatch):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"a")
    b = env / "b.mkv"; b.write_bytes(b"b")
    db.ex("INSERT INTO files(path, root, size, mtime, duration) VALUES(?,?,1,100.0,10.0)", (str(a), str(env)))
    db.ex("INSERT INTO files(path, root, size, mtime, duration) VALUES(?,?,1,100.0,10.0)", (str(b), str(env)))

    calls = []
    monkeypatch.setattr(dedup, "frame_similarity", lambda *a, **k: (calls.append(1), 95.0)[1])
    assert dedup.find_visual_duplicates() == 1
    assert len(calls) == 1

    db.ex("DELETE FROM dup_members")
    db.ex("DELETE FROM dup_groups")
    db.ex("UPDATE files SET mtime=200.0 WHERE path=?", (str(b),))  # b changed since it was scored
    assert dedup.find_visual_duplicates() == 1
    assert len(calls) == 2  # stale cache entry (old mtime) correctly ignored, recompared


def test_find_visual_duplicates_pair_cache_is_specific_to_threshold(env, monkeypatch):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"a")
    b = env / "b.mkv"; b.write_bytes(b"b")
    db.ex("INSERT INTO files(path, root, size, mtime, duration) VALUES(?,?,1,100.0,10.0)", (str(a), str(env)))
    db.ex("INSERT INTO files(path, root, size, mtime, duration) VALUES(?,?,1,100.0,10.0)", (str(b), str(env)))

    calls = []
    monkeypatch.setattr(dedup, "frame_similarity", lambda *a, **k: (calls.append(1), 80.0)[1])

    assert dedup.find_visual_duplicates(threshold=95.0) == 0
    assert len(calls) == 1
    db.ex("DELETE FROM dup_members")
    db.ex("DELETE FROM dup_groups")
    assert dedup.find_visual_duplicates(threshold=70.0) == 1
    assert len(calls) == 2  # different threshold - a score cached under the old one isn't reused


def test_run_dedup_scan_prunes_pair_scores_for_deleted_files(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"a")
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(a), str(env)))
    db.ex("INSERT INTO dup_pair_scores(path_a, path_b, size_a, mtime_a, size_b, mtime_b, threshold, "
          "score, checked) VALUES('/gone/a.mkv', '/gone/b.mkv', 1, 1.0, 1, 1.0, 90.0, 95.0, 0)")
    db.ex("INSERT INTO dup_pair_scores(path_a, path_b, size_a, mtime_a, size_b, mtime_b, threshold, "
          "score, checked) VALUES(?, '/also/gone.mkv', 1, NULL, 1, NULL, 90.0, 10.0, 0)", (str(a),))

    dedup.run_dedup_scan(db.set_settings({"dedup_scan_interval_hours": 1}))

    # Both rows reference at least one path that no longer exists in `files` - pruned on this fresh
    # (non-resuming) scan; a row naming only files that still exist would have been left alone.
    assert db.q("SELECT path_a, path_b FROM dup_pair_scores") == []


# --- Hashcat ---------------------------------------------------------------------------------

def test_hashcat_device_args():
    from mediactl import hashcat
    assert hashcat.device_args("cpu") == ["-D", "1"]
    assert hashcat.device_args("gpu") == ["-D", "2"]
    assert hashcat.device_args("auto") == []


def test_hashcat_parse_status_line_reads_progress_speed_and_devices():
    from mediactl import hashcat
    # Captured from a real `hashcat --status-json` line (v6.2.6).
    line = ('{ "session": "hashcat", "status": 3, "target": "hash.txt", "progress": [3, 10], '
            '"restore_point": 0, "recovered_hashes": [0, 1], "recovered_salts": [0, 1], '
            '"rejected": 0, "devices": [ { "device_id": 1, '
            '"device_name": "cpu-skylake-avx512-Intel(R) Xeon(R) Processor @ 2.10GHz", '
            '"device_type": "CPU", "speed": 4554, "util": -1 } ], '
            '"time_start": 1798676352, "estimated_stop": 1798676353 }')
    parsed = hashcat._parse_status_line(line)
    assert parsed["progress"] == 30.0
    assert parsed["speed"] == "4554 H/s"
    assert parsed["devices"] == [{"name": "cpu-skylake-avx512-Intel(R) Xeon(R) Processor @ 2.10GHz",
                                  "type": "CPU", "speed": 4554, "temp": None, "util": -1}]


def test_hashcat_parse_status_line_ignores_non_json_banner_text():
    from mediactl import hashcat
    assert hashcat._parse_status_line("hashcat (v6.2.6) starting") is None
    assert hashcat._parse_status_line("") is None


def test_hashcat_build_command_straight_mode():
    from mediactl import hashcat
    job = {"hash_mode": 0, "attack_mode": 0, "device_mode": "cpu", "wordlist": "/w/rockyou.txt",
           "username": 0, "extra_args": ""}
    cmd = hashcat.build_command(job, "/scratch/h.txt", "/scratch/hashcat.potfile")
    assert cmd == [hashcat.HASHCAT, "-m", "0", "-a", "0", "-D", "1", "--status", "--status-json",
                   "--status-timer=2", "--potfile-path", "/scratch/hashcat.potfile",
                   "/scratch/h.txt", "/w/rockyou.txt"]


def test_hashcat_build_command_combinator_mode_uses_two_wordlists():
    from mediactl import hashcat
    job = {"hash_mode": 0, "attack_mode": 1, "device_mode": "auto", "wordlist": "/w/a.txt",
           "wordlist2": "/w/b.txt", "username": 0, "extra_args": ""}
    cmd = hashcat.build_command(job, "/scratch/h.txt", "/scratch/pot")
    assert cmd[-2:] == ["/w/a.txt", "/w/b.txt"]


def test_hashcat_build_command_brute_force_mode_uses_mask():
    from mediactl import hashcat
    job = {"hash_mode": 1000, "attack_mode": 3, "device_mode": "gpu", "mask": "?l?l?l?l",
           "username": 0, "extra_args": ""}
    cmd = hashcat.build_command(job, "/scratch/h.txt", "/scratch/pot")
    assert "-D" in cmd and cmd[cmd.index("-D") + 1] == "2"
    assert cmd[-1] == "?l?l?l?l"


def test_hashcat_build_command_hybrid_modes_order_wordlist_and_mask():
    from mediactl import hashcat
    job6 = {"hash_mode": 0, "attack_mode": 6, "device_mode": "auto", "wordlist": "/w/a.txt",
            "mask": "?d?d", "username": 0, "extra_args": ""}
    assert hashcat.build_command(job6, "/s/h.txt", "/s/pot")[-2:] == ["/w/a.txt", "?d?d"]
    job7 = {"hash_mode": 0, "attack_mode": 7, "device_mode": "auto", "wordlist": "/w/a.txt",
            "mask": "?d?d", "username": 0, "extra_args": ""}
    assert hashcat.build_command(job7, "/s/h.txt", "/s/pot")[-2:] == ["?d?d", "/w/a.txt"]


def test_hashcat_build_command_includes_rules_username_and_extra_args():
    from mediactl import hashcat
    job = {"hash_mode": 0, "attack_mode": 0, "device_mode": "auto", "wordlist": "/w/a.txt",
           "rules": "/r/best64.rule", "username": 1, "extra_args": "--force -O"}
    cmd = hashcat.build_command(job, "/s/h.txt", "/s/pot")
    assert "-r" in cmd and cmd[cmd.index("-r") + 1] == "/r/best64.rule"
    assert "--username" in cmd
    assert "--force" in cmd and "-O" in cmd


def test_hashcat_show_results_parses_hash_colon_plain_lines(monkeypatch):
    from mediactl import hashcat

    def fake_run(cmd, **kw):
        class R:
            stdout = "5f4dcc3b5aa765d61d8327deb882cf99:password\n\n"
        return R()
    monkeypatch.setattr(hashcat.subprocess, "run", fake_run)
    job = {"hash_mode": 0, "username": 0}
    pairs = hashcat._show_results(job, "/s/h.txt", "/s/pot")
    assert pairs == [("5f4dcc3b5aa765d61d8327deb882cf99", "password")]


def test_hashcat_show_results_strips_username_field(monkeypatch):
    from mediactl import hashcat

    def fake_run(cmd, **kw):
        class R:
            stdout = "bob:5f4dcc3b5aa765d61d8327deb882cf99:password\n"
        return R()
    monkeypatch.setattr(hashcat.subprocess, "run", fake_run)
    job = {"hash_mode": 0, "username": 1}
    pairs = hashcat._show_results(job, "/s/h.txt", "/s/pot")
    assert pairs == [("5f4dcc3b5aa765d61d8327deb882cf99", "password")]


@pytest.mark.skipif(not HAVE_HASHCAT, reason="hashcat not installed")
def test_hashcat_run_job_cracks_md5_with_a_wordlist(env):
    from mediactl import db, hashcat
    settings = db.get_settings()
    target = __import__("hashlib").md5(b"letmein").hexdigest()
    jid = db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, wordlist, "
                "device_mode, total_hashes) VALUES('t', 0, 0, ?, ?, 'cpu', 1)",
                (target, str(_write_wordlist(env, ["nope", "letmein", "also-nope"]))))
    job = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,))

    hashcat.run_job(job, settings, should_pause=lambda: False, should_nice=lambda: False)

    row = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,))
    assert row["status"] == "done"
    assert row["cracked_count"] == 1
    results = db.q("SELECT hash, plaintext FROM hashcat_results WHERE job_id=?", (jid,))
    assert results == [{"hash": target, "plaintext": "letmein"}]


@pytest.mark.skipif(not HAVE_HASHCAT, reason="hashcat not installed")
def test_hashcat_run_job_reports_exhausted_when_not_cracked(env):
    from mediactl import db, hashcat
    settings = db.get_settings()
    target = __import__("hashlib").md5(b"unguessable-xyz").hexdigest()
    jid = db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, wordlist, "
                "device_mode, total_hashes) VALUES('t', 0, 0, ?, ?, 'cpu', 1)",
                (target, str(_write_wordlist(env, ["nope", "also-nope"]))))
    job = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,))

    hashcat.run_job(job, settings, should_pause=lambda: False, should_nice=lambda: False)

    row = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,))
    assert row["status"] == "done"
    assert row["cracked_count"] == 0
    assert "exhausted" in row["message"]


@pytest.mark.skipif(not HAVE_HASHCAT, reason="hashcat not installed")
def test_hashcat_run_job_can_be_canceled(env):
    from mediactl import db, hashcat
    settings = db.get_settings()
    # A mask big enough that cancellation (checked every ~1s) lands mid-run rather than after.
    jid = db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, mask, "
                "device_mode, total_hashes) VALUES('t', 0, 3, ?, '?l?l?l?l?l?l?l', 'cpu', 1)",
                (__import__("hashlib").md5(b"zzzzzzz").hexdigest(),))
    job = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,))

    def cancel_soon():
        time.sleep(1.5)
        db.ex("UPDATE hashcat_jobs SET status='canceling' WHERE id=?", (jid,))
    threading.Thread(target=cancel_soon, daemon=True).start()
    hashcat.run_job(job, settings, should_pause=lambda: False, should_nice=lambda: False)

    row = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,))
    assert row["status"] == "canceled"


def _write_wordlist(lib_dir, words):
    p = lib_dir.parent / "wordlist.txt"
    p.write_text("\n".join(words) + "\n")
    return p


# --- Remote hashcat workers --------------------------------------------------------------------
def _hashcat_job(mask="?l?l?l", total_hashes=1):
    from mediactl import db
    return db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, mask, "
                 "device_mode, total_hashes, created) VALUES('t', 0, 3, 'deadbeef', ?, 'auto', ?, ?)",
                 (mask, total_hashes, time.time()))


def test_remote_hashcat_plan_slices_covers_keyspace_without_gaps_or_overlap(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "SLICES_PER_JOB", 4)
    jid = _hashcat_job()
    remote_hashcat._plan_slices(jid, 10)
    rows = db.q("SELECT skip, limit_ FROM hashcat_slices WHERE job_id=? ORDER BY skip", (jid,))
    assert rows == [{"skip": 0, "limit_": 3}, {"skip": 3, "limit_": 3},
                     {"skip": 6, "limit_": 3}, {"skip": 9, "limit_": 1}]
    assert all(r["status"] == "pending" for r in db.q("SELECT status FROM hashcat_slices WHERE job_id=?", (jid,)))


def test_remote_hashcat_plan_slices_handles_unknown_keyspace_as_one_slice(env):
    from mediactl import db, remote_hashcat
    jid = _hashcat_job()
    remote_hashcat._plan_slices(jid, 0)
    rows = db.q("SELECT skip, limit_ FROM hashcat_slices WHERE job_id=?", (jid,))
    assert rows == [{"skip": 0, "limit_": 0}]


def test_remote_hashcat_claim_next_slice_assigns_worker_and_plans_on_first_claim(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 10)
    monkeypatch.setattr(remote_hashcat, "SLICES_PER_JOB", 2)
    jid = _hashcat_job()

    claim = remote_hashcat.claim_next_slice("pc1")
    assert claim == {"slice_id": claim["slice_id"], "job_id": jid, "name": "t", "hash_mode": 0,
                      "attack_mode": 3, "hashes": "deadbeef", "wordlist": None, "wordlist2": None,
                      "rules": None, "mask": "?l?l?l", "username": 0, "extra_args": "",
                      "skip": 0, "limit": 5, "lease_seconds": remote_hashcat.LEASE_SECONDS}
    row = db.q1("SELECT status, keyspace FROM hashcat_jobs WHERE id=?", (jid,))
    assert row == {"status": "running", "keyspace": 10}
    assert db.q1("SELECT status, worker FROM hashcat_slices WHERE id=?", (claim["slice_id"],)) == \
        {"status": "running", "worker": "pc1"}


def test_remote_hashcat_claim_next_slice_returns_none_once_everything_is_claimed(env, monkeypatch):
    from mediactl import remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    monkeypatch.setattr(remote_hashcat, "SLICES_PER_JOB", 2)
    _hashcat_job()
    assert remote_hashcat.claim_next_slice("pc1") is not None
    assert remote_hashcat.claim_next_slice("pc2") is not None
    assert remote_hashcat.claim_next_slice("pc3") is None


def test_remote_hashcat_release_expired_leases_resets_slice_to_pending(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    jid = _hashcat_job()
    claim = remote_hashcat.claim_next_slice("pc1")
    db.ex("UPDATE hashcat_slices SET lease_expires=? WHERE id=?", (time.time() - 1, claim["slice_id"]))

    remote_hashcat.release_expired_leases()

    row = db.q1("SELECT status, worker, lease_expires FROM hashcat_slices WHERE id=?", (claim["slice_id"],))
    assert row == {"status": "pending", "worker": None, "lease_expires": None}
    assert db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "running"


def test_remote_hashcat_heartbeat_rejects_a_worker_that_does_not_own_the_slice(env, monkeypatch):
    from mediactl import remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    _hashcat_job()
    claim = remote_hashcat.claim_next_slice("pc1")
    with pytest.raises(remote_hashcat.RemoteHashcatError):
        remote_hashcat.heartbeat(claim["job_id"], claim["slice_id"], "someone-else")


def test_remote_hashcat_heartbeat_updates_job_progress_speed_and_devices(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    jid = _hashcat_job()
    claim = remote_hashcat.claim_next_slice("pc1")

    remote_hashcat.heartbeat(jid, claim["slice_id"], "pc1", 42.5, "1337 MH/s", [{"name": "cpu0"}])

    row = db.q1("SELECT progress, speed, devices_json FROM hashcat_jobs WHERE id=?", (jid,))
    assert row["progress"] == 42.5 and row["speed"] == "1337 MH/s"
    assert __import__("json").loads(row["devices_json"]) == [{"name": "cpu0"}]


def test_remote_hashcat_report_cracked_dedupes_against_existing_results(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    jid = _hashcat_job(total_hashes=2)

    cracked = remote_hashcat.report_cracked(jid, "pc1", [("hash1", "plain1")])
    assert cracked == 1
    cracked = remote_hashcat.report_cracked(jid, "pc2", [("hash1", "plain1"), ("hash2", "plain2")])
    assert cracked == 2  # hash1 wasn't re-inserted, hash2 is new

    rows = db.q("SELECT hash, plaintext FROM hashcat_results WHERE job_id=? ORDER BY hash", (jid,))
    assert rows == [{"hash": "hash1", "plaintext": "plain1"}, {"hash": "hash2", "plaintext": "plain2"}]
    assert db.q1("SELECT cracked_count FROM hashcat_jobs WHERE id=?", (jid,))["cracked_count"] == 2


def test_remote_hashcat_slice_done_settles_job_once_every_slice_is_done(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    monkeypatch.setattr(remote_hashcat, "SLICES_PER_JOB", 2)
    jid = _hashcat_job(total_hashes=1)
    c1 = remote_hashcat.claim_next_slice("pc1")
    c2 = remote_hashcat.claim_next_slice("pc2")

    remote_hashcat.slice_done(jid, c1["slice_id"], "pc1")
    assert db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "running"  # one left

    remote_hashcat.slice_done(jid, c2["slice_id"], "pc2")
    row = db.q1("SELECT status, message FROM hashcat_jobs WHERE id=?", (jid,))
    assert row["status"] == "done" and "exhausted" in row["message"]


def test_remote_hashcat_slice_failed_puts_the_range_back_up_for_reclaim(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    monkeypatch.setattr(remote_hashcat, "SLICES_PER_JOB", 1)
    _hashcat_job()
    c1 = remote_hashcat.claim_next_slice("pc1")

    remote_hashcat.slice_failed(c1["job_id"], c1["slice_id"], "pc1", "boom")

    assert db.q1("SELECT status FROM hashcat_slices WHERE id=?", (c1["slice_id"],))["status"] == "pending"
    c2 = remote_hashcat.claim_next_slice("pc2")
    assert c2["slice_id"] == c1["slice_id"] and c2["skip"] == c1["skip"] and c2["limit"] == c1["limit"]


def test_remote_hashcat_release_slice_puts_the_range_back_up_for_reclaim(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    monkeypatch.setattr(remote_hashcat, "SLICES_PER_JOB", 1)
    _hashcat_job()
    c1 = remote_hashcat.claim_next_slice("pc1")

    remote_hashcat.release_slice(c1["job_id"], c1["slice_id"], "pc1")

    row = db.q1("SELECT status, worker FROM hashcat_slices WHERE id=?", (c1["slice_id"],))
    assert row == {"status": "pending", "worker": None}


def test_remote_hashcat_cancel_job_settles_right_away_when_nothing_is_running(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    monkeypatch.setattr(remote_hashcat, "SLICES_PER_JOB", 1)
    jid = _hashcat_job()
    remote_hashcat.claim_next_slice("pc1")  # plans the one slice, still 'pending' after this
    db.ex("UPDATE hashcat_slices SET status='pending', worker=NULL, lease_expires=NULL WHERE job_id=?", (jid,))
    db.ex("UPDATE hashcat_jobs SET status='canceling' WHERE id=?", (jid,))

    remote_hashcat.cancel_job(jid)

    assert db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "canceled"


def test_remote_hashcat_cancel_job_waits_for_a_still_running_slice(env, monkeypatch):
    from mediactl import db, remote_hashcat
    monkeypatch.setattr(remote_hashcat, "_keyspace", lambda job: 4)
    monkeypatch.setattr(remote_hashcat, "SLICES_PER_JOB", 1)
    jid = _hashcat_job()
    claim = remote_hashcat.claim_next_slice("pc1")  # stays 'running'
    db.ex("UPDATE hashcat_jobs SET status='canceling' WHERE id=?", (jid,))

    remote_hashcat.cancel_job(jid)
    assert db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "canceling"

    remote_hashcat.release_slice(jid, claim["slice_id"], "pc1")  # worker notices and stops
    assert db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "canceled"


def test_remote_hashcat_settle_leaves_a_non_distributed_job_alone(env):
    """A plain single-machine hashcat_jobs row (no hashcat_slices rows at all) is owned entirely
    by hashcat.run_job - _settle_job_if_finished must never touch it, or a local cancel would be
    "consumed" here before run_job's own 1s poll ever sees 'canceling'."""
    from mediactl import db, remote_hashcat
    jid = _hashcat_job()
    db.ex("UPDATE hashcat_jobs SET status='canceling' WHERE id=?", (jid,))

    remote_hashcat._settle_job_if_finished(jid)

    assert db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "canceling"


def test_remote_hashcat_api_needs_the_right_password_and_both_features_on(web_client):
    client, web, *_ = web_client
    r = client.get("/api/remote/hashcat/next-slice")
    assert r.status_code == 401  # no credentials at all

    import base64
    def basic(user, pw):
        return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}

    r = client.get("/api/remote/hashcat/next-slice", headers=basic("pc1", "wrong"))
    assert r.status_code == 401

    r = client.get("/api/remote/hashcat/next-slice", headers=basic("pc1", "changeme"))
    assert r.status_code == 403  # both hashcat_enabled and hashcat_remote_workers_enabled default off

    web.db.set_settings({"hashcat_enabled": True})
    r = client.get("/api/remote/hashcat/next-slice", headers=basic("pc1", "changeme"))
    assert r.status_code == 403  # hashcat_remote_workers_enabled still off

    web.db.set_settings({"hashcat_remote_workers_enabled": True})
    r = client.get("/api/remote/hashcat/next-slice", headers=basic("pc1", "changeme"))
    assert r.status_code == 200 and r.json() == {"slice": None}  # nothing queued yet


def _hashcat_remote_auth(user="pc1", pw="changeme"):
    import base64
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def test_remote_hashcat_next_slice_over_http_claims_a_queued_job(web_client):
    client, web, *_ = web_client
    web.db.set_settings({"hashcat_enabled": True, "hashcat_remote_workers_enabled": True})
    web.db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, mask, device_mode, "
              "total_hashes, created) VALUES('t', 0, 3, 'deadbeef', '?l?l', 'auto', 1, ?)", (time.time(),))

    r = client.get("/api/remote/hashcat/next-slice", headers=_hashcat_remote_auth())
    assert r.status_code == 200
    sl = r.json()["slice"]
    assert sl["mask"] == "?l?l" and sl["hashes"] == "deadbeef" and sl["skip"] == 0


def test_remote_hashcat_wordlist_download_over_http(web_client, tmp_path):
    client, web, *_ = web_client
    wdir = tmp_path / "wordlists"; wdir.mkdir()
    (wdir / "common.txt").write_bytes(b"letmein\npassword\n")
    web.db.set_settings({"hashcat_enabled": True, "hashcat_remote_workers_enabled": True,
                         "hashcat_wordlists_dir": str(wdir)})
    headers = _hashcat_remote_auth()

    r = client.get("/api/remote/hashcat/wordlist-info", params={"kind": "wordlist", "name": "common.txt"},
                   headers=headers)
    assert r.status_code == 200 and r.json()["size"] == len(b"letmein\npassword\n")

    r = client.get("/api/remote/hashcat/wordlist", params={"kind": "wordlist", "name": "common.txt"},
                   headers=headers)
    assert r.status_code == 200 and r.content == b"letmein\npassword\n"

    r = client.get("/api/remote/hashcat/wordlist", params={"kind": "wordlist", "name": "missing.txt"},
                   headers=headers)
    assert r.status_code == 404

    r = client.get("/api/remote/hashcat/wordlist", params={"kind": "wordlist", "name": "../etc/passwd"},
                   headers=headers)
    assert r.status_code == 400


def test_remote_hashcat_heartbeat_cracked_and_slice_done_round_trip_over_http(web_client):
    client, web, *_ = web_client
    web.db.set_settings({"hashcat_enabled": True, "hashcat_remote_workers_enabled": True})
    web.db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, mask, device_mode, "
              "total_hashes, created) VALUES('t', 0, 3, 'deadbeef', '?l', 'auto', 1, ?)", (time.time(),))
    headers = _hashcat_remote_auth()
    sl = client.get("/api/remote/hashcat/next-slice", headers=headers).json()["slice"]
    jid, slice_id = sl["job_id"], sl["slice_id"]

    r = client.post(f"/api/remote/hashcat/{jid}/heartbeat", params={"slice_id": slice_id},
                    json={"progress": 10.0, "speed": "5 MH/s", "devices": []}, headers=headers)
    assert r.status_code == 200

    r = client.post(f"/api/remote/hashcat/{jid}/cracked", json={"pairs": [["deadbeef", "letmein"]]},
                    headers=headers)
    assert r.status_code == 200 and r.json()["cracked_count"] == 1

    r = client.post(f"/api/remote/hashcat/{jid}/slice-done", params={"slice_id": slice_id}, headers=headers)
    assert r.status_code == 200
    assert web.db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "done"


def test_remote_hashcat_slice_failed_and_release_over_http(web_client):
    client, web, *_ = web_client
    web.db.set_settings({"hashcat_enabled": True, "hashcat_remote_workers_enabled": True})
    web.db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, mask, device_mode, "
              "total_hashes, created) VALUES('t', 0, 3, 'deadbeef', '?l', 'auto', 1, ?)", (time.time(),))
    headers = _hashcat_remote_auth()
    sl = client.get("/api/remote/hashcat/next-slice", headers=headers).json()["slice"]
    jid, slice_id = sl["job_id"], sl["slice_id"]

    r = client.post(f"/api/remote/hashcat/{jid}/slice-failed", params={"slice_id": slice_id},
                    json={"message": "boom"}, headers=headers)
    assert r.status_code == 200
    assert web.db.q1("SELECT status FROM hashcat_slices WHERE id=?", (slice_id,))["status"] == "pending"

    sl2 = client.get("/api/remote/hashcat/next-slice", headers=headers).json()["slice"]
    r = client.post(f"/api/remote/hashcat/{jid}/slice-release", params={"slice_id": sl2["slice_id"]},
                    headers=headers)
    assert r.status_code == 200
    assert web.db.q1("SELECT status FROM hashcat_slices WHERE id=?", (sl2["slice_id"],))["status"] == "pending"


def test_cancel_hashcat_job_with_slices_settles_immediately_when_nothing_is_running(web_client):
    """A distributed job with every slice still 'pending' (nothing actively claimed) must still
    reach 'canceled' right away - nothing else would ever settle it otherwise."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"hashcat_enabled": True, "hashcat_remote_workers_enabled": True})
    web.db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, mask, device_mode, "
              "total_hashes, created) VALUES('t', 0, 3, 'deadbeef', '?l', 'auto', 1, ?)", (time.time(),))
    headers = _hashcat_remote_auth()
    sl = client.get("/api/remote/hashcat/next-slice", headers=headers).json()["slice"]
    jid, slice_id = sl["job_id"], sl["slice_id"]
    web.db.ex("UPDATE hashcat_slices SET status='pending', worker=NULL, lease_expires=NULL WHERE id=?",
             (slice_id,))

    r = client.post(f"/api/hashcat/jobs/{jid}/cancel")
    assert r.status_code == 200
    assert web.db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))["status"] == "canceled"


def test_delete_hashcat_job_also_cleans_up_its_slices(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"hashcat_enabled": True, "hashcat_remote_workers_enabled": True})
    web.db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, mask, device_mode, "
              "total_hashes, status, created, finished) VALUES('t', 0, 3, 'deadbeef', '?l', 'auto', "
              "1, 'done', ?, ?)", (time.time(), time.time()))
    jid = web.db.q1("SELECT id FROM hashcat_jobs")["id"]
    web.db.ex("INSERT INTO hashcat_slices(job_id, skip, limit_, status, created) "
             "VALUES(?,0,0,'done',?)", (jid, time.time()))

    r = client.delete(f"/api/hashcat/jobs/{jid}")
    assert r.status_code == 200
    assert web.db.q("SELECT * FROM hashcat_slices WHERE job_id=?", (jid,)) == []


@pytest.mark.skipif(not HAVE_HASHCAT, reason="hashcat not installed")
def test_hashcat_run_slice_cracks_md5_and_reports_via_callback(env):
    from mediactl import db, hashcat
    settings = db.get_settings()
    target = __import__("hashlib").md5(b"letmein").hexdigest()
    jid = db.ex("INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, wordlist, "
                "device_mode, total_hashes) VALUES('t', 0, 0, ?, ?, 'cpu', 1)",
                (target, str(_write_wordlist(env, ["nope", "letmein", "also-nope"]))))
    job = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,))
    cracked: list[tuple[str, str]] = []

    outcome, message = hashcat.run_slice(
        job, settings, skip=0, limit=0, should_pause=lambda: False, should_nice=lambda: False,
        is_canceled=lambda: False, on_cracked=cracked.extend)

    assert outcome == "done" and message == ""
    assert cracked == [(target, "letmein")]


def test_parallel_workers_defaults_to_auto_and_honors_an_override(env, monkeypatch):
    from mediactl import db, dedup
    monkeypatch.setattr(dedup.os, "cpu_count", lambda: 8)
    assert dedup._parallel_workers() == 7  # auto: cpu_count - 1

    db.set_settings({"dedup_parallel_workers": 2})
    assert dedup._parallel_workers() == 2

    db.set_settings({"dedup_parallel_workers": 0})  # back to auto
    assert dedup._parallel_workers() == 7


def test_find_visual_duplicates_yields_before_fingerprinting_when_asked(env, monkeypatch):
    from mediactl import db, dedup
    calls = []
    monkeypatch.setattr(dedup, "file_fingerprint", lambda path, duration: (calls.append(path), None)[1])
    monkeypatch.setattr(dedup, "_MAX_VISUAL_CLUSTER", 5)
    for i in range(10):
        p = env / f"clip{i}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,100.0)", (str(p), str(env)))

    yield_state = {"yielded": False}
    found = dedup.find_visual_duplicates(should_yield=lambda: True, yield_state=yield_state)
    assert found == 0 and calls == []  # stopped before even starting to fingerprint
    assert yield_state["yielded"] is True


def test_find_visual_duplicates_yield_check_is_throttled(env, monkeypatch):
    from mediactl import db, dedup
    fp_calls = []
    yield_calls = []
    monkeypatch.setattr(dedup, "file_fingerprint", lambda path, duration: (fp_calls.append(path), None)[1])
    monkeypatch.setattr(dedup, "_MAX_VISUAL_CLUSTER", 5)
    monkeypatch.setattr(dedup, "_parallel_workers", lambda: 5)  # deterministic batch size for this test
    for i in range(25):
        p = env / f"clip{i}.mkv"; p.write_bytes(b"x")
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,100.0)", (str(p), str(env)))

    def should_yield():
        yield_calls.append(1)
        return len(yield_calls) > 1  # false on the first check (batch 1), true on the second (batch 2)

    yield_state = {"yielded": False}
    dedup.find_visual_duplicates(should_yield=should_yield, yield_state=yield_state)
    assert yield_state["yielded"] is True
    assert len(fp_calls) == 5  # one batch's worth (files 0..4) - stopped right before the second batch
    assert len(yield_calls) == 2  # not checked on every single file, just once per batch


def test_run_dedup_scan_resume_preserves_visual_groups_but_not_others(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 10)
    b = env / "b.mkv"; b.write_bytes(b"x" * 10)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,10)", (str(a), str(env)))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,10)", (str(b), str(env)))
    stale_folder_gid = db.ex("INSERT INTO dup_groups(kind, created) VALUES('folder', 0)")
    db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (stale_folder_gid, str(a)))
    preserved_gid = db.ex("INSERT INTO dup_groups(kind, confidence, created) VALUES('visual', 95.0, 0)")
    db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (preserved_gid, str(a)))
    db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (preserved_gid, str(b)))
    db.set_state("dedup_scan_yielded", True)
    db.set_state("dedup_scan_resume_since", time.time())

    dedup.run_dedup_scan(db.set_settings({"dedup_scan_interval_hours": 1}))

    groups = db.q("SELECT * FROM dup_groups")
    assert [g["kind"] for g in groups] == ["visual"]  # the stale 'folder' group didn't survive...
    assert groups[0]["id"] == preserved_gid  # ...but the previously-yielded visual one did, untouched


def test_run_dedup_scan_force_ignores_should_yield_and_wipes_everything(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 10)
    b = env / "b.mkv"; b.write_bytes(b"x" * 10)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,10)", (str(a), str(env)))
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,10)", (str(b), str(env)))
    stale_gid = db.ex("INSERT INTO dup_groups(kind, confidence, created) VALUES('visual', 95.0, 0)")
    db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (stale_gid, str(a)))
    db.set_state("dedup_scan_yielded", True)
    db.set_state("dedup_scan_resume_since", time.time())

    settings = db.set_settings({"dedup_scan_interval_hours": 0})
    stats = dedup.run_dedup_scan(settings, force=True, should_yield=lambda: True)

    assert not stats["yielded"]  # should_yield is never even consulted when force=True
    groups = db.q("SELECT * FROM dup_groups")
    assert all(g["id"] != stale_gid for g in groups)  # the old group was wiped, not kept


def test_run_dedup_scan_abandons_a_stale_resume(env):
    from mediactl import db, dedup
    a = env / "a.mkv"; a.write_bytes(b"x" * 10)
    db.ex("INSERT INTO files(path, root, size) VALUES(?,?,10)", (str(a), str(env)))
    stale_gid = db.ex("INSERT INTO dup_groups(kind, confidence, created) VALUES('visual', 95.0, 0)")
    db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (stale_gid, str(a)))
    db.set_state("dedup_scan_yielded", True)
    db.set_state("dedup_scan_resume_since", time.time() - dedup.RESUME_WINDOW_S - 1)

    dedup.run_dedup_scan(db.set_settings({"dedup_scan_interval_hours": 1}))

    assert all(g["id"] != stale_gid for g in db.q("SELECT * FROM dup_groups"))


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_upsert_file_clears_stale_content_hash(env):
    from mediactl import db, scanner
    p = env / "a.mkv"
    _make(p, ["-f", "lavfi", "-i", "testsrc2=size=64x64:rate=24", "-t", "1", "-c:v", "libx264"])
    scanner.upsert_file(str(p), str(env), os.stat(p))
    db.ex("UPDATE files SET content_hash='deadbeef' WHERE path=?", (str(p),))
    _make(p, ["-f", "lavfi", "-i", "testsrc2=size=64x64:rate=24", "-t", "2", "-c:v", "libx264"])
    scanner.upsert_file(str(p), str(env), os.stat(p))
    assert db.q1("SELECT content_hash FROM files WHERE path=?", (str(p),))["content_hash"] is None


def test_duplicates_list_and_resolve(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    a = tmp_path / "a.mkv"; a.write_bytes(b"x" * 1000)
    b = tmp_path / "b.mkv"; b.write_bytes(b"x" * 1000)
    for p in (a, b):
        web.db.ex("INSERT INTO files(path, root, size, width, height, bitrate) VALUES(?,?,?,?,?,?)",
                  (str(p), str(tmp_path), 1000, 1920, 1080, 5_000_000))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(a)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(b)))

    body = client.get("/api/duplicates").json()
    assert len(body["groups"]) == 1
    g = body["groups"][0]
    assert g["kind"] == "exact" and {f["path"] for f in g["files"]} == {str(a), str(b)}
    assert g["recommended_path"] is None  # byte-identical copies have nothing to recommend between

    r = client.post(f"/api/duplicates/{gid}/resolve", json={"keep_path": str(a)})
    assert r.status_code == 200
    job = _wait_for_resolve_jobs(client, [r.json()["job_id"]])[0]
    assert job["status"] == "done"
    assert a.exists() and not b.exists()
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(b),)) is None
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(a),)) is not None
    assert web.db.q("SELECT * FROM dup_groups") == []
    trash = web.db.q1("SELECT * FROM trash")
    assert trash and trash["original_path"] == str(b)  # moved to trash, not just deleted


def test_duplicates_list_recommends_best_quality_for_name_group(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    low = tmp_path / "Show S01E01.mkv"; low.write_bytes(b"x")
    high = tmp_path / "Show S01E01 1080p.mkv"; high.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size, width, height, bitrate, fps, codec) VALUES(?,?,1,640,360,500000,24,'h264')",
              (str(low), str(tmp_path)))
    web.db.ex("INSERT INTO files(path, root, size, width, height, bitrate, fps, codec) VALUES(?,?,1,1920,1080,8000000,24,'h264')",
              (str(high), str(tmp_path)))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('name', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(low)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(high)))

    g = client.get("/api/duplicates").json()["groups"][0]
    assert g["recommended_path"] == str(high)


def test_duplicates_resolve_with_move(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    v1 = tmp_path / "Show S01E01.mkv"; v1.write_bytes(b"old quality")
    v2 = tmp_path / "Show S01E01 1080p.mkv"; v2.write_bytes(b"new quality")
    for p in (v1, v2):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), p.stat().st_size))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('name', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(v1)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(v2)))

    r = client.post(f"/api/duplicates/{gid}/resolve", json={"keep_path": str(v2), "target_path": str(v1)})
    assert r.status_code == 200
    job = _wait_for_resolve_jobs(client, [r.json()["job_id"]])[0]
    assert job["status"] == "done"
    assert v1.read_bytes() == b"new quality" and not v2.exists()
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(v2),)) is None
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(v1),)) is not None


def test_resolve_folder_group_keeps_best_quality_at_target_dir(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    dir_a = tmp_path / "dirA"; dir_a.mkdir()
    dir_b = tmp_path / "dirB"; dir_b.mkdir()
    a1 = dir_a / "ep1.mkv"; a1.write_bytes(b"A-good-ep1")
    b1 = dir_b / "ep1.mkv"; b1.write_bytes(b"B-bad-ep1")
    a2 = dir_a / "ep2.mkv"; a2.write_bytes(b"A-bad-ep2")
    b2 = dir_b / "ep2.mkv"; b2.write_bytes(b"B-good-ep2")

    def ins(p, w, h):
        web.db.ex("INSERT INTO files(path, root, size, width, height, bitrate, fps, codec) VALUES(?,?,?,?,?,?,?,?)",
                  (str(p), str(tmp_path), p.stat().st_size, w, h, 4_000_000, 24, "h264"))
    ins(a1, 1920, 1080); ins(b1, 1280, 720)   # ep1: dirA already has the better copy
    ins(a2, 1280, 720); ins(b2, 1920, 1080)   # ep2: dirB has the better copy

    g1 = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('name', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (g1, str(a1)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (g1, str(b1)))
    g2 = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('name', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (g2, str(a2)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (g2, str(b2)))

    r = client.post("/api/duplicates/folder-group/resolve", json={"group_ids": [g1, g2], "target_dir": str(dir_a)})
    assert r.status_code == 200
    body = r.json()
    assert len(body["queued"]) == 2 and body["failed"] == []
    jobs = _wait_for_resolve_jobs(client, body["queued"])
    assert all(j["status"] == "done" for j in jobs)

    assert a1.read_bytes() == b"A-good-ep1" and not b1.exists()  # already best in dirA - untouched
    assert a2.read_bytes() == b"B-good-ep2" and not b2.exists()  # better copy moved in, same filename
    assert web.db.q("SELECT * FROM dup_groups") == []


def test_resolve_folder_group_fails_gracefully_for_unknown_group(web_client, tmp_path):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/duplicates/folder-group/resolve", json={"group_ids": [9999], "target_dir": str(tmp_path)})
    assert r.status_code == 200
    assert r.json() == {"queued": [], "failed": [{"id": 9999, "error": "group not found"}]}


def test_resolve_folder_group_fails_when_target_dir_not_in_group(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    dir_a = tmp_path / "dirA"; dir_a.mkdir()
    dir_b = tmp_path / "dirB"; dir_b.mkdir()
    a = dir_a / "x.mkv"; a.write_bytes(b"x")
    b = dir_b / "x.mkv"; b.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(tmp_path), 1))
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(a)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(b)))

    r = client.post("/api/duplicates/folder-group/resolve", json={"group_ids": [gid], "target_dir": str(tmp_path / "dirC")})
    assert r.status_code == 200
    body = r.json()
    assert body["queued"] == [] and body["failed"][0]["id"] == gid
    assert a.exists() and b.exists()  # nothing touched on failure


def test_duplicates_resolve_rejects_path_outside_group(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    a = tmp_path / "a.mkv"; a.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(a)))

    r = client.post(f"/api/duplicates/{gid}/resolve", json={"keep_path": "/not/in/group.mkv"})
    assert r.status_code == 400


def test_duplicates_resolve_404_for_unknown_group(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/duplicates/9999/resolve", json={"keep_path": "/x"})
    assert r.status_code == 404


def test_resolve_group_fails_if_a_member_becomes_busy(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    a = tmp_path / "a.mkv"; a.write_bytes(b"x")
    b = tmp_path / "b.mkv"; b.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(tmp_path), 1))
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(a)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(b)))
    # b got queued for encoding sometime after the scan found this group, before resolve ran
    web.db.ex("INSERT INTO jobs(path, status, priority, created) VALUES(?, 'queued', 0, 0)", (str(b),))

    r = client.post(f"/api/duplicates/{gid}/resolve", json={"keep_path": str(a)})
    assert r.status_code == 200  # accepted - the busy check happens once the job actually runs
    job = _wait_for_resolve_jobs(client, [r.json()["job_id"]])[0]
    assert job["status"] == "failed" and "queued or encoding" in job["message"]
    assert a.exists() and b.exists()  # nothing touched
    assert web.db.q("SELECT * FROM dup_groups") != []  # still there to retry once encoding is done


# ------------------------------------------------------------- subtitle handling on resolve

def test_sidecar_subtitles_matches_plain_and_language_tagged(tmp_path):
    from mediactl import subtitles
    v = tmp_path / "Show S01E01.mkv"; v.write_bytes(b"v")
    (tmp_path / "Show S01E01.srt").write_text("a")
    (tmp_path / "Show S01E01.en.srt").write_text("b")
    (tmp_path / "Show S01E01.ass").write_text("c")
    (tmp_path / "Other Show.srt").write_text("unrelated")
    found = {os.path.basename(p) for p in subtitles.sidecar_subtitles(str(v))}
    assert found == {"Show S01E01.srt", "Show S01E01.en.srt", "Show S01E01.ass"}


def test_relocate_subtitles_moves_and_renames(tmp_path):
    from mediactl import subtitles
    old_dir = tmp_path / "old"; old_dir.mkdir()
    new_dir = tmp_path / "new"; new_dir.mkdir()
    old = old_dir / "A.mkv"; old.write_bytes(b"v")
    (old_dir / "A.en.srt").write_text("subtitle text")
    new = new_dir / "B.mkv"; new.write_bytes(b"v2")

    moved = subtitles.relocate_subtitles(str(old), str(new))
    assert moved == 1
    assert not (old_dir / "A.en.srt").exists()
    assert (new_dir / "B.en.srt").read_text() == "subtitle text"


def test_relocate_subtitles_drops_identical_duplicate_at_destination(tmp_path):
    from mediactl import subtitles
    old_dir = tmp_path / "old"; old_dir.mkdir()
    new_dir = tmp_path / "new"; new_dir.mkdir()
    old = old_dir / "A.mkv"; old.write_bytes(b"v")
    (old_dir / "A.srt").write_text("same text")
    new = new_dir / "B.mkv"; new.write_bytes(b"v2")
    (new_dir / "B.srt").write_text("same text")

    moved = subtitles.relocate_subtitles(str(old), str(new))
    assert moved == 0
    assert not (old_dir / "A.srt").exists()  # already accounted for at the destination
    assert (new_dir / "B.srt").read_text() == "same text"
    assert len(list(new_dir.iterdir())) == 2  # no stray extra file


def test_relocate_subtitles_renames_instead_of_losing_a_different_one(tmp_path):
    from mediactl import subtitles
    old_dir = tmp_path / "old"; old_dir.mkdir()
    new_dir = tmp_path / "new"; new_dir.mkdir()
    old = old_dir / "A.mkv"; old.write_bytes(b"v")
    (old_dir / "A.srt").write_text("translation one")
    new = new_dir / "B.mkv"; new.write_bytes(b"v2")
    (new_dir / "B.srt").write_text("translation two")

    moved = subtitles.relocate_subtitles(str(old), str(new))
    assert moved == 1
    assert not (old_dir / "A.srt").exists()  # nothing left stranded next to the trashed video
    assert (new_dir / "B.srt").read_text() == "translation two"
    assert (new_dir / "B.1.srt").read_text() == "translation one"


def _make_mkv_with_subtitle(path, sub_text: str):
    srt = path.with_suffix(".srt")
    srt.write_text(f"1\n00:00:00,000 --> 00:00:01,000\n{sub_text}\n")
    # -t before the FIRST -i, not the second: testsrc2 is an infinite generated source, and a -t
    # placed between the two -i's limits the srt input instead, leaving the video unbounded.
    _make(path, ["-f", "lavfi", "-t", "1", "-i", "testsrc2=size=160x120:rate=24",
                 "-i", str(srt), "-c:v", "libx264", "-c:s", "srt", "-shortest"])
    srt.unlink()


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_merge_missing_subtitles_adds_new_track_once(tmp_path):
    from mediactl import subtitles
    keep = tmp_path / "keep.mkv"
    _make(keep, ["-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24", "-t", "1", "-c:v", "libx264"])
    donor = tmp_path / "donor.mkv"
    _make_mkv_with_subtitle(donor, "hello from donor")

    assert subtitles.probe_subtitle_streams(str(keep)) == []
    added = subtitles.merge_missing_subtitles(str(keep), str(donor))
    assert added == 1
    assert len(subtitles.probe_subtitle_streams(str(keep))) == 1

    # merging the same donor again finds nothing new - already identical, not re-added
    added_again = subtitles.merge_missing_subtitles(str(keep), str(donor))
    assert added_again == 0
    assert len(subtitles.probe_subtitle_streams(str(keep))) == 1


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg/ffprobe")
def test_merge_missing_subtitles_keeps_different_translation(tmp_path):
    from mediactl import subtitles
    keep = tmp_path / "keep.mkv"
    _make_mkv_with_subtitle(keep, "english track")
    donor = tmp_path / "donor.mkv"
    _make_mkv_with_subtitle(donor, "a completely different translation")

    added = subtitles.merge_missing_subtitles(str(keep), str(donor))
    assert added == 1
    assert len(subtitles.probe_subtitle_streams(str(keep))) == 2


def test_merge_missing_subtitles_skips_non_mkv_keep_file(tmp_path):
    from mediactl import subtitles
    keep = tmp_path / "keep.mp4"; keep.write_bytes(b"x")
    donor = tmp_path / "donor.mkv"; donor.write_bytes(b"y")
    assert subtitles.merge_missing_subtitles(str(keep), str(donor)) == 0


def test_merge_missing_subtitles_scales_timeout_with_file_size(tmp_path, monkeypatch):
    """A plain stream copy still means reading the whole keep_path and writing an equally-sized
    file back out - on a slow NAS/external drive that's bounded by disk/network throughput, not
    CPU, so the default timeout must scale with the file's size rather than being a fixed value
    sized for a typical drive."""
    from mediactl import subtitles
    keep = tmp_path / "keep.mkv"; keep.write_bytes(b"x")
    donor = tmp_path / "donor.mkv"; donor.write_bytes(b"y")

    real_getsize = subtitles.os.path.getsize
    monkeypatch.setattr(subtitles.os.path, "getsize",
                         lambda p: 300_000_000 if p == str(keep) else real_getsize(p))
    monkeypatch.setattr(subtitles, "probe_subtitle_streams",
                         lambda path, **k: [{"index": 2, "codec_name": "subrip"}] if path == str(donor) else [])
    monkeypatch.setattr(subtitles, "_extract_subtitle_hash", lambda path, idx, **k: None)
    captured = {}

    class FakeResult:
        returncode = 0
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        with open(cmd[-1], "wb") as f:
            f.write(b"z")
        return FakeResult()

    monkeypatch.setattr(subtitles.subprocess, "run", fake_run)

    subtitles.merge_missing_subtitles(str(keep), str(donor))
    assert captured["timeout"] >= 120 + 300  # a ~300 MB file at the 1 MB/s floor needs well over this


def test_resolve_moves_sidecar_subtitles_to_wherever_the_kept_content_ends_up(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    dir_a = tmp_path / "dirA"; dir_a.mkdir()
    dir_b = tmp_path / "dirB"; dir_b.mkdir()
    a = dir_a / "ep1.mkv"; a.write_bytes(b"A")
    (dir_a / "ep1.srt").write_text("dirA's subtitle")
    b = dir_b / "ep1.mkv"; b.write_bytes(b"B-better")
    (dir_b / "ep1.srt").write_text("dirB's different subtitle")
    for p in (a, b):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), p.stat().st_size))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('name', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(a)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(b)))

    # keep dirB's (better) video content, but placed at dirA's path/filename
    r = client.post(f"/api/duplicates/{gid}/resolve", json={"keep_path": str(b), "target_path": str(a)})
    assert r.status_code == 200
    job = _wait_for_resolve_jobs(client, [r.json()["job_id"]])[0]
    assert job["status"] == "done"
    assert a.read_bytes() == b"B-better"
    assert (dir_a / "ep1.srt").read_text() == "dirA's subtitle"  # already there - untouched
    assert (dir_a / "ep1.1.srt").read_text() == "dirB's different subtitle"  # not lost either
    assert not (dir_b / "ep1.srt").exists()


def test_resolve_returns_immediately_while_the_job_keeps_running(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    a = tmp_path / "a.mkv"; a.write_bytes(b"x")
    b = tmp_path / "b.mkv"; b.write_bytes(b"x")
    for p in (a, b):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(a)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(b)))

    real_resolve = web._resolve_group
    monkeypatch.setattr(web, "_resolve_group", lambda *a, **k: (time.sleep(0.5), real_resolve(*a, **k))[1])

    started = time.time()
    r = client.post(f"/api/duplicates/{gid}/resolve", json={"keep_path": str(a)})
    elapsed = time.time() - started
    assert r.status_code == 200
    assert elapsed < 0.3  # the request didn't wait around for the (slow) actual move

    job_id = r.json()["job_id"]
    assert web.db.q1("SELECT status FROM resolve_jobs WHERE id=?", (job_id,))["status"] in ("queued", "running")
    assert _wait_for_resolve_jobs(client, [job_id])[0]["status"] == "done"
    assert not b.exists()  # the deferred work did actually happen


def test_resolve_jobs_run_one_at_a_time(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    concurrent = []
    lock = threading.Lock()

    def fake_resolve(group_id, keep_path, target_path, **_kwargs):
        with lock:
            concurrent.append(1)
            peak = len(concurrent)
        time.sleep(0.15)
        with lock:
            concurrent.pop()
        assert peak == 1, "a second resolve job started before the first one finished"

    monkeypatch.setattr(web, "_resolve_group", fake_resolve)
    job_ids = [web._enqueue_resolve("group", {"group_id": i, "keep_path": "a", "target_path": "a"})
               for i in range(4)]

    jobs = _wait_for_resolve_jobs(client, job_ids, timeout=5)
    assert all(j["status"] == "done" for j in jobs)


def test_resolve_job_failure_is_visible_in_summary(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    # references a group that doesn't exist - _resolve_group raises, the job should land as 'failed'
    job_id = web._enqueue_resolve("group", {"group_id": 9999, "keep_path": "/x", "target_path": "/x"})

    job = _wait_for_resolve_jobs(client, [job_id])[0]
    assert job["status"] == "failed" and job["message"]

    summary = client.get("/api/duplicates/resolve-jobs").json()
    failure = next(f for f in summary["recent_failures"] if f["id"] == job_id)
    assert failure["path"] == "/x"  # so the dashboard can say which file failed, not just a job id
    assert summary["pending"] == 0


def test_resolve_job_failure_stays_dismissed_across_a_refresh(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    job_id = web._enqueue_resolve("group", {"group_id": 9999, "keep_path": "/x", "target_path": "/x"})
    _wait_for_resolve_jobs(client, [job_id])

    assert any(f["id"] == job_id for f in client.get("/api/duplicates/resolve-jobs").json()["recent_failures"])
    r = client.delete(f"/api/duplicates/resolve-jobs/{job_id}")
    assert r.status_code == 200
    # gone for good - a fresh page load (a new GET, same as this one) never sees it again
    assert not any(f["id"] == job_id for f in client.get("/api/duplicates/resolve-jobs").json()["recent_failures"])
    assert client.get(f"/api/duplicates/resolve-jobs/{job_id}").status_code == 404


def test_dismiss_resolve_job_404_for_unknown_id(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.delete("/api/duplicates/resolve-jobs/9999").status_code == 404


def test_dismiss_all_resolve_failures(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    ids = [web._enqueue_resolve("group", {"group_id": 9000 + i, "keep_path": "/x", "target_path": "/x"})
           for i in range(3)]
    _wait_for_resolve_jobs(client, ids)
    assert len(client.get("/api/duplicates/resolve-jobs").json()["recent_failures"]) == 3

    r = client.delete("/api/duplicates/resolve-jobs")
    assert r.status_code == 200 and r.json()["dismissed"] == 3
    assert client.get("/api/duplicates/resolve-jobs").json()["recent_failures"] == []


def test_resolve_group_resumes_after_an_interrupted_swap(web_client, tmp_path):
    """Simulates a crash right after the keep/target file swap but before the DB was updated to
    match - the exact gap _resolve_group's os.path.exists(keep_path) check is meant to close."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    keep = tmp_path / "keep.mkv"
    target = tmp_path / "target.mkv"
    keep.write_bytes(b"kept content")
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(keep), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('name', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(keep)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(target)))
    # Simulates the state right after an interrupted first attempt: target's original content was
    # already trashed and its files row deleted (so no files row for it here, and it never existed
    # on disk in this test), and keep_path was already renamed to target_path - only the
    # bookkeeping after that (updating keep_path's own files row) didn't run.
    keep.rename(target)

    web._resolve_group(gid, str(keep), str(target))  # must not crash trying to re-move keep_path
    assert target.read_bytes() == b"kept content"
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(keep),)) is None
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(target),)) is not None
    assert web.db.q("SELECT * FROM dup_groups") == []


def test_resolve_group_cancel_mid_run_reverts_already_trashed_members(web_client, tmp_path):
    """A cancel noticed between members must undo everything the job had already done (here: two
    members already trashed) and leave the group itself alone - still there to retry, exactly as
    if the resolve had never been clicked."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    keep = tmp_path / "keep.mkv"; keep.write_bytes(b"keep")
    other1 = tmp_path / "other1.mkv"; other1.write_bytes(b"other1")
    other2 = tmp_path / "other2.mkv"; other2.write_bytes(b"other2")
    for p in (keep, other1, other2):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    for p in (keep, other1, other2):
        web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(p)))

    calls = {"n": 0}

    def cancel_after_one_member():
        calls["n"] += 1
        return calls["n"] > 2  # top-level checkpoint, then one member processed, then cancel

    with pytest.raises(web.ResolveCanceled) as exc:
        web._resolve_group(gid, str(keep), str(keep), cancel_check=cancel_after_one_member)
    assert exc.value.unrecoverable == []  # keep_originals_days>0 by default - everything trashed is recoverable

    assert other1.exists() and other1.read_bytes() == b"other1"
    assert other2.exists() and other2.read_bytes() == b"other2"
    assert keep.exists() and keep.read_bytes() == b"keep"
    assert web.db.q("SELECT * FROM trash") == []  # nothing left behind in the trash
    assert web.db.q1("SELECT * FROM dup_groups WHERE id=?", (gid,)) is not None
    assert len(web.db.q("SELECT * FROM dup_members WHERE group_id=?", (gid,))) == 3
    for p in (keep, other1, other2):
        assert web.db.q1("SELECT * FROM files WHERE path=?", (str(p),)) is not None


def test_resolve_group_cancel_mid_run_restores_swapped_keep_path(web_client, tmp_path):
    """Covers the other kind of change a cancel has to undo: keep_path having already been moved
    to a different target_path (the "move the better copy into the other copy's spot" case)."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    keep = tmp_path / "keep.mkv"; keep.write_bytes(b"kept content")
    target = tmp_path / "target.mkv"; target.write_bytes(b"target content")
    for p in (keep, target):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('name', 0)")
    for p in (keep, target):
        web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(p)))

    calls = {"n": 0}

    def cancel_after_swap():
        calls["n"] += 1
        return calls["n"] > 1  # false for the top-level checkpoint (before the swap), true after it

    with pytest.raises(web.ResolveCanceled):
        web._resolve_group(gid, str(keep), str(target), cancel_check=cancel_after_swap)

    assert keep.read_bytes() == b"kept content"
    assert target.read_bytes() == b"target content"
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(keep),)) is not None
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(target),)) is not None
    assert web.db.q("SELECT * FROM trash") == []


def test_move_stray_cancel_before_anything_happens(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    home = tmp_path / "Show A"; home.mkdir()
    stray_path = tmp_path / "staging" / "Show A - 05.mkv"
    stray_path.parent.mkdir(); stray_path.write_bytes(b"x")

    with pytest.raises(web.ResolveCanceled):
        web._move_stray(str(stray_path), str(home), cancel_check=lambda: True)
    assert stray_path.exists()
    assert not (home / "Show A - 05.mkv").exists()


def test_move_stray_cancel_after_move_reverts_it(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    home = tmp_path / "Show A"; home.mkdir()
    stray_path = tmp_path / "staging" / "Show A - 05.mkv"
    stray_path.parent.mkdir(); stray_path.write_bytes(b"x")

    calls = {"n": 0}

    def cancel_after_move():
        calls["n"] += 1
        return calls["n"] > 1  # false before the move, true right after it

    with pytest.raises(web.ResolveCanceled):
        web._move_stray(str(stray_path), str(home), cancel_check=cancel_after_move)
    assert stray_path.exists()
    assert not (home / "Show A - 05.mkv").exists()


def test_cancel_queued_resolve_job_is_immediate(web_client, monkeypatch):
    """A job that hasn't started yet has nothing to roll back - canceling it is a plain status
    flip, and the worker loop (which only ever picks up status='queued' jobs) then skips it."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    started = threading.Event()
    release = threading.Event()

    def blocking_resolve(*_a, **_k):
        started.set()
        release.wait(5)

    monkeypatch.setattr(web, "_resolve_group", blocking_resolve)
    job1 = web._enqueue_resolve("group", {"group_id": 1, "keep_path": "a", "target_path": "a"})
    job2 = web._enqueue_resolve("group", {"group_id": 2, "keep_path": "b", "target_path": "b"})
    assert started.wait(2)  # job1 now running, holding the only worker thread
    assert web.db.q1("SELECT status FROM resolve_jobs WHERE id=?", (job2,))["status"] == "queued"

    r = client.post(f"/api/duplicates/resolve-jobs/{job2}/cancel")
    assert r.status_code == 200
    row = web.db.q1("SELECT * FROM resolve_jobs WHERE id=?", (job2,))
    assert row["status"] == "canceled" and row["message"] == "canceled before it started"

    release.set()
    _wait_for_resolve_jobs(client, [job1])


def test_cancel_running_resolve_job_reverts_and_finishes_as_canceled(web_client, tmp_path, monkeypatch):
    """End-to-end: cancel a job that's actually running (via the real worker thread and the real
    _resolve_group/_is_canceling plumbing, not a stand-in), and confirm it lands as 'canceled'
    with the file-system state put back the way it started."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    keep = tmp_path / "keep.mkv"; keep.write_bytes(b"keep")
    other1 = tmp_path / "other1.mkv"; other1.write_bytes(b"other1")
    other2 = tmp_path / "other2.mkv"; other2.write_bytes(b"other2")
    for p in (keep, other1, other2):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    for p in (keep, other1, other2):
        web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(p)))

    calls = {"n": 0}
    reached = threading.Event()
    release = threading.Event()
    real_is_canceling = web._is_canceling

    def spying_is_canceling(job_id):
        calls["n"] += 1
        if calls["n"] == 3:  # top-level checkpoint, one member done, now about to start the next
            reached.set()
            release.wait(5)
        return real_is_canceling(job_id)

    monkeypatch.setattr(web, "_is_canceling", spying_is_canceling)

    r = client.post(f"/api/duplicates/{gid}/resolve", json={"keep_path": str(keep), "target_path": str(keep)})
    job_id = r.json()["job_id"]
    assert reached.wait(5)
    assert web.db.q1("SELECT status FROM resolve_jobs WHERE id=?", (job_id,))["status"] == "running"

    cr = client.post(f"/api/duplicates/resolve-jobs/{job_id}/cancel")
    assert cr.status_code == 200
    assert web.db.q1("SELECT status FROM resolve_jobs WHERE id=?", (job_id,))["status"] == "canceling"
    release.set()

    job = _wait_for_resolve_jobs(client, [job_id])[0]
    assert job["status"] == "canceled"
    assert "reverted" in job["message"]
    assert other1.exists() and other1.read_bytes() == b"other1"
    assert other2.exists() and other2.read_bytes() == b"other2"
    assert keep.exists() and keep.read_bytes() == b"keep"
    assert web.db.q("SELECT * FROM trash") == []
    assert web.db.q1("SELECT * FROM dup_groups WHERE id=?", (gid,)) is not None


def test_cancel_resolve_job_404_for_unknown_id(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.post("/api/duplicates/resolve-jobs/9999/cancel").status_code == 404


def test_cancel_resolve_job_409_once_already_finished(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    job_id = web._enqueue_resolve("group", {"group_id": 9999, "keep_path": "/x", "target_path": "/x"})
    _wait_for_resolve_jobs(client, [job_id])  # fails - group doesn't exist
    assert client.post(f"/api/duplicates/resolve-jobs/{job_id}/cancel").status_code == 409


def test_dismiss_resolve_job_refuses_while_still_active(web_client, monkeypatch):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    release = threading.Event()
    monkeypatch.setattr(web, "_resolve_group", lambda *a, **k: release.wait(5))
    job_id = web._enqueue_resolve("group", {"group_id": 1, "keep_path": "a", "target_path": "a"})

    deadline = time.time() + 2
    while web.db.q1("SELECT status FROM resolve_jobs WHERE id=?", (job_id,))["status"] != "running":
        assert time.time() < deadline
        time.sleep(0.02)

    assert client.delete(f"/api/duplicates/resolve-jobs/{job_id}").status_code == 409
    release.set()
    _wait_for_resolve_jobs(client, [job_id])


def test_dismiss_all_resolve_issues_clears_canceled_too(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    failed = web._enqueue_resolve("group", {"group_id": 9999, "keep_path": "/x", "target_path": "/x"})
    canceled = web._enqueue_resolve("group", {"group_id": 8888, "keep_path": "/y", "target_path": "/y"})
    client.post(f"/api/duplicates/resolve-jobs/{canceled}/cancel")  # still queued - immediate
    _wait_for_resolve_jobs(client, [failed, canceled])

    summary = client.get("/api/duplicates/resolve-jobs").json()
    assert any(f["id"] == failed for f in summary["recent_failures"])
    assert any(c["id"] == canceled for c in summary["recent_canceled"])

    r = client.delete("/api/duplicates/resolve-jobs")
    assert r.status_code == 200 and r.json()["dismissed"] == 2
    summary = client.get("/api/duplicates/resolve-jobs").json()
    assert summary["recent_failures"] == [] and summary["recent_canceled"] == []


def test_resolve_job_summary_lists_active_jobs_with_step_and_group_id(web_client, monkeypatch):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    release = threading.Event()
    started = threading.Event()

    def blocking_resolve(group_id, keep_path, target_path, job_id=None, **_k):
        web._set_resolve_step(job_id, "working on it")
        started.set()
        release.wait(5)

    monkeypatch.setattr(web, "_resolve_group", blocking_resolve)
    job_id = web._enqueue_resolve("group", {"group_id": 42, "keep_path": "a", "target_path": "a"})
    assert started.wait(2)

    summary = client.get("/api/duplicates/resolve-jobs").json()
    active = next(j for j in summary["active"] if j["id"] == job_id)
    assert active["kind"] == "group" and active["group_id"] == 42
    assert active["status"] == "running" and active["step"] == "working on it"

    release.set()
    _wait_for_resolve_jobs(client, [job_id])


def test_duplicates_dismiss(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    a = tmp_path / "a.mkv"; a.write_bytes(b"x")
    b = tmp_path / "b.mkv"; b.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(a), str(tmp_path), 1))
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(b), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(a)))
    web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(b)))

    r = client.delete(f"/api/duplicates/{gid}")
    assert r.status_code == 200
    assert web.db.q("SELECT * FROM dup_groups") == []
    assert web.db.q1("SELECT * FROM dup_ignored") is not None
    assert a.exists() and b.exists()  # dismissing never touches the files themselves


def test_strays_list_and_move(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    home = tmp_path / "Show A"; home.mkdir()
    stray_path = tmp_path / "staging" / "Show A - 05.mkv"
    stray_path.parent.mkdir(); stray_path.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(stray_path), str(tmp_path), 1))
    sid = web.db.ex("INSERT INTO stray_files(path, home_dir, created) VALUES(?,?,0)",
                     (str(stray_path), str(home)))

    body = client.get("/api/strays").json()
    assert len(body["strays"]) == 1
    assert body["strays"][0]["id"] == sid and body["strays"][0]["home_dir"] == str(home)

    r = client.post(f"/api/strays/{sid}/move")
    assert r.status_code == 200
    job = _wait_for_resolve_jobs(client, [r.json()["job_id"]])[0]
    assert job["status"] == "done"
    moved = home / "Show A - 05.mkv"
    assert moved.exists() and not stray_path.exists()
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(moved),)) is not None
    assert web.db.q("SELECT * FROM stray_files") == []


def test_strays_dismiss_is_not_resurfaced(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    home = tmp_path / "Show A"; home.mkdir()
    for ep in (1, 2):
        p = home / f"Show A - {ep:02d}.mkv"; p.write_bytes(b"x")
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,1)", (str(p), str(tmp_path)))
    stray_path = tmp_path / "staging" / "Show A - 05.mkv"
    stray_path.parent.mkdir(); stray_path.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(stray_path), str(tmp_path), 1))
    sid = web.db.ex("INSERT INTO stray_files(path, home_dir, created) VALUES(?,?,0)",
                     (str(stray_path), str(home)))

    r = client.delete(f"/api/strays/{sid}")
    assert r.status_code == 200
    assert web.db.q("SELECT * FROM stray_files") == []
    assert stray_path.exists()  # dismissing never touches the file itself

    from mediactl import dedup
    assert dedup.find_stray_episodes() == 0  # dismissal persists across a rescan


def test_strays_move_404_for_unknown_id(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.post("/api/strays/9999/move").status_code == 404
    assert client.delete("/api/strays/9999").status_code == 404


def test_move_stray_fails_if_file_becomes_busy(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    home = tmp_path / "Show A"; home.mkdir()
    stray_path = tmp_path / "staging" / "Show A - 05.mkv"
    stray_path.parent.mkdir(); stray_path.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(stray_path), str(tmp_path), 1))
    sid = web.db.ex("INSERT INTO stray_files(path, home_dir, created) VALUES(?,?,0)",
                     (str(stray_path), str(home)))
    # queued for encoding sometime after the scan flagged it, before the move ran
    web.db.ex("INSERT INTO jobs(path, status, priority, created) VALUES(?, 'running', 0, 0)", (str(stray_path),))

    r = client.post(f"/api/strays/{sid}/move")
    assert r.status_code == 200
    job = _wait_for_resolve_jobs(client, [r.json()["job_id"]])[0]
    assert job["status"] == "failed" and "queued or encoding" in job["message"]
    assert stray_path.exists()
    assert web.db.q("SELECT * FROM stray_files") != []  # still there to retry once encoding is done


def test_duplicates_scan_request_sets_state_flag(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert web.db.get_state("dedup_scan_requested", False) is False

    r = client.post("/api/duplicates/scan")
    assert r.status_code == 200
    assert web.db.get_state("dedup_scan_requested") is True


def test_duplicates_scan_status_reflects_state(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.get("/api/duplicates/scan-status").json() == {}

    web.db.set_state("dedup_scan", {"running": True, "stage": "exact", "checked": 3, "total": 10})
    body = client.get("/api/duplicates/scan-status").json()
    assert body == {"running": True, "stage": "exact", "checked": 3, "total": 10}


def test_find_name_duplicates_respects_excluded_dirs(env):
    from mediactl import db, dedup
    excluded = env / "ExcludedShow"; excluded.mkdir()
    a = excluded / "ep1.mkv"; a.write_bytes(b"a")
    b = excluded / "ep1 1080p.mkv"; b.write_bytes(b"b")
    for p in (a, b):
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,100)", (str(p), str(env)))

    assert dedup.find_name_duplicates(excluded_dirs=[str(excluded)]) == 0
    assert db.q("SELECT * FROM dup_groups") == []
    assert dedup.find_name_duplicates() == 1  # not excluded -> still finds the pair


def test_run_dedup_scan_respects_excluded_dirs(env):
    from mediactl import db, dedup
    excluded = env / "ExcludedShow"; excluded.mkdir()
    a = excluded / "ep1.mkv"; a.write_bytes(b"a")
    b = excluded / "ep1 1080p.mkv"; b.write_bytes(b"b")
    for p in (a, b):
        db.ex("INSERT INTO files(path, root, size, duration) VALUES(?,?,1,100)", (str(p), str(env)))
    db.set_settings({"dedup_excluded_dirs": [str(excluded)]})

    dedup.run_dedup_scan(force=True)
    assert db.q("SELECT * FROM dup_groups") == []


def test_resolve_group_fails_if_directory_becomes_excluded_mid_flight(web_client, tmp_path):
    """Covers the race between a resolve job being enqueued and actually running: excluding the
    directory in between must still stop it, the same as the pre-existing busy-file check just
    above it in _resolve_group."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    keep = tmp_path / "keep.mkv"; keep.write_bytes(b"keep")
    other = tmp_path / "other.mkv"; other.write_bytes(b"other")
    for p in (keep, other):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    for p in (keep, other):
        web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(p)))
    web.db.set_settings({"dedup_excluded_dirs": [str(tmp_path)]})

    with pytest.raises(web.HTTPException) as exc:
        web._resolve_group(gid, str(keep), str(keep))
    assert exc.value.status_code == 409
    assert keep.exists() and keep.read_bytes() == b"keep"
    assert other.exists() and other.read_bytes() == b"other"


def test_move_stray_fails_if_directory_becomes_excluded_mid_flight(web_client, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    home = tmp_path / "Show A"; home.mkdir()
    stray_path = tmp_path / "staging" / "Show A - 05.mkv"
    stray_path.parent.mkdir(); stray_path.write_bytes(b"x")
    web.db.set_settings({"dedup_excluded_dirs": [str(home)]})

    with pytest.raises(ValueError, match="excluded"):
        web._move_stray(str(stray_path), str(home))
    assert stray_path.exists()


def test_excluded_dir_add_rejects_path_outside_allowed_roots(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.post("/api/duplicates/excluded-dirs", json={"path": "/etc/passwd"}).status_code == 400
    assert client.post("/api/duplicates/excluded-dirs/check", json={"path": "/etc/passwd"}).status_code == 400


def test_excluded_dir_check_counts_revertible_dedup_trash_only(web_client, tmp_path, monkeypatch):
    """`revertible` must only count trash left by a dedup resolve (kind='dedup'), never an
    encode's own trashing (kind='encode') or trash from an unrelated folder - reverting an
    encode's history would be exactly the "mixed up with the encoding side" this feature is
    supposed to avoid."""
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    show_dir = tmp_path / "Show A"; show_dir.mkdir()
    web.db.ex("INSERT INTO trash(original_path, trash_path, size, created, kind) VALUES(?,?,1,0,'dedup')",
              (str(show_dir / "old.mkv"), str(tmp_path / "old.mkv")))
    web.db.ex("INSERT INTO trash(original_path, trash_path, size, created, kind) VALUES(?,?,1,0,'encode')",
              (str(show_dir / "orig.mkv"), str(tmp_path / "orig.mkv")))
    web.db.ex("INSERT INTO trash(original_path, trash_path, size, created, kind) VALUES(?,?,1,0,'dedup')",
              (str(tmp_path / "Other" / "x.mkv"), str(tmp_path / "x.mkv")))

    r = client.post("/api/duplicates/excluded-dirs/check", json={"path": str(show_dir)})
    assert r.status_code == 200
    assert r.json() == {"revertible": 1, "active_jobs": 0}


def test_excluded_dir_check_counts_active_job_touching_any_group_member(web_client, tmp_path, monkeypatch):
    """A "group" resolve job's payload only names keep_path/target_path, but _resolve_group acts
    on every member of the group - the impact check has to look at all of them too, not just the
    two named in the payload."""
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    show_dir = tmp_path / "Show A"; show_dir.mkdir()
    keep = tmp_path / "Elsewhere" / "ep1.mkv"
    other = show_dir / "ep1.alt.mkv"  # the only member actually under show_dir
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    for p in (keep, other):
        web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(p)))
    web._enqueue_resolve("group", {"group_id": gid, "keep_path": str(keep), "target_path": str(keep)})

    r = client.post("/api/duplicates/excluded-dirs/check", json={"path": str(show_dir)})
    assert r.status_code == 200
    assert r.json()["active_jobs"] == 1


def test_excluded_dir_hides_duplicates_and_strays_and_blocks_resolve(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    show_dir = tmp_path / "Show A"; show_dir.mkdir()
    a = show_dir / "ep1.mkv"; a.write_bytes(b"x")
    b = show_dir / "ep1.alt.mkv"; b.write_bytes(b"x")
    for p in (a, b):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    for p in (a, b):
        web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(p)))
    home = tmp_path / "Show B"; home.mkdir()
    stray = show_dir / "stray.mkv"; stray.write_bytes(b"x")
    web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(stray), str(tmp_path), 1))
    sid = web.db.ex("INSERT INTO stray_files(path, home_dir, created) VALUES(?,?,0)", (str(stray), str(home)))

    assert len(client.get("/api/duplicates").json()["groups"]) == 1
    assert len(client.get("/api/strays").json()["strays"]) == 1

    r = client.post("/api/duplicates/excluded-dirs", json={"path": str(show_dir)})
    assert r.status_code == 200
    assert r.json()["dirs"] == [str(show_dir)]

    body = client.get("/api/duplicates").json()
    assert body["groups"] == [] and body["excluded_dirs"] == [str(show_dir)]
    assert client.get("/api/strays").json()["strays"] == []

    assert client.post(f"/api/duplicates/{gid}/resolve", json={"keep_path": str(a)}).status_code == 409
    assert client.post(f"/api/strays/{sid}/move").status_code == 409
    # the files/groups themselves are untouched - only hidden, nothing deleted or moved
    assert a.exists() and b.exists() and stray.exists()
    assert web.db.q1("SELECT * FROM dup_groups WHERE id=?", (gid,)) is not None


def test_excluded_dir_remove_restores_visibility(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    show_dir = tmp_path / "Show A"; show_dir.mkdir()
    a = show_dir / "ep1.mkv"; a.write_bytes(b"x")
    b = show_dir / "ep1.alt.mkv"; b.write_bytes(b"x")
    for p in (a, b):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    for p in (a, b):
        web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(p)))
    client.post("/api/duplicates/excluded-dirs", json={"path": str(show_dir)})
    assert client.get("/api/duplicates").json()["groups"] == []

    r = client.delete("/api/duplicates/excluded-dirs", params={"path": str(show_dir)})
    assert r.status_code == 200
    assert r.json()["dirs"] == []
    assert len(client.get("/api/duplicates").json()["groups"]) == 1


def test_excluded_dir_add_with_revert_restores_dedup_trash_but_not_encode_trash(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    show_dir = tmp_path / "Show A"; show_dir.mkdir()
    trash_dir = tmp_path / "trash"; trash_dir.mkdir()

    dedup_trashed = trash_dir / "old.mkv"; dedup_trashed.write_bytes(b"old")
    web.db.ex("INSERT INTO trash(original_path, trash_path, size, created, kind) VALUES(?,?,3,0,'dedup')",
              (str(show_dir / "old.mkv"), str(dedup_trashed)))
    encode_trashed = trash_dir / "orig.mkv"; encode_trashed.write_bytes(b"orig")
    web.db.ex("INSERT INTO trash(original_path, trash_path, size, created, kind) VALUES(?,?,4,0,'encode')",
              (str(show_dir / "orig.mkv"), str(encode_trashed)))

    r = client.post("/api/duplicates/excluded-dirs", json={"path": str(show_dir), "revert": True})
    assert r.status_code == 200
    body = r.json()
    assert body["restored"] == [str(show_dir / "old.mkv")]
    assert (show_dir / "old.mkv").read_bytes() == b"old"
    assert not (show_dir / "orig.mkv").exists()  # the encode trash entry is never touched
    assert web.db.q1("SELECT * FROM trash WHERE kind='encode'") is not None
    assert web.db.q1("SELECT * FROM trash WHERE kind='dedup'") is None


def test_excluded_dir_add_without_revert_leaves_trash_alone(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    show_dir = tmp_path / "Show A"; show_dir.mkdir()
    trash_dir = tmp_path / "trash"; trash_dir.mkdir()
    dedup_trashed = trash_dir / "old.mkv"; dedup_trashed.write_bytes(b"old")
    web.db.ex("INSERT INTO trash(original_path, trash_path, size, created, kind) VALUES(?,?,3,0,'dedup')",
              (str(show_dir / "old.mkv"), str(dedup_trashed)))

    r = client.post("/api/duplicates/excluded-dirs", json={"path": str(show_dir)})
    assert r.status_code == 200
    assert r.json()["restored"] == []
    assert not (show_dir / "old.mkv").exists()
    assert web.db.q1("SELECT * FROM trash WHERE kind='dedup'") is not None


def test_excluded_dir_add_cancels_a_queued_job_touching_it(web_client, tmp_path, monkeypatch):
    """Excluding a directory must stop anything still queued/running for it regardless of the
    revert answer - letting a queued job keep moving files into a directory being excluded right
    now would defeat the point of excluding it."""
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    started = threading.Event()
    release = threading.Event()

    def blocking_resolve(*_a, **_k):
        started.set()
        release.wait(5)

    monkeypatch.setattr(web, "_resolve_group", blocking_resolve)
    show_dir = tmp_path / "Show A"; show_dir.mkdir()
    a, b = show_dir / "ep1.mkv", show_dir / "ep1.alt.mkv"
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    for p in (a, b):
        web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(p)))

    job_holder = web._enqueue_resolve("group", {"group_id": 999, "keep_path": "x", "target_path": "x"})
    assert started.wait(2)  # occupies the only worker thread
    job_target = web._enqueue_resolve("group", {"group_id": gid, "keep_path": str(a), "target_path": str(a)})
    assert web.db.q1("SELECT status FROM resolve_jobs WHERE id=?", (job_target,))["status"] == "queued"

    r = client.post("/api/duplicates/excluded-dirs", json={"path": str(show_dir)})
    assert r.status_code == 200
    assert r.json()["canceled_jobs"] == [job_target]
    row = web.db.q1("SELECT * FROM resolve_jobs WHERE id=?", (job_target,))
    assert row["status"] == "canceled"

    release.set()
    _wait_for_resolve_jobs(client, [job_holder])


def test_excluded_dir_revert_restores_cross_drive_duplicate_trashed_elsewhere(web_client, tmp_path, monkeypatch):
    """The scenario that matters in practice: deduping /driveA/Show/ep1.mkv against
    /driveB/Show/ep1.mkv and keeping driveB's copy trashes driveA's original from a folder that has
    nothing to do with driveB. Excluding driveB (the destination that was actually kept) with
    revert must still find and restore that driveA original - not just a trash entry that
    physically lived under driveB itself."""
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    drive_a = tmp_path / "driveA" / "Show"; drive_a.mkdir(parents=True)
    drive_b = tmp_path / "driveB" / "Show"; drive_b.mkdir(parents=True)
    a = drive_a / "ep1.mkv"; a.write_bytes(b"a-content")
    b = drive_b / "ep1.mkv"; b.write_bytes(b"b-content")
    for p in (a, b):
        web.db.ex("INSERT INTO files(path, root, size) VALUES(?,?,?)", (str(p), str(tmp_path), 1))
    gid = web.db.ex("INSERT INTO dup_groups(kind, created) VALUES('exact', 0)")
    for p in (a, b):
        web.db.ex("INSERT INTO dup_members(group_id, path) VALUES(?,?)", (gid, str(p)))

    r = client.post(f"/api/duplicates/{gid}/resolve", json={"keep_path": str(b)})
    assert r.status_code == 200
    job = _wait_for_resolve_jobs(client, [r.json()["job_id"]])[0]
    assert job["status"] == "done"
    assert not a.exists() and b.read_bytes() == b"b-content"

    trash_row = web.db.q1("SELECT * FROM trash WHERE kind='dedup'")
    assert trash_row["original_path"] == str(a) and trash_row["peer_path"] == str(b)

    check = client.post("/api/duplicates/excluded-dirs/check", json={"path": str(drive_b)})
    assert check.json()["revertible"] == 1

    resp = client.post("/api/duplicates/excluded-dirs", json={"path": str(drive_b), "revert": True})
    assert resp.status_code == 200
    assert resp.json()["restored"] == [str(a)]
    assert a.exists() and a.read_bytes() == b"a-content"
    assert web.db.q("SELECT * FROM trash WHERE kind='dedup'") == []


def test_file_delete_file_and_dir(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    f = tmp_path / "a.txt"; f.write_text("x")
    d = tmp_path / "folder"; d.mkdir(); (d / "inner.txt").write_text("y")

    assert client.delete(f"/api/files?path={f}").status_code == 200
    assert not f.exists()
    assert client.delete(f"/api/files?path={d}").status_code == 200
    assert not d.exists()


def test_file_delete_missing_404s(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    assert client.delete(f"/api/files?path={tmp_path}/nope.txt").status_code == 404


def test_file_rename(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    f = tmp_path / "old.txt"; f.write_text("x")
    r = client.post("/api/files/rename", json={"path": str(f), "new_name": "new.txt"})
    assert r.status_code == 200
    assert not f.exists() and (tmp_path / "new.txt").exists()


def test_file_rename_rejects_path_separators(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    f = tmp_path / "old.txt"; f.write_text("x")
    r = client.post("/api/files/rename", json={"path": str(f), "new_name": "../escape.txt"})
    assert r.status_code == 400
    assert f.exists()


def test_file_rename_rejects_existing_destination(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    (tmp_path / "old.txt").write_text("x")
    (tmp_path / "taken.txt").write_text("y")
    r = client.post("/api/files/rename", json={"path": str(tmp_path / "old.txt"), "new_name": "taken.txt"})
    assert r.status_code == 400


def test_file_move(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    f = tmp_path / "a.txt"; f.write_text("x")
    dest = tmp_path / "dest"; dest.mkdir()
    r = client.post("/api/files/move", json={"path": str(f), "dest_dir": str(dest)})
    assert r.status_code == 200
    assert not f.exists() and (dest / "a.txt").exists()


def test_file_move_rejects_existing_destination(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    f = tmp_path / "a.txt"; f.write_text("x")
    dest = tmp_path / "dest"; dest.mkdir()
    (dest / "a.txt").write_text("already here")
    r = client.post("/api/files/move", json={"path": str(f), "dest_dir": str(dest)})
    assert r.status_code == 400


def test_files_move_batch_moves_each_file_sequentially(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    dest = tmp_path / "dest"; dest.mkdir()
    files = []
    for i in range(3):
        f = tmp_path / f"a{i}.txt"; f.write_text("x")
        files.append(str(f))

    r = client.post("/api/files/move-batch", json={"paths": files, "dest_dir": str(dest)})
    assert r.status_code == 200
    job_ids = r.json()["job_ids"]
    assert len(job_ids) == 3

    jobs = _wait_for_resolve_jobs(client, job_ids)
    assert all(j["status"] == "done" for j in jobs)
    for f in files:
        assert not os.path.exists(f)
        assert (dest / os.path.basename(f)).exists()

    status = client.get(f"/api/files/move-jobs?ids={','.join(map(str, job_ids))}").json()
    assert {j["status"] for j in status["jobs"]} == {"done"}


def test_files_move_batch_one_bad_file_does_not_block_the_rest(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    dest = tmp_path / "dest"; dest.mkdir()
    good = tmp_path / "good.txt"; good.write_text("x")
    missing = tmp_path / "missing.txt"  # never created - this one should fail, not the other

    r = client.post("/api/files/move-batch", json={"paths": [str(good), str(missing)], "dest_dir": str(dest)})
    job_ids = r.json()["job_ids"]
    jobs = _wait_for_resolve_jobs(client, job_ids)
    statuses = {j["id"]: j["status"] for j in jobs}
    assert statuses[job_ids[0]] == "done" and (dest / "good.txt").exists()
    assert statuses[job_ids[1]] == "failed"


def test_files_move_batch_requires_admin(viewer_client, tmp_path):
    client, _web, _env = viewer_client
    client.post("/api/login", json={"password": "viewerpw123"})
    r = client.post("/api/files/move-batch", json={"paths": [str(tmp_path / "x")], "dest_dir": str(tmp_path)})
    assert r.status_code == 403


def test_resolve_job_summary_excludes_file_move_jobs(web_client, tmp_path, monkeypatch):
    """file_move jobs (Files view bulk move) have their own progress UI there - they shouldn't
    show up as confusing, group-less entries on the Duplicates page."""
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    dest = tmp_path / "dest"; dest.mkdir()
    f = tmp_path / "a.txt"; f.write_text("x")

    r = client.post("/api/files/move-batch", json={"paths": [str(f)], "dest_dir": str(dest)})
    job_ids = r.json()["job_ids"]
    _wait_for_resolve_jobs(client, job_ids)

    summary = client.get("/api/duplicates/resolve-jobs").json()
    assert not summary["active"] and not summary["recent_failures"] and not summary["recent_canceled"]


def test_files_protect_nyabox_app_data(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.delete("/api/files?path=/srv/nyabox/mediactl/mediactl.db").status_code == 400
    r = client.post("/api/files/rename", json={"path": "/srv/nyabox/jellyfin/config", "new_name": "x"})
    assert r.status_code == 400


def test_find_empty_dirs_flags_truly_empty_and_nested_empty_folders(tmp_path):
    from mediactl import scanner
    root = tmp_path / "media"
    (root / "Show" / "Season 1").mkdir(parents=True)  # empty two levels deep
    (root / "Show2").mkdir()
    (root / "Show2" / "ep01.mkv").write_text("x")  # not empty - has a real file
    (root / "Empty").mkdir()  # directly empty

    found = scanner.find_empty_dirs([str(root)])
    assert str(root / "Show" / "Season 1") in found
    assert str(root / "Show") in found  # empty only because its one child is empty
    assert str(root / "Show2") not in found
    assert str(root / "Empty") in found
    assert str(root) not in found  # the library root itself is never flagged


def test_find_empty_dirs_ignores_hidden_and_recycle_dirs(tmp_path):
    from mediactl import scanner
    root = tmp_path / "media"
    (root / "Show" / ".mediactl-trash").mkdir(parents=True)
    (root / "Show" / "#recycle").mkdir()

    found = scanner.find_empty_dirs([str(root)])
    assert str(root / "Show") in found  # only hidden/recycle junk left - still counts as empty
    assert str(root / "Show" / ".mediactl-trash") not in found  # but never flagged itself
    assert str(root / "Show" / "#recycle") not in found


def test_find_empty_dirs_skips_a_root_that_does_not_exist(tmp_path):
    from mediactl import scanner
    assert scanner.find_empty_dirs([str(tmp_path / "nope")]) == []


def test_empty_dirs_endpoint_uses_configured_library_roots(web_client, tmp_path, monkeypatch):
    client, web, *_ = web_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    client.post("/api/login", json={"password": "changeme"})
    web.db.ex("INSERT INTO settings(key,value) VALUES('library_roots', ?)", (f'["{tmp_path}"]',))
    (tmp_path / "Empty").mkdir()

    r = client.get("/api/empty-dirs")
    assert r.status_code == 200
    assert str(tmp_path / "Empty") in r.json()["dirs"]


def test_share_export_path_is_not_protected(web_client):
    # /srv/nyabox/share is the SMB-sharing feature's bind-mounted *view* of other (already
    # mutable) folders, not app data of its own - it should stay editable from the Files view.
    _client, web, *_ = web_client
    assert not any("/srv/nyabox/share".startswith(p) for p in web.PROTECTED_PATHS)


def test_unidentified_without_jellyfin_key(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.get("/api/unidentified").json() == {"items": [], "has_jellyfin_key": False}


def test_unidentified_with_key_calls_jellyfin(web_client, monkeypatch):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"jellyfin_api_key": "testkey"})
    monkeypatch.setattr(web.jellyfin, "unidentified",
                        lambda key: [{"name": "Foo", "path": "/srv/media/Foo", "type": "Series"}])
    body = client.get("/api/unidentified").json()
    assert body == {"has_jellyfin_key": True,
                     "items": [{"name": "Foo", "path": "/srv/media/Foo", "type": "Series"}]}


# ------------------------------------------------------------------ notifications
def test_notify_test_endpoint_sends_and_reports_success(web_client, monkeypatch):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url

        class R:
            def read(self):
                return b""
        return R()
    monkeypatch.setattr(web.notify.urllib.request, "urlopen", fake_urlopen)

    r = client.post("/api/notify/test", json={"url": "https://ntfy.sh/mytopic"})
    assert r.status_code == 200 and seen["url"] == "https://ntfy.sh/mytopic"


def test_notify_test_endpoint_reports_failure(web_client, monkeypatch):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})

    def raise_err(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(web.notify.urllib.request, "urlopen", raise_err)

    r = client.post("/api/notify/test", json={"url": "https://example.invalid/x"})
    assert r.status_code == 502


def test_notify_test_endpoint_requires_a_url(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/notify/test", json={"url": ""})
    assert r.status_code == 400


def test_notify_test_requires_admin(viewer_client):
    client, _web, _env = viewer_client
    client.post("/api/login", json={"password": "viewerpw123"})
    r = client.post("/api/notify/test", json={"url": "https://ntfy.sh/x"})
    assert r.status_code == 403


# ------------------------------------------------------------------ library root removal
def test_removing_library_root_purges_queue_and_files(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"library_roots": ["/srv/media", "/mnt/nas"]})
    web.db.ex("INSERT INTO files(path,root,size,mtime) VALUES('/mnt/nas/a.mkv','/mnt/nas',1,0)")
    web.db.ex("INSERT INTO files(path,root,size,mtime) VALUES('/srv/media/b.mkv','/srv/media',1,0)")
    web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES('/mnt/nas/queued.mkv','queued',0,0)")
    web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES('/mnt/nas/running.mkv','running',0,0)")
    web.db.ex("INSERT INTO jobs(path,status,priority,created) VALUES('/srv/media/keep.mkv','queued',0,0)")

    r = client.put("/api/settings", json={"library_roots": ["/srv/media"]})
    assert r.status_code == 200

    paths = {row["path"] for row in web.db.q("SELECT path FROM files")}
    assert paths == {"/srv/media/b.mkv"}
    jobs = {row["path"]: row["status"] for row in web.db.q("SELECT path, status FROM jobs")}
    assert jobs["/mnt/nas/queued.mkv"] == "canceled"
    assert jobs["/mnt/nas/running.mkv"] == "canceling"
    assert jobs["/srv/media/keep.mkv"] == "queued"


def test_removing_library_root_leaves_other_roots_alone(web_client):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    web.db.set_settings({"library_roots": ["/srv/media", "/mnt/nas"]})
    r = client.put("/api/settings", json={"quality": 20})  # library_roots not touched
    assert r.status_code == 200
    assert web.db.get_settings()["library_roots"] == ["/srv/media", "/mnt/nas"]


# ------------------------------------------------------------------ RSS presets + auto-* feeds
def test_rss_presets_crud(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/rss/presets", json={"name": "Anime", "save_template": "/srv/media/%Name%",
                                              "finish_template": "/mnt/archive/%Name%",
                                              "must_contain": "1080p", "must_not_contain": "720p"})
    assert r.status_code == 200
    presets = client.get("/api/rss/presets").json()
    assert len(presets) == 1 and presets[0]["name"] == "Anime" and presets[0]["save_template"] == "/srv/media/%Name%"

    # saving again with the same name updates in place, not a duplicate
    client.post("/api/rss/presets", json={"name": "Anime", "save_template": "/srv/media/%Name%/new"})
    presets = client.get("/api/rss/presets").json()
    assert len(presets) == 1 and presets[0]["save_template"] == "/srv/media/%Name%/new"

    assert client.delete("/api/rss/presets/Anime").status_code == 200
    assert client.get("/api/rss/presets").json() == []


def _mock_qbit_rss(web, monkeypatch, feeds=None, rules=None):
    """A minimal stand-in for qBittorrent's RSS state, stateful enough that set_rule/add_feed
    calls made through the API actually show up in a later feeds()/rules() call, like the real
    qBittorrent WebUI would (rss_list()'s result is what several tests assert on)."""
    feeds, rules = dict(feeds or {}), dict(rules or {})

    def set_rule(name, url, save_path, must_contain, must_not_contain, use_regex, enabled):
        rules[name] = {"enabled": enabled, "mustContain": must_contain, "mustNotContain": must_not_contain,
                       "useRegex": use_regex, "affectedFeeds": [url],
                       "torrentParams": {"save_path": save_path}}

    # Fresh copies each call, like the real client (each a brand-new dict parsed from a GET) -
    # so a caller iterating one snapshot while another call mutates the underlying state (e.g.
    # rss_delete looping feeds() while calling remove_item()) behaves the same as against the
    # genuine qBittorrent WebUI API.
    monkeypatch.setattr(web.qbit, "feeds", lambda: dict(feeds))
    monkeypatch.setattr(web.qbit, "rules", lambda: dict(rules))
    monkeypatch.setattr(web.qbit, "add_feed", lambda url, name: feeds.setdefault(name, {"url": url, "articles": []}))
    monkeypatch.setattr(web.qbit, "set_rule", set_rule)
    monkeypatch.setattr(web.qbit, "remove_rule", lambda name: rules.pop(name, None))
    monkeypatch.setattr(web.qbit, "remove_item", lambda name: feeds.pop(name, None))
    return feeds, rules


def test_rss_add_resolves_preset_template_with_feed_name(web_client, monkeypatch, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    _mock_qbit_rss(web, monkeypatch)
    client.post("/api/rss/presets", json={"name": "Anime", "save_template": f"{tmp_path}/dl/%Name%",
                                          "finish_template": f"{tmp_path}/done/%Name%"})

    r = client.post("/api/rss", json={"name": "Frieren S2", "url": "https://example.com/feed",
                                      "preset": "Anime", "auto_move": True, "auto_encode": True, "auto_remove": True})
    assert r.status_code == 200, r.text

    rules = client.get("/api/rss").json()["rules"]
    assert len(rules) == 1
    rule = rules[0]
    assert rule["save_path"] == f"{tmp_path}/dl/Frieren S2"
    assert rule["finish_path"] == f"{tmp_path}/done/Frieren S2"
    assert rule["auto_move"] and rule["auto_encode"] and rule["auto_remove"]
    assert os.path.isdir(rule["save_path"]) and os.path.isdir(rule["finish_path"])


def test_rss_add_twice_edits_in_place(web_client, monkeypatch, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    _mock_qbit_rss(web, monkeypatch)
    client.post("/api/rss", json={"name": "Show", "url": "https://example.com/feed",
                                  "save_path": f"{tmp_path}/a"})
    client.post("/api/rss", json={"name": "Show", "url": "https://example.com/feed",
                                  "save_path": f"{tmp_path}/b", "auto_remove": True})
    rows = web.db.q("SELECT * FROM feed_rules")
    assert len(rows) == 1
    assert rows[0]["save_path"] == f"{tmp_path}/b" and rows[0]["auto_remove"] == 1


def test_rss_delete_removes_feed_rules_row(web_client, monkeypatch, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    _mock_qbit_rss(web, monkeypatch)
    client.post("/api/rss", json={"name": "Show", "url": "https://example.com/feed", "save_path": f"{tmp_path}/a"})
    assert web.db.q("SELECT * FROM feed_rules")
    assert client.delete("/api/rss/Show").status_code == 200
    assert web.db.q("SELECT * FROM feed_rules") == []


def test_rss_add_rejects_unknown_preset(web_client, monkeypatch, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    _mock_qbit_rss(web, monkeypatch)
    r = client.post("/api/rss", json={"name": "Show", "url": "https://example.com/feed", "preset": "nope"})
    assert r.status_code == 400


def test_rss_add_reports_unwritable_finish_path_as_400_not_500(web_client, monkeypatch, tmp_path):
    """Regression test: a finish_path on a drive mounted/chowned outside of `nyabox storage add`
    (so it's not writable by the container's uid) used to bubble up as a raw, unhandled
    PermissionError - a 500 with no indication of which folder or why. See _ensure_dir."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    _mock_qbit_rss(web, monkeypatch)
    unwritable = tmp_path / "unwritable"
    unwritable.mkdir(mode=0o000)
    try:
        r = client.post("/api/rss", json={"name": "Show", "url": "https://example.com/feed",
                                          "save_path": f"{tmp_path}/dl", "finish_path": f"{unwritable}/done"})
    finally:
        unwritable.chmod(0o755)  # tmp_path's own cleanup needs to be able to remove it again
    assert r.status_code == 400
    assert "unwritable" in r.json()["detail"]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_rss_completion_watcher_moves_encodes_and_removes(web_client, monkeypatch, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    dl, done = tmp_path / "dl", tmp_path / "done"
    dl.mkdir()
    # library_roots must live under /srv or /mnt; bypass that validation for the temp dir (see
    # the `env` fixture above, which does the same thing for the same reason).
    web.db.ex("INSERT INTO settings(key,value) VALUES('library_roots', ?)", (f'["{done}"]',))
    web.db.set_settings({"min_size_mb": 0, "min_saving_pct": 1})
    _make(dl / "Episode.mkv", ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])

    deleted = {}
    monkeypatch.setattr(web.qbit, "delete", lambda h, delete_files: deleted.setdefault(h, delete_files))
    rule = {"save_path": str(dl), "finish_path": str(done), "auto_move": 1, "auto_encode": 1, "auto_remove": 1}
    torrent = {"name": "Episode.mkv", "save_path": str(dl), "hash": "abc123", "progress": 1}

    web._handle_completed_torrent(torrent, rule)

    assert not (dl / "Episode.mkv").exists()
    assert (done / "Episode.mkv").exists()
    assert web.db.q1("SELECT * FROM files WHERE path=?", (str(done / "Episode.mkv"),))
    assert web.db.q1("SELECT * FROM jobs WHERE path=?", (str(done / "Episode.mkv"),))["status"] == "queued"
    assert deleted == {"abc123": False}


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_rss_completion_watcher_cancels_a_stale_job_queued_before_the_move(web_client, monkeypatch, tmp_path):
    """Regression test: the download folder can itself sit inside a scanned library root (a
    common setup - e.g. save_path=/srv/media/<Name>), so if auto_queue is also on, the regular
    library scan can queue the file at its pre-move path moments before this watcher gets to move
    it - leaving a queued job pointing at a file that no longer exists once the move happens."""
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    dl, done = tmp_path / "dl", tmp_path / "done"
    dl.mkdir()
    web.db.ex("INSERT INTO settings(key,value) VALUES('library_roots', ?)", (f'["{done}"]',))
    web.db.set_settings({"min_size_mb": 0, "min_saving_pct": 1})
    src = dl / "Episode.mkv"
    _make(src, ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "2", "-c:v", "libx264"])
    # simulate the regular scanner having already queued it at the pre-move path
    web.db.ex("INSERT INTO files(path,root,size,mtime) VALUES(?,?,?,0)", (str(src), str(dl), src.stat().st_size))
    from mediactl import scanner
    scanner.queue_paths([str(src)])
    assert web.db.q1("SELECT status FROM jobs WHERE path=?", (str(src),))["status"] == "queued"

    monkeypatch.setattr(web.qbit, "delete", lambda h, delete_files: None)
    rule = {"save_path": str(dl), "finish_path": str(done), "auto_move": 1, "auto_encode": 1, "auto_remove": 1}
    torrent = {"name": "Episode.mkv", "save_path": str(dl), "hash": "abc123", "progress": 1}
    web._handle_completed_torrent(torrent, rule)

    stale = web.db.q1("SELECT status FROM jobs WHERE path=?", (str(src),))
    assert stale["status"] == "canceled"
    assert not web.db.q1("SELECT 1 FROM files WHERE path=?", (str(src),))
    assert web.db.q1("SELECT status FROM jobs WHERE path=?", (str(done / "Episode.mkv"),))["status"] == "queued"


def test_rss_completion_watcher_auto_remove_only_keeps_file_in_place(web_client, monkeypatch, tmp_path):
    client, web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    dl = tmp_path / "dl"
    dl.mkdir()
    (dl / "Episode.mkv").write_bytes(b"not a real video, just needs to exist")

    deleted = {}
    monkeypatch.setattr(web.qbit, "delete", lambda h, delete_files: deleted.setdefault(h, delete_files))
    rule = {"save_path": str(dl), "finish_path": "", "auto_move": 0, "auto_encode": 0, "auto_remove": 1}
    torrent = {"name": "Episode.mkv", "save_path": str(dl), "hash": "xyz", "progress": 1}

    web._handle_completed_torrent(torrent, rule)

    assert (dl / "Episode.mkv").exists()  # auto_move off - file stays put
    assert deleted == {"xyz": False}  # keeps the file, just stops qBittorrent tracking it
    assert web.db.q1("SELECT * FROM feed_handled WHERE hash='xyz'")


# ------------------------------------------------------------------ limited/VPN viewer role
@pytest.fixture()
def viewer_client(web_client):
    client, web, env_file, _rij = web_client
    web.VIEWER_PASSWORD = "viewerpw123"
    return client, web, env_file


def test_viewer_login_gets_viewer_role(viewer_client):
    client, _web, _env = viewer_client
    r = client.post("/api/login", json={"password": "viewerpw123"})
    assert r.status_code == 200 and r.json()["role"] == "viewer" and r.json()["must_change_password"] is False
    assert client.get("/api/account").json() == {"role": "viewer", "must_change_password": False}


def test_viewer_disabled_by_default(web_client):
    client, _web, *_ = web_client
    r = client.post("/api/login", json={"password": "anything-not-set"})
    assert r.status_code == 401


def test_viewer_can_read_but_not_mutate(viewer_client):
    client, _web, _env = viewer_client
    client.post("/api/login", json={"password": "viewerpw123"})
    assert client.get("/api/overview").status_code == 200
    assert client.get("/api/jobs").status_code == 200
    assert client.delete("/api/jobs/queued").status_code == 403
    assert client.put("/api/settings", json={"quality": 20}).status_code == 403
    assert client.post("/api/account/credentials", json={"admin_password": "whatever1"}).status_code == 403


def test_viewer_settings_are_redacted(viewer_client):
    client, web, _env = viewer_client
    client.post("/api/login", json={"password": "changeme"})  # log in as admin first to confirm full shape
    full = client.get("/api/settings").json()
    assert "_qbit_password" in full
    client.post("/api/logout")

    client.post("/api/login", json={"password": "viewerpw123"})
    reduced = client.get("/api/settings").json()
    assert reduced == {"default_save_root": web.db.get_settings()["default_save_root"]}


def test_viewer_can_add_torrent_but_not_pause_or_delete(viewer_client, monkeypatch):
    client, web, _env = viewer_client
    added = {}
    monkeypatch.setattr(web.qbit, "add_magnet", lambda urls, save_path: added.setdefault("urls", urls))
    client.post("/api/login", json={"password": "viewerpw123"})
    r = client.post("/api/torrents", json={"magnet": "magnet:?xt=urn:btih:deadbeef"})
    assert r.status_code == 200 and added["urls"] == "magnet:?xt=urn:btih:deadbeef"
    assert client.post("/api/torrents/abc/pause").status_code == 403


def test_viewer_can_add_rss_feed_but_not_edit_existing_one(viewer_client, monkeypatch, tmp_path):
    client, web, _env = viewer_client
    monkeypatch.setattr(web, "BROWSE_ROOTS", (str(tmp_path),))
    _mock_qbit_rss(web, monkeypatch, rules={"Existing": {"affectedFeeds": ["https://example.com/old"]}})
    client.post("/api/login", json={"password": "viewerpw123"})

    r = client.post("/api/rss", json={"name": "New Show", "url": "https://example.com/feed", "save_path": f"{tmp_path}/a"})
    assert r.status_code == 200, r.text

    r = client.post("/api/rss", json={"name": "Existing", "url": "https://example.com/old", "save_path": f"{tmp_path}/b"})
    assert r.status_code == 403


def test_disabling_viewer_password_logs_out_future_logins(web_client):
    client, web, _env_file, _rij = web_client
    client.post("/api/login", json={"password": "changeme"})
    client.post("/api/account/credentials", json={"viewer_password": "viewerpw123"})
    assert web.VIEWER_PASSWORD == "viewerpw123"
    client.post("/api/logout")
    assert client.post("/api/login", json={"password": "viewerpw123"}).status_code == 200

    client.post("/api/login", json={"password": "changeme"})
    client.post("/api/account/credentials", json={"viewer_password": ""})
    assert web.VIEWER_PASSWORD == ""
    client.post("/api/logout")
    assert client.post("/api/login", json={"password": "viewerpw123"}).status_code == 401


def test_viewer_password_must_differ_from_admin_password(web_client):
    client, _web, *_ = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/account/credentials", json={"viewer_password": "changeme"})
    assert r.status_code == 400


# ------------------------------------------------------------------ scripts/nyaworker.py
# A standalone script meant to run on a separate machine (not part of the mediactl package), so
# it gets its own sys.path entry rather than sharing the one at the top of this file.
def test_nyaworker_call_wraps_a_response_timeout_as_a_worker_error(monkeypatch):
    """Regression test: urlopen() only wraps a CONNECTION failure in URLError - a server that
    accepts the connection but then just never answers in time (e.g. busy handling another
    request) raises a bare TimeoutError instead, which _call used to let escape uncaught past
    main()'s own WorkerError-handling retry loop and crash the whole script."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import nyaworker

    def raise_timeout(*_a, **_k):
        raise TimeoutError("timed out")

    api = nyaworker.Api("example.invalid", 80, "my-pc", "pw")
    monkeypatch.setattr(nyaworker.urllib.request, "urlopen", raise_timeout)
    with pytest.raises(nyaworker.WorkerError, match="timed out"):
        api.next_job()


def test_nyaworker_release_posts_to_the_right_job(monkeypatch):
    """Ctrl+C with a job still claimed calls this (see main()'s loop) so the server puts it back
    in the queue immediately instead of waiting out the lease."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import nyaworker

    seen = {}

    class FakeResponse:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen["method"], seen["url"] = req.get_method(), req.full_url
        return FakeResponse()

    api = nyaworker.Api("example.invalid", 80, "my-pc", "pw")
    monkeypatch.setattr(nyaworker.urllib.request, "urlopen", fake_urlopen)
    api.release(42)
    assert seen == {"method": "POST", "url": "http://example.invalid:80/api/remote/jobs/42/release"}


def test_nyaworker_heartbeat_keeper_pings_during_a_slow_transfer(monkeypatch):
    """Regression test: downloading (or uploading) a large file over a slow/home network can take
    longer than the server's lease (remote.py's LEASE_SECONDS) - without a heartbeat during the
    transfer itself (not just once it finishes), the server releases the job back to the queue
    mid-download, and this worker's eventual result report fails since it's no longer considered
    this worker's job - the job never actually completes even though nothing was wrong with it."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import nyaworker
    monkeypatch.setattr(nyaworker, "_HEARTBEAT_INTERVAL", 0.02)
    api = nyaworker.Api("example.invalid", 80, "my-pc", "pw")
    calls = []
    monkeypatch.setattr(api, "heartbeat", lambda jid, p, s, e: calls.append(jid))

    with nyaworker._HeartbeatKeeper(api, 42):
        time.sleep(0.1)  # stands in for a slow download/upload still in progress
    assert calls.count(42) >= 2  # ticked more than once during the "transfer"

    calls.clear()
    time.sleep(0.1)
    assert calls == []  # and stops as soon as the transfer (the `with` block) is done
