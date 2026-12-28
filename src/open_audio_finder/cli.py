"""Command-line interface for open-audio-finder (oaf)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from . import __version__
from .catalogs import load_seed_catalog, search_seed_catalog
from .crawler import DynamicAudioSniffer, crawl_web_audio_pages, search_web_audio_seeds
from .engine import discover_and_verify
from .intelligence import rank_and_deduplicate_tracks
from .mailbox import (
    DEFAULT_CONFIG_PATH,
    list_webdav_inbox_once,
    load_config,
    process_local_inbox_once,
    process_webdav_inbox_once,
    redact_config,
    save_config,
    write_webdav_outbox_receipt,
)
from .playlist import format_m3u8, parse_m3u8, upload_webdav
from .prober import probe_stream, probe_tracks
from .stealth import StealthFetcherBridge
from .updater import (
    build_seed_release_bundle,
    fetch_latest_cli_version,
    get_active_seed_info,
    get_version_info,
    reset_user_seed,
    self_update_cli,
    update_seed_catalog,
)


def _format_one_line_version() -> str:
    info = get_version_info()
    s = info["seed"]
    return (
        f"open-audio-finder {info['version']} "
        f"(seed {s['seedVersion']} [{s['source']}, {s['count']} tracks], Python {info['pythonVersion']})"
    )


def _add_stealth_flags(parser: argparse.ArgumentParser) -> None:
    """Add the tri-state --stealth / --no-stealth switch (default: env OAF_STEALTH)."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--stealth",
        dest="stealth",
        action="store_true",
        default=None,
        help="Enable Scrapling StealthyFetcher fallback for Cloudflare/CAPTCHA pages",
    )
    group.add_argument(
        "--no-stealth",
        dest="stealth",
        action="store_false",
        help="Disable Scrapling StealthyFetcher fallback",
    )


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="open-audio-finder",
        description="High-recall Python CLI for discovering verified full-length public web audio streams via open catalogs & Scrapling.",
    )
    p.add_argument("-V", "--version", action="store_true", help="Print CLI & seed versions and exit")
    sub = p.add_subparsers(dest="command")

    # search
    s = sub.add_parser("search", help="Discover and live-probe public audio streams (prints JSON)")
    s.add_argument("--query", "-q", required=True, help="Song, artist, album, genre, lyrics, or radio query")
    s.add_argument("--intent", choices=["auto", "song", "artist", "album", "genre", "lyrics", "radio"], default="auto")
    s.add_argument("--limit", type=int, default=12)
    s.add_argument("--max-hops", type=int, default=3)
    s.add_argument("--seed-only", action="store_true")
    s.add_argument("--no-seed", action="store_true")
    s.add_argument("--trust-seed", action="store_true")
    s.add_argument("--no-probe", action="store_true")
    s.add_argument("--no-web-crawl", action="store_true")
    s.add_argument("--no-dynamic", action="store_true", help="Disable Playwright dynamic network audio sniffing")
    _add_stealth_flags(s)
    s.add_argument("--allow-previews", action="store_true")
    s.add_argument("--allow-covers", action="store_true")

    # build
    b = sub.add_parser("build", help="Discover, verify, and write a standards-compliant #EXTM3U / .m3u8 playlist")
    b.add_argument("--query", "-q", required=True)
    b.add_argument("--out", "-o", default="", help="Local .m3u8 output file path")
    b.add_argument("--name", default="", help="Playlist title")
    b.add_argument("--description", default="")
    b.add_argument("--intent", choices=["auto", "song", "artist", "album", "genre", "lyrics", "radio"], default="auto")
    b.add_argument("--limit", type=int, default=12)
    b.add_argument("--profile", choices=["standard", "extended"], default="standard")
    b.add_argument("--mzbox", action="store_true", help="Emit #MZBOX-PLAYLIST:1 extended metadata headers")
    b.add_argument("--seed-only", action="store_true")
    b.add_argument("--no-seed", action="store_true")
    b.add_argument("--trust-seed", action="store_true")
    b.add_argument("--no-probe", action="store_true")
    b.add_argument("--no-web-crawl", action="store_true")
    b.add_argument("--no-dynamic", action="store_true")
    _add_stealth_flags(b)
    b.add_argument("--webdav-url", default="", help="Optional WebDAV base URL to upload the playlist")
    b.add_argument("--webdav-folder", default="playlists")
    b.add_argument("--webdav-user", default="")
    b.add_argument("--webdav-pass", default="")

    # crawl
    c = sub.add_parser("crawl", help="Multi-hop Scrapling web crawl + dynamic network audio sniffer")
    c.add_argument("--query", "-q", required=True)
    c.add_argument("--seed", action="append", default=[], help="Explicit seed URL (repeatable)")
    c.add_argument("--seeds-file", default="", help="JSON file containing seed URLs")
    c.add_argument("--max-hops", type=int, default=3)
    c.add_argument("--max-pages", type=int, default=16)
    c.add_argument("--limit", type=int, default=8)
    c.add_argument("--no-dynamic", action="store_true")
    _add_stealth_flags(c)

    # probe
    pr = sub.add_parser("probe", help="Verify playability of one or more audio URLs via HEAD/Range")
    pr.add_argument("urls", nargs="+")

    # audit
    au = sub.add_parser("audit", help="Audit an existing .m3u8 playlist and remove dead streams")
    au.add_argument("--in", dest="in_path", required=True)
    au.add_argument("--out", dest="out_path", default="")
    au.add_argument("--profile", choices=["standard", "extended"], default="standard")

    # seed (subcommand group: info / update / build / reset)
    sd = sub.add_parser("seed", help="Manage local seed catalog: info, update, build release bundle, reset")
    sd_sub = sd.add_subparsers(dest="seed_action", required=True)

    sd_info = sd_sub.add_parser("info", help="Show active seed version, source, stats, and optional sample query")
    sd_info.add_argument("--sample", default="")
    sd_info.add_argument("--limit", type=int, default=10)

    sd_upd = sd_sub.add_parser("update", help="Download and atomically install the newest published seed catalog")
    sd_upd.add_argument("--url", default="", help="Optional custom seed-manifest.json or .json.gz URL")
    sd_upd.add_argument("--check", action="store_true", help="Check remote seed version without downloading")
    sd_upd.add_argument("--force", action="store_true", help="Re-download even if local version is up to date")

    sd_bld = sd_sub.add_parser("build", help="Build a versioned seed_catalog.json.gz + seed-manifest.json release bundle")
    sd_bld.add_argument("--out-dir", default="seed", help="Output directory for seed_catalog.json.gz and seed-manifest.json")
    sd_bld.add_argument("--from-json", action="append", default=[], help="Input JSON or .json.gz file(s) with verified tracks (repeatable)")
    sd_bld.add_argument("--queries-file", default="", help="Optional text/JSON file of queries to live-search & probe into the new seed")
    sd_bld.add_argument("--per-query-limit", type=int, default=5)
    sd_bld.add_argument("--concurrency", type=int, default=2)
    sd_bld.add_argument("--no-dynamic", action="store_true")
    _add_stealth_flags(sd_bld)
    sd_bld.add_argument("--no-merge", action="store_true", help="Do not merge existing seed catalog entries")
    sd_bld.add_argument("--seed-version", default="", help="Override seed version string (default: YYYY.MM.DD)")
    sd_bld.add_argument("--download-url", default="", help="Download URL recorded in seed-manifest.json")

    sd_sub.add_parser("reset", help="Remove user-updated seed override and revert to bundled seed")

    # seed-stats (backward-compatible alias for `seed info`)
    ss = sub.add_parser("seed-stats", help="Alias for `seed info`")
    ss.add_argument("--sample", default="")
    ss.add_argument("--limit", type=int, default=10)

    # update (CLI self-update)
    up = sub.add_parser("update", help="Self-update open-audio-finder CLI (and optionally seed catalog)")
    up.add_argument("--check", action="store_true", help="Check for newer CLI/seed releases without modifying files")
    up.add_argument("--force", action="store_true", help="Force reinstall even if already on latest version")
    up.add_argument("--with-seed", action="store_true", help="Also run `seed update` after updating CLI")
    dyn_grp = up.add_mutually_exclusive_group()
    dyn_grp.add_argument("--dynamic", dest="dynamic", action="store_true", default=None, help="Include Playwright dynamic sniffer extra")
    dyn_grp.add_argument("--no-dynamic", dest="dynamic", action="store_false", help="Install lightweight CLI without Playwright")

    # version
    ver = sub.add_parser("version", help="Print CLI program version and active seed catalog version")
    ver.add_argument("--json", dest="as_json", action="store_true", help="Output structured JSON")
    ver.add_argument("--check-updates", action="store_true", help="Also check GitHub for newer CLI & seed versions")

    # configure
    cfg = sub.add_parser("configure", help="Save or inspect WebDAV cloud & search backend settings (~/.config/open-audio-finder/config.json)")
    cfg.add_argument("--url", dest="webdav_url", default="", help="WebDAV base URL (e.g. http://127.0.0.1:5244/dav)")
    cfg.add_argument("--folder", dest="webdav_folder", default="", help="Remote playlists folder (e.g. baidu/MZBox/playlists)")
    cfg.add_argument("--user", dest="webdav_user", default="", help="WebDAV username")
    cfg.add_argument("--pass", dest="webdav_pass", default="", help="WebDAV password")
    cfg.add_argument("--token", dest="webdav_token", default="", help="WebDAV bearer token")
    cfg.add_argument("--searxng-url", dest="searxng_url", default="", help="Optional SearXNG base URL")
    cfg.add_argument("--config", dest="config_path", default="", help="Override config.json path")
    cfg.add_argument("--show", action="store_true", help="Print current redacted config")

    def _add_webdav_override_flags(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--webdav-url", default="", help="Override WebDAV base URL")
        parser.add_argument("--webdav-folder", default="", help="Override WebDAV remote folder")
        parser.add_argument("--webdav-user", default="", help="Override WebDAV username")
        parser.add_argument("--webdav-pass", default="", help="Override WebDAV password")
        parser.add_argument("--webdav-token", default="", help="Override WebDAV bearer token")
        parser.add_argument("--config", dest="config_path", default="", help="Override config.json path")

    # inbox
    ib = sub.add_parser("inbox", help="List pending async tasks in WebDAV <sharedRoot>/inbox/")
    ib.add_argument("--request-id", default="", help="Filter by specific requestId")
    ib.add_argument("--include-done", action="store_true", help="Include tasks already marked done in outbox/")
    _add_webdav_override_flags(ib)

    # write-outbox
    wo = sub.add_parser("write-outbox", help="Write an async task receipt JSON to WebDAV <sharedRoot>/outbox/<requestId>.json")
    wo.add_argument("--request-id", required=True)
    wo.add_argument("--status", default="done", choices=["queued", "running", "done", "partial", "blocked", "error"])
    wo.add_argument("--playlist-path", default="")
    wo.add_argument("--track-count", type=int, default=0)
    wo.add_argument("--message", default="")
    wo.add_argument("--protocol", default="mzbox.agent.task.v1")
    _add_webdav_override_flags(wo)

    # watch
    wt = sub.add_parser("watch", help="Process async /inbox/ -> /playlists/ + /outbox/ helper tasks (WebDAV or local folder)")
    wt_src = wt.add_mutually_exclusive_group(required=True)
    wt_src.add_argument("--cloud", action="store_true", help="Watch configured WebDAV mailbox (<sharedRoot>/inbox)")
    wt_src.add_argument("--dir", dest="watch_dir", default="", help="Watch a local shared root folder containing inbox/outbox/playlists")
    wt.add_argument("--once", action="store_true", help="Run a single poll pass and exit")
    wt.add_argument("--interval", type=int, default=5000, help="Polling interval in ms when running continuously (default: 5000)")
    wt.add_argument("--request-id", default="", help="Process only the matching requestId")
    wt.add_argument("--seed-only", action="store_true")
    wt.add_argument("--no-seed", action="store_true")
    wt.add_argument("--trust-seed", action="store_true")
    wt.add_argument("--no-web-crawl", action="store_true")
    wt.add_argument("--no-dynamic", action="store_true")
    _add_stealth_flags(wt)
    _add_webdav_override_flags(wt)

    return p


async def _collect_live_rows_from_queries(
    queries_file: Path,
    *,
    per_query_limit: int = 5,
    concurrency: int = 2,
    enable_dynamic: bool = True,
    stealth: StealthFetcherBridge | None = None,
) -> list[dict[str, Any]]:
    raw = queries_file.read_text(encoding="utf-8").strip()
    queries: list[tuple[str, str]] = []
    if queries_file.suffix.lower() == ".json":
        parsed = json.loads(raw)
        rows = parsed.get("entries", parsed) if isinstance(parsed, dict) else parsed
        if isinstance(rows, list):
            for item in rows:
                if isinstance(item, str) and item.strip():
                    queries.append((item.strip(), "auto"))
                elif isinstance(item, dict):
                    q = str(item.get("query") or f"{item.get('artist', '')} {item.get('title', '')}".strip()).strip()
                    if q:
                        queries.append((q, str(item.get("intent") or "song")))
    else:
        for line in raw.splitlines():
            clean = line.strip()
            if clean and not clean.startswith("#"):
                queries.append((clean, "auto"))

    sem = asyncio.Semaphore(max(1, concurrency))
    sniffer = DynamicAudioSniffer() if enable_dynamic else None
    collected: list[dict[str, Any]] = []

    async def _one(q: str, intent: str) -> None:
        async with sem:
            try:
                res = await discover_and_verify(
                    q,
                    intent=intent,
                    limit=per_query_limit,
                    probe=True,
                    use_seed=True,
                    enable_web_crawl=True,
                    enable_dynamic_sniff=enable_dynamic,
                    sniffer=sniffer,
                    stealth=stealth,
                )
                for t in res.tracks:
                    if t.verified_playable:
                        collected.append(
                            {
                                "title": t.title,
                                "artist": t.artist,
                                "album": t.album,
                                "directAudioUrl": t.audio_url,
                                "coverUrl": t.cover_url,
                                "durationMs": t.duration_ms,
                                "fileSizeBytes": t.file_size_bytes,
                                "sourceHost": t.source_name.replace("Seed Catalog · ", ""),
                                "url": t.source_page_url,
                            }
                        )
            except Exception:
                pass

    try:
        await asyncio.gather(*(_one(q, intent) for q, intent in queries))
    finally:
        if sniffer is not None:
            await sniffer.close()
    return collected


async def _run(args: argparse.Namespace) -> int:
    if args.version and not args.command:
        print(_format_one_line_version())
        return 0
    if not args.command:
        _build_parser().print_help()
        return 2

    if args.command == "version":
        info = get_version_info()
        if args.check_updates:
            cli_remote, seed_remote = await asyncio.gather(
                fetch_latest_cli_version(),
                update_seed_catalog(check_only=True),
            )
            info["remote"] = {"cli": cli_remote, "seed": seed_remote}
        if args.as_json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            s = info["seed"]
            print(f"open-audio-finder  v{info['version']} ({info['installMethod']}, Python {info['pythonVersion']}, {info['platform']})")
            print(f"seed catalog       v{s['seedVersion']} ({s['source']}, {s['count']} tracks)")
            print(f"seed path          {s['path']}")
            print(f"dynamic sniffer    {'available (Playwright)' if info['dynamicBrowserAvailable'] else 'not installed (install with --dynamic)'}")
            if args.check_updates and "remote" in info:
                cli_r = info["remote"]["cli"]
                seed_r = info["remote"]["seed"]
                print(
                    f"latest cli         {cli_r.get('latestVersion') or 'unavailable'}"
                    f"{'  <-- update available (`open-audio-finder update`)' if cli_r.get('updateAvailable') else '  (up to date)'}"
                )
                print(
                    f"latest seed        {seed_r.get('remoteVersion') or 'unavailable'}"
                    f"{'  <-- update available (`open-audio-finder seed update`)' if seed_r.get('updateAvailable') else '  (up to date)'}"
                )
        return 0

    if args.command == "update":
        res = await self_update_cli(
            check_only=args.check,
            dynamic=args.dynamic,
            with_seed=args.with_seed,
            force=args.force,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "seed":
        if args.seed_action == "info":
            seed_info = get_active_seed_info()
            entries = load_seed_catalog()
            hosts = Counter(e.source_host for e in entries)
            payload: dict[str, Any] = {
                **seed_info,
                "totalEntries": len(entries),
                "byHost": dict(hosts.most_common(15)),
            }
            if args.sample:
                hits = search_seed_catalog(args.sample, limit=args.limit)
                payload["sample"] = [{"title": t.title, "artist": t.artist, "audioUrl": t.audio_url} for t in hits]
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if args.seed_action == "update":
            res = await update_seed_catalog(url=args.url, check_only=args.check, force=args.force)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1

        if args.seed_action == "reset":
            print(json.dumps(reset_user_seed(), ensure_ascii=False, indent=2))
            return 0

        if args.seed_action == "build":
            extra_rows: list[dict[str, Any]] = []
            stealth_bridge = StealthFetcherBridge(enabled=args.stealth)
            if args.queries_file:
                extra_rows = await _collect_live_rows_from_queries(
                    Path(args.queries_file).expanduser().resolve(),
                    per_query_limit=args.per_query_limit,
                    concurrency=args.concurrency,
                    enable_dynamic=not args.no_dynamic,
                    stealth=stealth_bridge,
                )
            res = build_seed_release_bundle(
                out_dir=Path(args.out_dir).expanduser().resolve(),
                source_files=[Path(p) for p in (args.from_json or [])],
                extra_rows=extra_rows,
                merge_existing=not args.no_merge,
                seed_version=args.seed_version,
                download_url=args.download_url,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

    if args.command == "seed-stats":
        seed_info = get_active_seed_info()
        entries = load_seed_catalog()
        hosts = Counter(e.source_host for e in entries)
        payload = {**seed_info, "totalEntries": len(entries), "byHost": dict(hosts.most_common(15))}
        if args.sample:
            hits = search_seed_catalog(args.sample, limit=args.limit)
            payload["sample"] = [{"title": t.title, "artist": t.artist, "audioUrl": t.audio_url} for t in hits]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "probe":
        results = await asyncio.gather(*(probe_stream(u) for u in args.urls))
        print(
            json.dumps(
                [
                    {
                        "url": r.url,
                        "playable": r.playable,
                        "status": r.status,
                        "contentType": r.content_type,
                        "contentLength": r.content_length,
                        "reason": r.reason,
                    }
                    for r in results
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "search":
        res = await discover_and_verify(
            args.query,
            intent=args.intent,
            limit=args.limit,
            probe=not args.no_probe,
            use_seed=not args.no_seed,
            seed_only=args.seed_only,
            trust_seed=args.trust_seed,
            enable_web_crawl=not args.no_web_crawl,
            enable_dynamic_sniff=not args.no_dynamic,
            max_hops=args.max_hops,
            allow_previews=args.allow_previews,
            allow_covers=args.allow_covers,
            stealth=StealthFetcherBridge(enabled=args.stealth),
        )
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "crawl":
        seed_list: list = list(args.seed or [])
        stealth_bridge = StealthFetcherBridge(enabled=args.stealth)
        if args.seeds_file:
            raw_seeds = json.loads(Path(args.seeds_file).read_text(encoding="utf-8"))
            if isinstance(raw_seeds, list):
                seed_list.extend(raw_seeds)
        if not seed_list:
            seed_list = await search_web_audio_seeds(args.query, max_seeds=12, stealth=stealth_bridge)
        cands, pages, dyn = await crawl_web_audio_pages(
            query=args.query,
            seeds=seed_list,
            max_hops=args.max_hops,
            max_pages=args.max_pages,
            enable_dynamic_sniff=not args.no_dynamic,
            stealth=stealth_bridge,
        )
        verified, probed, rejected = await probe_tracks(cands)
        ranked = rank_and_deduplicate_tracks(verified, args.query, limit=args.limit, require_relevance=False)
        print(
            json.dumps(
                {
                    "query": args.query,
                    "seedCount": len(seed_list),
                    "pagesCrawled": pages,
                    "dynamicPagesSniffed": dyn,
                    "stealthPagesFetched": stealth_bridge.stats.successes,
                    "rawCandidates": len(cands),
                    "probedCount": probed,
                    "rejectedCount": rejected,
                    "trackCount": len(ranked),
                    "tracks": [t.to_dict() for t in ranked],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "build":
        if not args.out and not args.webdav_url:
            raise SystemExit("build requires at least --out <file.m3u8> or --webdav-url <url>")
        res = await discover_and_verify(
            args.query,
            intent=args.intent,
            limit=args.limit,
            probe=not args.no_probe,
            use_seed=not args.no_seed,
            seed_only=args.seed_only,
            trust_seed=args.trust_seed,
            enable_web_crawl=not args.no_web_crawl,
            enable_dynamic_sniff=not args.no_dynamic,
            stealth=StealthFetcherBridge(enabled=args.stealth),
        )
        is_mzbox = args.mzbox or args.out.endswith(".mzlist.m3u8")
        m3u = format_m3u8(
            name=args.name or args.query,
            description=args.description,
            tracks=res.tracks,
            profile="extended" if (is_mzbox or args.profile == "extended") else "standard",
            playlist_header="#MZBOX-PLAYLIST:1" if is_mzbox else "",
            playlist_meta_prefix="#MZBOX-META:" if is_mzbox else "#EXT-PLAYLIST-META:",
            track_meta_prefix="#EXT-MZBOX:" if is_mzbox else "#EXT-AUDIO-META:",
        )
        if args.out:
            out_p = Path(args.out).resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(m3u, encoding="utf-8")
        upload_res = None
        if args.webdav_url:
            remote_name = Path(args.out).name if args.out else f"{args.name or args.query}.m3u8"
            upload_res = await upload_webdav(
                base_url=args.webdav_url,
                remote_folder=args.webdav_folder,
                remote_filename=remote_name,
                content=m3u,
                user=args.webdav_user,
                password=args.webdav_pass,
            )
        print(
            json.dumps(
                {
                    **({"outPath": args.out} if args.out else {}),
                    **({"upload": upload_res} if upload_res else {}),
                    "trackCount": len(res.tracks),
                    "seedHits": res.seed_hits,
                    "webCrawlPages": res.web_crawl_pages,
                    "dynamicPagesSniffed": res.dynamic_pages_sniffed,
                    "stealthPagesFetched": res.stealth_pages_fetched,
                    "probedCount": res.probed_count,
                    "rejectedCount": res.rejected_count,
                    "tracks": [
                        {"title": t.title, "artist": t.artist, "sourceName": t.source_name, "audioUrl": t.audio_url}
                        for t in res.tracks
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "audit":
        raw = Path(args.in_path).read_text(encoding="utf-8")
        name, tracks = parse_m3u8(raw)
        http_tracks = [t for t in tracks if t.audio_url.startswith(("http://", "https://"))]
        local_tracks = [t for t in tracks if not t.audio_url.startswith(("http://", "https://"))]
        healthy_http, _, _ = await probe_tracks(http_tracks)
        healthy_urls = {t.audio_url for t in healthy_http}
        healthy = [*local_tracks, *healthy_http]
        dead = [{"title": t.title, "url": t.audio_url} for t in http_tracks if t.audio_url not in healthy_urls]
        if args.out_path:
            Path(args.out_path).write_text(format_m3u8(name=name, tracks=healthy, profile=args.profile), encoding="utf-8")
        print(json.dumps({"total": len(tracks), "healthy": len(healthy), "deadCount": len(dead), "dead": dead}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "configure":
        cfg_path = Path(args.config_path).expanduser().resolve() if args.config_path else DEFAULT_CONFIG_PATH
        cloud_patch: dict[str, Any] = {}
        if args.webdav_url:
            cloud_patch["provider"] = "webdav"
            cloud_patch["baseUrl"] = args.webdav_url.strip()
        if args.webdav_folder:
            cloud_patch["remoteFolder"] = args.webdav_folder.strip()
        if args.webdav_user:
            cloud_patch["user"] = args.webdav_user.strip()
        if args.webdav_pass:
            cloud_patch["pass"] = args.webdav_pass
        if args.webdav_token:
            cloud_patch["bearerToken"] = args.webdav_token.strip()
        search_patch: dict[str, Any] = {}
        if args.searxng_url:
            search_patch["searxngUrl"] = args.searxng_url.strip()

        if cloud_patch or search_patch:
            saved = save_config(cloud=cloud_patch or None, search=search_patch or None, config_path=cfg_path)
            print(json.dumps({"ok": True, "configPath": str(cfg_path), "config": redact_config(saved)}, ensure_ascii=False, indent=2))
        else:
            current = load_config(Path(args.config_path).expanduser().resolve() if args.config_path else None)
            print(json.dumps({"configPath": str(cfg_path), "config": redact_config(current)}, ensure_ascii=False, indent=2))
        return 0

    def _extract_webdav_explicit() -> tuple[Path | None, dict[str, str]]:
        cfg_p = Path(args.config_path).expanduser().resolve() if getattr(args, "config_path", "") else None
        exp = {
            k: v
            for k, v in {
                "base_url": getattr(args, "webdav_url", ""),
                "remote_folder": getattr(args, "webdav_folder", ""),
                "user": getattr(args, "webdav_user", ""),
                "password": getattr(args, "webdav_pass", ""),
                "bearer_token": getattr(args, "webdav_token", ""),
            }.items()
            if v
        }
        return cfg_p, exp

    if args.command == "inbox":
        cfg_p, exp = _extract_webdav_explicit()
        listing = await list_webdav_inbox_once(
            config_path=cfg_p,
            explicit=exp,
            request_id=args.request_id,
            include_done=args.include_done,
        )
        print(json.dumps(listing, ensure_ascii=False, indent=2))
        return 0

    if args.command == "write-outbox":
        cfg_p, exp = _extract_webdav_explicit()
        res = await write_webdav_outbox_receipt(
            request_id=args.request_id,
            status=args.status,
            playlist_path=args.playlist_path,
            track_count=args.track_count,
            message=args.message,
            protocol=args.protocol,
            config_path=cfg_p,
            explicit=exp,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "watch":
        cfg_p, exp = _extract_webdav_explicit()
        stealth_bridge = StealthFetcherBridge(enabled=args.stealth)

        async def _tick() -> list[dict[str, Any]]:
            if args.cloud:
                return await process_webdav_inbox_once(
                    config_path=cfg_p,
                    explicit=exp,
                    request_id=args.request_id,
                    use_seed=not args.no_seed,
                    seed_only=args.seed_only,
                    trust_seed=args.trust_seed,
                    enable_web_crawl=not args.no_web_crawl,
                    enable_dynamic_sniff=not args.no_dynamic,
                    stealth=stealth_bridge,
                )
            return await process_local_inbox_once(
                Path(args.watch_dir).expanduser().resolve(),
                request_id=args.request_id,
                use_seed=not args.no_seed,
                seed_only=args.seed_only,
                trust_seed=args.trust_seed,
                enable_web_crawl=not args.no_web_crawl,
                enable_dynamic_sniff=not args.no_dynamic,
                stealth=stealth_bridge,
            )

        if args.once:
            processed = await _tick()
            print(json.dumps(processed, ensure_ascii=False, indent=2))
            return 0

        interval_sec = max(1.0, float(args.interval or 5000) / 1000.0)
        while True:
            processed = await _tick()
            if processed:
                print(json.dumps(processed, ensure_ascii=False, indent=2), flush=True)
            await asyncio.sleep(interval_sec)

    return 1


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    try:
        code = asyncio.run(_run(args))
    except KeyboardInterrupt:
        code = 130
    sys.exit(code)


if __name__ == "__main__":
    main()
