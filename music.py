"""
Spotify for the AETHON speaker.

Two halves:
  * librespot / raspotify turns the Pi itself into a Spotify Connect device
    (the audio comes out of the Bluetooth speaker like everything else)
  * this file talks to the Spotify Web API to search and to control playback
    on that device

Only the tokens live on the Pi, in ~/.config/aethon/spotify.json (chmod 600).
Nothing is logged except song titles.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests

log = logging.getLogger("aethon.music")

CONF = Path(os.environ.get("AETHON_SPOTIFY_CONF", Path.home() / ".config/aethon/spotify.json"))
API = os.environ.get("SPOTIFY_API_BASE", "https://api.spotify.com/v1")
ACCOUNTS = os.environ.get("SPOTIFY_ACCOUNTS_BASE", "https://accounts.spotify.com")
DEVICE_NAME = os.environ.get("SPOTIFY_DEVICE", "Aethon")
MARKET = os.environ.get("SPOTIFY_MARKET", "IN")
# While Aethon talks: "pause" stops the music (best on a Pi 4, where Bluetooth
# cannot carry music and speech at the same time), "volume" only turns it down.
DUCK_MODE = os.environ.get("SPOTIFY_DUCK", "pause").strip().lower()
REDIRECT = os.environ.get("SPOTIFY_REDIRECT", "http://127.0.0.1:8080/callback")
SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing"


class MusicError(Exception):
    """Something to tell the user in one plain line."""


def load() -> dict:
    try:
        return json.loads(CONF.read_text())
    except Exception:  # noqa: BLE001
        return {}


def save(data: dict) -> None:
    CONF.parent.mkdir(parents=True, exist_ok=True)
    CONF.write_text(json.dumps(data))
    os.chmod(CONF, 0o600)


def configured() -> bool:
    d = load()
    return bool(d.get("refresh_token") and d.get("client_id"))


# ── one-time login ─────────────────────────────────────────────────────────
class _Catch(BaseHTTPRequestHandler):
    code: str | None = None
    state: str = ""

    def do_GET(self):  # noqa: N802
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        got_state = q.get("state", [""])[0]
        ok = got_state == _Catch.state and "code" in q
        if ok:
            _Catch.code = q["code"][0]
        elif q.get("error"):
            print("  Spotify said:", q["error"][0])
        elif "code" in q and got_state != _Catch.state:
            print("  Old link used. Copy the NEW link printed above and open that one.")
        else:
            print("  Callback without a code:", {k: v for k, v in q.items() if k != "code"})
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        msg = "Aethon is connected to Spotify. You can close this tab." if ok else "Login failed, try again."
        self.wfile.write(f"<html><body style='font-family:sans-serif'><h3>{msg}</h3></body></html>".encode())

    def log_message(self, *a):  # keep the console clean
        pass


def login(client_id: str, client_secret: str, open_browser: bool = False) -> None:
    """Authorisation-code login. Prints the URL to open on your laptop."""
    _Catch.code = None
    _Catch.state = secrets.token_urlsafe(16)
    url = ACCOUNTS + "/authorize?" + urllib.parse.urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": REDIRECT,
        "scope": SCOPES, "state": _Catch.state,
    })
    port = int(urllib.parse.urlparse(REDIRECT).port or 8080)
    srv = HTTPServer(("127.0.0.1", port), _Catch)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    print("\n1. On your laptop keep the SSH tunnel open:  ssh -L 8080:localhost:8080 aethon@<pi-ip>")
    print("2. Open this link in your laptop browser and press Agree:\n")
    print(url + "\n")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass

    print("Waiting for the browser... (Ctrl+C only if you want to give up)")
    print("If Spotify says server_error: wait a few minutes (a new app needs time),")
    print("check 'Web API' is ticked in the app settings, and log in with the same")
    print("Spotify account that created the app.")
    for _ in range(300):                      # wait up to 5 minutes
        if _Catch.code:
            break
        time.sleep(1)
    srv.shutdown()
    if not _Catch.code:
        raise MusicError("No answer from Spotify. Check the tunnel and try again.")

    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    r = requests.post(ACCOUNTS + "/api/token", timeout=20,
                      headers={"Authorization": "Basic " + basic,
                               "Content-Type": "application/x-www-form-urlencoded"},
                      data={"grant_type": "authorization_code", "code": _Catch.code,
                            "redirect_uri": REDIRECT})
    if r.status_code != 200:
        detail = ""
        try:
            j = r.json()
            detail = " " + str(j.get("error_description") or j.get("error") or "")
        except Exception:  # noqa: BLE001
            detail = " " + r.text[:120]
        hint = ""
        if r.status_code in (400, 401):
            hint = ("  ->  usually a wrong or rotated Client Secret. Copy the secret again "
                    "from the Spotify dashboard (Settings > View client secret) and rerun.")
        raise MusicError(f"Spotify refused the login ({r.status_code}).{detail}{hint}")
    tok = r.json()
    save({"client_id": client_id, "client_secret": client_secret,
          "refresh_token": tok["refresh_token"], "access_token": tok["access_token"],
          "expires_at": time.time() + tok.get("expires_in", 3600) - 60})
    print("Spotify connected. Token saved to", CONF)


# ── the client the assistant uses ──────────────────────────────────────────
class Spotify:
    def __init__(self) -> None:
        self.d = load()
        if not self.d.get("refresh_token"):
            raise MusicError("Spotify is not connected on the speaker yet.")
        self._device_id = ""
        self._ducked_from: int | None = None
        self._paused_by_us = False

    # auth
    def _token(self) -> str:
        if self.d.get("access_token") and time.time() < self.d.get("expires_at", 0):
            return self.d["access_token"]
        basic = base64.b64encode(f"{self.d['client_id']}:{self.d['client_secret']}".encode()).decode()
        r = requests.post(ACCOUNTS + "/api/token", timeout=20,
                          headers={"Authorization": "Basic " + basic},
                          data={"grant_type": "refresh_token", "refresh_token": self.d["refresh_token"]})
        if r.status_code != 200:
            raise MusicError("Spotify login expired. Run the Spotify setup again.")
        tok = r.json()
        self.d["access_token"] = tok["access_token"]
        self.d["expires_at"] = time.time() + tok.get("expires_in", 3600) - 60
        if tok.get("refresh_token"):
            self.d["refresh_token"] = tok["refresh_token"]
        save(self.d)
        return self.d["access_token"]

    def _call(self, method: str, path: str, **kw):
        r = requests.request(method, API + path, timeout=20,
                             headers={"Authorization": "Bearer " + self._token()}, **kw)
        if r.status_code == 401:               # token died early
            self.d.pop("access_token", None)
            r = requests.request(method, API + path, timeout=20,
                                 headers={"Authorization": "Bearer " + self._token()}, **kw)
        if r.status_code == 429:
            raise MusicError("Spotify is rate limiting us, try again in a moment.")
        if r.status_code == 403:
            # 403 ke bohot kaaran hai - Premium na hona sirf ek hai. Spotify
            # khud reason bhejta hai; use chhupa dene se galat jagah dhoondte
            # reh jaate hai (ek poori shaam isi me gayi thi).
            reason = ""
            try:
                reason = (r.json().get("error") or {}).get("reason") or ""
            except Exception:  # noqa: BLE001
                pass
            if reason == "PREMIUM_REQUIRED":
                raise MusicError("Spotify refused that - a Premium account is needed for playback control.")
            raise MusicError(
                "Spotify refused that" + (f" ({reason})" if reason else "")
                + ". Check the linked account and that the Aethon speaker is running."
            )
        if r.status_code == 404 and "player" in path:
            raise MusicError("No active Spotify player. Is the Aethon speaker device running?")
        if r.status_code >= 400:
            raise MusicError(f"Spotify error {r.status_code}.")
        if r.status_code == 204 or not r.content:
            return {}
        return r.json()

    # devices
    def devices(self) -> list[dict]:
        return self._call("GET", "/me/player/devices").get("devices", [])

    def device_id(self, refresh: bool = False) -> str:
        if self._device_id and not refresh:
            return self._device_id
        devs = self.devices()
        mine = [d for d in devs if d.get("name", "").lower() == DEVICE_NAME.lower()]
        active = [d for d in devs if d.get("is_active")]
        pick = (mine or active or devs)
        if not pick:
            raise MusicError(f"I can't see the {DEVICE_NAME} speaker in Spotify. Check that the Spotify service is running on the Pi.")
        self._device_id = pick[0]["id"]
        return self._device_id

    # search + play
    def search(self, query: str, kind: str = "track") -> dict:
        kind = kind if kind in ("track", "album", "artist", "playlist") else "track"
        res = self._call("GET", "/search", params={"q": query, "type": kind, "limit": 5, "market": MARKET})
        items = (res.get(kind + "s") or {}).get("items") or []
        items = [i for i in items if i]
        if not items:
            raise MusicError(f"I couldn't find {query} on Spotify.")
        return items[0]

    def play(self, query: str = "", kind: str = "track") -> dict:
        dev = self.device_id(refresh=True)
        if not query:
            self._call("PUT", "/me/player/play", params={"device_id": dev})
            return self.now_playing()
        item = self.search(query, kind)
        body: dict = {}
        if kind == "track":
            body["uris"] = [item["uri"]]
        else:
            body["context_uri"] = item["uri"]
        self._call("PUT", "/me/player/play", params={"device_id": dev}, json=body)
        who = ", ".join(a["name"] for a in item.get("artists", [])[:2]) if item.get("artists") else ""
        return {"name": item.get("name", ""), "artist": who, "kind": kind}

    def is_playing(self) -> bool | None:
        """True / False, or None when Spotify would not say."""
        try:
            st = self.state()
        except MusicError:
            return None
        if not st:
            return False
        return bool(st.get("is_playing"))

    def _pause_raw(self) -> None:
        try:
            self._call("PUT", "/me/player/pause")
        except MusicError:
            # Spotify refuses a pause when the track is already paused, and it
            # answers 404 once the device has gone idle. Neither is a failure -
            # the music is off either way. Only still-playing counts as failed.
            if self.is_playing() is True:
                raise

    def pause(self) -> None:
        # an explicit pause by the user wins: nothing may auto-resume it later
        self._paused_by_us = False
        self._ducked_from = None
        self._pause_raw()

    def _resume_raw(self) -> None:
        try:
            self._call("PUT", "/me/player/play", params={"device_id": self.device_id()})
        except MusicError:
            if self.is_playing():
                return
            # the speaker may have dropped out of Spotify while it was paused -
            # look the device up again and hand playback back to it
            self._call("PUT", "/me/player/play", params={"device_id": self.device_id(refresh=True)})

    def resume(self) -> None:
        self._paused_by_us = False
        self._resume_raw()

    def next(self) -> None:
        self._call("POST", "/me/player/next")

    def previous(self) -> None:
        self._call("POST", "/me/player/previous")

    def volume(self, percent: int) -> None:
        percent = max(0, min(100, int(percent)))
        self._call("PUT", "/me/player/volume", params={"volume_percent": percent,
                                                       "device_id": self.device_id()})

    def state(self) -> dict:
        return self._call("GET", "/me/player") or {}

    def now_playing(self) -> dict:
        st = self.state()
        item = (st or {}).get("item") or {}
        if not item:
            return {"playing": False}
        return {"playing": bool(st.get("is_playing")),
                "name": item.get("name", ""),
                "artist": ", ".join(a["name"] for a in item.get("artists", [])[:2]),
                "volume": (st.get("device") or {}).get("volume_percent")}

    # get out of the way while Aethon talks
    def duck(self, to_percent: int = 20) -> None:
        if self._ducked_from is not None or self._paused_by_us:
            return
        st = self.state()
        if not st or not st.get("is_playing"):
            return
        if DUCK_MODE == "volume":
            now = (st.get("device") or {}).get("volume_percent")
            if now is None or now <= to_percent:
                return
            self._ducked_from = now
            try:
                self.volume(to_percent)
            except MusicError:
                self._ducked_from = None
            return
        try:                                   # pause: frees the Bluetooth link
            self._paused_by_us = True          # set first: unduck must always resume
            self._pause_raw()
        except MusicError:
            self._paused_by_us = False

    def unduck(self) -> None:
        if self._paused_by_us:
            self._paused_by_us = False
            try:
                time.sleep(0.2)                # let the speaker settle first
                self._resume_raw()
            except MusicError:
                pass
        if self._ducked_from is None:
            return
        back, self._ducked_from = self._ducked_from, None
        try:
            self.volume(back)
        except MusicError:
            pass
