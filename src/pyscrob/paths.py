from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "pyscrob"


def _env_or_default(env_var: str, fallback: Path) -> Path:
    return Path(os.environ.get(env_var) or fallback) / APP_NAME


def _macos_app_support_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / APP_NAME


def config_dir() -> Path:
    """User-authored config directory (config.py)."""
    if sys.platform == "win32":
        return _env_or_default("APPDATA", Path.home() / "AppData" / "Roaming")
    if sys.platform == "darwin":
        return _macos_app_support_dir()
    return _env_or_default("XDG_CONFIG_HOME", Path.home() / ".config")


def data_dir() -> Path:
    """App-managed persistent data directory (pyscrob.db)."""
    if sys.platform == "win32":
        return _env_or_default("LOCALAPPDATA", Path.home() / "AppData" / "Local")
    if sys.platform == "darwin":
        return _macos_app_support_dir()
    return _env_or_default("XDG_DATA_HOME", Path.home() / ".local" / "share")


def runtime_dir() -> Path:
    """Ephemeral per-user runtime directory (daemon.json with TCP port + token)."""
    if sys.platform != "win32" and (xdg_runtime := os.environ.get("XDG_RUNTIME_DIR")):
        return Path(xdg_runtime) / APP_NAME
    return data_dir()


def restrict_permissions(path: Path) -> None:
    """Apply owner-only 0600 permissions on POSIX systems (no-op on Windows)."""
    if sys.platform != "win32":
        os.chmod(path, 0o600)
