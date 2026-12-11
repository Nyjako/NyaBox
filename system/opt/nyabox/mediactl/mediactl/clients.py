"""Small API clients for qBittorrent (WebUI API v2) and Jellyfin."""
from __future__ import annotations

import json
import logging
import os
import threading
import time

import httpx

log = logging.getLogger("mediactl.clients")


class ServiceError(Exception):
    pass


class QBit:
    def __init__(self, url: str | None = None, user: str | None = None, password: str | None = None):
        self.url = (url or os.environ.get("QBIT_URL", "http://qbittorrent:8080")).rstrip("/")
        self.user = user or os.environ.get("QBIT_USERNAME", "admin")
        self.password = password or os.environ.get("QBIT_PASSWORD", "")
        self._client = httpx.Client(base_url=self.url + "/api/v2", timeout=15)
        self._lock = threading.Lock()
        self._logged_in = False

    def _login(self) -> None:
        r = self._client.post("/auth/login", data={"username": self.user, "password": self.password})
        # qBittorrent <= 4.x: 200 + body "Ok."/"Fails.". qBittorrent 5.x: 204 + Set-Cookie, or 401.
        if r.status_code not in (200, 204) or r.text.strip() == "Fails.":
            raise ServiceError("qBittorrent login failed (wrong password in /etc/nyabox/.env?)")
        self._logged_in = True

    def _req(self, method: str, path: str, **kw) -> httpx.Response:
        with self._lock:
            try:
                if not self._logged_in:
                    self._login()
                r = self._client.request(method, path, **kw)
                if r.status_code == 403:
                    self._login()
                    r = self._client.request(method, path, **kw)
            except httpx.HTTPError as e:
                self._logged_in = False
                raise ServiceError(f"qBittorrent not reachable: {e}") from e
        if r.status_code >= 400:
            raise ServiceError(f"qBittorrent {path}: HTTP {r.status_code} {r.text[:200]}")
        return r

    # ---- general
    def version(self) -> str:
        return self._req("GET", "/app/version").text

    def ensure_prefs(self) -> None:
        """Settings the rest of the system relies on (port must match the firewall/compose mapping)."""
        prefs = {"rss_processing_enabled": True, "rss_auto_downloading_enabled": True, "upnp": True}
        port = os.environ.get("TORRENT_PORT", "")
        if port.isdigit():
            prefs["listen_port"] = int(port)
            prefs["random_port"] = False
        self._req("POST", "/app/setPreferences", data={"json": json.dumps(prefs)})

    def preferences(self) -> dict:
        return self._req("GET", "/app/preferences").json()

    def set_preferences(self, prefs: dict) -> None:
        self._req("POST", "/app/setPreferences", data={"json": json.dumps(prefs)})

    def transfer_info(self) -> dict:
        info = self._req("GET", "/transfer/info").json()
        info["alt_speed"] = self._req("GET", "/transfer/speedLimitsMode").text.strip() == "1"
        return info

    def toggle_alt_speed(self) -> None:
        self._req("POST", "/transfer/toggleSpeedLimitsMode")

    # ---- torrents
    def torrents(self) -> list[dict]:
        return self._req("GET", "/torrents/info", params={"sort": "added_on", "reverse": "true"}).json()

    def add_magnet(self, urls: str, save_path: str | None) -> None:
        data = {"urls": urls}
        if save_path:
            data["savepath"] = save_path
        self._req("POST", "/torrents/add", data=data)

    def delete(self, hashes: str, delete_files: bool) -> None:
        self._req("POST", "/torrents/delete", data={"hashes": hashes, "deleteFiles": str(delete_files).lower()})

    def set_paused(self, hashes: str, paused: bool) -> None:
        # qBittorrent 5 renamed pause/resume to stop/start; try new names first.
        new, old = ("stop", "pause") if paused else ("start", "resume")
        try:
            self._req("POST", f"/torrents/{new}", data={"hashes": hashes})
        except ServiceError:
            self._req("POST", f"/torrents/{old}", data={"hashes": hashes})

    # ---- RSS
    def feeds(self) -> dict[str, dict]:
        items = self._req("GET", "/rss/items", params={"withData": "true"}).json()
        out: dict[str, dict] = {}

        def walk(node: dict, prefix: str = "") -> None:
            for name, v in node.items():
                if isinstance(v, dict) and "url" in v:
                    out[prefix + name] = v
                elif isinstance(v, dict):
                    walk(v, prefix + name + "\\")
        walk(items)
        return out

    def add_feed(self, url: str, name: str) -> None:
        self._req("POST", "/rss/addFeed", data={"url": url, "path": name})

    def remove_item(self, name: str) -> None:
        self._req("POST", "/rss/removeItem", data={"path": name})

    def refresh_feed(self, name: str) -> None:
        self._req("POST", "/rss/refreshItem", data={"itemPath": name})

    def rules(self) -> dict[str, dict]:
        return self._req("GET", "/rss/rules").json()

    def set_rule(self, name: str, feed_url: str, save_path: str, must_contain: str = "",
                 must_not_contain: str = "", use_regex: bool = False, enabled: bool = True) -> None:
        rule = {
            "enabled": enabled, "mustContain": must_contain, "mustNotContain": must_not_contain,
            "useRegex": use_regex, "episodeFilter": "", "smartFilter": False, "previouslyMatchedEpisodes": [],
            "affectedFeeds": [feed_url], "ignoreDays": 0, "lastMatch": "", "addPaused": False,
            "assignedCategory": "",
            # qBittorrent <= 4.5 reads savePath, 4.6+/5.x read torrentParams.
            "savePath": save_path,
            "torrentParams": {"save_path": save_path, "use_auto_tmm": False, "category": "", "tags": [],
                              "stopped": False},
        }
        self._req("POST", "/rss/setRule", data={"ruleName": name, "ruleDef": json.dumps(rule)})

    def remove_rule(self, name: str) -> None:
        self._req("POST", "/rss/removeRule", data={"ruleName": name})

    def matching(self, name: str) -> dict:
        return self._req("GET", "/rss/matchingArticles", params={"ruleName": name}).json()


class Jellyfin:
    def __init__(self, url: str | None = None, user: str | None = None, password: str | None = None):
        self.url = (url or os.environ.get("JELLYFIN_URL", "http://jellyfin:8096")).rstrip("/")
        self.user = user or os.environ.get("JELLYFIN_USERNAME", "nyabox")
        self.password = password or os.environ.get("JELLYFIN_PASSWORD", "")
        self._client = httpx.Client(base_url=self.url, timeout=8)
        self._cache: tuple[float, int | None] = (0.0, None)

    def _headers(self, key: str) -> dict:
        return {"Authorization": f'MediaBrowser Token="{key}"'}

    def public_info(self) -> dict:
        try:
            return self._client.get("/System/Info/Public").json()
        except (httpx.HTTPError, ValueError) as e:
            raise ServiceError(f"Jellyfin not reachable: {e}") from e

    def active_streams(self, api_key: str) -> int | None:
        """Number of sessions currently playing (not paused). None = unknown (no key / error)."""
        if not api_key:
            return None
        ts, val = self._cache
        if time.time() - ts < 10:
            return val
        try:
            r = self._client.get("/Sessions", params={"activeWithinSeconds": 300}, headers=self._headers(api_key))
            r.raise_for_status()
            n = sum(1 for s in r.json()
                    if s.get("NowPlayingItem") and not (s.get("PlayState") or {}).get("IsPaused"))
        except (httpx.HTTPError, ValueError) as e:
            log.warning("Jellyfin sessions check failed: %s", e)
            n = None
        self._cache = (time.time(), n)
        return n

    def sessions(self, api_key: str) -> list[dict]:
        if not api_key:
            return []
        try:
            r = self._client.get("/Sessions", params={"activeWithinSeconds": 300}, headers=self._headers(api_key))
            r.raise_for_status()
        except httpx.HTTPError:
            return []
        out = []
        for s in r.json():
            item = s.get("NowPlayingItem")
            if not item:
                continue
            ti = s.get("TranscodingInfo") or {}
            out.append({
                "user": s.get("UserName"), "client": s.get("Client"), "device": s.get("DeviceName"),
                "title": item.get("SeriesName", "") + (" - " if item.get("SeriesName") else "") + item.get("Name", ""),
                "paused": (s.get("PlayState") or {}).get("IsPaused", False),
                "method": (s.get("PlayState") or {}).get("PlayMethod"),
                "transcode": bool(ti), "hw": ti.get("HardwareAccelerationType"),
            })
        return out

    def unidentified(self, api_key: str) -> list[dict]:
        """Series/Movies Jellyfin has in its library but couldn't match to an online metadata
        source (no ProviderIds) - almost always means the folder name doesn't follow a pattern
        Jellyfin recognizes (missing year, odd punctuation, a release-group tag in the way, ...).
        """
        if not api_key:
            return []
        try:
            r = self._client.get("/Items", params={
                "Recursive": "true", "IncludeItemTypes": "Series,Movie", "Fields": "ProviderIds,Path",
            }, headers=self._headers(api_key))
            r.raise_for_status()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("Jellyfin unidentified-items check failed: %s", e)
            return []
        return [{"name": i.get("Name"), "path": i.get("Path"), "type": i.get("Type")}
                for i in r.json().get("Items", []) if not i.get("ProviderIds") and i.get("Path")]

    def refresh_library(self, api_key: str) -> bool:
        if not api_key:
            return False
        try:
            self._client.post("/Library/Refresh", headers=self._headers(api_key)).raise_for_status()
            return True
        except httpx.HTTPError as e:
            log.warning("Jellyfin refresh failed: %s", e)
            return False

    _APP_AUTH = 'MediaBrowser Client="NyaBox", Device="nyabox", DeviceId="nyabox-mediactl", Version="1.0.0"'

    def run_startup_wizard(self, username: str, password: str) -> None:
        """Create the first admin account and finish Jellyfin's setup wizard, so nobody has to
        click through it by hand. Only valid while StartupWizardCompleted is still false.

        GET /Startup/User lazily initializes Jellyfin's user manager as a side effect; POST
        /Startup/User doesn't, and 404s if nothing else has triggered that init yet (observed:
        can otherwise stay 404 for a long and unpredictable time after the server comes up).
        So fetch it once first, purely to force that initialization before creating the user."""
        try:
            self._client.get("/Startup/User").raise_for_status()
            self._client.post("/Startup/User", json={"Name": username, "Password": password}).raise_for_status()
            self._client.post("/Startup/RemoteAccess",
                               json={"EnableRemoteAccess": True, "EnableAutomaticPortMapping": False}).raise_for_status()
            self._client.post("/Startup/Complete").raise_for_status()
        except httpx.HTTPError as e:
            raise ServiceError(f"Jellyfin startup wizard failed: {e}") from e

    def authenticate(self, username: str, password: str) -> str:
        """Log in as a user and return a session AccessToken (tied to that user, unlike an API key)."""
        try:
            r = self._client.post("/Users/AuthenticateByName", json={"Username": username, "Pw": password},
                                   headers={"X-Emby-Authorization": self._APP_AUTH})
            r.raise_for_status()
            return r.json()["AccessToken"]
        except (httpx.HTTPError, KeyError, ValueError) as e:
            raise ServiceError(f"Jellyfin login failed (wrong password in /etc/nyabox/.env?): {e}") from e

    def create_api_key(self, username: str, password: str, app: str = "NyaBox") -> str:
        """Log in and mint a permanent API key for `app`, returning its token."""
        token = self.authenticate(username, password)
        headers = self._headers(token)
        try:
            self._client.post("/Auth/Keys", params={"app": app}, headers=headers).raise_for_status()
            keys = self._client.get("/Auth/Keys", headers=headers).json().get("Items", [])
        except (httpx.HTTPError, ValueError) as e:
            raise ServiceError(f"Jellyfin API key creation failed: {e}") from e
        for k in keys:
            if k.get("AppName") == app:
                return k["AccessToken"]
        raise ServiceError("Jellyfin API key creation didn't return a key")

    def change_password(self, username: str, current_password: str, new_password: str) -> None:
        token = self.authenticate(username, current_password)
        try:
            self._client.post("/Users/Password", json={"CurrentPw": current_password, "NewPw": new_password},
                               headers=self._headers(token)).raise_for_status()
        except httpx.HTTPError as e:
            raise ServiceError(f"Jellyfin password change failed: {e}") from e
