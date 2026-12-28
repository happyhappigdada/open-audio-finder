"""Standards-compliant #EXTM3U / .m3u8 playlist codec & WebDAV publisher."""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import quote, urlparse

import httpx

from . import USER_AGENT
from .intelligence import canonical_audio_url, sanitize_filename, slugify
from .models import Track


def sanitize_any_filename(raw: str, fallback: str = "file.txt") -> str:
    base = str(raw or "").strip().split("/")[-1].split("\\")[-1]
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", base)
    cleaned = re.sub(r"\s+", "-", cleaned).lstrip(".")
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")[:120]
    return cleaned or fallback


def is_loopback_url(url: str) -> bool:
    host = (urlparse(str(url or "")).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def format_m3u8(
    *,
    name: str,
    tracks: Iterable[Track],
    description: str = "",
    profile: str = "standard",
    playlist_header: str = "",
    playlist_meta_prefix: str = "#EXT-PLAYLIST-META:",
    track_meta_prefix: str = "#EXT-AUDIO-META:",
    updated_at: str | None = None,
) -> str:
    lines = ["#EXTM3U"]
    clean_name = re.sub(r"\r?\n", " ", str(name or "Open Audio Playlist")).strip()
    ts = updated_at or datetime.now(timezone.utc).isoformat()

    if profile == "extended":
        if playlist_header:
            lines.append(playlist_header.strip())
        meta = {"id": f"pl_{slugify(clean_name)}", "name": clean_name, "updatedAt": ts}
        if description:
            meta["description"] = description.strip()
        lines.append(f"{playlist_meta_prefix}{json.dumps(meta, ensure_ascii=False)}")
    else:
        lines.append(f"#PLAYLIST:{clean_name}")

    seen: set[str] = set()
    for t in tracks:
        url = (t.audio_url or "").strip()
        if not url:
            continue
        key = canonical_audio_url(url)
        if key in seen:
            continue
        seen.add(key)

        dur_sec = round(t.duration_ms / 1000) if (t.duration_ms and t.duration_ms > 0) else -1
        artist = re.sub(r"\r?\n", " ", t.artist or "").strip()
        title = re.sub(r"\r?\n", " ", t.title or "Untitled").strip()
        display = f"{artist} - {title}" if artist else title
        lines.append(f"#EXTINF:{dur_sec},{display}")

        if profile == "extended":
            tmeta = {
                "id": t.id or f"trk_{len(seen)}",
                "title": title,
                "artist": artist,
            }
            if t.album:
                tmeta["album"] = t.album
            if t.genre:
                tmeta["genre"] = t.genre
            if t.duration_ms:
                tmeta["durationMs"] = t.duration_ms
            if t.file_size_bytes:
                tmeta["fileSizeBytes"] = t.file_size_bytes
            if t.cover_url:
                tmeta["coverUrl"] = t.cover_url
            if t.source_name:
                tmeta["sourceName"] = t.source_name
            if t.source_page_url:
                tmeta["sourcePageUrl"] = t.source_page_url
            lines.append(f"{track_meta_prefix}{json.dumps(tmeta, ensure_ascii=False)}")

        lines.append(url)

    return "\n".join(lines) + "\n"


def parse_m3u8(raw_text: str) -> tuple[str, list[Track]]:
    name = ""
    tracks: list[Track] = []
    pending_dur_ms: int | None = None
    pending_artist = ""
    pending_title = ""
    pending_meta: dict | None = None

    for raw_line in str(raw_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#PLAYLIST:"):
            name = line[len("#PLAYLIST:") :].strip()
            continue
        if line.startswith("#EXTINF:"):
            body = line[len("#EXTINF:") :]
            if "," in body:
                sec_raw, label = body.split(",", 1)
                try:
                    sec = int(sec_raw.strip())
                    pending_dur_ms = sec * 1000 if sec > 0 else None
                except ValueError:
                    pending_dur_ms = None
                m = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", label.strip())
                if m:
                    pending_artist, pending_title = m.group(1).strip(), m.group(2).strip()
                else:
                    pending_artist, pending_title = "", label.strip()
            continue
        if line.startswith("#") and ":{" in line:
            idx = line.index(":{")
            try:
                parsed = json.loads(line[idx + 1 :])
                if isinstance(parsed, dict):
                    if parsed.get("name") and not parsed.get("title") and not name:
                        name = str(parsed["name"])
                    else:
                        pending_meta = parsed
            except Exception:
                pass
            continue
        if line.startswith("#"):
            continue

        meta = pending_meta or {}
        tracks.append(
            Track(
                id=str(meta.get("id") or f"trk_{len(tracks) + 1}"),
                title=str(meta.get("title") or pending_title or Path(line).name),
                artist=str(meta.get("artist") or pending_artist or ""),
                album=str(meta.get("album") or ""),
                genre=str(meta.get("genre") or ""),
                duration_ms=meta.get("durationMs") if meta.get("durationMs") is not None else pending_dur_ms,
                file_size_bytes=meta.get("fileSizeBytes"),
                cover_url=meta.get("coverUrl"),
                source_name=str(meta.get("sourceName") or ""),
                source_page_url=meta.get("sourcePageUrl"),
                audio_url=line,
            )
        )
        pending_dur_ms = None
        pending_artist = ""
        pending_title = ""
        pending_meta = None

    return name or "Playlist", tracks


async def upload_webdav(
    *,
    base_url: str,
    remote_folder: str,
    remote_filename: str,
    content: str,
    user: str = "",
    password: str = "",
    bearer_token: str = "",
    content_type: str = "audio/x-mpegurl; charset=utf-8",
    preserve_extension: bool = False,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str | int]:
    base = base_url.rstrip("/")
    clean_file = (
        sanitize_any_filename(remote_filename, fallback="file.txt")
        if preserve_extension
        else sanitize_filename(remote_filename)
    )
    segs = [s for s in remote_folder.strip("/").split("/") if s]
    headers: dict[str, str] = {"User-Agent": USER_AGENT}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    elif user or password:
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"

    owns = client is None
    active = client or httpx.AsyncClient(
        follow_redirects=True,
        trust_env=not is_loopback_url(base),
    )
    try:
        # Recursive MKCOL for nested folders
        acc = ""
        for seg in segs:
            acc = f"{acc}/{quote(seg, safe='')}"
            try:
                await active.request("MKCOL", f"{base}{acc}/", headers=headers, timeout=10.0)
            except Exception:
                pass
        remote_path = f"{acc}/{quote(clean_file, safe='')}"
        resp = await active.put(
            f"{base}{remote_path}",
            content=content.encode("utf-8"),
            headers={**headers, "Content-Type": content_type},
            timeout=15.0,
        )
        resp.raise_for_status()
        return {"ok": True, "status": resp.status_code, "remotePath": f"/{'/'.join([*segs, clean_file])}"}
    finally:
        if owns:
            await active.aclose()
