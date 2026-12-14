"""Project-wide configuration and default path constants."""

from __future__ import annotations

from pathlib import Path


def _find_project_root() -> Path:
    """Resolve the project root directory containing pyproject.toml."""
    cwd = Path.cwd().resolve()
    for candidate in [cwd, *cwd.parents]:
        if (candidate / "pyproject.toml").exists():
            return candidate
    return Path(__file__).resolve().parents[2]


PROJECT_ROOT = _find_project_root()
AUTH_DIR = PROJECT_ROOT / ".auth" / "chromium-profile"
COOKIES_FILE = PROJECT_ROOT / ".auth" / "cookies.json"
MODELS_DIR = PROJECT_ROOT / ".models"
OUTPUT_DIR = PROJECT_ROOT / "output"
DEBUG_DIR = PROJECT_ROOT / "debug"

DEFAULT_WHISPER_MODEL = "large-v3-turbo"
DEFAULT_WHISPER_BACKEND = "auto"
DEFAULT_WHISPER_LANGUAGE = "auto"
