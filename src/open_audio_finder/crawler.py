"""Scrapling-powered multi-hop web audio crawler & persistent dynamic network media sniffer.

Two-tier architecture:
  1. Scrapling `AsyncFetcher` (Chrome TLS / HTTP2 impersonation via curl_cffi) for
     fast public seed discovery (SearXNG/BYOK, MusicTrove CN, DuckDuckGo, Bing, 360)
     and multi-hop Best-First HTML/APlayer extraction.
  2. Optional persistent Playwright/Chrome session (`DynamicAudioSniffer`) that reuses
     one warm browser context to intercept live XHR/Fetch `audio/*` & `.mp3/.m4a/.flac`
     network responses from JS-rendered players.

Challenge handling: when `AsyncFetcher` receives a CAPTCHA / Cloudflare Turnstile /
anti-bot challenge page (or a WAF 403/429/503), `fetch_with_stealth_fallback` retries
the same URL through Scrapling's Chromium-based `StealthyFetcher` (with
`solve_cloudflare=True`).  Commercial streaming paywalls and login walls are still
skipped — only publicly reachable pages are fetched.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html as html_lib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlparse

import httpx
from scrapling.fetchers import AsyncFetcher

from .intelligence import (
    EAST_ASIAN_RE,
    clean_track_title,
    contains_term_strict,
    fold_latin_and_clean_connectors,
    is_non_music_track,
    is_unplayable_web_host,
    normalize_for_match,
    smart_tokenize,
    to_simplified_cjk,
    to_traditional_cjk,
)
from .models import Track
from .stealth import StealthFetcherBridge

# Silence noisy per-request Scrapling INFO logs so CLI JSON stdout stays spotless
logging.getLogger("scrapling").setLevel(logging.WARNING)

CRAWL_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DIRECT_AUDIO_RE = re.compile(
    r"https?://[^\s\"<>\\()']+?\.(?:mp3|m4a|ogg|opus|flac|wav|aac|m3u8)(?=[?&#\s\"'<>\\)]|$)",
    re.I,
)
ESCAPED_AUDIO_RE = re.compile(
    r"https?:\\/\\/[^\s\"<>()']+?\.(?:mp3|m4a|ogg|opus|flac|wav|aac|m3u8)(?=[?&#\s\"'<>)]|$)",
    re.I,
)
BASE64_URL_RE = re.compile(r"[\"'](aHR0c(?:HM6|Dov)[A-Za-z0-9+/=_-]{16,400})[\"']")
AUDIO_TAG_SRC_RE = re.compile(r"<(?:audio|source)\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.I)
DATA_AUDIO_ATTR_RE = re.compile(
    r"\bdata-(?:url|mp3|audio|sound|stream|src)\s*=\s*[\"']([^\"']+\.(?:mp3|m4a|ogg|opus|flac|wav|aac|m3u8)[^\"']*)[\"']",
    re.I,
)
IFRAME_SRC_RE = re.compile(r"<iframe\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.I)
ANCHOR_RE = re.compile(r"<a\b[^>]*?\bhref\s*=\s*[\"']([^\"'#]+)[\"'][^>]*>([\s\S]*?)</a>", re.I)
TITLE_RE = re.compile(r"<title[^>]*>([\s\S]*?)</title>", re.I)
OG_IMAGE_RE = re.compile(
    r"<meta\b[^>]*?(?:property|name)\s*=\s*[\"']og:image[\"'][^>]*?\bcontent\s*=\s*[\"']([^\"']+)[\"']",
    re.I,
)
CHALLENGE_URL_RE = re.compile(
    r"(?:qcaptcha|wappass\.baidu\.com|challenge-platform|/cdn-cgi/challenge|__mzverify|/anubis)",
    re.I,
)
CHALLENGE_TITLE_RE = re.compile(
    r"<title[^>]*>\s*(?:just a moment|attention required|verify you are human|captcha|"
    r"security check|checking your browser|please wait|one more step|"
    r"making sure you'?re not a bot|ddos-?guard|access denied|"
    r"安全验证|人机验证|请稍候|請稍候|验证中|驗證中|"
    r"проверка браузера|проверяем браузер)",
    re.I,
)
CHALLENGE_BODY_RE = re.compile(
    r"(?:<div[^>]+class=[\"'][^\"']*\b(?:cf-turnstile|g-recaptcha|h-captcha)\b|"
    r"cdn-cgi/challenge-platform|verify you are human|checking your browser|"
    r"making sure you'?re not a bot|ddos-?guard|__mzverify|"
    r"人机验证|安全验证|antispider|pow_captcha)",
    re.I,
)
CHALLENGE_RE = CHALLENGE_BODY_RE

BLOCKED_EXTS = {
    ".css", ".js", ".mjs", ".map", ".xml", ".rss", ".atom",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz",
    ".apk", ".ipa", ".dmg", ".exe", ".msi", ".deb", ".rpm",
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
}

_DEAD_LOCAL_SEARXNG_UNTIL = 0.0
_DIRECT_DOMESTIC_HOSTS = {
    "www.musictrove.cn",
    "musictrove.cn",
    "www.gequbao.com",
    "gequbao.com",
    "www.so.com",
    "so.com",
}


def is_challenge_page(url: str, html_text: str = "") -> bool:
    """Detect genuine CAPTCHA / Cloudflare Turnstile / anti-bot challenge pages
    without false-positiving on normal large pages whose JS mentions widget names.
    """
    if CHALLENGE_URL_RE.search(url or ""):
        return True
    if not html_text:
        return False
    if CHALLENGE_TITLE_RE.search(html_text[:4096]):
        return True
    if CHALLENGE_BODY_RE.search(html_text):
        # If the page clearly has organic search results or media items, it is not a gate
        if "li class=\"b_algo\"" in html_text or "playlist__item" in html_text or "<audio" in html_text.lower():
            return False
        return True
    return False


STEALTH_TRIGGER_STATUSES = frozenset({403, 429, 503})


def should_try_stealth(status: int, url: str, html_text: str = "") -> bool:
    """Return True when a response deserves a retry through Scrapling's StealthyFetcher.

    Triggers are explicit CAPTCHA/Turnstile challenge pages (including
    ``qcaptcha``/``challenge-platform`` URLs) and plain WAF status codes.  A
    normal 200 page never launches the browser.
    """
    if is_challenge_page(url, html_text):
        return True
    try:
        return int(status or 0) in STEALTH_TRIGGER_STATUSES
    except (TypeError, ValueError):
        return False


@dataclass
class WebSeed:
    url: str
    anchor_text: str = ""
    score: int = 100


def decode_html_entities(text: str) -> str:
    return html_lib.unescape(str(text or ""))


def is_blocked_crawl_url(raw_url: str) -> bool:
    try:
        u = urlparse(str(raw_url))
        if u.scheme not in ("http", "https") or not u.netloc:
            return True
        if is_unplayable_web_host(raw_url):
            return True
        lp = (u.path or "").lower()
        return any(lp.endswith(ext) for ext in BLOCKED_EXTS)
    except Exception:
        return True


def _proxies_for_url(url: str) -> dict[str, str] | None:
    host = (urlparse(url).hostname or "").lower()
    if host in _DIRECT_DOMESTIC_HOSTS or host in ("127.0.0.1", "localhost", "::1"):
        return {"http": "", "https": ""}
    return None


def _decode_response_text(resp: Any) -> str:
    body = getattr(resp, "body", b"")
    if isinstance(body, str):
        return body
    if not isinstance(body, (bytes, bytearray)):
        return str(getattr(resp, "text", "") or "")
    ct = ""
    headers = getattr(resp, "headers", None)
    if headers:
        ct = str(headers.get("content-type") or headers.get("Content-Type") or "").lower()
    if any(enc in ct for enc in ("gbk", "gb2312", "gb18030")):
        try:
            return body.decode("gb18030", errors="replace")
        except Exception:
            pass
    utf8 = body.decode("utf-8", errors="replace")
    if re.search(r"charset\s*=\s*[\"']?gb(?:k|2312|18030)", utf8[:2048], re.I):
        try:
            return body.decode("gb18030", errors="replace")
        except Exception:
            pass
    return utf8


async def _stealth_retry(
    url: str,
    *,
    stealth: StealthFetcherBridge | None,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
) -> Any | None:
    """Run one StealthyFetcher attempt and reject responses that are still gated."""
    if stealth is None or not stealth.enabled or stealth.is_host_blocked(url):
        return None
    resp = await stealth.fetch(url, headers=headers, proxy=proxy)
    if resp is None:
        return None
    final_url = str(getattr(resp, "url", url) or url)
    try:
        status = int(getattr(resp, "status", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    body = _decode_response_text(resp)
    if not (200 <= status < 300) or not body or is_challenge_page(final_url, body):
        # The browser path did not clear the gate; cool the host down instead of
        # launching another browser for every subsequent link on that host.
        stealth.mark_failure(url)
        return None
    stealth.mark_success(url)
    return resp


def _select_stealth_proxy(proxies: dict[str, str] | None) -> str | None:
    """Map the fast fetcher's proxy config to StealthyFetcher's single ``proxy`` arg.

    ``None`` mirrors AsyncFetcher's default (honor the standard proxy env vars);
    an explicit empty mapping mirrors the fast direct-connection hosts.
    """
    explicit = (os.environ.get("OAF_STEALTH_PROXY") or "").strip()
    if explicit:
        return explicit
    if proxies is not None:
        return (proxies.get("https") or proxies.get("http") or "").strip() or None
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return None


async def fetch_with_stealth_fallback(
    url: str,
    *,
    stealth: StealthFetcherBridge | None = None,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
    retries: int = 1,
    proxies: dict[str, str] | None = None,
    impersonate: str = "chrome",
) -> tuple[Any | None, str, bool]:
    """GET ``url`` with Scrapling AsyncFetcher, retrying through StealthyFetcher on gates.

    Returns ``(response, decoded_body, used_stealth)``.  ``response`` is None only
    when the fast request raised before producing a response and no stealth
    response could be obtained (callers should then skip the page).
    """
    resp: Any | None = None
    body = ""
    status = 0
    try:
        kwargs: dict[str, Any] = {
            "impersonate": impersonate,
            "retries": retries,
            "timeout": timeout,
        }
        if params:
            kwargs["params"] = params
        if headers:
            kwargs["headers"] = headers
        if proxies is not None:
            kwargs["proxies"] = proxies
        resp = await AsyncFetcher.get(url, **kwargs)
        body = _decode_response_text(resp)
        status = int(getattr(resp, "status", 0) or 0)
    except Exception:
        resp = None
        body = ""
        status = 0

    final_url = str(getattr(resp, "url", url) or url) if resp is not None else url
    if not should_try_stealth(status, final_url, body):
        return resp, body, False
    if stealth is None or not stealth.enabled:
        return resp, body, False

    # AsyncFetcher keeps query params separate; the browser needs the full URL.
    stealth_url = f"{url}{'&' if '?' in url else '?'}{urlencode(params)}" if params else url
    stealth_resp = await _stealth_retry(
        stealth_url, stealth=stealth, headers=headers, proxy=_select_stealth_proxy(proxies)
    )
    if stealth_resp is None:
        return resp, body, False
    return stealth_resp, _decode_response_text(stealth_resp), True


def parse_crawl_page_title_artist(html_text: str, fallback: str) -> tuple[str, str]:
    m = TITLE_RE.search(html_text or "")
    raw = decode_html_entities(m.group(1) if m else fallback)
    raw = re.sub(r"\s+", " ", raw)
    raw = re.sub(
        r"(?:[\s_\-|–—]*(?:MP3下载|免费下载|歌曲在线试听|在线试听|在线播放|歌词音乐|高清无损|高品质|完整版|320k(?:bps)?|FLAC|MP3|IN音乐网|Mp3下载).*$)",
        "",
        raw,
        flags=re.I,
    ).strip()
    cleaned = re.sub(r"(?:MP3下载|免费下载|在线试听|在线播放)+$", "", clean_track_title(raw or fallback or "Untitled"), flags=re.I).strip()

    cjk_bracket = re.match(r"^([^《》\-–—]{1,30})《([^《》]{1,80})》", cleaned)
    if cjk_bracket:
        return cjk_bracket.group(2).strip()[:100], cjk_bracket.group(1).strip()[:80]
    parts = re.split(r"\s*[-–—]\s*", cleaned)
    if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
        return parts[1].strip()[:100], parts[0].strip()[:80]
    return cleaned[:100] or "Untitled", "Unknown Artist"


async def resolve_dynamic_aplayer_api(page_url: str, html_text: str) -> list[str]:
    m_play = re.search(r"window\.play_id\s*=\s*['\"]([^'\"]{8,128})['\"]", html_text, re.I)
    if not m_play:
        return []
    play_id = m_play.group(1)
    m_mp3 = re.search(r"window\.mp3_id\s*=\s*['\"]?([0-9A-Za-z_-]+)['\"]?", html_text, re.I)
    m_type = re.search(r"window\.mp3_type\s*=\s*['\"]?([0-9]+)['\"]?", html_text, re.I)
    api_url = urljoin(page_url, "/api/music")
    form: dict[str, str] = {"id": play_id, "type": m_type.group(1) if m_type else "0"}
    if m_mp3:
        form["uid"] = m_mp3.group(1)
    try:
        kwargs: dict[str, Any] = {
            "data": form,
            "impersonate": "chrome",
            "timeout": 7,
            "headers": {
                "Referer": page_url,
                "X-Requested-With": "http",
                "X-Custom-Header": "Key",
                "Accept": "application/json, text/javascript, */*; q=0.01",
            },
        }
        proxies = _proxies_for_url(api_url)
        if proxies is not None:
            kwargs["proxies"] = proxies
        resp = await AsyncFetcher.post(api_url, **kwargs)
        if getattr(resp, "status", 0) != 200:
            return []
        data = json.loads(_decode_response_text(resp))
        u = str((data.get("data") or {}).get("url") or data.get("url") or "").strip()
        if u.startswith(("http://", "https://")):
            return [u]
    except Exception:
        pass
    return []


async def resolve_gequbao_appdata(page_url: str, html_text: str) -> tuple[list[str], dict[str, Any]]:
    """Resolve gequbao.com public `appData.play_id` via its standard `/member/common-play-url` endpoint.
    Immediately skips if the site asks for a captcha or returns a non-success code.
    """
    m = re.search(r"appData\s*=\s*JSON\.parse\((['\"])(.*?)\1\)", html_text)
    if not m:
        return [], {}
    try:
        raw_json = m.group(2).encode("utf-8").decode("unicode_escape")
        data = json.loads(raw_json)
    except Exception:
        return [], {}
    if not isinstance(data, dict):
        return [], {}
    play_id = str(data.get("play_id") or "").strip()
    if not play_id:
        return [], data

    csrf_m = re.search(r'csrf-token["\']\s+content=["\']([^"\']+)["\']', html_text, re.I)
    api_url = urljoin(page_url, "/member/common-play-url")
    headers = {
        "Referer": page_url,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }
    if csrf_m:
        headers["X-CSRF-TOKEN"] = csrf_m.group(1)

    try:
        kwargs: dict[str, Any] = {
            "data": {"id": play_id, "purpose": "play"},
            "impersonate": "chrome",
            "timeout": 7,
            "headers": headers,
        }
        proxies = _proxies_for_url(api_url)
        if proxies is not None:
            kwargs["proxies"] = proxies
        resp = await AsyncFetcher.post(api_url, **kwargs)
        if getattr(resp, "status", 0) != 200:
            return [], data
        payload = json.loads(_decode_response_text(resp))
        if not isinstance(payload, dict) or payload.get("code") != 1:
            return [], data
        u = str((payload.get("data") or {}).get("url") or "").strip()
        if u.startswith(("http://", "https://")):
            return [u], data
    except Exception:
        pass
    return [], data


async def extract_audio_and_links_from_html(
    page_url: str,
    html_text: str,
    *,
    query_tokens: list[str],
    anchor_hint: str = "",
) -> tuple[list[Track], list[WebSeed]]:
    if not html_text or is_challenge_page(page_url, html_text):
        return [], []

    title, artist = parse_crawl_page_title_artist(html_text, anchor_hint or page_url)
    og_m = OG_IMAGE_RE.search(html_text)
    cover_url = urljoin(page_url, decode_html_entities(og_m.group(1).strip())) if og_m else None
    host = (urlparse(page_url).hostname or "").lower()

    found_urls: list[str] = []
    seen_audio: set[str] = set()

    def _add_audio(raw_u: str) -> None:
        cleaned = decode_html_entities(raw_u).strip()
        if not cleaned:
            return
        abs_u = f"https:{cleaned}" if cleaned.startswith("//") else urljoin(page_url, cleaned)
        if not abs_u.startswith(("http://", "https://")) or abs_u in seen_audio:
            return
        seen_audio.add(abs_u)
        found_urls.append(abs_u)

    for m in AUDIO_TAG_SRC_RE.finditer(html_text):
        _add_audio(m.group(1))
    for m in DATA_AUDIO_ATTR_RE.finditer(html_text):
        _add_audio(m.group(1))
    for m in DIRECT_AUDIO_RE.finditer(html_text):
        _add_audio(m.group(0))
    for m in ESCAPED_AUDIO_RE.finditer(html_text):
        _add_audio(m.group(0).replace("\\/", "/"))
    for m in BASE64_URL_RE.finditer(html_text):
        try:
            b64 = m.group(1).replace("-", "+").replace("_", "/")
            b64 += "=" * (-len(b64) % 4)
            decoded = base64.b64decode(b64).decode("utf-8", errors="ignore").strip()
            if re.match(r"^https?://.+\.(?:mp3|m4a|ogg|opus|flac|wav|aac|m3u8)(?:[?&#]|$)", decoded, re.I):
                _add_audio(decoded)
        except Exception:
            pass

    for u in await resolve_dynamic_aplayer_api(page_url, html_text):
        _add_audio(u)
    gqb_urls, gqb_meta = await resolve_gequbao_appdata(page_url, html_text)
    if gqb_meta.get("mp3_title"):
        title = clean_track_title(str(gqb_meta["mp3_title"])) or title
    if gqb_meta.get("mp3_author"):
        artist = str(gqb_meta["mp3_author"]).strip() or artist
    if gqb_meta.get("mp3_cover") and str(gqb_meta["mp3_cover"]).startswith("http"):
        cover_url = str(gqb_meta["mp3_cover"])
    for u in gqb_urls:
        _add_audio(u)

    candidates: list[Track] = []
    for idx, audio_url in enumerate(found_urls):
        h = hashlib.sha1(audio_url.encode("utf-8")).hexdigest()[:10]
        track = Track(
            id=f"crawl_{h}_{idx}",
            title=title,
            artist=artist,
            album="Web Audio Discovery",
            genre="Music",
            audio_url=audio_url,
            cover_url=cover_url,
            source_name=host or "Web",
            source_page_url=page_url,
        )
        if not is_non_music_track(track):
            candidates.append(track)

    next_links: list[WebSeed] = []
    seen_next: set[str] = set()

    def _add_next(href: str, raw_text: str, bonus: int = 0) -> None:
        full = urljoin(page_url, decode_html_entities(href).strip())
        if full in seen_next or is_blocked_crawl_url(full):
            return
        seen_next.add(full)
        text = re.sub(r"\s+", " ", decode_html_entities(re.sub(r"<[^>]+>", " ", raw_text or ""))).strip()[:120]
        hay = normalize_for_match(f"{text} {unquote(full)}")
        tok_hits = sum(1 for tok in query_tokens if contains_term_strict(hay, tok))
        if tok_hits == 0 and bonus == 0:
            return
        score = bonus + tok_hits * 25
        if re.search(r"/(?:song|music|play|mp3|track|listen|down|gequ)", full, re.I):
            score += 20
        if (urlparse(full).hostname or "").lower() == host:
            score += 8
        next_links.append(WebSeed(url=full, anchor_text=text, score=score))

    for m in IFRAME_SRC_RE.finditer(html_text):
        _add_next(m.group(1), title, bonus=20)
    for m in ANCHOR_RE.finditer(html_text):
        _add_next(m.group(1), m.group(2), bonus=0)
    next_links.sort(key=lambda s: s.score, reverse=True)
    return candidates, next_links[:12]


def _parse_mmss_ms(raw: str) -> int | None:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(raw or ""))
    if not m:
        return None
    return (int(m.group(1)) * 60 + int(m.group(2))) * 1000


async def search_musify_club(
    queries: Iterable[str],
    *,
    limit: int = 8,
    stealth: StealthFetcherBridge | None = None,
) -> list[Track]:
    """Direct public search on musify.club using Scrapling Chrome TLS + CSS selectors.
    Returns structured Tracks with direct `/track/pl/{id}/{slug}.mp3` stream URLs.
    """
    clean_qs: list[str] = []
    for q in queries:
        c = fold_latin_and_clean_connectors(str(q or "")).strip()
        if not c or any(x.lower() == c.lower() for x in clean_qs):
            continue
        clean_qs.append(c)
    if not clean_qs:
        return []

    async def _one(q: str) -> list[Track]:
        try:
            resp, body, _ = await fetch_with_stealth_fallback(
                "https://musify.club/search",
                stealth=stealth,
                params={"searchText": q},
                timeout=8.0,
            )
            if getattr(resp, "status", 0) != 200:
                return []
            if is_challenge_page(str(getattr(resp, "url", "")), body):
                return []

            found: list[Track] = []
            for item in resp.css(".playlist__item")[:14]:
                if str(item.attrib.get("data-copyrighted", "")).lower() == "true":
                    continue
                artist = decode_html_entities(item.attrib.get("data-artist", "")).strip()
                name = decode_html_entities(item.attrib.get("data-name", "")).strip()
                tid = str(item.attrib.get("data-track-id") or item.attrib.get("data-song-id") or "").strip()
                if not name or not tid:
                    continue

                track_page = ""
                play_url = ""
                for a in item.css("a"):
                    href = str(a.attrib.get("href") or "").strip()
                    if "/track/dl/" in href:
                        play_url = urljoin("https://musify.club", href.replace("/track/dl/", "/track/pl/", 1))
                    elif "/track/" in href and not track_page:
                        track_page = urljoin("https://musify.club", href)
                if not play_url:
                    continue

                track = Track(
                    id=f"musify_{tid}",
                    title=clean_track_title(name) or name,
                    artist=artist or "Unknown Artist",
                    album="Musify Public Catalog",
                    genre="Music",
                    audio_url=play_url,
                    source_name="musify.club",
                    source_page_url=track_page or "https://musify.club/",
                )
                if not is_non_music_track(track, user_query=q):
                    found.append(track)
                    if len(found) >= limit:
                        break
            return found
        except Exception:
            return []

    batches = await asyncio.gather(*(_one(q) for q in clean_qs[:2]))
    seen: set[str] = set()
    out: list[Track] = []
    for b in batches:
        for t in b:
            if t.audio_url not in seen:
                seen.add(t.audio_url)
                out.append(t)
    return out[: limit * 2]


async def search_gequbao_cn(
    queries: Iterable[str],
    *,
    detected_artist: str = "",
    detected_title: str = "",
    artist_aliases: Iterable[str] = (),
    title_aliases: Iterable[str] = (),
    strict_song_match: bool = False,
    limit: int = 4,
    stealth: StealthFetcherBridge | None = None,
) -> list[Track]:
    """Direct public catalog search on gequbao.com using Scrapling AsyncFetcher (domestic direct).
    Pre-filters search results by artist/title relevance before resolving top `/music/{id}` streams.
    Cleanly skips if any response requests a CAPTCHA.
    """
    raw_qs: list[str] = []
    for q in queries:
        c = str(q or "").strip()
        if not c:
            continue
        if not any(x.lower() == c.lower() for x in raw_qs):
            raw_qs.append(c)
        simp = to_simplified_cjk(c).strip()
        if simp and not any(x.lower() == simp.lower() for x in raw_qs):
            raw_qs.append(simp)
    if not raw_qs:
        return []

    artist_needles = [
        normalize_for_match(s)
        for s in (detected_artist, *artist_aliases)
        if normalize_for_match(s)
    ]
    title_needles = [
        normalize_for_match(s)
        for s in (detected_title, *title_aliases)
        if len(normalize_for_match(s)) >= 2
    ]
    all_tokens = list(dict.fromkeys(tok for q in raw_qs[:3] for tok in smart_tokenize(q)))

    async def _search_one(kw: str) -> list[tuple[int, str, str]]:
        try:
            resp, body, _ = await fetch_with_stealth_fallback(
                f"https://www.gequbao.com/s/{quote(kw, safe='')}",
                stealth=stealth,
                proxies={"http": "", "https": ""},
                timeout=7.0,
            )
            if getattr(resp, "status", 0) != 200:
                return []
            if is_challenge_page(str(getattr(resp, "url", "")), body):
                return []

            hits: list[tuple[int, str, str]] = []
            seen_hrefs: set[str] = set()
            for a in resp.css('a[href*="/music/"]'):
                href = str(a.attrib.get("href") or "").strip()
                if not re.match(r"^/music/\d+$", href) or href in seen_hrefs:
                    continue
                raw_txt = a.get_all_text() if hasattr(a, "get_all_text") else (a.text or "")
                label = re.sub(r"\s+", " ", decode_html_entities(raw_txt)).strip()
                if not label or "播放" in label or "下载" in label:
                    continue
                seen_hrefs.add(href)
                # Pre-filter obvious karaoke/cover/instrumental entries
                if re.search(
                    r"(?:originally performed|karaoke|instrumental|伴奏|翻唱|dj版|remix|cover|원곡가수|オルゴール)",
                    label,
                    re.I,
                ):
                    continue
                norm_label = normalize_for_match(label)
                art_hit = any(contains_term_strict(norm_label, an) for an in artist_needles)
                tit_hit = any(contains_term_strict(norm_label, tn) for tn in title_needles)
                tok_hits = sum(1 for t in all_tokens if contains_term_strict(norm_label, t))

                if artist_needles and not art_hit:
                    continue
                if strict_song_match and title_needles and not tit_hit:
                    continue
                if not art_hit and not tit_hit and tok_hits == 0:
                    continue

                score = (100 if art_hit else 0) + (120 if tit_hit else 0) + tok_hits * 20
                hits.append((score, f"https://www.gequbao.com{href}", label))
            return hits
        except Exception:
            return []

    search_batches = await asyncio.gather(*(_search_one(q) for q in raw_qs[:4]))
    merged: dict[str, tuple[int, str, str]] = {}
    for batch in search_batches:
        for sc, url, label in batch:
            prev = merged.get(url)
            if prev is None or sc > prev[0]:
                merged[url] = (sc, url, label)

    top_pages = sorted(merged.values(), key=lambda x: x[0], reverse=True)[: max(limit, 4)]
    if not top_pages:
        return []

    async def _resolve_page(page_url: str, label: str) -> Track | None:
        try:
            resp, body, _ = await fetch_with_stealth_fallback(
                page_url,
                stealth=stealth,
                proxies={"http": "", "https": ""},
                timeout=7.5,
            )
            if getattr(resp, "status", 0) != 200:
                return None
            if is_challenge_page(page_url, body):
                return None
            urls, meta = await resolve_gequbao_appdata(page_url, body)
            if not urls:
                return None
            mp3_title = clean_track_title(str(meta.get("mp3_title") or "")) or label.split(" - ")[0].strip()
            mp3_author = str(meta.get("mp3_author") or "").strip() or (
                label.split(" - ")[1].strip() if " - " in label else "Unknown Artist"
            )
            cover = str(meta.get("mp3_cover") or "").strip()
            track = Track(
                id=f"gqb_{meta.get('mp3_id', hashlib.sha1(page_url.encode()).hexdigest()[:8])}",
                title=mp3_title or "Untitled",
                artist=mp3_author or "Unknown Artist",
                album="GeQuBao Public Catalog",
                genre="Music",
                audio_url=urls[0],
                cover_url=cover if cover.startswith("http") else None,
                duration_ms=_parse_mmss_ms(str(meta.get("mp3_duration") or "")),
                source_name="gequbao.com",
                source_page_url=page_url,
            )
            return None if is_non_music_track(track, user_query=raw_qs[0]) else track
        except Exception:
            return None

    resolved = await asyncio.gather(*(_resolve_page(u, lbl) for _, u, lbl in top_pages))
    return [t for t in resolved if t is not None][:limit]


# ---------------------------------------------------------------------------
# Public Web Seed Discovery via Scrapling AsyncFetcher (Chrome TLS)
# ---------------------------------------------------------------------------


async def search_music_trove_cn(
    query: str,
    *,
    limit: int = 8,
    strict_song_match: bool = False,
    stealth: StealthFetcherBridge | None = None,
) -> list[WebSeed]:
    clean = to_simplified_cjk(query).strip()
    if not clean:
        return []
    tokens = smart_tokenize(clean)
    variants: list[str] = [clean]
    trad = to_traditional_cjk(query).strip()
    if trad and trad != clean:
        variants.append(trad)
    if len(tokens) >= 2:
        variants.append(tokens[-1])
        if not strict_song_match:
            variants.append(tokens[0])

    async def _fetch_kw(kw: str) -> str:
        try:
            resp, body, _ = await fetch_with_stealth_fallback(
                "https://www.musictrove.cn/search",
                stealth=stealth,
                params={"keyWord": kw},
                proxies={"http": "", "https": ""},
                timeout=7,
            )
            if getattr(resp, "status", 0) != 200:
                return ""
            return body
        except Exception:
            return ""

    pages = await asyncio.gather(*(_fetch_kw(v) for v in list(dict.fromkeys(variants))[:3]))
    matches: list[WebSeed] = []
    seen: set[str] = set()
    link_re = re.compile(r'href="(/\d+\.htm)"[^>]*>([^<]{2,120})', re.I)
    title_tok = tokens[-1] if len(tokens) >= 2 else ""

    for page_html in pages:
        if not page_html:
            continue
        for m in link_re.finditer(page_html):
            full_url = f"https://www.musictrove.cn{m.group(1)}"
            if full_url in seen:
                continue
            seen.add(full_url)
            raw_text = decode_html_entities(m.group(2)).strip()
            text_norm = normalize_for_match(raw_text)
            hits = sum(1 for tok in tokens if contains_term_strict(text_norm, tok))
            if strict_song_match and title_tok and not contains_term_strict(text_norm, title_tok):
                continue
            if hits > 0:
                matches.append(WebSeed(url=full_url, anchor_text=raw_text, score=300 + hits * 40))

    matches.sort(key=lambda s: s.score, reverse=True)
    return matches[:limit]


async def search_byok_api_seeds(
    query: str,
    *,
    max_seeds: int = 12,
    stealth: StealthFetcherBridge | None = None,
) -> list[WebSeed]:
    global _DEAD_LOCAL_SEARXNG_UNTIL
    q = f"{(query or '').strip()} mp3".strip()
    if not q:
        return []

    saved_search: dict[str, Any] = {}
    for cfg_path in (
        Path.home() / ".config" / "open-audio-finder" / "config.json",
        Path.home() / ".config" / "open-audio-playlist-skill" / "config.json",
    ):
        if cfg_path.exists():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(cfg.get("search"), dict):
                    saved_search = cfg["search"]
                    break
            except Exception:
                pass

    seeds: list[WebSeed] = []
    seen: set[str] = set()

    def _push(url: str, title: str) -> None:
        u = str(url or "").strip()
        if not u.startswith(("http://", "https://")) or u in seen or is_blocked_crawl_url(u):
            return
        seen.add(u)
        seeds.append(WebSeed(url=u, anchor_text=str(title or query).strip()[:120], score=180))

    primary_sx = (os.environ.get("SEARXNG_URL") or saved_search.get("searxngUrl") or "").strip().rstrip("/")
    fallbacks = [
        str(u).strip().rstrip("/")
        for u in (saved_search.get("searxngFallbackUrls") or [])
        if str(u).strip()
    ]
    sx_urls = [u for u in dict.fromkeys([primary_sx, *fallbacks]) if u]

    for sx_url in sx_urls:
        if len(seeds) >= max_seeds:
            break
        is_local = "127.0.0.1:18888" in sx_url
        if is_local and time.monotonic() < _DEAD_LOCAL_SEARXNG_UNTIL:
            continue
        if is_local:
            try:
                async with httpx.AsyncClient(trust_env=False) as local_client:
                    resp = await local_client.get(
                        f"{sx_url}/search",
                        params={"q": q, "format": "json", "categories": "general"},
                        timeout=2.0,
                    )
                    if resp.status_code == 200:
                        for r in resp.json().get("results") or []:
                            _push(r.get("url", ""), r.get("title", ""))
                            if len(seeds) >= max_seeds:
                                break
                        if len(seeds) >= min(max_seeds, 4):
                            return seeds
                    else:
                        _DEAD_LOCAL_SEARXNG_UNTIL = time.monotonic() + 300.0
            except Exception:
                _DEAD_LOCAL_SEARXNG_UNTIL = time.monotonic() + 300.0
            continue
        try:
            resp, body, _ = await fetch_with_stealth_fallback(
                f"{sx_url}/search",
                stealth=stealth,
                params={"q": q, "format": "json", "categories": "general"},
                timeout=6.0,
            )
            if getattr(resp, "status", 0) == 200:
                data = json.loads(body)
                for r in data.get("results") or []:
                    _push(r.get("url", ""), r.get("title", ""))
                    if len(seeds) >= max_seeds:
                        break
                if len(seeds) >= min(max_seeds, 4):
                    return seeds
        except Exception:
            pass

    # Optional Tavily / Serper / Brave API keys
    tavily_key = (os.environ.get("TAVILY_API_KEY") or saved_search.get("tavilyApiKey") or "").strip()
    if tavily_key and len(seeds) < max_seeds:
        try:
            resp = await AsyncFetcher.post(
                "https://api.tavily.com/search",
                json={"api_key": tavily_key, "query": q, "max_results": max_seeds, "search_depth": "basic"},
                timeout=8,
            )
            if getattr(resp, "status", 0) == 200:
                for r in json.loads(_decode_response_text(resp)).get("results") or []:
                    _push(r.get("url", ""), r.get("title", ""))
        except Exception:
            pass

    return seeds[:max_seeds]


def _decode_search_redirect(href: str, base_ep: str) -> str:
    h = decode_html_entities(href).strip()
    if "uddg=" in h:
        u = urlparse(urljoin(base_ep, h))
        target = parse_qs(u.query).get("uddg", [""])[0]
        if target:
            return target
    if "/ck/a" in h and "u=a1" in h:
        u = urlparse(urljoin(base_ep, h))
        u_val = parse_qs(u.query).get("u", [""])[0]
        if u_val.startswith("a1"):
            try:
                b64 = u_val[2:].replace("-", "+").replace("_", "/")
                b64 += "=" * (-len(b64) % 4)
                return base64.b64decode(b64).decode("utf-8", errors="ignore").strip()
            except Exception:
                pass
    return h


async def search_web_audio_seeds(
    query: str,
    *,
    max_seeds: int = 12,
    sniffer: "DynamicAudioSniffer | None" = None,
    stealth: StealthFetcherBridge | None = None,
) -> list[WebSeed]:
    trimmed = (query or "").strip()
    if not trimmed:
        return []

    api_seeds = await search_byok_api_seeds(trimmed, max_seeds=max_seeds, stealth=stealth)
    if len(api_seeds) >= min(max_seeds, 4):
        return api_seeds[:max_seeds]

    has_ea = bool(EAST_ASIAN_RE.search(trimmed))
    simp = to_simplified_cjk(trimmed)
    q_tokens = smart_tokenize(trimmed)

    # Scrapling AsyncFetcher uses real Chrome TLS/HTTP2 fingerprints!
    endpoints: list[tuple[str, dict[str, str], dict[str, str] | None]] = [
        ("https://www.bing.com/search", {"q": f"{trimmed} mp3", "count": "15"}, None),
        ("https://html.duckduckgo.com/html/", {"q": f"{trimmed} mp3"}, None),
    ]
    if has_ea:
        endpoints.append(
            ("https://www.so.com/s", {"q": f"{simp} mp3 下载"}, {"http": "", "https": ""})
        )

    def _looks_relevant(batch: list[WebSeed]) -> bool:
        if not batch:
            return False
        if not q_tokens:
            return True
        min_hits = 2 if len(q_tokens) >= 2 else 1
        for item in batch:
            hay = normalize_for_match(f"{item.anchor_text} {item.url}")
            hits = sum(1 for tok in q_tokens if contains_term_strict(hay, tok))
            if hits >= min_hits or (hits >= 1 and re.search(r"/(?:song|music|mp3|play|track|gequ)", item.url, re.I)):
                return True
        return False

    async def _fetch_engine(ep: str, params: dict[str, str], proxies: dict[str, str] | None) -> list[WebSeed]:
        try:
            resp, body, _ = await fetch_with_stealth_fallback(
                ep,
                stealth=stealth,
                params=params,
                headers={"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
                timeout=7.5,
                proxies=proxies,
            )
            final_url = str(getattr(resp, "url", ep) or ep)
            if getattr(resp, "status", 0) != 200:
                return []
            if not body or is_challenge_page(final_url, body):
                return []

            batch: list[WebSeed] = []
            local_seen: set[str] = set()

            def _push(raw_href: str, raw_text: str) -> None:
                resolved = _decode_search_redirect(raw_href, ep)
                if not resolved.startswith(("http://", "https://")):
                    return
                if resolved in local_seen or is_blocked_crawl_url(resolved):
                    return
                if re.search(r"so\.com|360\.cn|360\.com|360kan\.com", resolved, re.I):
                    return
                local_seen.add(resolved)
                txt = re.sub(r"\s+", " ", decode_html_entities(re.sub(r"<[^>]+>", " ", raw_text or ""))).strip()[:120]
                batch.append(WebSeed(url=resolved, anchor_text=txt, score=120))

            # Use Scrapling's fast CSS selectors for Bing / 360 / DDG!
            if "bing.com" in ep:
                for block in resp.css("li.b_algo"):
                    a = block.css("h2 a")
                    link_el = a[0] if a else (block.css("a")[0] if block.css("a") else None)
                    if link_el is not None:
                        _push(link_el.attrib.get("href", ""), link_el.text or "")
            elif "so.com" in ep:
                for h3 in resp.css("h3.res-title"):
                    a = h3.css("a")
                    if a:
                        href = a[0].attrib.get("data-mdurl") or a[0].attrib.get("href") or ""
                        _push(href, h3.get_all_text() if hasattr(h3, "get_all_text") else (a[0].text or ""))
            else:
                for a in resp.css("a.result__a"):
                    _push(a.attrib.get("href", ""), a.text or "")
                if not batch:
                    for m in ANCHOR_RE.finditer(body):
                        _push(m.group(1), m.group(2))

            return batch if _looks_relevant(batch) else []
        except Exception:
            return []

    batches = await asyncio.gather(*(_fetch_engine(ep, p, prx) for ep, p, prx in endpoints))
    seeds: list[WebSeed] = list(api_seeds)
    seen = {s.url for s in seeds}
    for b in batches:
        for item in b:
            if item.url not in seen:
                seen.add(item.url)
                seeds.append(item)
                if len(seeds) >= max_seeds:
                    return seeds

    # Warm persistent browser fallback when HTTP Bing/DDG return < 2 seeds (reuses warm Playwright Chrome context!)
    if len(seeds) < 2 and sniffer is not None:
        from urllib.parse import urlencode

        bing_url = f"https://www.bing.com/search?{urlencode({'q': f'{trimmed} mp3', 'count': '15'})}"
        dom = await sniffer.fetch_rendered_html(bing_url, timeout_ms=9000)
        if dom and not is_challenge_page(bing_url, dom):
            from scrapling.parser import Selector

            sel = Selector(dom)
            fb_batch: list[WebSeed] = []
            for block in sel.css("li.b_algo"):
                a = block.css("h2 a")
                link_el = a[0] if a else (block.css("a")[0] if block.css("a") else None)
                if link_el is not None:
                    resolved = _decode_search_redirect(link_el.attrib.get("href", ""), bing_url)
                    if resolved.startswith(("http://", "https://")) and resolved not in seen and not is_blocked_crawl_url(resolved):
                        txt = re.sub(r"\s+", " ", decode_html_entities(link_el.text or "")).strip()[:120]
                        fb_batch.append(WebSeed(url=resolved, anchor_text=txt, score=120))
            if _looks_relevant(fb_batch):
                for item in fb_batch:
                    if item.url not in seen:
                        seen.add(item.url)
                        seeds.append(item)
                        if len(seeds) >= max_seeds:
                            break
    return seeds


# ---------------------------------------------------------------------------
# Persistent Dynamic Browser Session + Network Media Sniffer (Playwright)
# ---------------------------------------------------------------------------


class DynamicAudioSniffer:
    """Reuses a single warm headless Chrome context to capture JS-loaded audio streams
    directly from network responses (`Content-Type: audio/*` or audio URL extensions).
    Cleanly skips any CAPTCHA/Turnstile/anti-bot challenge pages.
    """

    def __init__(self) -> None:
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._lock = asyncio.Lock()
        self._unavailable = False

    async def _ensure_context(self) -> Any:
        if self._unavailable:
            return None
        async with self._lock:
            if self._context is not None:
                return self._context
            try:
                from playwright.async_api import async_playwright

                self._pw = await async_playwright().start()
                launch_kwargs: dict[str, Any] = {
                    "headless": True,
                    "args": ["--disable-gpu", "--no-first-run", "--disable-extensions"],
                }
                # Prefer system-installed Google Chrome to avoid needing 400MB browser download
                try:
                    self._browser = await self._pw.chromium.launch(channel="chrome", **launch_kwargs)
                except Exception:
                    self._browser = await self._pw.chromium.launch(**launch_kwargs)
                self._context = await self._browser.new_context(
                    user_agent=CRAWL_BROWSER_UA,
                    locale="zh-CN",
                )
                return self._context
            except Exception:
                self._unavailable = True
                return None

    async def fetch_rendered_html(self, url: str, *, timeout_ms: int = 9000) -> str:
        ctx = await self._ensure_context()
        if ctx is None:
            return ""
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if is_challenge_page(page.url or ""):
                return ""
            await page.wait_for_timeout(800)
            html_text = await page.content()
            if not html_text or is_challenge_page(page.url or "", html_text):
                return ""
            return html_text
        except Exception:
            return ""
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def sniff_page(
        self,
        url: str,
        *,
        query_tokens: list[str],
        anchor_hint: str = "",
        timeout_ms: int = 10_000,
    ) -> tuple[list[Track], list[WebSeed]]:
        ctx = await self._ensure_context()
        if ctx is None:
            return [], []

        sniffed_urls: list[tuple[str, str | None, int | None]] = []
        seen_sniff: set[str] = set()
        page = await ctx.new_page()

        def _on_response(resp: Any) -> None:
            try:
                r_url = str(resp.url or "")
                if not r_url.startswith(("http://", "https://")) or r_url in seen_sniff:
                    return
                if resp.status not in (200, 206):
                    return
                headers = resp.headers or {}
                ct = str(headers.get("content-type") or "").lower().split(";")[0].strip()
                is_aud = ct.startswith("audio/") or ct in (
                    "application/ogg",
                    "application/vnd.apple.mpegurl",
                    "application/x-mpegurl",
                ) or bool(re.search(r"\.(?:mp3|m4a|ogg|opus|flac|wav|aac|m3u8)(?:\?|$)", r_url, re.I))
                if not is_aud or ct.startswith(("text/html", "application/json", "image/")):
                    return
                cl_raw = headers.get("content-length")
                fsize = int(cl_raw) if (cl_raw and str(cl_raw).isdigit()) else None
                seen_sniff.add(r_url)
                sniffed_urls.append((r_url, ct or "audio/mpeg", fsize))
            except Exception:
                pass

        page.on("response", _on_response)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            final_url = page.url or url
            if is_challenge_page(final_url):
                return [], []
            html_text = await page.content()
            if not html_text or is_challenge_page(final_url, html_text):
                return [], []

            # Give JS players ~1.8s to fire their initial audio/XHR requests (or click obvious play button)
            await page.wait_for_timeout(1200)
            if not sniffed_urls:
                for sel in (".aplayer-play", "button[aria-label*='Play' i]", ".play-btn", "#play", ".btn-play"):
                    try:
                        loc = page.locator(sel).first
                        if await loc.count() > 0 and await loc.is_visible():
                            await loc.click(timeout=1200)
                            await page.wait_for_timeout(1500)
                            if sniffed_urls:
                                break
                    except Exception:
                        pass

            html_text = await page.content()
            extracted_tracks, next_links = await extract_audio_and_links_from_html(
                final_url, html_text, query_tokens=query_tokens, anchor_hint=anchor_hint
            )
            title, artist = parse_crawl_page_title_artist(html_text, anchor_hint or final_url)
            host = (urlparse(final_url).hostname or "").lower()

            for idx, (aud_url, ct, fsize) in enumerate(sniffed_urls):
                h = hashlib.sha1(aud_url.encode("utf-8")).hexdigest()[:10]
                t = Track(
                    id=f"dyn_{h}_{idx}",
                    title=title,
                    artist=artist,
                    album="Web Audio Discovery",
                    genre="Music",
                    audio_url=aud_url,
                    file_size_bytes=fsize,
                    content_type=ct,
                    source_name=f"{host} (Dynamic)" if host else "Dynamic Sniffer",
                    source_page_url=final_url,
                )
                if not is_non_music_track(t):
                    extracted_tracks.insert(0, t)

            return extracted_tracks, next_links
        except Exception:
            return [], []
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def close(self) -> None:
        async with self._lock:
            for obj_name in ("_context", "_browser", "_pw"):
                obj = getattr(self, obj_name, None)
                if obj is not None:
                    try:
                        await obj.close() if obj_name != "_pw" else await obj.stop()
                    except Exception:
                        pass
                    setattr(self, obj_name, None)


# ---------------------------------------------------------------------------
# Best-First Multi-Hop Crawler (Scrapling AsyncFetcher + Dynamic Sniffer)
# ---------------------------------------------------------------------------


async def crawl_web_audio_pages(
    *,
    query: str,
    seeds: Iterable[WebSeed | str],
    max_hops: int = 3,
    max_pages: int = 16,
    soft_budget_sec: float = 22.0,
    enable_dynamic_sniff: bool = True,
    max_dynamic_pages: int = 4,
    sniffer: DynamicAudioSniffer | None = None,
    stealth: StealthFetcherBridge | None = None,
) -> tuple[list[Track], int, int]:
    query_tokens = smart_tokenize(query)
    queue: list[tuple[int, int, str, str | None, str]] = []
    visited: set[str] = set()

    for s in seeds:
        if isinstance(s, str):
            u, anchor, sc = s.strip(), query, 100
        else:
            u, anchor, sc = s.url.strip(), s.anchor_text or query, s.score
        if not u or u in visited or is_blocked_crawl_url(u):
            continue
        queue.append((sc, 0, u, None, anchor))

    all_candidates: list[Track] = []
    pages_crawled = 0
    dynamic_sniffed = 0
    started = time.monotonic()
    owns_sniffer = sniffer is None and enable_dynamic_sniff
    active_sniffer = sniffer or (DynamicAudioSniffer() if enable_dynamic_sniff else None)

    try:
        while queue and pages_crawled < max_pages and (time.monotonic() - started) < soft_budget_sec:
            queue.sort(key=lambda x: (-x[0], x[1]))
            batch: list[tuple[int, int, str, str | None, str]] = []
            while queue and len(batch) < 4 and pages_crawled + len(batch) < max_pages:
                item = queue.pop(0)
                if item[2] in visited:
                    continue
                visited.add(item[2])
                batch.append(item)
            if not batch:
                break

            async def _visit(item: tuple[int, int, str, str | None, str]) -> tuple[list[Track], list[WebSeed], int]:
                nonlocal pages_crawled, dynamic_sniffed
                _, depth, url, referer, anchor = item
                pages_crawled += 1
                resp, body, used_stealth = await fetch_with_stealth_fallback(
                    url,
                    stealth=stealth,
                    timeout=8.0,
                    proxies=_proxies_for_url(url),
                    headers={
                        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                        **({"Referer": referer} if referer else {}),
                    },
                )
                if resp is None:
                    return [], [], depth

                final_url = str(getattr(resp, "url", url))
                visited.add(final_url)
                headers = getattr(resp, "headers", None) or {}
                ct = str(headers.get("content-type") or headers.get("Content-Type") or "").lower()

                if ct.startswith("audio/") or ct == "application/ogg":
                    host = (urlparse(final_url).hostname or "Web").lower()
                    h = hashlib.sha1(final_url.encode("utf-8")).hexdigest()[:10]
                    cl = headers.get("content-length") or headers.get("Content-Length")
                    t = Track(
                        id=f"crawl_direct_{h}",
                        title=clean_track_title(anchor or query),
                        artist="Unknown Artist",
                        album="Web Audio Discovery",
                        genre="Music",
                        audio_url=final_url,
                        file_size_bytes=int(cl) if (cl and str(cl).isdigit()) else None,
                        source_name=host,
                        source_page_url=referer or final_url,
                    )
                    return [t], [], depth

                if getattr(resp, "status", 0) != 200 or is_challenge_page(final_url):
                    return [], [], depth
                if not any(tok in ct for tok in ("html", "xml", "text/")):
                    return [], [], depth

                html_text = body or _decode_response_text(resp)
                if not html_text or is_challenge_page(final_url, html_text):
                    return [], [], depth

                cands, nexts = await extract_audio_and_links_from_html(
                    final_url, html_text, query_tokens=query_tokens, anchor_hint=anchor
                )

                # Persistent Dynamic Browser Network Sniffer fallback for JS-rendered music player pages!
                if (
                    not cands
                    and not used_stealth
                    and active_sniffer is not None
                    and dynamic_sniffed < max_dynamic_pages
                    and depth <= 1
                    and re.search(r"/(?:song|music|play|mp3|track|listen|album|ting|m/\d)", final_url, re.I)
                ):
                    dynamic_sniffed += 1
                    dyn_cands, dyn_nexts = await active_sniffer.sniff_page(
                        final_url, query_tokens=query_tokens, anchor_hint=anchor
                    )
                    if dyn_cands or len(dyn_nexts) > len(nexts):
                        return dyn_cands, dyn_nexts, depth

                return cands, nexts, depth

            results = await asyncio.gather(*(_visit(it) for it in batch))
            for idx, (cands, nexts, depth) in enumerate(results):
                all_candidates.extend(cands)
                if depth + 1 < max_hops:
                    parent_url = batch[idx][2]
                    for nl in nexts:
                        if nl.url not in visited:
                            queue.append((nl.score, depth + 1, nl.url, parent_url, nl.anchor_text))
    finally:
        if owns_sniffer and active_sniffer is not None:
            await active_sniffer.close()

    return all_candidates, pages_crawled, dynamic_sniffed
