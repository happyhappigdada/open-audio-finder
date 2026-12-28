"""Unit tests for open-audio-finder WebDAV & local inbox/outbox mailbox support."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from open_audio_finder import mailbox
from open_audio_finder.cli import _build_parser
from open_audio_finder.models import DiscoveryResult, Track
from open_audio_finder.playlist import is_loopback_url, upload_webdav


def test_derive_webdav_shared_root() -> None:
    assert mailbox.derive_webdav_shared_root("baidu/MZBox/playlists") == "baidu/MZBox"
    assert mailbox.derive_webdav_shared_root("/baidu/MZBox/playlists/") == "baidu/MZBox"
    assert mailbox.derive_webdav_shared_root("playlists") == ""
    assert mailbox.derive_webdav_shared_root("baidu/MZBox") == "baidu/MZBox"
    assert mailbox.derive_webdav_shared_root("") == ""


def test_is_loopback_url() -> None:
    assert is_loopback_url("http://127.0.0.1:5244/dav") is True
    assert is_loopback_url("http://localhost:5244/dav") is True
    assert is_loopback_url("https://dav.jianguoyun.com/dav") is False


def test_extract_structured_queries_from_task() -> None:
    assert mailbox.extract_structured_queries_from_task({"songs": ["陈奕迅 陀飞轮", "邓丽君 月亮代表我的心"]}) == [
        "陈奕迅 陀飞轮",
        "邓丽君 月亮代表我的心",
    ]
    assert mailbox.extract_structured_queries_from_task({"query": "周杰伦 晴天", "prompt": "ignored"}) == [
        "周杰伦 晴天"
    ]
    assert mailbox.extract_structured_queries_from_task(
        {"prompt": "生成华语歌手「李圣杰」歌单，包含《痴心绝对》和《手放开》"}
    ) == ["李圣杰 痴心绝对", "李圣杰 手放开"]
    assert mailbox.extract_structured_queries_from_task({"prompt": "整理「邓丽君」的经典老歌"}) == ["邓丽君"]
    assert mailbox.extract_structured_queries_from_task({"prompt": "Late night jazz piano\nsecond line"}) == [
        "Late night jazz piano"
    ]


def test_config_save_load_and_redact(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    mailbox.save_config(
        cloud={
            "provider": "webdav",
            "baseUrl": "http://127.0.0.1:5244/dav",
            "remoteFolder": "baidu/MZBox/playlists",
            "user": "admin",
            "pass": "supersecret",
        },
        search={"searxngUrl": "http://127.0.0.1:18888", "tavilyApiKey": "tvly-secret"},
        config_path=cfg_path,
    )
    loaded = mailbox.load_config(cfg_path)
    assert loaded["cloud"]["pass"] == "supersecret"
    redacted = mailbox.redact_config(loaded)
    assert redacted["cloud"]["pass"] == "***configured***"
    assert redacted["search"]["tavilyApiKey"] == "***configured***"
    assert redacted["cloud"]["baseUrl"] == "http://127.0.0.1:5244/dav"

    resolved = mailbox.resolve_webdav_mailbox_config(config_path=cfg_path)
    assert resolved["shared_root"] == "baidu/MZBox"
    assert resolved["inbox_folder"] == "baidu/MZBox/inbox"
    assert resolved["outbox_folder"] == "baidu/MZBox/outbox"
    assert resolved["playlists_folder"] == "baidu/MZBox/playlists"


@pytest.mark.asyncio
async def test_upload_webdav_preserve_extension() -> None:
    uploaded: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "MKCOL":
            return httpx.Response(201)
        if request.method == "PUT":
            uploaded[unquote(request.url.path)] = request.content
            return httpx.Response(201)
        return httpx.Response(405)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await upload_webdav(
            base_url="http://127.0.0.1:5244/dav",
            remote_folder="baidu/MZBox/outbox",
            remote_filename="req_123.json",
            content='{"status":"done"}\n',
            content_type="application/json; charset=utf-8",
            preserve_extension=True,
            client=client,
        )
    assert res["ok"] is True
    assert res["remotePath"] == "/baidu/MZBox/outbox/req_123.json"
    assert "/dav/baidu/MZBox/outbox/req_123.json" in uploaded


@pytest.mark.asyncio
async def test_process_local_inbox_once_done_and_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir(parents=True)
    (inbox_dir / "req_ok.json").write_text(
        json.dumps(
            {
                "protocol": "mzbox.agent.task.v1",
                "requestId": "req_ok",
                "query": "Teresa Teng",
                "limit": 4,
                "output": {"suggestedFilename": "teresa.mzlist.m3u8"},
            }
        ),
        encoding="utf-8",
    )
    (inbox_dir / "req_empty.json").write_text(
        json.dumps(
            {
                "protocol": "mzbox.agent.task.v1",
                "requestId": "req_empty",
                "query": "Nonexistent Track XYZ",
                "output": {"suggestedFilename": "empty.mzlist.m3u8"},
            }
        ),
        encoding="utf-8",
    )

    async def fake_discover(query: str, **kwargs) -> DiscoveryResult:
        if "Teresa" in query:
            return DiscoveryResult(
                query=query,
                tracks=[
                    Track(
                        id="trk_1",
                        title="月亮代表我的心",
                        artist="邓丽君",
                        audio_url="https://archive.org/download/demo/moon.mp3",
                        duration_ms=210000,
                        source_name="Internet Archive",
                        verified_playable=True,
                    )
                ],
                seed_hits=1,
                probed_count=1,
            )
        return DiscoveryResult(query=query, tracks=[], seed_hits=0, probed_count=0)

    monkeypatch.setattr(mailbox, "discover_and_verify", fake_discover)

    processed = await mailbox.process_local_inbox_once(tmp_path, enable_dynamic_sniff=False)
    by_id = {r["requestId"]: r for r in processed}
    assert by_id["req_ok"]["status"] == "done"
    assert by_id["req_ok"]["playlistPath"] == "/MZBox/playlists/teresa.mzlist.m3u8"
    assert by_id["req_ok"]["trackCount"] == 1
    assert by_id["req_empty"]["status"] == "blocked"
    assert by_id["req_empty"]["trackCount"] == 0

    m3u_text = (tmp_path / "playlists" / "teresa.mzlist.m3u8").read_text(encoding="utf-8")
    assert "#MZBOX-PLAYLIST:1" in m3u_text
    assert "#MZBOX-META:" in m3u_text
    assert "#EXT-MZBOX:" in m3u_text
    assert "https://archive.org/download/demo/moon.mp3" in m3u_text

    # Second pass skips req_ok (already done), only retries req_empty
    second = await mailbox.process_local_inbox_once(tmp_path, enable_dynamic_sniff=False)
    assert [r["requestId"] for r in second] == ["req_empty"]

    # Explicit request_id re-processes even when already done
    targeted = await mailbox.process_local_inbox_once(tmp_path, request_id="req_ok", enable_dynamic_sniff=False)
    assert [r["requestId"] for r in targeted] == ["req_ok"]


@pytest.mark.asyncio
async def test_process_webdav_inbox_once_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "config.json"
    mailbox.save_config(
        cloud={
            "provider": "webdav",
            "baseUrl": "http://127.0.0.1:5244/dav",
            "remoteFolder": "baidu/MZBox/playlists",
            "user": "admin",
            "pass": "secret",
        },
        config_path=cfg_path,
    )

    files: dict[str, str] = {
        "/dav/baidu/MZBox/inbox/req_cloud_1.json": json.dumps(
            {
                "protocol": "mzbox.agent.task.v1",
                "requestId": "req_cloud_1",
                "prompt": "帮我找「陈奕迅」的《陀飞轮》",
                "output": {"suggestedFilename": "eason.mzlist.m3u8"},
            },
            ensure_ascii=False,
        )
    }

    def dav_handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        if request.method == "MKCOL":
            return httpx.Response(201)
        if request.method == "PROPFIND":
            norm = path.rstrip("/")
            children = [p for p in files if p.startswith(norm + "/") and "/" not in p[len(norm) + 1 :]]
            hrefs = "".join(f"<D:response><D:href>{p}</D:href></D:response>" for p in [norm + "/", *children])
            return httpx.Response(207, text=f'<?xml version="1.0"?><D:multistatus xmlns:D="DAV:">{hrefs}</D:multistatus>')
        if request.method == "GET":
            if path in files:
                return httpx.Response(200, text=files[path])
            return httpx.Response(404)
        if request.method == "PUT":
            files[path] = request.content.decode("utf-8")
            return httpx.Response(201)
        return httpx.Response(405)

    async def fake_discover(query: str, **kwargs) -> DiscoveryResult:
        return DiscoveryResult(
            query=query,
            tracks=[
                Track(
                    id="eason_1",
                    title="陀飞轮",
                    artist="陈奕迅",
                    audio_url="https://cdn.example.org/eason-tourbillon.mp3",
                    duration_ms=278000,
                    source_name="musify.club",
                    verified_playable=True,
                )
            ],
            seed_hits=0,
            probed_count=1,
        )

    monkeypatch.setattr(mailbox, "discover_and_verify", fake_discover)

    async with httpx.AsyncClient(transport=httpx.MockTransport(dav_handler)) as client:
        processed = await mailbox.process_webdav_inbox_once(
            config_path=cfg_path,
            request_id="req_cloud_1",
            enable_dynamic_sniff=False,
            client=client,
        )

    assert len(processed) == 1
    assert processed[0]["status"] == "done"
    assert processed[0]["playlistPath"] == "/MZBox/playlists/eason.mzlist.m3u8"
    assert "/dav/baidu/MZBox/playlists/eason.mzlist.m3u8" in files
    assert "/dav/baidu/MZBox/outbox/req_cloud_1.json" in files
    outbox = json.loads(files["/dav/baidu/MZBox/outbox/req_cloud_1.json"])
    assert outbox["status"] == "done"
    assert outbox["trackCount"] == 1


def test_cli_parser_accepts_mailbox_subcommands() -> None:
    parser = _build_parser()
    ns = parser.parse_args(["watch", "--cloud", "--once", "--request-id", "req_42"])
    assert ns.command == "watch"
    assert ns.cloud is True
    assert ns.once is True
    assert ns.request_id == "req_42"

    ns_cfg = parser.parse_args(["configure", "--show"])
    assert ns_cfg.command == "configure"
    assert ns_cfg.show is True
