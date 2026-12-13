import asyncio
import random
import statistics
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import fairness
from app.config import Settings
from app.main import create_app


# ---------------------------------------------------------------- fairness rules
def test_importance_decays_per_track():
    assert [round(fairness.importance(n), 3) for n in range(4)] == [1.0, 0.5, 0.333, 0.25]
    assert fairness.importance(3, decay=0) == 1.0  # decay 0 switches the rule off


def test_play_next_chance_decays_per_request():
    assert [round(fairness.play_next_chance(k), 3) for k in range(4)] == [1.0, 0.5, 0.333, 0.25]


def test_insertion_respects_play_next_block_and_bounds():
    rng = random.Random(1)
    for _ in range(500):
        i = fairness.insertion_index(10, rng.random(), protected_front=3, rng=rng)
        assert 3 <= i <= 10
    assert fairness.insertion_index(0, 1.0) == 0


def test_low_importance_lands_further_back():
    rng = random.Random(42)
    hi = statistics.mean(fairness.insertion_index(20, 1.0, rng=rng) for _ in range(4000))
    lo = statistics.mean(fairness.insertion_index(20, 0.2, rng=rng) for _ in range(4000))
    assert hi == pytest.approx(10, abs=0.6)  # uniform over 21 slots
    assert lo > 15


# ---------------------------------------------------------------- API end to end
def make_wav(path: Path, seconds: float = 0.2):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
        w.writeframes(b"\0\0" * int(8000 * seconds))


@pytest.fixture
def setup(tmp_path):
    music = tmp_path / "music"
    for i in range(8):
        make_wav(music / f"Artist {i % 3}" / f"Song {i}.wav")
    s = Settings(admin_password="hostpw", party_pin="1234", db_path=str(tmp_path / "j.db"),
                 music_dir=str(music), public_base_url="http://jukebox.lan:8000", player="dummy")
    app = create_app(s, start_engine=False)
    with TestClient(app) as admin, TestClient(app) as alice, TestClient(app) as bob:
        assert admin.post("/api/login", json={"name": "Host", "admin_password": "hostpw"}).status_code == 200
        assert alice.post("/api/login", json={"name": "Alice", "pin": "1234"}).status_code == 200
        assert bob.post("/api/login", json={"name": "Bob", "pin": "1234"}).status_code == 200
        yield app, admin, alice, bob


def local_ids(client):
    return [r["source_id"] for r in client.get("/api/search", params={"source": "local"}).json()]


def test_login_rules(setup):
    app, *_ = setup
    with TestClient(app) as c:
        assert c.post("/api/login", json={"name": "Eve", "pin": "nope"}).status_code == 403
        assert c.post("/api/login", json={"name": "alice", "pin": "1234"}).status_code == 409  # name taken
        assert c.post("/api/login", json={"name": "Eve", "admin_password": "bad"}).status_code == 403
        assert c.get("/api/state").status_code == 401


def test_add_importance_and_guest_cannot_edit(setup):
    app, admin, alice, bob = setup
    ids = local_ids(alice)
    assert len(ids) == 8
    imps = [alice.post("/api/queue", json={"source": "local", "source_id": i}).json()["importance"] for i in ids[:3]]
    assert imps == [1.0, 0.5, 0.333]
    assert alice.post("/api/queue", json={"source": "local", "source_id": ids[0]}).status_code == 409  # duplicate

    q = alice.get("/api/state").json()["queue"]
    assert len(q) == 3
    tid = q[0]["id"]
    assert alice.delete(f"/api/queue/{tid}").status_code == 403
    assert bob.post(f"/api/queue/{tid}/move", json={"index": 2}).status_code == 403
    assert admin.post(f"/api/queue/{tid}/move", json={"index": 2}).status_code == 200
    assert admin.get("/api/state").json()["queue"][2]["id"] == tid
    assert admin.delete(f"/api/queue/{tid}").status_code == 200
    assert [t["index"] for t in admin.get("/api/state").json()["queue"]] == [0, 1]


def test_play_next_first_request_always_wins_then_odds_drop(setup):
    app, admin, alice, bob = setup
    ids = local_ids(alice)
    for i in ids[:4]:
        bob.post("/api/queue", json={"source": "local", "source_id": i})
    r = alice.post("/api/queue", json={"source": "local", "source_id": ids[5], "play_next": True}).json()
    assert r["granted"] and r["chance"] == 1.0 and r["position"] == 0
    me = alice.get("/api/me").json()
    assert me["next_requests"] == 1 and me["next_request_chance"] == 0.5

    # a second winner queues *behind* the first one
    r2 = bob.post("/api/queue", json={"source": "local", "source_id": ids[6], "play_next": True}).json()
    assert r2["granted"] and r2["position"] == 1

    # guests can only request their own tracks
    bobs = [t for t in bob.get("/api/state").json()["queue"] if t["added_by_name"] == "Bob" and not t["play_next"]]
    assert alice.post(f"/api/queue/{bobs[0]['id']}/request-next").status_code == 403


def test_playback_engine_with_dummy_player(setup):
    app, admin, alice, bob = setup
    ids = local_ids(alice)
    for i in ids[:2]:
        alice.post("/api/queue", json={"source": "local", "source_id": i})
    engine = app.state.engine

    async def run():
        await engine.tick()
        now = engine.now_playing()
        assert now and now["status"] == "playing"
        assert engine.media_url(now).startswith("http://jukebox.lan:8000/media/")
        await engine.tick()  # sees it playing
        engine.local.started -= 3600  # fast-forward past the end
        await engine.tick()
        assert engine.now_playing()["id"] != now["id"]
        await engine.skip()
        assert engine.now_playing() is None

    asyncio.run(run())
    hist = admin.get("/api/state").json()["history"]
    assert [h["status"] for h in hist] == ["skipped", "played"]


def test_media_is_served_for_the_speaker(setup):
    app, admin, alice, bob = setup
    tid = local_ids(alice)[0]
    with TestClient(app) as anon:  # the WiiM isn't logged in
        r = anon.get(f"/media/{tid}.wav")
        assert r.status_code == 200 and r.content[:4] == b"RIFF"
        assert anon.get("/media/../../etc/passwd").status_code == 404


def test_admin_can_ban_and_reset(setup):
    app, admin, alice, bob = setup
    ids = local_ids(alice)
    alice.post("/api/queue", json={"source": "local", "source_id": ids[0]})
    uid = alice.get("/api/me").json()["id"]
    assert admin.patch(f"/api/admin/users/{uid}", json={"reset_counts": True}).status_code == 200
    assert alice.get("/api/me").json()["next_track_importance"] == 1.0
    assert admin.patch(f"/api/admin/users/{uid}", json={"banned": True}).status_code == 200
    assert alice.get("/api/state").status_code == 403


# ---------------------------------------------------------------- Home Assistant add-on
ADDON_KEYS = ["ADMIN_PASSWORD", "PLAYER", "HA_ENTITY_ID", "MUSIC_DIR", "DB_PATH", "HA_URL", "HA_TOKEN",
              "PUBLIC_BASE_URL", "PARTY_PIN", "SUPERVISOR_TOKEN", "IMPORTANCE_DECAY", "ADDON_OPTIONS_FILE",
              "JUKEBOX_ENV_FILE", "SPOTIFY_CLIENT_ID"]


def test_addon_options_and_supervisor_defaults(tmp_path, monkeypatch):
    import json
    from app import config

    for k in ADDON_KEYS:
        monkeypatch.delenv(k, raising=False)
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({"admin_password": "pw", "player": "homeassistant", "party_pin": "",
                                "ha_entity_id": "media_player.wiim_pro", "music_dir": "/media/music",
                                "public_base_url": "", "importance_decay": 0.5}))
    monkeypatch.setenv("ADDON_OPTIONS_FILE", str(opts))
    monkeypatch.setenv("JUKEBOX_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("MUSIC_DIR", "/music")  # option must win over an image default
    monkeypatch.setenv("SUPERVISOR_TOKEN", "sup-token")
    answers = {
        "/network/info": {"interfaces": [{"primary": False, "ipv4": {"address": ["10.0.0.5/24"]}},
                                         {"primary": True, "ipv4": {"address": ["192.168.1.10/24"]}}]},
        "/addons/self/info": {"network": {"8000/tcp": 8123}},
    }
    monkeypatch.setattr(config, "_supervisor_get", lambda path: answers[path])

    s = config.load_settings()
    assert s.admin_password == "pw" and s.party_pin == ""
    assert s.player == "homeassistant" and s.ha_entity_id == "media_player.wiim_pro"
    assert s.music_dir == "/media/music"
    assert s.db_path == str(tmp_path / "jukebox.db")
    assert s.ha_url == "http://supervisor/core" and s.ha_token == "sup-token"
    assert s.public_base_url == "http://192.168.1.10:8123"
    assert s.importance_decay == 0.5


def test_spotify_connect_by_pasting_redirect_url(tmp_path, monkeypatch):
    s = Settings(admin_password="pw", db_path=str(tmp_path / "j.db"), music_dir=str(tmp_path),
                 spotify_client_id="a" * 32, spotify_client_secret="b" * 32)
    app = create_app(s, start_engine=False)
    got = []

    async def fake_exchange(code):
        got.append(code)
        app.state.db.set_kv("spotify_refresh_token", "r")

    monkeypatch.setattr(app.state.spotify, "exchange_code", fake_exchange)
    with TestClient(app) as host, TestClient(app) as guest:
        host.post("/api/login", json={"name": "Host", "admin_password": "pw"})
        guest.post("/api/login", json={"name": "Guest"})
        r = host.get("/spotify/login", follow_redirects=False)
        state = r.headers["location"].split("state=")[1].split("&")[0]
        pasted = f"http://127.0.0.1:8000/spotify/callback?code=abc&state={state}"
        assert guest.post("/spotify/complete", json={"url": pasted}).status_code == 403
        bad = pasted.replace(state, "wrong")
        assert host.post("/spotify/complete", json={"url": bad}).status_code == 400
        assert host.post("/spotify/complete", json={"url": pasted}).status_code == 200
        assert got == ["abc"] and host.get("/api/state").json()["sources"]["spotify"]


def test_scan_skips_nas_folders_and_unreadable_dirs(tmp_path, monkeypatch):
    import os

    from app import library
    from app.db import DB

    music = tmp_path / "Daphne_Music"
    make_wav(music / "Artist" / "Album" / "Good.wav")
    for junk in ("#recycle", "@eaDir", ".AppleDouble"):
        make_wav(music / junk / "Junk.wav")
    make_wav(music / "Locked" / "Hidden.wav")

    real_scandir = os.scandir

    def scandir(path="."):
        if os.path.basename(os.fspath(path)) == "Locked":
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    db = DB(":memory:")
    assert library.scan(db, str(music)) == 1
    row = db.one("SELECT * FROM library")
    assert (row["title"], row["artist"], row["album"]) == ("Good", "Artist", "Album")


def test_rescan_only_rereads_new_or_changed_files(tmp_path, monkeypatch):
    from app import library
    from app.db import DB

    music = tmp_path / "music"
    for i in range(3):
        make_wav(music / "A" / f"T{i}.wav")
    db = DB(":memory:")
    assert library.scan(db, str(music)) == 3

    reads = []
    real = library._read_track
    monkeypatch.setattr(library, "_read_track", lambda p, r, m: reads.append(p.name) or real(p, r, m))
    make_wav(music / "A" / "New.wav")
    (music / "A" / "T0.wav").unlink()
    assert library.scan(db, str(music)) == 3
    assert reads == ["New.wav"]
    assert {r["title"] for r in db.all("SELECT title FROM library")} == {"T1", "T2", "New"}
    assert library.progress["running"] is False and library.progress["tracks"] == 3


def test_old_database_is_upgraded(tmp_path):
    import sqlite3

    from app import library
    from app.db import DB

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE library (id TEXT PRIMARY KEY, path TEXT NOT NULL, title TEXT NOT NULL,"
                " artist TEXT NOT NULL DEFAULT '', album TEXT NOT NULL DEFAULT '', duration_ms INTEGER NOT NULL DEFAULT 0)")
    con.execute("INSERT INTO library VALUES ('x', 'A/T.wav', 'T', 'A', '', 0)")
    con.commit(); con.close()
    make_wav(tmp_path / "music" / "A" / "T.wav")
    db = DB(str(path))
    assert library.scan(db, str(tmp_path / "music")) == 1


def test_version_matches_addon_config():
    import yaml

    from app import __version__

    cfg = yaml.safe_load((Path(__file__).parents[1] / "party_jukebox" / "config.yaml").read_text())
    assert cfg["version"] == __version__


def test_login_page_knows_whether_a_pin_is_needed(setup):
    app, *_ = setup
    with TestClient(app) as anon:
        info = anon.get("/api/info").json()
        assert info["pin_required"] is True and info["pin_numeric"] is True


def test_spotify_login_details_instead_of_app_codes_are_caught(tmp_path):
    s = Settings(admin_password="pw", db_path=str(tmp_path / "j.db"), music_dir=str(tmp_path),
                 spotify_client_id="daphne@example.com", spotify_client_secret="hunter2")
    app = create_app(s, start_engine=False)
    with TestClient(app) as host:
        host.post("/api/login", json={"name": "Host", "admin_password": "pw"})
        assert "developer.spotify.com" in host.get("/api/state").json()["spotify_problem"]
        r = host.get("/spotify/login", follow_redirects=False)
        assert r.status_code == 400 and "isn't your Spotify login" not in r.text and "aren't your Spotify login" in r.text

    s.spotify_client_id, s.spotify_client_secret = "4f8a9c2e7b1d4e6fa0c3b5d7e9f1a2b4", "0" * 32
    app = create_app(s, start_engine=False)
    with TestClient(app) as host:
        host.post("/api/login", json={"name": "Host2", "admin_password": "pw"})
        assert host.get("/api/state").json()["spotify_problem"] == ""
        r = host.get("/spotify/login", follow_redirects=False)
        assert r.status_code in (302, 307), (r.status_code, r.text[:300])
        assert "accounts.spotify.com" in r.headers["location"]


# ---------------------------------------------------------------- Spotify device handling
def test_pick_spotify_device():
    from app.spotify import Spotify

    phone = {"id": "p", "name": "Daphne's iPhone", "is_active": True}
    wiim = {"id": "w", "name": "WiiM Pro Plus", "is_active": False}
    assert Spotify.pick_device([phone, wiim])["id"] == "w"            # finds the WiiM by itself
    assert Spotify.pick_device([phone, wiim], "wiim pro")["id"] == "w"  # partial, any case
    assert Spotify.pick_device([phone, wiim], "Kitchen") is None
    assert Spotify.pick_device([phone])["id"] == "p"                  # only/active device
    assert Spotify.pick_device([]) is None


def _fake_spotify(tmp_path, devices, play_404_first=True):
    import httpx

    from app.db import DB
    from app.spotify import Spotify

    calls = []
    state = {"played": 0}

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        if req.url.path == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": devices})
        if req.url.path == "/v1/me/player/play":
            state["played"] += 1
            if play_404_first and state["played"] == 1:
                return httpx.Response(404, json={"error": {"reason": "NO_ACTIVE_DEVICE"}})
            return httpx.Response(204)
        return httpx.Response(204)

    s = Settings(admin_password="pw", spotify_client_id="a" * 32, spotify_client_secret="b" * 32)
    sp = Spotify(s, DB(str(tmp_path / "j.db")))
    sp.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sp._access_token, sp._expires_at = "tok", float("inf")
    return sp, calls


def test_spotify_wakes_an_idle_wiim_then_plays(tmp_path, monkeypatch):
    import asyncio as aio

    from app import spotify as spmod

    async def no_sleep(_):
        pass

    monkeypatch.setattr(spmod.asyncio, "sleep", no_sleep)
    sp, calls = _fake_spotify(tmp_path, [{"id": "w", "name": "WiiM Pro", "is_active": False}])
    aio.run(sp.play("track1"))
    plays = [c for c in calls if c[1] == "/v1/me/player/play"]
    assert len(plays) == 2 and all(c[2]["device_id"] == "w" for c in plays)
    assert ("PUT", "/v1/me/player", {}) in calls  # transferred to the WiiM in between


def test_spotify_explains_when_it_cannot_see_the_wiim(tmp_path):
    import asyncio as aio

    from app.spotify import SpotifyError

    sp, _ = _fake_spotify(tmp_path, [])
    with pytest.raises(SpotifyError) as err:
        aio.run(sp.play("track1"))
    assert "can't see the WiiM" in str(err.value) and "play any song on the WiiM once" in str(err.value)


def test_lone_speaker_is_picked_even_with_coded_names():
    from app.spotify import Spotify

    devs = [{"id": "1", "name": "55a4223000a8f26fef3c848b19a61ebc1ab5947b", "type": "Smartphone"},
            {"id": "2", "name": "d2a3612dccbfdb686ef80730259243a588d1fc4a", "type": "Speaker"},
            {"id": "3", "name": "898c418110915c8a3120b2e50d669c02c263891f", "type": "Computer"}]
    assert Spotify.pick_device(devs)["id"] == "2"
    devs.append({"id": "4", "name": "33ca4d767fdfd3ca0fb7fd030738418b7d6cfcc4", "type": "Speaker"})
    assert Spotify.pick_device(devs) is None  # two speakers: the host has to choose


def test_host_can_choose_the_spotify_device(tmp_path, monkeypatch):
    import asyncio as aio

    s = Settings(admin_password="pw", db_path=str(tmp_path / "j.db"), music_dir=str(tmp_path),
                 spotify_client_id="a" * 32, spotify_client_secret="b" * 32)
    app = create_app(s, start_engine=False)
    sp = app.state.spotify
    devices = [{"id": "dev-a", "name": "55a4223000a8f26fef3c848b19a61ebc1ab5947b", "type": "Speaker", "is_active": False},
               {"id": "dev-b", "name": "33ca4d767fdfd3ca0fb7fd030738418b7d6cfcc4", "type": "Speaker", "is_active": True}]

    async def fake_devices():
        return devices

    played = []

    async def fake_call(method, path, **kw):
        played.append((method, path, kw.get("params", {}).get("device_id")))

    monkeypatch.setattr(sp, "devices", fake_devices)
    monkeypatch.setattr(sp, "_call", fake_call)
    with TestClient(app) as host, TestClient(app) as guest:
        host.post("/api/login", json={"name": "Host", "admin_password": "pw"})
        guest.post("/api/login", json={"name": "Guest"})
        listed = host.get("/api/admin/spotify-devices").json()
        assert [d["chosen"] for d in listed] == [False, False]
        assert guest.post("/api/admin/spotify-device", json={"id": "dev-b"}).status_code == 403
        assert host.post("/api/admin/spotify-device", json={"id": "dev-b"}).status_code == 200
        assert [d["chosen"] for d in host.get("/api/admin/spotify-devices").json()] == [False, True]

    devices[1]["is_active"] = False  # nothing playing yet, so the chosen speaker is named
    sp._device_id = None  # choice must survive a restart: it's read back from the database
    aio.run(sp.play("t1"))
    assert ("PUT", "/me/player/play", "dev-b") in played


# ---------------------------------------------------------------- Music Assistant
def test_music_assistant_plays_every_source_through_one_player(tmp_path):
    import asyncio as aio
    import json

    import httpx

    from app.db import DB
    from app.engine import Engine
    from app.players import MusicAssistantPlayer
    from app.spotify import Spotify

    calls = []
    ha_state = {"state": "playing"}

    def handler(req: httpx.Request):
        if req.method == "POST":
            calls.append((req.url.path, json.loads(req.content)))
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"state": ha_state["state"], "attributes": {"media_duration": 200}})

    s = Settings(admin_password="pw", player="music_assistant", ha_url="http://supervisor/core", ha_token="t",
                 ha_entity_id="media_player.wiim_ma", public_base_url="http://192.168.4.247:8000",
                 music_dir=str(tmp_path))
    db = DB(str(tmp_path / "j.db"))
    engine = Engine(s, db, Spotify(s, db))
    assert isinstance(engine.local, MusicAssistantPlayer) and engine.spotify is engine.local
    engine.local.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    spotify_track = {"source": "spotify", "source_id": "abc123"}
    local_track = {"source": "local", "source_id": "f00"}
    aio.run(engine.local.play(spotify_track, None))
    aio.run(engine.local.play(local_track, "http://192.168.4.247:8000/media/f00.flac"))
    assert [c[0] for c in calls] == ["/core/api/services/music_assistant/play_media"] * 2
    assert calls[0][1] == {"entity_id": "media_player.wiim_ma", "media_id": "spotify://track/abc123",
                           "media_type": "track", "enqueue": "replace", "radio_mode": False}
    assert calls[1][1]["media_id"] == "http://192.168.4.247:8000/media/f00.flac"

    assert aio.run(engine.local.status()).state == "playing"
    ha_state["state"] = "idle"
    st = aio.run(engine.local.status())
    assert st.state == "stopped" and st.ident is None


def test_engine_moves_on_when_music_assistant_adds_its_own_song(setup, monkeypatch):
    import asyncio as aio

    from app import engine as engmod
    from app.players import Player, Status

    app, admin, alice, bob = setup
    for i in local_ids(alice)[:2]:
        alice.post("/api/queue", json={"source": "local", "source_id": i})
    engine = app.state.engine

    class FakeMA(Player):
        reports_track_changes = True

        def __init__(self):
            self.now = Status("stopped")
            self.played = []

        async def play(self, track, url):
            self.played.append(track["title"])

        async def status(self):
            return self.now

    ma = FakeMA()
    engine.local = engine.spotify = ma
    clock = [1000.0]
    monkeypatch.setattr(engmod.time, "time", lambda: clock[0])

    async def run():
        await engine.tick()                       # starts our first track
        first = engine.now_playing()["id"]
        ma.now = Status("playing", 1000, 200000, "Previous Song|Someone")  # stale title at the start
        await engine.tick()
        clock[0] += 10
        ma.now = Status("playing", 10000, 200000, "Song 0|Artist 0")
        await engine.tick()                       # title settles: noted, not a change
        clock[0] += 10
        ma.now = Status("playing", 20000, 200000, "Song 0|Artist 0")
        await engine.tick()
        assert engine.now_playing()["id"] == first and len(ma.played) == 1
        ma.now = Status("playing", 2000, 240000, "Radio Pick|Stranger")  # "don't stop the music"
        await engine.tick()
        assert engine.now_playing()["id"] != first and len(ma.played) == 2

    aio.run(run())


def test_spotify_track_that_never_starts_explains_what_spotify_saw(setup, monkeypatch):
    import asyncio as aio

    from app import engine as engmod
    from app.players import Player, Status

    app, admin, alice, bob = setup
    engine = app.state.engine
    db = app.state.db
    tid = db.run("INSERT INTO tracks(source,source_id,title,added_at) VALUES('spotify','sp1','Dubstep Proper',0)")
    db.place(tid, 0)

    class StuckSpotify(Player):
        async def play(self, track, url):
            pass

        async def status(self):
            return Status("paused", 0, 0, "other", detail="Spotify says it is paused on 'Cirrus' on a Smartphone (55a422…)")

    engine.spotify = StuckSpotify()
    clock = [1000.0]
    monkeypatch.setattr(engmod.time, "time", lambda: clock[0])

    async def run():
        await engine.tick()
        clock[0] += StuckSpotify.start_timeout + 1
        await engine.tick()

    aio.run(run())
    err = engine.last_error
    assert "Dubstep Proper" in err and "Smartphone" in err and "music_assistant" in err


def test_music_assistant_tries_other_spotify_formats_then_search(tmp_path):
    import asyncio as aio
    import json

    import httpx

    from app.players import MusicAssistantPlayer

    sent = []
    accept = {"https://open.spotify.com/track/xyz"}
    not_found = httpx.Response(500, json={"message": "The requested media item could not be found."})

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        sent.append(body["media_id"])
        return httpx.Response(200, json=[]) if body["media_id"] in accept else not_found

    ma = MusicAssistantPlayer("http://supervisor/core", "t", "media_player.office_2")
    ma.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    track = {"source": "spotify", "source_id": "xyz", "title": "Papua New Guinea",
             "artist": "The Future Sound Of London, Someone"}

    aio.run(ma.play(track, None))
    assert sent == ["spotify://track/xyz", "https://open.spotify.com/track/xyz"]
    sent.clear()
    aio.run(ma.play(track, None))  # remembers the format that worked
    assert sent == ["https://open.spotify.com/track/xyz"]

    # nothing matches: falls back to a search by title + first artist, then explains
    accept.clear()
    sent.clear()
    with pytest.raises(RuntimeError, match="check that Spotify is added"):
        aio.run(ma.play(track, None))
    assert sent[-1] == "Papua New Guinea" and len(sent) == 4

    accept.add("Papua New Guinea")
    aio.run(ma.play(track, None))


# ---------------------------------------------------------------- gapless playback
class _FakeGaplessMA:
    """Pretends to be Music Assistant: tracks what was played/queued and what the speaker shows."""

    def __init__(self):
        from app.players import Status

        self.reports_track_changes = True
        self.supports_preload = True
        self.now = Status("stopped")
        self.played, self.preloaded = [], []

    async def play(self, track, url):
        self.played.append(track["title"])

    async def preload(self, track, url):
        self.preloaded.append(track["title"])

    async def status(self):
        return self.now

    async def stop(self):
        pass


def _gapless_setup(setup, monkeypatch, n=3):
    from app import engine as engmod

    app, admin, alice, bob = setup
    for i in local_ids(alice)[:n]:
        alice.post("/api/queue", json={"source": "local", "source_id": i})
    engine = app.state.engine
    ma = _FakeGaplessMA()
    engine.local = engine.spotify = ma
    clock = [1000.0]
    monkeypatch.setattr(engmod.time, "time", lambda: clock[0])
    return app, engine, ma, clock


def test_gapless_queues_next_song_early_and_takes_over_without_restarting(setup, monkeypatch):
    import asyncio as aio

    from app.players import Status

    app, engine, ma, clock = _gapless_setup(setup, monkeypatch)
    order = [t["title"] for t in app.state.db.queue()]

    async def run():
        await engine.tick()                                   # first song starts
        first = engine.now_playing()["title"]
        clock[0] += 10
        ma.now = Status("playing", 10_000, 200_000, f"{first}|A")
        await engine.tick()
        assert ma.preloaded == []                             # not near the end yet
        clock[0] += 180
        ma.now = Status("playing", 190_000, 200_000, f"{first}|A")
        await engine.tick()
        assert ma.preloaded == [order[1]]                     # queued ahead, 10s before the end
        await engine.tick()
        assert ma.preloaded == [order[1]]                     # only once
        clock[0] += 12
        ma.now = Status("playing", 1_000, 210_000, f"{order[1]}|A")  # speaker rolled straight on
        await engine.tick()
        assert engine.now_playing()["title"] == order[1]
        assert ma.played == [first]                           # no restart: it was already playing
        clock[0] += 10
        ma.now = Status("playing", 11_000, 210_000, f"{order[1]}|A")
        await engine.tick()                                   # title matches: nothing restarted
        assert ma.played == [first]

    aio.run(run())
    assert [h["status"] for h in app.state.db.history()][:1] == ["played"]


def test_gapless_falls_back_when_queue_changed_after_preloading(setup, monkeypatch):
    import asyncio as aio

    from app.players import Status

    app, engine, ma, clock = _gapless_setup(setup, monkeypatch)
    db = app.state.db

    async def run():
        await engine.tick()
        first = engine.now_playing()["title"]
        clock[0] += 10
        ma.now = Status("playing", 10_000, 200_000, f"{first}|A")
        await engine.tick()
        clock[0] += 180
        ma.now = Status("playing", 192_000, 200_000, f"{first}|A")
        await engine.tick()
        preloaded = ma.preloaded[0]
        q = db.queue()
        db.place(q[1]["id"], 0)                               # host reorders after we preloaded
        wanted = db.queue()[0]["title"]
        clock[0] += 10
        ma.now = Status("playing", 1_000, 200_000, f"{preloaded}|A")
        await engine.tick()
        assert engine.now_playing()["title"] == wanted and ma.played[-1] == wanted

    aio.run(run())


def test_gapless_corrects_speaker_playing_something_else(setup, monkeypatch):
    import asyncio as aio

    from app.players import Status

    app, engine, ma, clock = _gapless_setup(setup, monkeypatch)

    async def run():
        await engine.tick()
        first = engine.now_playing()["title"]
        clock[0] += 10
        ma.now = Status("playing", 10_000, 200_000, f"{first}|A")
        await engine.tick()
        clock[0] += 180
        ma.now = Status("playing", 192_000, 200_000, f"{first}|A")
        await engine.tick()
        nxt = ma.preloaded[0]
        clock[0] += 10
        ma.now = Status("playing", 1_000, 200_000, "Totally Different Radio Tune|X")
        await engine.tick()                                   # adopted provisionally
        assert engine.now_playing()["title"] == nxt
        clock[0] += 8
        ma.now = Status("playing", 9_000, 200_000, "Totally Different Radio Tune|X")
        await engine.tick()                                   # settled: wrong song -> restart ours
        assert ma.played[-1] == nxt

    aio.run(run())


# ---------------------------------------------------------------- replays, art, QR, screen
def test_played_songs_are_marked_and_can_be_added_again_at_low_importance(setup):
    import asyncio as aio

    app, admin, alice, bob = setup
    sid = local_ids(alice)[0]
    alice.post("/api/queue", json={"source": "local", "source_id": sid})
    engine = app.state.engine

    async def play_through():
        await engine.tick()
        await engine.tick()
        engine.local.started -= 3600
        await engine.tick()

    aio.run(play_through())
    res = {r["source_id"]: r for r in bob.get("/api/search", params={"source": "local"}).json()}
    assert res[sid]["played_at"] and not res[sid]["queued"]

    r = bob.post("/api/queue", json={"source": "local", "source_id": sid}).json()
    assert r["replay"] is True and r["importance"] == pytest.approx(0.1)   # bob's 1st track x 0.1
    res = {r["source_id"]: r for r in bob.get("/api/search", params={"source": "local"}).json()}
    assert res[sid]["queued"]
    q = bob.get("/api/state").json()["queue"]
    assert q[0]["replay"] == 1

    # play-next odds are scaled down too: 100% x 0.1
    tid = q[0]["id"]
    r = bob.post(f"/api/queue/{tid}/request-next").json()
    assert r["chance"] == pytest.approx(0.1)


def test_local_album_art_from_folder_and_embedded(setup, tmp_path):
    import io

    from mutagen.id3 import APIC, ID3
    from mutagen.mp3 import MP3  # noqa: F401  (ensures mp3 support is present)

    app, admin, alice, bob = setup
    db = app.state.db
    music = Path(app.state.settings.music_dir)
    rows = {r["path"]: r["id"] for r in db.all("SELECT id, path FROM library")}
    # folder image for "Artist 0"
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    (music / "Artist 0" / "cover.png").write_bytes(png)
    folder_track = next(i for p, i in rows.items() if p.startswith("Artist 0/"))
    with TestClient(app) as anon:
        r = anon.get(f"/art/local/{folder_track}")
        assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content == png

    # embedded art in an MP3 (ID3 APIC) without any folder image
    mp3_dir = music / "Embedded"
    mp3_dir.mkdir()
    mp3 = mp3_dir / "song.mp3"
    mp3.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 417 * 4)
    tags = ID3()
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="cover", data=b"\xff\xd8jpegdata"))
    tags.save(str(mp3))
    from app import library
    library.scan(db, str(music))
    mp3_id = db.one("SELECT id FROM library WHERE path='Embedded/song.mp3'")["id"]
    app.state.settings.fetch_online_art = False
    with TestClient(app) as anon:
        r = anon.get(f"/art/local/{mp3_id}")
        assert r.status_code == 200 and r.content == b"\xff\xd8jpegdata"
        no_art = next(i for p, i in rows.items() if p.startswith("Artist 1/"))
        assert anon.get(f"/art/local/{no_art}").status_code == 404
    del io


def test_qr_code_and_screen_access(setup):
    app, admin, alice, bob = setup
    st = admin.get("/api/state").json()
    assert "/screen?key=" in st["screen_url"]
    key = st["screen_url"].split("key=")[1]
    assert alice.get("/api/state").json()["screen_url"] == ""          # guests don't get the link

    svg = admin.get("/api/qr.svg").text
    assert svg.startswith("<svg") and "xmlns=\"http://www.w3.org/2000/svg\"" in svg and "path" in svg
    assert alice.get("/api/qr.svg").status_code == 403
    assert alice.get("/api/qr.svg", params={"target": "screen", "key": key}).status_code == 403

    with TestClient(app) as tablet:                                     # no login, just the link
        assert tablet.get("/api/screen").status_code == 403
        assert tablet.get("/api/screen", params={"key": "nope"}).status_code == 403
        data = tablet.get("/api/screen", params={"key": key}).json()
        assert data["pin"] == "1234" and "up_next" in data
        assert tablet.get("/api/qr.svg", params={"key": key}).status_code == 200
        assert tablet.get("/screen").status_code == 200


# ---------------------------------------------------------------- 1.5: search filters, playlists, name & theme
def test_search_filters_by_field_and_all_sources(setup):
    app, admin, alice, bob = setup
    db = app.state.db
    db.run("UPDATE library SET album='Blue Album' WHERE title='Song 1'")
    by_artist = alice.get("/api/search", params={"source": "local", "field": "artist", "q": "Artist 1"}).json()
    assert by_artist and all(r["artist"] == "Artist 1" for r in by_artist)
    # "Song" matches titles, but no artist is called that
    assert alice.get("/api/search", params={"source": "local", "field": "artist", "q": "Song"}).json() == []
    album = alice.get("/api/search", params={"source": "local", "field": "album", "q": "blue"}).json()
    assert [r["title"] for r in album] == ["Song 1"]
    # "all" works without Spotify: local results only, each marked with its source
    both = alice.get("/api/search", params={"q": "Song 2", "field": "title"}).json()
    assert [(r["source"], r["title"]) for r in both] == [("local", "Song 2")]
    assert "played_at" in both[0] and both[0]["queued"] is False


def test_spotify_field_query():
    from app.spotify import Spotify

    assert Spotify.field_query("daft punk", "artist") == 'artist:"daft punk"'
    assert Spotify.field_query('get "lucky"', "title") == 'track:"get lucky"'
    assert Spotify.field_query("anything", "all") == "anything"


def test_spotify_combined_search_interleaves(setup, monkeypatch):
    app, admin, alice, bob = setup
    sp = app.state.spotify

    async def fake_search(q, field="all"):
        return [{"source": "spotify", "source_id": f"sp{i}", "title": f"Song {i} (Spotify)", "artist": "X",
                 "album": "", "duration_ms": 1000, "art_url": "", "art_large": ""} for i in range(3)]

    monkeypatch.setattr(type(sp), "connected", property(lambda self: True))
    monkeypatch.setattr(sp, "search", fake_search)
    rows = alice.get("/api/search", params={"q": "Song"}).json()
    assert [r["source"] for r in rows[:6]] == ["local", "spotify"] * 3
    assert len(rows) == 3 + 8


def test_name_and_theme(setup):
    app, admin, alice, bob = setup
    assert alice.post("/api/admin/appearance", json={"theme": "christmas"}).status_code == 403
    assert admin.post("/api/admin/appearance", json={"theme": "disco"}).status_code == 400
    r = admin.post("/api/admin/appearance", json={"name": "  Craig's   Xmas Bash ", "theme": "christmas"}).json()
    assert r == {"name": "Craig's Xmas Bash", "theme": "christmas"}
    with TestClient(app) as anon:
        info = anon.get("/api/info").json()
        assert info["name"] == "Craig's Xmas Bash" and info["theme"] == "christmas"
        assert anon.get("/").headers["cache-control"] == "no-cache"
        assert "data-theme" in anon.get("/themes.css").text
    assert alice.get("/api/state").json()["theme"] == "christmas"
    key = admin.get("/api/state").json()["screen_url"].split("key=")[1]
    assert alice.get("/api/screen", params={"key": key}).json()["name"] == "Craig's Xmas Bash"
    admin.post("/api/admin/appearance", json={"name": ""})  # empty name: back to the default
    assert alice.get("/api/state").json()["name"] == "Party Jukebox"


def test_add_whole_playlist_uses_normal_rules(setup, monkeypatch):
    app, admin, alice, bob = setup
    sp = app.state.spotify
    tracks = [{"source": "spotify", "source_id": f"t{i}", "title": f"Track {i}", "artist": "A", "album": "B",
               "duration_ms": 1000, "art_url": "", "art_large": ""} for i in range(6)]
    tracks.append(dict(tracks[0]))  # duplicates in a playlist are only added once

    async def fake_tracks(pid, limit=500):
        assert pid == "pl1"
        return [dict(t) for t in tracks]

    monkeypatch.setattr(sp, "playlist_tracks", fake_tracks)
    alice_tid = alice.post("/api/queue", json={"source": "local", "source_id": local_ids(alice)[0]}).json()["id"]
    assert alice.post("/api/spotify/playlists/pl1/add").status_code == 403  # host only
    r = admin.post("/api/spotify/playlists/pl1/add").json()
    assert r == {"added": 6, "skipped": 1, "replays": 0}
    q = admin.get("/api/state").json()["queue"]
    host = sorted(t["importance"] for t in q if t["added_by_name"] == "Host")
    assert host == pytest.approx(sorted(fairness.importance(n) for n in range(6)))  # each one counts
    assert any(t["id"] == alice_tid for t in q)
    # adding it again skips everything already queued
    assert admin.post("/api/spotify/playlists/pl1/add").json()["added"] == 0
    listed = admin.get("/api/spotify/playlists/pl1").json()
    assert all(t["queued"] for t in listed)


def test_spotify_playlist_parsing(tmp_path):
    import asyncio as aio

    import httpx

    from app.db import DB
    from app.spotify import Spotify

    seen = []

    def handler(req: httpx.Request):
        seen.append(req.url.path)
        if req.url.path == "/v1/me":
            return httpx.Response(200, json={"id": "craig"})
        if req.url.path == "/v1/me/playlists":
            return httpx.Response(200, json={"items": [
                {"id": "p1", "name": "Party", "owner": {"id": "craig", "display_name": "Craig"}, "items": {"total": 3},
                 "images": [{"url": "big"}, {"url": "mid"}, {"url": "small"}]},
                {"id": "p2", "name": "Today's Top Hits", "owner": {"id": "spotify", "display_name": "Spotify"},
                 "tracks": {"total": 50}, "images": []}], "next": None})
        if req.url.path.endswith("/items"):
            return httpx.Response(404, json={})  # older API: only /tracks exists
        track = lambda i: {"id": f"t{i}", "name": f"T{i}", "type": "track", "artists": [{"name": "A"}],  # noqa: E731
                           "album": {"name": "B", "images": []}, "duration_ms": 1}
        return httpx.Response(200, json={"items": [
            {"track": track(1)}, {"track": {**track(2), "is_local": True}}, {"track": {"type": "episode", "id": "e"}},
            {"track": None}, {"item": track(3)}], "next": None})

    s = Settings(admin_password="pw", spotify_client_id="a" * 32, spotify_client_secret="b" * 32)
    db = DB(str(tmp_path / "j.db"))
    sp = Spotify(s, db)
    sp.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sp._access_token, sp._expires_at = "tok", float("inf")
    lists = aio.run(sp.playlists())
    assert lists == [{"id": "p1", "name": "Party", "owner": "Craig", "readable": True, "tracks": 3, "art_url": "mid"},
                     {"id": "p2", "name": "Today's Top Hits", "owner": "Spotify", "readable": False, "tracks": 50,
                      "art_url": ""}]
    assert [t["source_id"] for t in aio.run(sp.playlist_tracks("p1"))] == ["t1", "t3"]
    assert "/v1/playlists/p1/tracks" in seen
    # connections made before playlists were supported need reconnecting
    db.set_kv("spotify_scope", "user-read-playback-state user-modify-playback-state")
    assert sp.can_read_playlists is False
    db.set_kv("spotify_scope", "user-read-playback-state playlist-read-private")
    assert sp.can_read_playlists is True


# ---------------------------------------------------------------- busy Spotify in Music Assistant
def test_music_assistant_busy_spotify_is_not_treated_as_missing(tmp_path):
    import asyncio as aio
    import json

    import httpx

    from app.players import MusicAssistantPlayer, PlayerBusy

    sent = []
    busy = httpx.Response(500, json={"message": "Spotify has reached its limit of 1 concurrent source streams "
                                                "after waiting 15 seconds."})

    def handler(req: httpx.Request):
        sent.append(json.loads(req.content)["media_id"])
        return busy

    ma = MusicAssistantPlayer("http://supervisor/core", "t", "media_player.kitchen")
    ma.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(PlayerBusy, match="one song at a time"):
        aio.run(ma.play({"source": "spotify", "source_id": "abc", "title": "Blinding Lights", "artist": "The Weeknd"},
                        None))
    assert sent == ["spotify://track/abc"]  # no pointless retries under other names, no search


def test_busy_spotify_waits_instead_of_skipping_the_queue(setup, monkeypatch):
    import asyncio as aio

    from app import engine as engmod
    from app.players import Player, PlayerBusy, Status

    app, admin, alice, bob = setup
    engine, db = app.state.engine, app.state.db
    for i in range(3):
        db.place(db.run("INSERT INTO tracks(source,source_id,title,added_at) VALUES('spotify',?,?,0)",
                        f"sp{i}", f"Spotify {i}"), i)
    local_id = local_ids(alice)[0]
    alice.post("/api/queue", json={"source": "local", "source_id": local_id})
    loc = next(t for t in db.queue() if t["source"] == "local")
    db.place(loc["id"], 3)  # local song last

    class BusyThenFine(Player):
        busy = 2
        played: list = []

        async def play(self, track, url):
            if track["source"] == "spotify" and self.busy:
                self.busy -= 1
                raise PlayerBusy("busy")
            self.played.append(track["title"])

        async def status(self):
            return Status("playing", 1000, 200000, None)

    p = BusyThenFine()
    engine.spotify = engine.local = p
    clock = [1000.0]
    monkeypatch.setattr(engmod.time, "time", lambda: clock[0])

    async def run():
        await engine.tick()  # busy: Spotify 0 goes back on top, nothing is dropped
        assert [t["title"] for t in db.queue()][0] == "Spotify 0" and db.current() is None
        await engine.tick()  # too soon to ask again
        assert p.busy == 1
        clock[0] += engmod.BUSY_RETRY_SECONDS + 1
        await engine.tick()  # busy again: the local song goes first meanwhile
        assert db.current()["source"] == "local"
        q = [t["title"] for t in db.queue()]
        assert q[:3] == ["Spotify 0", "Spotify 1", "Spotify 2"]

    aio.run(run())
    assert not db.all("SELECT * FROM tracks WHERE status='error'")


def test_gapless_can_be_turned_off(setup, monkeypatch):
    import asyncio as aio

    from app.players import Status

    app, engine, ma, clock = _gapless_setup(setup, monkeypatch)
    engine.s.gapless_playback = False
    order = [t["title"] for t in app.state.db.queue()]

    async def run():
        await engine.tick()
        clock[0] += 190
        ma.now = Status("playing", 195_000, 200_000, f"{order[0]}|A")
        await engine.tick()
        assert ma.preloaded == []                 # nothing handed over early
        ma.now = Status("stopped")
        await engine.tick()                       # the song ended: the next one starts the normal way
        assert ma.played == order[:2]

    aio.run(run())


# ---------------------------------------------------------------- Spotify-only (spotify_connect) mode
def test_spotify_connect_mode_hides_local_music(tmp_path):
    import asyncio as aio

    from app.players import SpotifyPlayer

    music = tmp_path / "music"
    make_wav(music / "A" / "Local Song.wav")
    s = Settings(admin_password="pw", db_path=str(tmp_path / "j.db"), music_dir=str(music), player="spotify_connect")
    app = create_app(s, start_engine=False)
    engine, db = app.state.engine, app.state.db
    assert isinstance(engine.spotify, SpotifyPlayer) and engine.local is engine.spotify
    with TestClient(app) as c:
        c.post("/api/login", json={"name": "Host", "admin_password": "pw"})
        st = c.get("/api/state").json()
        assert st["local_enabled"] is False and st["sources"]["local"] is False
        assert db.one("SELECT COUNT(*) AS n FROM library")["n"] == 0   # the folder isn't scanned
        assert c.get("/api/search", params={"source": "local"}).json() == []  # treated as a Spotify search
        assert c.post("/api/queue", json={"source": "local", "source_id": "x"}).status_code == 400
        assert c.post("/api/admin/rescan").status_code == 400

    # a local song left in the queue from before is skipped, not sent to Spotify
    tid = db.run("INSERT INTO tracks(source,source_id,title,added_at) VALUES('local','x','Old Local',0)")
    db.place(tid, 0)
    played = []

    async def fake_play(track, url):
        played.append(track["title"])

    engine.spotify.play = fake_play
    aio.run(engine.tick())
    assert played == [] and db.track(tid)["status"] == "skipped"


def test_spotify_keeps_playing_on_a_speaker_group(tmp_path):
    """A WiiM group shows up in Spotify as its main speaker. Sending the next song to one particular
    WiiM (the chosen one) would pull it out of the group, so keep playing where the music already is."""
    import asyncio as aio

    devices = [{"id": "office", "name": "Office", "type": "Speaker", "is_active": False},
               {"id": "kitchen", "name": "Kitchen", "type": "Speaker", "is_active": True}]
    sp, calls = _fake_spotify(tmp_path, devices, play_404_first=False)
    sp.choose_device("office")
    aio.run(sp.play("t1"))
    play = [c for c in calls if c[1] == "/v1/me/player/play"]
    assert play == [("PUT", "/v1/me/player/play", {})]            # no device named: stays on the group
    assert all("device_id" not in c[2] for c in calls if c[1] in ("/v1/me/player/repeat", "/v1/me/player/shuffle"))
    assert not [c for c in calls if c[1] == "/v1/me/player" and c[0] == "PUT"]  # no transfer

    # a phone that happens to be active doesn't count: the chosen speaker is used
    calls.clear()
    devices[1].update(type="Smartphone")
    aio.run(sp.play("t2"))
    assert [c[2] for c in calls if c[1] == "/v1/me/player/play"] == [{"device_id": "office"}]


# ---------------------------------------------------------------- now-playing screen: artist pictures & videos
def _fake_visuals(tmp_path, youtube_key="", fanart_key=""):
    import httpx

    from app.db import DB
    from app.visuals import Visuals

    calls = []

    def handler(req: httpx.Request):
        calls.append((req.url.host, req.url.path, dict(req.url.params)))
        if req.url.path.endswith("/search.php"):
            if req.url.params["s"] == "Nobody":
                return httpx.Response(200, json={"artists": None})
            return httpx.Response(200, json={"artists": [{
                "idArtist": "111", "strArtist": "Daft Punk", "strMusicBrainzID": "mb-daft",
                "strArtistFanart": "http://r2.theaudiodb.com/fan1.jpg", "strArtistFanart2": "https://x/fan2.jpg",
                "strArtistFanart3": None, "strArtistFanart4": "", "strArtistWideThumb": "https://x/wide.jpg",
                "strArtistThumb": 'https://x/bad".jpg'}]})
        if req.url.path.endswith("/mvid.php"):
            return httpx.Response(200, json={"mvids": [
                {"strTrack": "Get Lucky (Official Video)", "strMusicVid": "http://www.youtube.com/watch?v=5NV6Rdv1a3I"},
                {"strTrack": "Around the World", "strMusicVid": "https://youtu.be/K0HSD_i2DvA"}]})
        if req.url.host == "api.deezer.com":
            q = req.url.params["q"]
            return httpx.Response(200, json={"data": [{"name": q, "picture_xl": f"https://d/{q.split()[0].lower()}.jpg"}]})
        if req.url.host == "musicbrainz.org":
            return httpx.Response(200, json={"artists": [{"id": "mb-nobody", "name": "Nobody"}]})
        if req.url.host == "webservice.fanart.tv":
            if req.url.params.get("api_key") != "good":
                return httpx.Response(401)
            if req.url.path.endswith("/mb-daft"):
                return httpx.Response(200, json={
                    "artistbackground": [{"url": "http://assets.fanart.tv/bg-low.jpg", "likes": "1"},
                                         {"url": "https://assets.fanart.tv/bg-top.jpg", "likes": "9"}],
                    "artistthumb": [{"url": "https://assets.fanart.tv/thumb.jpg", "likes": "3"}],
                    "hdmusiclogo": [{"url": "https://assets.fanart.tv/logo.png"}]})
            if req.url.path.endswith("/mb-nobody"):
                return httpx.Response(200, json={"artistbackground": [{"url": "https://assets.fanart.tv/nb.jpg"}]})
            return httpx.Response(404)
        if req.url.host == "www.googleapis.com":
            return httpx.Response(200, json={"items": [{"id": {"videoId": "abcdefghijk"}}]})
        return httpx.Response(404)

    v = Visuals(DB(str(tmp_path / "v.db")), True, youtube_key, fanart_key)
    v.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return v, calls


def test_visuals_from_theaudiodb_with_cache(tmp_path):
    import asyncio as aio

    v, calls = _fake_visuals(tmp_path)
    got = aio.run(v.for_track("Daft Punk, Pharrell Williams", "Get Lucky - Radio Edit"))
    # http upgraded to https, empty and unsafe links dropped, widescreen pictures first
    assert got == {"images": ["https://r2.theaudiodb.com/fan1.jpg", "https://x/fan2.jpg", "https://x/wide.jpg",
                              "https://d/daft.jpg"],  # plus Deezer's photo
                   "video": "5NV6Rdv1a3I"}
    assert calls[0][2] == {"s": "Daft Punk"}  # only the first artist is looked up
    n = len(calls)
    assert aio.run(v.for_track("Daft Punk", "Around the World"))["video"] == "K0HSD_i2DvA"
    assert len(calls) == n  # artist and video list both cached
    # a song with no listed video, and no YouTube key: no video, and that's remembered
    assert aio.run(v.for_track("Daft Punk", "Unknown Song"))["video"] is None
    assert not [c for c in calls if c[0] == "www.googleapis.com"]


def test_visuals_fallbacks(tmp_path):
    import asyncio as aio

    from app.visuals import youtube_id

    v, calls = _fake_visuals(tmp_path, youtube_key="k")
    got = aio.run(v.for_track("Nobody", "Some Song"))
    assert got == {"images": ["https://d/nobody.jpg"], "video": "abcdefghijk"}  # Deezer photo, YouTube search
    got = aio.run(v.for_track("Daft Punk", "Unknown Song"))
    assert got["video"] == "abcdefghijk"  # found by YouTube search with the host's key
    assert youtube_id("https://www.youtube.com/embed/K0HSD_i2DvA") == "K0HSD_i2DvA"
    assert youtube_id("https://evil.example/watch?v=K0HSD_i2DvA") is None
    v.enabled = False
    assert aio.run(v.for_track("Daft Punk", "Get Lucky")) == {"images": [], "video": None}


def test_screen_visuals_endpoint(setup):
    app, admin, alice, bob = setup
    r = alice.post("/api/queue", json={"source": "local", "source_id": local_ids(alice)[0]}).json()
    assert alice.get("/api/screen/visuals", params={"track": r["id"]}).status_code == 403  # guests need the key
    key = admin.get("/api/state").json()["screen_url"].split("key=")[1]
    app.state.visuals.enabled = False  # no lookups online from the tests
    with TestClient(app) as tablet:
        got = tablet.get("/api/screen/visuals", params={"track": r["id"], "key": key})
        assert got.status_code == 200 and set(got.json()) == {"images", "video", "enabled"}
        assert tablet.get("/api/screen/visuals", params={"track": 9999, "key": key}).status_code == 404


def test_spotify_substituted_copy_counts_as_our_song():
    import asyncio as aio

    from app.players import SpotifyPlayer

    class Stub:
        item: dict = {}

        async def play(self, track_id):
            pass

        async def status(self):
            return {"is_playing": True, "progress_ms": 5000, "item": self.item, "device": {"type": "AVR", "id": "x"}}

    sp = Stub()
    p = SpotifyPlayer(sp)

    async def run():
        await p.play({"source_id": "asked", "title": "How Did This Happen !?"}, None)
        sp.item = {"id": "other", "name": "How Did This Happen!?", "duration_ms": 1}
        assert (await p.status()).ident == "asked"  # same song, other copy
        sp.item = {"id": "other2", "name": "Something", "linked_from": {"id": "asked"}}
        assert (await p.status()).ident == "asked"  # Spotify says it stands in for ours
        sp.item = {"id": "next", "name": "A Different Song"}
        assert (await p.status()).ident == "next"  # really moved on

    aio.run(run())


def test_visuals_from_fanart_tv(tmp_path):
    import asyncio as aio

    v, calls = _fake_visuals(tmp_path)
    aio.run(v.for_track("Daft Punk", "Get Lucky"))
    assert not [c for c in calls if c[0] in ("webservice.fanart.tv", "musicbrainz.org")]  # no key: not asked

    (tmp_path / "f").mkdir()
    v, calls = _fake_visuals(tmp_path / "f", fanart_key="good")
    got = aio.run(v.for_track("Daft Punk", "Get Lucky"))["images"]
    # most-liked background first, then photos; logos left out; MusicBrainz id came from TheAudioDB
    assert got[-3:] == ["https://assets.fanart.tv/bg-top.jpg", "https://assets.fanart.tv/bg-low.jpg",
                        "https://assets.fanart.tv/thumb.jpg"]
    assert not [c for c in calls if c[0] == "musicbrainz.org"]
    got = aio.run(v.for_track("Nobody", "Song"))["images"]  # unknown to TheAudioDB: id from MusicBrainz
    assert "https://assets.fanart.tv/nb.jpg" in got

    (tmp_path / "b").mkdir()
    v, calls = _fake_visuals(tmp_path / "b", fanart_key="bad")
    assert aio.run(v.for_track("Daft Punk", "Get Lucky"))["images"]  # a wrong key just means fewer pictures


# ---------------------------------------------------------------- shuffle all / saved parties
def test_weighted_shuffle_is_fair_for_equal_weights_and_favours_heavy_ones():
    rng = random.Random(7)
    firsts = [0] * 5
    for _ in range(5000):
        firsts[fairness.weighted_shuffle(list(range(5)), lambda _: 0.05, rng)[0]] += 1
    assert all(abs(f - 1000) < 120 for f in firsts)  # equal weights: a true shuffle
    items = [("guest", 1.0)] * 3 + [("host", fairness.HOST_WEIGHT)] * 10
    mean_guest = statistics.mean(
        i for _ in range(500) for i, t in enumerate(fairness.weighted_shuffle(items, lambda t: t[1], rng))
        if t[0] == "guest")
    assert mean_guest < 2.5  # guests' songs come out ahead of a pile of host songs


def test_host_shuffle_all_keeps_play_next_on_top(setup, monkeypatch):
    app, admin, alice, bob = setup
    ids = local_ids(alice)
    for i in ids[:5]:
        admin.post("/api/queue", json={"source": "local", "source_id": i})
    won = alice.post("/api/queue", json={"source": "local", "source_id": ids[5], "play_next": True}).json()
    assert won["granted"]
    bob.post("/api/queue", json={"source": "local", "source_id": ids[6]})
    before = admin.get("/api/state").json()["queue"]
    assert alice.post("/api/queue/shuffle").status_code == 403  # host only

    seen = []
    real = fairness.weighted_shuffle
    monkeypatch.setattr(fairness, "weighted_shuffle",
                        lambda items, w, rng=None: seen.extend(w(t) for t in items) or real(items, w, rng))
    r = admin.post("/api/queue/shuffle").json()
    assert r == {"ok": True, "shuffled": 6}
    after = admin.get("/api/state").json()["queue"]
    assert after[0]["id"] == won["id"]
    assert sorted(t["id"] for t in after) == sorted(t["id"] for t in before)
    assert [t["index"] for t in after] == list(range(7))
    assert sorted(seen) == [fairness.HOST_WEIGHT] * 5 + [1.0]  # host songs all alike; Bob's keeps its importance


def _played(db, title, start, source="spotify", status="played", user=None):
    return db.run("INSERT INTO tracks(source,source_id,title,artist,album,duration_ms,added_by,status,added_at,"
                  "started_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", source, f"id-{title}", title, "Band", "LP",
                  180000, user, status, start, start, start + 180)


def test_party_playlist_saved_by_hand_and_by_itself(setup, tmp_path, monkeypatch):
    import csv as _csv
    import io
    import time

    app, admin, alice, bob = setup
    db, saver = app.state.db, app.state.saver
    saver.s.party_dir = str(tmp_path / "parties")
    now = time.time()
    _played(db, "Old night", now - 3 * 86400)  # an earlier night: its own party
    for n in range(6):
        _played(db, f"Song {n}", now - 7200 + n * 200)
    _played(db, "Skipped one", now - 5000, status="skipped")

    assert alice.get("/api/admin/parties").status_code == 403
    info = admin.get("/api/admin/parties").json()
    assert info["unsaved"] == 7 and info["parties"] == [] and not info["spotify_ok"]

    made = []

    async def fake_create(name, description, ids):
        made.append((name, ids))
        return "https://open.spotify.com/playlist/xyz"

    monkeypatch.setattr(type(app.state.spotify), "connected", property(lambda self: True))
    monkeypatch.setattr(app.state.spotify, "create_playlist", fake_create)

    # quiet for less than the party-end time: nothing yet
    assert asyncio.run(saver.check(busy=False, name="Party Jukebox")) == []
    monkeypatch.setattr(time, "time", lambda: now + 3600)
    saver._idle_since = now - 3600
    assert asyncio.run(saver.check(busy=True, name="x")) == []  # music playing again: not over
    saver._idle_since = now - 3600
    saved = asyncio.run(saver.check(busy=False, name="Party Jukebox"))
    assert [p["tracks"] for p in saved] == [6]  # the old single song is too short to count by itself
    assert made == [(saved[0]["name"], [f"id-Song {n}" for n in range(6)])]
    assert saved[0]["spotify_url"].endswith("xyz")
    rows = list(_csv.reader(io.StringIO(Path(saved[0]["file"]).read_text())))
    assert rows[0][:3] == ["played_at", "title", "artist"] and [r[1] for r in rows[1:]] == [f"Song {n}" for n in range(6)]
    m3u = Path(saved[0]["file"]).with_suffix(".m3u").read_text()
    assert "spotify:track:id-Song 0" in m3u

    # nothing new: the button says so; a new song can be saved by hand
    assert admin.post("/api/admin/parties/save").status_code == 400
    _played(db, "Encore", now + 100)
    r = admin.post("/api/admin/parties/save").json()["saved"]
    assert r[0]["tracks"] == 1
    listed = admin.get("/api/admin/parties").json()["parties"]
    assert [p["tracks"] for p in listed] == [1, 6]
    dl = admin.get(f"/api/admin/parties/{listed[1]['id']}.csv")
    assert dl.status_code == 200 and "Song 5" in dl.text and "Skipped one" not in dl.text
    assert admin.delete(f"/api/admin/parties/{listed[0]['id']}").status_code == 200
    assert len(admin.get("/api/admin/parties").json()["parties"]) == 1


def test_spotify_create_playlist_falls_back_to_older_endpoints(tmp_path):
    import httpx

    from app.db import DB
    from app.spotify import Spotify

    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/me":
            return httpx.Response(200, json={"id": "host1"})
        if req.url.path in ("/v1/me/playlists", "/v1/playlists/p1/items"):
            return httpx.Response(404, json={"error": {"status": 404}})
        if req.url.path == "/v1/users/host1/playlists":
            return httpx.Response(201, json={"id": "p1", "external_urls": {"spotify": "https://open.spotify.com/playlist/p1"}})
        return httpx.Response(201, json={"snapshot_id": "s"})

    sp = Spotify(Settings(admin_password="pw", spotify_client_id="a" * 32, spotify_client_secret="b" * 32),
                 DB(str(tmp_path / "j.db")))
    sp.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sp._access_token, sp._expires_at = "tok", float("inf")
    url = asyncio.run(sp.create_playlist("Party 12 Dec", "desc", [f"t{i}" for i in range(150)]))
    assert url == "https://open.spotify.com/playlist/p1"
    assert calls.count(("POST", "/v1/playlists/p1/tracks")) == 2  # 100 + 50


def test_a_blip_mid_song_does_not_end_it_but_a_real_end_does(setup, monkeypatch, caplog):
    import asyncio as aio
    import logging

    from app import engine as engmod
    from app.players import Player, Status

    app, admin, alice, bob = setup
    engine, db = app.state.engine, app.state.db
    for n in (1, 2):
        db.place(db.run("INSERT INTO tracks(source,source_id,title,duration_ms,added_at) "
                        f"VALUES('spotify','sp{n}','Song {n}',200000,0)"), n)
    script = []

    class FlakySpotify(Player):
        async def play(self, track, url):
            pass

        async def status(self):
            return script.pop(0)

    engine.spotify = FlakySpotify()
    monkeypatch.setattr(engmod.time, "time", lambda: 1000.0)
    playing = lambda pos: Status("playing", pos, 200000, "sp1")  # noqa: E731
    blip = Status("stopped", detail="Spotify says nothing is playing on any device")
    caplog.set_level(logging.INFO, "jukebox.engine")

    async def run(n):
        for _ in range(n):
            await engine.tick()

    aio.run(run(1))  # starts Song 1
    script[:] = [playing(60000), blip, blip, playing(66000)]
    aio.run(run(4))
    assert db.current()["title"] == "Song 1"  # two odd polls in a row: still the same song
    assert "checking again" in caplog.text

    script[:] = [blip, blip, blip]
    aio.run(run(3))
    assert db.current()["title"] == "Song 2"  # it really stopped: move on, saying why
    assert "'Song 1' ended: the speaker stopped, at 1:06 of 3:20" in caplog.text

    script[:] = [Status("playing", 196000, 200000, "sp2"), Status("paused", 0, 200000, "sp2")]
    aio.run(run(2))
    assert db.current() is None  # paused back at 0 right at the end: finished straight away
    assert "'Song 2' ended: it went back to the start, paused, at 3:16 of 3:20" in caplog.text


def test_spotify_quota_exceeded_backs_off_without_more_requests(tmp_path):
    import httpx

    from app.db import DB
    from app.spotify import QUOTA_WAIT, Spotify, SpotifyRateLimited

    calls = []

    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(429, json={"error": {"status": 429, "message": "Too many requests",
                                                   "reason": "QUOTA_EXCEEDED"}})

    sp = Spotify(Settings(admin_password="pw", spotify_client_id="a" * 32, spotify_client_secret="b" * 32),
                 DB(str(tmp_path / "j.db")))
    sp.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sp._access_token, sp._expires_at = "tok", float("inf")
    for _ in range(5):
        with pytest.raises(SpotifyRateLimited) as e:
            asyncio.run(sp.status())
    assert len(calls) == 1 and sp.blocked  # asked once, then waits
    assert "quota" in str(e.value) and e.value.until - __import__("time").time() > QUOTA_WAIT - 5


def test_spotify_connect_is_asked_rarely_mid_song_never_while_paused_and_waits_out_limits(setup, monkeypatch):
    import asyncio as aio

    from app import engine as engmod
    from app.players import SpotifyPlayer
    from app.spotify import SpotifyRateLimited

    app, admin, alice, bob = setup
    engine, db = app.state.engine, app.state.db
    for n in (1, 2):
        db.place(db.run("INSERT INTO tracks(source,source_id,title,duration_ms,added_at) "
                        f"VALUES('spotify','sp{n}','Song {n}',200000,0)"), n)
    clock = [1000.0]
    monkeypatch.setattr(engmod.time, "time", lambda: clock[0])

    class FakeApi:
        blocked, polls, limited = False, 0, False

        async def play(self, track_id):
            if self.limited:
                raise SpotifyRateLimited("quota used up", clock[0] + 600)
            self.started = (track_id, clock[0])

        async def status(self):
            self.polls += 1
            tid, t0 = self.started
            pos = int((clock[0] - t0) * 1000)
            done = pos >= 200000  # a finished single track: paused back at the start
            return {"is_playing": not done, "progress_ms": 0 if done else pos, "device": {},
                    "item": {"id": tid, "name": "x", "duration_ms": 200000}}

    api = FakeApi()
    engine.spotify, engine._spotify_api = SpotifyPlayer(api), api

    async def run(seconds):
        for _ in range(int(seconds / 2)):
            await engine.tick()
            clock[0] += 2

    aio.run(run(20))
    started = api.polls  # a few to see it start
    aio.run(run(100))
    assert db.current()["title"] == "Song 1"
    assert api.polls - started <= 2  # then about once a minute (was 50 at one request every 2 seconds)
    assert engine.now_playing()["position_ms"] == pytest.approx(120000, abs=2500)  # the timer still moves

    engine.paused, before = True, api.polls
    aio.run(run(120))
    assert api.polls == before  # paused by the host: Spotify isn't asked at all
    engine.paused = False

    api.limited = True
    aio.run(run(150))  # the rest of Song 1, then Song 2 can't start yet
    assert api.polls - before <= 5  # 10 s before the end, then as it ends
    assert db.current() is None
    q = db.queue()
    assert [t["title"] for t in q] == ["Song 2"]  # waiting on top, not thrown away as an error
    assert "quota" in engine.last_error


def test_spotify_connect_whole_song_costs_few_requests_and_no_gap(setup, monkeypatch):
    import asyncio as aio

    from app import engine as engmod
    from app.players import SpotifyPlayer

    app, *_ = setup
    engine, db = app.state.engine, app.state.db
    for n in (1, 2):
        db.place(db.run("INSERT INTO tracks(source,source_id,title,duration_ms,added_at) "
                        f"VALUES('spotify','sp{n}','Song {n}',200000,0)"), n)
    clock = [1000.0]
    monkeypatch.setattr(engmod.time, "time", lambda: clock[0])

    class Api:
        blocked, polls = False, 0

        async def play(self, track_id):
            self.started = (track_id, clock[0])

        async def status(self):
            self.polls += 1
            tid, t0 = self.started
            pos = int((clock[0] - t0 - 1.3) * 1000)  # the speaker starts a little late
            done = pos >= 200000
            return {"is_playing": not done and pos > 0, "progress_ms": 0 if done else max(pos, 0), "device": {},
                    "item": {"id": tid, "name": "x", "duration_ms": 200000}}

    api = Api()
    engine.spotify, engine._spotify_api = SpotifyPlayer(api), api

    async def run():
        while db.current() is None or db.current()["title"] == "Song 1":
            await engine.tick()
            clock[0] += 2

    aio.run(run())
    assert api.polls <= 8  # a whole 3:20 song (it was about 100 at one request every 2 seconds)
    assert clock[0] - 1000 <= 201.3 + 4  # and the next song starts within a couple of seconds of the end
