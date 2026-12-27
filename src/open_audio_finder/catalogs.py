"""Bundled seed catalog, keyless metadata expanders (iTunes/Deezer/Wikipedia/LRCLIB),
and open public audio catalog connectors (Internet Archive, Audius, HearThis.at,
Wikimedia Commons, Radio Browser).
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, urlparse

import httpx

from . import APP_NAME, USER_AGENT
from .intelligence import (
    CJK_GENRE_TO_RADIO_TAG,
    EAST_ASIAN_RE,
    HANGUL_RE,
    HANZI_RE,
    KANA_RE,
    NON_MUSIC_TEXT_RE,
    STRICT_CATALOG_SPOKEN_RE,
    clean_track_title,
    contains_term_strict,
    fold_latin_and_clean_connectors,
    is_karaoke_or_tribute_metadata,
    is_non_music_track,
    lookup_builtin_artist_aliases,
    lookup_builtin_title_aliases,
    normalize_for_match,
    normalize_uploader_track,
    parse_query_entities,
    query_requests_spoken_word,
    score_track_for_intent,
    slugify,
    smart_tokenize,
    to_simplified_cjk,
    to_traditional_cjk,
)
from .models import Track

DEFAULT_SEED_PATH = Path(__file__).resolve().parent / "data" / "seed_catalog.json.gz"

ARCHIVE_MUSIC_EXCLUSIONS = (
    "-collection:(librivoxaudio OR audio_bookspoetry OR podcasts OR oldtimeradio OR "
    "newsandpublicaffairs OR audio_religion OR audio_tech OR audio_foreign OR "
    "audio_news OR radioprograms) "
    'AND -creator:("Voice of America" OR VOA) '
    'AND -title:(VOA OR "Voice of America" OR "Special English" OR podcast OR audiobook OR lecture OR sermon)'
)


@dataclass
class _SeedEntry:
    track: Track
    title_norm: str
    artist_norm: str
    album_norm: str
    source_host: str


_SEED_CACHE: dict[Path, list[_SeedEntry]] = {}
_ARCHIVE_META_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ARCHIVE_SEM = asyncio.Semaphore(3)
_ARCHIVE_LAST_TS = 0.0
_ARCHIVE_LOCK = asyncio.Lock()


async def _fetch_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 9.0,
    headers: dict[str, str] | None = None,
) -> Any:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    try:
        resp = await client.get(url, params=params, headers=req_headers, timeout=timeout)
        if resp.status_code != 200:
            return None
        return resp.json()
    except Exception:
        return None


async def _fetch_archive_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 9.0,
) -> Any:
    global _ARCHIVE_LAST_TS
    async with _ARCHIVE_SEM:
        async with _ARCHIVE_LOCK:
            wait = max(0.0, 0.15 - (time.monotonic() - _ARCHIVE_LAST_TS))
            if wait > 0:
                await asyncio.sleep(wait)
            _ARCHIVE_LAST_TS = time.monotonic()
        data = await _fetch_json(client, url, params=params, timeout=timeout)
        if data is not None:
            return data
        await asyncio.sleep(0.4)
        return await _fetch_json(client, url, params=params, timeout=timeout)


# ---------------------------------------------------------------------------
# Bundled Seed Catalog
# ---------------------------------------------------------------------------


def clear_seed_cache() -> None:
    _SEED_CACHE.clear()


def load_seed_catalog(seed_path: Path | None = None) -> list[_SeedEntry]:
    if seed_path is None:
        from .updater import resolve_active_seed_path

        resolved, _ = resolve_active_seed_path(None)
    else:
        resolved = seed_path.resolve()
    if resolved in _SEED_CACHE:
        return _SEED_CACHE[resolved]
    if not resolved.exists():
        return []
    try:
        with gzip.open(resolved, "rt", encoding="utf-8") as fh:
            decoded = json.load(fh)
    except Exception:
        return []

    rows = decoded if isinstance(decoded, list) else decoded.get("items", [])
    indexed: list[_SeedEntry] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        audio_url = str(row.get("directAudioUrl") or row.get("url") or "").strip()
        if not audio_url.startswith(("http://", "https://")):
            continue
        title = str(row.get("title") or "").strip()
        artist = str(row.get("artist") or "").strip()
        album = str(row.get("album") or "").strip()
        source_host = str(row.get("sourceHost") or "").strip() or (urlparse(audio_url).hostname or "seed")
        mirrors = [
            u for u in (row.get("mirrorAudioUrls") or []) if isinstance(u, str) and u.startswith(("http://", "https://"))
        ]
        dur = row.get("durationMs")
        size = row.get("fileSizeBytes")
        track = Track(
            id=f"seed_{i}_{slugify(title)[:18]}",
            title=clean_track_title(title) or title or "Seed Track",
            artist=artist or "Unknown Artist",
            album=album or "Curated Seed Catalog",
            audio_url=audio_url,
            mirror_audio_urls=mirrors,
            cover_url=row.get("coverUrl") or None,
            duration_ms=int(dur) if isinstance(dur, (int, float)) and dur > 0 else None,
            file_size_bytes=int(size) if isinstance(size, (int, float)) and size > 0 else None,
            source_name=f"Seed Catalog · {source_host}",
            source_page_url=row.get("url") if row.get("url") and row.get("url") != audio_url else None,
            from_seed=True,
        )
        indexed.append(
            _SeedEntry(
                track=track,
                title_norm=normalize_for_match(title),
                artist_norm=normalize_for_match(artist),
                album_norm=normalize_for_match(album),
                source_host=source_host,
            )
        )
    _SEED_CACHE[resolved] = indexed
    return indexed


def search_seed_catalog(
    raw_query: str,
    *,
    intent: str = "auto",
    limit: int = 20,
    aliases: Iterable[str] = (),
    title_aliases: Iterable[str] = (),
    detected_artist: str = "",
    artist_split_ambiguous: bool | None = None,
    collab_artists: Iterable[str] = (),
    detected_title: str = "",
    detected_album: str = "",
    expanded_track_titles: Iterable[str] = (),
    allow_covers: bool = False,
    allow_previews: bool = False,
    seed_path: Path | None = None,
) -> list[Track]:
    entries = load_seed_catalog(seed_path)
    if not entries:
        return []
    q_norm = normalize_for_match(raw_query)
    if len(q_norm) < (1 if EAST_ASIAN_RE.search(raw_query or "") else 2):
        return []

    eff_intent = "song" if intent == "auto" else intent
    entities = parse_query_entities(raw_query, eff_intent)
    eff_artist = detected_artist or entities.detected_artist
    eff_ambig = entities.artist_split_ambiguous if artist_split_ambiguous is None else artist_split_ambiguous
    eff_collab = list(collab_artists) or entities.collab_artists
    eff_title = detected_title or entities.detected_title
    eff_album = detected_album or entities.detected_album
    eff_aliases = list(dict.fromkeys([*aliases, *entities.artist_aliases]))
    eff_title_aliases = list(dict.fromkeys([*title_aliases, *entities.title_aliases]))
    exp_titles = list(expanded_track_titles)

    tokens = smart_tokenize(raw_query)
    alias_norms = [normalize_for_match(a) for a in eff_aliases if len(normalize_for_match(a)) >= 2]
    if not tokens and not alias_norms:
        return []

    scored: list[tuple[int, int, Track]] = []
    for e in entries:
        pre_hay = f"{e.artist_norm} {e.title_norm} {e.album_norm}"
        if not (
            any(contains_term_strict(pre_hay, t) for t in tokens)
            or any(contains_term_strict(pre_hay, a) for a in alias_norms)
            or any(contains_term_strict(pre_hay, ta) for ta in eff_title_aliases)
            or any(contains_term_strict(e.title_norm, et) for et in exp_titles)
        ):
            continue

        norm_track = normalize_uploader_track(e.track, user_query=raw_query)
        res = score_track_for_intent(
            norm_track,
            query=raw_query,
            intent=eff_intent,
            detected_artist=eff_artist,
            artist_split_ambiguous=eff_ambig,
            collab_artists=eff_collab,
            detected_title=eff_title,
            detected_album=eff_album,
            aliases=eff_aliases,
            title_aliases=eff_title_aliases,
            expanded_track_titles=exp_titles,
            allow_previews=allow_previews,
            allow_covers=allow_covers,
        )
        if not res.accepted:
            continue
        scored.append((res.score, res.relevance, norm_track))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    seen: set[str] = set()
    out: list[Track] = []
    for _, rel, t in scored:
        key = f"{normalize_for_match(t.title)}|{normalize_for_match(t.artist)}"
        if key in seen:
            continue
        seen.add(key)
        t.seed_score = rel
        out.append(t)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Keyless Metadata Expanders (iTunes, Deezer, Wikipedia, LRCLIB)
# ---------------------------------------------------------------------------


async def expand_artist_itunes(
    client: httpx.AsyncClient,
    artist: str,
    *,
    limit: int = 10,
) -> tuple[list[str], list[str]]:
    trimmed = (artist or "").strip()
    if not trimmed:
        return [], []
    has_hanzi = bool(HANZI_RE.search(trimmed))
    has_kana = bool(KANA_RE.search(trimmed))
    has_hangul = bool(HANGUL_RE.search(trimmed))
    simp = to_simplified_cjk(trimmed) if has_hanzi else trimmed
    trad = to_traditional_cjk(trimmed) if has_hanzi else trimmed

    if has_kana:
        stores = [("jp", trimmed), ("us", trimmed)]
    elif has_hangul:
        stores = [("kr", trimmed), ("us", trimmed)]
    elif has_hanzi:
        stores = [("tw", trad), ("cn", simp)]
    else:
        stores = [("us", trimmed)]

    async def _fetch_store(country: str, term: str) -> list[dict[str, Any]]:
        data = await _fetch_json(
            client,
            "https://itunes.apple.com/search",
            params={
                "term": term,
                "media": "music",
                "entity": "song",
                "country": country,
                "limit": str(min(40, limit * 3)),
            },
        )
        return data.get("results", []) if isinstance(data, dict) else []

    batches = await asyncio.gather(*(_fetch_store(c, t) for c, t in stores))
    rows = [r for b in batches for r in b]
    if not rows and has_hanzi:
        rows = await _fetch_store("us", simp)

    builtin = lookup_builtin_artist_aliases(trimmed)
    allowed = [normalize_for_match(s) for s in (trimmed, simp, trad, *builtin) if normalize_for_match(s)]
    for part in re.split(r"\s+(?:and|featuring|feat\.?|ft\.?|&|x)\s+", trimmed, flags=re.I):
        pn = normalize_for_match(part)
        if len(pn) >= 2 and pn not in allowed:
            allowed.append(pn)

    seen_titles: set[str] = set()
    song_titles: list[str] = []
    aliases: list[str] = list(builtin)
    norm_target = normalize_for_match(trimmed)

    for r in rows:
        raw_title = str(r.get("trackName") or "").strip()
        raw_artist = str(r.get("artistName") or "").strip()
        if not raw_title or not raw_artist:
            continue
        if is_karaoke_or_tribute_metadata(f"{raw_artist} {raw_title}"):
            continue
        if re.search(r"伴奏|演奏版|instrumental|karaoke|カラオケ|ガイド無し|no guide melody", f"{raw_artist} {raw_title}", re.I):
            continue

        art_norm = normalize_for_match(raw_artist)
        matches_target = any(contains_term_strict(art_norm, n) for n in allowed) or (
            len(art_norm) >= 2 and any(contains_term_strict(n, art_norm) for n in allowed)
        )
        if not matches_target:
            is_cross = (
                not builtin
                and (has_hanzi or has_kana or has_hangul)
                and bool(re.fullmatch(r"[A-Za-z0-9\s.&'-]{2,40}", raw_artist))
                and "," not in raw_artist
            )
            if not is_cross:
                continue
            cnt = sum(1 for x in rows if str(x.get("artistName") or "").strip().lower() == raw_artist.lower())
            if cnt < max(4, int(len(rows) * 0.4)):
                continue

        if (
            art_norm != norm_target
            and "," not in raw_artist
            and "&" not in raw_artist
            and raw_artist not in aliases
        ):
            aliases.append(raw_artist)

        base = re.sub(r"\s*[\(\[（【][^)\]）】]*[\)\]）】]", "", raw_title).strip() or raw_title
        key = normalize_for_match(base)
        if key and key not in seen_titles:
            seen_titles.add(key)
            song_titles.append(base)
            if len(song_titles) >= limit:
                break

    return song_titles, aliases[:4]


async def expand_album_itunes(
    client: httpx.AsyncClient,
    query: str,
    *,
    artist_hint: str = "",
    album_hint: str = "",
    limit: int = 14,
) -> tuple[str, str, list[tuple[str, str]]]:
    trimmed = (query or "").strip()
    if not trimmed:
        return "", "", []
    has_hanzi = bool(HANZI_RE.search(trimmed))
    has_kana = bool(KANA_RE.search(trimmed))
    has_hangul = bool(HANGUL_RE.search(trimmed))
    simp = to_simplified_cjk(trimmed) if has_hanzi else trimmed
    trad = to_traditional_cjk(trimmed) if has_hanzi else trimmed

    if has_kana:
        stores = [("jp", trimmed), ("us", trimmed)]
    elif has_hangul:
        stores = [("kr", trimmed), ("us", trimmed)]
    elif has_hanzi:
        stores = [("tw", trad), ("cn", simp)]
    else:
        stores = [("us", trimmed), ("mx", trimmed)]

    async def _search_store(country: str, term: str) -> list[tuple[dict[str, Any], str]]:
        data = await _fetch_json(
            client,
            "https://itunes.apple.com/search",
            params={"term": term, "media": "music", "entity": "album", "country": country, "limit": "10"},
        )
        rows = data.get("results", []) if isinstance(data, dict) else []
        return [(a, country) for a in rows if isinstance(a, dict)]

    batches = await asyncio.gather(*(_search_store(c, t) for c, t in stores))
    all_matches = [item for b in batches for item in b]
    if not all_matches and has_hanzi:
        all_matches = await _search_store("us", simp)
    if not all_matches:
        return "", "", []

    artist_needles = [
        normalize_for_match(s)
        for s in (artist_hint, *(lookup_builtin_artist_aliases(artist_hint) if artist_hint else ()))
        if normalize_for_match(s)
    ]
    album_hint_norm = normalize_for_match(album_hint)

    best_album: dict[str, Any] | None = None
    best_country = stores[0][0]
    best_score = -100

    for alb, country in all_matches:
        col_name = str(alb.get("collectionName") or "").strip()
        art_name = str(alb.get("artistName") or "").strip()
        track_count = int(alb.get("trackCount") or 0)
        if not col_name or not alb.get("collectionId"):
            continue
        if is_karaoke_or_tribute_metadata(f"{art_name} {col_name}"):
            continue

        col_norm = normalize_for_match(col_name)
        art_norm = normalize_for_match(art_name)
        col_base = normalize_for_match(re.sub(r"\s*[\(\[（【][^)\]）】]*[\)\]）】]", "", col_name).strip())

        sc = 0
        if artist_needles:
            if any(art_norm == n for n in artist_needles):
                sc += 65
            elif any(contains_term_strict(art_norm, n) or contains_term_strict(n, art_norm) for n in artist_needles):
                sc += 45
            else:
                sc -= 60
        if album_hint_norm:
            if col_base == album_hint_norm or col_norm == album_hint_norm:
                sc += 55
            elif contains_term_strict(col_base, album_hint_norm) or contains_term_strict(col_norm, album_hint_norm):
                sc += 32
        if track_count >= 5:
            sc += 20
        elif track_count <= 2 or "single" in col_norm:
            sc -= 20
        if re.search(r"伴奏|吹奏|儿歌|karaoke|tribute|instrumental|remix|lullaby", f"{art_name} {col_name}", re.I):
            sc -= 60

        if sc > best_score:
            best_score = sc
            best_album = alb
            best_country = country

    if not best_album or best_score < 15:
        return "", "", []

    track_data = await _fetch_json(
        client,
        "https://itunes.apple.com/lookup",
        params={"id": str(best_album["collectionId"]), "entity": "song", "country": best_country},
    )
    items = track_data.get("results", []) if isinstance(track_data, dict) else []
    seen: set[str] = set()
    tracks: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("wrapperType") != "track":
            continue
        raw_title = str(item.get("trackName") or "").strip()
        if not raw_title or re.search(r"伴奏|演奏版|instrumental|karaoke|カラオケ|no guide melody", raw_title, re.I):
            continue
        clean_title = re.sub(r"\s*[\(\[（【][^)\]）】]*[\)\]）】]", "", raw_title).strip() or raw_title
        k = normalize_for_match(clean_title)
        if not k or k in seen:
            continue
        seen.add(k)
        tracks.append((clean_title, str(item.get("artistName") or best_album.get("artistName") or "").strip()))
        if len(tracks) >= limit:
            break

    alb_name = re.sub(r"\s*[\(\[（【][^)\]）】]*[\)\]）】]", "", str(best_album.get("collectionName") or "")).strip()
    alb_artist = str(best_album.get("artistName") or "").strip()
    return alb_name, alb_artist, tracks


async def lookup_lyrics_lrclib(client: httpx.AsyncClient, query: str) -> list[dict[str, str]]:
    trimmed = (query or "").strip()
    if not trimmed:
        return []
    data = await _fetch_json(client, "https://lrclib.net/api/search", params={"q": trimmed}, timeout=6.0)
    if not isinstance(data, list):
        return []
    out: list[dict[str, str]] = []
    for item in data[:5]:
        if isinstance(item, dict) and item.get("trackName"):
            out.append(
                {
                    "trackName": str(item.get("trackName") or "").strip(),
                    "artistName": str(item.get("artistName") or "").strip(),
                    "albumName": str(item.get("albumName") or "").strip(),
                }
            )
    return out


async def resolve_wikipedia_native_alias(client: httpx.AsyncClient, query: str) -> list[str]:
    clean = (query or "").strip()
    if not clean:
        return []
    out: list[str] = []
    has_kana_kanji = bool(KANA_RE.search(clean) or HANZI_RE.search(clean))
    has_hangul = bool(HANGUL_RE.search(clean))
    looks_rom_ko = (
        not has_kana_kanji
        and not has_hangul
        and bool(re.match(r"^[A-Z][a-z]{1,12}\s+[A-Z][a-z]{1,12}-[a-z]{1,12}", clean))
    )

    async def _try_wiki(host: str, title: str, lang: str) -> None:
        data = await _fetch_json(
            client,
            f"https://{host}/w/api.php",
            params={
                "action": "query",
                "titles": title,
                "redirects": "1",
                "prop": "langlinks",
                "lllang": lang,
                "format": "json",
            },
            timeout=5.0,
        )
        pages = data.get("query", {}).get("pages", {}) if isinstance(data, dict) else {}
        if isinstance(pages, dict):
            for p in pages.values():
                lls = p.get("langlinks") if isinstance(p, dict) else None
                if lls and isinstance(lls, list) and isinstance(lls[0], dict):
                    raw_val = str(lls[0].get("*") or "").strip()
                    stripped = re.sub(r"\s*\([^)]*\)\s*$", "", raw_val).strip()
                    if stripped and stripped.lower() != clean.lower() and stripped not in out:
                        out.append(stripped)

    if looks_rom_ko:
        m = re.match(r"^([A-Z][a-z]{1,12}\s+[A-Z][a-z]{1,12}-[a-z]{1,12})", clean)
        await _try_wiki("en.wikipedia.org", m.group(1) if m else clean, "ko")
    elif has_kana_kanji:
        await _try_wiki("ja.wikipedia.org", clean.split()[0], "en")
    elif has_hangul:
        await _try_wiki("ko.wikipedia.org", " ".join(clean.split()[:2]), "en")
    return out


async def resolve_cross_script_aliases(
    client: httpx.AsyncClient,
    query: str,
    *,
    is_artist: bool = False,
) -> list[str]:
    clean = (query or "").strip()
    if not clean:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = (val or "").strip()
        if not v or v.lower() == clean.lower() or is_karaoke_or_tribute_metadata(v):
            return
        if v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)

    has_east_asian = bool(EAST_ASIAN_RE.search(clean))
    builtin_artists = lookup_builtin_artist_aliases(clean)
    builtin_titles = lookup_builtin_title_aliases(clean)

    if is_artist:
        for a in builtin_artists:
            _add(a)
        if builtin_artists:
            return out[:4]
    else:
        en_art = next((a for a in builtin_artists if re.fullmatch(r"[A-Za-z0-9\s.&'-]+", a)), "")
        en_tit = next((t for t in builtin_titles if re.fullmatch(r"[A-Za-z0-9\s.&'-]+", t)), "")
        if en_art and en_tit:
            _add(f"{en_art} {en_tit}")
        elif en_tit:
            _add(en_tit)
        if not has_east_asian:
            return out[:3]

    allowed_norm = [normalize_for_match(s) for s in (clean.split()[0], *builtin_artists) if len(normalize_for_match(s)) >= 2]
    ascii_re = re.compile(r"[A-Za-z]{2,}")

    async def _wiki() -> None:
        if is_artist:
            for wa in await resolve_wikipedia_native_alias(client, clean):
                _add(wa)

    async def _itunes() -> None:
        data = await _fetch_json(
            client,
            "https://itunes.apple.com/search",
            params={
                "term": clean,
                "media": "music",
                "entity": "musicArtist" if is_artist else "song",
                "country": "us",
                "limit": "5",
            },
            timeout=6.0,
        )
        for r in (data.get("results", []) if isinstance(data, dict) else []):
            a = str(r.get("artistName") or "").strip()
            t = re.sub(r"\s*[\(\[（【][^)\]）】]*[\)\]）】]", "", str(r.get("trackName") or "")).strip()
            if is_karaoke_or_tribute_metadata(f"{a} {t}"):
                continue
            if is_artist and ascii_re.search(a) and "karaoke" not in a.lower():
                _add(a)
            elif not is_artist and ascii_re.search(t) and ascii_re.search(a):
                if builtin_artists and not any(
                    contains_term_strict(normalize_for_match(a), an) or contains_term_strict(an, normalize_for_match(a))
                    for an in allowed_norm
                ):
                    continue
                _add(f"{a} {t}")

    async def _deezer() -> None:
        ep = "search/artist" if is_artist else "search"
        data = await _fetch_json(client, f"https://api.deezer.com/{ep}", params={"q": clean, "limit": "4"}, timeout=6.0)
        for r in (data.get("data", []) if isinstance(data, dict) else []):
            if is_artist:
                name = str(r.get("name") or "").strip()
                if ascii_re.search(name):
                    _add(name)
            else:
                t = re.sub(r"\s*[\(\[（【][^)\]）】]*[\)\]）】]", "", str(r.get("title") or "")).strip()
                a = str((r.get("artist") or {}).get("name") or "").strip()
                if ascii_re.search(t) and ascii_re.search(a):
                    if builtin_artists and not any(
                        contains_term_strict(normalize_for_match(a), an) or contains_term_strict(an, normalize_for_match(a))
                        for an in allowed_norm
                    ):
                        continue
                    _add(f"{a} {t}")

    await asyncio.gather(_wiki(), _itunes(), _deezer())
    return out[:4]


# ---------------------------------------------------------------------------
# Keyless Open Public Audio Catalogs
# ---------------------------------------------------------------------------


def _stringify(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        return " ".join(str(x) for x in val)
    return str(val)


async def search_internet_archive(
    client: httpx.AsyncClient,
    query: str,
    *,
    limit: int = 7,
    page: int = 1,
    max_tracks_per_item: int = 5,
    enable_discography_fallback: bool = True,
    detected_artist: str = "",
    detected_title: str = "",
    artist_aliases: Iterable[str] = (),
    title_aliases: Iterable[str] = (),
) -> list[Track]:
    sanitized = fold_latin_and_clean_connectors(re.sub(r'["\\]', " ", str(query or "")))
    if not sanitized:
        return []
    want_spoken = query_requests_spoken_word(sanitized)
    tokens = [t for t in sanitized.split() if (len(t) >= 1 if EAST_ASIAN_RE.search(t) else len(t) >= 2)]
    and_expr = " AND ".join(f'"{t}"' for t in tokens) if len(tokens) >= 2 else f'"{sanitized}"'

    async def _fetch_docs(q_expr: str, rows: int = max(10, limit * 2)) -> list[dict[str, Any]]:
        data = await _fetch_archive_json(
            client,
            "https://archive.org/advancedsearch.php",
            params={
                "q": q_expr,
                "fl[]": "identifier,title,creator,subject,collection",
                "rows": str(rows),
                "page": str(max(1, page)),
                "output": "json",
            },
        )
        raw_docs = (data.get("response", {}).get("docs", []) if isinstance(data, dict) else [])
        out_docs: list[dict[str, Any]] = []
        for d in raw_docs:
            ident = str(d.get("identifier") or "").strip()
            if not ident:
                continue
            if not want_spoken:
                meta = " ".join(
                    [
                        ident,
                        _stringify(d.get("title")),
                        _stringify(d.get("creator")),
                        _stringify(d.get("subject")),
                        _stringify(d.get("collection")),
                    ]
                )
                if NON_MUSIC_TEXT_RE.search(meta) or STRICT_CATALOG_SPOKEN_RE.search(meta):
                    continue
            out_docs.append(d)
        return out_docs

    docs: list[dict[str, Any]] = []
    if len(tokens) >= 2:
        p_clauses = [f'("{sanitized}")', "mediatype:(audio)"]
        if not want_spoken:
            p_clauses.append(ARCHIVE_MUSIC_EXCLUSIONS)
        docs = await _fetch_docs(" AND ".join(p_clauses))

    seen_ids = {str(d.get("identifier") or "").strip() for d in docs}

    def _merge(extra: list[dict[str, Any]]) -> None:
        for d in extra:
            ident = str(d.get("identifier") or "").strip()
            if ident and ident not in seen_ids:
                seen_ids.add(ident)
                docs.append(d)

    if len(docs) < 3:
        a_clauses = [f"(title:({and_expr}) OR ({and_expr}))", "mediatype:(audio)"]
        if not want_spoken:
            a_clauses.append(ARCHIVE_MUSIC_EXCLUSIONS)
        _merge(await _fetch_docs(" AND ".join(a_clauses)))

    if enable_discography_fallback and (len(docs) < 5 or detected_title) and (detected_title or len(tokens) >= 2):
        fb_exprs: list[str] = []
        clean_title_q = fold_latin_and_clean_connectors(
            re.sub(r'["\\]', " ", detected_title or " ".join(tokens[1:]))
        ).strip()
        if len(clean_title_q) >= 2:
            fb_exprs.append(f'("{clean_title_q}")')
        art_qs = [
            fold_latin_and_clean_connectors(re.sub(r'["\\]', " ", a)).strip()
            for a in (detected_artist, *list(artist_aliases)[:2])
            if a
        ]
        art_qs = [a for a in dict.fromkeys(art_qs) if len(a) >= 2 or EAST_ASIAN_RE.search(a)]
        if art_qs and detected_title:
            or_art = " OR ".join(f'"{a}"' for a in art_qs[:3])
            fb_exprs.append(f"({or_art})")
        if fb_exprs:
            batches = await asyncio.gather(
                *(
                    _fetch_docs(
                        " AND ".join([expr, "mediatype:(audio)", *([ARCHIVE_MUSIC_EXCLUSIONS] if not want_spoken else [])]),
                        rows=14,
                    )
                    for expr in fb_exprs
                )
            )
            for b in batches:
                _merge(b)

    title_needles = [normalize_for_match(s) for s in (detected_title, *title_aliases) if len(normalize_for_match(s)) >= 2]
    artist_needles = [normalize_for_match(s) for s in (detected_artist, *artist_aliases) if normalize_for_match(s)]
    q_tokens = smart_tokenize(sanitized)

    async def _resolve_doc(doc: dict[str, Any]) -> list[Track]:
        ident = str(doc.get("identifier") or "").strip()
        cached = _ARCHIVE_META_CACHE.get(ident)
        if cached and (time.monotonic() - cached[0]) < 600.0:
            meta = cached[1]
        else:
            meta = await _fetch_archive_json(client, f"https://archive.org/metadata/{quote(ident, safe='')}", timeout=7.5)
            if isinstance(meta, dict):
                _ARCHIVE_META_CACHE[ident] = (time.monotonic(), meta)
                if len(_ARCHIVE_META_CACHE) > 400:
                    _ARCHIVE_META_CACHE.pop(next(iter(_ARCHIVE_META_CACHE)))
        if not isinstance(meta, dict):
            return []

        files = meta.get("files") if isinstance(meta.get("files"), list) else []
        meta_obj = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
        by_stem: dict[str, dict[str, Any]] = {}
        for f in files:
            if not isinstance(f, dict):
                continue
            name = str(f.get("name") or "").strip()
            low = name.lower()
            if not re.search(r"\.(?:mp3|ogg|m4a|flac)$", low):
                continue
            if "_64kb.mp3" in low or "sample" in low:
                continue
            try:
                len_sec = float(f.get("length")) if f.get("length") is not None else 0.0
            except (TypeError, ValueError):
                len_sec = 0.0
            if 0 < len_sec < 25:
                continue
            stem = re.sub(r"_vbr$", "", re.sub(r"\.(?:mp3|ogg|m4a|flac)$", "", low))
            existing = by_stem.get(stem)
            if existing is None or (low.endswith(".mp3") and not str(existing.get("name") or "").lower().endswith(".mp3")):
                by_stem[stem] = f
        if not by_stem:
            return []

        def _file_score(f: dict[str, Any]) -> int:
            hay = normalize_for_match(f"{f.get('name', '')} {f.get('title', '')} {f.get('artist', '')}")
            sc = 120 if any(contains_term_strict(hay, tn) for tn in title_needles) else 0
            for idx, tok in enumerate(q_tokens):
                if contains_term_strict(hay, tok):
                    sc += 35 if (idx == len(q_tokens) - 1 and len(q_tokens) >= 2) else 15
            return sc

        ranked_files = sorted(by_stem.values(), key=_file_score, reverse=True)
        raw_title_doc = doc.get("title")
        item_title = str(raw_title_doc[0] if isinstance(raw_title_doc, list) and raw_title_doc else raw_title_doc or ident)
        raw_creator_doc = doc.get("creator")
        raw_creator = str(raw_creator_doc[0] if isinstance(raw_creator_doc, list) and raw_creator_doc else raw_creator_doc or "")
        raw_subj = doc.get("subject")
        item_genre = str(raw_subj[0] if isinstance(raw_subj, list) and raw_subj else raw_subj or "Open Audio")
        desc_text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", _stringify(meta_obj.get("description")))).strip()
        extra_meta = [_stringify(doc.get("collection")), _stringify(doc.get("subject")), _stringify(meta_obj.get("collection")), desc_text]
        archive_ctx = f"{item_title} {raw_creator} {item_genre} {desc_text[:600]}".strip()
        ctx_norm = normalize_for_match(archive_ctx)
        desc_matches_artist = bool(not raw_creator and detected_artist and any(contains_term_strict(ctx_norm, an) for an in artist_needles))
        item_artist = raw_creator.strip() or (detected_artist if desc_matches_artist else "Internet Archive")

        multi = len(by_stem) > 1
        out_tracks: list[Track] = []
        for f in ranked_files[:max_tracks_per_item]:
            fname = str(f.get("name") or "")
            encoded_path = "/".join(quote(seg, safe="") for seg in fname.split("/"))
            audio_url = f"https://archive.org/download/{quote(ident, safe='')}/{encoded_path}"
            try:
                len_sec = float(f.get("length")) if f.get("length") is not None else 0.0
            except (TypeError, ValueError):
                len_sec = 0.0
            try:
                fsize = int(f.get("size")) if f.get("size") is not None else None
            except (TypeError, ValueError):
                fsize = None
            file_stem = re.sub(r"\.(?:mp3|ogg|m4a|flac)$", "", fname.split("/")[-1], flags=re.I).replace("_", " ").strip()
            t_title = str(f.get("title") or "").strip() or (file_stem if (multi and len(file_stem) >= 3) else item_title)
            t_artist = str(f.get("artist") or f.get("creator") or item_artist).strip() or "Internet Archive"
            track = normalize_uploader_track(
                Track(
                    id=f"ia_{ident}_{file_stem[:24]}",
                    title=clean_track_title(t_title) or t_title,
                    artist=t_artist,
                    album=str(f.get("album") or item_title).strip() or "Internet Archive",
                    genre=item_genre.strip(),
                    audio_url=audio_url,
                    cover_url=f"https://archive.org/services/img/{quote(ident, safe='')}",
                    duration_ms=int(round(len_sec * 1000)) if len_sec > 0 else None,
                    file_size_bytes=fsize if (fsize and fsize > 0) else None,
                    source_name="Internet Archive",
                    source_page_url=f"https://archive.org/details/{quote(ident, safe='')}",
                    archive_context=archive_ctx,
                ),
                user_query=sanitized,
            )
            if not is_non_music_track(track, user_query=sanitized, extra_metadata=extra_meta):
                out_tracks.append(track)
        return out_tracks

    cap = min(14, max(limit, 13 if (enable_discography_fallback and detected_title) else (9 if enable_discography_fallback else 4)))
    batches = await asyncio.gather(*(_resolve_doc(d) for d in docs[:cap]))
    return [t for b in batches for t in b]


async def search_audius(client: httpx.AsyncClient, query: str, *, limit: int = 10) -> list[Track]:
    clean = fold_latin_and_clean_connectors(query)
    if not clean:
        return []
    data = await _fetch_json(
        client,
        "https://api.audius.co/v1/tracks/search",
        params={"query": clean, "limit": str(max(1, min(25, limit))), "app_name": APP_NAME},
        timeout=8.0,
    )
    rows = data.get("data", []) if isinstance(data, dict) else []
    out: list[Track] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        tid = str(r.get("id") or "").strip()
        title = str(r.get("title") or "").strip()
        if not tid or not title:
            continue
        dur_sec = float(r.get("duration") or 0)
        artwork = r.get("artwork") if isinstance(r.get("artwork"), dict) else {}
        user = r.get("user") if isinstance(r.get("user"), dict) else {}
        track = normalize_uploader_track(
            Track(
                id=f"audius_{tid}",
                title=clean_track_title(title) or title,
                artist=str(user.get("name") or "").strip() or "Audius Artist",
                album="Audius Open Music",
                genre=str(r.get("genre") or "").strip() or "Public Audio",
                audio_url=f"https://api.audius.co/v1/tracks/{quote(tid, safe='')}/stream?app_name={APP_NAME}",
                cover_url=artwork.get("480x480") or artwork.get("150x150"),
                duration_ms=int(round(dur_sec * 1000)) if dur_sec > 0 else None,
                source_name="Audius",
                source_page_url=f"https://audius.co{r['permalink']}" if r.get("permalink") else "https://audius.co",
            ),
            user_query=clean,
        )
        if not is_non_music_track(track, user_query=clean, extra_metadata=[str(r.get("description") or ""), track.genre]):
            out.append(track)
    return out


async def search_hearthis(client: httpx.AsyncClient, query: str, *, limit: int = 8) -> list[Track]:
    clean = fold_latin_and_clean_connectors(query)
    if not clean:
        return []
    allow_long = bool(re.search(r"\b(?:mix|set|dj|podcast|live|symphony|concerto)\b", clean, re.I))

    async def _once(q: str) -> list[Track]:
        rows = await _fetch_json(
            client,
            "https://api-v2.hearthis.at/search/",
            params={"t": q, "count": str(max(1, min(15, limit)))},
            timeout=9.0,
        )
        if not isinstance(rows, list):
            return []
        out: list[Track] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            stream_url = str(r.get("stream_url") or "").strip()
            title = str(r.get("title") or "").strip()
            if not stream_url.startswith("http") or not title:
                continue
            try:
                dur_sec = int(r.get("duration") or 0)
            except (TypeError, ValueError):
                dur_sec = 0
            if not allow_long and dur_sec >= 1200:
                continue
            user = r.get("user") if isinstance(r.get("user"), dict) else {}
            track = normalize_uploader_track(
                Track(
                    id=f"ht_{r.get('id', len(out))}",
                    title=clean_track_title(title) or title,
                    artist=str(user.get("username") or "").strip() or "HearThis Artist",
                    album=str(r.get("genre") or "").strip() or "HearThis",
                    genre=str(r.get("genre") or "").strip() or "Public Audio",
                    audio_url=stream_url,
                    cover_url=r.get("artwork_url") if str(r.get("artwork_url") or "").startswith("http") else None,
                    duration_ms=dur_sec * 1000 if dur_sec > 0 else None,
                    source_name="HearThis.at",
                    source_page_url=r.get("permalink_url") if str(r.get("permalink_url") or "").startswith("http") else None,
                ),
                user_query=clean,
            )
            if not is_non_music_track(track, user_query=clean):
                out.append(track)
            if len(out) >= limit:
                break
        return out

    primary = await _once(clean)
    if primary:
        return primary
    parts = clean.split()
    if len(parts) >= 4:
        return await _once(f"{parts[0]} {parts[1]} {parts[-1]}")
    return []


async def search_wikimedia(client: httpx.AsyncClient, query: str, *, limit: int = 5) -> list[Track]:
    trimmed = (query or "").strip()
    if not trimmed:
        return []
    data = await _fetch_json(
        client,
        "https://commons.wikimedia.org/w/api.php",
        params={
            "action": "query",
            "generator": "search",
            "gsrsearch": f"{trimmed} filetype:audio",
            "gsrnamespace": "6",
            "gsrlimit": str(limit),
            "prop": "imageinfo",
            "iiprop": "url|mime|extmetadata|size",
            "format": "json",
        },
        timeout=8.0,
    )
    pages = (data.get("query", {}).get("pages", {}) if isinstance(data, dict) else {})
    if not isinstance(pages, dict):
        return []
    out: list[Track] = []
    for p in pages.values():
        infos = p.get("imageinfo") if isinstance(p, dict) else None
        if not infos or not isinstance(infos[0], dict) or not infos[0].get("url"):
            continue
        info = infos[0]
        mime = str(info.get("mime") or "").lower()
        if not mime.startswith("audio/") and mime != "application/ogg":
            continue
        title = re.sub(r"\.[a-z0-9]{2,5}$", "", re.sub(r"^File:", "", str(p.get("title") or "Wikimedia Audio"), flags=re.I), flags=re.I).replace("_", " ").strip()
        ext = info.get("extmetadata") if isinstance(info.get("extmetadata"), dict) else {}
        strip_html = lambda s: re.sub(r"<[^>]+>", "", str(s or "")).strip()
        artist = strip_html((ext.get("Artist") or {}).get("value")) or "Wikimedia Commons"
        desc = strip_html((ext.get("ImageDescription") or {}).get("value"))
        cats = strip_html((ext.get("Categories") or {}).get("value"))
        dur = info.get("duration")
        size = info.get("size")
        track = Track(
            id=f"wm_{p.get('pageid', len(out))}",
            title=clean_track_title(title) or title,
            artist=artist,
            album="Wikimedia Commons",
            genre="Public Domain",
            audio_url=str(info["url"]).strip(),
            duration_ms=int(round(float(dur) * 1000)) if isinstance(dur, (int, float)) and dur > 0 else None,
            file_size_bytes=int(size) if isinstance(size, (int, float)) and size > 0 else None,
            source_name="Wikimedia Commons",
            source_page_url=info.get("descriptionurl"),
        )
        if not is_non_music_track(track, user_query=trimmed, extra_metadata=[desc, cats]):
            out.append(track)
    return out


async def search_radio_browser(
    client: httpx.AsyncClient,
    query: str,
    *,
    limit: int = 8,
    by_tag: bool = False,
) -> list[Track]:
    trimmed = (query or "").strip()
    if not trimmed:
        return []
    simp = to_simplified_cjk(trimmed)
    first_tok = simp.split()[0].lower()
    mapped = CJK_GENRE_TO_RADIO_TAG.get(simp) or CJK_GENRE_TO_RADIO_TAG.get(first_tok)
    use_tag = by_tag or bool(mapped)
    rows = await _fetch_json(
        client,
        "https://de1.api.radio-browser.info/json/stations/search",
        params={
            "tag" if use_tag else "name": mapped or (first_tok if use_tag else trimmed),
            "hidebroken": "true",
            "order": "votes",
            "reverse": "true",
            "limit": str(limit * 2),
        },
        timeout=7.0,
    )
    if not isinstance(rows, list):
        return []
    out: list[Track] = []
    for item in rows:
        if len(out) >= limit or not isinstance(item, dict):
            break
        stream_url = str(item.get("url_resolved") or item.get("url") or "").strip()
        low = stream_url.lower()
        if not low.startswith("https://") or re.search(r"\.(?:pls|m3u|asx|ram|xspf)$", low):
            continue
        codec = str(item.get("codec") or "").strip().upper()
        if codec and codec not in ("MP3", "M3U8", "HLS") and not codec.startswith("AAC"):
            continue
        track = Track(
            id=f"rb_{item.get('stationuuid', len(out))}",
            title=str(item.get("name") or "Public Radio").strip(),
            artist=str(item.get("country") or "Global Radio").strip(),
            album="Open Radio Stream",
            genre=str(item.get("tags") or "Radio").split(",")[0].strip() or "Radio",
            audio_url=stream_url,
            cover_url=item.get("favicon") if str(item.get("favicon") or "").startswith("http") else None,
            is_radio=True,
            source_name="Radio Browser",
            source_page_url=item.get("homepage") or None,
        )
        if not is_non_music_track(track, user_query=trimmed, extra_metadata=[str(item.get("tags") or "")]):
            out.append(track)
    return out
