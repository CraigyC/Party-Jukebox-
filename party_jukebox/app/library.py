"""Local music library: scans MUSIC_DIR and indexes tags into SQLite.

Scanning a big library on a network share can take a while, so the scan:
  * saves tracks in batches, so they become searchable while it runs,
  * logs progress and exposes it via `progress` for the web page,
  * only re-reads tags of files that are new or changed since the last scan.
"""
from __future__ import annotations

import hashlib
import logging
import os
import time
from pathlib import Path

from .db import DB

log = logging.getLogger("jukebox.library")

AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".aiff", ".aif", ".wma", ".ape"}
# folders NAS boxes and operating systems keep inside shares; often unreadable and never music
SKIP_DIRS = {"$recycle.bin", "system volume information", "lost+found"}
BATCH = 100
LOG_EVERY_SECONDS = 15

# live status of the current/last scan, read by the web page
progress: dict = {"running": False, "files_seen": 0, "tracks": 0, "started_at": None, "finished_at": None}


def _skip_dir(name: str) -> bool:
    return name[:1] in ".#@" or name.lower() in SKIP_DIRS


def _audio_files(root: Path):
    """Walk the library, skipping system folders, symlink loops and anything we're not allowed to read."""
    def on_error(err: OSError) -> None:
        log.warning("skipping %s: %s", err.filename, err.strerror)

    seen_dirs: set[tuple[int, int]] = set()
    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error, followlinks=True):
        try:
            st = os.stat(dirpath)
            key = (st.st_dev, st.st_ino)
        except OSError:
            key = None
        if key in seen_dirs:
            dirnames[:] = []
            continue
        if key:
            seen_dirs.add(key)
        dirnames[:] = sorted(d for d in dirnames if not _skip_dir(d))
        for name in sorted(filenames):
            if not name.startswith(".") and Path(name).suffix.lower() in AUDIO_EXTS:
                yield Path(dirpath) / name


def _tag(tags, key: str) -> str:
    if not tags:
        return ""
    val = tags.get(key)
    if isinstance(val, list):
        val = val[0] if val else ""
    return str(val or "").strip()


def _read_track(path: Path, root: Path, mutagen) -> tuple[str, str, str, int]:
    # sensible fallbacks for untagged files laid out as Artist/Album/Track
    parents = path.relative_to(root).parent.parts
    title, duration = path.stem, 0
    artist = parents[0] if parents else ""
    album = parents[1] if len(parents) > 1 else ""
    if mutagen:
        try:
            f = mutagen.File(path, easy=True)
            if f is not None:
                title = _tag(f.tags, "title") or title
                artist = _tag(f.tags, "artist") or _tag(f.tags, "albumartist") or artist
                album = _tag(f.tags, "album") or album
                duration = int((getattr(f.info, "length", 0) or 0) * 1000)
        except Exception as e:  # unreadable tags shouldn't stop the scan
            log.debug("could not read tags from %s: %s", path, e)
    return title, artist, album, duration


def scan(db: DB, music_dir: str) -> int:
    """Bring the index up to date with music_dir. Returns the number of tracks in the library."""
    try:
        import mutagen
    except ImportError:  # pragma: no cover
        mutagen = None

    root = Path(music_dir)
    try:
        root_ok = root.is_dir()
    except OSError:
        root_ok = False
    if not root_ok:
        log.warning("music folder %s doesn't exist or can't be read; local library is empty", root)
        db.run("DELETE FROM library")
        progress.update(running=False, files_seen=0, tracks=0, finished_at=time.time())
        return 0

    known = {r["path"]: r for r in db.all("SELECT id, path, mtime, size FROM library")}
    present: set[str] = set()
    batch: list[tuple] = []
    files = reread = 0
    started = last_log = time.time()
    progress.update(running=True, files_seen=0, tracks=len(known), started_at=started, finished_at=None)
    log.info("scanning music folder %s (%d tracks already indexed)...", root, len(known))

    def flush() -> None:
        if batch:
            with db.transaction():
                db.conn.executemany(
                    "INSERT OR REPLACE INTO library(id,path,title,artist,album,duration_ms,mtime,size)"
                    " VALUES(?,?,?,?,?,?,?,?)", batch)
            batch.clear()
        progress["tracks"] = db.one("SELECT COUNT(*) AS n FROM library")["n"]

    try:
        for path in _audio_files(root):
            files += 1
            progress["files_seen"] = files
            rel = path.relative_to(root).as_posix()
            present.add(rel)
            try:
                st = path.stat()
            except OSError as e:
                log.warning("skipping %s: %s", path, e)
                continue
            old = known.get(rel)
            if old and old["mtime"] == st.st_mtime and old["size"] == st.st_size:
                continue  # unchanged since last scan
            reread += 1
            tid = old["id"] if old else hashlib.sha1(rel.encode()).hexdigest()[:16]
            batch.append((tid, rel, *_read_track(path, root, mutagen), st.st_mtime, st.st_size))
            if len(batch) >= BATCH:
                flush()
            if time.time() - last_log > LOG_EVERY_SECONDS:
                last_log = time.time()
                log.info("still scanning: %d music files looked at so far (now in %s)", files, path.parent)
        flush()
        gone = [(r["id"],) for p, r in known.items() if p not in present]
        if gone:
            with db.transaction():
                db.conn.executemany("DELETE FROM library WHERE id=?", gone)
        flush()
    finally:
        progress.update(running=False, finished_at=time.time())

    log.info("indexed %d local tracks from %s in %.0fs (%d new or changed, %d removed)",
             progress["tracks"], root, time.time() - started, reread, len(gone))
    return progress["tracks"]


SEARCH_FIELDS = {"all": ("title", "artist", "album"), "title": ("title",), "artist": ("artist",), "album": ("album",)}


def search(db: DB, query: str, limit: int = 30, field: str = "all") -> list[dict]:
    """Every word must match; field narrows which of title/artist/album they're matched against."""
    columns = SEARCH_FIELDS.get(field, SEARCH_FIELDS["all"])
    terms = [t for t in query.split() if t]
    if not terms:
        return db.all("SELECT * FROM library ORDER BY artist, album, title LIMIT ?", limit)
    where = " AND ".join("(" + " OR ".join(f"{c} LIKE ?" for c in columns) + ")" for _ in terms)
    args: list = []
    for t in terms:
        args += [f"%{t}%"] * len(columns)
    order = "album, path" if field == "album" else "artist, album, title"
    return db.all(f"SELECT * FROM library WHERE {where} ORDER BY {order} LIMIT ?", *args, limit)


def resolve_path(db: DB, music_dir: str, track_id: str) -> Path | None:
    row = db.one("SELECT path FROM library WHERE id=?", track_id)
    if not row:
        return None
    root = Path(music_dir).resolve()
    path = (root / row["path"]).resolve()
    if root not in path.parents or not path.is_file():
        return None
    return path
