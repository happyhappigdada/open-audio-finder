"""Scrapling ``StealthyFetcher`` bridge for Cloudflare Turnstile / CAPTCHA gates.

The primary crawler uses Scrapling's fast ``AsyncFetcher`` (Chrome TLS/HTTP2
impersonation through curl_cffi).  Some sites still answer that request with a
Cloudflare managed challenge / Turnstile / hCaptcha interstitial, or with a
plain WAF 403/429/503.  For those responses only, this module can retry the
page through Scrapling's Chromium-based ``StealthyFetcher`` with
``solve_cloudflare=True`` (the browser path is slow, so it is strictly a
fallback — it is never used for ordinary 200 responses).

Environment overrides:
  OAF_STEALTH=0|1                 enable/disable the fallback (default: 1)
  OAF_STEALTH_SOLVE_CLOUDFLARE=0  use stealth browser without the CF solver
  OAF_STEALTH_TIMEOUT_MS=60000    per-page browser timeout (milliseconds)
  OAF_STEALTH_WAIT_MS=800         extra settle time after the page loads
  OAF_STEALTH_HEADLESS=0          launch a visible browser (manual/headful use)
  OAF_STEALTH_REAL_CHROME=0|1     force system Chrome on/off (default: auto)
  OAF_STEALTH_COOLDOWN_SEC=180    skip a host for this long after repeated failures
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger(__name__)

DEFAULT_STEALTH_TIMEOUT_MS = 60_000
DEFAULT_STEALTH_WAIT_MS = 800
DEFAULT_STEALTH_COOLDOWN_SEC = 180.0
DEFAULT_STEALTH_MAX_FAILURES = 2

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}
# Exceptions that mean the browser runtime itself is missing rather than the
# target site misbehaving.  Retrying a different site cannot possibly help.
_BROWSER_MISSING_MARKERS = (
    "executable doesn't exist",
    "executable does not exist",
    "playwright install",
    "chromium distribution",
    "browser was not found",
)


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    return default


def env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


def stealth_enabled_by_default() -> bool:
    """Whether the StealthyFetcher fallback is enabled when no flag is passed."""
    return env_bool("OAF_STEALTH", True)


def _system_chrome_available() -> bool:
    """Best-effort detection of an installed Google Chrome (Scrapling real_chrome)."""
    if sys.platform == "darwin":
        candidates = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ]
        return any(p.exists() for p in candidates)
    if sys.platform == "win32":
        for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
            if base and (Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe").exists():
                return True
        return False
    return any(shutil.which(name) for name in ("google-chrome", "google-chrome-stable", "google-chrome-beta", "chromium"))


def _host_of(url: str) -> str:
    try:
        return (urlparse(str(url)).hostname or "").lower()
    except Exception:
        return ""


@dataclass
class StealthStats:
    """Counters for bridge activity (useful for CLI result payloads)."""

    attempts: int = 0
    successes: int = 0
    failures: int = 0
    last_error: str = ""

    def snapshot(self) -> "StealthStats":
        return StealthStats(self.attempts, self.successes, self.failures, self.last_error)


class StealthFetcherBridge:
    """Async bridge to Scrapling's ``StealthyFetcher``.

    ``StealthyFetcher.async_fetch`` is used when available (Scrapling >= 0.4);
    older releases only expose the synchronous ``fetch`` and are dispatched via
    ``asyncio.to_thread``.  Browser invocations are serialized by a semaphore
    because each fallback starts a full browser process.

    Callers are expected to call :meth:`mark_failure` / :meth:`mark_success`
    after inspecting the response (the bridge cannot import the crawler's
    challenge detector without creating a circular import).
    """

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        solve_cloudflare: bool | None = None,
        timeout_ms: int | None = None,
        wait_ms: int | None = None,
        headless: bool | None = None,
        real_chrome: bool | None = None,
        concurrency: int = 1,
        cooldown_sec: float | None = None,
        max_failures_per_host: int = DEFAULT_STEALTH_MAX_FAILURES,
        fetcher: Any | None = None,
        proxy: str | None = None,
    ) -> None:
        self.enabled = stealth_enabled_by_default() if enabled is None else bool(enabled)
        self.solve_cloudflare = (
            env_bool("OAF_STEALTH_SOLVE_CLOUDFLARE", True) if solve_cloudflare is None else bool(solve_cloudflare)
        )
        self.timeout_ms = max(1_000, int(timeout_ms if timeout_ms is not None else env_int("OAF_STEALTH_TIMEOUT_MS", DEFAULT_STEALTH_TIMEOUT_MS)))
        self.wait_ms = max(0, int(wait_ms if wait_ms is not None else env_int("OAF_STEALTH_WAIT_MS", DEFAULT_STEALTH_WAIT_MS)))
        self.headless = env_bool("OAF_STEALTH_HEADLESS", True) if headless is None else bool(headless)
        if real_chrome is None:
            raw = (os.environ.get("OAF_STEALTH_REAL_CHROME") or "").strip().lower()
            self.real_chrome = (raw in _TRUTHY) if raw else _system_chrome_available()
        else:
            self.real_chrome = bool(real_chrome)
        self.cooldown_sec = float(
            cooldown_sec if cooldown_sec is not None else env_int("OAF_STEALTH_COOLDOWN_SEC", int(DEFAULT_STEALTH_COOLDOWN_SEC))
        )
        self.max_failures_per_host = max(1, int(max_failures_per_host))
        self.proxy = (proxy or os.environ.get("OAF_STEALTH_PROXY") or "").strip() or None

        self._sem = asyncio.Semaphore(max(1, int(concurrency)))
        self._fetcher: Any | None = fetcher
        self._unavailable = False
        self.unavailable_reason = ""
        self._host_failures: dict[str, int] = {}
        self._host_blocked_until: dict[str, float] = {}
        self.stats = StealthStats()

    # ------------------------------------------------------------------ state
    def is_available(self) -> bool:
        if self._unavailable:
            return False
        try:
            self._get_fetcher()
        except Exception:
            return False
        return True

    def is_host_blocked(self, url: str) -> bool:
        until = self._host_blocked_until.get(_host_of(url))
        return bool(until and time.monotonic() < until)

    def mark_failure(self, url: str) -> None:
        """Record a failed challenge solve and cool down the host after N failures."""
        self.stats.failures += 1
        host = _host_of(url)
        self._host_failures[host] = self._host_failures.get(host, 0) + 1
        if self._host_failures[host] >= self.max_failures_per_host:
            self._host_blocked_until[host] = time.monotonic() + self.cooldown_sec
            log.debug("StealthyFetcher cooling down %s for %.0fs after %d failures", host, self.cooldown_sec, self._host_failures[host])

    def mark_success(self, url: str) -> None:
        self.stats.successes += 1
        host = _host_of(url)
        self._host_failures.pop(host, None)
        self._host_blocked_until.pop(host, None)

    def _get_fetcher(self) -> Any:
        if self._fetcher is not None:
            return self._fetcher
        from scrapling.fetchers import StealthyFetcher

        self._fetcher = StealthyFetcher
        return self._fetcher

    # ------------------------------------------------------------------ fetch
    async def fetch(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        solve_cloudflare: bool | None = None,
    ) -> Any | None:
        """Fetch ``url`` through Scrapling's StealthyFetcher, or return None."""
        if not self.enabled or self._unavailable or self.is_host_blocked(url):
            return None

        async with self._sem:
            if self._unavailable or self.is_host_blocked(url):
                return None
            try:
                fetcher = self._get_fetcher()
            except Exception as exc:
                self._mark_unavailable(f"Scrapling StealthyFetcher unavailable: {exc}")
                return None

            solve = self.solve_cloudflare if solve_cloudflare is None else bool(solve_cloudflare)
            kwargs: dict[str, Any] = {
                "headless": self.headless,
                "solve_cloudflare": solve,
                "timeout": self.timeout_ms,
                "wait": self.wait_ms,
                "retries": 1,
                "retry_delay": 0.5,
                "locale": "zh-CN",
                "block_ads": True,
                "real_chrome": self.real_chrome,
            }
            if headers:
                kwargs["extra_headers"] = dict(headers)
            if proxy or self.proxy:
                kwargs["proxy"] = proxy or self.proxy

            self.stats.attempts += 1
            try:
                async_fetch = getattr(fetcher, "async_fetch", None)
                if callable(async_fetch):
                    return await async_fetch(url, **kwargs)
                # Scrapling versions without async_fetch: run the sync API in a thread.
                fetch = getattr(fetcher, "fetch")
                return await asyncio.to_thread(fetch, url, **kwargs)
            except Exception as exc:
                msg = str(exc) or exc.__class__.__name__
                self.stats.last_error = msg
                if any(marker in msg.lower() for marker in _BROWSER_MISSING_MARKERS):
                    self._mark_unavailable(msg)
                else:
                    self.mark_failure(url)
                    log.debug("StealthyFetcher fetch failed for %s: %s", url, msg)
                return None

    def _mark_unavailable(self, reason: str) -> None:
        self._unavailable = True
        self.unavailable_reason = reason
        self.stats.last_error = reason
        self.stats.failures += 1
        log.warning("Scrapling StealthyFetcher fallback disabled: %s", reason)


__all__ = [
    "DEFAULT_STEALTH_TIMEOUT_MS",
    "StealthFetcherBridge",
    "StealthStats",
    "env_bool",
    "env_int",
    "stealth_enabled_by_default",
]
