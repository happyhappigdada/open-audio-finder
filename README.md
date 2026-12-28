# open-audio-finder

High-recall Python CLI for discovering **verified, full-length, original playable public web audio streams** and exporting standard `.m3u8` / `#EXTM3U` playlists (plus MZBox extended format & WebDAV upload).

Powered by:
- **Multi-script Music Search Intelligence** — CJK/Traditional-Simplified/Kana normalization, 1980–2025 multilingual alias resolution (CN/JP/KR/US/LATAM), strict anti-cover / anti-remix / anti-preview / anti-artist-mismatch dual-axis scoring.
- **Scrapling Chrome TLS/HTTP2 Fetching & Direct Public Catalogs** — bypasses stale TLS fingerprints cleanly across open catalogs (`musify.club`, `gequbao.com`, `musictrove.cn`, Internet Archive, Audius, HearThis.at, Wikimedia Commons, Radio Browser) + optional persistent Playwright network audio sniffing (`DynamicAudioSniffer`).
- **Scrapling StealthyFetcher 挑战回退** — 常规 `AsyncFetcher` 遇到 Cloudflare Turnstile / CAPTCHA / WAF 验证页时，自动改用 Chromium 版 `StealthyFetcher`（`solve_cloudflare=True`）重试同一页面；普通 200 页面仍走高速 TLS 抓取，不会启动浏览器。
- **Compliance Guardrail** — 仍会跳过登录墙、付费墙与商业流媒体订阅内容，仅抓取公开可访问的页面。
- **Versioned Seed Catalog & Self-Updating CLI** — ships with a bundled offline seed catalog (`7,800+` verified tracks) and supports one-command CLI self-update (`open-audio-finder update`) and independent seed updates (`open-audio-finder seed update`).

---

## 一键安装（开箱即用 / One-Click Install）

无需提前安装 Python！安装脚本会自动配置轻量级隔离运行环境（通过 [`uv`](https://docs.astral.sh/uv/) 自动拉取独立 Python 3.12 并全局暴露 `open-audio-finder` 和简写命令 `oaf`）。

> 前置要求：仅需系统已安装 `git`（macOS 可运行 `xcode-select --install`；Windows 可运行 `winget install Git.Git`）。

### macOS / Linux

在终端复制并执行：

```bash
curl -fsSL https://raw.githubusercontent.com/happyhappigdada/open-audio-finder/main/scripts/install.sh | sh
```

如需同时启用 **Playwright 动态浏览器音频嗅探**（用于深度抓取纯 JS 动态播放页）：

```bash
OAF_DYNAMIC=1 curl -fsSL https://raw.githubusercontent.com/happyhappigdada/open-audio-finder/main/scripts/install.sh | sh
```

### Windows（PowerShell）

打开 **PowerShell** 复制并执行：

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/happyhappigdada/open-audio-finder/main/scripts/install.ps1 | iex"
```

如需同时启用 **Playwright 动态浏览器音频嗅探**：

```powershell
$env:OAF_DYNAMIC="1"; powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/happyhappigdada/open-audio-finder/main/scripts/install.ps1 | iex"
```

> 安装完成后，如当前终端提示找不到命令，请**新开一个终端 / PowerShell 窗口**（使 `~/.local/bin` 生效）。

### 验证安装与查看版本

```bash
open-audio-finder version
# 或简写：
oaf --version
```

输出会同时显示 **CLI 程序版本**、**当前生效的 Seed 种子库版本与曲目数** 以及运行环境：

```text
open-audio-finder  v0.2.1 (uv-tool, Python 3.12.16, Darwin arm64)
seed catalog       v2026.12.27 (bundled, 7844 tracks)
seed path          /.../open_audio_finder/data/seed_catalog.json.gz
dynamic sniffer    available (Playwright)
```

---

### 其他安装方式（手动 / 开发者）

#### 1. 使用 `uv tool` 手动安装

```bash
uv tool install --python 3.12 git+https://github.com/happyhappigdada/open-audio-finder.git
```

#### 2. 使用 `pipx` 或 `pip` 安装（需本地 Python >= 3.11）

```bash
pipx install git+https://github.com/happyhappigdada/open-audio-finder.git
# 或
pip install git+https://github.com/happyhappigdada/open-audio-finder.git
```

#### 3. 源码开发模式

```bash
git clone https://github.com/happyhappigdada/open-audio-finder.git
cd open-audio-finder
uv sync --python 3.12 --extra dynamic --extra dev
uv run pytest -v
uv run open-audio-finder version
```

#### 卸载

```bash
uv tool uninstall open-audio-finder
```

---

## 日常使用（Quick Start）

### 1. 搜索可播音频（输出 JSON）

```bash
# 搜单曲（精准匹配歌名 + 原唱，排除翻唱与 30s 试听）
open-audio-finder search -q "陈奕迅 陀飞轮" --intent song

# 搜歌手（防错位歌手，支持中日韩英跨语种别名）
oaf search -q "邓丽君" --intent artist --limit 10

# 搜专辑（自动展开专辑曲目表并探测完整流）
oaf search -q "周杰伦 范特西" --intent album --limit 12
```

### 2. 一键生成 `.m3u8` 歌单（支持 MZBox 与 WebDAV 上传）

```bash
# 标准 #EXTM3U / .m3u8（兼容 VLC / Apple Music / Foobar2000 / Jellyfin 等）
oaf build -q "宇多田ヒカル" --intent artist --limit 12 --out utada.m3u8

# MZBox 扩展格式（包含封面/来源元数据）
oaf build -q "陈奕迅" --intent artist --mzbox --out eason.mzlist.m3u8

# 生成并自动上传至 WebDAV
oaf build -q "Taylor Swift" --intent artist --out taylor.m3u8 \
  --webdav-url https://dav.example.com --webdav-folder playlists \
  --webdav-user myuser --webdav-pass mypass
```

### 3. 歌单巡检与单链探测

```bash
# 巡检现有歌单，自动剔除失效链接并输出健康歌单
oaf audit --in old.m3u8 --out healthy.m3u8

# 探测单条或多条音频流是否完整可播
oaf probe "https://archive.org/download/..."
```

### 4. MZBox 外援 CLI 与 Agent Skill（`/MZBox/inbox/` ↔ `/outbox/`）

仓库内置 `SKILL.md` 与 `configure` / `inbox` / `write-outbox` / `watch` 子命令，可直接作为 MZBox 外部自定义 CLI 或 Codex / Claude Code / Antigravity 技能使用（零 Token 直连执行）：

```bash
# 一次性保存 WebDAV 凭据（0600 权限存入 ~/.config/open-audio-finder/config.json）
open-audio-finder configure \
  --url http://127.0.0.1:5244/dav \
  --folder baidu/MZBox/playlists \
  --user admin --pass "<password>" \
  --searxng-url http://127.0.0.1:18888

# 单次执行指定 /MZBox/inbox/<requestId>.json 任务并写回 /MZBox/playlists/ 与 /MZBox/outbox/
open-audio-finder watch --cloud --once --request-id <requestId>

# 或监听本地同步目录 ~/MZBox
open-audio-finder watch --dir ~/MZBox --once --request-id <requestId>
```

在 MZBox「外援任务管理 -> 自定义本机命令」中填写命令模板即可无缝替换旧版 CLI：

```text
open-audio-finder watch --cloud --once --request-id {requestId}
```

---

## 自更新与 Seed 种子库管理

### 1. 检查版本与更新状态

```bash
# 查看本地 CLI 版本 + Seed 版本，并与 GitHub 最新版本对比
open-audio-finder version --check-updates
open-audio-finder version --json
```

### 2. CLI 自更新

```bash
# 仅检查是否有新版本
open-audio-finder update --check

# 自动更新 CLI（自动识别 uv-tool / pipx / pip / git 源码安装方式）
open-audio-finder update

# 同时更新 CLI 与最新 Seed 种子库
open-audio-finder update --with-seed
```

### 3. 用户侧更新 Seed 种子库

Seed 种子库支持独立于 CLI 程序版本进行热更新（原子下载 + SHA-256 校验 + JSON/Gzip 完整性验证，自动存放于用户数据目录覆盖内置 Seed，不会破坏安装目录）：

```bash
# 查看当前 Seed 版本、来源（bundled / user-updated）、曲目统计及检索测试
open-audio-finder seed info --sample "陈奕迅 陀飞轮"

# 检查是否有新版 Seed 发布
open-audio-finder seed update --check

# 下载并安装最新 Seed（默认依次读取 GitHub Releases 与 main/seed/seed-manifest.json）
open-audio-finder seed update

# 指定自定义 Seed Manifest 或 .json.gz 直链更新
open-audio-finder seed update --url https://example.com/seed-manifest.json

# 恢复使用内置随包 Seed
open-audio-finder seed reset
```

### 4. 维护者：全量搜索并构建新版 Seed 发布包

定期跑完新一批搜索 / 榜单基准后，可用一条命令合并去重并产出版本化发布包（`seed_catalog.json.gz` + `seed-manifest.json`）：

```bash
# 方式 A：把多个实测验证过的搜索/基准 JSON 结果合并入现有 Seed
open-audio-finder seed build \
  --out-dir seed \
  --from-json benchmark/results/full_76_report.json \
  --seed-version 2026.12.27

# 方式 B：直接按曲目清单文件执行全量实况搜索并打包新版 Seed
open-audio-finder seed build \
  --out-dir seed \
  --queries-file my_charts.txt \
  --seed-version 2027.01.15
```

生成 `seed/seed_catalog.json.gz` 与 `seed/seed-manifest.json` 后，将其作为 GitHub Release 附件发布（或提交至仓库 `seed/` 目录），全球用户运行 `open-audio-finder seed update` 即可秒级同步最新种子库。

---

## Cloudflare Turnstile / CAPTCHA 回退（Scrapling StealthyFetcher）

`search` / `build` / `crawl` 默认开启自动回退：只有 `AsyncFetcher` 收到 CAPTCHA/Turnstile、JS 浏览器校验页（或 HTTP `403`/`429`/`503`）时，才通过 Scrapling 的 `StealthyFetcher` 重新抓取该页面并启用 `solve_cloudflare=True`；普通页面不会启动浏览器。同一主机连续失败 2 次会进入 180 秒冷却，避免反复启动浏览器。

```bash
# 强制开启回退（覆盖 OAF_STEALTH=0）
oaf search -q "陈奕迅 陀飞轮" --stealth

# 完全关闭回退，仅使用高速 AsyncFetcher
oaf search -q "陈奕迅 陀飞轮" --no-stealth

# 浏览器依赖（二选一）
# 1) 已安装 Google Chrome：自动检测并优先使用系统 Chrome
# 2) 没有系统 Chrome：安装 Scrapling 自带 Chromium
scrapling install
```

`search` 结果 JSON 中的 `stealthPagesFetched` 与 `crawl`/`build` 输出中的同名字段会显示本次通过 StealthyFetcher 成功抓取的页面数。

---

## 可选环境变量配置

| 环境变量 | 说明 |
|---|---|
| `SEARXNG_URL` | 接入自建 SearXNG 实例 URL（如 `http://127.0.0.1:18888`），显著提升全网检索稳定性 |
| `TAVILY_API_KEY` | 可选 Tavily Search API Key |
| `OAF_SEED_MANIFEST_URL` | 自定义默认 `seed-manifest.json` 更新地址 |
| `OAF_SEED_PATH` | 强制指定本地某个 `.json.gz` 种子库路径 |
| `OAF_DATA_DIR` | 自定义用户数据目录（默认 macOS/Linux 为 `~/.local/share/open-audio-finder`，Windows 为 `%LOCALAPPDATA%\open-audio-finder`） |
| `OAF_STEALTH` | `0`/`1` 控制 StealthyFetcher 回退总开关（默认开启） |
| `OAF_STEALTH_SOLVE_CLOUDFLARE` | `0` 时仅用 stealth 浏览器、不启用 Cloudflare 求解器（默认开启） |
| `OAF_STEALTH_TIMEOUT_MS` | StealthyFetcher 单页超时（毫秒，默认 `60000`） |
| `OAF_STEALTH_WAIT_MS` | 页面加载后的额外等待（毫秒，默认 `800`） |
| `OAF_STEALTH_REAL_CHROME` | `0`/`1` 强制关闭/开启系统 Chrome 检测 |
| `OAF_STEALTH_HEADLESS` | `0` 时显示浏览器窗口（默认无头运行） |
| `OAF_STEALTH_COOLDOWN_SEC` | 同一主机失败后的冷却秒数（默认 `180`） |
| `OAF_STEALTH_PROXY` | 仅用于 StealthyFetcher 的代理 URL（如 `http://127.0.0.1:9674`；未设置时回退到标准 `HTTPS_PROXY`/`HTTP_PROXY`） |

---

## 测试与 1980–2025 五大地区流行榜单评测

```bash
# 运行单元测试
uv run pytest -v

# 运行 1980–2025 中/日/韩/美/拉美 76 条分层基准评测
uv run python benchmark/chart_search_benchmark.py --concurrency 2 --out benchmark/results/latest.json
```

---

## License

MIT
