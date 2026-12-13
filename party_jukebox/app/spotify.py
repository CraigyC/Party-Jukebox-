"""Spotify Web API: OAuth, search, and Spotify Connect playback on the WiiM.

The admin connects their (Premium) Spotify account once; the refresh token is
kept in the database. Guests search through that account, and tracks are played
by telling Spotify to start them on the WiiM's Spotify Connect device.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
import secrets
import time
from urllib.parse import urlencode

import httpx

from .config import Settings
from .db import DB

log = logging.getLogger("jukebox.spotify")

ACCOUNTS = "https://accounts.spotify.com"
API = "https://api.spotify.com/v1"
SCOPES = ("user-read-playback-state user-modify-playback-state user-read-currently-playing "
          "playlist-read-private playlist-read-collaborative playlist-modify-private")
COPY_HINT = "In the Spotify app, open the playlist, tap ⋯ → Add to other playlist → New playlist. That copies the songs into a playlist of your own, which the jukebox can read."
PLAYLIST_LIMIT = 500  # most tracks taken from one playlist


class SpotifyError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


QUOTA_WAIT = 10 * 60  # Spotify doesn't say when a used-up quota comes back: ask again this often


class SpotifyRateLimited(SpotifyError):
    """Spotify asked us to stop for a while (429). `until` is when we may ask again."""

    def __init__(self, message: str, until: float):
        super().__init__(message, 429)
        self.until = until


class Spotify:
    def __init__(self, settings: Settings, db: DB):
        self.s = settings
        self.db = db
        self.http = httpx.AsyncClient(timeout=10)
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._device_id: str | None = None
        self._last_target: str | None = None  # the device the last song was sent to
        self._target_active = False  # it's the device Spotify is already playing on
        self._modes_set: tuple[str, float] = ("", 0.0)  # speaker repeat/shuffle were last turned off on
        self.blocked_until = 0.0  # Spotify said "too many requests": no calls before this
        self._blocked_message = ""

    # -- auth --------------------------------------------------------------
    @property
    def configured(self) -> bool:
        return self.s.spotify_configured

    def config_problem(self) -> str:
        """Catch the common mistake of entering a Spotify username/password instead of the app's codes."""
        if not self.configured:
            return ""
        looks_ok = lambda v: re.fullmatch(r"[0-9a-fA-F]{32}", v.strip()) is not None  # noqa: E731
        if not looks_ok(self.s.spotify_client_id) or not looks_ok(self.s.spotify_client_secret):
            return ("The Spotify client ID and secret aren't your Spotify login. They're two 32-character codes "
                    "from an app you create at developer.spotify.com (Dashboard → Create app → Settings). "
                    "Put those in the add-on options, then restart the add-on.")
        return ""

    @property
    def connected(self) -> bool:
        return self.configured and bool(self.db.get_kv("spotify_refresh_token"))

    def authorize_url(self) -> tuple[str, str]:
        state = secrets.token_urlsafe(16)
        q = urlencode({
            "client_id": self.s.spotify_client_id,
            "response_type": "code",
            "redirect_uri": self.s.spotify_redirect_uri,
            "scope": SCOPES,
            "state": state,
        })
        return f"{ACCOUNTS}/authorize?{q}", state

    def _basic(self) -> str:
        raw = f"{self.s.spotify_client_id}:{self.s.spotify_client_secret}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    async def _token_request(self, data: dict) -> dict:
        r = await self.http.post(f"{ACCOUNTS}/api/token", data=data, headers={"Authorization": self._basic()})
        if r.status_code != 200:
            raise SpotifyError(f"token request failed: {r.status_code} {r.text[:200]}")
        tok = r.json()
        self._access_token = tok["access_token"]
        self._expires_at = time.time() + tok.get("expires_in", 3600) - 60
        if tok.get("refresh_token"):
            self.db.set_kv("spotify_refresh_token", tok["refresh_token"])
        if "scope" in tok:  # what this connection is allowed to do (older connections can't read playlists)
            self.db.set_kv("spotify_scope", tok["scope"] or "")
        return tok

    async def exchange_code(self, code: str) -> None:
        await self._token_request({
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.s.spotify_redirect_uri,
        })

    def disconnect(self) -> None:
        self.db.set_kv("spotify_refresh_token", None)
        self.db.set_kv("spotify_scope", None)
        self._access_token = None
        self._device_id = None

    async def _token(self) -> str:
        if self._access_token and time.time() < self._expires_at:
            return self._access_token
        refresh = self.db.get_kv("spotify_refresh_token")
        if not refresh:
            raise SpotifyError("Spotify is not connected (admin: use 'Connect Spotify')")
        await self._token_request({"grant_type": "refresh_token", "refresh_token": refresh})
        return self._access_token  # type: ignore[return-value]

    @property
    def blocked(self) -> bool:
        return time.time() < self.blocked_until

    def _rate_limited(self, r: httpx.Response) -> SpotifyRateLimited:
        try:
            reason = ((r.json() or {}).get("error") or {}).get("reason", "")
        except ValueError:
            reason = ""
        try:
            wait = float(r.headers.get("Retry-After", "") or 0)
        except ValueError:
            wait = 0
        if reason == "QUOTA_EXCEEDED":
            wait = max(wait, QUOTA_WAIT)
            message = ("Spotify has stopped answering this app for now: its request quota is used up "
                       "(Development Mode apps get a limited number). It recovers by itself; the jukebox "
                       f"will try again every {QUOTA_WAIT // 60} minutes.")
        else:
            wait = max(wait, 5)
            message = f"Spotify asked the jukebox to slow down; waiting {round(wait)} seconds."
        self.blocked_until = time.time() + min(wait, 3600)
        if message != self._blocked_message:
            log.warning("%s (429 %s)", message, reason or "rate limit")
        self._blocked_message = message
        return SpotifyRateLimited(message, self.blocked_until)

    async def _call(self, method: str, path: str, **kw) -> httpx.Response:
        if self.blocked:
            raise SpotifyRateLimited(self._blocked_message, self.blocked_until)
        headers = {"Authorization": f"Bearer {await self._token()}"}
        r = await self.http.request(method, f"{API}{path}", headers=headers, **kw)
        if r.status_code == 401:  # token revoked/expired early: retry once
            self._access_token = None
            headers = {"Authorization": f"Bearer {await self._token()}"}
            r = await self.http.request(method, f"{API}{path}", headers=headers, **kw)
        if r.status_code == 429:
            raise self._rate_limited(r)
        if r.status_code >= 400:
            raise SpotifyError(f"{method} {path} -> {r.status_code} {r.text[:200]}", r.status_code)
        if self._blocked_message:
            log.info("Spotify is answering again")
            self._blocked_message = ""
        return r

    # -- catalogue -----------------------------------------------------------
    @staticmethod
    def _track(item: dict) -> dict:
        images = (item.get("album") or {}).get("images") or []
        return {
            "source": "spotify",
            "source_id": item["id"],
            "title": item.get("name", ""),
            "artist": ", ".join(a["name"] for a in item.get("artists", [])),
            "album": (item.get("album") or {}).get("name", ""),
            "duration_ms": item.get("duration_ms", 0),
            # Spotify lists images largest first (640, 300, 64 px): medium for lists, large for the screen
            "art_url": (images[1] if len(images) > 1 else images[0])["url"] if images else "",
            "art_large": images[0]["url"] if images else "",
        }

    @staticmethod
    def field_query(query: str, field: str = "all") -> str:
        """Narrow a search to song titles, artists or albums with Spotify's field filters."""
        query = " ".join(query.replace('"', " ").split())
        tag = {"title": "track", "artist": "artist", "album": "album"}.get(field)
        return f'{tag}:"{query}"' if tag and query else query

    async def search(self, query: str, field: str = "all") -> list[dict]:
        params = {"q": self.field_query(query, field), "type": "track", "limit": 20}
        try:
            r = await self._call("GET", "/search", params=params)
        except SpotifyError as e:
            if e.status != 400:
                raise
            params["limit"] = 10  # some apps are held to Spotify's smaller limit
            r = await self._call("GET", "/search", params=params)
        return [self._track(i) for i in r.json().get("tracks", {}).get("items", []) if i]

    # -- playlists -------------------------------------------------------------
    @property
    def can_read_playlists(self) -> bool:
        """False when Spotify was connected before playlists were supported (reconnect to fix)."""
        scope = self.db.get_kv("spotify_scope")
        return scope is None or "playlist-read-private" in scope.split()

    def _scope_error(self, e: SpotifyError) -> SpotifyError:
        if e.status in (401, 403) and "scope" in str(e).lower():
            return SpotifyError("This Spotify connection can't read playlists yet. On the host page press "
                                "Disconnect, then Connect Spotify again.", 403)
        return e

    async def playlists(self) -> list[dict]:
        """The connected account's playlists (its own and the ones it follows)."""
        out: list[dict] = []
        try:
            me = (await self._call("GET", "/me")).json().get("id", "")
            for offset in range(0, 500, 50):
                r = await self._call("GET", "/me/playlists", params={"limit": 50, "offset": offset})
                data = r.json()
                for p in data.get("items") or []:
                    if not p:
                        continue
                    images = p.get("images") or []
                    counts = p.get("items") or p.get("tracks") or {}
                    out.append({
                        "id": p["id"], "name": p.get("name") or "Untitled",
                        "owner": (p.get("owner") or {}).get("display_name") or "",
                        # Spotify only shares the songs of playlists you own or collaborate on
                        "readable": bool(p.get("collaborative")) or (p.get("owner") or {}).get("id") == me,
                        "tracks": counts.get("total", 0) if isinstance(counts, dict) else 0,
                        "art_url": (images[-2] if len(images) > 1 else images[0])["url"] if images else "",
                    })
                if not data.get("next"):
                    break
        except SpotifyError as e:
            raise self._scope_error(e) from e
        return out

    async def playlist_tracks(self, playlist_id: str, limit: int = PLAYLIST_LIMIT) -> list[dict]:
        """Every playable Spotify track in a playlist (local files and podcast episodes are skipped)."""
        out: list[dict] = []
        paths = [f"/playlists/{playlist_id}/items", f"/playlists/{playlist_id}/tracks"]
        offset = 0
        try:
            while len(out) < limit:
                params = {"limit": 50, "offset": offset, "additional_types": "track"}
                try:
                    r = await self._call("GET", paths[0], params=params)
                except SpotifyError as e:
                    if e.status == 404 and len(paths) > 1:  # older name for the same list
                        paths.pop(0)
                        continue
                    raise
                data = r.json()
                for entry in data.get("items") or []:
                    item = (entry or {}).get("item") or (entry or {}).get("track")
                    if not item or item.get("is_local") or item.get("type", "track") != "track" or not item.get("id"):
                        continue
                    out.append(self._track(item))
                offset += 50
                if not data.get("next"):
                    break
        except SpotifyError as e:
            if e.status == 403 and "scope" not in str(e).lower():
                raise SpotifyError("Spotify won't share that playlist's songs with this app. It can only read "
                                   f"playlists you made or collaborate on. {COPY_HINT}", 403) from e
            raise self._scope_error(e) from e
        return out[:limit]

    @property
    def can_save_playlists(self) -> bool:
        """False when Spotify was connected before saving playlists was supported (reconnect to fix)."""
        scope = self.db.get_kv("spotify_scope")
        return scope is None or "playlist-modify-private" in scope.split()

    async def _post_fallback(self, paths: list[str], **kw) -> httpx.Response:
        """POST to Spotify's current endpoint name, falling back to the older one."""
        for n, path in enumerate(paths):
            try:
                return await self._call("POST", path, **kw)
            except SpotifyError as e:
                if e.status not in (404, 405) or n == len(paths) - 1:
                    raise
        raise SpotifyError("no endpoint")  # not reached

    async def create_playlist(self, name: str, description: str, track_ids: list[str]) -> str:
        """Make a private playlist on the connected account; returns its web link."""
        try:
            me = (await self._call("GET", "/me")).json().get("id", "")
            body = {"name": name[:100], "description": description[:300], "public": False}
            p = (await self._post_fallback(["/me/playlists", f"/users/{me}/playlists"], json=body)).json()
            for i in range(0, len(track_ids), 100):
                uris = [f"spotify:track:{t}" for t in track_ids[i:i + 100]]
                await self._post_fallback([f"/playlists/{p['id']}/items", f"/playlists/{p['id']}/tracks"],
                                          json={"uris": uris})
        except SpotifyError as e:
            if e.status in (401, 403):
                raise SpotifyError("This Spotify connection can't make playlists yet. On the host page press "
                                   "Disconnect, then Connect Spotify again.", 403) from e
            raise
        return (p.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/playlist/{p['id']}"

    async def get_track(self, track_id: str) -> dict:
        r = await self._call("GET", f"/tracks/{track_id}")
        return self._track(r.json())

    # -- playback ------------------------------------------------------------
    async def devices(self) -> list[dict]:
        r = await self._call("GET", "/me/player/devices")
        return r.json().get("devices", [])

    @staticmethod
    def pick_device(devices: list[dict], wanted_name: str = "") -> dict | None:
        """Choose the speaker to play on: the configured name, else something called WiiM,
        else whatever is already playing, else the only device Spotify can see."""
        if wanted_name:
            want = wanted_name.strip().lower()
            for match in (lambda n: n == want, lambda n: want in n):
                found = [d for d in devices if match(d.get("name", "").lower())]
                if found:
                    return found[0]
            return None
        speakers = [d for d in devices if (d.get("type") or "").lower() in ("speaker", "avr", "stb")]
        for test in (lambda d: "wiim" in d.get("name", "").lower(), lambda d: len(speakers) == 1 and d in speakers):
            found = [d for d in devices if test(d)]
            if found:
                return found[0]
        return devices[0] if len(devices) == 1 else None

    def choose_device(self, device_id: str | None) -> None:
        """Remember the speaker the host picked on the host page (overrides automatic choice)."""
        self.db.set_kv("spotify_device_id", device_id)
        self._device_id = device_id

    # kinds of Spotify device that are speakers (not someone's phone, laptop or car)
    SPEAKER_TYPES = ("speaker", "avr", "stb", "castaudio", "audiodongle")

    async def _target(self) -> str:
        """Where to play the next song. If a speaker is already playing (for example a WiiM group,
        which Spotify shows as its main speaker), keep going there: sending the song to one particular
        WiiM would pull it out of the group."""
        try:
            devices = await self.devices()
        except SpotifyError:
            devices = []
        active = next((d for d in devices if d.get("is_active")), None)
        self._target_active = False
        if active and (active.get("type") or "").lower() in self.SPEAKER_TYPES and active.get("id"):
            if active["id"] != self._last_target:
                log.info("Spotify is already playing on '%s'; playing the next song there", active.get("name"))
            self._target_active = True
            return active["id"]
        return await self._device(devices)

    async def _device(self, devices: list[dict] | None = None) -> str:
        if self._device_id:
            return self._device_id
        chosen = self.db.get_kv("spotify_device_id")
        if chosen:
            self._device_id = chosen
            return chosen
        if devices is None:
            devices = await self.devices()
        dev = self.pick_device(devices, self.s.spotify_device_name)
        if dev:
            log.info("playing Spotify on '%s'", dev.get("name"))
            self._device_id = dev["id"]
            return self._device_id
        seen = ", ".join(f"'{d.get('name')}'" for d in devices) or "none"
        if self.s.spotify_device_name:
            what = f"Spotify can't see a speaker called '{self.s.spotify_device_name}'."
        elif devices:
            what = ("Couldn't tell which Spotify device is the WiiM. On the host page press 'Show Spotify devices' "
                    "and tap 'Use this' next to it.")
        else:
            what = "Spotify can't see the WiiM right now."
        raise SpotifyError(
            f"{what} Speakers Spotify can see: {seen}. Fix: in the Spotify app on your phone, play any song "
            "on the WiiM once (tap the speaker icon and choose it), then try again.", 404)

    async def _transfer(self, device: str) -> None:
        """Make the speaker the active Spotify device without starting anything."""
        await self._call("PUT", "/me/player", json={"device_ids": [device], "play": False})
        await asyncio.sleep(1.5)

    async def play(self, track_id: str) -> None:
        body = {"uris": [f"spotify:track:{track_id}"]}
        try:
            device = await self._target()
            self._last_target = device
            try:
                # already playing there: don't name a device, which could reset a speaker group
                where = {} if self._target_active else {"device_id": device}
                await self._call("PUT", "/me/player/play", params=where, json=body)
            except SpotifyError as e:
                if e.status != 404:
                    raise
                # idle Connect speakers often need waking up before they'll take a play command
                await self._transfer(device)
                await self._call("PUT", "/me/player/play", params={"device_id": device}, json=body)
        except SpotifyError as e:
            self._device_id = None  # device ids can change after a reboot; look it up again next time
            if e.status == 404 and self.db.get_kv("spotify_device_id"):
                raise SpotifyError(
                    "Spotify couldn't reach the chosen speaker. Make sure the WiiM is on, play any song on it once "
                    "from the Spotify app, then try again (or pick it again under 'Show Spotify devices').", 404) from e
            raise
        # don't let Spotify wander off into autoplay/shuffle after our single track
        # (once per speaker every half hour is plenty: every request counts towards Spotify's quota)
        if self._modes_set[0] == device and time.time() - self._modes_set[1] < 1800:
            return
        self._modes_set = (device, time.time())
        where = {} if self._target_active else {"device_id": device}
        for path, value in (("/me/player/repeat", "off"), ("/me/player/shuffle", "false")):
            try:
                await self._call("PUT", path, params={"state": value, **where})
            except SpotifyError:
                pass

    async def status(self) -> dict | None:
        # market=from_token makes Spotify say which song a substituted copy stands in for (linked_from)
        r = await self._call("GET", "/me/player", params={"market": "from_token", "additional_types": "track"})
        if r.status_code == 204 or not r.content:
            return None
        return r.json()

    async def pause(self) -> None:
        await self._call("PUT", "/me/player/pause")

    async def resume(self) -> None:
        await self._call("PUT", "/me/player/play")

    async def set_volume(self, volume: int) -> None:
        await self._call("PUT", "/me/player/volume", params={"volume_percent": volume})
