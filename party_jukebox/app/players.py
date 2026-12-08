"""Output devices.

Every player exposes the same small async interface. Local files are played by
handing the WiiM (directly, or through Home Assistant) a URL served by this app.
Spotify tracks go through Spotify Connect (see SpotifyPlayer).
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from .config import Settings
from .spotify import Spotify

log = logging.getLogger("jukebox.players")


@dataclass
class Status:
    state: str = "unknown"          # playing | paused | stopped | unknown
    position_ms: int = 0
    duration_ms: int = 0
    ident: str | None = None        # what the device says it is playing, if it can tell us
    detail: str = ""                # human-readable description, for error messages


class ServiceError(RuntimeError):
    def __init__(self, message: str, status: int = 0, body: str = ""):
        super().__init__(message)
        self.status, self.body = status, body


class PlayerBusy(RuntimeError):
    """The speaker's source can't take another song right now (e.g. Spotify's one stream is in use).
    Try the same song again shortly instead of giving up on it."""


class Player:
    name = "base"
    start_timeout = 25  # seconds a song may take to start before the engine gives up on it
    # True when status().ident names the song the speaker is actually playing, so the engine can
    # notice the speaker moving on to something else (e.g. Music Assistant adding its own tracks)
    reports_track_changes = False
    # True when the next track can be queued on the speaker ahead of time, for gapless playback
    supports_preload = False

    async def play(self, track: dict, url: str | None) -> None: ...
    async def preload(self, track: dict, url: str | None) -> None: ...
    async def status(self) -> Status: return Status()
    async def pause(self) -> None: ...
    async def resume(self) -> None: ...
    async def stop(self) -> None: ...
    async def set_volume(self, volume: int) -> None: ...


class DummyPlayer(Player):
    """Pretends to play. Handy for trying the app without any hardware."""

    name = "dummy"

    def __init__(self):
        self.track: dict | None = None
        self.started = 0.0
        self.paused_at: float | None = None
        self.volume = 50

    async def play(self, track, url):
        log.info("[dummy] playing %s - %s (%s)", track.get("artist"), track.get("title"), url or track.get("source_id"))
        self.track, self.started, self.paused_at = track, time.time(), None

    def _pos(self) -> int:
        now = self.paused_at or time.time()
        return int((now - self.started) * 1000)

    async def status(self):
        if not self.track:
            return Status("stopped")
        dur = self.track.get("duration_ms") or 180_000
        pos = self._pos()
        if pos >= dur:
            return Status("stopped", dur, dur)
        return Status("paused" if self.paused_at else "playing", pos, dur)

    async def pause(self):
        if self.track and not self.paused_at:
            self.paused_at = time.time()

    async def resume(self):
        if self.paused_at:
            self.started += time.time() - self.paused_at
            self.paused_at = None

    async def stop(self):
        self.track = None

    async def set_volume(self, volume):
        self.volume = volume


class WiimPlayer(Player):
    """WiiM / LinkPlay HTTP API: https://<ip>/httpapi.asp?command=..."""

    name = "wiim"
    STATES = {"play": "playing", "pause": "paused", "stop": "stopped", "none": "stopped", "load": "playing"}

    def __init__(self, host: str):
        if not host:
            raise RuntimeError("PLAYER=wiim needs WIIM_HOST (the WiiM's IP address)")
        self.host = host
        # WiiM uses a self-signed certificate on the local network
        self.http = httpx.AsyncClient(timeout=6, verify=False)
        self.scheme = "https"

    async def _cmd(self, command: str) -> str:
        for scheme in (self.scheme, "http" if self.scheme == "https" else "https"):
            try:
                r = await self.http.get(f"{scheme}://{self.host}/httpapi.asp", params={"command": command})
                self.scheme = scheme
                return r.text
            except httpx.TransportError as e:
                last = e
        raise RuntimeError(f"WiiM at {self.host} unreachable: {last}")

    async def play(self, track, url):
        if not url:
            raise RuntimeError("WiiM player can only play URLs")
        await self._cmd(f"setPlayerCmd:play:{url}")

    async def status(self):
        import json

        try:
            data = json.loads(await self._cmd("getPlayerStatus"))
        except (ValueError, RuntimeError) as e:
            log.warning("WiiM status failed: %s", e)
            return Status()
        return Status(
            state=self.STATES.get(data.get("status", ""), "unknown"),
            position_ms=int(data.get("curpos") or 0),
            duration_ms=int(data.get("totlen") or 0),
            ident=f"mode:{data.get('mode')}",
        )

    async def pause(self):
        await self._cmd("setPlayerCmd:pause")

    async def resume(self):
        await self._cmd("setPlayerCmd:resume")

    async def stop(self):
        await self._cmd("setPlayerCmd:stop")

    async def set_volume(self, volume):
        await self._cmd(f"setPlayerCmd:vol:{max(0, min(100, volume))}")


class HomeAssistantPlayer(Player):
    """Plays URLs on a Home Assistant media_player (e.g. the WiiM / LinkPlay integration)."""

    name = "homeassistant"
    STATES = {"playing": "playing", "paused": "paused", "idle": "stopped", "off": "stopped",
              "on": "stopped", "standby": "stopped", "buffering": "playing"}

    def __init__(self, url: str, token: str, entity_id: str):
        if not (url and token and entity_id):
            raise RuntimeError("this speaker connection needs a Home Assistant media player entity (HA_ENTITY_ID / ha_entity_id)")
        self.url, self.entity = url, entity_id
        self.last_attrs: dict = {}
        self.http = httpx.AsyncClient(timeout=8, headers={"Authorization": f"Bearer {token}"})

    async def _service(self, domain: str, service: str, **data) -> None:
        r = await self.http.post(f"{self.url}/api/services/{domain}/{service}", json={"entity_id": self.entity, **data})
        if r.status_code >= 400:
            raise ServiceError(f"Home Assistant {domain}.{service} failed: {r.status_code} {r.text[:200]}",
                               r.status_code, r.text)

    async def play(self, track, url):
        if not url:
            raise RuntimeError("Home Assistant player can only play URLs")
        await self._service("media_player", "play_media", media_content_id=url, media_content_type="music")

    async def status(self):
        try:
            r = await self.http.get(f"{self.url}/api/states/{quote(self.entity)}")
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("Home Assistant status failed: %s", e)
            return Status()
        attrs = data.get("attributes", {})
        self.last_attrs = attrs
        pos = float(attrs.get("media_position") or 0)
        state = self.STATES.get(data.get("state", ""), "unknown")
        if state == "playing" and attrs.get("media_position_updated_at"):
            # HA only refreshes position occasionally; extrapolate from the timestamp
            from datetime import datetime

            try:
                updated = datetime.fromisoformat(attrs["media_position_updated_at"]).timestamp()
                pos += max(0.0, time.time() - updated)
            except ValueError:
                pass
        return Status(state, int(pos * 1000), int(float(attrs.get("media_duration") or 0) * 1000),
                      ident=attrs.get("media_content_id"))

    async def pause(self):
        await self._service("media_player", "media_pause")

    async def resume(self):
        await self._service("media_player", "media_play")

    async def stop(self):
        await self._service("media_player", "media_stop")

    async def set_volume(self, volume):
        await self._service("media_player", "volume_set", volume_level=max(0, min(100, volume)) / 100)


class MusicAssistantPlayer(HomeAssistantPlayer):
    """Hands every track - Spotify or local - to Music Assistant, which streams it to the speaker.

    The speaker then always plays one stream from one source, so mixing Spotify and local tracks
    doesn't make it switch inputs. Music Assistant logs into Spotify itself; this app's Spotify
    connection is still used for guests' searches.
    """

    name = "music_assistant"
    # MA may wait 15 s for a free Spotify stream and then 30 s for the first audio
    start_timeout = 60
    reports_track_changes = True
    supports_preload = True

    # ways of naming a Spotify track that different Music Assistant versions understand
    SPOTIFY_FORMATS = ("spotify://track/{id}", "https://open.spotify.com/track/{id}", "spotify:track:{id}")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._spotify_format: str | None = None  # the format that worked last time

    async def _play_media(self, media_id: str, enqueue: str = "replace", **extra) -> None:
        # "replace" starts it now; "next" queues it right after the current song (for gapless playback)
        await self._service("music_assistant", "play_media", media_id=media_id, media_type="track",
                            enqueue=enqueue, radio_mode=False, **extra)

    BUSY_MARKERS = ("concurrent source streams", "is already playing on", "timeout waiting for audio",
                    "source stalled", "no audio for")

    @classmethod
    def _busy(cls, e: ServiceError) -> bool:
        body = (e.body or str(e)).lower()
        return any(m in body for m in cls.BUSY_MARKERS)

    @staticmethod
    def _not_found(e: ServiceError) -> bool:
        return e.status in (400, 404, 500) and ("not be found" in e.body or "not found" in e.body.lower()
                                                 or "invalid" in e.body.lower())

    async def play(self, track, url):
        await self._send(track, url, "replace")

    async def preload(self, track, url):
        await self._send(track, url, "next")

    async def _send(self, track, url, enqueue: str):
        try:
            await self._send_inner(track, url, enqueue)
        except ServiceError as e:
            if self._busy(e):
                raise PlayerBusy(
                    "Music Assistant's Spotify is busy: it can only stream one song at a time, and the last one "
                    "(or the Spotify app on a phone) is still holding it. The jukebox will try again shortly.") from e
            raise

    async def _send_inner(self, track, url, enqueue: str):
        if track["source"] != "spotify":
            if not url:
                raise RuntimeError("nothing to play")
            await self._play_media(url, enqueue)
            return

        formats = list(self.SPOTIFY_FORMATS)
        if self._spotify_format:
            formats.remove(self._spotify_format)
            formats.insert(0, self._spotify_format)
        for fmt in formats:
            try:
                await self._play_media(fmt.format(id=track["source_id"]), enqueue)
                if fmt != self._spotify_format:
                    log.info("Music Assistant accepts Spotify tracks as %s", fmt.format(id="<id>"))
                self._spotify_format = fmt
                return
            except ServiceError as e:
                if self._busy(e) or not self._not_found(e):
                    raise  # busy isn't "wrong format": trying other names would only wait again
        # last resort: let Music Assistant search its own providers by title and artist
        first_artist = (track.get("artist") or "").split(",")[0].strip()
        try:
            await self._play_media(track["title"], enqueue, **({"artist": first_artist} if first_artist else {}))
            log.info("Music Assistant found '%s' by searching for it", track["title"])
        except ServiceError as e:
            if self._not_found(e):
                raise RuntimeError(
                    "Music Assistant couldn't find this Spotify track. In Music Assistant, check that Spotify is "
                    "added under Settings → Providers (music) and logged in to your Premium account.") from e
            raise

    async def status(self):
        st = await super().status()
        # MA's content ids are its own; the title/artist it reports is what we can compare
        title, artist = self.last_attrs.get("media_title") or "", self.last_attrs.get("media_artist") or ""
        st.ident = f"{title}|{artist}" if (title or artist) else None
        return st


class SpotifyPlayer(Player):
    """Spotify Connect: tells Spotify to play the track on the configured device (the WiiM)."""

    name = "spotify"

    def __init__(self, spotify: Spotify):
        self.sp = spotify
        self._asked_id: str | None = None
        self._asked_title = ""

    async def play(self, track, url):
        self._asked_id, self._asked_title = track["source_id"], track.get("title") or ""
        await self.sp.play(track["source_id"])

    @staticmethod
    def _plain(title: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", (title or "").lower())

    def _same_song(self, item: dict) -> bool:
        """Spotify often plays another copy of the song we asked for (another album, region or remaster),
        which has a different id. Treat that as our song, not as Spotify moving on."""
        if not self._asked_id:
            return False
        if (item.get("linked_from") or {}).get("id") == self._asked_id:
            return True
        a, b = self._plain(item.get("name", "")), self._plain(self._asked_title)
        return bool(a and b) and (a == b or a.startswith(b) or b.startswith(a))

    async def status(self):
        data = await self.sp.status()
        if not data:
            return Status("stopped", detail="Spotify says nothing is playing on any device")
        item = data.get("item") or {}
        device = data.get("device") or {}
        dev_id = device.get("id") or ""
        playing = bool(data.get("is_playing"))
        detail = (f"Spotify says it is {'playing' if playing else 'paused on'} '{item.get('name', 'nothing')}' "
                  f"on a {device.get('type', 'device')} ({dev_id[:6] or '?'}…)")
        return Status(
            state="playing" if playing else "paused",
            position_ms=data.get("progress_ms") or 0,
            duration_ms=item.get("duration_ms") or 0,
            ident=self._asked_id if item.get("id") != self._asked_id and self._same_song(item) else item.get("id"),
            detail=detail,
        )

    async def pause(self):
        await self.sp.pause()

    async def resume(self):
        await self.sp.resume()

    async def stop(self):
        try:
            await self.sp.pause()
        except Exception:
            pass

    async def set_volume(self, volume):
        await self.sp.set_volume(volume)


def make_local_player(s: Settings) -> Player:
    if s.player == "wiim":
        return WiimPlayer(s.wiim_host)
    if s.player in ("music_assistant", "musicassistant", "ma"):
        return MusicAssistantPlayer(s.ha_url, s.ha_token, s.ha_entity_id)
    if s.player in ("homeassistant", "ha"):
        return HomeAssistantPlayer(s.ha_url, s.ha_token, s.ha_entity_id)
    return DummyPlayer()
