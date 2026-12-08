"""Artist pictures and music videos for the now-playing screen.

Sources (all optional, results cached in the database):
* TheAudioDB (free shared key): widescreen artist "fanart", the artist's photos, and links to
  music videos on YouTube.
* Deezer: one large artist photo.
* fanart.tv (only with the host's own free key): many more widescreen backgrounds and photos.
* YouTube Data API (only with the host's own key): finds the official video when TheAudioDB has none.

Only artist names and song titles are sent.
"""
from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import parse_qs, urlparse

import httpx

from .db import DB

log = logging.getLogger("jukebox.visuals")

AUDIODB = "https://www.theaudiodb.com/api/v1/json/123"  # free shared key: up to 30 lookups a minute
DEEZER = "https://api.deezer.com"
YOUTUBE = "https://www.googleapis.com/youtube/v3/search"
FANART = "https://webservice.fanart.tv/v3/music"
MUSICBRAINZ = "https://musicbrainz.org/ws/2/artist/"
TTL = 30 * 24 * 3600         # keep what we found for a month
NEGATIVE_TTL = 7 * 24 * 3600  # look again a week after finding nothing
MAX_IMAGES = 24
FANART_MAX = 16  # from fanart.tv, most-liked first
YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def first_artist(artist: str) -> str:
    """'Daft Punk, Pharrell Williams' -> 'Daft Punk' (the lookups work best with one name)."""
    return re.split(r",|;| feat\.? | ft\.? | & ", artist or "", maxsplit=1, flags=re.I)[0].strip()


def _norm(s: str) -> str:
    """Compare titles loosely: no brackets ('(Remastered 2011)'), punctuation or case."""
    s = re.sub(r"[\(\[].*?[\)\]]", " ", (s or "").lower())
    s = re.sub(r"\s+-\s+.*$", " ", s)  # "Song - Radio Edit"
    return " ".join(re.findall(r"[a-z0-9]+", s))


def youtube_id(url: str) -> str | None:
    """The video id from any of the usual YouTube link shapes."""
    if not url:
        return None
    u = urlparse(url.strip())
    host = (u.hostname or "").lower()
    vid = None
    if host.endswith("youtu.be"):
        vid = u.path.lstrip("/").split("/")[0]
    elif "youtube" in host:
        vid = (parse_qs(u.query).get("v") or [None])[0]
        if not vid and u.path.startswith(("/embed/", "/v/", "/shorts/")):
            vid = u.path.split("/")[2]
    return vid if vid and YOUTUBE_ID.match(vid) else None


def _https(url: str | None) -> str | None:
    """Only plain https image links reach the screen (the tablet may refuse http on an https page)."""
    if not url or not isinstance(url, str):
        return None
    url = url.strip()
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return url if url.startswith("https://") and '"' not in url and "'" not in url else None


class Visuals:
    def __init__(self, db: DB, enabled: bool = True, youtube_key: str = "", fanart_key: str = ""):
        self.db, self.enabled, self.youtube_key = db, enabled, youtube_key.strip()
        self.fanart_key = fanart_key.strip()
        self.http = httpx.AsyncClient(timeout=8, headers={"User-Agent": "PartyJukebox (Home Assistant add-on)"})

    # -- cache -------------------------------------------------------------------
    def _cached(self, key: str):
        raw = self.db.get_kv(key)
        if not raw:
            return None
        try:
            entry = json.loads(raw)
        except ValueError:
            return None
        found = entry.get("value")
        age = time.time() - entry.get("at", 0)
        if age < (TTL if found else NEGATIVE_TTL):
            return entry  # {"value": ...}; value may be empty (nothing found, recently)
        return None

    def _store(self, key: str, value) -> None:
        self.db.set_kv(key, json.dumps({"value": value, "at": time.time()}))

    # -- public --------------------------------------------------------------------
    async def for_track(self, artist: str, title: str) -> dict:
        """{"images": [urls], "video": youtube id or None} for one song."""
        if not self.enabled:
            return {"images": [], "video": None}
        name = first_artist(artist)
        if not name:
            return {"images": [], "video": None}
        info = await self._artist(name)
        video = await self._video(name, title, info.get("id"))
        log.info("screen pictures for '%s': %d found%s", name, len(info.get("images", [])),
                 ", plus a music video" if video else "")
        return {"images": info.get("images", []), "video": video}

    # -- artist pictures -------------------------------------------------------------
    async def _artist(self, name: str) -> dict:
        # a new cache name when fanart.tv is turned on, so artists already seen get the extra pictures
        key = f"vis:artist2{'f' if self.fanart_key else ''}:{name.lower()}"
        cached = self._cached(key)
        if cached is not None:
            return cached["value"] or {}
        images: list[str] = []
        audiodb_id = mbid = None
        try:
            r = await self.http.get(f"{AUDIODB}/search.php", params={"s": name})
            artists = (r.json() or {}).get("artists") or []
            same = [x for x in artists if _norm(x.get("strArtist", "")) == _norm(name)]
            a = (same or artists or [None])[0]
            if a:
                audiodb_id = a.get("idArtist")
                mbid = a.get("strMusicBrainzID") or None
                # widescreen pictures first: they fill a landscape screen best
                for field in ("strArtistFanart", "strArtistFanart2", "strArtistFanart3", "strArtistFanart4",
                              "strArtistWideThumb", "strArtistThumb"):
                    url = _https(a.get(field))
                    if url and url not in images:
                        images.append(url)
        except Exception as e:  # noqa: BLE001 - a missing picture must never break the screen
            log.warning("couldn't look up pictures of %s on TheAudioDB: %s", name, e)
        # Deezer adds one more photo, for every artist
        try:
            r = await self.http.get(f"{DEEZER}/search/artist", params={"q": name, "limit": 1})
            data = (r.json() or {}).get("data") or []
            match = data and _norm(data[0].get("name", "")) == _norm(name)
            url = _https(data[0].get("picture_xl")) if match else None
            if url and url not in images:
                images.append(url)
        except Exception as e:  # noqa: BLE001
            log.warning("couldn't look up a picture of %s on Deezer: %s", name, e)
        if self.fanart_key:
            for url in await self._fanart(name, mbid):
                if url not in images:
                    images.append(url)
        value = {"id": audiodb_id, "images": images[:MAX_IMAGES]} if (images or audiodb_id) else {}
        self._store(key, value)
        return value

    async def _fanart(self, name: str, mbid: str | None) -> list[str]:
        """Widescreen backgrounds, then photos, from fanart.tv (needs the artist's MusicBrainz id)."""
        try:
            if not mbid:  # TheAudioDB didn't know it: ask MusicBrainz
                r = await self.http.get(MUSICBRAINZ, params={"query": f'artist:"{name}"', "fmt": "json", "limit": 3})
                for a in (r.json() or {}).get("artists") or []:
                    if _norm(a.get("name", "")) == _norm(name):
                        mbid = a.get("id")
                        break
            if not mbid:
                return []
            r = await self.http.get(f"{FANART}/{mbid}", params={"api_key": self.fanart_key})
            if r.status_code == 404:
                return []  # fanart.tv has nothing for this artist
            if r.status_code in (401, 403):
                log.warning("fanart.tv refused the key in the options; check it is right")
                return []
            data = r.json() or {}
            out: list[str] = []
            for kind in ("artistbackground", "artistthumb"):
                pics = sorted(data.get(kind) or [], key=lambda x: -int(x.get("likes") or 0))
                for pic in pics:
                    url = _https(pic.get("url"))
                    if url and url not in out and len(out) < FANART_MAX:
                        out.append(url)
            return out
        except Exception as e:  # noqa: BLE001 - a missing picture must never break the screen
            log.warning("couldn't look up pictures of %s on fanart.tv: %s", name, e)
            return []

    # -- music video ------------------------------------------------------------------
    async def _video(self, name: str, title: str, audiodb_id: str | None) -> str | None:
        key = f"vis:video:{name.lower()}|{_norm(title)}"
        cached = self._cached(key)
        if cached is not None:
            return cached["value"] or None
        vid = await self._audiodb_video(audiodb_id, title) if audiodb_id else None
        if not vid and self.youtube_key:
            vid = await self._youtube_search(name, title)
        self._store(key, vid or "")
        return vid

    async def _audiodb_video(self, audiodb_id: str, title: str) -> str | None:
        """TheAudioDB lists an artist's music videos; pick the one for this song."""
        vkey = f"vis:mvids:{audiodb_id}"
        cached = self._cached(vkey)
        if cached is not None:
            videos = cached["value"] or {}
        else:
            videos = {}
            try:
                r = await self.http.get(f"{AUDIODB}/mvid.php", params={"i": audiodb_id})
                for m in (r.json() or {}).get("mvids") or []:
                    vid = youtube_id(m.get("strMusicVid", ""))
                    if vid and m.get("strTrack"):
                        videos[_norm(m["strTrack"])] = vid
            except Exception as e:  # noqa: BLE001
                log.debug("TheAudioDB video lookup failed for %s: %s", audiodb_id, e)
            self._store(vkey, videos)
        want = _norm(title)
        return videos.get(want) or next((v for t, v in videos.items() if want and (want in t or t in want)), None)

    async def _youtube_search(self, name: str, title: str) -> str | None:
        try:
            r = await self.http.get(YOUTUBE, params={
                "part": "snippet", "type": "video", "videoEmbeddable": "true", "maxResults": 1,
                "q": f"{name} {_norm(title) or title} official video", "key": self.youtube_key})
            items = (r.json() or {}).get("items") or []
            vid = (items[0].get("id") or {}).get("videoId") if items else None
            return vid if vid and YOUTUBE_ID.match(vid) else None
        except Exception as e:  # noqa: BLE001
            log.debug("YouTube search failed for %s - %s: %s", name, title, e)
            return None
