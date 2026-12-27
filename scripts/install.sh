#!/usr/bin/env sh
# One-click installer for open-audio-finder (macOS & Linux)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/happyhappigdada/open-audio-finder/main/scripts/install.sh | sh
# Optional dynamic Playwright browser sniffer:
#   OAF_DYNAMIC=1 curl -fsSL https://raw.githubusercontent.com/happyhappigdada/open-audio-finder/main/scripts/install.sh | sh

set -eu

REPO_GIT_URL="${OAF_REPO_URL:-git+https://github.com/happyhappigdada/open-audio-finder.git}"
PYTHON_VERSION="${OAF_PYTHON_VERSION:-3.12}"
INSTALL_DYNAMIC="${OAF_DYNAMIC:-0}"

for arg in "$@"; do
  case "$arg" in
    --dynamic) INSTALL_DYNAMIC=1 ;;
    --no-dynamic) INSTALL_DYNAMIC=0 ;;
  esac
done

say() { printf '\033[1;36m[open-audio-finder]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[open-audio-finder]\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31m[open-audio-finder]\033[0m Error: %s\n' "$*" >&2; exit 1; }

ensure_path() {
  for dir in "$HOME/.local/bin" "$HOME/.cargo/bin"; do
    case ":$PATH:" in
      *":$dir:"*) ;;
      *) [ -d "$dir" ] && PATH="$dir:$PATH" ;;
    esac
  done
  export PATH
}

ensure_path

if ! command -v git >/dev/null 2>&1; then
  die "git is required to install from GitHub. Please install git first (macOS: xcode-select --install; Linux: apt/dnf/pacman install git)."
fi

if ! command -v uv >/dev/null 2>&1; then
  say "Installing uv (fast standalone Python & CLI manager)..."
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- https://astral.sh/uv/install.sh | sh
  else
    die "Neither curl nor wget found. Please install curl or uv manually: https://docs.astral.sh/uv/"
  fi
  ensure_path
fi

command -v uv >/dev/null 2>&1 || die "uv installed but not found in PATH. Open a new terminal and re-run."

say "Installing open-audio-finder (Python ${PYTHON_VERSION}, isolated uv tool)..."
if [ "$INSTALL_DYNAMIC" = "1" ]; then
  uv tool install --force --upgrade --python "$PYTHON_VERSION" --with "playwright>=1.48.0" "$REPO_GIT_URL"
else
  uv tool install --force --upgrade --python "$PYTHON_VERSION" "$REPO_GIT_URL"
fi

uv tool update-shell >/dev/null 2>&1 || true
ensure_path

if command -v open-audio-finder >/dev/null 2>&1; then
  say "Installation complete!"
  open-audio-finder version
  printf '\nQuick start:\n'
  printf '  open-audio-finder search -q "陈奕迅 陀飞轮" --intent song\n'
  printf '  oaf build -q "邓丽君" --intent artist --out teresa.m3u8\n'
  printf '  open-audio-finder update --with-seed\n'
else
  warn "Installed successfully, but ~/.local/bin is not in your current shell PATH yet."
  warn "Run:  export PATH=\"\$HOME/.local/bin:\$PATH\"  (or open a new terminal), then run: open-audio-finder version"
fi
