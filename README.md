# sosa-pod

A local-first Python web application for indexing Rockbox music libraries across multiple DAPs and matching imported playlists offline.

Built to manage separate libraries for a flash-modded **5th Gen iPod Video** and an **Innioasis Y1** without relying on cloud sync or bloated desktop media managers.

---

## Features

- **Multi-Device Library Indexing:** Scans and maintains separate local library indexes per Rockbox device (e.g., iPod Video, Innioasis Y1), reading audio metadata (`FLAC`, `MP3`, `M4A`, `OGG`, `OPUS`) and caching low-resolution album covers for fast local browsing.
- **Offline Playlist Matching:** Cross-checks imported Spotify exports and `.m3u` / `.m3u8` playlists against your local device library using fuzzy title/artist matching to flag missing tracks and generate device-ready `.m3u8` playlists.
- **Local Web UI:** Lightweight browser interface served locally via FastAPI/Uvicorn—no Electron wrapper or external database required.

---

## Stack

- **Backend:** Python 3, FastAPI / Uvicorn, SQLite
- **Audio & Image Processing:** Mutagen, Pillow
- **Frontend:** Vanilla HTML/CSS/JS
