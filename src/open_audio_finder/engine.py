"""Orchestrated multi-stage public audio discovery, Scrapling crawling & verification engine."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Iterable

import httpx

from .catalogs import (
    expand_album_itunes,
    expand_artist_itunes,
    lookup_lyrics_lrclib,
    resolve_cross_script_aliases,
    resolve_wikipedia_native_alias,
    search_audius,
    search_hearthis,
    search_internet_archive,
    search_radio_browser,
    search_seed_catalog,
    search_wikimedia,
)
from .crawler import (
    DynamicAudioSniffer,
    WebSeed,
    crawl_web_audio_pages,
    search_gequbao_cn,
    search_music_trove_cn,
    search_musify_club,
    search_web_audio_seeds,
)
from .intelligence import (
    EAST_ASIAN_RE,
    HANZI_RE,
    is_karaoke_or_tribute_metadata,
    parse_query_entities,
    rank_and_deduplicate_tracks,
    smart_tokenize,
    to_simplified_cjk,
)
from .models import DiscoveryResult, Track
from .prober import probe_tracks
from .stealth import StealthFetcherBridge


async def discover_and_verify(
    query: str,
    *,
    intent: str = "auto",
    limit: int = 12,
    probe: bool = True,
    use_seed: bool = True,
    seed_only: bool = False,
    trust_seed: bool = False,
    enable_web_crawl: bool = True,
    enable_dynamic_sniff: bool = True,
    max_hops: int = 3,
    seeds: Iterable[WebSeed | str] = (),
    allow_previews: bool = False,
    allow_covers: bool = False,
    probe_concurrency: int = 6,
    seed_path: Path | None = None,
    sniffer: DynamicAudioSniffer | None = None,
    client: httpx.AsyncClient | None = None,
    enable_stealth: bool = True,
    stealth: StealthFetcherBridge | None = None,
) -> DiscoveryResult:
    trimmed = (query or "").strip()
    if not trimmed:
        return DiscoveryResult(query="", tracks=[])

    if stealth is None and enable_stealth:
        stealth = StealthFetcherBridge()
    stealth_success_before = stealth.stats.successes if stealth is not None else 0

    eff_intent = "song" if intent == "auto" else intent
    entities = parse_query_entities(trimmed, eff_intent)
    search_queries: list[str] = [trimmed]

    def _push_query(q: str, front: bool = False) -> None:
        c = (q or "").strip()
        if not c or any(x.lower() == c.lower() for x in search_queries):
            return
        if front:
            search_queries.insert(1, c)
        else:
            search_queries.append(c)

    detected_artist = entities.detected_artist
    collab_artists = list(entities.collab_artists)
    detected_title = entities.detected_title
    detected_album = entities.detected_album
    discovered_aliases = list(entities.artist_aliases)
    discovered_title_aliases = list(entities.title_aliases)
    expanded_track_titles: list[str] = []

    def _push_alias(a: str) -> None:
        c = (a or "").strip()
        if not c or is_karaoke_or_tribute_metadata(c):
            return
        if not any(x.lower() == c.lower() for x in discovered_aliases):
            discovered_aliases.append(c)

    has_hanzi = bool(HANZI_RE.search(trimmed))
    has_ea = bool(EAST_ASIAN_RE.search(trimmed))
    simp_trimmed = to_simplified_cjk(trimmed) if has_hanzi else trimmed
    if has_hanzi and simp_trimmed != trimmed:
        _push_query(simp_trimmed, front=True)

    # Prioritize authoritative built-in cross-script aliases at the front!
    en_artist = next((a for a in entities.artist_aliases if re.fullmatch(r"[A-Za-z0-9\s.&'-]+", a)), "")
    en_title = next((t for t in entities.title_aliases if re.fullmatch(r"[A-Za-z0-9\s.&'-]+", t)), "")
    if eff_intent == "artist":
        for a in entities.artist_aliases[:2]:
            _push_query(a, front=True)
        if len(collab_artists) >= 2:
            _push_query(collab_artists[0], front=True)
    elif eff_intent == "song":
        if en_artist and en_title:
            _push_query(f"{en_artist} {en_title}", front=True)
            short_art = re.split(r"\s+(?:and|&)\s+", en_artist, flags=re.I)[0].strip()
            if short_art and short_art != en_artist and len(short_art) >= 3:
                _push_query(f"{short_art} {en_title}", front=True)
        elif en_artist and detected_title:
            _push_query(f"{en_artist} {detected_title}", front=True)
        if len(collab_artists) >= 2 and detected_title:
            _push_query(f"{collab_artists[0]} {detected_title}", front=True)
    elif eff_intent == "album":
        if en_artist and detected_album:
            _push_query(f"{en_artist} {detected_album}", front=True)
        if en_artist:
            _push_query(en_artist, front=True)

    owns_client = client is None
    active_client = client or httpx.AsyncClient(http2=True, follow_redirects=True, trust_env=True)
    try:
        # Stage 1: Metadata & cross-script expansion
        if not seed_only:
            if eff_intent == "lyrics":
                lrc = await lookup_lyrics_lrclib(active_client, trimmed)
                if lrc:
                    search_queries.insert(0, f"{lrc[0]['artistName']} {lrc[0]['trackName']}".strip())
            elif eff_intent == "artist":
                songs, aliases = await expand_artist_itunes(active_client, trimmed, limit=8)
                for a in aliases[:2]:
                    _push_alias(a)
                    _push_query(a, front=True)
                for s in songs[:5]:
                    expanded_track_titles.append(s)
                    _push_query(f"{trimmed} {s}")
            elif eff_intent == "album":
                alb_name, alb_art, alb_tracks = await expand_album_itunes(
                    active_client, trimmed, artist_hint=detected_artist, album_hint=detected_album, limit=10
                )
                if alb_art and not detected_artist:
                    detected_artist = alb_art
                if alb_name:
                    detected_album = alb_name
                if alb_art:
                    _push_alias(alb_art)
                if alb_tracks:
                    for tr_title, tr_art in alb_tracks[:6]:
                        expanded_track_titles.append(tr_title)
                        _push_query(f"{tr_art or detected_artist} {tr_title}".strip())
                elif detected_artist:
                    songs, aliases = await expand_artist_itunes(active_client, detected_artist, limit=8)
                    for a in aliases[:2]:
                        _push_alias(a)
                    for s in songs[:5]:
                        expanded_track_titles.append(s)
                        _push_query(f"{detected_artist} {s}".strip())

            looks_rom_ko = not has_ea and bool(re.match(r"^[A-Z][a-z]{1,12}\s+[A-Z][a-z]{1,12}-[a-z]{1,12}", trimmed))
            if has_ea or looks_rom_ko:
                x_aliases = await resolve_cross_script_aliases(active_client, trimmed, is_artist=(eff_intent == "artist"))
                for a in x_aliases[:3]:
                    if eff_intent == "artist":
                        _push_alias(a)
                        _push_query(a, front=True)
                    elif eff_intent == "song":
                        is_art_only = any(da.lower() == a.lower() for da in discovered_aliases) or (
                            detected_artist and a.lower() == detected_artist.lower()
                        )
                        if not is_art_only and len(smart_tokenize(a)) >= 2:
                            _push_alias(a)
                            _push_query(a, front=True)
                    else:
                        _push_alias(a)
                if looks_rom_ko and detected_artist:
                    for ka in await resolve_wikipedia_native_alias(active_client, detected_artist):
                        _push_alias(ka)

        rank_kwargs = {
            "intent": eff_intent,
            "detected_artist": detected_artist,
            "artist_split_ambiguous": entities.artist_split_ambiguous,
            "collab_artists": collab_artists,
            "detected_title": detected_title,
            "detected_album": detected_album,
            "aliases": discovered_aliases,
            "title_aliases": discovered_title_aliases,
            "expanded_track_titles": expanded_track_titles,
            "require_relevance": eff_intent not in ("radio", "genre"),
            "allow_previews": allow_previews,
            "allow_covers": allow_covers,
        }

        # Stage A: Bundled gzipped Seed Catalog lookup (<30ms)
        seed_matches: list[Track] = (
            search_seed_catalog(
                search_queries[0],
                intent=eff_intent,
                limit=max(limit * 2, 20),
                aliases=discovered_aliases,
                title_aliases=discovered_title_aliases,
                detected_artist=detected_artist,
                artist_split_ambiguous=entities.artist_split_ambiguous,
                collab_artists=collab_artists,
                detected_title=detected_title,
                detected_album=detected_album,
                expanded_track_titles=expanded_track_titles,
                allow_covers=allow_covers,
                allow_previews=allow_previews,
                seed_path=seed_path,
            )
            if (use_seed and eff_intent != "radio")
            else []
        )

        # Stage B: Live keyless open public audio APIs
        live_candidates: list[Track] = []
        skip_live = seed_only or (trust_seed and len(seed_matches) >= limit)
        if not skip_live:
            max_live_q = 2 if len(seed_matches) >= min(limit, 6) else (4 if eff_intent in ("album", "artist") else 3)
            live_queries = search_queries[:max_live_q]

            async def _query_catalogs(q: str, idx: int) -> list[Track]:
                if eff_intent == "radio":
                    return await search_radio_browser(active_client, q, limit=max(limit, 10), by_tag=False)
                is_pure_hanzi = bool(re.fullmatch(r"[\u4e00-\u9fff\s]+", q.strip()))
                coros = [
                    search_internet_archive(
                        active_client,
                        q,
                        limit=9 if idx <= 1 else 4,
                        max_tracks_per_item=5,
                        enable_discography_fallback=(idx == 0),
                        detected_artist=detected_artist,
                        detected_title=detected_title if eff_intent == "song" else "",
                        artist_aliases=discovered_aliases,
                        title_aliases=discovered_title_aliases,
                    )
                ]
                if not is_pure_hanzi:
                    coros.append(search_audius(active_client, q, limit=10 if idx == 0 else 5))
                    coros.append(search_hearthis(active_client, q, limit=8 if idx == 0 else 4))
                if idx == 0:
                    coros.append(search_wikimedia(active_client, q, limit=5))
                    if eff_intent == "genre":
                        coros.append(search_radio_browser(active_client, q, limit=6, by_tag=True))
                batches = await asyncio.gather(*coros)
                return [t for b in batches for t in b]

            q_batches = await asyncio.gather(*(_query_catalogs(q, idx) for idx, q in enumerate(live_queries)))
            live_candidates = [t for b in q_batches for t in b]

        relevant_so_far = rank_and_deduplicate_tracks(
            [*seed_matches, *live_candidates], search_queries[0], limit=max(limit * 2, 24), **rank_kwargs
        )

        # Stage B.5: Fast Scrapling direct public music catalog connectors (musify.club + gequbao.com)
        direct_catalog_candidates: list[Track] = []
        if (
            not skip_live
            and enable_web_crawl
            and eff_intent != "radio"
            and len(relevant_so_far) < min(limit, 5)
        ):
            # Build focused direct-search queries across scripts, aliases & top expanded song
            gqb_queries: list[str] = []
            musify_queries: list[str] = []

            def _add_gqb(q: str) -> None:
                c = (q or "").strip()
                if c and not any(x.lower() == c.lower() for x in gqb_queries):
                    gqb_queries.append(c)

            def _add_musify(q: str) -> None:
                c = (q or "").strip()
                if c and not any(x.lower() == c.lower() for x in musify_queries):
                    musify_queries.append(c)

            for sq in search_queries[:3]:
                _add_gqb(sq)
                if not EAST_ASIAN_RE.search(sq):
                    _add_musify(sq)
            # For song intent: also search native/alias title, English/Chinese artist alias combinations
            if eff_intent == "song":
                if detected_title and len(detected_title) >= 2:
                    _add_gqb(detected_title)
                for ta in discovered_title_aliases[:2]:
                    if len(ta) >= 2:
                        _add_gqb(ta)
                cn_art = next((a for a in discovered_aliases if HANZI_RE.search(a)), "")
                en_a = next((a for a in discovered_aliases if re.fullmatch(r"[A-Za-z0-9\s.&'-]+", a)), "")
                if cn_art:
                    _add_gqb(cn_art)
                    if detected_title:
                        _add_gqb(f"{cn_art} {detected_title}")
                if en_a:
                    _add_gqb(en_a)
                if not musify_queries:
                    en_t = next((t for t in discovered_title_aliases if re.fullmatch(r"[A-Za-z0-9\s.&'-]+", t)), "")
                    if en_a and (en_t or detected_title):
                        _add_musify(f"{en_a} {en_t or detected_title}".strip())
            elif eff_intent in ("artist", "album"):
                for t_title in expanded_track_titles[:2]:
                    clean_t = re.sub(r"[～〜].*$", "", t_title).strip()
                    if len(clean_t) >= 2:
                        _add_gqb(clean_t)
                for a in discovered_aliases[:2]:
                    _add_gqb(a)
                    if not EAST_ASIAN_RE.search(a):
                        _add_musify(a)

            gqb_task = search_gequbao_cn(
                gqb_queries[:5],
                detected_artist=detected_artist,
                detected_title=detected_title if eff_intent == "song" else "",
                artist_aliases=discovered_aliases,
                title_aliases=discovered_title_aliases,
                strict_song_match=(eff_intent == "song"),
                limit=4,
                stealth=stealth,
            )
            musify_task = (
                search_musify_club(musify_queries[:2], limit=6, stealth=stealth)
                if musify_queries
                else asyncio.sleep(0, result=[])
            )
            gqb_tracks, musify_tracks = await asyncio.gather(gqb_task, musify_task)
            direct_catalog_candidates = [*gqb_tracks, *musify_tracks]
            if direct_catalog_candidates:
                relevant_so_far = rank_and_deduplicate_tracks(
                    [*seed_matches, *direct_catalog_candidates, *live_candidates],
                    search_queries[0],
                    limit=max(limit * 2, 24),
                    **rank_kwargs,
                )

        # Stage C: Scrapling Multi-Hop Web Crawler + Persistent Dynamic Audio Sniffer
        crawled_candidates: list[Track] = []
        web_crawl_pages = 0
        dynamic_sniffed = 0
        explicit_seeds = list(seeds)
        should_crawl = (
            not skip_live
            and enable_web_crawl
            and eff_intent != "radio"
            and (bool(explicit_seeds) or len(relevant_so_far) < (1 if eff_intent == "song" else min(limit, 3)))
        )

        if should_crawl:
            eff_seeds: list[WebSeed | str] = list(explicit_seeds)
            if not eff_seeds:
                crawl_seed_qs = list(dict.fromkeys(search_queries[:3]))
                if eff_intent == "artist" and expanded_track_titles:
                    clean_top = next(
                        (re.sub(r"[～〜].*$", "", t).strip() for t in expanded_track_titles if len(re.sub(r"[～〜].*$", "", t).strip()) >= 2),
                        "",
                    )
                    en_a = next((a for a in discovered_aliases if re.fullmatch(r"[A-Za-z0-9\s.&'-]+", a)), "")
                    if clean_top:
                        top_q = f"{en_a or trimmed} {clean_top}".strip()
                        if top_q not in crawl_seed_qs:
                            crawl_seed_qs.insert(min(2, len(crawl_seed_qs)), top_q)

                mt_query = detected_artist if (eff_intent == "album" and detected_artist) else trimmed
                mt_task = search_music_trove_cn(
                    mt_query, limit=6, strict_song_match=(eff_intent == "song"), stealth=stealth
                )
                web_tasks = [
                    search_web_audio_seeds(
                        sq,
                        max_seeds=10 if idx == 0 else 6,
                        sniffer=sniffer if (idx == 0 and enable_dynamic_sniff) else None,
                        stealth=stealth,
                    )
                    for idx, sq in enumerate(crawl_seed_qs)
                ]
                mt_seeds, *web_batches = await asyncio.gather(mt_task, *web_tasks)

                seen_urls: set[str] = set()
                for s in mt_seeds:
                    if s.url not in seen_urls:
                        seen_urls.add(s.url)
                        eff_seeds.append(s)
                max_len = max((len(b) for b in web_batches), default=0)
                for r_idx in range(max_len):
                    if len(eff_seeds) >= 18:
                        break
                    for b in web_batches:
                        if r_idx < len(b) and b[r_idx].url not in seen_urls:
                            seen_urls.add(b[r_idx].url)
                            eff_seeds.append(b[r_idx])

            if eff_seeds:
                crawl_q = " ".join(x for x in [search_queries[0], *discovered_aliases[:2], *expanded_track_titles[:3]] if x)
                crawled_candidates, web_crawl_pages, dynamic_sniffed = await crawl_web_audio_pages(
                    query=crawl_q,
                    seeds=eff_seeds,
                    max_hops=max_hops,
                    max_pages=18,
                    enable_dynamic_sniff=enable_dynamic_sniff,
                    sniffer=sniffer,
                    stealth=stealth,
                )

        pre_ranked = rank_and_deduplicate_tracks(
            [*seed_matches, *direct_catalog_candidates, *crawled_candidates, *live_candidates],
            search_queries[0],
            limit=max(limit * 2, 24),
            **rank_kwargs,
        )
        stealth_pages_fetched = (
            max(0, stealth.stats.successes - stealth_success_before) if stealth is not None else 0
        )

        if not probe:
            return DiscoveryResult(
                query=trimmed,
                tracks=pre_ranked[:limit],
                expanded_queries=search_queries,
                seed_hits=len(seed_matches),
                web_crawl_pages=web_crawl_pages,
                dynamic_pages_sniffed=dynamic_sniffed,
                stealth_pages_fetched=stealth_pages_fetched,
            )

        # Stage D: Live HTTP HEAD / Range audio stream verification
        verified, probed_count, rejected_count = await probe_tracks(
            pre_ranked,
            concurrency=probe_concurrency,
            trust_seed=trust_seed,
            client=active_client,
        )
        final_tracks = rank_and_deduplicate_tracks(verified, search_queries[0], limit=limit, **rank_kwargs)
        return DiscoveryResult(
            query=trimmed,
            tracks=final_tracks,
            expanded_queries=search_queries,
            seed_hits=len(seed_matches),
            web_crawl_pages=web_crawl_pages,
            dynamic_pages_sniffed=dynamic_sniffed,
            stealth_pages_fetched=stealth_pages_fetched,
            probed_count=probed_count,
            rejected_count=rejected_count,
        )
    finally:
        if owns_client:
            await active_client.aclose()
