"""HTTP API + web UI."""
from __future__ import annotations

import asyncio
import hmac
import logging
import random
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, fairness, library
from .art import ArtFinder
from .config import Settings, load_settings
from .db import DB
from .engine import Engine
from .parties import PartySaver, to_csv
from .spotify import Spotify, SpotifyError
from .visuals import Visuals

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("jukebox")
# every few seconds the jukebox asks Spotify what's playing and each page asks the jukebox; those
# routine lines would bury the useful ones, so only problems with them are logged
logging.getLogger("httpx").setLevel(logging.WARNING)
POLLS = ("/api/state", "/api/screen", "/api/me", "/api/admin/users", "/api/admin/parties")


class _QuietPolls(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        if len(args) >= 5 and isinstance(args[2], str) and isinstance(args[4], int) and args[4] < 400:
            return args[2].split("?")[0] not in POLLS and not args[2].startswith("/api/qr")
        return True


logging.getLogger("uvicorn.access").addFilter(_QuietPolls())
STATIC = Path(__file__).parent / "static"
THEMES = ("neon", "cyberpunk", "hawaiian", "christmas")
DEFAULT_NAME = "Party Jukebox"
NO_CACHE = {"Cache-Control": "no-cache"}  # always pick up a new version after an update


# ---- request bodies ----
class LoginIn(BaseModel):
    name: str = Field(min_length=1, max_length=30)
    pin: str = ""
    admin_password: str = ""


class AddIn(BaseModel):
    source: str
    source_id: str
    play_next: bool = False


class MoveIn(BaseModel):
    index: int


class VolumeIn(BaseModel):
    volume: int = Field(ge=0, le=100)


class DeviceIn(BaseModel):
    id: str = Field(default="", max_length=200)


class SpotifyPasteIn(BaseModel):
    url: str = Field(max_length=4000)


class AppearanceIn(BaseModel):
    name: str | None = Field(None, max_length=40)
    theme: str | None = None


class UserPatch(BaseModel):
    banned: bool | None = None
    is_admin: bool | None = None
    reset_counts: bool = False



def create_app(settings: Settings | None = None, start_engine: bool = True) -> FastAPI:
    s = settings or load_settings()
    db = DB(s.db_path)
    if not s.secret_key:  # generate once and keep it, so logins survive restarts
        s.secret_key = db.get_kv("secret_key") or secrets.token_hex(32)
        db.set_kv("secret_key", s.secret_key)
    spotify = Spotify(s, db)
    engine = Engine(s, db, spotify)
    art = ArtFinder(db, s.music_dir, s.fetch_online_art, spotify)
    visuals = Visuals(db, s.screen_visuals, s.youtube_api_key, s.fanart_api_key)
    saver = PartySaver(s, db, spotify)
    # private link for the now-playing screen (tablet/TV), so it needs no login
    screen_key = db.get_kv("screen_key") or secrets.token_urlsafe(12)
    db.set_kv("screen_key", screen_key)

    scan_lock = asyncio.Lock()

    async def run_scan() -> int:
        async with scan_lock:
            try:
                return await asyncio.to_thread(library.scan, db, s.music_dir)
            except Exception:
                log.exception("scanning the music folder failed")
                return 0

    def party_name() -> str:
        return db.get_kv("party_name") or DEFAULT_NAME

    async def watch_for_party_end() -> None:
        """Save the night's playlist once the music has stopped for a while."""
        while True:
            await asyncio.sleep(60)
            try:
                await saver.check(engine.now_playing() is not None and not engine.paused, party_name())
            except Exception:
                log.exception("saving the party playlist failed")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info("Party Jukebox %s starting; speaker connection: %s%s; music folder: %s", __version__, s.player,
                 f" ({s.ha_entity_id})" if s.ha_entity_id else "", s.music_dir)
        if start_engine:
            # scan in the background: a big (or slow, network-mounted) library mustn't block startup
            if s.local_enabled:
                app.state.scan_task = asyncio.create_task(run_scan())
            engine.start()
            app.state.party_task = asyncio.create_task(watch_for_party_end())
        elif s.local_enabled:
            await run_scan()
        yield
        if getattr(app.state, "party_task", None):
            app.state.party_task.cancel()
        await engine.stop()

    app = FastAPI(title="Party Jukebox", lifespan=lifespan)
    app.add_middleware(SessionMiddleware, secret_key=s.secret_key, max_age=60 * 60 * 24 * 30, same_site="lax")
    app.state.db, app.state.engine, app.state.spotify, app.state.settings = db, engine, spotify, s
    app.state.visuals, app.state.saver = visuals, saver

    # -- auth helpers ------------------------------------------------------
    def current_user(request: Request) -> dict:
        uid = request.session.get("uid")
        user = db.user(uid) if uid else None
        if not user:
            raise HTTPException(401, "Please log in")
        if user["banned"]:
            raise HTTPException(403, "You've been removed from this party")
        return user

    def admin_user(user: dict = Depends(current_user)) -> dict:
        if not user["is_admin"]:
            raise HTTPException(403, "Admins only")
        return user

    def base_url(request: Request) -> str:
        """The address guests should use. The configured one, unless that's a loopback address."""
        configured = s.public_base_url.rstrip("/")
        host = urlparse(configured).hostname or ""
        if host and host not in ("127.0.0.1", "localhost", "::1"):
            return configured
        return str(request.base_url).rstrip("/")

    def screen_allowed(request: Request, key: str) -> bool:
        if key and hmac.compare_digest(key, screen_key):
            return True
        uid = request.session.get("uid")
        u = db.user(uid) if uid else None
        return bool(u and u["is_admin"] and not u["banned"])

    def appearance() -> dict:
        theme = db.get_kv("theme") or "neon"
        return {"name": db.get_kv("party_name") or DEFAULT_NAME, "theme": theme if theme in THEMES else "neon"}

    def user_stats(user: dict) -> dict:
        return {
            "id": user["id"],
            "name": user["name"],
            "is_admin": bool(user["is_admin"]),
            "tracks_added": user["tracks_added"],
            "next_requests": user["next_requests"],
            "next_granted": user["next_granted"],
            "next_track_importance": round(fairness.importance(user["tracks_added"], s.importance_decay), 3),
            "next_request_chance": round(fairness.play_next_chance(user["next_requests"], s.play_next_decay), 3),
        }

    # -- pages -------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def index():
        return FileResponse(STATIC / "index.html", headers=NO_CACHE)

    @app.get("/themes.css")
    def themes_css():
        return FileResponse(STATIC / "themes.css", media_type="text/css", headers=NO_CACHE)

    # -- login -------------------------------------------------------------

    @app.get("/api/info")
    def info():
        """What the login page needs to know before anyone is logged in."""
        return {"pin_required": bool(s.party_pin), "pin_numeric": s.party_pin.isdigit(), "version": __version__,
                **appearance()}

    @app.post("/api/login")
    def login(body: LoginIn, request: Request):
        name = " ".join(body.name.split())
        if not name:
            raise HTTPException(400, "Pick a name")
        wants_admin = bool(body.admin_password)
        if wants_admin and not hmac.compare_digest(body.admin_password, s.admin_password):
            raise HTTPException(403, "Wrong admin password")
        if not wants_admin and s.party_pin and not hmac.compare_digest(body.pin.strip(), s.party_pin):
            raise HTTPException(403, "Wrong party PIN")

        user = db.user_by_name(name)
        if user is None:
            user = db.create_user(name, wants_admin)
        elif wants_admin:
            db.run("UPDATE users SET is_admin=1 WHERE id=?", user["id"])
        elif request.session.get("uid") != user["id"]:
            # names are claimed by the first phone that uses them
            raise HTTPException(409, f"'{name}' is already taken - pick another name")
        if user["banned"]:
            raise HTTPException(403, "You've been removed from this party")
        request.session["uid"] = user["id"]
        return user_stats(db.user(user["id"]))

    @app.post("/api/logout")
    def logout(request: Request):
        request.session.clear()
        return {"ok": True}

    @app.get("/api/me")
    def me(user: dict = Depends(current_user)):
        return user_stats(user)

    # -- state -------------------------------------------------------------
    def public_track(t: dict, index: int | None = None) -> dict:
        keys = ("id", "source", "source_id", "title", "artist", "album", "duration_ms", "art_url", "art_large",
                "added_by", "added_by_name", "importance", "play_next", "status", "position_ms", "replay",
                "finished_at")
        out = {k: t.get(k) for k in keys if k in t}
        if index is not None:
            out["index"] = index
        return out

    @app.get("/api/state")
    def state(request: Request, user: dict = Depends(current_user)):
        now = engine.now_playing()
        return {
            "me": user_stats(user),
            "now_playing": public_track(now) if now else None,
            "queue": [public_track(t, i) for i, t in enumerate(db.queue())],
            "history": [public_track(t) for t in db.history(10)],
            "paused": engine.paused,
            "error": engine.last_error if user["is_admin"] else "",
            "sources": {"spotify": spotify.connected,
                        "local": s.local_enabled and bool(db.one("SELECT 1 FROM library LIMIT 1"))},
            "local_enabled": s.local_enabled,
            "library": {"scanning": library.progress["running"], "tracks": library.progress["tracks"],
                        "files_seen": library.progress["files_seen"]},
            "version": __version__,
            "spotify_configured": spotify.configured,
            "player": s.player if user["is_admin"] else "",
            "spotify_problem": spotify.config_problem() if user["is_admin"] else "",
            "screen_url": f"{base_url(request)}/screen?key={screen_key}" if user["is_admin"] else "",
            "guest_url": base_url(request),
            "replay_importance": s.replay_importance,
            "playlists_ok": spotify.connected and spotify.can_read_playlists if user["is_admin"] else False,
            "playlist_save_ok": spotify.connected and spotify.can_save_playlists if user["is_admin"] else False,
            **appearance(),
        }

    # -- search ------------------------------------------------------------
    def mark_played(rows: list[dict]) -> list[dict]:
        """Add played_at / queued to each result, so guests can see what's already been on."""
        for source in ("spotify", "local"):
            marks = db.played_info(source, [r["source_id"] for r in rows if r["source"] == source])
            for r in rows:
                if r["source"] == source:
                    r.update(marks.get(r["source_id"], {"played_at": None, "queued": False}))
        return rows

    def local_rows(q: str, field: str, limit: int = 30) -> list[dict]:
        return [{"source": "local", "source_id": r["id"], "title": r["title"], "artist": r["artist"],
                 "album": r["album"], "duration_ms": r["duration_ms"], "art_url": f"/art/local/{r['id']}"}
                for r in library.search(db, q, limit=limit, field=field)]

    @app.get("/api/search")
    async def search(q: str = "", source: str = "all", field: str = "all", user: dict = Depends(current_user)):
        if field not in library.SEARCH_FIELDS:
            field = "all"
        if not s.local_enabled:
            source = "spotify"  # local music is hidden in this mode
        if source == "local":
            return mark_played(local_rows(q, field))
        if source == "spotify":
            if not q.strip():
                return []
            try:
                return mark_played(await spotify.search(q, field))
            except SpotifyError as e:
                raise HTTPException(502, str(e))
        # both at once: Spotify problems mustn't hide local results
        local = local_rows(q, field, limit=20)
        remote: list[dict] = []
        if q.strip() and spotify.connected:
            try:
                remote = await spotify.search(q, field)
            except SpotifyError as e:
                log.warning("Spotify search failed: %s", e)
        merged = [r for pair in zip(local, remote) for r in pair]
        merged += local[len(remote):] + remote[len(local):]
        return mark_played(merged)

    # -- adding / requesting -------------------------------------------------

    def request_next(user: dict, track_id: int) -> dict:
        """Roll the dice on a play-next request. Every attempt lowers the user's future odds."""
        t = db.track(track_id) or {}
        factor = s.replay_importance if t.get("replay") else 1.0
        granted, chance = fairness.roll_play_next(user["next_requests"], s.play_next_decay, factor=factor)
        with db.transaction():
            db.run("UPDATE users SET next_requests=next_requests+1, next_granted=next_granted+? WHERE id=?",
                   int(granted), user["id"])
            if granted:
                slot = db.play_next_count()  # behind any earlier winners
                db.run("UPDATE tracks SET play_next=1 WHERE id=?", track_id)
                db.place(track_id, slot)
        return {"requested": True, "granted": granted, "chance": round(chance, 3)}

    def enqueue(user_id: int, source: str, source_id: str, meta: dict) -> tuple[int, float, bool]:
        """Shuffle one track into the queue under the normal rules; returns (id, importance, replay)."""
        replay = db.last_played_at(source, source_id) is not None
        with db.transaction():
            fresh = db.user(user_id)
            weight = fairness.importance(fresh["tracks_added"], s.importance_decay)
            if replay:  # already played tonight: allowed, but it goes to the back of the line
                weight *= max(0.0, min(s.replay_importance, 1.0))
            index = fairness.insertion_index(len(db.queue()), weight, protected_front=db.play_next_count())
            tid = db.run(
                "INSERT INTO tracks(source,source_id,title,artist,album,duration_ms,art_url,art_large,added_by,"
                "importance,replay,added_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                source, source_id, meta["title"], meta["artist"], meta["album"],
                meta["duration_ms"], meta["art_url"], meta.get("art_large", ""), user_id, weight,
                int(replay), time.time(),
            )
            db.place(tid, index)
            db.run("UPDATE users SET tracks_added=tracks_added+1 WHERE id=?", user_id)
        return tid, weight, replay

    @app.post("/api/queue")
    async def add_track(body: AddIn, user: dict = Depends(current_user)):
        if body.source == "local":
            if not s.local_enabled:
                raise HTTPException(400, "Local music is off: this jukebox plays Spotify only")
            row = db.one("SELECT * FROM library WHERE id=?", body.source_id)
            if not row:
                raise HTTPException(404, "Track not found in the local library")
            art_path = f"/art/local/{row['id']}"
            meta = {"title": row["title"], "artist": row["artist"], "album": row["album"],
                    "duration_ms": row["duration_ms"], "art_url": art_path, "art_large": art_path}
        elif body.source == "spotify":
            try:
                meta = await spotify.get_track(body.source_id)
            except SpotifyError as e:
                raise HTTPException(502, str(e))
        else:
            raise HTTPException(400, "Unknown source")

        if db.is_queued_or_playing(body.source, body.source_id):
            raise HTTPException(409, "That track is already in the queue")
        tid, weight, replay = enqueue(user["id"], body.source, body.source_id, meta)
        result = {"id": tid, "importance": round(weight, 3), "replay": replay, "requested": False, "granted": False}
        if body.play_next:
            result.update(request_next(db.user(user["id"]), tid))
        result["position"] = next((i for i, t in enumerate(db.queue()) if t["id"] == tid), None)
        return result

    @app.post("/api/queue/{track_id}/request-next")
    def request_next_route(track_id: int, user: dict = Depends(current_user)):
        t = db.track(track_id)
        if not t or t["status"] != "queued":
            raise HTTPException(404, "Track isn't in the queue")
        if t["added_by"] != user["id"] and not user["is_admin"]:
            raise HTTPException(403, "You can only request your own tracks")
        if t["play_next"]:
            raise HTTPException(409, "That track is already up next")
        result = request_next(user, track_id)
        result["position"] = next((i for i, q in enumerate(db.queue()) if q["id"] == track_id), None)
        return result

    # -- admin: queue editing ------------------------------------------------

    @app.delete("/api/queue/{track_id}")
    def remove_track(track_id: int, _: dict = Depends(admin_user)):
        t = db.track(track_id)
        if not t or t["status"] != "queued":
            raise HTTPException(404, "Track isn't in the queue")
        with db.transaction():
            db.run("UPDATE tracks SET status='removed', position=NULL, finished_at=? WHERE id=?", time.time(), track_id)
            for pos, row in enumerate(db.queue()):
                db.run("UPDATE tracks SET position=? WHERE id=?", pos, row["id"])
        return {"ok": True}

    @app.post("/api/queue/{track_id}/move")
    def move_track(track_id: int, body: MoveIn, _: dict = Depends(admin_user)):
        t = db.track(track_id)
        if not t or t["status"] != "queued":
            raise HTTPException(404, "Track isn't in the queue")
        db.place(track_id, body.index)
        return {"ok": True}

    @app.post("/api/queue/clear")
    def clear_queue(_: dict = Depends(admin_user)):
        db.run("UPDATE tracks SET status='removed', position=NULL, finished_at=? WHERE status='queued'", time.time())
        return {"ok": True}

    @app.post("/api/queue/shuffle")
    def shuffle_queue(_: dict = Depends(admin_user)):
        """Re-deal the whole queue by importance. The host's own songs all count the same (and low),
        so a playlist the host added comes out in a truly random order. Play-next winners stay on top."""
        with db.transaction():
            queue = db.queue()
            front = [t for t in queue if t["play_next"]]
            rest = [t for t in queue if not t["play_next"]]
            admins = {u["id"] for u in db.all("SELECT id FROM users WHERE is_admin=1")}
            dealt = fairness.weighted_shuffle(
                rest, lambda t: fairness.HOST_WEIGHT if t["added_by"] in admins else t["importance"])
            for pos, t in enumerate(front + dealt):
                db.run("UPDATE tracks SET position=? WHERE id=?", pos, t["id"])
        return {"ok": True, "shuffled": len(rest)}

    # -- admin: playback -----------------------------------------------------

    @app.post("/api/player/{action}")
    async def player_action(action: str, _: dict = Depends(admin_user)):
        actions = {"skip": engine.skip, "pause": engine.pause, "resume": engine.resume}
        if action not in actions:
            raise HTTPException(404, "Unknown action")
        try:
            await actions[action]()
        except Exception as e:
            raise HTTPException(502, f"Speaker error: {e}")
        return {"ok": True, "paused": engine.paused}

    @app.post("/api/volume")
    async def volume(body: VolumeIn, _: dict = Depends(admin_user)):
        try:
            await engine.set_volume(body.volume)
        except Exception as e:
            raise HTTPException(502, f"Speaker error: {e}")
        return {"ok": True}

    # -- admin: users & library -----------------------------------------------

    @app.get("/api/admin/users")
    def list_users(_: dict = Depends(admin_user)):
        return [user_stats(u) | {"banned": bool(u["banned"])} for u in db.all("SELECT * FROM users ORDER BY name")]

    @app.patch("/api/admin/users/{user_id}")
    def patch_user(user_id: int, body: UserPatch, admin: dict = Depends(admin_user)):
        if not db.user(user_id):
            raise HTTPException(404, "No such user")
        if body.banned is not None:
            if user_id == admin["id"]:
                raise HTTPException(400, "You can't ban yourself")
            db.run("UPDATE users SET banned=? WHERE id=?", int(body.banned), user_id)
        if body.is_admin is not None:
            db.run("UPDATE users SET is_admin=? WHERE id=?", int(body.is_admin), user_id)
        if body.reset_counts:
            db.run("UPDATE users SET tracks_added=0, next_requests=0, next_granted=0 WHERE id=?", user_id)
        return {"ok": True}

    @app.delete("/api/admin/users/{user_id}")
    def delete_user(user_id: int, admin: dict = Depends(admin_user)):
        """Frees up the name (e.g. someone changed phone). Their queued tracks stay."""
        if user_id == admin["id"]:
            raise HTTPException(400, "You can't remove yourself")
        db.run("UPDATE tracks SET added_by=NULL WHERE added_by=?", user_id)
        db.run("DELETE FROM users WHERE id=?", user_id)
        return {"ok": True}

    @app.post("/api/admin/rescan")
    async def rescan(_: dict = Depends(admin_user)):
        if not s.local_enabled:
            raise HTTPException(400, "Local music is off in spotify_connect mode")
        if library.progress["running"]:
            return {"started": False, "scanning": True}
        app.state.scan_task = asyncio.create_task(run_scan())
        return {"started": True, "scanning": True}

    # -- saved party playlists ------------------------------------------------------
    def public_party(p: dict) -> dict:
        return {k: p[k] for k in ("id", "name", "started_at", "ended_at", "tracks", "spotify_url", "note")} | {
            "file": Path(p["file"]).name if p["file"] else ""}

    @app.get("/api/admin/parties")
    def list_parties(_: dict = Depends(admin_user)):
        folder = saver.folder()
        return {"parties": [public_party(p) for p in saver.parties()], "unsaved": len(saver.unsaved()),
                "folder": str(folder) if folder else "", "end_minutes": s.party_end_minutes,
                "spotify_connected": spotify.connected, "spotify_ok": spotify.connected and spotify.can_save_playlists}

    @app.post("/api/admin/parties/save")
    async def save_party(_: dict = Depends(admin_user)):
        saved = await saver.save(party_name())
        if not saved:
            raise HTTPException(400, "Nothing new has played since the last save")
        return {"saved": [public_party(p) for p in saved]}

    @app.get("/api/admin/parties/{party_id}.csv")
    def party_csv(party_id: int, _: dict = Depends(admin_user)):
        p = saver.party(party_id)
        if not p:
            raise HTTPException(404)
        safe = "".join(c for c in p["name"] if c.isalnum() or c in " -_").strip() or "party"
        return Response(to_csv(saver.tracks_of(p)), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{safe}.csv"'})

    @app.delete("/api/admin/parties/{party_id}")
    def forget_party(party_id: int, _: dict = Depends(admin_user)):
        """Removes it from the list only; the file and the Spotify playlist stay."""
        db.run("DELETE FROM parties WHERE id=?", party_id)
        return {"ok": True}

    # -- album art, QR codes, now-playing screen -----------------------------------
    @app.get("/art/local/{track_id}")
    async def local_art(track_id: str):
        found = await asyncio.to_thread(art.local, track_id)
        if found:
            data, mime = found
            return Response(data, media_type=mime, headers={"Cache-Control": "public, max-age=86400"})
        row = db.one("SELECT artist, album, title FROM library WHERE id=?", track_id)
        url = await art.online_url(row["artist"], row["album"], row["title"]) if row else None
        if url:
            return RedirectResponse(url, headers={"Cache-Control": "public, max-age=86400"})
        raise HTTPException(404)

    @app.get("/api/qr.svg")
    def qr_code(request: Request, target: str = "guests", key: str = ""):
        import segno

        if not screen_allowed(request, key):
            raise HTTPException(403)
        if target == "screen":
            uid = request.session.get("uid")
            if not (uid and (db.user(uid) or {}).get("is_admin")):
                raise HTTPException(403)
            text = f"{base_url(request)}/screen?key={screen_key}"
        else:
            # guests' link carries the PIN, so scanning it is all they need to do
            text = base_url(request) + "/" + (f"?pin={s.party_pin}" if s.party_pin else "")
        import io

        buf = io.BytesIO()  # a standalone SVG file (with its XML namespace), so <img> tags can show it
        segno.make(text, error="m").save(buf, kind="svg", scale=8, border=2, dark="#000", light="#fff", xmldecl=False)
        return Response(buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

    @app.get("/screen", response_class=HTMLResponse)
    def screen_page():
        return FileResponse(STATIC / "screen.html", headers=NO_CACHE)

    @app.get("/api/screen")
    def screen_state(request: Request, key: str = ""):
        if not screen_allowed(request, key):
            raise HTTPException(403, "This screen link isn't valid. Open it from the host page.")
        now = engine.now_playing()
        return {
            "now_playing": public_track(now) if now else None,
            "up_next": [public_track(t, i) for i, t in enumerate(db.queue()[:5])],
            "queue_length": len(db.queue()),
            "paused": engine.paused,
            "guest_url": base_url(request),
            "pin": s.party_pin,
            "guests": db.one("SELECT COUNT(*) AS n FROM users WHERE banned=0")["n"],
            "version": __version__,
            **appearance(),
        }

    @app.get("/api/screen/visuals")
    async def screen_visuals(request: Request, track: int, key: str = ""):
        """Artist pictures and a music video for a song in the queue, for the now-playing screen."""
        if not screen_allowed(request, key):
            raise HTTPException(403)
        t = db.track(track)
        if not t:
            raise HTTPException(404)
        found = await visuals.for_track(t["artist"], t["title"])
        return {**found, "enabled": s.screen_visuals}

    # -- name and theme ----------------------------------------------------------
    @app.post("/api/admin/appearance")
    def set_appearance(body: AppearanceIn, _: dict = Depends(admin_user)):
        if body.name is not None:
            name = " ".join(body.name.split())
            db.set_kv("party_name", name if name and name != DEFAULT_NAME else None)
        if body.theme is not None:
            if body.theme not in THEMES:
                raise HTTPException(400, "Unknown theme")
            db.set_kv("theme", body.theme)
        return appearance()

    # -- Spotify playlists (the host's account) ------------------------------------
    def spotify_call_error(e: SpotifyError) -> HTTPException:
        return HTTPException(403 if e.status == 403 else 502, str(e))

    @app.get("/api/spotify/playlists")
    async def spotify_playlists(_: dict = Depends(admin_user)):
        if not spotify.connected:
            raise HTTPException(400, "Connect Spotify first")
        try:
            return await spotify.playlists()
        except SpotifyError as e:
            raise spotify_call_error(e)

    @app.get("/api/spotify/playlists/{playlist_id}")
    async def spotify_playlist(playlist_id: str, _: dict = Depends(admin_user)):
        try:
            return mark_played(await spotify.playlist_tracks(playlist_id))
        except SpotifyError as e:
            raise spotify_call_error(e)

    @app.post("/api/spotify/playlists/{playlist_id}/add")
    async def add_playlist(playlist_id: str, user: dict = Depends(admin_user)):
        """Add a whole playlist. Each song is shuffled in on its own, under the normal rules."""
        try:
            tracks = await spotify.playlist_tracks(playlist_id)
        except SpotifyError as e:
            raise spotify_call_error(e)
        random.shuffle(tracks)  # so the playlist's first songs don't get all the early (bigger) importance
        added = skipped = replays = 0
        seen: set[str] = set()
        for t in tracks:
            if t["source_id"] in seen or db.is_queued_or_playing("spotify", t["source_id"]):
                skipped += 1
                continue
            seen.add(t["source_id"])
            _, _, replay = enqueue(user["id"], "spotify", t["source_id"], t)
            added += 1
            replays += replay
        return {"added": added, "skipped": skipped, "replays": replays}

    # -- media for the speaker -------------------------------------------------
    @app.get("/media/{name}")
    def media(name: str):
        # served without login: the WiiM / Home Assistant fetches it directly
        path = library.resolve_path(db, s.music_dir, name.split(".")[0])
        if not path:
            raise HTTPException(404)
        return FileResponse(path)

    # -- Spotify connection (admin) -----------------------------------------------
    @app.get("/spotify/login")
    def spotify_login(request: Request, _: dict = Depends(admin_user)):
        problem = (spotify.config_problem() if spotify.configured
                   else "Set the Spotify client ID and client secret in the add-on options first.")
        if problem:
            # this opens in its own tab, so answer with a readable page rather than JSON
            return HTMLResponse(
                "<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
                "<title>Spotify setup</title><body style='font:17px/1.5 system-ui;max-width:34em;margin:2em auto;"
                f"padding:0 16px;background:#14111f;color:#f3f0ff'><h2>Spotify isn't set up yet</h2><p>{problem}</p>",
                status_code=400)
        url, state_token = spotify.authorize_url()
        # kept in the DB (not the session) because the callback may arrive on a different
        # host name, e.g. 127.0.0.1, which Spotify requires for non-https redirect URIs
        db.set_kv("spotify_state", state_token)
        return RedirectResponse(url)

    async def finish_spotify_login(code: str, state: str, error: str) -> None:
        if error:
            raise HTTPException(400, f"Spotify said: {error}")
        expected = db.get_kv("spotify_state")
        if not code or not state or state != expected:
            raise HTTPException(400, "Spotify login didn't match - press 'Connect Spotify' and try again")
        db.set_kv("spotify_state", None)
        try:
            await spotify.exchange_code(code)
        except SpotifyError as e:
            raise HTTPException(502, str(e))

    @app.get("/spotify/callback")
    async def spotify_callback(code: str = "", state: str = "", error: str = ""):
        await finish_spotify_login(code, state, error)
        return RedirectResponse("/?spotify=connected")

    @app.post("/spotify/complete")
    async def spotify_complete(body: SpotifyPasteIn, _: dict = Depends(admin_user)):
        """For when Spotify redirects to 127.0.0.1 on a machine that isn't the server (e.g. a
        Home Assistant box): the host pastes the address of the page that failed to load."""
        q = parse_qs(urlparse(body.url.strip()).query)
        await finish_spotify_login(q.get("code", [""])[0], q.get("state", [""])[0], q.get("error", [""])[0])
        return {"ok": True}

    @app.post("/spotify/disconnect")
    def spotify_disconnect(_: dict = Depends(admin_user)):
        spotify.disconnect()
        return {"ok": True}

    @app.get("/api/admin/spotify-devices")
    async def spotify_devices(_: dict = Depends(admin_user)):
        try:
            devices = await spotify.devices()
        except SpotifyError as e:
            raise HTTPException(502, str(e))
        chosen = db.get_kv("spotify_device_id")
        auto = spotify.pick_device(devices, s.spotify_device_name) if not chosen else None
        return [{"id": d.get("id"), "name": d.get("name"), "type": d.get("type"), "active": d.get("is_active"),
                 "volume": d.get("volume_percent"),
                 "chosen": d.get("id") == chosen or (auto is not None and d.get("id") == auto.get("id"))}
                for d in devices]

    @app.post("/api/admin/spotify-device")
    def choose_spotify_device(body: DeviceIn, _: dict = Depends(admin_user)):
        spotify.choose_device(body.id or None)
        return {"ok": True}

    return app

