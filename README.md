# Party Jukebox

A self-hosted party jukebox. Guests open a web page on their phones, pick a name and add songs from
**Spotify** or a **local music folder**. The music plays on a **WiiM** streamer, either directly or
through **Home Assistant**. Only the host can edit the queue.

## How the fairness works

| Rule | Default behaviour |
|---|---|
| **Importance.** Each track a guest adds counts for less than their last one. | 1st track 100%, 2nd 50%, 3rd 33%, 4th 25% … |
| **Shuffle by importance.** A new track drops into a random slot in the queue. Lower importance pushes it towards the back. | At 100% any slot is equally likely. At 25% it lands near the end. |
| **Play-next requests.** Guests can ask for a track to play next. Every request they make lowers the odds of the next one. | 1st request always wins, then 50%, 33%, 25% … Winners queue up in the order they won. |
| **Host powers.** Only the host can remove, reorder, skip, pause or clear tracks. The host can also reset a guest's counts or ban them. | |

Both curves can be tuned in `.env` (`IMPORTANCE_DECAY`, `PLAY_NEXT_DECAY`). Set either to `0` to turn that rule off.
The rules live in [`party_jukebox/app/fairness.py`](party_jukebox/app/fairness.py).

Each guest sees their own current importance and their play-next odds. Every queued track shows who added it and its importance.

## How playback works

```
 phones ──► Jukebox (this app) ──┬─ local files ─► WiiM HTTP API ─────────────► WiiM
                                 │                 (or Home Assistant play_media)
                                 └─ Spotify ─────► Spotify Web API ─► Spotify Connect ─► WiiM
```

* **Local files** are served by the jukebox at `PUBLIC_BASE_URL/media/...`. The WiiM is told to play that URL.
  `PLAYER=wiim` talks to the WiiM's own HTTP API, which is the simplest option and needs no Home Assistant.
  `PLAYER=homeassistant` sends the URL to a HA `media_player` entity instead.
* **Mixing both (recommended):** with `PLAYER=music_assistant`, every track goes through [Music Assistant](https://music-assistant.io).
  Music Assistant then streams Spotify and local tracks alike to the WiiM, so the WiiM never has to switch inputs.
  See the add-on's [DOCS.md](party_jukebox/DOCS.md) for setup.
* **Spotify** tracks are started on the WiiM through Spotify Connect, using the host's account.
  **Spotify Premium is required.**
* The app checks the speaker every 2 seconds. When a track ends it starts the next one.
  Spotify's repeat and shuffle are switched off so Spotify doesn't wander into autoplay.

## Run it

### On Home Assistant (as an add-on)

This repo is a Home Assistant add-on repository. You need Home Assistant **OS** or **Supervised**.
Those are the versions that have *Settings → Add-ons*.

1. In Home Assistant go to **Settings → Add-ons → Add-on Store**. Then open **⋮ (top right) → Repositories**.
2. Add `https://github.com/CraigyC/party-jukebox-` and close the dialog.
   Home Assistant can only read **public** repos this way. While this repo is private, use the *local add-on* route below instead.
3. Refresh the page. Then find **Party Jukebox** at the bottom of the store and click **Install**. The first build takes a few minutes.
4. Follow the add-on's **Documentation** tab ([`party_jukebox/DOCS.md`](party_jukebox/DOCS.md)). In short:
   set an admin password and your WiiM's `media_player` entity, then click **Start** and **Open Web UI**.

**Local add-on route (works with a private repo).** Install the **Samba share** or **Advanced SSH & Web Terminal** add-on.
Copy the `party_jukebox` folder into Home Assistant's `addons` folder, so you get `/addons/party_jukebox/config.yaml`.
Then go to **Add-on Store → ⋮ → Check for updates**. It appears under **Local add-ons**.

When running as an add-on you don't need a Home Assistant token or the jukebox's address: both are worked out automatically.
Music goes in Home Assistant's `media/music` folder.

*Home Assistant Container/Core* has no add-ons. Run it with Docker next to HA instead, as below, and use `PLAYER=homeassistant`.

### Docker (a NAS, Raspberry Pi, or any always-on machine)

```bash
cp .env.example .env        # then edit it
mkdir -p data music         # or change the music volume in docker-compose.yml
docker compose up -d --build
```

Then open `http://<server-ip>:8000` and log in as the host using **"I'm the host"** and your `ADMIN_PASSWORD`.
Guests just need the same URL. A QR code of it on the fridge works well.

### Without Docker

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r party_jukebox/requirements.txt
cp .env.example .env        # edit it; set MUSIC_DIR
uvicorn app.main:create_app --factory --app-dir party_jukebox --host 0.0.0.0 --port 8000
```

To try it with no speaker or Spotify, set `PLAYER=dummy`. Playback is then simulated.

## Setting up the speaker

**WiiM direct (`PLAYER=wiim`)**
1. Find the WiiM's IP address in the WiiM Home app (device settings → network) and put it in `WIIM_HOST`.
2. Set `PUBLIC_BASE_URL` to this server's LAN address, e.g. `http://192.168.1.50:8000`. The WiiM fetches files from there,
   so it can't be `localhost`.

**Via Home Assistant (`PLAYER=homeassistant`)**
1. Add the WiiM to HA using the built-in **LinkPlay** integration, or the WiiM integration.
2. Create a long-lived access token: your HA profile → Security.
3. Set `HA_URL`, `HA_TOKEN` and `HA_ENTITY_ID` (e.g. `media_player.wiim_pro`), plus `PUBLIC_BASE_URL` as above.

## Setting up Spotify (optional)

1. Create an app at <https://developer.spotify.com/dashboard>. Tick **Web API**.
   Add the redirect URI `http://127.0.0.1:8000/spotify/callback`.
2. Put the client ID and secret in `.env`, or in the add-on options.
3. Log in as the host and click **Connect Spotify**, then approve.
   Spotify only allows plain-`http` redirects to `127.0.0.1`, so unless your browser is on the server itself, it lands on a page that won't load.
   That's expected. Copy that page's full address into the box on the host page and press **Finish**.
   You only need to do this once; the login is remembered.
4. Open Spotify on your phone and pick the WiiM as the output once, so Spotify knows about it.
   Then click **Show Spotify devices** on the host page and copy the WiiM's name into `SPOTIFY_DEVICE_NAME`.
5. Guests can now search Spotify. Searches go through the host's account.

## Notes and limits

* Guests sign in with just a name, plus the `PARTY_PIN` if you set one. The first phone to use a name keeps it.
  If someone switches phones, the host can use 🗑 to free their name.
  Someone could rejoin under a new name to get full importance again. The host can see and ban this.
* `/media/...` URLs work without login so that the speaker can fetch them. Run the app on your home network only.
  Don't expose it to the internet as-is.
* Queues, guests and the Spotify login are stored in SQLite (`data/jukebox.db`), so they survive restarts.
* Tests: `pip install -r party_jukebox/requirements.txt pytest && python -m pytest`

## API sketch

| Method | Path | Who |
|---|---|---|
| POST | `/api/login`, `/api/logout` | anyone |
| GET | `/api/state` (now playing, queue, history, your stats) | guests |
| GET | `/api/search?source=spotify\|local&q=` | guests |
| POST | `/api/queue` `{source, source_id, play_next}` | guests |
| POST | `/api/queue/{id}/request-next` | the guest who added it |
| DELETE | `/api/queue/{id}` · POST `/api/queue/{id}/move` `{index}` · POST `/api/queue/clear` | host |
| POST | `/api/player/{pause\|resume\|skip}` · POST `/api/volume` | host |
| GET/PATCH/DELETE | `/api/admin/users[/{id}]` · POST `/api/admin/rescan` | host |
