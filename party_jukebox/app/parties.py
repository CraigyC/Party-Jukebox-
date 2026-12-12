"""Saving the night's playlist once the party is over.

A "party" is every song that played since the last save. It ends when nothing has
played for PARTY_END_MINUTES (the jukebox is stopped, paused or has run out of songs),
or when the host presses "Save playlist now". Saving:
  * writes a .csv (title, artist, album, who added it, when it played) and an .m3u,
  * makes a private Spotify playlist of the Spotify songs, if Spotify is connected,
  * remembers it, so the host page can list past parties.
"""
from __future__ import annotations

import csv
import io
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path

from . import library
from .config import Settings
from .db import DB
from .spotify import Spotify

log = logging.getLogger("jukebox.parties")

MIN_TRACKS = 5  # an automatic save needs at least this many songs (a few plays aren't a party)
CSV_FIELDS = ("played_at", "title", "artist", "album", "added_by", "source", "link")


def party_tracks(db: DB, after: float, until: float | None = None) -> list[dict]:
    """Songs that played (not ones the host skipped) and finished after a point in time, in order."""
    return db.all(
        "SELECT t.*, u.name AS added_by_name FROM tracks t LEFT JOIN users u ON u.id=t.added_by "
        "WHERE t.status='played' AND t.started_at IS NOT NULL AND t.finished_at > ? "
        "AND t.finished_at <= ? ORDER BY t.started_at",
        after, until if until is not None else time.time() + 1,
    )


def split_runs(tracks: list[dict], gap: float) -> list[list[dict]]:
    """Separate parties: a break of more than `gap` seconds between songs starts a new one."""
    runs: list[list[dict]] = []
    for t in tracks:
        if runs and t["started_at"] - runs[-1][-1]["finished_at"] <= gap:
            runs[-1].append(t)
        else:
            runs.append([t])
    return runs


def _link(t: dict) -> str:
    return f"https://open.spotify.com/track/{t['source_id']}" if t["source"] == "spotify" else ""


def to_csv(tracks: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_FIELDS)
    for t in tracks:
        w.writerow([datetime.fromtimestamp(t["started_at"]).strftime("%Y-%m-%d %H:%M"), t["title"], t["artist"],
                    t["album"], t.get("added_by_name") or "", t["source"], _link(t)])
    return buf.getvalue()


def to_m3u(db: DB, music_dir: str, tracks: list[dict]) -> str:
    lines = ["#EXTM3U"]
    for t in tracks:
        if t["source"] == "spotify":
            where = f"spotify:track:{t['source_id']}"
        else:
            path = library.resolve_path(db, music_dir, t["source_id"])
            if not path:
                continue
            where = str(path)
        lines += [f"#EXTINF:{round((t['duration_ms'] or 0) / 1000)},{t['artist']} - {t['title']}", where]
    return "\n".join(lines) + "\n"


class PartySaver:
    def __init__(self, settings: Settings, db: DB, spotify: Spotify):
        self.s, self.db, self.spotify = settings, db, spotify
        self._idle_since: float | None = None
        if db.get_kv("party_saved_until") is None:
            # first run of this version: earlier nights are left alone, only the latest one can be saved
            runs = split_runs(party_tracks(db, 0), self.gap)
            db.set_kv("party_saved_until", repr(runs[-1][0]["finished_at"] - 0.001) if runs else "0")

    @property
    def gap(self) -> float:
        return (self.s.party_end_minutes if self.s.party_end_minutes > 0 else 30) * 60

    # -- where files go ---------------------------------------------------
    def folder(self) -> Path | None:
        candidates = [Path(self.s.party_dir)] if self.s.party_dir else []
        if Path("/share").is_dir():
            candidates.append(Path("/share/party_jukebox"))
        candidates.append(Path(self.s.db_path).resolve().parent / "parties")
        for c in candidates:
            try:
                c.mkdir(parents=True, exist_ok=True)
                if os.access(c, os.W_OK):
                    return c
            except OSError:
                continue
        return None

    def saved_until(self) -> float:
        try:
            return float(self.db.get_kv("party_saved_until") or 0)
        except ValueError:
            return 0.0

    def unsaved(self) -> list[dict]:
        return party_tracks(self.db, self.saved_until())

    # -- saving -------------------------------------------------------------
    async def save(self, name: str, min_tracks: int = 1) -> list[dict]:
        """Save everything played since the last save, one party per night (a long break splits them).
        Nights with fewer than min_tracks songs are passed over."""
        saved = []
        for run in split_runs(self.unsaved(), self.gap):
            if len(run) >= min_tracks:
                saved.append(await self._save_run(run, name))
            self.db.set_kv("party_saved_until", repr(max(t["finished_at"] for t in run)))
        return saved

    async def _save_run(self, tracks: list[dict], name: str) -> dict:
        started, ended = tracks[0]["started_at"], max(t["finished_at"] for t in tracks)
        day = datetime.fromtimestamp(started)
        title = f"{name} {day.strftime('%d %b %Y')}"
        notes: list[str] = []

        file = ""
        folder = self.folder()
        if folder:
            stem = re.sub(r"[^\w\- ]+", "", f"{day.strftime('%Y-%m-%d %H%M')} {name}").strip()
            try:
                (folder / f"{stem}.csv").write_text(to_csv(tracks), encoding="utf-8")
                (folder / f"{stem}.m3u").write_text(to_m3u(self.db, self.s.music_dir, tracks), encoding="utf-8")
                file = str(folder / f"{stem}.csv")
            except OSError as e:
                notes.append(f"couldn't write the file: {e}")
        else:
            notes.append("no folder to write the file to")

        url = ""
        ids = [t["source_id"] for t in tracks if t["source"] == "spotify"]
        if ids and self.spotify.connected:
            try:
                url = await self.spotify.create_playlist(
                    title, f"{len(tracks)} songs played at the party, saved by Party Jukebox.", ids)
            except Exception as e:  # refused, or network trouble: keep the file at least
                notes.append(f"Spotify playlist not made: {e}")
        elif ids:
            notes.append("Spotify isn't connected, so no Spotify playlist was made")

        pid = self.db.run(
            "INSERT INTO parties(name,started_at,ended_at,tracks,spotify_url,file,note,saved_at) "
            "VALUES(?,?,?,?,?,?,?,?)", title, started, ended, len(tracks), url, file, "; ".join(notes), time.time())
        log.info("saved the party playlist '%s': %d songs%s%s", title, len(tracks), f", Spotify: {url}" if url else "",
                 f", file: {file}" if file else "")
        for n in notes:
            log.warning("party playlist: %s", n)
        return self.party(pid)  # type: ignore[return-value]

    async def check(self, busy: bool, name: str) -> list[dict]:
        """Called every minute: saves automatically once the music has stopped for long enough."""
        now = time.time()
        if busy:
            self._idle_since = None
            return []
        self._idle_since = self._idle_since or now
        if self.s.party_end_minutes <= 0:
            return []
        tracks = self.unsaved()
        if not tracks:
            return []
        quiet_since = max(self._idle_since, max(t["finished_at"] for t in tracks))
        if now - quiet_since < self.gap:
            return []
        return await self.save(name, MIN_TRACKS)

    # -- listing --------------------------------------------------------------
    def party(self, pid: int) -> dict | None:
        return self.db.one("SELECT * FROM parties WHERE id=?", pid)

    def parties(self, limit: int = 20) -> list[dict]:
        return self.db.all("SELECT * FROM parties ORDER BY started_at DESC LIMIT ?", limit)

    def tracks_of(self, party: dict) -> list[dict]:
        return party_tracks(self.db, party["started_at"] - 1, party["ended_at"])
