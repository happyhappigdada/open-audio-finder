"""Offline tests for the Scrapling StealthyFetcher fallback (no browser needed)."""

from __future__ import annotations

from typing import Any

import pytest
from scrapling.engines.toolbelt.custom import Response as ScraplingResponse

import open_audio_finder.crawler as crawler
from open_audio_finder.crawler import (
    WebSeed,
    crawl_web_audio_pages,
    fetch_with_stealth_fallback,
    is_challenge_page,
    search_musify_club,
)
from open_audio_finder.stealth import StealthFetcherBridge

CHALLENGE_HTML = (
    '<html><head><title>Just a moment...</title></head>'
    '<body><div class="cf-turnstile"></div></body></html>'
)


def test_js_browser_check_pages_are_detected_as_challenges() -> None:
    musify_check = (
        '<!DOCTYPE html><html lang="ru"><head><title>Проверка браузера…</title></head>'
        '<body><div>Проверяем браузер…</div><script>location.replace("/__mzverify?n=...")</script></body></html>'
    )
    assert is_challenge_page("https://musify.club/search", musify_check) is True
    assert is_challenge_page(
        "https://example.org/", "<html><head><title>Checking your browser before accessing</title></head></html>"
    ) is True
    # Ordinary pages must not be misclassified by the broadened markers.
    assert is_challenge_page(
        "https://example.org/", "<html><head><title>Example - Song</title></head><body><audio src='x.mp3'></audio></body></html>"
    ) is False


def make_response(url: str, html: str, *, status: int = 200) -> ScraplingResponse:
    return ScraplingResponse(
        url,
        html,
        status,
        "OK" if status == 200 else "Forbidden",
        {},
        {"content-type": "text/html; charset=utf-8"},
        {},
        _log=False,
    )


class FakeStealthFetcher:
    """Mimics Scrapling.fetchers.StealthyFetcher's async_fetch classmethod."""

    def __init__(self, result: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result = result

    async def async_fetch(self, url: str, **kwargs: Any) -> Any:
        self.calls.append({"url": url, **kwargs})
        result = self._result
        if isinstance(result, Exception):
            raise result
        return result


@pytest.mark.asyncio
async def test_challenge_triggers_stealth_with_cloudflare_solver(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fast_get(url: str, **kwargs: Any) -> ScraplingResponse:
        return make_response(url, CHALLENGE_HTML, status=403)

    monkeypatch.setattr(crawler.AsyncFetcher, "get", fake_fast_get)

    solved_html = '<html><head><title>Example - Song</title></head><body><audio src="https://cdn.example.org/song.mp3"></audio></body></html>'
    fake = FakeStealthFetcher(make_response("https://music.example.org/song/1", solved_html))
    bridge = StealthFetcherBridge(
        enabled=True,
        solve_cloudflare=True,
        timeout_ms=60_000,
        fetcher=fake,
        real_chrome=False,
    )

    resp, body, used_stealth = await fetch_with_stealth_fallback(
        "https://music.example.org/song/1",
        stealth=bridge,
        params={"q": "abc def"},
        headers={"Referer": "https://search.example.org/"},
    )

    assert used_stealth is True
    assert resp is not None and resp.status == 200
    assert "song.mp3" in body
    assert bridge.stats.attempts == 1 and bridge.stats.successes == 1

    assert len(fake.calls) == 1
    call = fake.calls[0]
    # Query params must be folded into the browser URL (StealthyFetcher takes no params kwarg).
    assert call["url"] == "https://music.example.org/song/1?q=abc+def"
    assert call["solve_cloudflare"] is True
    assert call["timeout"] == 60_000
    assert call["headless"] is True
    assert call["extra_headers"] == {"Referer": "https://search.example.org/"}


@pytest.mark.asyncio
async def test_normal_page_never_launches_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    normal = make_response("https://music.example.org/song/2", "<html><body>normal page</body></html>")

    async def fake_fast_get(url: str, **kwargs: Any) -> ScraplingResponse:
        return normal

    monkeypatch.setattr(crawler.AsyncFetcher, "get", fake_fast_get)

    fake = FakeStealthFetcher(make_response("https://music.example.org/song/2", "<html>never used</html>"))
    bridge = StealthFetcherBridge(enabled=True, fetcher=fake, real_chrome=False)

    resp, body, used_stealth = await fetch_with_stealth_fallback(
        "https://music.example.org/song/2", stealth=bridge
    )

    assert resp is normal and "normal page" in body
    assert used_stealth is False
    assert fake.calls == []
    assert bridge.stats.attempts == 0


@pytest.mark.asyncio
async def test_stealth_respects_disable_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fast_get(url: str, **kwargs: Any) -> ScraplingResponse:
        return make_response(url, CHALLENGE_HTML, status=403)

    monkeypatch.setattr(crawler.AsyncFetcher, "get", fake_fast_get)

    fake = FakeStealthFetcher(make_response("https://music.example.org/song/1", "<html>solved</html>"))
    bridge = StealthFetcherBridge(enabled=False, fetcher=fake, real_chrome=False)

    resp, _, used_stealth = await fetch_with_stealth_fallback(
        "https://music.example.org/song/1", stealth=bridge
    )

    assert used_stealth is False
    assert resp is not None and resp.status == 403
    assert fake.calls == []


@pytest.mark.asyncio
async def test_unresolved_challenge_cools_down_host(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fast_get(url: str, **kwargs: Any) -> ScraplingResponse:
        return make_response(url, CHALLENGE_HTML, status=403)

    monkeypatch.setattr(crawler.AsyncFetcher, "get", fake_fast_get)

    fake = FakeStealthFetcher(make_response("https://blocked.example.org/song/1", CHALLENGE_HTML, status=403))
    bridge = StealthFetcherBridge(
        enabled=True,
        fetcher=fake,
        real_chrome=False,
        max_failures_per_host=1,
        cooldown_sec=300,
    )

    _, _, used_first = await fetch_with_stealth_fallback("https://blocked.example.org/song/1", stealth=bridge)
    assert used_first is False
    assert len(fake.calls) == 1
    assert bridge.stats.failures == 1
    assert bridge.is_host_blocked("https://blocked.example.org/song/2") is True

    # The host is cooling down: no second browser launch for another link on it.
    _, _, used_second = await fetch_with_stealth_fallback("https://blocked.example.org/song/2", stealth=bridge)
    assert used_second is False
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_missing_browser_marks_bridge_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fast_get(url: str, **kwargs: Any) -> ScraplingResponse:
        return make_response(url, CHALLENGE_HTML, status=403)

    monkeypatch.setattr(crawler.AsyncFetcher, "get", fake_fast_get)

    fake = FakeStealthFetcher(RuntimeError("Executable doesn't exist at /tmp/chromium; run playwright install"))
    bridge = StealthFetcherBridge(enabled=True, fetcher=fake, real_chrome=False)

    _, _, used = await fetch_with_stealth_fallback("https://music.example.org/song/1", stealth=bridge)
    assert used is False
    assert bridge.is_available() is False
    assert "Executable doesn't exist" in bridge.unavailable_reason
    assert len(fake.calls) == 1

    # Once the browser runtime is missing, further pages do not retry it.
    await fetch_with_stealth_fallback("https://music.example.org/song/2", stealth=bridge)
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_crawl_uses_stealth_to_extract_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fast_get(url: str, **kwargs: Any) -> ScraplingResponse:
        return make_response(url, CHALLENGE_HTML, status=403)

    monkeypatch.setattr(crawler.AsyncFetcher, "get", fake_fast_get)

    solved_html = (
        "<html><head><title>Example - Song</title></head><body>"
        '<audio src="https://cdn.example.org/tracks/song.mp3"></audio>'
        "</body></html>"
    )
    fake = FakeStealthFetcher(make_response("https://music.example.org/song/1", solved_html))
    bridge = StealthFetcherBridge(enabled=True, fetcher=fake, real_chrome=False)

    tracks, pages, dyn = await crawl_web_audio_pages(
        query="Example Song",
        seeds=[WebSeed(url="https://music.example.org/song/1", anchor_text="Example Song")],
        max_hops=1,
        max_pages=1,
        enable_dynamic_sniff=False,
        stealth=bridge,
    )

    assert pages == 1 and dyn == 0
    assert [t.audio_url for t in tracks] == ["https://cdn.example.org/tracks/song.mp3"]
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_musify_search_falls_back_to_stealth(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fast_get(url: str, **kwargs: Any) -> ScraplingResponse:
        if "musify.club/search" in url:
            return make_response(url, CHALLENGE_HTML, status=403)
        return make_response(url, "<html></html>")

    monkeypatch.setattr(crawler.AsyncFetcher, "get", fake_fast_get)

    solved_html = (
        "<html><body>"
        '<div class="playlist__item" data-artist="Example" data-name="Song" '
        'data-track-id="42" data-copyrighted="false">'
        '<a href="/track/42/song">Song</a><a href="/track/dl/42/song">Download</a></div>'
        "</body></html>"
    )
    fake = FakeStealthFetcher(make_response("https://musify.club/search?searchText=Example+Song", solved_html))
    bridge = StealthFetcherBridge(enabled=True, fetcher=fake, real_chrome=False)

    tracks = await search_musify_club(["Example Song"], limit=3, stealth=bridge)

    assert len(tracks) == 1
    assert tracks[0].audio_url == "https://musify.club/track/pl/42/song"
    assert len(fake.calls) == 1
