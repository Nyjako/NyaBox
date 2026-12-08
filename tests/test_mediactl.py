"""Tests for mediactl. Run from the repo root:  pytest -q tests
Needs ffmpeg/ffprobe with libx264 + libx265 for the end-to-end encode tests."""
import datetime as dt
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "system/opt/nyabox/mediactl"))

HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


@pytest.fixture()
def web_client(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("ADMIN_PASSWORD=changeme\nQBIT_USERNAME=admin\nQBIT_PASSWORD=changeme\nSESSION_SECRET=testsecret\n")
    monkeypatch.setenv("MEDIACTL_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("ADMIN_PASSWORD", "changeme")
    monkeypatch.setenv("QBIT_USERNAME", "admin")
    monkeypatch.setenv("QBIT_PASSWORD", "changeme")
    monkeypatch.setenv("SESSION_SECRET", "testsecret")
    monkeypatch.setenv("NYABOX_ENV_FILE", str(env_file))
    for m in [m for m in sys.modules if m.startswith("mediactl")]:
        del sys.modules[m]
    from fastapi.testclient import TestClient
    from mediactl import web
    web.qbit.ensure_prefs = lambda: None  # no real qBittorrent to poll in the background
    web.qbit.set_preferences = lambda prefs: None  # no real qBittorrent to call either
    with TestClient(web.app) as client:
        yield client, web, env_file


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

    restored = encoder.restore_from_trash(trash["id"])
    assert restored == str(src) and src.exists() and not out.exists()
    row = db.q1("SELECT * FROM files WHERE path=?", (str(src),))
    assert row and not scanner.is_candidate(row, s)  # restored files are not offered again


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


# ------------------------------------------------------------------ dashboard auth / credentials
def test_login_with_default_password_flags_must_change(web_client):
    client, _web, _env_file = web_client
    r = client.post("/api/login", json={"password": "changeme"})
    assert r.status_code == 200 and r.json()["must_change_password"] is True


def test_login_wrong_password_rejected(web_client):
    client, _web, _env_file = web_client
    assert client.post("/api/login", json={"password": "nope"}).status_code == 401


def test_account_status_reflects_defaults(web_client):
    client, _web, _env_file = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.get("/api/account")
    assert r.status_code == 200
    assert r.json() == {"must_change_password": True, "qbit_username": "admin"}


def test_change_credentials_persists_and_clears_must_change(web_client):
    client, web, env_file = web_client
    client.post("/api/login", json={"password": "changeme"})
    r = client.post("/api/account/credentials", json={
        "admin_password": "NewPass1234", "qbit_username": "bob", "qbit_password": "newqbitpw",
    })
    assert r.status_code == 200 and r.json()["must_change_password"] is False
    assert web.ADMIN_PASSWORD == "NewPass1234"
    assert web.qbit.user == "bob" and web.qbit.password == "newqbitpw"
    saved = env_file.read_text()
    assert "ADMIN_PASSWORD=NewPass1234" in saved
    assert "QBIT_USERNAME=bob" in saved and "QBIT_PASSWORD=newqbitpw" in saved
    # the old password no longer works, the new one does
    assert client.post("/api/login", json={"password": "changeme"}).status_code == 401
    assert client.post("/api/login", json={"password": "NewPass1234"}).status_code == 200


def test_change_credentials_rejects_short_passwords(web_client):
    client, _web, _env_file = web_client
    client.post("/api/login", json={"password": "changeme"})
    assert client.post("/api/account/credentials", json={"admin_password": "short"}).status_code == 400
    assert client.post("/api/account/credentials", json={"qbit_password": "ab"}).status_code == 400


def test_change_credentials_only_updates_given_fields(web_client):
    client, web, env_file = web_client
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
