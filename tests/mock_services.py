"""Minimal fake qBittorrent WebUI API + Jellyfin API, for testing the dashboard without containers.

Run:  uvicorn tests.mock_services:qbit --port 18080   and   uvicorn tests.mock_services:jf --port 18096
"""
import json

from fastapi import FastAPI, Form, Request, Response

qbit = FastAPI()
STATE = {"feeds": {}, "rules": {}, "alt": False, "prefs": {
    "dl_limit": 0, "up_limit": 1024000, "alt_dl_limit": 512000, "alt_up_limit": 51200, "scheduler_enabled": True,
    "schedule_from_hour": 18, "schedule_from_min": 0, "schedule_to_hour": 23, "schedule_to_min": 30, "scheduler_days": 0,
    "queueing_enabled": True, "max_active_downloads": 3, "max_active_uploads": 3, "max_active_torrents": 5,
    "max_ratio_enabled": True, "max_ratio": 2.0, "max_seeding_time_enabled": False, "max_seeding_time": -1,
    "max_ratio_act": 0, "upnp": True, "dht": True, "pex": True, "lsd": True, "encryption": 0, "max_connec": 500,
    "max_uploads": 20, "listen_port": 6881, "save_path": "/srv/downloads"}, "torrents": [
    {"hash": "abc123", "name": "[Group] Show - 05 [1080p].mkv", "progress": 0.42, "dlspeed": 2_500_000, "upspeed": 80_000,
     "state": "downloading", "save_path": "/srv/media/anime/Show", "size": 1_400_000_000, "eta": 380, "ratio": 0.1,
     "added_on": 0, "num_seeds": 31, "num_leechs": 4},
    {"hash": "def456", "name": "Movie.2024.1080p.WEB.x264", "progress": 1.0, "dlspeed": 0, "upspeed": 120_000,
     "state": "stalledUP", "save_path": "/srv/media/movies", "size": 3_900_000_000, "eta": 8640000, "ratio": 1.4,
     "added_on": 0, "num_seeds": 0, "num_leechs": 1},
]}
PW = "qbitpw"


def authed(req: Request) -> bool:
    return req.cookies.get("SID") == "ok"


@qbit.post("/api/v2/auth/login")
def login(username: str = Form(), password: str = Form()):
    if username == "admin" and password == PW:
        r = Response("Ok.")
        r.set_cookie("SID", "ok")
        return r
    return Response("Fails.")


@qbit.api_route("/api/v2/{path:path}", methods=["GET", "POST"])
async def anything(path: str, request: Request):
    if not authed(request):
        return Response("Forbidden", status_code=403)
    form = dict(await request.form()) if request.method == "POST" else dict(request.query_params)
    if path == "app/version":
        return Response("v5.1.4")
    if path == "app/preferences":
        return STATE["prefs"]
    if path == "transfer/info":
        return {"dl_info_speed": 2_500_000, "up_info_speed": 200_000, "dl_rate_limit": STATE["prefs"]["alt_dl_limit"] if STATE["alt"] else 0,
                "up_rate_limit": STATE["prefs"]["alt_up_limit"] if STATE["alt"] else STATE["prefs"]["up_limit"],
                "connection_status": "connected"}
    if path == "transfer/speedLimitsMode":
        return Response("1" if STATE["alt"] else "0")
    if path == "transfer/toggleSpeedLimitsMode":
        STATE["alt"] = not STATE["alt"]
        return Response("")
    if path == "app/setPreferences":
        STATE["prefs"].update(json.loads(form["json"]))
        return Response("")
    if path == "torrents/info":
        return STATE["torrents"]
    if path == "torrents/add":
        STATE["torrents"].insert(0, {**STATE["torrents"][0], "hash": "new1", "name": form["urls"][:40],
                                     "save_path": form.get("savepath", "/srv/downloads"), "progress": 0})
        return Response("Ok.")
    if path in ("torrents/stop", "torrents/start", "torrents/delete"):
        if path == "torrents/delete":
            STATE["torrents"] = [t for t in STATE["torrents"] if t["hash"] != form["hashes"]]
        return Response("")
    if path == "rss/items":
        return STATE["feeds"]
    if path == "rss/addFeed":
        STATE["feeds"][form["path"]] = {"uid": "1", "url": form["url"], "articles": [{"title": "a"}] * 12,
                                        "hasError": False, "lastBuildDate": "x"}
        return Response("")
    if path == "rss/removeItem":
        STATE["feeds"].pop(form["path"], None)
        return Response("")
    if path == "rss/rules":
        return STATE["rules"]
    if path == "rss/setRule":
        STATE["rules"][form["ruleName"]] = json.loads(form["ruleDef"])
        return Response("")
    if path == "rss/removeRule":
        STATE["rules"].pop(form["ruleName"], None)
        return Response("")
    if path == "rss/refreshItem":
        return Response("")
    if path == "rss/matchingArticles":
        return {"feed": ["[Group] Show - 06 [1080p].mkv", "[Group] Show - 07 [1080p].mkv"]}
    return Response("not mocked: " + path, status_code=404)


jf = FastAPI()


@jf.get("/System/Info/Public")
def info():
    return {"Version": "10.11.11", "ServerName": "mediaserver"}


@jf.get("/Sessions")
def sessions(request: Request):
    if "jfkey" not in request.headers.get("authorization", ""):
        return Response(status_code=401)
    return [{"UserName": "kacper", "Client": "Jellyfin Android TV", "DeviceName": "Living room TV",
             "NowPlayingItem": {"Name": "Episode 4", "SeriesName": "Frieren"},
             "PlayState": {"IsPaused": False, "PlayMethod": "Transcode"},
             "TranscodingInfo": {"HardwareAccelerationType": "qsv"}}]


@jf.post("/Library/Refresh")
def refresh():
    return Response(status_code=204)
