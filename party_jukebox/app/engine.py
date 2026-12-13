"""Playback engine: keeps the speaker fed from the queue."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from .config import Settings
from .db import DB
from .players import (DummyPlayer, MusicAssistantPlayer, Player, PlayerBusy, SpotifyPlayer, Status,
                      make_local_player)
from .spotify import Spotify, SpotifyRateLimited

log = logging.getLogger("jukebox.engine")

BUSY_RETRY_SECONDS = 15  # wait this long before asking a busy source for the same song again
BUSY_TRIES_BEFORE_LOCAL = 2  # after this many busy answers, play a local song in the meantime
PRELOAD_SECONDS = 15  # queue the next song on the speaker this long before the current one ends
END_CONFIRM_POLLS = 3  # a song that seems to end mid-way must look ended this many polls in a row
# Spotify counts every request against a quota. Once a song is confirmed playing we work out where
# it is ourselves, and only ask Spotify: once a minute (in case someone changed things in the Spotify
# app), about 10 seconds before the end (to correct any drift), and then when it should have ended.
SPOTIFY_CHECK_SECONDS = 60
SPOTIFY_END_CHECK_SECONDS = 10
SETTLE_SECONDS = 6  # how long a track must have played before we note what the speaker says it is


def _clock(ms: int | float) -> str:
    sec = max(0, int(ms or 0) // 1000)
    return f"{sec // 60}:{sec % 60:02d}"


def _similar(a: str, b: str) -> bool:
    """Loose title match: speakers may report a slightly different title (tags vs. file name etc.)."""
    import re

    wa = {w for w in re.findall(r"[a-z0-9]+", a.lower()) if len(w) > 2}
    wb = {w for w in re.findall(r"[a-z0-9]+", b.lower()) if len(w) > 2}
    return not wa or not wb or bool(wa & wb)


class Engine:
    def __init__(self, settings: Settings, db: DB, spotify: Spotify):
        self.s, self.db = settings, db
        self.local = make_local_player(settings)
        if not settings.local_enabled:
            self.spotify = SpotifyPlayer(spotify)
            self.local = self.spotify  # volume etc. go to Spotify; local songs are refused below
        elif isinstance(self.local, (DummyPlayer, MusicAssistantPlayer)):
            self.spotify = self.local  # one player for every source
        else:
            self.spotify = SpotifyPlayer(spotify)
        self.lock = asyncio.Lock()
        self.paused = db.get_kv("paused") == "1"
        self.last_status = Status()
        self.last_error = ""
        self._seen_playing = False
        self._playing_ident: str | None = None
        self._last_pos = 0
        self._preloaded_id: int | None = None   # jukebox track queued on the speaker for gapless playback
        self._moved_on = False                  # the speaker itself moved on to its next song
        self._verify_title: str | None = None   # check the speaker really is playing this after a gapless switch
        self._task: asyncio.Task | None = None
        self._busy_until = 0.0                  # the speaker's source said it's busy: don't ask before this
        self._busy_count = 0
        self._failed = False                    # the current track never started
        self._end_votes = 0                     # polls in a row the current song has looked finished
        self._status_at = 0.0                   # when last_status was read from the speaker
        self._spotify_api = spotify

    # -- helpers -----------------------------------------------------------
    def player_for(self, track: dict) -> Player:
        return self.spotify if track["source"] == "spotify" else self.local

    def media_url(self, track: dict) -> str | None:
        if track["source"] != "local":
            return None
        row = self.db.one("SELECT path FROM library WHERE id=?", track["source_id"])
        ext = Path(row["path"]).suffix.lower() if row else ""
        return f"{self.s.public_base_url}/media/{track['source_id']}{ext}"

    def _set_paused(self, value: bool) -> None:
        self.paused = value
        self.db.set_kv("paused", "1" if value else "0")

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        # a track left "playing" from a previous run can't be resumed reliably; put it back on top
        cur = self.db.current()
        if cur:
            self.db.run("UPDATE tracks SET status='queued', started_at=NULL WHERE id=?", cur["id"])
            self.db.place(cur["id"], 0)
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never let the loop die
                log.exception("engine tick failed")
                self.last_error = str(e)
            await asyncio.sleep(self.s.poll_seconds)

    # -- core --------------------------------------------------------------
    async def tick(self) -> None:
        async with self.lock:
            cur = self.db.current()
            if cur is None:
                if not self.paused and time.time() >= self._busy_until:
                    await self._start_next()
                return
            if not self._time_to_check(cur):
                return
            if await self._is_finished(cur):
                failed, self._failed = self._failed, False
                self.db.finish(cur["id"], "error" if failed else "played")
                moved_on, self._moved_on = self._moved_on, False
                if moved_on and self._adopt_preloaded():
                    return
                await self._start_next()
            else:
                await self._maybe_preload(cur)

    def _time_to_check(self, cur: dict) -> bool:
        """Whether to ask the speaker how the song is going on this tick. Spotify Connect is only
        asked every SPOTIFY_CHECK_SECONDS mid-song, and not at all while paused or rate limited."""
        if not isinstance(self.player_for(cur), SpotifyPlayer):
            return True
        if self.paused:
            return False
        st, now = self.last_status, time.time()
        if self._spotify_api.blocked:
            if not self._seen_playing:  # waiting on Spotify isn't the song failing to start
                self.db.run("UPDATE tracks SET started_at=? WHERE id=?", now, cur["id"])
            return False
        if not self._seen_playing or self._end_votes:
            return True
        if st.state != "playing":  # paused from the Spotify app: check now and then for it to carry on
            return now - self._status_at >= 30
        return now >= self._next_spotify_check(cur)

    def _next_spotify_check(self, cur: dict) -> float:
        st = self.last_status
        left = ((st.duration_ms or cur["duration_ms"]) - st.position_ms) / 1000  # at the last reading
        ends_at = self._status_at + left
        if left > SPOTIFY_END_CHECK_SECONDS + 2:
            return min(self._status_at + SPOTIFY_CHECK_SECONDS, ends_at - SPOTIFY_END_CHECK_SECONDS)
        return ends_at  # the last stretch: next look is when it should be over (then every poll until it is)

    def position_now(self) -> int:
        """Where the song should be by now: the last reading, plus the time since, while playing."""
        st = self.last_status
        if not self._seen_playing:
            return 0
        if st.state != "playing" or self.paused:
            return st.position_ms
        return st.position_ms + int((time.time() - self._status_at) * 1000)

    async def _maybe_preload(self, cur: dict) -> None:
        """Near the end of a song, queue the next one on the speaker so there's no gap."""
        player = self.player_for(cur)
        st = self.last_status
        if (not self.s.gapless_playback or not player.supports_preload or self.paused or self._preloaded_id is not None
                or not self._seen_playing or st.state != "playing"):
            return
        duration = st.duration_ms or cur["duration_ms"]
        if not duration or duration - st.position_ms > PRELOAD_SECONDS * 1000:
            return
        queue = self.db.queue()
        if not queue or self.player_for(queue[0]) is not player:
            return
        nxt = queue[0]
        try:
            await player.preload(nxt, self.media_url(nxt))
            self._preloaded_id = nxt["id"]
            log.info("queued up next for gapless playback: %s - %s", nxt["artist"], nxt["title"])
        except Exception as e:
            self._preloaded_id = -1  # don't keep retrying; the next song will just start normally
            log.warning("couldn't queue %s ahead of time (%s); it will start normally", nxt["title"], e)

    def _adopt_preloaded(self) -> bool:
        """The speaker has rolled into the song we queued ahead: make it the current track."""
        preloaded, self._preloaded_id = self._preloaded_id, None
        queue = self.db.queue()
        if not preloaded or not queue or queue[0]["id"] != preloaded:
            return False  # the queue changed since: start the right song normally
        nxt = self.db.pop_next()
        self._seen_playing = True
        self._playing_ident, self._last_pos = None, 0
        self._verify_title = nxt["title"]
        self.last_error = ""
        log.info("now playing (gapless): %s - %s", nxt["artist"], nxt["title"])
        return True

    async def _is_finished(self, cur: dict) -> bool:
        expected_pos = self.position_now()  # where we reckon the song is, before this reading
        try:
            st = await self.player_for(cur).status()
        except SpotifyRateLimited as e:
            self.last_error = str(e)  # already logged once by the Spotify client
            return False
        except Exception as e:
            log.warning("status failed: %s", e)
            self.last_error = str(e)
            return False
        self.last_status, self._status_at = st, time.time()
        elapsed = time.time() - (cur["started_at"] or time.time())
        expected_ident = cur["source_id"] if cur["source"] == "spotify" else None

        player = self.player_for(cur)
        if player.reports_track_changes and self._seen_playing and st.state == "playing" and not self.paused:
            if self._playing_ident is None:
                if elapsed >= SETTLE_SECONDS and st.ident:
                    self._playing_ident = st.ident
                    expected, self._verify_title = self._verify_title, None
                    if expected and not _similar(st.ident.split("|")[0], expected):
                        # after a gapless switch the speaker is playing something else: put ours on
                        log.warning("speaker is playing '%s' instead of '%s'; starting it", st.ident, expected)
                        self._seen_playing, self._playing_ident = False, None
                        await player.play(cur, self.media_url(cur))
                        self.db.run("UPDATE tracks SET started_at=? WHERE id=?", time.time(), cur["id"])
            elif st.ident and st.ident != self._playing_ident:
                log.info("speaker moved on to another song")
                self._moved_on = True
                return True
            elif st.position_ms + 5000 < self._last_pos:
                self._moved_on = True
                return True  # same title but restarted from the top: a new track
            self._last_pos = st.position_ms
            return False
        if st.state == "playing" and (expected_ident is None or st.ident == expected_ident
                                      or player.reports_track_changes):
            self._seen_playing = True
            self._last_pos = st.position_ms
            self._end_votes = 0
            return False
        if self.paused:
            return False
        if not self._seen_playing:
            if elapsed > player.start_timeout:
                hint = f" {st.detail}." if st.detail else ""
                if (cur["source"] == "spotify" and self.s.local_enabled
                        and not isinstance(self.spotify, type(self.local))):
                    hint += (" Mixing Spotify and local tracks works best with Speaker connection"
                             " set to music_assistant.")
                log.warning("track %s never started; skipping.%s", cur["title"], hint)
                self.last_error = f"'{cur['title']}' didn't start on the speaker.{hint}"
                self._failed = True
                return True
            return False
        dur = st.duration_ms or cur["duration_ms"]
        # nearly over by our reckoning (we may not have looked for a while), or when last seen playing
        near_end = bool(dur) and max(self._last_pos, expected_pos) >= dur - 8000
        if expected_ident and st.ident and st.ident != expected_ident:
            reason = "Spotify switched to another song"
        elif st.state == "stopped":
            reason = "the speaker stopped"
        elif st.state == "paused" and dur and st.position_ms >= dur - 3000:
            reason, near_end = "it reached the end", True
        elif st.state == "paused" and st.position_ms < 1000:
            # Spotify reports a finished single track as paused back at 0
            reason = "it went back to the start, paused"
        else:
            self._end_votes = 0
            return False
        # a blip mid-song (Spotify briefly reporting nothing, or paused at 0) mustn't end the song:
        # unless it was nearly over anyway, it has to look finished a few polls in a row
        self._end_votes += 1
        where = f"at {_clock(self._last_pos)} of {_clock(dur)}"
        if not near_end and self._end_votes < END_CONFIRM_POLLS:
            log.info("'%s' looks finished (%s, %s; %s); checking again before moving on",
                     cur["title"], reason, where, st.detail or st.state)
            return False
        self._end_votes = 0
        (log.info if near_end else log.warning)("'%s' ended: %s, %s (%s)", cur["title"], reason, where,
                                                 st.detail or st.state)
        return True

    async def _start_next(self) -> None:
        for _ in range(5):  # skip over tracks that fail to start
            nxt = self.db.pop_next()
            if not nxt:
                return
            self._seen_playing, self._end_votes = False, 0
            self._playing_ident, self._last_pos = None, 0
            self._preloaded_id, self._verify_title, self._moved_on = None, None, False
            if nxt["source"] == "local" and not self.s.local_enabled:
                self.last_error = f"Skipped '{nxt['title']}': local music is off while Spotify plays directly."
                self.db.finish(nxt["id"], "skipped")
                continue
            try:
                await self.player_for(nxt).play(nxt, self.media_url(nxt))
                self.last_error = ""
                self._busy_count, self._busy_until = 0, 0.0
                log.info("now playing: %s - %s", nxt["artist"], nxt["title"])
                return
            except PlayerBusy as e:
                if self._requeue_busy(nxt, str(e)):
                    continue  # a song from another source moved up: start it now
                return
            except SpotifyRateLimited as e:
                # not the song's fault: keep it on top and wait until Spotify will talk to us again
                self.db.run("UPDATE tracks SET status='queued', started_at=NULL WHERE id=?", nxt["id"])
                self.db.place(nxt["id"], 0)
                self._busy_until, self.last_error = e.until, str(e)
                return
            except Exception as e:
                log.warning("could not play %s: %s", nxt["title"], e)
                self.last_error = f"Couldn't play '{nxt['title']}': {e}"
                self.db.finish(nxt["id"], "error")

    def _requeue_busy(self, track: dict, message: str) -> bool:
        """The source is busy, not broken: put the song back on top and try again shortly.
        If it stays busy, let a local song (which doesn't need that source) go first."""
        self.db.run("UPDATE tracks SET status='queued', started_at=NULL WHERE id=?", track["id"])
        self.db.place(track["id"], 0)
        self._busy_count += 1
        self._busy_until = time.time() + BUSY_RETRY_SECONDS
        self._preloaded_id = None
        self.last_error = message
        log.warning("'%s' couldn't start yet (try %d): %s", track["title"], self._busy_count, message)
        if self._busy_count >= BUSY_TRIES_BEFORE_LOCAL:
            other = next((t for t in self.db.queue() if t["source"] != track["source"]), None)
            if other:
                log.info("playing '%s' while %s is busy", other["title"], track["source"])
                self.db.place(other["id"], 0)
                self._busy_until = 0.0
                return True
        return False

    # -- admin controls ----------------------------------------------------
    async def skip(self) -> None:
        async with self.lock:
            cur = self.db.current()
            if cur:
                log.info("'%s' skipped by the host", cur["title"])
                self.db.finish(cur["id"], "skipped")
            self._set_paused(False)
            if not self.db.queue() and cur:
                await self.player_for(cur).stop()
            await self._start_next()

    async def pause(self) -> None:
        async with self.lock:
            self._set_paused(True)
            cur = self.db.current()
            if cur:
                await self.player_for(cur).pause()

    async def resume(self) -> None:
        async with self.lock:
            self._set_paused(False)
            cur = self.db.current()
            if cur:
                await self.player_for(cur).resume()
            else:
                await self._start_next()

    async def set_volume(self, volume: int) -> None:
        cur = self.db.current()
        await (self.player_for(cur) if cur else self.local).set_volume(volume)

    def now_playing(self) -> dict | None:
        cur = self.db.current()
        if not cur:
            return None
        st = self.last_status
        dur = st.duration_ms or cur["duration_ms"]
        pos = min(self.position_now(), dur) if dur else self.position_now()
        return {**cur, "position_ms": pos, "duration_ms": dur}
