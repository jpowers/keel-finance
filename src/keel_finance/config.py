"""Runtime configuration, read from environment variables and optional .env files."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_DATA_DIR = Path.home() / ".keel-finance"
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# .env files, highest priority first. Variables already set in the shell always win,
# and an earlier file wins over a later one (load_dotenv never overrides).
ENV_FILES = [PROJECT_ROOT / ".env", DEFAULT_DATA_DIR / ".env"]


def load_env_files() -> list[Path]:
    loaded = []
    for path in ENV_FILES:
        if path.is_file():
            load_dotenv(path, override=False)
            loaded.append(path)
    return loaded


LOADED_ENV_FILES = load_env_files()

# Model used for categorization fallback and savings analysis.
CLAUDE_MODEL = os.environ.get("KEEL_MODEL", "claude-opus-5-5")


def db_path() -> Path:
    override = os.environ.get("KEEL_DB")
    return Path(override).expanduser() if override else DEFAULT_DATA_DIR / "finance.db"


def inbox_dir() -> Path:
    """Folder watched for statement files. Kept out of git by .gitignore."""
    override = os.environ.get("KEEL_INBOX")
    return Path(override).expanduser() if override else PROJECT_ROOT / "inbox"


def ai_enabled() -> bool:
    """Claude features are on unless explicitly disabled.

    Credentials are resolved by the Anthropic SDK (ANTHROPIC_API_KEY, or an
    `ant auth login` profile), so we don't require the env var here; a missing
    credential surfaces as a clear error when an AI action is used.
    """
    return os.environ.get("KEEL_DISABLE_AI", "").lower() not in ("1", "true", "yes")
