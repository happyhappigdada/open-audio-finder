"""Self-update, versioned seed catalog management, seed builder, and version introspection."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import httpx

from . import (
    BUNDLED_SEED_FALLBACK_VERSION,
    DEFAULT_SEED_MANIFEST_URL,
    FALLBACK_SEED_MANIFEST_URL,
    GITHUB_LATEST_RELEASE_API,
    RAW_PYPROJECT_URL,
    REPO_GIT_URL,
    REPO_URL,
    USER_AGENT,
    __version__,
)
from .catalogs import DEFAULT_SEED_PATH, clear_seed_cache
from .intelligence import normalize_for_match


def get_user_data_dir() -> Path:
    """Return a cross-platform writable data directory for user-updated seeds."""
    override = (os.environ.get("OAF_DATA_DIR") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "open-audio-finder"
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return Path(xdg).expanduser() / "open-audio-finder"
    return Path.home() / ".local" / "share" / "open-audio-finder"


def get_user_seed_path() -> Path:
    return get_user_data_dir() / "seed_catalog.json.gz"


def parse_version_tuple(raw: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(raw or ""))
    return tuple(int(n) for n in nums) if nums else (0,)


def is_newer_version(remote: str, local: str) -> bool:
    r = parse_version_tuple(remote)
    l = parse_version_tuple(local)
    max_len = max(len(r), len(l))
    r_pad = r + (0,) * (max_len - len(r))
    l_pad = l + (0,) * (max_len - len(l))
    return r_pad > l_pad


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def read_seed_metadata(path: Path) -> dict[str, Any]:
    """Read seed version, generatedAt, count, and sha256 from a `.json.gz` or `.json` seed file."""
    if not path.exists():
        return {"exists": False, "path": str(path)}
    try:
        if path.suffix == ".gz":
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                decoded = json.load(fh)
        else:
            decoded = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"exists": True, "valid": False, "path": str(path), "error": str(exc)}

    if isinstance(decoded, list):
        items = decoded
        meta: dict[str, Any] = {}
    elif isinstance(decoded, dict):
        items = decoded.get("items") if isinstance(decoded.get("items"), list) else []
        meta = decoded
    else:
        return {"exists": True, "valid": False, "path": str(path), "error": "Unexpected JSON root type"}

    seed_ver = str(meta.get("seedVersion") or meta.get("version") or "").strip()
    if not seed_ver:
        seed_ver = BUNDLED_SEED_FALLBACK_VERSION if path.resolve() == DEFAULT_SEED_PATH.resolve() else "unknown"
    return {
        "exists": True,
        "valid": True,
        "schemaVersion": int(meta.get("schemaVersion") or 1),
        "seedVersion": seed_ver,
        "generatedAt": str(meta.get("generatedAt") or ""),
        "count": len(items),
        "sizeBytes": path.stat().st_size,
        "sha256": compute_sha256(path),
        "path": str(path),
    }


def resolve_active_seed_path(explicit_path: Path | None = None) -> tuple[Path, str]:
    """Resolve the active seed catalog path & source label (`custom`, `user-updated`, or `bundled`)."""
    if explicit_path is not None:
        return explicit_path.resolve(), "custom"
    env_override = (os.environ.get("OAF_SEED_PATH") or "").strip()
    if env_override:
        p = Path(env_override).expanduser().resolve()
        if p.exists():
            return p, "custom"

    user_seed = get_user_seed_path()
    bundled_seed = DEFAULT_SEED_PATH.resolve()
    if user_seed.exists():
        u_meta = read_seed_metadata(user_seed)
        if u_meta.get("valid") and u_meta.get("count", 0) > 0:
            if not bundled_seed.exists():
                return user_seed.resolve(), "user-updated"
            b_meta = read_seed_metadata(bundled_seed)
            # Prefer user-updated seed unless the bundled seed is strictly newer
            if not is_newer_version(str(b_meta.get("seedVersion", "0")), str(u_meta.get("seedVersion", "0"))):
                return user_seed.resolve(), "user-updated"
    return bundled_seed, "bundled"


def get_active_seed_info(explicit_path: Path | None = None) -> dict[str, Any]:
    active_path, source = resolve_active_seed_path(explicit_path)
    active_meta = read_seed_metadata(active_path)
    bundled_meta = read_seed_metadata(DEFAULT_SEED_PATH.resolve())
    user_path = get_user_seed_path()
    return {
        "seedVersion": active_meta.get("seedVersion", BUNDLED_SEED_FALLBACK_VERSION),
        "schemaVersion": active_meta.get("schemaVersion", 1),
        "generatedAt": active_meta.get("generatedAt", ""),
        "count": active_meta.get("count", 0),
        "sizeBytes": active_meta.get("sizeBytes", 0),
        "sha256": active_meta.get("sha256", ""),
        "source": source,
        "path": str(active_path),
        "bundledVersion": bundled_meta.get("seedVersion", BUNDLED_SEED_FALLBACK_VERSION),
        "userSeedPath": str(user_path),
        "hasUserOverride": user_path.exists(),
    }


def detect_install_method() -> tuple[str, Path | None]:
    """Detect how open-audio-finder was installed (`editable-git`, `uv-tool`, `pipx`, or `pip`)."""
    pkg_dir = Path(__file__).resolve().parent
    # Editable checkout: <repo>/src/open_audio_finder
    repo_root = pkg_dir.parent.parent
    if (repo_root / ".git").exists() and (repo_root / "pyproject.toml").exists():
        return "editable-git", repo_root

    exe_str = str(Path(sys.executable).resolve()).replace("\\", "/").lower()
    if "/uv/tools/" in exe_str:
        return "uv-tool", None
    if "/pipx/venvs/" in exe_str:
        return "pipx", None
    return "pip", None


def is_dynamic_browser_installed() -> bool:
    return importlib.util.find_spec("playwright") is not None


def get_version_info(explicit_seed_path: Path | None = None) -> dict[str, Any]:
    method, repo_root = detect_install_method()
    return {
        "name": "open-audio-finder",
        "version": __version__,
        "pythonVersion": platform.python_version(),
        "platform": f"{platform.system()} {platform.machine()}".strip(),
        "installMethod": method,
        **({"repoRoot": str(repo_root)} if repo_root else {}),
        "dynamicBrowserAvailable": is_dynamic_browser_installed(),
        "repoUrl": REPO_URL,
        "seed": get_active_seed_info(explicit_seed_path),
    }


# ---------------------------------------------------------------------------
# Remote Version Checks (CLI + Seed Manifest)
# ---------------------------------------------------------------------------


async def fetch_latest_cli_version(client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Check GitHub Releases API (with fallback to `main` pyproject.toml) for latest CLI version."""
    owns = client is None
    active = client or httpx.AsyncClient(follow_redirects=True, trust_env=True)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    try:
        try:
            resp = await active.get(GITHUB_LATEST_RELEASE_API, headers=headers, timeout=8.0)
            if resp.status_code == 200:
                data = resp.json()
                tag = str(data.get("tag_name") or "").strip().lstrip("vV")
                if tag and re.match(r"^\d+\.\d+", tag):
                    return {
                        "latestVersion": tag,
                        "source": "github-release",
                        "releaseUrl": str(data.get("html_url") or REPO_URL),
                        "updateAvailable": is_newer_version(tag, __version__),
                    }
        except Exception:
            pass

        resp2 = await active.get(RAW_PYPROJECT_URL, headers={"User-Agent": USER_AGENT}, timeout=8.0)
        if resp2.status_code == 200:
            m = re.search(r'^version\s*=\s*["\']([^"\']+)["\']', resp2.text, re.M)
            if m:
                ver = m.group(1).strip()
                return {
                    "latestVersion": ver,
                    "source": "github-main",
                    "releaseUrl": REPO_URL,
                    "updateAvailable": is_newer_version(ver, __version__),
                }
        return {"latestVersion": None, "source": "unavailable", "updateAvailable": False}
    except Exception as exc:
        return {"latestVersion": None, "source": "error", "error": str(exc), "updateAvailable": False}
    finally:
        if owns:
            await active.aclose()


async def fetch_remote_seed_manifest(
    manifest_url: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any] | None:
    """Fetch remote `seed-manifest.json` from custom URL, GitHub Releases, or raw GitHub `seed/`."""
    urls: list[str] = []
    for candidate in (
        (manifest_url or "").strip(),
        (os.environ.get("OAF_SEED_MANIFEST_URL") or "").strip(),
        DEFAULT_SEED_MANIFEST_URL,
        FALLBACK_SEED_MANIFEST_URL,
    ):
        if candidate and candidate not in urls:
            urls.append(candidate)

    owns = client is None
    active = client or httpx.AsyncClient(follow_redirects=True, trust_env=True)
    try:
        for url in urls:
            try:
                resp = await active.get(url, headers={"User-Agent": USER_AGENT}, timeout=10.0)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if isinstance(data, dict) and data.get("seedVersion") and data.get("downloadUrl"):
                    data["_manifestUrl"] = url
                    return data
            except Exception:
                continue
        return None
    finally:
        if owns:
            await active.aclose()


async def update_seed_catalog(
    *,
    url: str = "",
    check_only: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Check and optionally download + atomically install the newest seed catalog."""
    local_info = get_active_seed_info()
    local_ver = str(local_info.get("seedVersion") or "0")

    async with httpx.AsyncClient(follow_redirects=True, trust_env=True) as client:
        direct_gz = bool(url and url.lower().endswith((".json.gz", ".gz")))
        if direct_gz:
            manifest: dict[str, Any] = {
                "seedVersion": "custom",
                "downloadUrl": url,
                "sha256": "",
                "_manifestUrl": url,
            }
        else:
            found = await fetch_remote_seed_manifest(url or None, client=client)
            if not found:
                return {
                    "ok": False,
                    "updated": False,
                    "localVersion": local_ver,
                    "error": "Could not fetch remote seed-manifest.json (check network or pass --url).",
                }
            manifest = found

        remote_ver = str(manifest.get("seedVersion") or "").strip()
        download_url = str(manifest.get("downloadUrl") or "").strip()
        expected_sha = str(manifest.get("sha256") or "").strip().lower()
        has_update = direct_gz or force or is_newer_version(remote_ver, local_ver)

        if check_only:
            return {
                "ok": True,
                "updated": False,
                "updateAvailable": has_update,
                "localVersion": local_ver,
                "localSource": local_info.get("source"),
                "remoteVersion": remote_ver,
                "remoteCount": manifest.get("count"),
                "downloadUrl": download_url,
                "manifestUrl": manifest.get("_manifestUrl"),
            }

        if not has_update:
            return {
                "ok": True,
                "updated": False,
                "upToDate": True,
                "localVersion": local_ver,
                "remoteVersion": remote_ver,
                "path": local_info.get("path"),
            }

        dest = get_user_seed_path()
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(prefix="seed_dl_", suffix=".json.gz", dir=str(dest.parent))
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)

        try:
            async with client.stream("GET", download_url, headers={"User-Agent": USER_AGENT}, timeout=60.0) as resp:
                if resp.status_code != 200:
                    return {
                        "ok": False,
                        "updated": False,
                        "error": f"Failed downloading seed catalog: HTTP {resp.status_code} ({download_url})",
                    }
                with tmp_path.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(65536):
                        fh.write(chunk)

            actual_sha = compute_sha256(tmp_path)
            if expected_sha and actual_sha.lower() != expected_sha:
                return {
                    "ok": False,
                    "updated": False,
                    "error": f"SHA-256 mismatch: expected {expected_sha}, got {actual_sha}",
                }

            meta = read_seed_metadata(tmp_path)
            if not meta.get("valid") or meta.get("count", 0) <= 0:
                return {
                    "ok": False,
                    "updated": False,
                    "error": f"Downloaded file failed seed integrity validation: {meta.get('error', '0 entries')}",
                }

            os.replace(str(tmp_path), str(dest))
            clear_seed_cache()
            return {
                "ok": True,
                "updated": True,
                "previousVersion": local_ver,
                "newVersion": meta.get("seedVersion", remote_ver),
                "count": meta.get("count"),
                "sha256": actual_sha,
                "path": str(dest),
            }
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def reset_user_seed() -> dict[str, Any]:
    user_seed = get_user_seed_path()
    removed = False
    if user_seed.exists():
        user_seed.unlink()
        removed = True
        clear_seed_cache()
    return {"ok": True, "removed": removed, "activeSeed": get_active_seed_info()}


# ---------------------------------------------------------------------------
# Seed Builder / Publisher Helper (for periodic full-search seed releases)
# ---------------------------------------------------------------------------


def _extract_seed_rows_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Extract normalized seed-catalog row dicts from existing seed files, search outputs, or benchmark reports."""
    rows: list[dict[str, Any]] = []

    def _to_row(obj: dict[str, Any]) -> dict[str, Any] | None:
        audio_url = str(obj.get("directAudioUrl") or obj.get("audioUrl") or obj.get("audio_url") or obj.get("url") or "").strip()
        if not audio_url.startswith(("http://", "https://")):
            return None
        title = str(obj.get("title") or "").strip()
        artist = str(obj.get("artist") or "").strip()
        if not title:
            return None
        row: dict[str, Any] = {
            "title": title,
            "artist": artist or "Unknown Artist",
            "directAudioUrl": audio_url,
        }
        if obj.get("album"):
            row["album"] = str(obj["album"]).strip()
        if obj.get("coverUrl") or obj.get("cover_url"):
            row["coverUrl"] = str(obj.get("coverUrl") or obj.get("cover_url")).strip()
        if obj.get("sourcePageUrl") or obj.get("source_page_url"):
            row["url"] = str(obj.get("sourcePageUrl") or obj.get("source_page_url")).strip()
        elif obj.get("url") and str(obj.get("url")) != audio_url:
            row["url"] = str(obj["url"]).strip()
        if obj.get("sourceHost"):
            row["sourceHost"] = str(obj["sourceHost"]).strip()
        elif obj.get("sourceName") or obj.get("source_name"):
            row["sourceHost"] = str(obj.get("sourceName") or obj.get("source_name")).replace("Seed Catalog · ", "").strip()
        dur = obj.get("durationMs") if obj.get("durationMs") is not None else obj.get("duration_ms")
        if isinstance(dur, (int, float)) and dur > 0:
            row["durationMs"] = int(dur)
        fsize = obj.get("fileSizeBytes") if obj.get("fileSizeBytes") is not None else obj.get("file_size_bytes")
        if isinstance(fsize, (int, float)) and fsize > 0:
            row["fileSizeBytes"] = int(fsize)
        mirrors = obj.get("mirrorAudioUrls") or obj.get("mirror_audio_urls")
        if isinstance(mirrors, list) and mirrors:
            row["mirrorAudioUrls"] = [str(m) for m in mirrors if isinstance(m, str) and m.startswith(("http://", "https://"))]
        return row

    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                r = _to_row(item)
                if r:
                    rows.append(r)
    elif isinstance(payload, dict):
        for key in ("items", "tracks"):
            if isinstance(payload.get(key), list):
                for item in payload[key]:
                    if isinstance(item, dict):
                        if item.get("ok") is False:
                            continue
                        r = _to_row(item)
                        if r:
                            rows.append(r)
        if isinstance(payload.get("results"), list):
            for res in payload["results"]:
                if isinstance(res, dict) and isinstance(res.get("tracks"), list):
                    for item in res["tracks"]:
                        if isinstance(item, dict) and item.get("ok") is not False:
                            r = _to_row(item)
                            if r:
                                rows.append(r)
    return rows


def build_seed_release_bundle(
    *,
    out_dir: Path,
    source_files: Iterable[Path] = (),
    extra_rows: Iterable[dict[str, Any]] = (),
    merge_existing: bool = True,
    seed_version: str = "",
    download_url: str = "",
) -> dict[str, Any]:
    """Merge existing & newly discovered verified tracks into a versioned `seed_catalog.json.gz` + `seed-manifest.json`."""
    version_str = (seed_version or "").strip() or datetime.now(timezone.utc).strftime("%Y.%m.%d")
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    collected: list[dict[str, Any]] = []
    if merge_existing:
        active_path, _ = resolve_active_seed_path()
        if active_path.exists():
            with gzip.open(active_path, "rt", encoding="utf-8") as fh:
                collected.extend(_extract_seed_rows_from_payload(json.load(fh)))

    for fp in source_files:
        p = Path(fp).expanduser().resolve()
        if not p.exists():
            continue
        if p.suffix == ".gz":
            with gzip.open(p, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
        else:
            data = json.loads(p.read_text(encoding="utf-8"))
        collected.extend(_extract_seed_rows_from_payload(data))

    collected.extend(extra_rows)

    # Deduplicate cleanly: newer entries overwrite older duplicates by audio URL or artist+title
    dedup_by_key: dict[str, dict[str, Any]] = {}
    seen_urls: set[str] = set()
    for row in collected:
        audio_url = str(row.get("directAudioUrl") or "").strip()
        if not audio_url:
            continue
        key = f"{normalize_for_match(row.get('artist', ''))}|{normalize_for_match(row.get('title', ''))}"
        if audio_url in seen_urls and key in dedup_by_key:
            continue
        seen_urls.add(audio_url)
        dedup_by_key[key if len(key) > 3 else audio_url] = row

    final_items = list(dedup_by_key.values())
    out_dir.mkdir(parents=True, exist_ok=True)
    seed_out = out_dir / "seed_catalog.json.gz"
    manifest_out = out_dir / "seed-manifest.json"

    envelope = {
        "schemaVersion": 1,
        "seedVersion": version_str,
        "generatedAt": generated_at,
        "count": len(final_items),
        "items": final_items,
    }
    with gzip.open(seed_out, "wt", encoding="utf-8", compresslevel=9) as fh:
        json.dump(envelope, fh, ensure_ascii=False, separators=(",", ":"))

    sha = compute_sha256(seed_out)
    dl_url = (download_url or "").strip() or f"{REPO_URL}/releases/latest/download/seed_catalog.json.gz"
    manifest = {
        "schemaVersion": 1,
        "seedVersion": version_str,
        "generatedAt": generated_at,
        "count": len(final_items),
        "sizeBytes": seed_out.stat().st_size,
        "sha256": sha,
        "downloadUrl": dl_url,
        "minCliVersion": "0.2.0",
    }
    manifest_out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "seedVersion": version_str,
        "generatedAt": generated_at,
        "count": len(final_items),
        "sizeBytes": seed_out.stat().st_size,
        "sha256": sha,
        "seedPath": str(seed_out),
        "manifestPath": str(manifest_out),
        "publishHint": f"gh release create seed-v{version_str} {seed_out} {manifest_out} --title 'Seed Catalog {version_str}'",
    }


# ---------------------------------------------------------------------------
# CLI Self-Update
# ---------------------------------------------------------------------------


def _build_self_update_command(method: str, repo_root: Path | None, *, dynamic: bool = False) -> list[str]:
    extra = "[dynamic]" if dynamic else ""
    git_spec = f"open-audio-finder{extra} @ {REPO_GIT_URL}" if extra else REPO_GIT_URL

    if method == "editable-git" and repo_root is not None:
        return ["git", "-C", str(repo_root), "pull", "--ff-only"]
    if method == "uv-tool":
        uv_bin = shutil.which("uv") or "uv"
        cmd = [uv_bin, "tool", "install", "--force", "--upgrade", "--python", "3.12"]
        if dynamic:
            cmd.extend(["--with", "playwright>=1.48.0"])
        cmd.append(REPO_GIT_URL)
        return cmd
    if method == "pipx":
        pipx_bin = shutil.which("pipx") or "pipx"
        return [pipx_bin, "install", "--force", git_spec]
    return [sys.executable, "-m", "pip", "install", "--upgrade", git_spec]


async def self_update_cli(
    *,
    check_only: bool = False,
    dynamic: bool | None = None,
    with_seed: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Check for newer CLI release on GitHub and self-update using the active installation manager."""
    method, repo_root = detect_install_method()
    keep_dynamic = is_dynamic_browser_installed() if dynamic is None else dynamic
    remote = await fetch_latest_cli_version()
    cmd = _build_self_update_command(method, repo_root, dynamic=keep_dynamic)

    result: dict[str, Any] = {
        "currentVersion": __version__,
        "latestVersion": remote.get("latestVersion"),
        "updateAvailable": bool(remote.get("updateAvailable")),
        "installMethod": method,
        "command": " ".join(cmd),
    }

    if check_only:
        if with_seed:
            result["seed"] = await update_seed_catalog(check_only=True)
        return {"ok": True, **result}

    if not force and remote.get("latestVersion") and not remote.get("updateAvailable"):
        result["upToDate"] = True
        result["updated"] = False
        if with_seed:
            result["seed"] = await update_seed_catalog(check_only=False, force=False)
        return {"ok": True, **result}

    proc = await asyncio.to_thread(
        subprocess.run,
        cmd,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return {
            "ok": False,
            "updated": False,
            **result,
            "exitCode": proc.returncode,
            "stderr": (proc.stderr or proc.stdout or "").strip()[-800:],
        }

    # For editable git checkouts, also re-sync uv dependencies if uv is installed
    if method == "editable-git" and repo_root is not None and shutil.which("uv"):
        sync_cmd = ["uv", "--directory", str(repo_root), "sync"]
        if keep_dynamic:
            sync_cmd.extend(["--extra", "dynamic"])
        await asyncio.to_thread(subprocess.run, sync_cmd, capture_output=True, text=True)

    result["updated"] = True
    if with_seed:
        result["seed"] = await update_seed_catalog(check_only=False, force=force)
    return {"ok": True, **result}
