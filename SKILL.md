---
name: open-audio-finder
description: High-recall public web audio discovery, live stream verification, #EXTM3U / .mzlist.m3u8 playlist builder, and WebDAV/local /MZBox/inbox -> /outbox async helper CLI powered by Python + Scrapling + Playwright + versioned Seed Catalog. Use whenever the user asks to discover verified full-length playable public audio streams, build or audit .m3u8 / .mzlist.m3u8 playlists, or process /MZBox/inbox/ helper tasks.
---

# Open Audio Finder Skill (`open-audio-finder` / `oaf`)

`open-audio-finder` (short alias `oaf`) is a high-recall Python + Scrapling CLI and Agent Skill for discovering **verified, full-length, original playable public web audio streams**, exporting standards-compliant `#EXTM3U` / `.m3u8` / `.mzlist.m3u8` playlists, and processing asynchronous `/MZBox/inbox/` -> `/MZBox/playlists/` + `/MZBox/outbox/` tasks over WebDAV or local synced folders.

## Core Principles

1. **Always use the `open-audio-finder` / `oaf` CLI**: Do not invent or guess audio URLs. Every returned track is verified via `HEAD`/`Range` audio stream probing (or explicit `--trust-seed` from the versioned bundled seed catalog).
2. **Original full-length audio first**: Automatically rejects 30-second store previews, karaoke/backing tracks, covers/remixes, mismatched artists, and non-music speech/news unless explicitly requested.
3. **Compliance guardrail**: Skips login walls, paywalls, and commercial streaming subscriptions; discovers only publicly accessible audio streams.
4. **Honest receipts**: If zero verified playable streams are found for a task, report `blocked` cleanly without fabricating URLs.

---

## Quick Start Commands

### 1. Search verified playable audio (JSON output)

```bash
# Single song (strict title + original artist matching)
open-audio-finder search -q "陈奕迅 陀飞轮" --intent song

# Artist curation (cross-script aliases CN/JP/KR/EN)
oaf search -q "邓丽君" --intent artist --limit 10

# Album expansion
oaf search -q "周杰伦 范特西" --intent album --limit 12
```

### 2. Build `.m3u8` or `.mzlist.m3u8` playlists

```bash
# Standard #EXTM3U playlist
oaf build -q "宇多田ヒカル" --intent artist --limit 12 --out ./utada.m3u8

# MZBox extended playlist (#MZBOX-PLAYLIST:1 / #MZBOX-META: / #EXT-MZBOX:)
oaf build -q "陈奕迅" --intent artist --mzbox --out ./eason.mzlist.m3u8

# Build and upload directly to WebDAV
oaf build -q "Taylor Swift" --intent artist --out ./taylor.m3u8 \
  --webdav-url http://127.0.0.1:5244/dav --webdav-folder baidu/MZBox/playlists \
  --webdav-user admin --webdav-pass "<pass>"
```

### 3. Audit & Probe

```bash
# Audit an existing .m3u8 file and strip dead links
oaf audit --in ./old.m3u8 --out ./healthy.m3u8

# Probe one or more audio URLs
oaf probe "https://archive.org/download/..."
```

### 4. Async `/MZBox/inbox/` -> `/MZBox/outbox/` External Helper Workflow

Configure WebDAV once (stored with `0600` permissions in `~/.config/open-audio-finder/config.json`; also automatically falls back to `~/.config/open-audio-playlist-skill/config.json` if already configured):

```bash
open-audio-finder configure \
  --url http://127.0.0.1:5244/dav \
  --folder baidu/MZBox/playlists \
  --user admin \
  --pass "<password>" \
  --searxng-url http://127.0.0.1:18888

# Inspect redacted configuration
open-audio-finder configure --show
```

Process tasks in one shot (zero LLM tokens, deterministic — recommended as MZBox Custom Local CLI):

```bash
# Process a specific cloud WebDAV inbox task
open-audio-finder watch --cloud --once --request-id <requestId>

# Process all pending cloud WebDAV inbox tasks once
open-audio-finder watch --cloud --once

# Process a local synced /MZBox folder
open-audio-finder watch --dir ~/MZBox --once --request-id <requestId>

# List pending inbox tasks or write a manual outbox receipt
open-audio-finder inbox --include-done
open-audio-finder write-outbox \
  --request-id <requestId> \
  --status done \
  --playlist-path "/MZBox/playlists/<file>.mzlist.m3u8" \
  --track-count 8 \
  --message "Verified 8 tracks"
```

### 5. Version, Self-Update & Seed Catalog

```bash
open-audio-finder version --check-updates
open-audio-finder update --with-seed
open-audio-finder seed info --sample "陈奕迅 陀飞轮"
open-audio-finder seed update
```
