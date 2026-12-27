#!/usr/bin/env python3
"""1980-2025 5-Region Pop Charts CLI Benchmark for open-audio-finder (Python + Scrapling).

Evaluates `discover_and_verify` with the exact same 76-query dataset (CN/JP/KR/US/LatAm
1980-2025 song/artist/album + Teresa Teng regression pack) and strict 3-criteria judge:
  1. Non-empty result (>= 1 verified playable stream)
  2. Complete, playable & original (no 30s previews, no <60s/<650KB clips, no covers/remixes/karaoke)
  3. Strongly keyword-relevant (strict artist/title/album match, zero wrong-artist misattribution)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from open_audio_finder.crawler import DynamicAudioSniffer
from open_audio_finder.engine import discover_and_verify
from open_audio_finder.intelligence import (
    GENERIC_ARTISTS,
    contains_term_strict,
    is_blocked_spoken_url,
    is_cover_or_derivative_track,
    is_non_music_track,
    lookup_builtin_artist_aliases,
    lookup_builtin_title_aliases,
    normalize_for_match,
    smart_tokenize,
)
from open_audio_finder.models import Track

REPO_ROOT = Path(__file__).resolve().parent.parent


def _artist_needles(expected_artist: str) -> list[str]:
    raw = (expected_artist or "").strip()
    needles: list[str] = []
    for candidate in (raw, *lookup_builtin_artist_aliases(raw)):
        n = normalize_for_match(candidate)
        if n and n not in needles:
            needles.append(n)
    parts = [p.strip() for p in re.split(r"\s+(?:and|featuring|feat\.?|ft\.?|&|x)\s+", raw, flags=re.I) if p.strip()]
    if len(parts) >= 2:
        for p in parts:
            n = normalize_for_match(p)
            if n and n not in needles:
                needles.append(n)
    return needles


def _title_needles(expected_title: str) -> list[str]:
    raw = (expected_title or "").strip()
    base = re.sub(r"\s*[-–—~〜].*$", "", re.sub(r"\s*[\(\[（【][^)\]）】]*[\)\]）】]", "", raw)).strip()
    needles: list[str] = []
    for cand in (raw, base, *lookup_builtin_title_aliases(raw)):
        n = normalize_for_match(cand)
        if n and n not in needles:
            needles.append(n)
    return needles


def evaluate_track(track: Track, q: dict[str, Any], expanded_queries: list[str]) -> dict[str, Any]:
    failures: list[str] = []
    if not track.verified_playable:
        failures.append("not_verified_playable")
    if is_blocked_spoken_url(track.audio_url) or is_non_music_track(track, user_query=q["query"]):
        failures.append("non_music_or_preview_url")
    if track.duration_ms and 0 < track.duration_ms < 60_000:
        failures.append(f"short_duration({round(track.duration_ms / 1000)}s)")
    if track.file_size_bytes and 0 < track.file_size_bytes < 650_000:
        failures.append(f"tiny_file({round(track.file_size_bytes / 1024)}KB)")
    if q["kind"] == "song" and track.duration_ms and track.duration_ms > 15 * 60_000:
        failures.append(f"oversized_lp({round(track.duration_ms / 60_000)}m)")
    if is_cover_or_derivative_track(track, user_query=q["query"]):
        failures.append("cover_karaoke_or_remix")
    c2_ok = len(failures) == 0

    title_norm = normalize_for_match(track.title)
    artist_norm = normalize_for_match(track.artist)
    album_norm = normalize_for_match(track.album)
    url_norm = normalize_for_match(unquote(track.audio_url or ""))
    ta_hay = f"{title_norm} {artist_norm}"
    full_hay = f"{title_norm} {artist_norm} {album_norm} {url_norm}"

    a_needles = _artist_needles(q["expectedArtist"])
    t_needles = _title_needles(q["expectedTitle"])
    art_in_art = any(contains_term_strict(artist_norm, n) for n in a_needles)
    art_in_title = any(contains_term_strict(title_norm, n) for n in a_needles)
    art_in_folder = any(contains_term_strict(f"{album_norm} {url_norm}", n) for n in a_needles)
    concrete_other = bool(
        artist_norm
        and artist_norm not in GENERIC_ARTISTS
        and not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", (track.artist or "").strip(), re.I)
        and not art_in_art
    )

    c3_ok = False
    if q["kind"] == "artist":
        if art_in_art or (art_in_title and not concrete_other) or (art_in_folder and not concrete_other):
            c3_ok = True
        else:
            failures.append(f"wrong_artist({track.artist})" if concrete_other else "artist_not_matched")
    elif q["kind"] == "song":
        title_matched = any(
            contains_term_strict(full_hay, n)
            or (len(smart_tokenize(n)) >= 2 and all(contains_term_strict(full_hay, tok) for tok in smart_tokenize(n)))
            for n in t_needles
        )
        artist_matched = art_in_art or art_in_title or art_in_folder
        if not title_matched:
            failures.append("song_title_not_matched")
        elif concrete_other and not art_in_title and not art_in_folder:
            failures.append(f"wrong_artist_for_song({track.artist})")
        elif not artist_matched:
            failures.append("missing_expected_artist")
        else:
            c3_ok = True
    elif q["kind"] == "album":
        artist_matched = art_in_art or (art_in_title and not concrete_other) or (art_in_folder and not concrete_other)
        if concrete_other and not art_in_title and not art_in_folder:
            failures.append(f"wrong_artist_for_album({track.artist})")
        elif artist_matched:
            c3_ok = True
        else:
            failures.append("album_and_artist_not_matched")

    return {"ok": c2_ok and c3_ok, "c2": c2_ok, "c3": c3_ok, "failures": failures}


def build_queries(entries: list[dict[str, Any]], *, mode: str, regions: set[str], kinds: set[str]) -> list[dict[str, Any]]:
    queries: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(q: dict[str, Any]) -> None:
        key = f"{q['kind']}::{q['query'].lower()}"
        if key not in seen:
            seen.add(key)
            queries.append(q)

    if mode == "sample":
        for dec in (1990, 2020, 2000, 2010, 1980):
            for reg in ("cn", "jp", "kr", "us", "latam"):
                if reg not in regions:
                    continue
                bucket = [e for e in entries if e["region"] == reg and dec <= int(e["year"]) < dec + 10]
                if not bucket:
                    continue
                pick = next((e for e in bucket if (e.get("album") or "").strip()), bucket[0])
                y, title, artist, album = int(pick["year"]), pick["title"].strip(), pick["artist"].strip(), (pick.get("album") or "").strip()
                if "song" in kinds and title:
                    _add({"id": f"{reg}:{y}:song", "region": reg, "year": y, "kind": "song", "query": f"{artist} {title}", "intent": "song", "expectedArtist": artist, "expectedTitle": title, "expectedAlbum": album})
                if "artist" in kinds and artist:
                    _add({"id": f"{reg}:{y}:artist", "region": reg, "year": y, "kind": "artist", "query": artist, "intent": "artist", "expectedArtist": artist, "expectedTitle": title, "expectedAlbum": album})
                if "album" in kinds and album:
                    _add({"id": f"{reg}:{y}:album", "region": reg, "year": y, "kind": "album", "query": f"{artist} {album}", "intent": "album", "expectedArtist": artist, "expectedTitle": title, "expectedAlbum": album})
        if "cn" in regions:
            if "artist" in kinds:
                _add({"id": "cn:1980:artist:teresa", "region": "cn", "year": 1980, "kind": "artist", "query": "邓丽君", "intent": "artist", "expectedArtist": "邓丽君", "expectedTitle": "月亮代表我的心", "expectedAlbum": "岛国之情歌"})
            if "song" in kinds:
                _add({"id": "cn:1980:song:teresa", "region": "cn", "year": 1980, "kind": "song", "query": "邓丽君 月亮代表我的心", "intent": "song", "expectedArtist": "邓丽君", "expectedTitle": "月亮代表我的心", "expectedAlbum": "岛国之情歌"})
        return queries

    for e in entries:
        reg = e["region"]
        if reg not in regions:
            continue
        y, title, artist, album = int(e["year"]), e["title"].strip(), e["artist"].strip(), (e.get("album") or "").strip()
        if "song" in kinds and title:
            _add({"id": f"{reg}:{y}:song:{title}", "region": reg, "year": y, "kind": "song", "query": f"{artist} {title}", "intent": "song", "expectedArtist": artist, "expectedTitle": title, "expectedAlbum": album})
        if "artist" in kinds and artist:
            _add({"id": f"{reg}:{y}:artist:{artist}", "region": reg, "year": y, "kind": "artist", "query": artist, "intent": "artist", "expectedArtist": artist, "expectedTitle": title, "expectedAlbum": album})
        if "album" in kinds and album:
            _add({"id": f"{reg}:{y}:album:{album}", "region": reg, "year": y, "kind": "album", "query": f"{artist} {album}", "intent": "album", "expectedArtist": artist, "expectedTitle": title, "expectedAlbum": album})
    return queries


async def run_benchmark(args: argparse.Namespace) -> None:
    dataset = json.loads((REPO_ROOT / "benchmark" / "data" / "charts_1980_2025.json").read_text(encoding="utf-8"))
    regions = {s.strip().lower() for s in args.regions.split(",") if s.strip()}
    kinds = {s.strip().lower() for s in args.kinds.split(",") if s.strip()}
    queries = build_queries(dataset["entries"], mode=args.mode, regions=regions, kinds=kinds)
    if args.filter:
        needles = [n.strip().lower() for n in args.filter.split(",") if n.strip()]
        queries = [q for q in queries if any(n in q["id"].lower() or n in q["query"].lower() for n in needles)]
    if args.limit:
        queries = queries[: args.limit]

    print(
        f"=== open-audio-finder (Python+Scrapling) Benchmark: mode={args.mode} queries={len(queries)} "
        f"use_seed={not args.no_seed} dynamic={not args.no_dynamic} concurrency={args.concurrency} ===",
        file=sys.stderr,
    )

    sem = asyncio.Semaphore(max(1, args.concurrency))
    sniffer = DynamicAudioSniffer() if not args.no_dynamic else None
    completed = 0

    async def _eval_one(q: dict[str, Any]) -> dict[str, Any]:
        nonlocal completed
        async with sem:
            t0 = time.monotonic()
            err = ""
            res = None
            try:
                res = await discover_and_verify(
                    q["query"],
                    intent=q["intent"],
                    limit=args.per_query_limit,
                    probe=True,
                    use_seed=not args.no_seed,
                    enable_web_crawl=not args.no_web_crawl,
                    enable_dynamic_sniff=not args.no_dynamic,
                    sniffer=sniffer,
                )
            except Exception as exc:
                err = str(exc)
            elapsed_ms = int((time.monotonic() - t0) * 1000)

            tracks_eval = []
            for t in (res.tracks if res else []):
                ev = evaluate_track(t, q, res.expanded_queries if res else [])
                tracks_eval.append(
                    {
                        "title": t.title,
                        "artist": t.artist,
                        "sourceName": t.source_name,
                        "audioUrl": t.audio_url,
                        "ok": ev["ok"],
                        "failures": ev["failures"],
                    }
                )
            total_found = len(tracks_eval)
            valid = sum(1 for t in tracks_eval if t["ok"])
            prec = valid / total_found if total_found else 0.0
            passed = (not err) and total_found >= 1 and valid >= 1 and prec >= 0.6
            reason = f"error: {err}" if err else ("0 results" if total_found == 0 else ("ok" if passed else f"precision {valid}/{total_found}"))
            completed += 1
            print(
                f"[{completed}/{len(queries)}] {'PASS' if passed else 'FAIL'} {q['region'].upper()}/{q['year']}/{q['kind']} "
                f"\"{q['query']}\" -> found={total_found} valid={valid} "
                f"(seed={res.seed_hits if res else 0}, crawl={res.web_crawl_pages if res else 0}, dyn={res.dynamic_pages_sniffed if res else 0}) "
                f"{elapsed_ms / 1000:.1f}s {'' if passed else '| ' + reason}",
                file=sys.stderr,
                flush=True,
            )
            return {
                **q,
                "totalFound": total_found,
                "validCount": valid,
                "passed": passed,
                "reason": reason,
                "elapsedMs": elapsed_ms,
                "tracks": tracks_eval,
            }

    try:
        results = await asyncio.gather(*(_eval_one(q) for q in queries))
    finally:
        if sniffer is not None:
            await sniffer.close()

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    json_path = out_path.with_suffix(".json")
    json_path.write_text(
        json.dumps({"generatedAt": datetime.now(timezone.utc).isoformat(), "total": total, "passed": passed, "results": results}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    lines = [
        "# open-audio-finder (Python + Scrapling) 1980–2025 五大地区流行榜单评测报告",
        "",
        f"- 生成时间: {datetime.now(timezone.utc).isoformat()}",
        f"- **综合通过率**: **{passed}/{total} ({(passed * 100 / max(1, total)):.1f}%)**",
        "",
        "| 地区 | 总计 | 通过 | 通过率 |",
        "|---|---:|---:|---:|",
    ]
    for reg in ("cn", "jp", "kr", "us", "latam"):
        sub = [r for r in results if r["region"] == reg]
        if sub:
            p = sum(1 for r in sub if r["passed"])
            lines.append(f"| {reg.upper()} | {len(sub)} | {p} | {(p * 100 / len(sub)):.1f}% |")
    lines.extend(["", "| 类型 | 总计 | 通过 | 通过率 |", "|---|---:|---:|---:|"])
    for k in ("song", "artist", "album"):
        sub = [r for r in results if r["kind"] == k]
        if sub:
            p = sum(1 for r in sub if r["passed"])
            lines.append(f"| {k} | {len(sub)} | {p} | {(p * 100 / len(sub)):.1f}% |")
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(json.dumps({"total": total, "passed": passed, "passRate": f"{(passed * 100 / max(1, total)):.1f}%", "outPath": str(out_path)}, indent=2))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--mode", default="sample")
    p.add_argument("--regions", default="cn,jp,kr,us,latam")
    p.add_argument("--kinds", default="song,artist,album")
    p.add_argument("--filter", default="")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--per-query-limit", type=int, default=8)
    p.add_argument("--concurrency", type=int, default=2)
    p.add_argument("--no-seed", action="store_true")
    p.add_argument("--no-web-crawl", action="store_true")
    p.add_argument("--no-dynamic", action="store_true")
    p.add_argument("--out", default=str(REPO_ROOT / "benchmark" / "results" / "latest_report.md"))
    asyncio.run(run_benchmark(p.parse_args()))


if __name__ == "__main__":
    main()
