"""Album art for local files: a cover image in the album folder, art embedded in the file,
or (optionally) a lookup online by artist and album."""
from __future__ import annotations

import base64
import logging
import time
from collections import OrderedDict
from pathlib import Path

import httpx

from .db import DB
from .library import resolve_path

log = logging.getLogger("jukebox.art")

FOLDER_NAMES = ("cover", "folder", "front", "album", "albumart", "albumartsmall")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
MAX_CACHE = 300
NEGATIVE_TTL = 7 * 24 * 3600  # re-try failed online lookups after a week


def _mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _folder_image(folder: Path) -> bytes | None:
    try:
        files = {p.name.lower(): p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS}
    except OSError:
        return None
    for stem in FOLDER_NAMES:
        for ext in IMAGE_EXTS:
            p = files.get(stem + ext)
            if p:
                try:
                    return p.read_bytes()
                except OSError:
                    pass
    return None


def _embedded_image(path: Path) -> bytes | None:
    try:
        import mutagen
        f = mutagen.File(path)
    except Exception:
        f = None
    if f is None:
        # damaged audio can still have readable tags; ID3 is by far the most common kind
        try:
            from mutagen.id3 import ID3
            apic = ID3(path).getall("APIC")
            return apic[0].data if apic else None
        except Exception:
            return None
    pictures = getattr(f, "pictures", None)  # FLAC
    if pictures:
        return pictures[0].data
    tags = f.tags
    if not tags:
        return None
    try:
        for key in tags.keys():  # MP3 (ID3 APIC frames)
            if str(key).startswith("APIC"):
                return tags[key].data
    except Exception:
        pass
    covr = tags.get("covr") if hasattr(tags, "get") else None  # MP4 / M4A
    if covr:
        return bytes(covr[0])
    block = tags.get("metadata_block_picture") if hasattr(tags, "get") else None  # Ogg / Opus
    if block:
        try:
            from mutagen.flac import Picture
            return Picture(base64.b64decode(block[0])).data
        except Exception:
            pass
    return None


class ArtFinder:
    def __init__(self, db: DB, music_dir: str, online: bool, spotify=None):
        self.db, self.music_dir, self.online, self.spotify = db, music_dir, online, spotify
        self._cache: OrderedDict[str, tuple[bytes, str] | None] = OrderedDict()
        self.http = httpx.AsyncClient(timeout=8)

    # -- local -----------------------------------------------------------------
    def local(self, track_id: str) -> tuple[bytes, str] | None:
        """Image bytes and MIME type for a library track, from its folder or its tags."""
        if track_id in self._cache:
            self._cache.move_to_end(track_id)
            return self._cache[track_id]
        path = resolve_path(self.db, self.music_dir, track_id)
        data = None
        if path:
            data = _folder_image(path.parent) or _embedded_image(path)
        result = (data, _mime(data)) if data else None
        self._cache[track_id] = result
        if len(self._cache) > MAX_CACHE:
            self._cache.popitem(last=False)
        return result

    # -- online ------------------------------------------------------------------
    async def online_url(self, artist: str, album: str, title: str = "") -> str | None:
        """Look up a cover online (Spotify if connected, else the iTunes search API). Cached."""
        if not self.online or not (artist and (album or title)):
            return None
        key = f"art:{artist.lower()}|{(album or title).lower()}"
        cached = self.db.get_kv(key)
        if cached is not None:
            url, _, when = cached.partition("|")
            if url or (when and time.time() - float(when) < NEGATIVE_TTL):
                return url or None
        url = await self._spotify_lookup(artist, album, title) or await self._itunes_lookup(artist, album, title)
        self.db.set_kv(key, f"{url or ''}|{time.time()}")
        return url

    async def _spotify_lookup(self, artist: str, album: str, title: str) -> str | None:
        if not (self.spotify and self.spotify.connected):
            return None
        try:
            if album:
                r = await self.spotify._call("GET", "/search", params={
                    "q": f"album:{album} artist:{artist}", "type": "album", "limit": 1})
                items = r.json().get("albums", {}).get("items", [])
            else:
                r = await self.spotify._call("GET", "/search", params={
                    "q": f"track:{title} artist:{artist}", "type": "track", "limit": 1})
                items = [i.get("album", {}) for i in r.json().get("tracks", {}).get("items", [])]
            images = (items[0].get("images") if items else None) or []
            return images[0]["url"] if images else None
        except Exception as e:
            log.debug("Spotify art lookup failed for %s / %s: %s", artist, album, e)
            return None

    async def _itunes_lookup(self, artist: str, album: str, title: str) -> str | None:
        try:
            r = await self.http.get("https://itunes.apple.com/search", params={
                "term": f"{artist} {album or title}", "entity": "album" if album else "song", "limit": 1})
            results = r.json().get("results", [])
            url = results[0].get("artworkUrl100") if results else None
            return url.replace("100x100bb", "600x600bb") if url else None
        except Exception as e:
            log.debug("iTunes art lookup failed for %s / %s: %s", artist, album, e)
            return None
