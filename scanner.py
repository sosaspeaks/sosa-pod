import os
import hashlib
import sqlite3
from io import BytesIO
from pathlib import Path
from PIL import Image
import mutagen

DB_PATH = "ipod_index.db"
THUMBS_DIR = Path("static/thumbs")
THUMBS_DIR.mkdir(parents=True, exist_ok=True)

SUPPORTED_EXTS = {".mp3", ".m4a", ".flac", ".ogg", ".wav", ".aac"}

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rel_path TEXT UNIQUE,
            title TEXT,
            artist TEXT,
            album TEXT,
            duration INTEGER,
            cover_thumb TEXT
        )
    """)
    conn.commit()
    return conn

def extract_and_save_thumb(audio, artist, album):
    """Extracts embedded art and resizes to 120x120 low-res JPEG."""
    album_key = hashlib.md5(f"{artist}_{album}".lower().encode()).hexdigest()[:12]
    thumb_filename = f"{album_key}.jpg"
    thumb_path = THUMBS_DIR / thumb_filename

    if thumb_path.exists():
        return f"thumbs/{thumb_filename}"

    img_data = None
    # Handle MP3 (ID3 APIC)
    if hasattr(audio, "tags") and audio.tags:
        for tag in audio.tags.values():
            if hasattr(tag, "data") and getattr(tag, "type", 3) == 3:
                img_data = tag.data
                break
        # Handle MP4/M4A (covr)
        if not img_data and "covr" in audio.tags:
            img_data = bytes(audio.tags["covr"][0])
    # Handle FLAC
    if not img_data and hasattr(audio, "pictures") and audio.pictures:
        img_data = audio.pictures[0].data

    if img_data:
        try:
            img = Image.open(BytesIO(img_data)).convert("RGB")
            img.thumbnail((120, 120), Image.Resampling.LANCZOS)
            img.save(thumb_path, "JPEG", quality=70, optimize=True)
            return f"thumbs/{thumb_filename}"
        except Exception:
            pass

    return "placeholder.png"

def scan_ipod(ipod_root: str):
    root_path = Path(ipod_root)
    if not root_path.exists():
        raise FileNotFoundError(f"Drive path '{ipod_root}' not found.")

    conn = init_db()
    c = conn.cursor()
    indexed_count = 0

    for dirpath, _, filenames in os.walk(root_path):
        for fname in filenames:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in SUPPORTED_EXTS:
                continue

            full_path = Path(dirpath) / fname
            rel_path = "/" + full_path.relative_to(root_path).as_posix()

            try:
                audio = mutagen.File(full_path, easy=True)
                raw_audio = mutagen.File(full_path)
                if not audio:
                    continue

                title = audio.get("title", [full_path.stem])[0]
                artist = audio.get("artist", ["Unknown Artist"])[0]
                album = audio.get("album", ["Unknown Album"])[0]
                duration = int(raw_audio.info.length) if raw_audio and raw_audio.info else 0

                thumb = extract_and_save_thumb(raw_audio, artist, album)

                c.execute("""
                    INSERT OR REPLACE INTO tracks (rel_path, title, artist, album, duration, cover_thumb)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (rel_path, title, artist, album, duration, thumb))
                indexed_count += 1
            except Exception as e:
                print(f"Skipped {fname}: {e}")

    conn.commit()
    conn.close()
    return indexed_count

if __name__ == "__main__":
    drive = input("Enter iPod drive path (e.g., E:/ or /Volumes/IPOD): ").strip()
    total = scan_ipod(drive)
    print(f"Done! Indexed {total} tracks into {DB_PATH}.")