"""Cloud WebDAV & local directory async inbox/outbox mailbox runner for open-audio-finder.

Implements the open `/MZBox/inbox/` -> `/MZBox/playlists/` + `/MZBox/outbox/` task protocol
(`mzbox.agent.task.v1` and vendor-neutral `open.playlist.task.v1`) so open-audio-finder can
serve as a drop-in, zero-LLM-token external helper CLI for MZBox or any compatible player.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

import httpx

from . import USER_AGENT
from .crawler import DynamicAudioSniffer
from .engine import discover_and_verify
from .intelligence import rank_and_deduplicate_tracks, sanitize_filename, slugify
from .models import Track
from .playlist import format_m3u8, is_loopback_url, sanitize_any_filename, upload_webdav
from .stealth import StealthFetcherBridge

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "open-audio-finder" / "config.json"
LEGACY_CONFIG_PATH = Path.home() / ".config" / "open-audio-playlist-skill" / "config.json"

_HREF_RE = re.compile(r"<(?:[A-Za-z0-9_-]+:)?href>([\s\S]*?)</(?:[A-Za-z0-9_-]+:)?href>", re.I)
_VALID_INTENTS = frozenset({"song", "artist", "album", "genre", "lyrics", "radio"})


def normalize_remote_folder(folder: str) -> str:
    parts = [
        p.strip()
        for p in str(folder or "").replace("\\", "/").split("/")
        if p.strip() and p.strip() not in (".", "..")
    ]
    return "/".join(parts)


def derive_webdav_shared_root(remote_folder: str = "") -> str:
    """Derive shared root from a playlists folder (e.g. `baidu/MZBox/playlists` -> `baidu/MZBox`)."""
    clean = normalize_remote_folder(remote_folder)
    if not clean:
        return ""
    if clean.lower() == "playlists":
        return ""
    if clean.lower().endswith("/playlists"):
        return clean[: -len("/playlists")]
    return clean


def _build_webdav_url(base_url: str, remote_folder: str = "", remote_filename: str = "") -> str:
    clean_base = str(base_url or "").strip().rstrip("/")
    folder = normalize_remote_folder(remote_folder)
    segs = [quote(s, safe="") for s in folder.split("/")] if folder else []
    if remote_filename:
        segs.append(quote(sanitize_any_filename(remote_filename, fallback=remote_filename), safe=""))
    return f"{clean_base}/{'/'.join(segs)}" if segs else f"{clean_base}/"


def _build_webdav_headers(*, user: str = "", password: str = "", bearer_token: str = "") -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": USER_AGENT}
    if bearer_token and str(bearer_token).strip():
        headers["Authorization"] = f"Bearer {str(bearer_token).strip()}"
    elif user or password:
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    return headers


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load config from `~/.config/open-audio-finder/config.json`, falling back to legacy skill config."""
    candidates = [config_path] if config_path is not None else [DEFAULT_CONFIG_PATH, LEGACY_CONFIG_PATH]
    for path in candidates:
        if path and path.exists():
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    return {}


def redact_config(cfg: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(cfg))
    for section in ("cloud", "search"):
        sub = out.get(section)
        if isinstance(sub, dict):
            for key in list(sub.keys()):
                if any(s in key.lower() for s in ("pass", "token", "secret", "key", "cookie")) and sub[key]:
                    sub[key] = "***configured***"
    return out


def save_config(
    *,
    cloud: dict[str, Any] | None = None,
    search: dict[str, Any] | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    existing = load_config(config_path) if config_path.exists() else load_config()
    merged: dict[str, Any] = {
        **existing,
        "version": 1,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }
    if cloud:
        merged["cloud"] = {**(existing.get("cloud") or {}), **{k: v for k, v in cloud.items() if v is not None}}
    if search:
        merged["search"] = {**(existing.get("search") or {}), **{k: v for k, v in search.items() if v is not None}}

    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = config_path.with_name(f"{config_path.name}.tmp.{os.getpid()}.{int(time.time() * 1000)}")
    tmp_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    tmp_path.replace(config_path)
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        pass
    return merged


def resolve_webdav_mailbox_config(
    *,
    config_path: Path | None = None,
    explicit: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve effective WebDAV credentials and derive `<sharedRoot>/{inbox,outbox,playlists}`."""
    exp = explicit or {}
    saved = load_config(config_path)
    cloud = saved.get("cloud") if isinstance(saved.get("cloud"), dict) else {}

    base_url = (
        exp.get("base_url")
        or os.environ.get("OAF_WEBDAV_URL")
        or os.environ.get("WEBDAV_URL")
        or cloud.get("baseUrl")
        or ""
    ).strip()
    remote_folder = (
        exp.get("remote_folder")
        or os.environ.get("OAF_WEBDAV_FOLDER")
        or os.environ.get("WEBDAV_FOLDER")
        or cloud.get("remoteFolder")
        or "playlists"
    ).strip()
    user = (
        exp.get("user")
        or os.environ.get("OAF_WEBDAV_USER")
        or os.environ.get("WEBDAV_USER")
        or cloud.get("user")
        or ""
    ).strip()
    password = (
        exp.get("password")
        or os.environ.get("OAF_WEBDAV_PASS")
        or os.environ.get("WEBDAV_PASS")
        or cloud.get("pass")
        or cloud.get("password")
        or ""
    )
    bearer_token = (
        exp.get("bearer_token")
        or os.environ.get("OAF_WEBDAV_TOKEN")
        or cloud.get("bearerToken")
        or ""
    ).strip()

    if not base_url:
        raise ValueError(
            "WebDAV base URL is required for cloud inbox/outbox operations "
            "(run `open-audio-finder configure --url <webdav-url> --folder <folder> --user <u> --pass <p>`)"
        )

    shared_root = derive_webdav_shared_root(remote_folder)

    def _join(sub: str) -> str:
        return f"{shared_root}/{sub}" if shared_root else sub

    return {
        "base_url": base_url.rstrip("/"),
        "user": user,
        "password": password,
        "bearer_token": bearer_token,
        "shared_root": shared_root,
        "inbox_folder": _join("inbox"),
        "outbox_folder": _join("outbox"),
        "playlists_folder": _join("playlists"),
        "search": saved.get("search") if isinstance(saved.get("search"), dict) else {},
    }


async def list_webdav_folder(
    *,
    base_url: str,
    remote_folder: str = "",
    user: str = "",
    password: str = "",
    bearer_token: str = "",
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    folder_url = _build_webdav_url(base_url, remote_folder).rstrip("/") + "/"
    headers = {**_build_webdav_headers(user=user, password=password, bearer_token=bearer_token), "Depth": "1"}

    owns = client is None
    active = client or httpx.AsyncClient(follow_redirects=True, trust_env=not is_loopback_url(base_url))
    try:
        resp = await active.request("PROPFIND", folder_url, headers=headers, timeout=12.0)
        if resp.status_code == 404:
            return []
        if resp.status_code not in (200, 207):
            raise RuntimeError(f"WebDAV PROPFIND failed with HTTP {resp.status_code} ({folder_url})")
        xml = resp.text
        folder_path_norm = urlparse(folder_url).path.rstrip("/")
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for m in _HREF_RE.finditer(xml):
            raw_href = m.group(1).strip()
            if raw_href.startswith(("http://", "https://")):
                raw_href = urlparse(raw_href).path
            try:
                raw_href = unquote(raw_href)
            except Exception:
                pass
            norm = raw_href.rstrip("/")
            if not norm or norm == folder_path_norm:
                continue
            name = norm.split("/")[-1]
            if not name or name in seen:
                continue
            seen.add(name)
            entries.append({"name": name, "href": raw_href, "isFolder": raw_href.endswith("/")})
        return entries
    finally:
        if owns:
            await active.aclose()


async def read_webdav_text(
    *,
    base_url: str,
    remote_folder: str = "",
    remote_filename: str,
    user: str = "",
    password: str = "",
    bearer_token: str = "",
    client: httpx.AsyncClient | None = None,
) -> str | None:
    target_url = _build_webdav_url(base_url, remote_folder, remote_filename)
    headers = _build_webdav_headers(user=user, password=password, bearer_token=bearer_token)

    owns = client is None
    active = client or httpx.AsyncClient(follow_redirects=True, trust_env=not is_loopback_url(base_url))
    try:
        resp = await active.get(target_url, headers=headers, timeout=15.0)
        if resp.status_code == 404:
            return None
        if not (200 <= resp.status_code < 300):
            raise RuntimeError(f"WebDAV GET failed with HTTP {resp.status_code} ({target_url})")
        return resp.text
    finally:
        if owns:
            await active.aclose()


def extract_structured_queries_from_task(req: dict[str, Any]) -> list[str]:
    """Extract structured search queries from a task's `songs[]`, `query`, or `《...》` prompt."""
    raw_songs = req.get("songs")
    if isinstance(raw_songs, list):
        explicit_songs = [str(s or "").strip() for s in raw_songs if str(s or "").strip()]
        if explicit_songs:
            return explicit_songs[:15]

    explicit_query = str(req.get("query") or "").strip()
    if explicit_query:
        return [explicit_query]

    prompt = str(req.get("prompt") or "").strip()
    if not prompt:
        return []

    artist_match = (
        re.search(r"[「『]([^「」『』]{2,20})[」』]", prompt)
        or re.search(
            r"(?:歌手|组合|乐队|艺人)\s*[:：]?\s*([\u4e00-\u9fffA-Za-z0-9\s]{2,20}?)(?=[（(的，,。\n]|$)",
            prompt,
        )
        or re.search(
            r"(?:整理|生成|搜索|查找|找)\s*(?:华语|港台|欧美|日本|韩国)?(?:歌手|组合|乐队|艺人)?\s*"
            r"([\u4e00-\u9fff]{2,8})(?=[（(的\s，,。]|$)",
            prompt,
        )
    )
    artist_hint = artist_match.group(1).strip() if artist_match else ""

    bracket_titles: list[str] = []
    for m in re.finditer(r"《([^《》]{1,40})》", prompt):
        t = m.group(1).strip()
        if t and t not in bracket_titles:
            bracket_titles.append(t)

    if len(bracket_titles) >= 2:
        return [f"{artist_hint} {t}" if artist_hint else t for t in bracket_titles[:10]]
    if artist_hint and len(bracket_titles) == 1:
        return [f"{artist_hint} {bracket_titles[0]}"]
    if artist_hint:
        return [artist_hint]
    first_line = prompt.splitlines()[0].strip()
    return [first_line[:80]] if first_line else []


async def _discover_tracks_for_task(
    req: dict[str, Any],
    *,
    queries: list[str],
    use_seed: bool = True,
    seed_only: bool = False,
    trust_seed: bool = False,
    enable_web_crawl: bool = True,
    enable_dynamic_sniff: bool = True,
    stealth: StealthFetcherBridge | None = None,
) -> tuple[list[Track], dict[str, int]]:
    raw_limit = req.get("limit", 12)
    try:
        limit = max(1, min(50, int(raw_limit)))
    except (TypeError, ValueError):
        limit = 12

    req_intent = str(req.get("intent") or "").strip().lower()
    if req_intent in _VALID_INTENTS:
        intent = req_intent
    else:
        intent = "song" if len(queries) > 1 else "auto"

    eff_use_seed = use_seed and (req.get("useSeed") is not False)
    sniffer = DynamicAudioSniffer() if (enable_dynamic_sniff and not seed_only) else None
    stats = {"seedHits": 0, "probedCount": 0, "stealthPagesFetched": 0, "dynamicPagesSniffed": 0}

    try:
        if len(queries) == 1:
            res = await discover_and_verify(
                queries[0],
                intent=intent,
                limit=limit,
                probe=not trust_seed,
                use_seed=eff_use_seed,
                seed_only=seed_only,
                trust_seed=trust_seed,
                enable_web_crawl=enable_web_crawl,
                enable_dynamic_sniff=enable_dynamic_sniff,
                sniffer=sniffer,
                stealth=stealth,
            )
            stats["seedHits"] = res.seed_hits
            stats["probedCount"] = res.probed_count
            stats["stealthPagesFetched"] = res.stealth_pages_fetched
            stats["dynamicPagesSniffed"] = res.dynamic_pages_sniffed
            return res.tracks, stats

        per_song_limit = max(1, (limit + len(queries) - 1) // len(queries))
        sem = asyncio.Semaphore(2)
        collected: list[Track] = []

        async def _one(q: str) -> None:
            async with sem:
                res = await discover_and_verify(
                    q,
                    intent="song",
                    limit=per_song_limit,
                    probe=not trust_seed,
                    use_seed=eff_use_seed,
                    seed_only=seed_only,
                    trust_seed=trust_seed,
                    enable_web_crawl=enable_web_crawl,
                    enable_dynamic_sniff=enable_dynamic_sniff,
                    sniffer=sniffer,
                    stealth=stealth,
                )
                collected.extend(res.tracks)
                stats["seedHits"] += res.seed_hits
                stats["probedCount"] += res.probed_count
                stats["stealthPagesFetched"] += res.stealth_pages_fetched
                stats["dynamicPagesSniffed"] += res.dynamic_pages_sniffed

        await asyncio.gather(*(_one(q) for q in queries[:12]))
        ranked = rank_and_deduplicate_tracks(
            collected,
            " ".join(queries),
            limit=limit,
            require_relevance=False,
        )
        return ranked, stats
    finally:
        if sniffer is not None:
            await sniffer.close()


def _format_task_playlist(req: dict[str, Any], queries: list[str], tracks: list[Track]) -> tuple[str, str, bool]:
    output_cfg = req.get("output") if isinstance(req.get("output"), dict) else {}
    protocol = str(req.get("protocol") or "mzbox.agent.task.v1")
    suggested = str(output_cfg.get("suggestedFilename") or f"{slugify(queries[0])}.mzlist.m3u8")
    safe_filename = sanitize_filename(suggested)
    is_mzbox = protocol == "mzbox.agent.task.v1" or safe_filename.endswith(".mzlist.m3u8")

    playlist_name = str(req.get("name") or queries[0] or req.get("prompt") or "Open Audio Playlist").strip()[:48]
    m3u = format_m3u8(
        name=playlist_name,
        description=str(req.get("prompt") or ""),
        tracks=tracks,
        profile="extended" if (is_mzbox or output_cfg.get("profile") == "extended") else "standard",
        playlist_header="#MZBOX-PLAYLIST:1" if is_mzbox else str(output_cfg.get("playlistHeader") or ""),
        playlist_meta_prefix="#MZBOX-META:" if is_mzbox else str(output_cfg.get("playlistMetaPrefix") or "#EXT-PLAYLIST-META:"),
        track_meta_prefix="#EXT-MZBOX:" if is_mzbox else str(output_cfg.get("trackMetaPrefix") or "#EXT-AUDIO-META:"),
    )
    return safe_filename, m3u, is_mzbox


async def list_webdav_inbox_once(
    *,
    config_path: Path | None = None,
    explicit: dict[str, str] | None = None,
    request_id: str = "",
    include_done: bool = False,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    cfg = resolve_webdav_mailbox_config(config_path=config_path, explicit=explicit)
    owns = client is None
    active = client or httpx.AsyncClient(follow_redirects=True, trust_env=not is_loopback_url(cfg["base_url"]))
    try:
        auth = {
            "base_url": cfg["base_url"],
            "user": cfg["user"],
            "password": cfg["password"],
            "bearer_token": cfg["bearer_token"],
            "client": active,
        }
        inbox_entries, outbox_entries = await asyncio.gather(
            list_webdav_folder(remote_folder=cfg["inbox_folder"], **auth),
            list_webdav_folder(remote_folder=cfg["outbox_folder"], **auth),
        )

        done_ids: set[str] = set()
        for oe in outbox_entries:
            if oe.get("isFolder") or not str(oe.get("name", "")).endswith(".json"):
                continue
            try:
                raw = await read_webdav_text(remote_folder=cfg["outbox_folder"], remote_filename=oe["name"], **auth)
                if not raw:
                    continue
                rec = json.loads(raw)
                if isinstance(rec, dict) and str(rec.get("status", "")).lower() == "done":
                    done_ids.add(str(rec.get("requestId") or oe["name"][:-5]))
            except Exception:
                pass

        tasks: list[dict[str, Any]] = []
        for ie in inbox_entries:
            if ie.get("isFolder") or not str(ie.get("name", "")).endswith(".json"):
                continue
            try:
                raw = await read_webdav_text(remote_folder=cfg["inbox_folder"], remote_filename=ie["name"], **auth)
                if not raw:
                    continue
                task = json.loads(raw)
                if not isinstance(task, dict):
                    continue
                tid = str(task.get("requestId") or ie["name"][:-5])
                if request_id and tid != request_id:
                    continue
                if not include_done and tid in done_ids:
                    continue
                tasks.append({**task, "_filename": ie["name"], "_alreadyDone": tid in done_ids})
            except Exception:
                pass

        return {
            "cloudRoot": f"/{cfg['shared_root']}" if cfg["shared_root"] else "/",
            "pendingCount": len(tasks),
            "tasks": tasks,
        }
    finally:
        if owns:
            await active.aclose()


async def write_webdav_outbox_receipt(
    *,
    request_id: str,
    status: str = "done",
    playlist_path: str = "",
    track_count: int = 0,
    message: str = "",
    protocol: str = "mzbox.agent.task.v1",
    config_path: Path | None = None,
    explicit: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    clean_id = re.sub(r"[^A-Za-z0-9_.-]", "", str(request_id or ""))
    if not clean_id:
        raise ValueError("write-outbox requires --request-id <id>")
    cfg = resolve_webdav_mailbox_config(config_path=config_path, explicit=explicit)
    receipt: dict[str, Any] = {
        "protocol": protocol,
        "requestId": clean_id,
        "status": status,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "trackCount": int(track_count or 0),
        "message": message,
    }
    if playlist_path:
        receipt["playlistPath"] = playlist_path

    upload = await upload_webdav(
        base_url=cfg["base_url"],
        remote_folder=cfg["outbox_folder"],
        remote_filename=f"{clean_id}.json",
        content=json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        user=cfg["user"],
        password=cfg["password"],
        bearer_token=cfg["bearer_token"],
        content_type="application/json; charset=utf-8",
        preserve_extension=True,
        client=client,
    )
    return {"ok": True, "remotePath": upload["remotePath"], "receipt": receipt}


async def process_webdav_inbox_once(
    *,
    config_path: Path | None = None,
    explicit: dict[str, str] | None = None,
    request_id: str = "",
    use_seed: bool = True,
    seed_only: bool = False,
    trust_seed: bool = False,
    enable_web_crawl: bool = True,
    enable_dynamic_sniff: bool = True,
    stealth: StealthFetcherBridge | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    cfg = resolve_webdav_mailbox_config(config_path=config_path, explicit=explicit)
    owns = client is None
    active = client or httpx.AsyncClient(follow_redirects=True, trust_env=not is_loopback_url(cfg["base_url"]))
    processed: list[dict[str, Any]] = []

    try:
        listing = await list_webdav_inbox_once(
            config_path=config_path,
            explicit=explicit,
            request_id=request_id,
            include_done=bool(request_id),
            client=active,
        )
        for req in listing["tasks"]:
            tid = str(req.get("requestId") or str(req.get("_filename", "")).removesuffix(".json"))
            protocol = str(req.get("protocol") or "mzbox.agent.task.v1")
            try:
                queries = extract_structured_queries_from_task(req)
                if not queries:
                    raise ValueError("Request missing query/prompt")

                tracks, stats = await _discover_tracks_for_task(
                    req,
                    queries=queries,
                    use_seed=use_seed,
                    seed_only=seed_only,
                    trust_seed=trust_seed,
                    enable_web_crawl=enable_web_crawl,
                    enable_dynamic_sniff=enable_dynamic_sniff,
                    stealth=stealth,
                )

                if not tracks:
                    rec = await write_webdav_outbox_receipt(
                        request_id=tid,
                        status="blocked",
                        track_count=0,
                        protocol=protocol,
                        message=(
                            f"open-audio-finder 已检索 {len(queries)} 组关键词（{' / '.join(queries)}），"
                            f"未找到通过完整度与可播放性验证的公开直连音频流。"
                        ),
                        config_path=config_path,
                        explicit=explicit,
                        client=active,
                    )
                    processed.append(rec["receipt"])
                    continue

                safe_filename, m3u, is_mzbox = _format_task_playlist(req, queries, tracks)
                await upload_webdav(
                    base_url=cfg["base_url"],
                    remote_folder=cfg["playlists_folder"],
                    remote_filename=safe_filename,
                    content=m3u,
                    user=cfg["user"],
                    password=cfg["password"],
                    bearer_token=cfg["bearer_token"],
                    client=active,
                )
                playlist_ref = f"/MZBox/playlists/{safe_filename}" if is_mzbox else f"playlists/{safe_filename}"
                rec = await write_webdav_outbox_receipt(
                    request_id=tid,
                    status="done",
                    playlist_path=playlist_ref,
                    track_count=len(tracks),
                    protocol=protocol,
                    message=(
                        f"open-audio-finder 已验证并生成 {len(tracks)} 首完整版可播曲目"
                        f"（seed={stats['seedHits']}, probed={stats['probedCount']}），已写入 {playlist_ref}"
                    ),
                    config_path=config_path,
                    explicit=explicit,
                    client=active,
                )
                processed.append(rec["receipt"])
            except Exception as exc:
                rec = await write_webdav_outbox_receipt(
                    request_id=tid,
                    status="error",
                    track_count=0,
                    protocol=protocol,
                    message=str(exc),
                    config_path=config_path,
                    explicit=explicit,
                    client=active,
                )
                processed.append(rec["receipt"])
        return processed
    finally:
        if owns:
            await active.aclose()


async def process_local_inbox_once(
    shared_root: Path,
    *,
    request_id: str = "",
    use_seed: bool = True,
    seed_only: bool = False,
    trust_seed: bool = False,
    enable_web_crawl: bool = True,
    enable_dynamic_sniff: bool = True,
    stealth: StealthFetcherBridge | None = None,
) -> list[dict[str, Any]]:
    inbox_dir = shared_root / "inbox"
    outbox_dir = shared_root / "outbox"
    playlists_dir = shared_root / "playlists"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    outbox_dir.mkdir(parents=True, exist_ok=True)
    playlists_dir.mkdir(parents=True, exist_ok=True)

    processed: list[dict[str, Any]] = []
    for req_file in sorted(inbox_dir.glob("*.json")):
        try:
            req = json.loads(req_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(req, dict):
            continue
        tid = re.sub(r"[^A-Za-z0-9_.-]", "", str(req.get("requestId") or req_file.stem))
        if not tid:
            continue
        if request_id and tid != request_id:
            continue

        receipt_path = outbox_dir / f"{tid}.json"
        if not request_id and receipt_path.exists():
            try:
                existing = json.loads(receipt_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and str(existing.get("status", "")).lower() == "done":
                    continue
            except Exception:
                pass

        protocol = str(req.get("protocol") or "mzbox.agent.task.v1")

        def _write_receipt(data: dict[str, Any]) -> dict[str, Any]:
            payload = {
                "protocol": protocol,
                "requestId": tid,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                **data,
            }
            receipt_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return payload

        try:
            queries = extract_structured_queries_from_task(req)
            if not queries:
                raise ValueError("Request missing query/prompt")

            tracks, stats = await _discover_tracks_for_task(
                req,
                queries=queries,
                use_seed=use_seed,
                seed_only=seed_only,
                trust_seed=trust_seed,
                enable_web_crawl=enable_web_crawl,
                enable_dynamic_sniff=enable_dynamic_sniff,
                stealth=stealth,
            )

            if not tracks:
                processed.append(
                    _write_receipt(
                        {
                            "status": "blocked",
                            "trackCount": 0,
                            "message": (
                                f"open-audio-finder 已检索 {len(queries)} 组关键词（{' / '.join(queries)}），"
                                f"未找到通过完整度与可播放性验证的公开直连音频流。"
                            ),
                        }
                    )
                )
                continue

            safe_filename, m3u, is_mzbox = _format_task_playlist(req, queries, tracks)
            (playlists_dir / safe_filename).write_text(m3u, encoding="utf-8")
            playlist_ref = f"/MZBox/playlists/{safe_filename}" if is_mzbox else f"playlists/{safe_filename}"
            processed.append(
                _write_receipt(
                    {
                        "status": "done",
                        "playlistPath": playlist_ref,
                        "trackCount": len(tracks),
                        "seedHits": stats["seedHits"],
                        "probedCount": stats["probedCount"],
                        "message": (
                            f"open-audio-finder 已验证并生成 {len(tracks)} 首完整版可播曲目，"
                            f"已写入 {playlist_ref}"
                        ),
                    }
                )
            )
        except Exception as exc:
            processed.append(
                _write_receipt(
                    {
                        "status": "error",
                        "trackCount": 0,
                        "message": str(exc),
                    }
                )
            )
    return processed
