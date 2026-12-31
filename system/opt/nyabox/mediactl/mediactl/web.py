"""Admin dashboard API + static UI."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, hashcat, logs, logsetup, notify, remote, remote_hashcat, share, storage, system
from .clients import Jellyfin, QBit, ServiceError
from .dedup import FFMPEG, busy_paths, group_signature, quality_score, recommend_best, under_excluded_dir
from .encoder import EncodeError, move_to_trash, restore_from_trash
from .subtitles import merge_missing_subtitles, relocate_subtitles
from .scanner import (find_empty_dirs, is_already_efficient, is_candidate, iter_videos, queue_paths,
                      savings_ratio, upsert_file)

logsetup.configure()
log = logging.getLogger("mediactl.web")
STATIC = Path(__file__).parent / "static"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
# A second, optional, less-privileged login - meant to be handed out over the VPN (see
# `nyabox vpn`) for someone to check in on the server without holding the real admin password.
# Empty (the default) means the role doesn't exist - no password can log in as "viewer".
VIEWER_PASSWORD = os.environ.get("VIEWER_PASSWORD", "")
SECRET = (os.environ.get("SESSION_SECRET") or ADMIN_PASSWORD or "dev").encode()
COOKIE = "mediactl_session"
SESSION_DAYS = 30
BROWSE_ROOTS = ("/srv", "/mnt")
ENV_FILE = Path(os.environ.get("NYABOX_ENV_FILE", "/etc/nyabox/.env"))
DEFAULT_PASSWORD = "changeme"  # nyabox stack.sh's first-boot default - must match

qbit = QBit()
jellyfin = Jellyfin()


def _init_qbit():
    for _ in range(30):
        try:
            qbit.ensure_prefs()
            log.info("qBittorrent preferences applied (RSS auto-download on)")
            return
        except ServiceError:
            time.sleep(10)


def _retry(fn, delays, what):
    """Try fn() once, then again after each delay in `delays` if it keeps raising ServiceError.
    Returns True on success. Just a safety net for transient errors - run_startup_wizard already
    works around the one known cause of a slow/flaky first attempt (see its docstring)."""
    attempts = (0, *delays)
    for i, delay in enumerate(attempts):
        if delay:
            time.sleep(delay)
        try:
            fn()
            return True
        except ServiceError as e:
            more = i < len(attempts) - 1
            log.info("%s failed, %s: %s", what, "retrying" if more else "giving up", e)
    return False


def _init_jellyfin():
    """On a fresh Jellyfin (setup wizard not yet completed): create the admin account from
    JELLYFIN_USERNAME/JELLYFIN_PASSWORD and mint an API key, so nobody has to click through the
    wizard or paste a key in by hand. Already-set-up servers (StartupWizardCompleted) are left
    alone, as is an API key someone already set manually."""
    for _ in range(30):  # waiting for Jellyfin to be reachable at all - cheap, read-only, safe to poll
        try:
            info = jellyfin.public_info()
            break
        except ServiceError:
            time.sleep(10)
    else:
        return
    if info.get("StartupWizardCompleted"):
        return

    ok = _retry(lambda: jellyfin.run_startup_wizard(jellyfin.user, jellyfin.password),
                (5, 30), "Jellyfin startup wizard")
    if not ok:
        log.warning("Jellyfin auto-setup failed - set it up by hand instead")
        return

    if db.get_settings().get("jellyfin_api_key"):
        return
    key_holder: dict[str, str] = {}
    ok = _retry(lambda: key_holder.update(key=jellyfin.create_api_key(jellyfin.user, jellyfin.password)),
                (5,), "Jellyfin API key creation")
    if ok:
        db.set_settings({"jellyfin_api_key": key_holder["key"]})
        log.info("Jellyfin admin account + API key created automatically")
    else:
        log.warning("Jellyfin API key creation failed - add one by hand in the dashboard's Settings instead")


@asynccontextmanager
async def lifespan(_app):
    db.conn()
    # A resolve job left 'running' (or 'canceling' - a cancel request came in, but the process
    # died before the job noticed it and rolled back) means the process died mid-job rather than
    # ever finishing - back to the queue so _resolve_worker_loop picks it up again and runs it to
    # completion, same as worker.py does for encode jobs left 'running' by a crash. The job's own
    # file operations are written to tolerate being resumed from scratch like this (see
    # _resolve_group/_move_stray's "already moved by a previous attempt" checks), so simply
    # finishing the job is a safe fallback for a crash during the rare cancel-and-undo window.
    db.ex("UPDATE resolve_jobs SET status='queued' WHERE status IN ('running','canceling')")
    threading.Thread(target=_init_qbit, daemon=True).start()
    threading.Thread(target=_init_jellyfin, daemon=True).start()
    threading.Thread(target=_resolve_worker_loop, daemon=True).start()
    threading.Thread(target=_rss_watch_loop, daemon=True).start()
    yield


app = FastAPI(title="mediactl", docs_url=None, redoc_url=None, lifespan=lifespan)


# ------------------------------------------------------------------ auth
# Two roles: "admin" (everything) and "viewer" (read-only, plus the couple of additive actions
# rss_add/torrent_add allow below - see require_admin and those two handlers).
def _sign(exp: int, role: str) -> str:
    return hmac.new(SECRET, f"{exp}.{role}".encode(), hashlib.sha256).hexdigest()


def make_token(role: str) -> str:
    exp = int(time.time()) + SESSION_DAYS * 86400
    return f"{exp}.{role}.{_sign(exp, role)}"


def valid_token(tok: str | None) -> str | None:
    if not tok or tok.count(".") != 2:
        return None
    exp, role, sig = tok.split(".", 2)
    if not (exp.isdigit() and int(exp) > time.time() and role in ("admin", "viewer")):
        return None
    return role if hmac.compare_digest(sig, _sign(int(exp), role)) else None


def auth(request: Request) -> str:
    if not ADMIN_PASSWORD:
        return "admin"  # dev mode
    role = valid_token(request.cookies.get(COOKIE))
    if not role:
        raise HTTPException(401, "login required")
    return role


def require_admin(role: str = Depends(auth)) -> str:
    if role != "admin":
        raise HTTPException(403, "admin login required")
    return role


def must_change_password() -> bool:
    return DEFAULT_PASSWORD in (ADMIN_PASSWORD, qbit.password, jellyfin.password)


# A remote encode worker authenticates with the same admin password as the dashboard and the SMB
# share (see remote.py) rather than a separate credential - HTTP Basic, username is just the
# worker's self-chosen name (used to tell its claimed jobs apart from everyone else's).
worker_basic = HTTPBasic(auto_error=False)


def worker_auth(creds: HTTPBasicCredentials | None = Depends(worker_basic)) -> str:
    # Credentials checked before the feature flag, not after: an unauthenticated caller shouldn't
    # be able to learn whether remote workers are even turned on.
    if not ADMIN_PASSWORD:
        raise HTTPException(400, "set a dashboard password first - remote workers reuse it")
    if not creds or not hmac.compare_digest(creds.password, ADMIN_PASSWORD):
        time.sleep(1.5)
        raise HTTPException(401, "wrong password")
    if not db.get_settings()["remote_workers_enabled"]:
        raise HTTPException(403, "remote workers are turned off in Settings")
    return creds.username.strip() or "worker"


def hashcat_worker_auth(creds: HTTPBasicCredentials | None = Depends(worker_basic)) -> str:
    """Same credential story as worker_auth (reuse the dashboard password, HTTP Basic), but its
    own feature flag - a box might want remote encode workers without remote hashcat workers, or
    vice versa."""
    if not ADMIN_PASSWORD:
        raise HTTPException(400, "set a dashboard password first - remote workers reuse it")
    if not creds or not hmac.compare_digest(creds.password, ADMIN_PASSWORD):
        time.sleep(1.5)
        raise HTTPException(401, "wrong password")
    s = db.get_settings()
    if not s["hashcat_enabled"] or not s["hashcat_remote_workers_enabled"]:
        raise HTTPException(403, "remote hashcat workers are turned off in Settings")
    return creds.username.strip() or "worker"


def _env_write(**kv: str) -> None:
    """Persist key=value pairs into /etc/nyabox/.env, so a credential change survives a restart."""
    if not ENV_FILE.exists():
        log.warning("%s not found - credential change won't survive a restart", ENV_FILE)
        return
    out, seen = [], set()
    for line in ENV_FILE.read_text().splitlines(keepends=True):
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in kv:
            out.append(f"{key}={kv[key]}\n")
            seen.add(key)
        else:
            out.append(line)
    out += [f"{k}={v}\n" for k, v in kv.items() if k not in seen]
    ENV_FILE.write_text("".join(out))


class Login(BaseModel):
    password: str


@app.post("/api/login")
def login(body: Login, response: Response):
    role = None
    if not ADMIN_PASSWORD or hmac.compare_digest(body.password, ADMIN_PASSWORD):
        role = "admin"
    elif VIEWER_PASSWORD and hmac.compare_digest(body.password, VIEWER_PASSWORD):
        role = "viewer"
    if role:
        response.set_cookie(COOKIE, make_token(role), max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax")
        return {"ok": True, "role": role, "must_change_password": role == "admin" and must_change_password()}
    time.sleep(1.5)
    raise HTTPException(401, "wrong password")


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/account")
def account_status(role: str = Depends(auth)):
    if role != "admin":
        return {"role": role, "must_change_password": False}
    return {"role": role, "must_change_password": must_change_password(),
            "qbit_username": qbit.user, "jellyfin_username": jellyfin.user}


class ChangeCredentials(BaseModel):
    admin_password: str | None = None
    qbit_username: str | None = None
    qbit_password: str | None = None
    jellyfin_password: str | None = None
    viewer_password: str | None = None  # "" explicitly disables the viewer role; None leaves it alone


@app.post("/api/account/credentials", dependencies=[Depends(require_admin)])
def change_credentials(body: ChangeCredentials):
    global ADMIN_PASSWORD, VIEWER_PASSWORD
    changed: dict[str, str] = {}

    if body.admin_password:
        if len(body.admin_password) < 8:
            raise HTTPException(400, "dashboard password needs at least 8 characters")
        ADMIN_PASSWORD = body.admin_password
        changed["ADMIN_PASSWORD"] = ADMIN_PASSWORD

    if body.viewer_password is not None:
        if body.viewer_password and len(body.viewer_password) < 8:
            raise HTTPException(400, "viewer password needs at least 8 characters")
        if body.viewer_password and ADMIN_PASSWORD and hmac.compare_digest(body.viewer_password, ADMIN_PASSWORD):
            raise HTTPException(400, "viewer password must be different from the admin password")
        VIEWER_PASSWORD = body.viewer_password
        changed["VIEWER_PASSWORD"] = VIEWER_PASSWORD

    new_user = body.qbit_username.strip() if body.qbit_username else qbit.user
    if body.qbit_password or new_user != qbit.user:
        new_pw = body.qbit_password or qbit.password
        if len(new_pw) < 6:
            raise HTTPException(400, "qBittorrent needs at least 6 characters")
        if not new_user:
            raise HTTPException(400, "qBittorrent username can't be empty")
        try:
            qbit.set_preferences({"web_ui_username": new_user, "web_ui_password": new_pw})
        except ServiceError as e:
            raise HTTPException(502, str(e)) from e
        qbit.user, qbit.password = new_user, new_pw
        changed["QBIT_USERNAME"] = new_user
        changed["QBIT_PASSWORD"] = new_pw

    if body.jellyfin_password:
        if len(body.jellyfin_password) < 8:
            raise HTTPException(400, "Jellyfin needs at least 8 characters")
        try:
            jellyfin.change_password(jellyfin.user, jellyfin.password, body.jellyfin_password)
        except ServiceError as e:
            raise HTTPException(502, str(e)) from e
        jellyfin.password = body.jellyfin_password
        changed["JELLYFIN_PASSWORD"] = jellyfin.password

    if changed:
        _env_write(**changed)
    return {"ok": True, "must_change_password": must_change_password()}


@app.get("/api/health")
def health():
    return {"ok": True}


def _svc(fn) -> Any:
    try:
        return fn()
    except ServiceError as e:
        raise HTTPException(502, str(e)) from e


# ------------------------------------------------------------------ overview
@app.get("/api/overview", dependencies=[Depends(auth)])
def overview():
    s = db.get_settings()
    snap = system.snapshot(s["library_roots"])
    snap["hostname"] = os.environ.get("HOST_NAME") or snap["hostname"]
    services = {}
    try:
        info = jellyfin.public_info()
        services["jellyfin"] = {"ok": True, "version": info.get("Version")}
    except ServiceError as e:
        services["jellyfin"] = {"ok": False, "error": str(e)}
    try:
        services["qbittorrent"] = {"ok": True, "version": qbit.version()}
    except ServiceError as e:
        services["qbittorrent"] = {"ok": False, "error": str(e)}
    worker = db.get_state("worker", {}) or {}
    services["worker"] = {"ok": time.time() - worker.get("heartbeat", 0) < 120, "blocked": worker.get("blocked")}

    counts = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
    running = db.q1("SELECT * FROM jobs WHERE status IN ('running','paused','canceling') ORDER BY started DESC LIMIT 1")
    saved = db.q1("SELECT COALESCE(SUM(size_before-size_after),0) s, COUNT(*) n FROM jobs WHERE status='done'")
    ratio = savings_ratio()
    candidates = [r for r in db.q("SELECT * FROM files") if is_candidate(r, s)]
    candidate_size = sum(r["size"] or 0 for r in candidates)
    stats = {
        "library_size": db.q1("SELECT COALESCE(SUM(size),0) s FROM files")["s"],
        "saved_bytes": saved["s"], "saved_count": saved["n"],
        "potential_bytes": candidate_size * ratio, "potential_count": len(candidates),
        "savings_ratio": ratio,
    }
    try:
        torrents = qbit.torrents()
        tstats = {"total": len(torrents),
                  "downloading": sum(1 for t in torrents if t["state"] in ("downloading", "metaDL", "forcedDL", "stalledDL")),
                  "dl_rate": sum(t.get("dlspeed", 0) for t in torrents),
                  "up_rate": sum(t.get("upspeed", 0) for t in torrents)}
    except ServiceError:
        tstats = None
    dup_groups = db.q1("SELECT COUNT(*) n FROM dup_groups")["n"]
    hashcat_overview = None
    if s["hashcat_enabled"]:
        hashcat_overview = {
            "running": db.q1("SELECT * FROM hashcat_jobs WHERE status IN ('running','paused') "
                              "ORDER BY started DESC LIMIT 1"),
            "queued": db.q1("SELECT COUNT(*) n FROM hashcat_jobs WHERE status='queued'")["n"],
            "cracked_total": db.q1("SELECT COUNT(*) n FROM hashcat_results")["n"],
        }
    return {
        "system": snap, "services": services,
        "streams": jellyfin.sessions(s["jellyfin_api_key"]), "has_jellyfin_key": bool(s["jellyfin_api_key"]),
        "queue": counts, "running": running, "saved": saved, "stats": stats, "torrents": tstats,
        "scan": db.get_state("scan", {}), "last_scan": db.get_state("last_scan", 0),
        "encoding_paused": db.get_state("encoding_paused", False),
        "smart": db.get_state("smart", []),
        "dedup": {"groups": dup_groups, "last_scan": db.get_state("last_dedup_scan", 0),
                  "scan": db.get_state("dedup_scan", {})},
        "hashcat": hashcat_overview,
        "live": os.path.isdir("/run/archiso") or os.environ.get("LIVE") == "1",
        "ports": {"jellyfin": os.environ.get("JELLYFIN_PORT", "8096"),
                  "qbittorrent": os.environ.get("QBIT_WEBUI_PORT", "8080")},
    }


# ------------------------------------------------------------------ library
@app.get("/api/library", dependencies=[Depends(auth)])
def library(filter: str = "candidates", search: str = "", offset: int = 0, limit: int = 200):
    s = db.get_settings()
    rows = db.q("SELECT * FROM files ORDER BY path")
    if search:
        needle = search.lower()
        rows = [r for r in rows if needle in r["path"].lower()]
    if filter == "candidates":
        rows = [r for r in rows if is_candidate(r, s)]
    elif filter == "hevc":
        rows = [r for r in rows if r["codec"] in s["skip_codecs"]]
    elif filter == "errors":
        rows = [r for r in rows if r["error"]]
    active = {r["path"]: r["status"] for r in db.q(
        "SELECT path, status FROM jobs WHERE status IN ('queued','running','paused','canceling')")}
    for r in rows:
        r["job"] = active.get(r["path"])
        if not r["note"] and not r["error"] and r["codec"] not in s["skip_codecs"] and is_already_efficient(r, s):
            r["note"] = "already efficient"
    total_size = sum(r["size"] or 0 for r in rows)
    all_rows = db.q1("SELECT COUNT(*) n, COALESCE(SUM(size),0) s FROM files")
    by_codec = db.q("SELECT codec, COUNT(*) n, COALESCE(SUM(size),0) s FROM files GROUP BY codec ORDER BY s DESC")
    return {"rows": rows[offset:offset + limit], "count": len(rows), "size": total_size,
            "library": all_rows, "by_codec": by_codec, "scan": db.get_state("scan", {}),
            "last_scan": db.get_state("last_scan", 0), "savings_ratio": savings_ratio()}


@app.get("/api/scan", dependencies=[Depends(auth)])
def scan_state():
    return {"scan": db.get_state("scan", {}), "last_scan": db.get_state("last_scan", 0)}


@app.post("/api/library/scan", dependencies=[Depends(require_admin)])
def request_scan():
    db.set_state("scan_requested", True)
    return {"ok": True}


class QueueReq(BaseModel):
    paths: list[str] = []
    all_candidates: bool = False
    priority: int = 0


@app.post("/api/queue", dependencies=[Depends(require_admin)])
def queue(req: QueueReq):
    paths = req.paths
    if req.all_candidates:
        s = db.get_settings()
        paths = [r["path"] for r in db.q("SELECT * FROM files ORDER BY size DESC") if is_candidate(r, s)]
    known = {r["path"] for r in db.q("SELECT path FROM files")}
    paths = [p for p in paths if p in known]
    return {"added": queue_paths(paths, req.priority)}


# ------------------------------------------------------------------ jobs
@app.get("/api/jobs", dependencies=[Depends(auth)])
def jobs(queued_offset: int = 0, queued_limit: int = 100, root: str | None = None):
    # running/paused/canceling is normally at most one job (the worker does them one at a time) -
    # always return it in full. "queued" can be thousands long though, so that part is paginated;
    # rendering all of them as one giant list is what made the dashboard painful to scroll. `root`
    # optionally scopes the paginated list to one library root/drive (see queued_by_root below).
    running = db.q("SELECT * FROM jobs WHERE status IN ('running','paused','canceling') ORDER BY priority DESC, id")
    where, params = "status='queued'", []
    if root:
        where += " AND path LIKE ? || '/%'"
        params.append(root.rstrip("/"))
    queued_total = db.q1(f"SELECT COUNT(*) n FROM jobs WHERE {where}", params)["n"]
    queued = db.q(f"SELECT * FROM jobs WHERE {where} ORDER BY priority DESC, id LIMIT ? OFFSET ?",
                  (*params, queued_limit, queued_offset))

    # Per-drive breakdown so the queue can be grouped/collapsed instead of one long list, and so a
    # single drive's jobs can be bulk-prioritized (e.g. to free up space on it). `priority` is the
    # highest priority among that drive's queued jobs - whichever drive has the overall highest is
    # what the worker (ORDER BY priority DESC, id) will actually pick from next.
    roots = db.get_settings()["library_roots"]
    queued_by_root, accounted = [], 0
    for r in roots:
        row = db.q1("SELECT COUNT(*) n, COALESCE(MAX(priority),0) p FROM jobs WHERE status='queued' AND path LIKE ? || '/%'",
                    (r.rstrip("/"),))
        if row["n"]:
            queued_by_root.append({"root": r, "count": row["n"], "priority": row["p"]})
            accounted += row["n"]
    all_queued = db.q1("SELECT COUNT(*) n FROM jobs WHERE status='queued'")["n"]
    if all_queued > accounted:
        queued_by_root.append({"root": None, "count": all_queued - accounted, "priority": 0})

    history = db.q("SELECT * FROM jobs WHERE status IN ('done','failed','canceled','skipped') ORDER BY finished DESC LIMIT 100")
    worker = db.get_state("worker", {}) or {}
    return {"running": running, "queued": queued, "queued_total": queued_total, "queued_by_root": queued_by_root,
            "history": history, "library_roots": roots,
            "blocked": worker.get("blocked"), "encoding_paused": db.get_state("encoding_paused", False)}


@app.delete("/api/jobs/queued", dependencies=[Depends(require_admin)])
def cancel_all_queued():
    # db.ex()'s return value is lastrowid-or-rowcount - meaningless here (lastrowid isn't touched
    # by UPDATE, so it'd just be whatever stale value an earlier INSERT on this connection left
    # behind). Count first, then update, same number either way since the WHERE clause is identical.
    n = db.q1("SELECT COUNT(*) n FROM jobs WHERE status='queued'")["n"]
    db.ex("UPDATE jobs SET status='canceled', finished=? WHERE status='queued'", (time.time(),))
    return {"canceled": n}


@app.post("/api/jobs/{jid}/cancel", dependencies=[Depends(require_admin)])
def cancel_job(jid: int):
    j = db.q1("SELECT status FROM jobs WHERE id=?", (jid,))
    if not j:
        raise HTTPException(404)
    if j["status"] == "queued":
        db.ex("UPDATE jobs SET status='canceled', finished=? WHERE id=?", (time.time(), jid))
    elif j["status"] in ("running", "paused"):
        db.ex("UPDATE jobs SET status='canceling' WHERE id=?", (jid,))
    return {"ok": True}


@app.post("/api/jobs/{jid}/retry", dependencies=[Depends(require_admin)])
def retry_job(jid: int):
    j = db.q1("SELECT path FROM jobs WHERE id=?", (jid,))
    if not j:
        raise HTTPException(404)
    db.ex("UPDATE files SET note=NULL WHERE path=?", (j["path"],))
    return {"added": queue_paths([j["path"]], priority=1)}


@app.post("/api/jobs/{jid}/top", dependencies=[Depends(require_admin)])
def top_job(jid: int):
    top = db.q1("SELECT COALESCE(MAX(priority),0) p FROM jobs WHERE status='queued'")["p"]
    db.ex("UPDATE jobs SET priority=? WHERE id=? AND status='queued'", (top + 1, jid))
    return {"ok": True}


class PrioritizeRootReq(BaseModel):
    root: str


@app.post("/api/jobs/queued/prioritize-root", dependencies=[Depends(require_admin)])
def prioritize_root(req: PrioritizeRootReq):
    """Bump every queued job under one library root/drive above everything else - e.g. to free up
    space on that drive first - by giving them all one shared priority above the current max."""
    if req.root not in db.get_settings()["library_roots"]:
        raise HTTPException(400, "unknown library root")
    root = req.root.rstrip("/")
    top = db.q1("SELECT COALESCE(MAX(priority),0) p FROM jobs WHERE status='queued'")["p"]
    n = db.q1("SELECT COUNT(*) n FROM jobs WHERE status='queued' AND path LIKE ? || '/%'", (root,))["n"]
    db.ex("UPDATE jobs SET priority=? WHERE status='queued' AND path LIKE ? || '/%'", (top + 1, root))
    return {"prioritized": n}


@app.delete("/api/jobs/history", dependencies=[Depends(require_admin)])
def clear_history(status: str | None = None):
    """Clears the encode history. `status`, if given, scopes this to just that one status (e.g.
    "failed", to clear out a pile of stale failures without also losing 'done' history - see
    dismiss_job below, which protects 'done' the same way for a single row); omitted, this keeps
    its original behavior of clearing everything, 'done' included."""
    if status is not None and status not in ("done", "failed", "canceled", "skipped"):
        raise HTTPException(400, "unknown status")
    if status is None:
        db.ex("DELETE FROM jobs WHERE status IN ('done','failed','canceled','skipped')")
    else:
        db.ex("DELETE FROM jobs WHERE status=?", (status,))
    return {"ok": True}


@app.delete("/api/jobs/{jid}", dependencies=[Depends(require_admin)])
def dismiss_job(jid: int):
    """Removes one history row - failed/canceled/skipped only. 'done' is refused (unlike the bulk
    clear_history above) since it's what the Overview page's Storage savings total and
    savings_ratio() are actually computed from; a single stale failure shouldn't need the blunter
    "clear everything" button just to go away."""
    j = db.q1("SELECT status FROM jobs WHERE id=?", (jid,))
    if not j:
        raise HTTPException(404)
    if j["status"] not in ("failed", "canceled", "skipped"):
        raise HTTPException(409, "only a failed/canceled/skipped job can be dismissed this way")
    db.ex("DELETE FROM jobs WHERE id=?", (jid,))
    return {"ok": True}


# ------------------------------------------------------------------ hashcat
@app.get("/api/hashcat/devices", dependencies=[Depends(auth)])
def hashcat_devices():
    # `hashcat -I` has to run in the worker container, not here - /dev/dri (so OpenCL can see the
    # GPU) is only passed through to worker (see stack.sh's gpu.yaml), never to web. The worker
    # detects its own devices and stores them in the "worker" state (see worker.py), same as its
    # heartbeat; this just reads that back.
    devices = db.get_state("worker", {}).get("devices") or []
    return {"devices": devices, "has_gpu": any(d["type"] == "GPU" for d in devices)}


@app.get("/api/hashcat/algorithms", dependencies=[Depends(auth)])
def hashcat_algorithms():
    return {"algorithms": [{"mode": m, "name": n} for m, n in hashcat.ALGORITHMS]}


@app.get("/api/hashcat/wordlists", dependencies=[Depends(auth)])
def hashcat_wordlists():
    s = db.get_settings()

    def listing(d: str) -> list[str]:
        try:
            return sorted(e.name for e in os.scandir(d) if e.is_file() and not e.name.startswith("."))
        except OSError:
            return []
    return {"wordlists": listing(s["hashcat_wordlists_dir"]), "rules": listing(s["hashcat_rules_dir"])}


class WordlistDownloadReq(BaseModel):
    url: str
    filename: str = ""


@app.post("/api/hashcat/wordlists/download", dependencies=[Depends(require_admin)])
def download_wordlist(req: WordlistDownloadReq):
    """Queues a URL (e.g. a weakpass.com direct link) for the worker to pull into
    hashcat_wordlists_dir in the background - see wordlist_dl.py. A compressed download is kept
    exactly as it arrives; hashcat.py reads it through a pipe when a job actually uses it, so there
    is no separate "decompress" step anywhere in this flow.

    A magnet link, or a URL to a .torrent file, goes through qBittorrent instead (already on this
    box for media downloads, so no reason to reimplement its progress/resume/multi-file handling
    here) - same destination folder, but tracked on the Downloads page rather than this one."""
    url = req.url.strip()
    wl_dir = db.get_settings()["hashcat_wordlists_dir"]
    if url.startswith("magnet:") or url.lower().split("?", 1)[0].endswith(".torrent"):
        _ensure_dir(wl_dir)
        _svc(lambda: qbit.add_magnet(url, wl_dir))
        return {"torrent": True}
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(400, "paste a direct download link, a magnet link, or a .torrent URL")
    name = req.filename.strip() or url.rsplit("/", 1)[-1].split("?", 1)[0]
    name = os.path.basename(name)
    if not name or "/" in name or name.startswith("."):
        raise HTTPException(400, "couldn't work out a filename - set one explicitly")
    # Rather than overwrite (or collide mid-download with) an existing file of the same name.
    base, ext = os.path.splitext(name)
    candidate, n = name, 1
    existing = {e.name for e in os.scandir(wl_dir)} if os.path.isdir(wl_dir) else set()
    while candidate in existing or (candidate + ".part") in existing:
        n += 1
        candidate = f"{base} ({n}){ext}"
    rid = db.ex("INSERT INTO wordlist_downloads(url, filename, created) VALUES(?,?,?)",
                (url, candidate, time.time()))
    return {"id": rid, "filename": candidate}


@app.get("/api/hashcat/wordlists/downloads", dependencies=[Depends(auth)])
def list_wordlist_downloads():
    return {"downloads": db.q("SELECT * FROM wordlist_downloads ORDER BY id DESC LIMIT 100")}


@app.post("/api/hashcat/wordlists/downloads/{did}/cancel", dependencies=[Depends(require_admin)])
def cancel_wordlist_download(did: int):
    row = db.q1("SELECT status FROM wordlist_downloads WHERE id=?", (did,))
    if not row:
        raise HTTPException(404)
    if row["status"] == "queued":
        db.ex("UPDATE wordlist_downloads SET status='canceled', finished=? WHERE id=?", (time.time(), did))
    elif row["status"] == "downloading":
        db.ex("UPDATE wordlist_downloads SET status='canceling' WHERE id=?", (did,))
    return {"ok": True}


@app.delete("/api/hashcat/wordlists/downloads/{did}", dependencies=[Depends(require_admin)])
def delete_wordlist_download(did: int):
    row = db.q1("SELECT status FROM wordlist_downloads WHERE id=?", (did,))
    if not row:
        raise HTTPException(404)
    if row["status"] in ("queued", "downloading", "canceling"):
        raise HTTPException(409, "cancel it first")
    db.ex("DELETE FROM wordlist_downloads WHERE id=?", (did,))
    return {"ok": True}


@app.get("/api/hashcat/jobs", dependencies=[Depends(auth)])
def hashcat_jobs():
    running = db.q("SELECT * FROM hashcat_jobs WHERE status IN ('running','paused','canceling') "
                   "ORDER BY priority DESC, id")
    queued = db.q("SELECT * FROM hashcat_jobs WHERE status='queued' ORDER BY priority DESC, id")
    history = db.q("SELECT * FROM hashcat_jobs WHERE status IN ('done','failed','canceled') "
                   "ORDER BY finished DESC LIMIT 100")
    return {"running": running, "queued": queued, "history": history}


class HashcatJobReq(BaseModel):
    name: str = ""
    hash_mode: int
    attack_mode: int = 0
    hashes: str
    wordlist: str | None = None
    wordlist2: str | None = None
    rules: str | None = None
    mask: str | None = None
    username: bool = False
    device_mode: str = "auto"
    extra_args: str = ""
    priority: int = 0


def _validate_hashcat_job(req: HashcatJobReq) -> list[str]:
    """Shared by create and edit - raises the same 400s either way, returns the cleaned hash
    lines (one per line, blanks dropped) for the caller to join back into a single string."""
    if req.attack_mode not in hashcat.ATTACK_MODES:
        raise HTTPException(400, "unknown attack mode")
    if req.device_mode not in ("auto", "cpu", "gpu"):
        raise HTTPException(400, "device_mode must be auto, cpu or gpu")
    lines = [h.strip() for h in req.hashes.splitlines() if h.strip()]
    if not lines:
        raise HTTPException(400, "at least one hash is required")
    if req.attack_mode in hashcat.NEEDS_WORDLIST and not req.wordlist:
        raise HTTPException(400, "this attack mode needs a wordlist")
    if req.attack_mode in hashcat.NEEDS_WORDLIST2 and not req.wordlist2:
        raise HTTPException(400, "combinator mode needs a second wordlist")
    if req.attack_mode in hashcat.NEEDS_MASK and not req.mask:
        raise HTTPException(400, "this attack mode needs a mask")
    # A compressed wordlist is streamed through a pipe that only ever reads start-to-finish (see
    # hashcat.py's _prepared_wordlist) - fine for a job run whole by one worker, but a distributed
    # job's --skip/--limit slices need to seek within the file, which a pipe can't do.
    compressed = [p for p in (req.wordlist, req.wordlist2)
                  if p and Path(p).suffix.lower() in hashcat.COMPRESSED_EXTS]
    if compressed and db.get_settings()["hashcat_remote_workers_enabled"]:
        raise HTTPException(400, "a compressed wordlist can't be used with remote workers enabled "
                                  "- turn those off for this job, or decompress the wordlist first")
    return lines


@app.post("/api/hashcat/jobs", dependencies=[Depends(require_admin)])
def create_hashcat_job(req: HashcatJobReq):
    lines = _validate_hashcat_job(req)
    jid = db.ex(
        "INSERT INTO hashcat_jobs(name, hash_mode, attack_mode, hashes, wordlist, wordlist2, rules, "
        "mask, username, device_mode, extra_args, priority, total_hashes, created) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (req.name, req.hash_mode, req.attack_mode, "\n".join(lines), req.wordlist, req.wordlist2,
         req.rules, req.mask, int(req.username), req.device_mode, req.extra_args, req.priority,
         len(lines), time.time()))
    return {"id": jid}


@app.put("/api/hashcat/jobs/{jid}", dependencies=[Depends(require_admin)])
def edit_hashcat_job(jid: int, req: HashcatJobReq):
    """Queued (or already finished) jobs only - a running/paused/canceling one owns a live
    hashcat process and in-flight slice leases that an edit underneath it would just orphan.
    Rewrites the row in place rather than delete+recreate so its id (and any link to it) survives,
    and clears its old results/slices since they belong to whatever hashes/keyspace it had before -
    a distributed job's keyspace is only ever planned once (see remote_hashcat._plan_slices), so an
    edit has to reset it to NULL to let that happen again against the new attack config."""
    j = db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))
    if not j:
        raise HTTPException(404)
    if j["status"] in ("running", "paused", "canceling"):
        raise HTTPException(409, "stop the job before editing it")
    lines = _validate_hashcat_job(req)
    db.ex("DELETE FROM hashcat_results WHERE job_id=?", (jid,))
    db.ex("DELETE FROM hashcat_slices WHERE job_id=?", (jid,))
    db.ex(
        "UPDATE hashcat_jobs SET name=?, hash_mode=?, attack_mode=?, hashes=?, wordlist=?, wordlist2=?, "
        "rules=?, mask=?, username=?, device_mode=?, extra_args=?, priority=?, total_hashes=?, "
        "status='queued', progress=0, speed=NULL, eta=NULL, cracked_count=0, devices_json=NULL, "
        "keyspace=NULL, message=NULL, created=?, started=NULL, finished=NULL WHERE id=?",
        (req.name, req.hash_mode, req.attack_mode, "\n".join(lines), req.wordlist, req.wordlist2,
         req.rules, req.mask, int(req.username), req.device_mode, req.extra_args, req.priority,
         len(lines), time.time(), jid))
    return {"ok": True}


@app.get("/api/hashcat/jobs/{jid}", dependencies=[Depends(auth)])
def hashcat_job(jid: int):
    job = db.q1("SELECT * FROM hashcat_jobs WHERE id=?", (jid,))
    if not job:
        raise HTTPException(404)
    results = db.q("SELECT hash, plaintext, cracked FROM hashcat_results WHERE job_id=? ORDER BY id", (jid,))
    return {"job": job, "results": results}


@app.post("/api/hashcat/jobs/{jid}/cancel", dependencies=[Depends(require_admin)])
def cancel_hashcat_job(jid: int):
    j = db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))
    if not j:
        raise HTTPException(404)
    if j["status"] == "queued":
        db.ex("UPDATE hashcat_jobs SET status='canceled', finished=? WHERE id=?", (time.time(), jid))
    elif j["status"] in ("running", "paused"):
        db.ex("UPDATE hashcat_jobs SET status='canceling' WHERE id=?", (jid,))
        # Only a distributed job (one with hashcat_slices rows) needs the extra nudge below - a
        # plain single-machine one is finished off by hashcat.run_job noticing 'canceling' on its
        # own very next poll, same as before remote hashcat workers existed.
        if db.q1("SELECT 1 FROM hashcat_slices WHERE job_id=?", (jid,)):
            remote_hashcat.cancel_job(jid)
    return {"ok": True}


@app.delete("/api/hashcat/jobs/{jid}", dependencies=[Depends(require_admin)])
def delete_hashcat_job(jid: int):
    j = db.q1("SELECT status FROM hashcat_jobs WHERE id=?", (jid,))
    if not j:
        raise HTTPException(404)
    if j["status"] in ("running", "paused", "canceling"):
        raise HTTPException(409, "cancel the job before deleting it")
    db.ex("DELETE FROM hashcat_results WHERE job_id=?", (jid,))
    db.ex("DELETE FROM hashcat_slices WHERE job_id=?", (jid,))
    db.ex("DELETE FROM hashcat_jobs WHERE id=?", (jid,))
    return {"ok": True}


class PauseReq(BaseModel):
    paused: bool


@app.post("/api/encoding/pause", dependencies=[Depends(require_admin)])
def pause_encoding(req: PauseReq):
    db.set_state("encoding_paused", req.paused)
    return {"ok": True}


class BenchmarkReq(BaseModel):
    path: str


@app.post("/api/benchmark", dependencies=[Depends(require_admin)])
def request_benchmark(req: BenchmarkReq):
    if not os.path.isfile(req.path):
        raise HTTPException(400, "file not found")
    db.set_state("benchmark", {"running": True, "path": req.path})
    db.set_state("benchmark_requested", req.path)
    return {"ok": True}


@app.get("/api/benchmark", dependencies=[Depends(auth)])
def benchmark_status():
    return db.get_state("benchmark", {})


# ------------------------------------------------------------------ power (off/reboot/update)
# This container can't power the host or replace itself - no CAP_SYS_BOOT, own mount/pid namespace.
# So, same pattern as storage.py: write the requested action into a file bind-mounted from the
# host (see compose.yaml); nyabox-power-watch.path notices and runs it as root for real.
POWER_REQUEST_FILE = Path(os.environ.get("NYABOX_POWER_REQUEST", "/etc/nyabox/power-request"))
POWER_ACTIONS = ("poweroff", "reboot", "update")


class PowerReq(BaseModel):
    action: str


@app.post("/api/power", dependencies=[Depends(require_admin)])
def request_power(req: PowerReq):
    if req.action not in POWER_ACTIONS:
        raise HTTPException(400, "action must be poweroff, reboot or update")
    if not POWER_REQUEST_FILE.exists():
        raise HTTPException(503, "not available on this system (needs nyabox-power-watch.path - try nyabox self-update)")
    if req.action == "update":
        db.set_state("update", {"running": True, "started": time.time()})
    POWER_REQUEST_FILE.write_text(req.action)
    return {"ok": True}


@app.get("/api/update", dependencies=[Depends(auth)])
def update_status():
    return db.get_state("update", {})


# ------------------------------------------------------------------ trash
@app.get("/api/trash", dependencies=[Depends(auth)])
def trash():
    s = db.get_settings()
    rows = db.q("SELECT * FROM trash ORDER BY created DESC")
    for r in rows:
        r["expires"] = r["created"] + s["keep_originals_days"] * 86400
    return {"rows": rows, "size": sum(r["size"] or 0 for r in rows)}


@app.post("/api/trash/{tid}/restore", dependencies=[Depends(require_admin)])
def trash_restore(tid: int):
    try:
        return {"restored": restore_from_trash(tid)}
    except (EncodeError, OSError) as e:
        raise HTTPException(400, str(e)) from e


@app.delete("/api/trash/{tid}", dependencies=[Depends(require_admin)])
def trash_delete(tid: int):
    r = db.q1("SELECT * FROM trash WHERE id=?", (tid,))
    if not r:
        raise HTTPException(404)
    if os.path.exists(r["trash_path"]):
        os.remove(r["trash_path"])
    db.ex("DELETE FROM trash WHERE id=?", (tid,))
    return {"ok": True}


class TrashBatchReq(BaseModel):
    ids: list[int]


@app.post("/api/trash/restore-batch", dependencies=[Depends(require_admin)])
def trash_restore_batch(req: TrashBatchReq):
    ok, failed = [], []
    for tid in req.ids:
        try:
            ok.append(restore_from_trash(tid))
        except (EncodeError, OSError) as e:
            failed.append({"id": tid, "error": str(e)})
    return {"restored": ok, "failed": failed}


@app.post("/api/trash/delete-batch", dependencies=[Depends(require_admin)])
def trash_delete_batch(req: TrashBatchReq):
    deleted, failed = 0, []
    for tid in req.ids:
        r = db.q1("SELECT * FROM trash WHERE id=?", (tid,))
        if not r:
            continue
        try:
            if os.path.exists(r["trash_path"]):
                os.remove(r["trash_path"])
            db.ex("DELETE FROM trash WHERE id=?", (tid,))
            deleted += 1
        except OSError as e:
            failed.append({"id": tid, "error": str(e)})
    return {"deleted": deleted, "failed": failed}


def _excluded_dirs(settings: dict | None = None) -> list[str]:
    return (settings or db.get_settings()).get("dedup_excluded_dirs", [])


def _group_touches_excluded(paths: list[str], excluded: list[str]) -> bool:
    return any(under_excluded_dir(p, excluded) for p in paths)


# ------------------------------------------------------------------ duplicates
@app.get("/api/duplicates", dependencies=[Depends(auth)])
def duplicates():
    excluded = _excluded_dirs()
    groups = db.q("SELECT * FROM dup_groups ORDER BY id")
    out = []
    for g in groups:
        members = db.q("SELECT path FROM dup_members WHERE group_id=? ORDER BY path", (g["id"],))
        if _group_touches_excluded([m["path"] for m in members], excluded):
            continue  # excluded from deduping - hidden until the directory is un-excluded
        files = [f for m in members if (f := db.q1("SELECT * FROM files WHERE path=?", (m["path"],)))]
        if len(files) < 2:
            continue  # a member vanished since the scan (moved/deleted outside the dashboard)
        # Byte-identical copies have no quality difference to recommend between - only meaningful
        # once files can actually differ (name/visual matches).
        recommended = recommend_best(files) if g["kind"] != "exact" else None
        out.append({"id": g["id"], "kind": g["kind"], "confidence": g["confidence"], "files": files,
                    "recommended_path": recommended})
    return {"groups": out, "last_scan": db.get_state("last_dedup_scan", 0), "excluded_dirs": excluded}


@app.post("/api/duplicates/scan", dependencies=[Depends(require_admin)])
def request_duplicate_scan():
    db.set_state("dedup_scan_requested", True)
    return {"ok": True}


@app.get("/api/duplicates/scan-status", dependencies=[Depends(auth)])
def duplicate_scan_status():
    return db.get_state("dedup_scan", {})


class ResolveCanceled(Exception):
    """Raised from inside _resolve_group/_move_stray once a cancel request is noticed and the
    rollback of whatever that job had already done has run. `unrecoverable` lists any member
    that could not be put back (its original was permanently deleted rather than trashed, because
    keep_originals_days is 0) - the rest of the rollback still happens, this is just surfaced in
    the job's final message so it's never silently incomplete. `errors` lists any individual
    rollback step that itself raised, for the same reason."""

    def __init__(self, unrecoverable: list[str] | None = None, errors: list[str] | None = None):
        super().__init__("canceled")
        self.unrecoverable = unrecoverable or []
        self.errors = errors or []


def _set_resolve_step(job_id: int | None, text: str) -> None:
    if job_id is not None:
        db.ex("UPDATE resolve_jobs SET step=? WHERE id=?", (text, job_id))


def _is_canceling(job_id: int | None) -> bool:
    if job_id is None:
        return False
    row = db.q1("SELECT status FROM resolve_jobs WHERE id=?", (job_id,))
    return bool(row) and row["status"] == "canceling"


def _trash_undo(trashed_path: str | None, unrecoverable: list[str], original_path: str, undo: list) -> None:
    """Called right after move_to_trash(original_path, ...) returns `trashed_path`. Queues an
    undo step that restores it if it's recoverable (trashed, not permanently deleted outright -
    see move_to_trash's own keep_originals_days<=0 branch)."""
    if not trashed_path:
        unrecoverable.append(original_path)
        return
    row = db.q1("SELECT id FROM trash WHERE trash_path=?", (trashed_path,))
    if not row:
        unrecoverable.append(original_path)
        return
    undo.append(lambda tid=row["id"]: restore_from_trash(tid))


def _rollback(undo: list) -> list[str]:
    """Undoes a job's completed steps in reverse order, best-effort - one step failing to undo
    (e.g. the disk filled up, or something external already moved a file back) must never stop the
    rest of the rollback from still trying."""
    errors = []
    for step in reversed(undo):
        try:
            step()
        except Exception as e:  # noqa: BLE001 - one bad rollback step must never abort the rest
            log.exception("resolve-job rollback step failed")
            errors.append(str(e)[:200])
    return errors


def _resolve_group(group_id: int, keep_path: str, target_path: str,
                    job_id: int | None = None, cancel_check=None) -> None:
    """Keeps `keep_path`'s content at `target_path` (moving it there first if they differ) and
    trashes every other member of the group - carrying subtitles along rather than leaving them
    behind: each discarded member's embedded MKV subtitle tracks are merged into the kept file
    first (skipping any that are already there, byte-for-byte), and every member's external
    sidecar subtitle file follows its content to wherever it ends up. Shared by the single-group
    and group-of-groups (folder-pair) resolve endpoints below.

    `cancel_check`, if given, is polled between members (the natural checkpoint: each one is
    either fully processed or not touched at all) and raises ResolveCanceled, after undoing every
    completed step, the moment it reports a cancel request. Merging subtitle tracks is never
    undone - it only ever *adds* tracks to the kept file via a stream copy, never removing or
    overwriting anything, so there's nothing destructive about it to roll back."""
    members = [r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (group_id,))]
    if not members:
        raise HTTPException(404)
    if keep_path not in members:
        raise HTTPException(400, "keep_path isn't a member of this group")
    if target_path not in members:
        raise HTTPException(400, "target_path isn't a member of this group")
    # A file is only ever matched as a duplicate candidate while it's NOT queued/encoding (see
    # dedup.busy_paths) - but this job can run well after that scan, long enough for someone to
    # have queued one of these very files for encoding in the meantime. Re-checking right before
    # actually touching anything closes that gap: better a clean, retryable failure here than a
    # resolve and an encode both acting on the same file at once.
    busy = busy_paths() & set(members)
    if busy:
        names = ", ".join(os.path.basename(p) for p in sorted(busy))
        raise HTTPException(409, f"{names} queued or encoding right now - try again once that's done")

    settings = db.get_settings()
    # Re-checked here for the same reason as the busy check above: a directory could have been
    # excluded from deduping sometime between this job being enqueued and actually running.
    excluded = _excluded_dirs(settings)
    if _group_touches_excluded(members, excluded):
        raise HTTPException(409, "this directory is excluded from deduping")

    undo: list = []
    unrecoverable: list[str] = []

    def checkpoint() -> None:
        if cancel_check and cancel_check():
            errors = _rollback(undo)
            raise ResolveCanceled(list(unrecoverable), errors)

    checkpoint()
    if target_path != keep_path:
        if os.path.exists(keep_path):
            # Whatever currently sits AT target_path is itself a member being discarded in favor
            # of keep_path's content - fold its embedded subtitle tracks in and trash it like any
            # other duplicate first. Doing this after the move instead (as a plain "other member")
            # would mean shutil.move has already overwritten it with keep_path's content, so
            # move_to_trash would trash the file we just moved in rather than the one actually
            # being discarded, and the UPDATE below would collide with target_path's still-live
            # files row (UNIQUE constraint on path). Its own sidecar subtitle, unlike keep_path's,
            # needs no relocating: target_path's directory IS the final destination, so it's
            # already exactly where it belongs.
            _set_resolve_step(job_id, f"merging subtitles from {os.path.basename(target_path)}")
            merge_missing_subtitles(keep_path, target_path)
            _set_resolve_step(job_id, f"moving {os.path.basename(target_path)} to kept originals")
            trashed = move_to_trash(target_path, settings, kind="dedup", peer_path=target_path)
            _trash_undo(trashed, unrecoverable, target_path, undo)
            db.ex("DELETE FROM files WHERE path=?", (target_path,))

            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            _set_resolve_step(job_id, f"relocating subtitles for {os.path.basename(keep_path)}")
            relocate_subtitles(keep_path, target_path, undo)
            _set_resolve_step(job_id, f"moving {os.path.basename(keep_path)}")
            shutil.move(keep_path, target_path)
            undo.append(lambda kp=keep_path, tp=target_path: shutil.move(tp, kp))
        # else: keep_path is already gone, meaning this swap already completed in a previous
        # attempt at this same job (e.g. the process was interrupted right after the move, before
        # it could update the files/dup_* rows below) - this job runs on a background queue
        # precisely so an interruption never lands here mid-move, but resuming cleanly rather than
        # trying to re-move a file that isn't there anymore costs nothing and closes the one gap
        # that would otherwise remain.
        db.ex("UPDATE files SET path=? WHERE path=?", (target_path, keep_path))
        undo.append(lambda kp=keep_path, tp=target_path: db.ex("UPDATE files SET path=? WHERE path=?", (kp, tp)))
    for p in members:
        if p in (keep_path, target_path):
            continue
        checkpoint()
        if os.path.exists(p):
            _set_resolve_step(job_id, f"merging subtitles from {os.path.basename(p)}")
            merge_missing_subtitles(target_path, p)
            _set_resolve_step(job_id, f"relocating subtitles for {os.path.basename(p)}")
            relocate_subtitles(p, target_path, undo)
            _set_resolve_step(job_id, f"moving {os.path.basename(p)} to kept originals")
            trashed = move_to_trash(p, settings, kind="dedup", peer_path=target_path)
            _trash_undo(trashed, unrecoverable, p, undo)
        db.ex("DELETE FROM files WHERE path=?", (p,))
    checkpoint()
    _set_resolve_step(job_id, "cleaning up")
    db.ex("DELETE FROM dup_members WHERE group_id=?", (group_id,))
    db.ex("DELETE FROM dup_groups WHERE id=?", (group_id,))


def _move_stray(path: str, home_dir: str, job_id: int | None = None, cancel_check=None) -> None:
    """Moves a single misplaced file into its established home folder. Simpler than
    _resolve_group: there's nothing at the destination to compare quality against or merge
    subtitles with, since a stray isn't a duplicate of anything - just its own sidecar subtitle
    (if any) following it to the new folder. There's only one real step, so `cancel_check` is
    only ever meaningful right before it (nothing has happened yet to undo) or right after
    (undoing the one move just made)."""
    if path in busy_paths():
        # Same reasoning as _resolve_group's own check: this file could have been queued for
        # encoding sometime between the scan that flagged it and this job actually running.
        raise ValueError(f"{os.path.basename(path)} is queued or encoding right now - try again once that's done")
    excluded = _excluded_dirs()
    if under_excluded_dir(path, excluded) or under_excluded_dir(home_dir, excluded):
        raise ValueError("this directory is excluded from deduping")
    if cancel_check and cancel_check():
        raise ResolveCanceled()
    dest = os.path.join(home_dir, os.path.basename(path))
    undo: list = []
    if os.path.exists(path):
        if os.path.exists(dest):
            raise ValueError(f"{os.path.basename(path)} already exists at the destination")
        os.makedirs(home_dir, exist_ok=True)
        _set_resolve_step(job_id, f"relocating subtitles for {os.path.basename(path)}")
        relocate_subtitles(path, dest, undo)
        _set_resolve_step(job_id, f"moving {os.path.basename(path)}")
        shutil.move(path, dest)
        undo.append(lambda p=path, d=dest: shutil.move(d, p))
    elif not os.path.exists(dest):
        raise ValueError(f"{path} no longer exists")
    # else: already moved by a previous, interrupted attempt at this same job - just finish the
    # bookkeeping below rather than trying to re-move a file that isn't there anymore.
    if cancel_check and cancel_check():
        errors = _rollback(undo)
        raise ResolveCanceled(errors=errors)
    db.ex("UPDATE files SET path=? WHERE path=?", (dest, path))
    db.ex("DELETE FROM stray_files WHERE path=?", (path,))


def _move_file_to_dir(path: str, dest_dir: str, job_id: int | None = None, cancel_check=None) -> None:
    """Moves one file or folder into dest_dir, preserving its name - the same move the Files
    view's single-item 'move' button does inline, just queued and run sequentially instead (see
    POST /api/files/move-batch): picking several files there moves them one at a time in the
    background rather than all at once competing for the same disk I/O, or blocking the request
    (and getting abandoned if the tab closes) until every one of them is done."""
    if path in busy_paths():
        raise ValueError(f"{os.path.basename(path)} is queued or encoding right now - try again once that's done")
    p = _check_mutable(path)
    dest_dir = _check_mutable(dest_dir)
    if not os.path.exists(p):
        raise ValueError(f"{os.path.basename(p)} no longer exists")
    dest = os.path.join(dest_dir, os.path.basename(p))
    if os.path.normpath(dest_dir) == os.path.dirname(os.path.normpath(p)):
        raise ValueError(f"{os.path.basename(p)} is already in that folder")
    if os.path.exists(dest):
        raise ValueError(f"{os.path.basename(p)} already exists at the destination")
    if cancel_check and cancel_check():
        raise ResolveCanceled()
    os.makedirs(dest_dir, exist_ok=True)
    _set_resolve_step(job_id, f"moving {os.path.basename(p)}")
    shutil.move(p, dest)
    if os.path.isfile(dest):
        db.ex("UPDATE files SET path=? WHERE path=?", (dest, p))


def _enqueue_resolve(kind: str, payload: dict) -> int:
    return db.ex("INSERT INTO resolve_jobs(kind, payload, status, created) VALUES(?,?,'queued',?)",
                 (kind, json.dumps(payload), time.time()))


def _run_resolve_job(job: dict) -> None:
    payload = json.loads(job["payload"])

    def cancel_check() -> bool:
        return _is_canceling(job["id"])

    if job["kind"] == "group":
        _resolve_group(payload["group_id"], payload["keep_path"], payload["target_path"],
                        job_id=job["id"], cancel_check=cancel_check)
    elif job["kind"] == "stray":
        _move_stray(payload["path"], payload["home_dir"], job_id=job["id"], cancel_check=cancel_check)
    elif job["kind"] == "file_move":
        _move_file_to_dir(payload["path"], payload["dest_dir"], job_id=job["id"], cancel_check=cancel_check)
    else:
        raise ValueError(f"unknown resolve job kind {job['kind']!r}")


def _resolve_worker_loop() -> None:
    """Processes queued duplicate-resolve jobs one at a time, in its own thread, independent of
    any particular dashboard request. Resolving a group (or a batch of them from the folder-group
    endpoint) can mean real file moves and subtitle merges - run inline in the request as it used
    to be, that (a) got silently abandoned if the tab was closed or the page reloaded before it
    finished, and (b) made several kicked off back to back fight each other for disk I/O. The
    request now just enqueues and returns immediately; the dashboard polls
    /api/duplicates/resolve-jobs for progress, and reloading the page can never interrupt a job
    that isn't tied to its request anymore."""
    while True:
        job = db.q1("SELECT * FROM resolve_jobs WHERE status='queued' ORDER BY id LIMIT 1")
        if not job:
            time.sleep(0.2)
            continue
        db.ex("UPDATE resolve_jobs SET status='running', started=?, step=NULL WHERE id=?", (time.time(), job["id"]))
        try:
            _run_resolve_job(job)
            db.ex("UPDATE resolve_jobs SET status='done', finished=? WHERE id=?", (time.time(), job["id"]))
        except ResolveCanceled as e:
            msg = "canceled - all changes reverted"
            if e.unrecoverable:
                names = ", ".join(os.path.basename(p) for p in e.unrecoverable)
                msg = (f"canceled, but {names} had already been permanently deleted (originals "
                       "aren't kept on this server) and could not be restored")
            if e.errors:
                msg += f" - {len(e.errors)} revert step(s) failed, check the server log"
            db.ex("UPDATE resolve_jobs SET status='canceled', message=?, finished=? WHERE id=?",
                  (msg[:500], time.time(), job["id"]))
        except Exception as e:  # noqa: BLE001 - one bad job must never kill this loop
            log.exception("resolve job %s failed", job["id"])
            db.ex("UPDATE resolve_jobs SET status='failed', message=?, finished=? WHERE id=?",
                  (str(getattr(e, "detail", None) or e)[:500], time.time(), job["id"]))


def _resolve_job_subject(job: dict) -> str:
    """The one path a failure message is actually about, so the dashboard can show "this file
    failed" instead of just an opaque job id."""
    try:
        payload = json.loads(job["payload"])
    except (TypeError, ValueError, json.JSONDecodeError):
        return ""
    if job["kind"] == "stray":
        return payload.get("path", "")
    return payload.get("keep_path", "") or payload.get("target_path", "")


@app.get("/api/duplicates/resolve-jobs", dependencies=[Depends(auth)])
def resolve_job_summary():
    """Enough for the dashboard to show a persistent "resolving..." indicator, and the progress of
    each individual group/stray it's working through, without polling every job one by one:
    every job still queued/running/being-canceled (with its current step, and - for a "group" job
    - the group it belongs to, so the dashboard can match it back up to what's on screen), plus the
    most recent failures and cancellations so neither is ever silently invisible. Either stays
    listed here until explicitly dismissed (DELETE /api/duplicates/resolve-jobs/{id}) - the
    group/stray a failed or canceled job was about is untouched (a cancellation actively reverts
    anything it had already done), so it's still sitting there to retry."""
    # file_move (see POST /api/files/move-batch) is a plain Files-view bulk move, not a duplicate
    # resolution - it has its own progress UI there, so it's excluded here rather than showing up
    # as a confusing, group-less entry on this page.
    active_rows = db.q("SELECT * FROM resolve_jobs WHERE status IN ('queued','running','canceling') "
                       "AND kind != 'file_move' ORDER BY id")
    active = []
    for j in active_rows:
        payload = json.loads(j["payload"])
        active.append({"id": j["id"], "kind": j["kind"], "status": j["status"], "step": j["step"],
                        "group_id": payload.get("group_id"), "path": _resolve_job_subject(j)})
    recent_failures = db.q("SELECT id, kind, payload, message, finished FROM resolve_jobs "
                            "WHERE status='failed' AND kind != 'file_move' ORDER BY id DESC LIMIT 10")
    for f in recent_failures:
        f["path"] = _resolve_job_subject(f)
    recent_canceled = db.q("SELECT id, kind, payload, message, finished FROM resolve_jobs "
                            "WHERE status='canceled' AND kind != 'file_move' ORDER BY id DESC LIMIT 10")
    for c in recent_canceled:
        c["path"] = _resolve_job_subject(c)
        c["group_id"] = json.loads(c["payload"]).get("group_id")
    return {"pending": len(active), "active": active,
            "recent_failures": recent_failures, "recent_canceled": recent_canceled}


@app.delete("/api/duplicates/resolve-jobs", dependencies=[Depends(require_admin)])
def dismiss_all_resolve_issues():
    """Clears every failed or canceled job's row in one go - same as dismissing each one
    individually, just for when there's a pile of them. Only ever touches rows already in one of
    those terminal states: a queued or running job is never affected, so this can't accidentally
    cancel anything in progress."""
    n = db.ex("DELETE FROM resolve_jobs WHERE status IN ('failed','canceled')")
    return {"dismissed": n}


@app.get("/api/duplicates/resolve-jobs/{job_id}", dependencies=[Depends(auth)])
def resolve_job_detail(job_id: int):
    job = db.q1("SELECT * FROM resolve_jobs WHERE id=?", (job_id,))
    if not job:
        raise HTTPException(404)
    return job


@app.post("/api/duplicates/resolve-jobs/{job_id}/cancel", dependencies=[Depends(require_admin)])
def cancel_resolve_job(job_id: int):
    """Stops a resolve job and undoes whatever it had already done. One still waiting in the
    queue is simply marked canceled outright - it hasn't touched a single file yet, so there's
    nothing to revert. One already running is instead flagged 'canceling': the job itself notices
    that between members (see _resolve_group/_move_stray's `cancel_check`), rolls back every
    completed step there, and marks itself canceled when it's done - this endpoint doesn't touch
    any files directly, so it can return immediately regardless of how long that takes. Either
    way, the group/stray it was resolving is left exactly as it was, and (until the resulting
    canceled job is dismissed) it won't accept another resolve - see resolve_job_summary."""
    job = db.q1("SELECT status FROM resolve_jobs WHERE id=?", (job_id,))
    if not job:
        raise HTTPException(404)
    if job["status"] == "queued":
        db.ex("UPDATE resolve_jobs SET status='canceled', message='canceled before it started', finished=? WHERE id=?",
              (time.time(), job_id))
    elif job["status"] in ("running", "canceling"):
        db.ex("UPDATE resolve_jobs SET status='canceling' WHERE id=?", (job_id,))
    else:
        raise HTTPException(409, f"job already {job['status']}")
    return {"ok": True}


@app.delete("/api/duplicates/resolve-jobs/{job_id}", dependencies=[Depends(require_admin)])
def dismiss_resolve_job(job_id: int):
    """Clears one job's row - mainly for a failed or canceled one the user has seen and acted on.
    Never touches the group/stray it was about, only the job record. Refuses to dismiss a job
    that's still queued/running/canceling out from under itself - cancel it first."""
    job = db.q1("SELECT status FROM resolve_jobs WHERE id=?", (job_id,))
    if not job:
        raise HTTPException(404)
    if job["status"] not in ("done", "failed", "canceled"):
        raise HTTPException(409, "job is still queued/running - cancel it first")
    db.ex("DELETE FROM resolve_jobs WHERE id=?", (job_id,))
    return {"ok": True}


# ------------------------------------------------------------------ stray (misplaced) episodes
@app.get("/api/strays", dependencies=[Depends(auth)])
def strays():
    excluded = _excluded_dirs()
    out = []
    for r in db.q("SELECT * FROM stray_files ORDER BY id"):
        if under_excluded_dir(r["path"], excluded) or under_excluded_dir(r["home_dir"], excluded):
            continue  # excluded from deduping - hidden until the directory is un-excluded
        f = db.q1("SELECT * FROM files WHERE path=?", (r["path"],))
        if not f:
            continue  # vanished since the scan (moved/deleted outside the dashboard)
        out.append({"id": r["id"], "file": f, "home_dir": r["home_dir"]})
    return {"strays": out}


@app.post("/api/strays/{stray_id}/move", dependencies=[Depends(require_admin)])
def move_stray(stray_id: int):
    row = db.q1("SELECT * FROM stray_files WHERE id=?", (stray_id,))
    if not row:
        raise HTTPException(404)
    excluded = _excluded_dirs()
    if under_excluded_dir(row["path"], excluded) or under_excluded_dir(row["home_dir"], excluded):
        raise HTTPException(409, "this directory is excluded from deduping")
    job_id = _enqueue_resolve("stray", {"path": row["path"], "home_dir": row["home_dir"]})
    return {"job_id": job_id}


@app.delete("/api/strays/{stray_id}", dependencies=[Depends(require_admin)])
def dismiss_stray(stray_id: int):
    row = db.q1("SELECT * FROM stray_files WHERE id=?", (stray_id,))
    if not row:
        raise HTTPException(404)
    db.ex("INSERT OR IGNORE INTO stray_ignored(key, created) VALUES(?,?)", (row["path"], time.time()))
    db.ex("DELETE FROM stray_files WHERE id=?", (stray_id,))
    return {"ok": True}


# ------------------------------------------------------------------ dedup exclusions (own list -
# deliberately separate from library_roots/skip_codecs, which only ever affect what's offered for
# ENCODING; a folder listed here is still scanned and still gets encoded as normal, it just never
# shows up as, or inside, a duplicate/stray suggestion, and nothing here can move or trash it)
#
# Registered before the parameterized /api/duplicates/{group_id} routes below, same reason as
# folder-group/resolve just after this: Starlette matches by position, and {group_id} would
# otherwise swallow DELETE /api/duplicates/excluded-dirs first, failing int parsing (422) instead
# of ever reaching remove_excluded_dir.
class ExcludedDirReq(BaseModel):
    path: str


class ExcludedDirAddReq(ExcludedDirReq):
    revert: bool = False


def _trash_row_under(row: dict, path: str) -> bool:
    """Whether a dedup-trash row belongs to `path`: either the trashed file itself lived there
    (original_path), or it was trashed in favor of a copy that ended up living there (peer_path) -
    the duplicate on the OTHER drive from a cross-drive resolve, which excluding just the
    destination directory must still be able to find and revert."""
    return under_excluded_dir(row["original_path"], [path]) or (
        row.get("peer_path") and under_excluded_dir(row["peer_path"], [path]))


def _resolve_job_touches(job: dict, path: str) -> bool:
    """Whether a queued/running/canceling job would move or trash anything under `path` - unlike
    _resolve_job_subject (which only names ONE path, for display), this checks every member of a
    "group" job's duplicate group, not just its keep_path/target_path, since any of the others is
    just as much something _resolve_group would move into Kept originals."""
    payload = json.loads(job["payload"])
    if job["kind"] == "stray":
        return (under_excluded_dir(payload.get("path", ""), [path])
                or under_excluded_dir(payload.get("home_dir", ""), [path]))
    members = [r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (payload.get("group_id"),))]
    if not members:  # the group's own rows are already gone - fall back to what the payload itself names
        members = [p for p in (payload.get("keep_path"), payload.get("target_path")) if p]
    return any(under_excluded_dir(p, [path]) for p in members)


@app.post("/api/duplicates/excluded-dirs/check", dependencies=[Depends(require_admin)])
def check_excluded_dir(req: ExcludedDirReq):
    """What adding this directory to the exclude list would actually affect, so the dashboard can
    ask before anything happens instead of after. `revertible`: trashed originals from a PAST
    dedup resolve (never an encode's - see the trash table's `kind` column) that either lived here
    themselves or were trashed in favor of a copy that ended up here (see _trash_row_under - a
    cross-drive resolve's duplicate can be sitting in a completely different folder), still
    sitting in the trash and so still recoverable - but not once keep_originals_days purges them.
    `active_jobs`: queued/running/being-canceled resolve jobs about a file under this directory -
    these are always stopped and rolled back once the directory is actually excluded (see
    add_excluded_dir), regardless of the revert answer."""
    path = _check_dir(req.path)
    revertible = sum(1 for r in db.q("SELECT original_path, peer_path FROM trash WHERE kind='dedup'")
                      if _trash_row_under(r, path))
    active_rows = db.q("SELECT kind, payload FROM resolve_jobs WHERE status IN ('queued','running','canceling')")
    active_jobs = sum(1 for j in active_rows if _resolve_job_touches(j, path))
    return {"revertible": revertible, "active_jobs": active_jobs}


@app.post("/api/duplicates/excluded-dirs", dependencies=[Depends(require_admin)])
def add_excluded_dir(req: ExcludedDirAddReq):
    """Excludes a directory from every future dedup scan and from ever being resolved/moved again
    (see dedup.under_excluded_dir, and the checks in _resolve_group/_move_stray and the enqueue
    endpoints above). Two side effects, both scoped to this one directory:
      * any resolve job still queued/running/being-canceled for a file under it is stopped right
        now - immediately if it hadn't started, rolled back if it had (same machinery as a manual
        Cancel). This always happens, regardless of `revert`: letting one keep moving files into a
        directory that's being excluded this very moment would defeat the point of excluding it.
      * if `revert` is set, every trashed original from a PAST dedup resolve belonging to this
        directory - see _trash_row_under, which also catches a duplicate trashed from some other
        folder entirely in favor of a copy that ended up here (kind='dedup' only - an encode's own
        trashing is never touched) - is restored to where it came from, best-effort - one restore
        failing never stops the rest."""
    path = _check_dir(req.path)
    dirs = _excluded_dirs()
    if path not in dirs:
        db.set_settings({"dedup_excluded_dirs": dirs + [path]})

    canceled = []
    active_rows = db.q("SELECT id, kind, payload FROM resolve_jobs WHERE status IN ('queued','running','canceling')")
    for j in active_rows:
        if not _resolve_job_touches(j, path):
            continue
        try:
            cancel_resolve_job(j["id"])
            canceled.append(j["id"])
        except HTTPException:
            pass  # already reached a terminal state between the SELECT above and here

    restored, errors = [], []
    if req.revert:
        for r in db.q("SELECT id, original_path, peer_path FROM trash WHERE kind='dedup'"):
            if not _trash_row_under(r, path):
                continue
            try:
                restored.append(restore_from_trash(r["id"]))
            except (EncodeError, OSError) as e:
                errors.append(f"{r['original_path']}: {e}")

    return {"dirs": _excluded_dirs(), "canceled_jobs": canceled, "restored": restored, "errors": errors}


@app.delete("/api/duplicates/excluded-dirs", dependencies=[Depends(require_admin)])
def remove_excluded_dir(path: str):
    """Un-excludes a directory - the next scan (automatic or "Scan now") picks it back up on its
    own, nothing to do here beyond forgetting it. Excluding never deleted anything, so there's
    nothing to redo in this direction either."""
    p = os.path.normpath(path)
    dirs = [d for d in _excluded_dirs() if d != p]
    db.set_settings({"dedup_excluded_dirs": dirs})
    return {"dirs": dirs}


class ResolveFolderGroupReq(BaseModel):
    group_ids: list[int]
    target_dir: str  # which of the (exactly two, per group) parent folders to keep everything at


# Registered before the parameterized /api/duplicates/{group_id}/resolve below: Starlette matches
# routes by position, and {group_id} (typed int) would otherwise swallow this literal path first,
# failing path-param validation (422) instead of ever reaching this handler.
@app.post("/api/duplicates/folder-group/resolve", dependencies=[Depends(require_admin)])
def resolve_folder_group(req: ResolveFolderGroupReq):
    """Enqueues every listed group as its own resolve job, all toward the same destination folder:
    for each, the member already in target_dir is kept in place unless the OTHER member is
    strictly better quality, in which case that one is moved in instead (replacing it) - "keep
    whichever's better, or whichever needs no move if they're a tie" is exactly what a human
    clicking through each pair individually would do, just without the clicking. The decision is
    made here, synchronously (cheap - no file I/O); only the actual move is deferred to the
    background queue, one group at a time."""
    target_dir = os.path.normpath(req.target_dir)
    excluded = _excluded_dirs()
    queued, failed = [], []
    for gid in req.group_ids:
        try:
            members = [r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (gid,))]
            if not members:
                raise ValueError("group not found")
            if _group_touches_excluded(members, excluded) or under_excluded_dir(target_dir, excluded):
                raise ValueError("this directory is excluded from deduping")
            target_member = next((p for p in members if os.path.dirname(p) == target_dir), None)
            if not target_member:
                raise ValueError("no member of this group is in that folder")
            files = [f for p in members if (f := db.q1("SELECT * FROM files WHERE path=?", (p,)))]
            if len(files) < 2:
                raise ValueError("a member is missing from the library")
            target_file = next(f for f in files if f["path"] == target_member)
            best_score = max(quality_score(f) for f in files)
            keep = target_member if quality_score(target_file) == best_score else next(
                f["path"] for f in files if quality_score(f) == best_score)
            queued.append(_enqueue_resolve("group", {"group_id": gid, "keep_path": keep, "target_path": target_member}))
        except Exception as e:  # noqa: BLE001 - one group's failure shouldn't abort the rest
            failed.append({"id": gid, "error": getattr(e, "detail", None) or str(e)})
    return {"queued": queued, "failed": failed}


class ResolveDupReq(BaseModel):
    keep_path: str
    target_path: str | None = None  # defaults to keep_path (no move) if omitted


@app.post("/api/duplicates/{group_id}/resolve", dependencies=[Depends(require_admin)])
def resolve_duplicate(group_id: int, req: ResolveDupReq):
    members = [r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (group_id,))]
    if not members:
        raise HTTPException(404)
    keep_path, target_path = req.keep_path, req.target_path or req.keep_path
    if keep_path not in members:
        raise HTTPException(400, "keep_path isn't a member of this group")
    if target_path not in members:
        raise HTTPException(400, "target_path isn't a member of this group")
    if _group_touches_excluded(members, _excluded_dirs()):
        raise HTTPException(409, "this directory is excluded from deduping")
    job_id = _enqueue_resolve("group", {"group_id": group_id, "keep_path": keep_path, "target_path": target_path})
    return {"job_id": job_id}


@app.delete("/api/duplicates/{group_id}", dependencies=[Depends(require_admin)])
def dismiss_duplicate(group_id: int):
    members = [r["path"] for r in db.q("SELECT path FROM dup_members WHERE group_id=?", (group_id,))]
    if not members:
        raise HTTPException(404)
    db.ex("INSERT OR IGNORE INTO dup_ignored(key, created) VALUES(?,?)", (group_signature(members), time.time()))
    db.ex("DELETE FROM dup_members WHERE group_id=?", (group_id,))
    db.ex("DELETE FROM dup_groups WHERE id=?", (group_id,))
    return {"ok": True}


# ------------------------------------------------------------------ RSS (stored in qBittorrent,
# plus NyaBox's own feed_rules/feed_presets tables for the auto-move/encode/remove extras
# qBittorrent's own rule JSON has no room for - see db.py's schema comments)
@app.get("/api/rss", dependencies=[Depends(auth)])
def rss_list():
    feeds = _svc(qbit.feeds)
    rules = _svc(qbit.rules)
    extra = {r["name"]: r for r in db.q("SELECT * FROM feed_rules")}
    out = []
    for name, rule in rules.items():
        urls = rule.get("affectedFeeds") or []
        feed = next(({"name": fname, **f} for fname, f in feeds.items() if f.get("url") in urls), None)
        save = (rule.get("torrentParams") or {}).get("save_path") or rule.get("savePath") or ""
        meta = extra.get(name, {})
        out.append({
            "name": name, "enabled": rule.get("enabled", True), "save_path": save,
            "must_contain": rule.get("mustContain", ""), "must_not_contain": rule.get("mustNotContain", ""),
            "use_regex": rule.get("useRegex", False), "last_match": rule.get("lastMatch", ""),
            "feed_url": urls[0] if urls else "", "feed_name": feed["name"] if feed else None,
            "articles": len(feed.get("articles", [])) if feed else 0,
            "has_error": feed.get("hasError", False) if feed else False,
            "last_build": feed.get("lastBuildDate") if feed else None,
            "finish_path": meta.get("finish_path", ""), "preset": meta.get("preset", ""),
            "auto_move": bool(meta.get("auto_move")), "auto_encode": bool(meta.get("auto_encode")),
            "auto_remove": bool(meta.get("auto_remove")),
        })
    ruled_urls = {u for r in rules.values() for u in (r.get("affectedFeeds") or [])}
    orphan = [{"name": n, "url": f.get("url")} for n, f in feeds.items() if f.get("url") not in ruled_urls]
    return {"rules": out, "orphan_feeds": orphan}


class RssReq(BaseModel):
    name: str
    url: str
    save_path: str = ""
    finish_path: str = ""
    must_contain: str = ""
    must_not_contain: str = ""
    use_regex: bool = False
    enabled: bool = True
    preset: str = ""
    auto_move: bool = False
    auto_encode: bool = False
    auto_remove: bool = False


def _check_dir(path: str) -> str:
    p = os.path.normpath(path)
    if not p.startswith(BROWSE_ROOTS):
        raise HTTPException(400, "folder must be under /srv or /mnt")
    return p


# Jellyfin/qBittorrent config and the dashboard's own database live under /srv/nyabox - readable
# via browse, but never a target for the Files view's own mutations. /srv/nyabox/share is excluded
# from that: it's just the SMB-sharing feature's bind-mounted *view* of other folders (themselves
# already mutable), not app data of its own.
PROTECTED_PATHS = ("/srv/nyabox/jellyfin", "/srv/nyabox/qbittorrent", "/srv/nyabox/mediactl")


def _check_mutable(path: str) -> str:
    p = _check_dir(path)
    if any(p == pp or p.startswith(pp + "/") for pp in PROTECTED_PATHS):
        raise HTTPException(400, "that's NyaBox's own app data, not editable here")
    return p


def _try_makedirs(path: str) -> bool:
    """os.makedirs, but a permission error (e.g. a drive mounted/chowned outside of `nyabox
    storage add`, so it's not writable by the container's uid) is reported instead of raised."""
    try:
        os.makedirs(path, exist_ok=True)
        return True
    except OSError as e:
        log.warning("can't create %s: %s", path, e.strerror or e)
        return False


def _ensure_dir(path: str) -> None:
    """Like _try_makedirs, but for a request handler: turns that failure into a 400 the dashboard
    can show, instead of a raw 500 with no indication of which folder or why."""
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        raise HTTPException(400, f"can't create '{path}': {e.strerror or e}") from e


@app.post("/api/rss")
def rss_add(req: RssReq, role: str = Depends(auth)):
    name = req.name.strip().replace("\\", "-")
    if not name or not req.url.startswith(("http://", "https://")):
        raise HTTPException(400, "name and an http(s) feed URL are required")
    if role != "admin" and name in _svc(qbit.rules):
        raise HTTPException(403, "admin login required to edit an existing feed")
    save_path, finish_path = req.save_path, req.finish_path
    must_contain, must_not_contain = req.must_contain, req.must_not_contain
    if req.preset:
        preset = db.q1("SELECT * FROM feed_presets WHERE name=?", (req.preset,))
        if not preset:
            raise HTTPException(400, f"no such preset: {req.preset}")
        save_path = save_path or preset["save_template"].replace("%Name%", name)
        finish_path = finish_path or preset["finish_template"].replace("%Name%", name)
        must_contain = must_contain or preset["must_contain"]
        must_not_contain = must_not_contain or preset["must_not_contain"]
    if not save_path:
        raise HTTPException(400, "save_path (or a preset with a save template) is required")
    save = _check_dir(save_path)
    _ensure_dir(save)
    finish = ""
    if finish_path:
        finish = _check_mutable(finish_path)
        _ensure_dir(finish)
    feeds = _svc(qbit.feeds)
    existing = next((n for n, f in feeds.items() if f.get("url") == req.url), None)
    if not existing:
        _svc(lambda: qbit.add_feed(req.url, name))
    _svc(qbit.ensure_prefs)
    _svc(lambda: qbit.set_rule(name, req.url, save, must_contain, must_not_contain, req.use_regex, req.enabled))
    db.ex("""INSERT INTO feed_rules(name,save_path,finish_path,preset,auto_move,auto_encode,auto_remove)
             VALUES(:name,:save_path,:finish_path,:preset,:auto_move,:auto_encode,:auto_remove)
             ON CONFLICT(name) DO UPDATE SET save_path=excluded.save_path, finish_path=excluded.finish_path,
               preset=excluded.preset, auto_move=excluded.auto_move, auto_encode=excluded.auto_encode,
               auto_remove=excluded.auto_remove""",
           {"name": name, "save_path": save, "finish_path": finish, "preset": req.preset,
            "auto_move": int(req.auto_move), "auto_encode": int(req.auto_encode), "auto_remove": int(req.auto_remove)})
    return {"ok": True}


@app.delete("/api/rss/{name}", dependencies=[Depends(require_admin)])
def rss_delete(name: str, remove_feed: bool = True):
    rules = _svc(qbit.rules)
    rule = rules.get(name)
    _svc(lambda: qbit.remove_rule(name))
    db.ex("DELETE FROM feed_rules WHERE name=?", (name,))
    if remove_feed and rule:
        urls = set(rule.get("affectedFeeds") or [])
        still_used = {u for n, r in rules.items() if n != name for u in (r.get("affectedFeeds") or [])}
        for fname, f in _svc(qbit.feeds).items():
            if f.get("url") in urls - still_used:
                _svc(lambda fname=fname: qbit.remove_item(fname))
    return {"ok": True}


# ------------------------------------------------------------------ RSS presets
class PresetReq(BaseModel):
    name: str
    save_template: str = ""
    finish_template: str = ""
    must_contain: str = ""
    must_not_contain: str = ""
    use_regex: bool = False


@app.get("/api/rss/presets", dependencies=[Depends(auth)])
def presets_list():
    return db.q("SELECT * FROM feed_presets ORDER BY name")


@app.post("/api/rss/presets", dependencies=[Depends(require_admin)])
def preset_save(req: PresetReq):
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "name is required")
    db.ex("""INSERT INTO feed_presets(name,save_template,finish_template,must_contain,must_not_contain,use_regex)
             VALUES(:name,:save_template,:finish_template,:must_contain,:must_not_contain,:use_regex)
             ON CONFLICT(name) DO UPDATE SET save_template=excluded.save_template,
               finish_template=excluded.finish_template, must_contain=excluded.must_contain,
               must_not_contain=excluded.must_not_contain, use_regex=excluded.use_regex""",
           {"name": name, "save_template": req.save_template, "finish_template": req.finish_template,
            "must_contain": req.must_contain, "must_not_contain": req.must_not_contain,
            "use_regex": int(req.use_regex)})
    return {"ok": True}


@app.delete("/api/rss/presets/{name}", dependencies=[Depends(require_admin)])
def preset_delete(name: str):
    db.ex("DELETE FROM feed_presets WHERE name=?", (name,))
    return {"ok": True}


# ------------------------------------------------------------------ RSS completion watcher
def _rss_watch_loop() -> None:
    """Polls qBittorrent for torrents that finished downloading under a feed_rules save_path that
    wants auto_move/auto_encode/auto_remove, and applies them - see db.py's feed_rules/feed_handled
    schema comments for why matching is done by save_path rather than a qBittorrent category."""
    while True:
        time.sleep(30)
        try:
            rules = {r["save_path"].rstrip("/"): r for r in
                      db.q("SELECT * FROM feed_rules WHERE auto_move=1 OR auto_encode=1 OR auto_remove=1")
                      if r["save_path"]}
            if rules:
                handled = {r["hash"] for r in db.q("SELECT hash FROM feed_handled")}
                for t in qbit.torrents():
                    if t.get("progress", 0) < 1 or t["hash"] in handled:
                        continue
                    rule = rules.get((t.get("save_path") or "").rstrip("/"))
                    if rule:
                        _handle_completed_torrent(t, rule)
            db.ex("DELETE FROM feed_handled WHERE handled < ?", (time.time() - 30 * 86400,))
        except ServiceError as e:
            log.warning("RSS completion watcher: %s", e)
        except Exception:  # noqa: BLE001 - one bad torrent must never kill this loop
            log.exception("RSS completion watcher failed")


def _forget_stale_jobs_under(path: str) -> None:
    """A file/folder was just moved by RSS auto-move - cancel any queued/running encode job and
    drop any `files` row still pointing at the OLD location, so nothing is left referencing a
    path that no longer exists. Needed because the regular library scan can queue a file at its
    download-folder path before this watcher gets around to moving it, whenever that folder also
    happens to sit inside a scanned library root and auto_queue is on - same cleanup
    _forget_library_root does for a whole root being removed, just for one moved path/subtree."""
    prefix = path.rstrip("/")
    now = time.time()
    db.ex("UPDATE jobs SET status='canceled', finished=? WHERE status='queued' AND (path=? OR path LIKE ? || '/%')",
          (now, prefix, prefix))
    db.ex("UPDATE jobs SET status='canceling' WHERE status IN ('running','paused') AND (path=? OR path LIKE ? || '/%')",
          (prefix, prefix))
    db.ex("DELETE FROM files WHERE path=? OR path LIKE ? || '/%'", (prefix, prefix))


def _handle_completed_torrent(t: dict, rule: dict) -> None:
    name, save_path = t["name"], (t.get("save_path") or "").rstrip("/")
    src = os.path.join(save_path, name)
    moved_to = src
    if rule["auto_move"] and rule["finish_path"]:
        if not os.path.exists(src):
            log.warning("RSS auto-move: expected %s, not found ('create subfolder' off?)", src)
        elif not _try_makedirs(rule["finish_path"]):
            log.warning("RSS auto-move: can't create %s (permission denied?) - leaving %s in place",
                        rule["finish_path"], src)
        else:
            dest = os.path.join(rule["finish_path"], name)
            if os.path.exists(dest):
                log.warning("RSS auto-move: %s already exists, leaving %s in place", dest, src)
            else:
                shutil.move(src, dest)
                moved_to = dest
                _forget_stale_jobs_under(src)
    if rule["auto_encode"]:
        settings = db.get_settings()
        exts = {e.lower() for e in settings["video_exts"]}
        root = next((r for r in settings["library_roots"]
                     if moved_to == r.rstrip("/") or moved_to.startswith(r.rstrip("/") + "/")),
                    os.path.dirname(moved_to))
        if os.path.isdir(moved_to):
            targets = list(iter_videos(moved_to, exts))
        elif os.path.isfile(moved_to) and os.path.splitext(moved_to)[1].lower() in exts:
            targets = [moved_to]
        else:
            targets = []
        for path in targets:
            try:
                row = upsert_file(path, root, os.stat(path))
            except OSError:
                continue
            if not row["error"] and is_candidate(row, settings):
                queue_paths([path])
    if rule["auto_remove"]:
        try:
            qbit.delete(t["hash"], False)
        except ServiceError as e:
            log.warning("RSS auto-remove failed for %s: %s", name, e)
    db.ex("INSERT OR REPLACE INTO feed_handled(hash, handled) VALUES(?,?)", (t["hash"], time.time()))


@app.post("/api/rss/{name}/preview", dependencies=[Depends(auth)])
def rss_preview(name: str):
    rules = _svc(qbit.rules)
    feeds = _svc(qbit.feeds)
    urls = (rules.get(name) or {}).get("affectedFeeds") or []
    for fname, f in feeds.items():
        if f.get("url") in urls:
            _svc(lambda fname=fname: qbit.refresh_feed(fname))
    time.sleep(2)
    return {"matches": _svc(lambda: qbit.matching(name))}


# ------------------------------------------------------------------ torrents
@app.get("/api/torrents", dependencies=[Depends(auth)])
def torrents():
    keys = ("hash", "name", "progress", "dlspeed", "upspeed", "state", "save_path", "size", "eta",
            "ratio", "added_on", "num_seeds", "num_leechs")
    return [{k: t.get(k) for k in keys} for t in _svc(qbit.torrents)]


class TorrentAdd(BaseModel):
    magnet: str
    save_path: str = ""


@app.post("/api/torrents", dependencies=[Depends(auth)])
def torrent_add(req: TorrentAdd):
    if not req.magnet.startswith(("magnet:", "http://", "https://")):
        raise HTTPException(400, "paste a magnet link or .torrent URL")
    save = _check_dir(req.save_path) if req.save_path else None
    if save:
        _ensure_dir(save)
    _svc(lambda: qbit.add_magnet(req.magnet, save))
    return {"ok": True}


@app.post("/api/torrents/{h}/{action}", dependencies=[Depends(require_admin)])
def torrent_action(h: str, action: str):
    if action in ("pause", "resume"):
        _svc(lambda: qbit.set_paused(h, action == "pause"))
    elif action in ("delete", "delete-files"):
        _svc(lambda: qbit.delete(h, action == "delete-files"))
    else:
        raise HTTPException(400, "unknown action")
    return {"ok": True}


# ------------------------------------------------------------------ qBittorrent settings
# Preferences the dashboard may change (qBittorrent WebUI API names). The listening port is owned by
# /etc/nyabox/nyabox.conf (firewall + port mapping), so it is shown but not editable here.
QBIT_PREFS = {
    "dl_limit": int, "up_limit": int, "alt_dl_limit": int, "alt_up_limit": int,
    "scheduler_enabled": bool, "schedule_from_hour": int, "schedule_from_min": int,
    "schedule_to_hour": int, "schedule_to_min": int, "scheduler_days": int,
    "queueing_enabled": bool, "max_active_downloads": int, "max_active_uploads": int, "max_active_torrents": int,
    "max_ratio_enabled": bool, "max_ratio": float, "max_seeding_time_enabled": bool, "max_seeding_time": int,
    "max_ratio_act": int, "upnp": bool, "dht": bool, "pex": bool, "lsd": bool, "encryption": int,
    "max_connec": int, "max_uploads": int,
}
QBIT_READONLY = ("listen_port", "save_path")


@app.get("/api/qbit/prefs", dependencies=[Depends(auth)])
def qbit_prefs():
    p = _svc(qbit.preferences)
    return {k: p.get(k) for k in (*QBIT_PREFS, *QBIT_READONLY)}


@app.put("/api/qbit/prefs", dependencies=[Depends(require_admin)])
def qbit_set_prefs(values: dict[str, Any]):
    clean = {}
    for k, v in values.items():
        if k not in QBIT_PREFS:
            continue
        try:
            clean[k] = QBIT_PREFS[k](v)
        except (TypeError, ValueError) as e:
            raise HTTPException(400, f"{k}: {e}") from e
        if QBIT_PREFS[k] in (int, float) and clean[k] < -1:
            raise HTTPException(400, f"{k} must be >= -1")
    _svc(lambda: qbit.set_preferences(clean))
    return qbit_prefs()


@app.get("/api/qbit/transfer", dependencies=[Depends(auth)])
def qbit_transfer():
    return _svc(qbit.transfer_info)


@app.post("/api/qbit/altspeed", dependencies=[Depends(require_admin)])
def qbit_altspeed():
    _svc(qbit.toggle_alt_speed)
    return _svc(qbit.transfer_info)


# ------------------------------------------------------------------ live logs
@app.get("/api/logs/{service}", dependencies=[Depends(require_admin)])
def logs_tail(service: str, offset: int = 0):
    if service not in logs.SERVICES:
        raise HTTPException(404, f"unknown log '{service}'")
    return logs.tail(service, offset)


# ------------------------------------------------------------------ network drives
class StorageAdd(BaseModel):
    name: str
    server: str
    share: str
    username: str = ""
    password: str = ""
    smb_version: str = "3.0"
    library: bool = True


@app.get("/api/storage", dependencies=[Depends(auth)])
def storage_list():
    return storage.list_shares()


@app.post("/api/storage", dependencies=[Depends(require_admin)])
def storage_add(req: StorageAdd):
    try:
        storage.add_smb_share(req.name, req.server, req.share, req.username, req.password,
                               req.smb_version, req.library)
    except storage.StorageError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


@app.delete("/api/storage/{name}", dependencies=[Depends(require_admin)])
def storage_remove(name: str):
    try:
        storage.remove_share(name)
    except storage.StorageError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


# ------------------------------------------------------------------ sharing (SMB and/or FTP export)
@app.get("/api/share", dependencies=[Depends(auth)])
def share_settings():
    return share.get_settings()


class ShareReq(BaseModel):
    enabled: bool
    paths: list[str] = []
    ftp_enabled: bool = False


@app.put("/api/share", dependencies=[Depends(require_admin)])
def share_set(req: ShareReq):
    try:
        return share.set_settings(req.enabled, req.paths, req.ftp_enabled)
    except share.ShareError as e:
        raise HTTPException(400, str(e)) from e


# ------------------------------------------------------------------ remote encode workers
# See remote.py for the actual claim/lease/finalize logic - these just expose it over HTTP,
# authenticated with the same admin password as everything else (worker_auth above). File
# transfer (source/result below) is plain HTTP too, over this same connection - no SMB/share
# involved, and no restriction on what the path looks like.
@app.get("/api/remote/jobs/next")
def remote_next_job(worker: str = Depends(worker_auth)):
    try:
        return {"job": remote.claim_next_job(worker)}
    except remote.RemoteError as e:
        raise HTTPException(409, str(e)) from e


@app.get("/api/remote/jobs/{jid}/source")
def remote_source(jid: int, worker: str = Depends(worker_auth)):
    try:
        path = remote.job_source_path(jid, worker)
    except remote.RemoteError as e:
        raise HTTPException(409, str(e)) from e
    if not os.path.exists(path):
        raise HTTPException(404, "source file no longer exists")
    return FileResponse(path, filename=os.path.basename(path), media_type="application/octet-stream")


class RemoteHeartbeat(BaseModel):
    progress: float | None = None
    speed: str | None = None
    eta: float | None = None


@app.post("/api/remote/jobs/{jid}/heartbeat")
def remote_heartbeat(jid: int, req: RemoteHeartbeat, worker: str = Depends(worker_auth)):
    try:
        remote.heartbeat(jid, worker, req.progress, req.speed, req.eta)
    except remote.RemoteError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


@app.post("/api/remote/jobs/{jid}/result")
async def remote_upload_result(jid: int, request: Request, worker: str = Depends(worker_auth)):
    """Streams the worker's encoded output straight to the scratch path mark_done expects it at -
    written to a `.part` sibling first and renamed into place once complete, so a connection drop
    mid-upload can never leave a truncated file sitting at the real path for mark_done to trip
    over."""
    try:
        dest = remote.job_result_path(jid, worker)
    except remote.RemoteError as e:
        raise HTTPException(409, str(e)) from e
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return {"ok": True}


@app.post("/api/remote/jobs/{jid}/done")
def remote_done(jid: int, worker: str = Depends(worker_auth)):
    try:
        remote.mark_done(jid, worker)
    except remote.RemoteError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


class RemoteFailed(BaseModel):
    message: str = "failed"


@app.post("/api/remote/jobs/{jid}/failed")
def remote_failed(jid: int, req: RemoteFailed, worker: str = Depends(worker_auth)):
    remote.mark_failed(jid, worker, req.message)
    return {"ok": True}


@app.post("/api/remote/jobs/{jid}/release")
def remote_release(jid: int, worker: str = Depends(worker_auth)):
    """The worker is stopping cleanly with this job still claimed - see remote.release_job."""
    remote.release_job(jid, worker)
    return {"ok": True}


# ------------------------------------------------------------------ remote hashcat workers
# See remote_hashcat.py for the claim/lease/slice logic - these just expose it over HTTP, same
# admin-password-over-Basic story as the encode-worker routes above, but its own feature flag
# (hashcat_worker_auth) since a box might run one kind of remote worker without the other.
@app.get("/api/remote/hashcat/next-slice")
def remote_hashcat_next_slice(worker: str = Depends(hashcat_worker_auth)):
    return {"slice": remote_hashcat.claim_next_slice(worker)}


def _wordlist_path(kind: str, name: str) -> str:
    if kind not in ("wordlist", "rules") or not name or "/" in name or name.startswith("."):
        raise HTTPException(400, "bad kind/name")
    s = db.get_settings()
    base = s["hashcat_wordlists_dir"] if kind == "wordlist" else s["hashcat_rules_dir"]
    return os.path.join(base, name)


@app.get("/api/remote/hashcat/wordlist-info")
def remote_hashcat_wordlist_info(kind: str, name: str, worker: str = Depends(hashcat_worker_auth)):
    """Lets a remote worker check a wordlist/rules file's size+mtime before deciding whether its
    own cached copy (by name) is already up to date - avoids re-fetching a file that, unlike an
    encode job's source video, is the same for every job that uses it."""
    path = _wordlist_path(kind, name)
    try:
        st = os.stat(path)
    except OSError:
        raise HTTPException(404, "no such wordlist/rules file") from None
    return {"size": st.st_size, "mtime": st.st_mtime}


@app.get("/api/remote/hashcat/wordlist")
def remote_hashcat_wordlist(kind: str, name: str, worker: str = Depends(hashcat_worker_auth)):
    path = _wordlist_path(kind, name)
    if not os.path.isfile(path):
        raise HTTPException(404, "no such wordlist/rules file")
    return FileResponse(path, filename=name, media_type="application/octet-stream")


class HashcatHeartbeat(BaseModel):
    progress: float | None = None
    speed: str | None = None
    devices: list | None = None


@app.post("/api/remote/hashcat/{jid}/heartbeat")
def remote_hashcat_heartbeat(jid: int, slice_id: int, req: HashcatHeartbeat,
                              worker: str = Depends(hashcat_worker_auth)):
    try:
        remote_hashcat.heartbeat(jid, slice_id, worker, req.progress, req.speed, req.devices)
    except remote_hashcat.RemoteHashcatError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


class HashcatCracked(BaseModel):
    pairs: list[tuple[str, str]]


@app.post("/api/remote/hashcat/{jid}/cracked")
def remote_hashcat_cracked(jid: int, req: HashcatCracked, worker: str = Depends(hashcat_worker_auth)):
    cracked = remote_hashcat.report_cracked(jid, worker, req.pairs)
    return {"ok": True, "cracked_count": cracked}


@app.post("/api/remote/hashcat/{jid}/slice-done")
def remote_hashcat_slice_done(jid: int, slice_id: int, worker: str = Depends(hashcat_worker_auth)):
    try:
        remote_hashcat.slice_done(jid, slice_id, worker)
    except remote_hashcat.RemoteHashcatError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


class HashcatSliceFailed(BaseModel):
    message: str = "failed"


@app.post("/api/remote/hashcat/{jid}/slice-failed")
def remote_hashcat_slice_failed(jid: int, slice_id: int, req: HashcatSliceFailed,
                                 worker: str = Depends(hashcat_worker_auth)):
    remote_hashcat.slice_failed(jid, slice_id, worker, req.message)
    return {"ok": True}


@app.post("/api/remote/hashcat/{jid}/slice-release")
def remote_hashcat_slice_release(jid: int, slice_id: int, worker: str = Depends(hashcat_worker_auth)):
    """The worker is stopping cleanly with this slice still claimed - see
    remote_hashcat.release_slice."""
    remote_hashcat.release_slice(jid, slice_id, worker)
    return {"ok": True}


# ------------------------------------------------------------------ folders + settings
@app.get("/api/dirs", dependencies=[Depends(auth)])
def dirs(path: str = "/srv/media"):
    p = _check_dir(path)
    if not os.path.isdir(p):
        return {"path": p, "dirs": [], "exists": False}
    try:
        names = sorted(e.name for e in os.scandir(p) if e.is_dir() and not e.name.startswith((".", "@", "#")))
    except OSError as e:
        raise HTTPException(400, str(e)) from e
    return {"path": p, "dirs": names, "exists": True}


@app.get("/api/browse", dependencies=[Depends(auth)])
def browse(path: str = "/srv"):
    p = _check_dir(path)
    if not os.path.isdir(p):
        raise HTTPException(404, "not a folder")
    try:
        entries = []
        for e in os.scandir(p):
            if e.name.startswith((".", "@", "#")):
                continue
            is_dir = e.is_dir()
            # A folder's "size" isn't included here - walking every subfolder's whole subtree on
            # every listing would make browsing a big library slow. See GET /api/browse/size for
            # that, computed on demand (one folder at a time) instead.
            try:
                st = e.stat()
            except OSError:
                st = None
            entries.append({"name": e.name, "dir": is_dir,
                            "size": None if is_dir else (st.st_size if st else None),
                            "mtime": st.st_mtime if st else None})
    except OSError as e:
        raise HTTPException(400, str(e)) from e
    entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    return {"path": p, "entries": entries}


@app.get("/api/browse/size", dependencies=[Depends(auth)])
def browse_size(path: str):
    """Recursive size of one folder, computed on demand (a button per folder row in the Files
    view) rather than automatically for every folder on every listing - see browse() above."""
    p = _check_dir(path)
    if not os.path.isdir(p):
        raise HTTPException(400, "not a folder")
    total = 0
    for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
        dirnames[:] = [d for d in dirnames if not d.startswith((".", "@")) and d != "#recycle"]
        for f in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
    return {"path": p, "size": total}


@app.get("/api/thumbnail", dependencies=[Depends(auth)])
def thumbnail(path: str):
    """One sampled frame from a video, as a small JPEG - lets the Duplicates page show what a
    visual-match group actually looks like instead of just filenames. Seeks into the file rather
    than grabbing frame 0 (often a black title card/intro, not representative), 30% in by default
    - the same point dedup's own frame-similarity check starts sampling from (see dedup.py's
    _QUICK_FRACTIONS) - or wherever the library scan's own probe already knows the duration."""
    p = _check_dir(path)
    if not os.path.isfile(p):
        raise HTTPException(404, "not found")
    row = db.q1("SELECT duration FROM files WHERE path=?", (p,))
    duration = (row or {}).get("duration") or 0
    seek = duration * 0.3 if duration else 30
    cmd = [FFMPEG, "-nostdin", "-v", "error", "-ss", f"{seek:.2f}", "-i", p,
           "-vf", "scale=320:-2", "-vframes", "1", "-f", "image2", "-c:v", "mjpeg", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=20)
    except (subprocess.TimeoutExpired, OSError) as e:
        raise HTTPException(502, f"couldn't extract a thumbnail: {e}") from e
    if out.returncode != 0 or not out.stdout:
        raise HTTPException(502, "couldn't extract a thumbnail")
    return Response(content=out.stdout, media_type="image/jpeg")


def _encode_verdict(row: dict, settings: dict) -> dict:
    """Same checks as scanner.is_candidate(), but with a reason attached - for the Files view's
    manual "check if worth encoding" button, where a bare yes/no isn't enough to explain why."""
    if row.get("error"):
        return {"worth_encoding": False, "reason": row["error"]}
    if not row.get("codec"):
        return {"worth_encoding": False, "reason": "not a readable video file"}
    if row["codec"] in settings["skip_codecs"]:
        return {"worth_encoding": False, "reason": f"already {row['codec']}"}
    if (row.get("size") or 0) < settings["min_size_mb"] * 1024 * 1024:
        return {"worth_encoding": False, "reason": "smaller than the configured minimum size"}
    if row.get("note"):
        return {"worth_encoding": False, "reason": row["note"]}
    if is_already_efficient(row, settings):
        return {"worth_encoding": False, "reason": "already efficient for its resolution/frame rate"}
    return {"worth_encoding": True, "reason": None}


class BrowseCheckReq(BaseModel):
    paths: list[str]


@app.post("/api/browse/check", dependencies=[Depends(require_admin)])
def browse_check(req: BrowseCheckReq):
    """Probes one or more files picked in the Files view (regardless of whether they're under a
    configured library root) and reports whether each looks worth encoding - the manual
    alternative to waiting for/relying on the regular library scan. Probing also upserts the
    `files` row, same as a scan would, so these paths become queueable via the existing
    /api/queue right after (it already accepts any known path, candidate or not)."""
    settings = db.get_settings()
    exts = {e.lower() for e in settings["video_exts"]}
    out = []
    for raw in req.paths:
        p = _check_dir(raw)
        if os.path.splitext(p)[1].lower() not in exts:
            out.append({"path": p, "error": "not a recognized video extension", "worth_encoding": False})
            continue
        try:
            st = os.stat(p)
        except OSError as e:
            out.append({"path": p, "error": str(e), "worth_encoding": False})
            continue
        if not os.path.isfile(p):
            out.append({"path": p, "error": "not a file", "worth_encoding": False})
            continue
        known = db.q1("SELECT * FROM files WHERE path=?", (p,))
        if known and known["size"] == st.st_size and abs((known["mtime"] or 0) - st.st_mtime) < 1:
            row = known
        else:
            root = next((r for r in settings["library_roots"]
                         if p == r.rstrip("/") or p.startswith(r.rstrip("/") + "/")), os.path.dirname(p))
            row = upsert_file(p, root, st)
        out.append({"path": p, "codec": row.get("codec"), "width": row.get("width"), "height": row.get("height"),
                    "bitrate": row.get("bitrate"), "size": row.get("size"), **_encode_verdict(row, settings)})
    return {"results": out}


@app.delete("/api/files", dependencies=[Depends(require_admin)])
def file_delete(path: str):
    p = _check_mutable(path)
    if not os.path.exists(p):
        raise HTTPException(404, "not found")
    if os.path.isdir(p):
        shutil.rmtree(p)
    else:
        os.remove(p)
    return {"ok": True}


class FileRename(BaseModel):
    path: str
    new_name: str


@app.post("/api/files/rename", dependencies=[Depends(require_admin)])
def file_rename(req: FileRename):
    p = _check_mutable(req.path)
    if not os.path.exists(p):
        raise HTTPException(404, "not found")
    name = req.new_name.strip()
    if not name or "/" in name or name in (".", ".."):
        raise HTTPException(400, "invalid name")
    dest = os.path.join(os.path.dirname(p), name)
    if os.path.exists(dest):
        raise HTTPException(400, f"'{name}' already exists there")
    os.rename(p, dest)
    return {"ok": True, "path": dest}


class FileMove(BaseModel):
    path: str
    dest_dir: str


@app.post("/api/files/move", dependencies=[Depends(require_admin)])
def file_move(req: FileMove):
    src = _check_mutable(req.path)
    dest_dir = _check_mutable(req.dest_dir)
    if not os.path.exists(src):
        raise HTTPException(404, "source not found")
    if not os.path.isdir(dest_dir):
        raise HTTPException(400, "destination must be an existing folder")
    dest = os.path.join(dest_dir, os.path.basename(src))
    if os.path.normpath(dest_dir) == os.path.dirname(os.path.normpath(src)):
        raise HTTPException(400, "already in that folder")
    if os.path.exists(dest):
        raise HTTPException(400, f"'{os.path.basename(src)}' already exists there")
    shutil.move(src, dest)  # handles crossing filesystems (e.g. a different drive) on its own
    return {"ok": True, "path": dest}


class FilesMoveBatch(BaseModel):
    paths: list[str]
    dest_dir: str


@app.post("/api/files/move-batch", dependencies=[Depends(require_admin)])
def files_move_batch(req: FilesMoveBatch):
    """Queues one 'file_move' resolve job per path (see _move_file_to_dir/_run_resolve_job) - the
    Files view's bulk 'move selected' action. One job per file rather than one job for the whole
    batch so a single bad file (already exists at the destination, got deleted meanwhile, ...)
    only fails that one entry instead of the rest; the dashboard polls GET /api/files/move-jobs
    with the returned ids for a progress bar."""
    dest_dir = _check_mutable(req.dest_dir)
    if not req.paths:
        raise HTTPException(400, "pick at least one file")
    job_ids = [_enqueue_resolve("file_move", {"path": p, "dest_dir": dest_dir}) for p in req.paths]
    return {"job_ids": job_ids}


@app.get("/api/files/move-jobs", dependencies=[Depends(require_admin)])
def files_move_jobs(ids: str):
    """Status of exactly the job ids a previous move-batch call returned - everything the Files
    view's progress bar needs (how many of the batch are done, which one's running right now)."""
    try:
        id_list = [int(x) for x in ids.split(",") if x.strip()]
    except ValueError as e:
        raise HTTPException(400, "ids must be a comma-separated list of job ids") from e
    if not id_list:
        return {"jobs": []}
    rows = db.q(f"SELECT id, status, step, message FROM resolve_jobs WHERE id IN ({','.join('?' * len(id_list))})",
               id_list)
    return {"jobs": rows}


@app.get("/api/unidentified", dependencies=[Depends(auth)])
def unidentified():
    s = db.get_settings()
    if not s["jellyfin_api_key"]:
        return {"items": [], "has_jellyfin_key": False}
    return {"items": jellyfin.unidentified(s["jellyfin_api_key"]), "has_jellyfin_key": True}


@app.get("/api/empty-dirs", dependencies=[Depends(auth)])
def empty_dirs():
    """Run on demand (a button, not a background schedule) - just a directory-structure walk, no
    file probing, so it's fast enough to do synchronously even for a large library."""
    return {"dirs": find_empty_dirs(db.get_settings()["library_roots"])}


@app.get("/api/settings")
def get_settings(role: str = Depends(auth)):
    if role != "admin":
        # Just enough for the viewer-visible forms (add torrent/feed) to prefill a default folder -
        # nothing credential- or layout-sensitive (jellyfin_api_key, qbit/jellyfin users, ports, ...).
        return {"default_save_root": db.get_settings()["default_save_root"]}
    s = db.get_settings()
    s["_qbit_user"] = qbit.user
    s["_qbit_port"] = os.environ.get("QBIT_WEBUI_PORT", "8080")
    s["_jellyfin_port"] = os.environ.get("JELLYFIN_PORT", "8096")
    s["_qbit_password"] = qbit.password
    s["_jellyfin_user"] = jellyfin.user
    s["_viewer_enabled"] = bool(VIEWER_PASSWORD)
    return s


@app.put("/api/settings", dependencies=[Depends(require_admin)])
def put_settings(values: dict[str, Any]):
    before = set(db.get_settings()["library_roots"]) if "library_roots" in values else set()
    try:
        out = db.set_settings(values)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e)) from e
    removed = before - set(out["library_roots"])
    for root in removed:
        _forget_library_root(root)
    return out


class NotifyTestReq(BaseModel):
    url: str


@app.post("/api/notify/test", dependencies=[Depends(require_admin)])
def notify_test(req: NotifyTestReq):
    """Sends one real notification right away to whatever URL is currently typed into the
    Settings field (not necessarily saved yet) - unlike the automatic notifications themselves,
    a failure here is reported instead of just logged, since the whole point is finding out
    whether it actually works before relying on it."""
    if not req.url:
        raise HTTPException(400, "enter a webhook URL first")
    try:
        notify.test(req.url)
    except notify.NotifyError as e:
        raise HTTPException(502, str(e)) from e
    return {"ok": True}


def _forget_library_root(root: str) -> None:
    """A library folder was taken out of `library_roots` - drop everything under it from the
    library (so it stops showing up as tracked/queued) rather than leaving stale rows that no
    scan will ever clean up on its own (the next scan only forgets paths under roots it still
    has in the list - see scanner.scan())."""
    prefix = root.rstrip("/")
    now = time.time()
    db.ex("UPDATE jobs SET status='canceled', finished=? WHERE status='queued' AND path LIKE ? || '/%'", (now, prefix))
    db.ex("UPDATE jobs SET status='canceling' WHERE status IN ('running','paused') AND path LIKE ? || '/%'", (prefix,))
    db.ex("DELETE FROM files WHERE path LIKE ? || '/%'", (prefix,))


# ------------------------------------------------------------------ static UI
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/", StaticFiles(directory=STATIC), name="static")
