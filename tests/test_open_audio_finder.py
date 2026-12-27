"""Comprehensive offline unit tests for open-audio-finder."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from open_audio_finder.catalogs import load_seed_catalog, search_seed_catalog
from open_audio_finder.crawler import extract_audio_and_links_from_html, is_challenge_page
from open_audio_finder.intelligence import (
    cjk_script_variants,
    fold_latin_and_clean_connectors,
    is_cover_or_derivative_track,
    is_non_music_track,
    lookup_builtin_artist_aliases,
    normalize_uploader_track,
    rank_and_deduplicate_tracks,
    smart_tokenize,
    to_simplified_cjk,
    to_traditional_cjk,
)
from open_audio_finder.models import Track
from open_audio_finder.playlist import format_m3u8, parse_m3u8
from open_audio_finder.prober import probe_stream
from open_audio_finder.updater import (
    build_seed_release_bundle,
    get_version_info,
    is_newer_version,
    read_seed_metadata,
)


def test_cjk_normalization_and_seed_catalog_recall() -> None:
    assert to_simplified_cjk("優客李林 認錯") == "优客李林 认错"
    assert to_traditional_cjk("优客李林 认错") == "優客李林 認錯"
    assert cjk_script_variants("优客李林") == ["优客李林", "優客李林"]
    assert fold_latin_and_clean_connectors("李聖傑 feat. 張國榮") == "李圣杰 张国荣"

    entries = load_seed_catalog()
    assert len(entries) == 7844

    eason = search_seed_catalog("陈奕迅 陀飞轮", limit=5)
    assert len(eason) >= 1
    assert "陀飛輪" in eason[0].title

    # Piano instrumental cover in seed must be blocked for vocal query, allowed with allow_covers=True
    assert len(search_seed_catalog("李圣杰 痴心绝对", limit=5)) == 0
    assert len(search_seed_catalog("李圣杰 痴心绝对", allow_covers=True, limit=5)) >= 1

    leslie = search_seed_catalog("张国荣", intent="artist", limit=5)
    assert len(leslie) >= 2


def test_anti_cover_anti_mismatch_and_multilingual_guards() -> None:
    # Single-char CJK/Kana preserved
    assert smart_tokenize("嵐") == ["岚"]
    assert "Arashi" in lookup_builtin_artist_aliases("嵐")
    assert "Teresa Teng" in lookup_builtin_artist_aliases("邓丽君")

    # Non-music & cover/remix/ringtone/_Rmx_ guards
    assert is_non_music_track(Track("1", "美國之音慢速英語聽力", "VOA", "https://example.com/a.mp3")) is True
    assert is_cover_or_derivative_track(
        Track("2", "Blinding Lights (Remix)", "DJ X", "https://x/a.mp3"),
        user_query="The Weeknd Blinding Lights",
    ) is True
    assert is_cover_or_derivative_track(
        Track("3", "陈奕迅_陀飞轮(Jacky11_Bounce_Rmx_粤语)", "Unknown", "https://x/a.mp3"),
        user_query="陳奕迅 陀飛輪",
    ) is True
    assert is_cover_or_derivative_track(
        Track("4", "Blinding Lights (Remix)", "DJ X", "https://x/a.mp3"),
        user_query="The Weeknd Blinding Lights remix",
    ) is False

    # Searching "邓丽君" must NEVER return "蔡琴" even if URL mentions deng-lijun
    teresa_ranked = rank_and_deduplicate_tracks(
        [
            Track("a", "恰似你的温柔", "蔡琴", "https://archive.org/download/deng-lijun-collection/caiqin.mp3", file_size_bytes=4_500_000),
            Track("b", "月亮代表我的心", "邓丽君", "https://archive.org/download/teresa/moon.mp3", file_size_bytes=4_200_000),
        ],
        "邓丽君",
        intent="artist",
    )
    assert [t.artist for t in teresa_ranked] == ["邓丽君"]

    # Repeated-word artist & short-article title guard
    jose_ranked = rank_and_deduplicate_tracks(
        [
            Track("a", "El Triste (Revisitado)", "José José", "https://archive.org/download/jj/el-triste.mp3", file_size_bytes=4_500_000),
            Track("b", "219 - Tan triste y tan lejos de Dios", "Jose", "https://api.audius.co/v1/tracks/1/stream", file_size_bytes=4_500_000),
        ],
        "José José El Triste",
        intent="song",
    )
    assert len(jose_ranked) == 1 and jose_ranked[0].artist == "José José"

    # Ambiguous 3-word English song
    blondie_ranked = rank_and_deduplicate_tracks(
        [Track("a", "Call Me", "Blondie", "https://archive.org/download/b/call-me.mp3", file_size_bytes=5_000_000)],
        "Blondie Call Me",
        intent="song",
    )
    assert len(blondie_ranked) == 1

    # Archive description context isolates song titles from sibling tracks
    sibling = rank_and_deduplicate_tracks(
        [
            Track("a", "月亮代表我的心", "邓丽君", "https://archive.org/download/tt/moon.mp3", file_size_bytes=4_500_000, archive_context="邓丽君 月亮代表我的心 路边的野花不要采"),
            Track("b", "路边的野花不要采", "邓丽君", "https://archive.org/download/tt/flower.mp3", file_size_bytes=4_500_000, archive_context="邓丽君 月亮代表我的心 路边的野花不要采"),
        ],
        "邓丽君 月亮代表我的心",
        intent="song",
    )
    assert [t.title for t in sibling] == ["月亮代表我的心"]

    # Uploader normalization (`Title / Artist` and never overwriting matched artist)
    norm_ko = normalize_uploader_track(
        Track("k", "15.창밖의 여자 / 조용필", "포에버뮤직카페 김현우", "https://archive.org/download/x/a.mp3", source_name="Internet Archive"),
        user_query="조용필 창밖의 여자",
    )
    assert norm_ko.artist == "조용필"
    assert norm_ko.title == "15.창밖의 여자"

    # Album intent accepts expanded tracklist tracks and rejects unrelated artists
    alb = rank_and_deduplicate_tracks(
        [
            Track("a", "海阔天空", "Beyond", "https://archive.org/download/b/1.mp3", file_size_bytes=5_000_000),
            Track("b", "Legends From Beyond The Galactic Terrorvortex", "Gloryhammer", "https://hearthis.at/2.mp3", file_size_bytes=5_000_000),
        ],
        "Beyond Beyond The Legend",
        intent="album",
        expanded_track_titles=["海阔天空", "光辉岁月"],
    )
    assert [t.artist for t in alb] == ["Beyond"]


@pytest.mark.asyncio
async def test_probe_stream_head_range_referer_and_html_rejection() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ok.mp3":
            return httpx.Response(200, headers={"content-type": "audio/mpeg", "content-length": "4200000"})
        if request.url.path == "/range.mp3":
            if request.method == "HEAD":
                return httpx.Response(405)
            return httpx.Response(206, headers={"content-type": "audio/mpeg", "content-range": "bytes 0-1023/5120000"}, content=b"\x00" * 16)
        if request.url.path == "/referer.mp3":
            if request.headers.get("referer") == "https://music.example.com/song/1":
                return httpx.Response(200, headers={"content-type": "audio/mpeg", "content-length": "3800000"})
            return httpx.Response(403)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html>not audio</html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r1 = await probe_stream("https://cdn.example.com/ok.mp3", client=client)
        assert r1.playable and r1.content_length == 4_200_000

        r2 = await probe_stream("https://cdn.example.com/range.mp3", client=client)
        assert r2.playable and r2.content_length == 5_120_000

        r3 = await probe_stream(
            "https://cdn.example.com/referer.mp3",
            referer="https://music.example.com/song/1",
            client=client,
        )
        assert r3.playable and r3.content_length == 3_800_000

        r4 = await probe_stream("https://cdn.example.com/page.html", client=client)
        assert not r4.playable


@pytest.mark.asyncio
async def test_html_extractor_parses_cjk_and_skips_turnstile() -> None:
    sample_html = """
    <html><head><title>B.B.Queens《おどるポンポコリン》MP3下载</title></head>
    <body>
      <div data-mp3="https://cdn.example.org/tracks/odoru.mp3"></div>
      <a href="/song/2">B.B.Queens Next Track</a>
    </body></html>
    """
    cands, links = await extract_audio_and_links_from_html(
        "https://music.example.org/song/1",
        sample_html,
        query_tokens=["queens", "odoru"],
    )
    assert len(cands) == 1
    assert cands[0].artist == "B.B.Queens"
    assert cands[0].title == "おどるポンポコリン"
    assert cands[0].audio_url == "https://cdn.example.org/tracks/odoru.mp3"
    assert len(links) == 1

    # Challenge / Turnstile page MUST be cleanly skipped
    cands_ch, links_ch = await extract_audio_and_links_from_html(
        "https://music.example.org/song/1",
        '<html><head><title>Just a moment...</title></head><body><div class="cf-turnstile"></div></body></html>',
        query_tokens=["queens"],
    )
    assert cands_ch == [] and links_ch == []

    # Normal Bing SERP mentioning cf-turnstile-wrapper inside JS config must NOT be misclassified
    bing_html = '<html><head><title>Hold On mp3 - Search</title></head><body><script>var cfg="cf-turnstile-wrapper";</script><li class="b_algo"><h2><a href="https://example.org/song">Hold On</a></h2></li></body></html>'
    assert is_challenge_page("https://www.bing.com/search?q=Hold+On+mp3", bing_html) is False
    assert is_challenge_page("https://qcaptcha.so.com/verify", "<html></html>") is True


def test_versioning_and_seed_release_builder(tmp_path: Path) -> None:
    assert is_newer_version("0.3.0", "0.2.0") is True
    assert is_newer_version("2027.01.15", "2026.12.27") is True
    assert is_newer_version("2026.12.27", "2026.12.27") is False
    assert is_newer_version("0.1.9", "0.2.0") is False

    ver = get_version_info()
    assert ver["version"] == "0.2.0"
    assert ver["seed"]["count"] >= 7000
    assert ver["seed"]["seedVersion"]

    src_json = tmp_path / "extra.json"
    src_json.write_text(
        '{"tracks": [{"title": "To be free", "artist": "嵐", "audioUrl": "https://cdn.example.org/to-be-free.mp3", "sourceName": "gequbao.com"}]}',
        encoding="utf-8",
    )
    out_dir = tmp_path / "release_seed"
    res = build_seed_release_bundle(
        out_dir=out_dir,
        source_files=[src_json],
        merge_existing=False,
        seed_version="2027.01.01",
    )
    assert res["ok"] is True
    assert res["count"] == 1
    meta = read_seed_metadata(out_dir / "seed_catalog.json.gz")
    assert meta["valid"] is True
    assert meta["seedVersion"] == "2027.01.01"
    assert meta["count"] == 1
    assert (out_dir / "seed-manifest.json").exists()


def test_m3u8_standard_and_mzbox_extended_roundtrip() -> None:
    tracks = [
        Track("t1", "月亮代表我的心", "邓丽君", "https://cdn.example.org/moon.mp3", album="经典", duration_ms=210_000, file_size_bytes=4_200_000),
    ]
    m3u_ext = format_m3u8(
        name="Teresa Classics",
        tracks=tracks,
        profile="extended",
        playlist_header="#MZBOX-PLAYLIST:1",
        playlist_meta_prefix="#MZBOX-META:",
        track_meta_prefix="#EXT-MZBOX:",
    )
    assert "#MZBOX-PLAYLIST:1" in m3u_ext
    name, parsed = parse_m3u8(m3u_ext)
    assert name == "Teresa Classics"
    assert len(parsed) == 1
    assert parsed[0].artist == "邓丽君"
    assert parsed[0].title == "月亮代表我的心"
    assert parsed[0].duration_ms == 210_000
