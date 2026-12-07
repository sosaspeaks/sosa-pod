import base64
import csv
import hashlib
import io
import os
import posixpath
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote

import mutagen
from mutagen.flac import Picture as FlacPicture
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel
from rapidfuzz import fuzz, process

app = FastAPI(title="sosa-pod")

DB_PATH = "sosa_pod.db"
STATIC_DIR = Path("static")
THUMBS_DIR = STATIC_DIR / "thumbs"
THUMBS_DIR.mkdir(parents=True, exist_ok=True)

SUPPORTED_EXTS = {".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aac", ".alac"}


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS devices (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            last_drive TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            title TEXT,
            artist TEXT,
            album TEXT,
            duration INTEGER,
            cover_thumb TEXT,
            UNIQUE(device_id, rel_path)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS match_overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            sp_key TEXT NOT NULL,
            track_id INTEGER,
            status TEXT NOT NULL,
            UNIQUE(device_id, sp_key)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS playlists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            name TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS playlist_tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            playlist_id INTEGER NOT NULL,
            track_id INTEGER NOT NULL,
            rel_path TEXT,
            position INTEGER NOT NULL,
            FOREIGN KEY(playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
        )
    """)

    # Lightweight migration: ensure playlist_tracks has rel_path and backfill existing rows
    pt_cols = {row[1] for row in c.execute("PRAGMA table_info(playlist_tracks)").fetchall()}
    if "rel_path" not in pt_cols:
        c.execute("ALTER TABLE playlist_tracks ADD COLUMN rel_path TEXT")
    c.execute("""
        UPDATE playlist_tracks
        SET rel_path = (SELECT t.rel_path FROM tracks t WHERE t.id = playlist_tracks.track_id)
        WHERE rel_path IS NULL
    """)

    c.execute(
        "INSERT OR IGNORE INTO devices (id, name, last_drive) VALUES ('ipod_video', 'iPod Video (Rockbox)', 'E:/')"
    )
    c.execute(
        "INSERT OR IGNORE INTO devices (id, name, last_drive) VALUES ('innioasis_y1', 'Innioasis Y1 (Rockbox)', 'F:/')"
    )
    conn.commit()
    conn.close()


init_db()


def normalize_meta(text: str) -> str:
    if not text:
        return ""
    s = text.lower()
    s = re.sub(r"[\(\[].*?[\)\]]", " ", s)
    s = re.sub(r"\s+-\s+(remaster|deluxe|single|live|instrumental|explicit|clean).*$", "", s)
    s = re.sub(r"\b(feat|ft|with)\.?\s+.*$", "", s)
    s = s.replace("&", " and ")
    s = re.sub(r"\bpt\.?\s*", "part ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_m3u_path(raw_path: str) -> str:
    p = raw_path.strip().strip('"').strip("'")
    if not p:
        return ""
    if p.lower().startswith("file://"):
        p = unquote(p[7:])
        # Handle file:///E:/Music/... -> /E:/Music/... -> E:/Music/...
        if re.match(r"^/[A-Za-z]:", p):
            p = p[1:]
    p = p.replace("\\", "/")
    # Strip Windows drive letter (e.g. E: or F:)
    p = re.sub(r"^[A-Za-z]:", "", p)
    # Collapse repeated slashes
    p = re.sub(r"/+", "/", p)
    # Strip leading relative segments like ./ or ../
    while p.startswith("./") or p.startswith("../"):
        if p.startswith("./"):
            p = p[2:]
        elif p.startswith("../"):
            p = p[3:]
    if not p.startswith("/"):
        p = "/" + p
    return p


def clean_filename_stem(stem: str) -> str:
    s = stem.replace("_", " ").strip()
    # Strip common leading track numbers: "01 - ", "01. ", "1-02 ", "01 "
    s = re.sub(r"^\s*\d{1,3}(?:[-.]\d{1,2})?[\s._-]+", "", s)
    return s.strip() or stem.strip()


def parse_m3u_entries(content: str):
    """Parse .m3u/.m3u8 text into structured entries preserving order."""
    entries = []
    pending_extinf = None

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            m = re.match(r"^#EXTINF\s*:\s*[^,]*,(.*)$", line, flags=re.IGNORECASE)
            if m:
                pending_extinf = m.group(1).strip()
            continue

        norm_path = normalize_m3u_path(line)
        if not norm_path or norm_path == "/":
            pending_extinf = None
            continue

        filename = posixpath.basename(norm_path)
        stem = os.path.splitext(filename)[0]
        cleaned_stem = clean_filename_stem(stem)

        ext_artist = ""
        ext_title = ""
        if pending_extinf:
            if " - " in pending_extinf:
                parts = pending_extinf.split(" - ", 1)
                ext_artist, ext_title = parts[0].strip(), parts[1].strip()
            else:
                ext_title = pending_extinf.strip()
        elif " - " in cleaned_stem:
            parts = cleaned_stem.split(" - ", 1)
            ext_artist, ext_title = parts[0].strip(), parts[1].strip()

        label = pending_extinf or cleaned_stem or filename or line

        entries.append({
            "raw_path": line,
            "norm_path": norm_path,
            "filename": filename,
            "stem": stem,
            "cleaned_stem": cleaned_stem,
            "extinf": pending_extinf or "",
            "hint_artist": ext_artist,
            "hint_title": ext_title,
            "label": label,
        })
        pending_extinf = None

    return entries


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
PREFERRED_COVER_NAMES = (
    "cover",
    "folder",
    "front",
    "album",
    "albumart",
    "albumartsmall",
    "artwork",
    "thumb",
)


def _extract_embedded_cover_bytes(raw_audio) -> Optional[bytes]:
    if not raw_audio:
        return None

    # 1. FLAC / native pictures list (prefer front cover type == 3, else any picture)
    if hasattr(raw_audio, "pictures") and raw_audio.pictures:
        front = [p for p in raw_audio.pictures if getattr(p, "type", None) == 3 and getattr(p, "data", None)]
        if front:
            return front[0].data
        for p in raw_audio.pictures:
            if getattr(p, "data", None):
                return p.data

    tags = getattr(raw_audio, "tags", None)
    if not tags:
        return None

    # 2. ID3 APIC / PIC frames (MP3, WAV, AIFF) — prefer type 3 (Front Cover), then type 0 (Other), then any
    apic_candidates = []
    if hasattr(tags, "values"):
        for tag in tags.values():
            cls_name = tag.__class__.__name__.upper()
            frame_id = str(getattr(tag, "FrameID", "")).upper()
            if (cls_name in ("APIC", "PIC") or frame_id.startswith(("APIC", "PIC"))) and getattr(tag, "data", None):
                pic_type = getattr(tag, "type", 0)
                priority = 0 if pic_type == 3 else (1 if pic_type == 0 else 2)
                apic_candidates.append((priority, tag.data))
    if apic_candidates:
        apic_candidates.sort(key=lambda x: x[0])
        return apic_candidates[0][1]

    # 3. MP4 / M4A / ALAC ('covr' atom)
    if "covr" in tags and tags["covr"]:
        try:
            return bytes(tags["covr"][0])
        except Exception:
            pass

    # 4. Ogg Vorbis / Opus ('metadata_block_picture' base64 FLAC Picture block or legacy 'coverart')
    mbp = None
    for key in ("metadata_block_picture", "METADATA_BLOCK_PICTURE"):
        if key in tags and tags[key]:
            mbp = tags[key]
            break
    if mbp:
        pics = []
        for entry in mbp:
            try:
                pic = FlacPicture(base64.b64decode(entry))
                if pic.data:
                    priority = 0 if pic.type == 3 else (1 if pic.type == 0 else 2)
                    pics.append((priority, pic.data))
            except Exception:
                continue
        if pics:
            pics.sort(key=lambda x: x[0])
            return pics[0][1]

    for key in ("coverart", "COVERART"):
        if key in tags and tags[key]:
            try:
                return base64.b64decode(tags[key][0])
            except Exception:
                pass

    # 5. Generic fallback for any other mutagen tag carrying image bytes
    if hasattr(tags, "values"):
        for tag in tags.values():
            if hasattr(tag, "data") and isinstance(getattr(tag, "data", None), (bytes, bytearray)) and tag.data:
                return bytes(tag.data)

    return None


def _find_folder_cover_bytes(folder: Path, folder_art_cache: dict) -> Optional[bytes]:
    folder_key = str(folder).lower()
    if folder_key in folder_art_cache:
        cached_path = folder_art_cache[folder_key]
        if not cached_path:
            return None
        try:
            return Path(cached_path).read_bytes()
        except Exception:
            return None

    chosen = None
    try:
        img_files = []
        for entry in os.scandir(folder):
            if not entry.is_file():
                continue
            name = entry.name
            if name.startswith(".") or name.startswith("._"):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in IMAGE_EXTS:
                img_files.append(entry)

        if img_files:
            preferred_rank = {n: i for i, n in enumerate(PREFERRED_COVER_NAMES)}
            img_files.sort(
                key=lambda e: (
                    preferred_rank.get(os.path.splitext(e.name)[0].lower(), 999),
                    e.name.lower(),
                )
            )
            chosen = img_files[0].path
    except Exception:
        chosen = None

    folder_art_cache[folder_key] = chosen
    if chosen:
        try:
            return Path(chosen).read_bytes()
        except Exception:
            return None
    return None


def extract_lowres_cover(
    raw_audio,
    full_path: Path,
    artist: str,
    album: str,
    folder_art_cache: Optional[dict] = None,
) -> str:
    clean_album = (album or "").strip()
    is_unknown_album = not clean_album or clean_album.lower() == "unknown album"

    if is_unknown_album:
        cache_basis = f"track::{full_path.as_posix().lower()}"
    else:
        cache_basis = f"album::{full_path.parent.as_posix().lower()}||{clean_album.lower()}"

    key = hashlib.md5(cache_basis.encode("utf-8")).hexdigest()[:12]
    filename = f"{key}.jpg"
    out_path = THUMBS_DIR / filename

    if out_path.exists():
        return f"/static/thumbs/{filename}"

    # 1. Try embedded audio metadata cover art first (works even when no folder image exists)
    img_bytes = _extract_embedded_cover_bytes(raw_audio)

    # 2. Fall back to folder cover image (cover.jpg, folder.jpg, front.png, etc.)
    if not img_bytes and full_path is not None:
        if folder_art_cache is None:
            folder_art_cache = {}
        img_bytes = _find_folder_cover_bytes(full_path.parent, folder_art_cache)

    if img_bytes:
        try:
            img = Image.open(io.BytesIO(img_bytes))
            if img.mode not in ("RGB",):
                img = img.convert("RGB")
            img.thumbnail((120, 120), Image.Resampling.LANCZOS)
            img.save(out_path, "JPEG", quality=72, optimize=True)
            return f"/static/thumbs/{filename}"
        except Exception:
            pass

    return ""


class CreateDeviceRequest(BaseModel):
    name: str
    last_drive: str = ""


class ScanRequest(BaseModel):
    device_id: str
    drive_path: str
    clear_existing: bool = True


class ExportRequest(BaseModel):
    device_id: str
    playlist_name: str
    track_ids: List[int]


class SavePlaylistRequest(BaseModel):
    playlist_id: Optional[int] = None
    device_id: str
    name: str
    track_ids: List[int]


class MatchDecision(BaseModel):
    device_id: str
    sp_title: str
    sp_artist: str
    track_id: Optional[int] = None
    status: str


@app.get("/api/devices")
def list_devices():
    conn = get_db()
    rows = conn.execute("SELECT * FROM devices").fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.post("/api/devices")
def create_device(req: CreateDeviceRequest):
    clean_name = req.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Device name cannot be empty.")

    slug_base = re.sub(r"[^a-z0-9]+", "_", clean_name.lower()).strip("_") or "device"
    drive = req.last_drive.strip()

    conn = get_db()
    c = conn.cursor()
    existing_ids = {r["id"] for r in c.execute("SELECT id FROM devices").fetchall()}
    device_id = slug_base
    suffix = 2
    while device_id in existing_ids:
        device_id = f"{slug_base}_{suffix}"
        suffix += 1

    c.execute(
        "INSERT INTO devices (id, name, last_drive) VALUES (?, ?, ?)",
        (device_id, clean_name, drive),
    )
    conn.commit()
    conn.close()
    return {"id": device_id, "name": clean_name, "last_drive": drive}


@app.post("/api/scan")
def scan_device(req: ScanRequest):
    root = Path(req.drive_path.strip())
    if not root.exists():
        raise HTTPException(
            status_code=400,
            detail=f"Drive path '{req.drive_path}' not found. Make sure the player is plugged in.",
        )

    conn = get_db()
    c = conn.cursor()
    c.execute("UPDATE devices SET last_drive = ? WHERE id = ?", (req.drive_path.strip(), req.device_id))

    indexed = 0
    seen_paths = []
    folder_art_cache = {}
    album_thumb_cache = {}
    pending_album_backfill = []

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() != ".rockbox"]
        for fname in filenames:
            if os.path.splitext(fname)[1].lower() not in SUPPORTED_EXTS:
                continue

            full_path = Path(dirpath) / fname
            rel_path = "/" + full_path.relative_to(root).as_posix()

            try:
                easy = mutagen.File(full_path, easy=True)
                raw = mutagen.File(full_path)
                if not easy and not raw:
                    continue

                title = (easy.get("title", [full_path.stem])[0] if easy else full_path.stem) or full_path.stem
                artist = (easy.get("artist", ["Unknown Artist"])[0] if easy else "Unknown Artist") or "Unknown Artist"
                album = (easy.get("album", ["Unknown Album"])[0] if easy else "Unknown Album") or "Unknown Album"
                duration = int(raw.info.length) if raw and raw.info else 0
                thumb = extract_lowres_cover(raw, full_path, artist, album, folder_art_cache)

                album_key = (
                    (full_path.parent.as_posix().lower(), album.strip().lower())
                    if album.strip() and album.strip().lower() != "unknown album"
                    else None
                )
                if album_key:
                    if thumb:
                        album_thumb_cache[album_key] = thumb
                    elif album_key in album_thumb_cache:
                        thumb = album_thumb_cache[album_key]
                    else:
                        pending_album_backfill.append((album_key, rel_path))

                # True UPSERT preserves existing tracks.id so saved playlists & overrides survive re-scans
                c.execute(
                    """
                    INSERT INTO tracks (device_id, rel_path, title, artist, album, duration, cover_thumb)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device_id, rel_path) DO UPDATE SET
                        title = excluded.title,
                        artist = excluded.artist,
                        album = excluded.album,
                        duration = excluded.duration,
                        cover_thumb = excluded.cover_thumb
                    """,
                    (req.device_id, rel_path, title, artist, album, duration, thumb),
                )
                seen_paths.append((rel_path,))
                indexed += 1
            except Exception:
                continue

    # Propagate album cover to earlier tracks in the same album folder that had no embedded cover of their own
    for album_key, rel_path in pending_album_backfill:
        shared_thumb = album_thumb_cache.get(album_key)
        if shared_thumb:
            c.execute(
                "UPDATE tracks SET cover_thumb = ? WHERE device_id = ? AND rel_path = ? AND (cover_thumb IS NULL OR cover_thumb = '')",
                (shared_thumb, req.device_id, rel_path),
            )

    removed = 0
    if req.clear_existing:
        c.execute("CREATE TEMP TABLE IF NOT EXISTS _scanned_paths (rel_path TEXT PRIMARY KEY)")
        c.execute("DELETE FROM _scanned_paths")
        if seen_paths:
            c.executemany("INSERT OR IGNORE INTO _scanned_paths (rel_path) VALUES (?)", seen_paths)
            c.execute(
                """
                DELETE FROM tracks
                WHERE device_id = ?
                  AND rel_path NOT IN (SELECT rel_path FROM _scanned_paths)
                """,
                (req.device_id,),
            )
        else:
            c.execute("DELETE FROM tracks WHERE device_id = ?", (req.device_id,))
        removed = c.rowcount if c.rowcount and c.rowcount > 0 else 0

    # Re-link any saved playlist_tracks entries for this device by (device_id, rel_path)
    # in case a previously missing file was restored on the drive
    c.execute(
        """
        UPDATE playlist_tracks
        SET track_id = (
            SELECT t.id FROM tracks t
            WHERE t.device_id = ? AND t.rel_path = playlist_tracks.rel_path
        )
        WHERE playlist_id IN (SELECT id FROM playlists WHERE device_id = ?)
          AND rel_path IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM tracks t
              WHERE t.device_id = ? AND t.rel_path = playlist_tracks.rel_path
          )
        """,
        (req.device_id, req.device_id, req.device_id),
    )

    conn.commit()
    conn.close()
    return {"status": "ok", "indexed": indexed, "removed": removed, "device_id": req.device_id}


@app.get("/api/tracks")
def get_tracks(device_id: str, q: Optional[str] = ""):
    conn = get_db()
    if q.strip():
        like = f"%{q.strip()}%"
        rows = conn.execute(
            """
            SELECT * FROM tracks
            WHERE device_id = ? AND (title LIKE ? OR artist LIKE ? OR album LIKE ?)
            ORDER BY artist COLLATE NOCASE, album COLLATE NOCASE, rel_path
            """,
            (device_id, like, like, like),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM tracks
            WHERE device_id = ?
            ORDER BY artist COLLATE NOCASE, album COLLATE NOCASE, rel_path
            """,
            (device_id,),
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ============================================================
# PLAYLIST CATALOG & EDITOR ENDPOINTS
# ============================================================

@app.get("/api/playlists")
def list_playlists(device_id: str):
    conn = get_db()
    pls = conn.execute(
        "SELECT * FROM playlists WHERE device_id = ? ORDER BY id DESC",
        (device_id,),
    ).fetchall()

    result = []
    for p in pls:
        tracks = conn.execute(
            """
            SELECT t.*
            FROM playlist_tracks pt
            JOIN tracks t ON t.id = pt.track_id
            WHERE pt.playlist_id = ?
            ORDER BY pt.position ASC
            """,
            (p["id"],),
        ).fetchall()
        track_list = [dict(t) for t in tracks]
        total_sec = sum((t["duration"] or 0) for t in track_list)
        covers = []
        for t in track_list:
            if t["cover_thumb"] and t["cover_thumb"] not in covers:
                covers.append(t["cover_thumb"])
            if len(covers) == 4:
                break

        result.append({
            "id": p["id"],
            "device_id": p["device_id"],
            "name": p["name"],
            "updated_at": p["updated_at"],
            "track_count": len(track_list),
            "total_duration": total_sec,
            "covers": covers,
            "tracks": track_list,
        })

    conn.close()
    return result


@app.post("/api/playlists")
def save_playlist(req: SavePlaylistRequest):
    clean_name = req.name.strip() or "Untitled Mix"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    conn = get_db()
    c = conn.cursor()

    if req.playlist_id:
        c.execute(
            "UPDATE playlists SET name = ?, updated_at = ? WHERE id = ? AND device_id = ?",
            (clean_name, now_str, req.playlist_id, req.device_id),
        )
        pl_id = req.playlist_id
        c.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (pl_id,))
    else:
        c.execute(
            "INSERT INTO playlists (device_id, name, updated_at) VALUES (?, ?, ?)",
            (req.device_id, clean_name, now_str),
        )
        pl_id = c.lastrowid

    rel_path_map = {}
    if req.track_ids:
        unique_ids = list(dict.fromkeys(req.track_ids))
        for start in range(0, len(unique_ids), 500):
            chunk = unique_ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = c.execute(
                f"SELECT id, rel_path FROM tracks WHERE device_id = ? AND id IN ({placeholders})",
                [req.device_id, *chunk],
            ).fetchall()
            for r in rows:
                rel_path_map[r["id"]] = r["rel_path"]

    for idx, tid in enumerate(req.track_ids):
        c.execute(
            "INSERT INTO playlist_tracks (playlist_id, track_id, rel_path, position) VALUES (?, ?, ?, ?)",
            (pl_id, tid, rel_path_map.get(tid), idx),
        )

    conn.commit()
    conn.close()
    return {"status": "ok", "playlist_id": pl_id, "name": clean_name}


@app.delete("/api/playlists/{playlist_id}")
def delete_playlist(playlist_id: int):
    conn = get_db()
    conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
    conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
    conn.commit()
    conn.close()
    return {"status": "ok"}


# ============================================================
# M3U / M3U8 PLAYLIST IMPORTER
# ============================================================

def _pick_best_filename_candidate(candidates, entry):
    if len(candidates) == 1:
        return candidates[0]

    entry_parts = [p.lower() for p in entry["norm_path"].strip("/").split("/") if p]
    best_cand = candidates[0]
    best_rank = (-1, -1)

    ext_query = normalize_meta(entry["extinf"]) if entry["extinf"] else ""

    for cand in candidates:
        cand_parts = [p.lower() for p in cand["rel_path"].strip("/").split("/") if p]
        # Count matching trailing path segments (filename, album folder, artist folder, ...)
        suffix_matches = 0
        for a, b in zip(reversed(entry_parts), reversed(cand_parts)):
            if a == b:
                suffix_matches += 1
            else:
                break

        meta_score = 0
        if ext_query:
            cand_combo = normalize_meta(f"{cand['artist']} {cand['title']}")
            meta_score = fuzz.token_set_ratio(ext_query, cand_combo)

        rank = (suffix_matches, meta_score)
        if rank > best_rank:
            best_rank = rank
            best_cand = cand

    return best_cand


@app.post("/api/import-m3u")
async def import_m3u(device_id: str = Form(...), file: UploadFile = File(...)):
    raw_bytes = await file.read()
    try:
        content = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = raw_bytes.decode("latin-1", errors="replace")

    suggested_name = Path(file.filename or "Imported Playlist").stem.strip() or "Imported Playlist"
    entries = parse_m3u_entries(content)

    conn = get_db()
    db_tracks = [
        dict(r)
        for r in conn.execute("SELECT * FROM tracks WHERE device_id = ?", (device_id,)).fetchall()
    ]
    conn.close()

    # Build lookup indexes for 3-step resolution
    rel_path_lookup = {}
    basename_lookup = {}
    track_map = {}
    title_corpus = {}
    artist_corpus = {}
    combo_corpus = {}
    stem_corpus = {}
    word_index = {}

    for t in db_tracks:
        tid = t["id"]
        track_map[tid] = t
        norm_db_path = normalize_m3u_path(t["rel_path"])
        rel_path_lookup[norm_db_path.lower()] = t

        bname = posixpath.basename(norm_db_path).lower()
        basename_lookup.setdefault(bname, []).append(t)

        n_artist = normalize_meta(t["artist"])
        n_title = normalize_meta(t["title"])
        n_combo = f"{n_artist} {n_title}".strip()
        n_stem = normalize_meta(clean_filename_stem(os.path.splitext(bname)[0]))

        title_corpus[tid] = n_title
        artist_corpus[tid] = n_artist
        combo_corpus[tid] = n_combo
        stem_corpus[tid] = n_stem

        for w in set(f"{n_title} {n_artist} {n_stem}".split()):
            if len(w) >= 2:
                word_index.setdefault(w, set()).add(tid)

    matched_tracks = []
    matched_ids = set()
    review_tracks = []
    missing_entries = []

    for entry_pos, entry in enumerate(entries):
        entry_meta = {
            "raw_path": entry["raw_path"],
            "extinf": entry["extinf"],
            "label": entry["label"],
            "hint_artist": entry["hint_artist"],
            "hint_title": entry["hint_title"],
            "position": entry_pos,
        }

        # Step 1: Exact Relative Path Match (case-insensitive)
        exact_track = rel_path_lookup.get(entry["norm_path"].lower())
        if exact_track:
            if exact_track["id"] not in matched_ids:
                matched_ids.add(exact_track["id"])
                matched_tracks.append({**exact_track, "match_method": "path", "match_score": 100, "position": entry_pos})
            continue

        # Step 2: Filename Suffix Match
        fname_candidates = basename_lookup.get(entry["filename"].lower())
        if fname_candidates:
            picked = _pick_best_filename_candidate(fname_candidates, entry)
            if picked["id"] not in matched_ids:
                matched_ids.add(picked["id"])
                matched_tracks.append({**picked, "match_method": "filename", "match_score": 100, "position": entry_pos})
            continue

        # Step 3: Metadata (#EXTINF) / Cleaned Filename Fuzzy Match
        if not db_tracks:
            missing_entries.append(entry_meta)
            continue

        n_hint_artist = normalize_meta(entry["hint_artist"])
        n_hint_title = normalize_meta(entry["hint_title"])
        n_query = normalize_meta(entry["extinf"] or entry["cleaned_stem"])
        n_stem_query = normalize_meta(entry["cleaned_stem"])

        query_words = set(f"{n_query} {n_stem_query}".split())
        candidate_ids = set()
        for w in query_words:
            if len(w) >= 2 and w in word_index:
                candidate_ids.update(word_index[w])

        if not candidate_ids and len(db_tracks) <= 500:
            candidate_ids = set(track_map.keys())

        best_tid = None
        best_score = 0

        if candidate_ids and (n_query or n_stem_query):
            if n_hint_artist and n_hint_title:
                sub_combo = {tid: combo_corpus[tid] for tid in candidate_ids}
                combo_query = f"{n_hint_artist} {n_hint_title}".strip()
                top_hits = process.extract(
                    combo_query, sub_combo, scorer=fuzz.token_set_ratio, limit=8, score_cutoff=50
                )
                for _, c_set_score, tid in top_hits:
                    t_sort = fuzz.token_sort_ratio(n_hint_title, title_corpus[tid])
                    t_set = fuzz.token_set_ratio(n_hint_title, title_corpus[tid])
                    t_score = (t_sort * 0.55) + (t_set * 0.45)
                    a_score = fuzz.token_set_ratio(n_hint_artist, artist_corpus[tid])
                    blended = round(max((t_score * 0.65) + (a_score * 0.35), (t_score * 0.60) + (c_set_score * 0.40)))
                    if blended > best_score:
                        best_score = blended
                        best_tid = tid
            else:
                q_str = n_query or n_stem_query
                sub_combo = {tid: combo_corpus[tid] for tid in candidate_ids}
                sub_title = {tid: title_corpus[tid] for tid in candidate_ids}
                sub_stem = {tid: stem_corpus[tid] for tid in candidate_ids}

                cand_scores = {}
                for _, sc, tid in process.extract(q_str, sub_combo, scorer=fuzz.token_sort_ratio, limit=5):
                    cand_scores[tid] = max(cand_scores.get(tid, 0), sc)
                for _, sc, tid in process.extract(q_str, sub_title, scorer=fuzz.token_sort_ratio, limit=5):
                    cand_scores[tid] = max(cand_scores.get(tid, 0), sc)
                for _, sc, tid in process.extract(q_str, sub_stem, scorer=fuzz.token_sort_ratio, limit=5):
                    cand_scores[tid] = max(cand_scores.get(tid, 0), sc)

                if cand_scores:
                    best_tid, raw_best = max(cand_scores.items(), key=lambda kv: kv[1])
                    best_score = round(raw_best)

        if best_tid is not None and best_score >= 80:
            if best_tid not in matched_ids:
                matched_ids.add(best_tid)
                matched_tracks.append({
                    **track_map[best_tid],
                    "match_method": "fuzzy",
                    "match_score": best_score,
                    "position": entry_pos,
                })
        elif best_tid is not None and best_score >= 65:
            review_tracks.append({
                "entry": entry_meta,
                "score": best_score,
                "local_track": track_map[best_tid],
            })
        else:
            missing_entries.append(entry_meta)

    return {
        "suggested_name": suggested_name,
        "matched_tracks": matched_tracks,
        "review_tracks": review_tracks,
        "missing_entries": missing_entries,
    }


# ============================================================
# SPOTIFY CSV MATCHER & M3U8 EXPORT
# ============================================================

@app.post("/api/spotify-decision")
def save_spotify_decision(req: MatchDecision):
    sp_key = f"{normalize_meta(req.sp_artist)}||{normalize_meta(req.sp_title)}"
    conn = get_db()
    conn.execute(
        """
        INSERT OR REPLACE INTO match_overrides (device_id, sp_key, track_id, status)
        VALUES (?, ?, ?, ?)
        """,
        (req.device_id, sp_key, req.track_id, req.status),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.post("/api/spotify-match")
async def match_spotify_csv(device_id: str = Form(...), file: UploadFile = File(...)):
    raw_bytes = await file.read()
    content = raw_bytes.decode("utf-8-sig", errors="replace")
    rows = list(csv.DictReader(io.StringIO(content)))
    suggested_name = Path(file.filename or "Spotify Playlist").stem.strip() or "Spotify Playlist"

    conn = get_db()
    db_tracks = [dict(r) for r in conn.execute("SELECT * FROM tracks WHERE device_id = ?", (device_id,)).fetchall()]
    overrides = {
        r["sp_key"]: dict(r)
        for r in conn.execute("SELECT * FROM match_overrides WHERE device_id = ?", (device_id,)).fetchall()
    }
    conn.close()

    track_map = {t["id"]: t for t in db_tracks}
    exact_lookup = {}
    title_corpus = {}
    combo_corpus = {}
    word_index = {}

    for t in db_tracks:
        tid = t["id"]
        n_artist = normalize_meta(t["artist"])
        n_title = normalize_meta(t["title"])
        combo = f"{n_artist} {n_title}".strip()

        exact_lookup[(n_artist, n_title)] = t
        title_corpus[tid] = n_title
        combo_corpus[tid] = combo

        for w in set((n_title + " " + n_artist).split()):
            if len(w) >= 2:
                word_index.setdefault(w, set()).add(tid)

    matched, possible, missing = [], [], []
    row_pos = 0

    for row in rows:
        sp_title = row.get("Track Name") or row.get("track_name") or row.get("Title") or ""
        sp_artist = row.get("Artist Name(s)") or row.get("Artist Name") or row.get("artist_name") or row.get("Artist") or ""
        sp_album = row.get("Album Name") or row.get("album_name") or row.get("Album") or ""

        if not sp_title.strip():
            continue

        pos = row_pos
        row_pos += 1

        n_sp_title = normalize_meta(sp_title)
        sp_artists = [normalize_meta(a) for a in re.split(r"[,;&]", sp_artist) if normalize_meta(a)]
        primary_sp_artist = sp_artists[0] if sp_artists else ""
        sp_key = f"{normalize_meta(sp_artist)}||{n_sp_title}"

        override = overrides.get(sp_key)
        if override:
            if override["status"] == "approved" and override["track_id"] in track_map:
                matched.append({
                    "spotify": {"title": sp_title, "artist": sp_artist, "album": sp_album},
                    "score": 100,
                    "local_track": track_map[override["track_id"]],
                    "position": pos,
                })
                continue
            elif override["status"] == "rejected":
                missing.append({"title": sp_title, "artist": sp_artist, "album": sp_album, "position": pos})
                continue

        exact_hit = None
        for a in sp_artists:
            if (a, n_sp_title) in exact_lookup:
                exact_hit = exact_lookup[(a, n_sp_title)]
                break

        if exact_hit:
            matched.append({
                "spotify": {"title": sp_title, "artist": sp_artist, "album": sp_album},
                "score": 100,
                "local_track": exact_hit,
                "position": pos,
            })
            continue

        candidate_ids = set()
        for w in set((n_sp_title + " " + primary_sp_artist).split()):
            if len(w) >= 2 and w in word_index:
                candidate_ids.update(word_index[w])

        if not candidate_ids:
            missing.append({"title": sp_title, "artist": sp_artist, "album": sp_album, "position": pos})
            continue

        sub_combo = {tid: combo_corpus[tid] for tid in candidate_ids}
        sp_combo = f"{primary_sp_artist} {n_sp_title}".strip()
        best = process.extractOne(sp_combo, sub_combo, scorer=fuzz.token_set_ratio, score_cutoff=68)

        if best:
            best_score = round(best[1])
            best_track = track_map[best[2]]
            t_check = fuzz.token_set_ratio(n_sp_title, title_corpus[best[2]])
            final_score = round((t_check * 0.65) + (best_score * 0.35))

            if final_score >= 86:
                matched.append({
                    "spotify": {"title": sp_title, "artist": sp_artist, "album": sp_album},
                    "score": final_score,
                    "local_track": best_track,
                    "position": pos,
                })
            elif final_score >= 68:
                possible.append({
                    "spotify": {"title": sp_title, "artist": sp_artist, "album": sp_album},
                    "score": final_score,
                    "local_track": best_track,
                    "position": pos,
                })
            else:
                missing.append({"title": sp_title, "artist": sp_artist, "album": sp_album, "position": pos})
        else:
            missing.append({"title": sp_title, "artist": sp_artist, "album": sp_album, "position": pos})

    return {"suggested_name": suggested_name, "matched": matched, "possible": possible, "missing": missing}


@app.post("/api/export-m3u8")
def export_m3u8(req: ExportRequest):
    by_id = {}
    if req.track_ids:
        conn = get_db()
        unique_ids = list(dict.fromkeys(req.track_ids))
        for start in range(0, len(unique_ids), 500):
            chunk = unique_ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT id, rel_path, title, artist, duration FROM tracks WHERE device_id = ? AND id IN ({placeholders})",
                [req.device_id, *chunk],
            ).fetchall()
            for r in rows:
                by_id[r["id"]] = r
        conn.close()

    lines = ["#EXTM3U"]
    for tid in req.track_ids:
        t = by_id.get(tid)
        if not t:
            continue
        lines.append(f"#EXTINF:{t['duration']},{t['artist']} - {t['title']}")
        lines.append(t["rel_path"])

    safe_name = "".join(c for c in req.playlist_name if c.isalnum() or c in (" ", "-", "_")).strip() or "playlist"
    return PlainTextResponse(
        content="\n".join(lines) + "\n",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.m3u8"'},
    )


app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
def root():
    return FileResponse("static/index.html")
