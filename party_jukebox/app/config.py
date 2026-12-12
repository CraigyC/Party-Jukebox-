"""Configuration, read from environment variables (or a .env file)."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


log = logging.getLogger("jukebox.config")
SUPERVISOR = "http://supervisor"


def _load_addon_options(path: Path) -> bool:
    """When running as a Home Assistant add-on, settings come from the add-on's Configuration tab."""
    if not path.is_file():
        return False
    try:
        options = json.loads(path.read_text())
    except ValueError:
        return False
    for key, value in options.items():
        if value is not None and value != "":
            os.environ[key.upper()] = str(value)
    os.environ.setdefault("DB_PATH", str(path.parent / "jukebox.db"))
    return True


def _supervisor_get(path: str) -> dict:
    import httpx

    token = os.environ.get("SUPERVISOR_TOKEN", "")
    r = httpx.get(f"{SUPERVISOR}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=5)
    r.raise_for_status()
    return r.json().get("data", {})


def _addon_defaults() -> None:
    """Fill in what the Supervisor can tell us, so the user doesn't have to."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    # talk to Home Assistant through the Supervisor proxy: no long-lived token needed
    if not os.environ.get("HA_URL"):
        os.environ["HA_URL"] = f"{SUPERVISOR}/core"
        os.environ["HA_TOKEN"] = token
    if not os.environ.get("PUBLIC_BASE_URL"):
        try:
            net = _supervisor_get("/network/info")
            iface = next((i for i in net.get("interfaces", []) if i.get("primary")), None)
            ip = ((iface or {}).get("ipv4") or {}).get("address", [""])[0].split("/")[0]
            port = (_supervisor_get("/addons/self/info").get("network") or {}).get("8000/tcp") or 8000
            if ip:
                os.environ["PUBLIC_BASE_URL"] = f"http://{ip}:{port}"
                log.info("speaker will fetch local files from %s", os.environ["PUBLIC_BASE_URL"])
        except Exception as e:
            log.warning("couldn't work out this machine's address (%s); set public_base_url in the add-on options", e)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


@dataclass
class Settings:
    # --- access ---
    admin_password: str = ""
    party_pin: str = ""  # optional PIN guests must enter to join
    secret_key: str = ""

    # --- storage / library ---
    db_path: str = "data/jukebox.db"
    music_dir: str = "music"
    # URL the WiiM / Home Assistant uses to fetch local files from this server,
    # e.g. http://192.168.1.50:8000 (must be reachable from the speaker, so not localhost)
    public_base_url: str = "http://127.0.0.1:8000"

    # --- fairness tuning ---
    # importance of a user's n-th track = 1 / (1 + IMPORTANCE_DECAY * (n - 1))
    importance_decay: float = 1.0
    # chance a user's k-th "play next" request is honoured = 1 / (1 + PLAY_NEXT_DECAY * (k - 1))
    play_next_decay: float = 1.0
    # songs that have already played can be added again, with importance (and play-next odds) x this
    replay_importance: float = 0.1
    # look up album art online for local files that have none of their own
    fetch_online_art: bool = True
    gapless_playback: bool = True
    screen_visuals: bool = True
    youtube_api_key: str = ""
    fanart_api_key: str = ""
    # save the night's playlist once nothing has played for this many minutes (0 = only by hand)
    party_end_minutes: float = 30.0
    # where saved playlists (.csv / .m3u) are written; empty = /share/party_jukebox, or next to the database
    party_dir: str = ""

    # --- playback for local files: wiim | homeassistant | dummy ---
    player: str = "dummy"

    @property
    def local_enabled(self) -> bool:
        """spotify_connect plays only Spotify, so the speaker never has to switch inputs."""
        return self.player != "spotify_connect"
    wiim_host: str = ""
    ha_url: str = ""
    ha_token: str = ""
    ha_entity_id: str = ""

    # --- Spotify (optional) ---
    spotify_client_id: str = ""
    spotify_client_secret: str = ""
    spotify_redirect_uri: str = "http://127.0.0.1:8000/spotify/callback"
    spotify_device_name: str = ""  # the WiiM's Spotify Connect name

    poll_seconds: float = 2.0

    @property
    def spotify_configured(self) -> bool:
        return bool(self.spotify_client_id and self.spotify_client_secret)


def load_settings() -> Settings:
    if _load_addon_options(Path(_env("ADDON_OPTIONS_FILE", "/data/options.json"))):
        _addon_defaults()
    _load_dotenv(Path(_env("JUKEBOX_ENV_FILE", ".env")))
    s = Settings(
        admin_password=_env("ADMIN_PASSWORD"),
        party_pin=_env("PARTY_PIN"),
        secret_key=_env("SECRET_KEY"),
        db_path=_env("DB_PATH", "data/jukebox.db"),
        music_dir=_env("MUSIC_DIR", "music"),
        public_base_url=_env("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/"),
        importance_decay=_float("IMPORTANCE_DECAY", 1.0),
        play_next_decay=_float("PLAY_NEXT_DECAY", 1.0),
        replay_importance=_float("REPLAY_IMPORTANCE", 0.1),
        fetch_online_art=_env("FETCH_ONLINE_ART", "true").lower() not in ("0", "false", "no", "off"),
        gapless_playback=_env("GAPLESS_PLAYBACK", "true").lower() not in ("0", "false", "no", "off"),
        screen_visuals=_env("SCREEN_VISUALS", "true").lower() not in ("0", "false", "no", "off"),
        youtube_api_key=_env("YOUTUBE_API_KEY"),
        fanart_api_key=_env("FANART_API_KEY"),
        party_end_minutes=_float("PARTY_END_MINUTES", 30.0),
        party_dir=_env("PARTY_DIR"),
        player=_env("PLAYER", "dummy").lower(),
        wiim_host=_env("WIIM_HOST"),
        ha_url=_env("HA_URL").rstrip("/"),
        ha_token=_env("HA_TOKEN"),
        ha_entity_id=_env("HA_ENTITY_ID"),
        spotify_client_id=_env("SPOTIFY_CLIENT_ID"),
        spotify_client_secret=_env("SPOTIFY_CLIENT_SECRET"),
        spotify_redirect_uri=_env("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8000/spotify/callback"),
        spotify_device_name=_env("SPOTIFY_DEVICE_NAME"),
        poll_seconds=_float("POLL_SECONDS", 2.0),
    )
    if not s.admin_password:
        raise RuntimeError("An admin password must be set (ADMIN_PASSWORD, or admin_password in the add-on options)")
    return s
