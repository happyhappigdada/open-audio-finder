"""open-audio-finder: High-recall Python CLI for open public audio discovery."""

__version__ = "0.2.1"
USER_AGENT = f"OpenAudioFinder/{__version__} (+https://github.com/happyhappigdada/open-audio-finder)"
APP_NAME = "OpenAudioFinder"

REPO_SLUG = "happyhappigdada/open-audio-finder"
REPO_URL = f"https://github.com/{REPO_SLUG}"
REPO_GIT_URL = f"git+{REPO_URL}.git"
DEFAULT_SEED_MANIFEST_URL = f"{REPO_URL}/releases/latest/download/seed-manifest.json"
FALLBACK_SEED_MANIFEST_URL = f"https://raw.githubusercontent.com/{REPO_SLUG}/main/seed/seed-manifest.json"
RAW_PYPROJECT_URL = f"https://raw.githubusercontent.com/{REPO_SLUG}/main/pyproject.toml"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
BUNDLED_SEED_FALLBACK_VERSION = "2026.12.27"
