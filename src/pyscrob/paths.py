from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "pyscrob"


def _env_or_home(env_var: str, *fallback_parts: str) -> Path:
    if value := os.environ.get(env_var):
        return Path(value) / APP_NAME
    return Path.home().joinpath(*fallback_parts, APP_NAME)


def _macos_app_support_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / APP_NAME


def config_dir() -> Path:
    """User-authored config directory (config.py)."""
    if sys.platform == "win32":
        return _env_or_home("APPDATA", "AppData", "Roaming")
    if sys.platform == "darwin":
        return _macos_app_support_dir()
    return _env_or_home("XDG_CONFIG_HOME", ".config")


def data_dir() -> Path:
    """App-managed persistent data directory (pyscrob.db)."""
    if sys.platform == "win32":
        return _env_or_home("LOCALAPPDATA", "AppData", "Local")
    if sys.platform == "darwin":
        return _macos_app_support_dir()
    return _env_or_home("XDG_DATA_HOME", ".local", "share")


def runtime_dir() -> Path:
    """Ephemeral per-user runtime directory (daemon.json with TCP port + token)."""
    if sys.platform != "win32" and (xdg_runtime := os.environ.get("XDG_RUNTIME_DIR")):
        return Path(xdg_runtime) / APP_NAME
    return data_dir()


def restrict_permissions(path: Path) -> None:
    """Apply owner-only 0600 permissions on POSIX systems (no-op on Windows)."""
    if sys.platform != "win32":
        os.chmod(path, 0o600)
