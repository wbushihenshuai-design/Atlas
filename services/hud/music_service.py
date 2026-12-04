"""Browser-streamed Music Service for Atlas HUD.

Searches playable tracks (local ~/Music library first, then public NetEase outer
audio streams verified against VIP/404 redirects) and proxies audio bytes through
same-origin `/api/atlas/music/stream/{track_id}` so the owner's HUD web browser
plays real music out of their own speakers/headphones with zero CORS or mixed-content issues.
"""
from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
import threading
import urllib.parse
import urllib.request
from typing import Any

_TRACK_LOCK = threading.Lock()
_LOCAL_TRACK_MAP: dict[str, Path] = {}

_STYLE_DEFAULT_QUERIES: dict[str, str] = {
    "音乐": "轻音乐 钢琴 纯音乐",
    "放音乐": "轻音乐 钢琴 纯音乐",
    "放首歌": "华语经典 流行",
    "随便来首歌": "轻音乐 钢琴",
    "轻音乐": "轻音乐 钢琴 纯音乐",
    "纯音乐": "纯音乐 钢琴 治愈",
    "古典": "古典 钢琴 肖邦 巴赫",
    "爵士": "Jazz Piano Cafe",
    "助眠": "助眠 雨声 钢琴 纯音乐",
}


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _normalize_query(raw: str) -> str:
    q = (raw or "").strip()
    if not q:
        return "轻音乐 钢琴 纯音乐"
    return _STYLE_DEFAULT_QUERIES.get(q, q)


def _search_local_music(query: str, limit: int = 5) -> list[dict[str, Any]]:
    music_dir = Path(os.environ.get("ATLAS_MUSIC_DIR") or (Path.home() / "Music"))
    if not music_dir.is_dir():
        return []
    exts = {".mp3", ".m4a", ".wav", ".ogg", ".flac"}
    needle = (query or "").strip().lower()
    matches: list[Path] = []
    try:
        for fp in sorted(music_dir.rglob("*")):
            if fp.is_file() and fp.suffix.lower() in exts:
                if not needle or needle in fp.stem.lower() or needle in ("音乐", "放音乐", "放首歌", "轻音乐"):
                    matches.append(fp)
                if len(matches) >= limit:
                    break
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    with _TRACK_LOCK:
        for fp in matches:
            tid = f"local_{abs(hash(str(fp))) % 10_000_000_000}"
            _LOCAL_TRACK_MAP[tid] = fp
            out.append({
                "id": tid,
                "title": fp.stem,
                "artist": "本机音乐库",
                "stream_url": f"/api/atlas/music/stream/{tid}",
                "source": "local",
            })
    return out


def _probe_netease_playable(song_id: int, timeout: float = 4.5) -> bool:
    url = f"https://music.163.com/song/media/outer/url?id={int(song_id)}.mp3"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Referer": "https://music.163.com/",
            "Range": "bytes=0-1023",
        },
    )
    try:
        with _no_proxy_opener().open(req, timeout=timeout) as resp:
            final_url = resp.geturl() or ""
            ct = (resp.headers.get("Content-Type") or "").lower()
            sample = resp.read(512)
            return ("404" not in final_url) and ("audio" in ct or sample[:3] == b"ID3" or (len(sample) > 2 and sample[0] == 0xFF))
    except Exception:
        return False


def search_playable_tracks(query: str, max_tracks: int = 4) -> list[dict[str, Any]]:
    """Return verified playable tracks with same-origin HUD stream URLs."""
    tracks = _search_local_music(query, limit=max_tracks)
    if len(tracks) >= max_tracks:
        return tracks[:max_tracks]

    eff_q = _normalize_query(query)
    api_url = f"https://music.163.com/api/search/get/web?s={urllib.parse.quote(eff_q)}&type=1&limit=14"
    req = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Referer": "https://music.163.com/",
        },
    )
    try:
        with _no_proxy_opener().open(req, timeout=6.0) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        songs = (payload.get("result") or {}).get("songs") or []
    except Exception:
        songs = []

    for song in songs:
        if len(tracks) >= max_tracks:
            break
        sid = song.get("id")
        if not isinstance(sid, int):
            continue
        if not _probe_netease_playable(sid):
            continue
        artists = "/".join(a.get("name", "") for a in (song.get("artists") or []) if a.get("name")) or "精选曲目"
        title = str(song.get("name") or f"Track {sid}").strip()
        tracks.append({
            "id": f"ne_{sid}",
            "title": title,
            "artist": artists,
            "stream_url": f"/api/atlas/music/stream/ne_{sid}",
            "source": "cloud",
        })
    return tracks


def resolve_local_track(track_id: str) -> tuple[Path, str] | None:
    with _TRACK_LOCK:
        fp = _LOCAL_TRACK_MAP.get(track_id)
    if fp and fp.is_file():
        mime = mimetypes.guess_type(fp.name)[0] or "audio/mpeg"
        return fp, mime
    return None


def open_remote_stream(track_id: str, range_header: str | None = None):
    """Open upstream audio response for streaming through FastAPI StreamingResponse."""
    if not track_id.startswith("ne_"):
        raise ValueError("未知曲目 ID")
    sid = int(track_id[3:])
    url = f"https://music.163.com/song/media/outer/url?id={sid}.mp3"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Referer": "https://music.163.com/",
    }
    if range_header:
        headers["Range"] = range_header
    req = urllib.request.Request(url, headers=headers)
    return _no_proxy_opener().open(req, timeout=20.0)
