"""Data models for tracks, probe results, and search outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Track:
    id: str
    title: str
    artist: str
    audio_url: str
    album: str = ""
    genre: str = ""
    cover_url: str | None = None
    duration_ms: int | None = None
    file_size_bytes: int | None = None
    source_name: str = ""
    source_page_url: str | None = None
    mirror_audio_urls: list[str] = field(default_factory=list)
    from_seed: bool = False
    is_radio: bool = False
    verified_playable: bool = False
    content_type: str | None = None
    seed_score: int = 0
    uploader: str | None = None
    archive_context: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "genre": self.genre,
            "audioUrl": self.audio_url,
            "coverUrl": self.cover_url,
            "durationMs": self.duration_ms,
            "fileSizeBytes": self.file_size_bytes,
            "sourceName": self.source_name,
            "sourcePageUrl": self.source_page_url,
            "verifiedPlayable": self.verified_playable,
        }
        if self.content_type:
            d["contentType"] = self.content_type
        if self.from_seed:
            d["fromSeed"] = True
        if self.is_radio:
            d["isRadio"] = True
        if self.mirror_audio_urls:
            d["mirrorAudioUrls"] = list(self.mirror_audio_urls)
        if self.uploader:
            d["uploader"] = self.uploader
        return d


@dataclass
class ProbeResult:
    playable: bool
    url: str
    status: int | None = None
    content_type: str | None = None
    content_length: int | None = None
    reason: str = ""
    skipped: bool = False


@dataclass
class QueryEntities:
    intent: str
    raw_query: str
    detected_artist: str = ""
    artist_split_ambiguous: bool = False
    collab_artists: list[str] = field(default_factory=list)
    detected_title: str = ""
    detected_album: str = ""
    artist_aliases: list[str] = field(default_factory=list)
    title_aliases: list[str] = field(default_factory=list)


@dataclass
class ScoreResult:
    accepted: bool
    relevance: int
    reliability: int
    score: int
    reasons: list[str] = field(default_factory=list)


@dataclass
class DiscoveryResult:
    query: str
    tracks: list[Track]
    expanded_queries: list[str] = field(default_factory=list)
    seed_hits: int = 0
    web_crawl_pages: int = 0
    dynamic_pages_sniffed: int = 0
    stealth_pages_fetched: int = 0
    probed_count: int = 0
    rejected_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "expandedQueries": self.expanded_queries,
            "seedHits": self.seed_hits,
            "webCrawlPages": self.web_crawl_pages,
            "dynamicPagesSniffed": self.dynamic_pages_sniffed,
            "stealthPagesFetched": self.stealth_pages_fetched,
            "probedCount": self.probed_count,
            "rejectedCount": self.rejected_count,
            "trackCount": len(self.tracks),
            "tracks": [t.to_dict() for t in self.tracks],
        }
