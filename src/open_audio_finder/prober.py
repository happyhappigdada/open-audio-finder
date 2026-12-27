"""Async HTTP HEAD + Range: bytes=0-1023 audio stream playability prober."""

from __future__ import annotations

import asyncio
import re
from typing import Iterable
from urllib.parse import urlparse

import httpx

from . import USER_AGENT
from .intelligence import AUDIO_EXTENSIONS
from .models import ProbeResult, Track


def is_audio_content_type(raw_content_type: str | None, raw_url: str) -> bool:
    ct = (raw_content_type or "").lower().split(";")[0].strip()
    if ct.startswith("audio/"):
        return True
    if ct in ("application/ogg", "application/vnd.apple.mpegurl", "application/x-mpegurl"):
        return True
    if ct.startswith(("text/html", "application/json", "text/plain", "image/")):
        return False
    try:
        pathname = (urlparse(str(raw_url)).path or "").lower()
        has_ext = any(pathname.endswith(ext) for ext in AUDIO_EXTENSIONS)
        if (not ct or ct in ("application/octet-stream", "binary/octet-stream")) and has_ext:
            return True
    except Exception:
        pass
    return False


def _parse_content_length(headers: httpx.Headers) -> int | None:
    cr = headers.get("content-range")
    if cr:
        m = re.search(r"/(\d+)\s*$", cr)
        if m:
            return int(m.group(1))
    cl = headers.get("content-length")
    if cl and cl.isdigit():
        return int(cl)
    return None


async def _probe_once(
    client: httpx.AsyncClient,
    url: str,
    *,
    referer: str | None,
    timeout: float,
) -> ProbeResult:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "audio/*, application/ogg, */*;q=0.5",
    }
    if referer and referer.startswith(("http://", "https://")):
        headers["Referer"] = referer

    try:
        head_resp = await client.head(url, headers=headers, follow_redirects=True, timeout=timeout)
        if 200 <= head_resp.status_code < 300:
            ct = head_resp.headers.get("content-type")
            length = _parse_content_length(head_resp.headers)
            if is_audio_content_type(ct, str(head_resp.url or url)):
                return ProbeResult(True, url, head_resp.status_code, ct, length)
            return ProbeResult(False, url, head_resp.status_code, ct, length, f"Not an audio stream ({ct})")

        if head_resp.status_code in (400, 403, 405, 501):
            range_headers = {**headers, "Range": "bytes=0-1023"}
            async with client.stream(
                "GET", url, headers=range_headers, follow_redirects=True, timeout=timeout
            ) as get_resp:
                ct = get_resp.headers.get("content-type")
                length = _parse_content_length(get_resp.headers)
                if get_resp.status_code in (200, 206):
                    if is_audio_content_type(ct, str(get_resp.url or url)):
                        return ProbeResult(True, url, get_resp.status_code, ct, length)
                    return ProbeResult(False, url, get_resp.status_code, ct, length, f"Range GET non-audio ({ct})")
                return ProbeResult(False, url, get_resp.status_code, ct, length, f"Range GET HTTP {get_resp.status_code}")

        return ProbeResult(False, url, head_resp.status_code, reason=f"HTTP {head_resp.status_code}")
    except Exception as exc:
        return ProbeResult(False, url, reason=f"Probe error: {exc}")


async def probe_stream(
    raw_url: str,
    *,
    referer: str | None = None,
    timeout: float = 7.0,
    client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    url = str(raw_url or "").strip()
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ProbeResult(False, url, reason="Invalid URL")
    except Exception:
        return ProbeResult(False, url, reason="Invalid URL")

    same_origin = False
    if referer and referer.startswith(("http://", "https://")):
        try:
            same_origin = (urlparse(referer).hostname or "").lower() == (parsed.hostname or "").lower()
        except Exception:
            same_origin = False

    owns_client = client is None
    active_client = client or httpx.AsyncClient(http2=True, follow_redirects=True, trust_env=True)
    try:
        first = await _probe_once(
            active_client, url, referer=referer if same_origin else None, timeout=timeout
        )
        if first.playable:
            return first
        if referer and referer.startswith(("http://", "https://")) and first.status == 403:
            return await _probe_once(
                active_client, url, referer=None if same_origin else referer, timeout=timeout
            )
        return first
    finally:
        if owns_client:
            await active_client.aclose()


async def probe_tracks(
    tracks: Iterable[Track],
    *,
    concurrency: int = 6,
    trust_seed: bool = False,
    timeout: float = 7.0,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[Track], int, int]:
    track_list = list(tracks)
    if not track_list:
        return [], 0, 0

    sem = asyncio.Semaphore(max(1, concurrency))
    owns_client = client is None
    active_client = client or httpx.AsyncClient(http2=True, follow_redirects=True, trust_env=True)

    async def _check_one(track: Track) -> tuple[Track, ProbeResult]:
        if trust_seed and track.from_seed:
            track.verified_playable = True
            return track, ProbeResult(True, track.audio_url, skipped=True)
        async with sem:
            for candidate_url in [track.audio_url, *track.mirror_audio_urls]:
                res = await probe_stream(
                    candidate_url,
                    referer=track.source_page_url,
                    timeout=timeout,
                    client=active_client,
                )
                if res.playable:
                    track.audio_url = candidate_url
                    track.verified_playable = True
                    track.content_type = res.content_type or track.content_type or "audio/mpeg"
                    if track.file_size_bytes is None and res.content_length is not None:
                        track.file_size_bytes = res.content_length
                    return track, res
            return track, ProbeResult(False, track.audio_url, reason="All mirrors failed probe")

    try:
        results = await asyncio.gather(*(_check_one(t) for t in track_list))
    finally:
        if owns_client:
            await active_client.aclose()

    verified: list[Track] = []
    probed_count = 0
    rejected_count = 0
    for track, res in results:
        if not res.skipped:
            probed_count += 1
        if res.playable:
            verified.append(track)
        else:
            rejected_count += 1
    return verified, probed_count, rejected_count
