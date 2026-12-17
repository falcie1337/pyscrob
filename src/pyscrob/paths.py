from __future__ import annotations


import os
import sys
from pathlib import Path


def config_dir() -> Path:
    """User-authored config directory (config.py)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return base / "pyscrob"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "pyscrob"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "pyscrob"


def data_dir() -> Path:
    """App-managed persistent data directory (pyscrob.db)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "pyscrob"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "pyscrob"
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "pyscrob"


def runtime_dir() -> Path:
    """Ephemeral per-user runtime directory (daemon.json with TCP port + token)."""
    if sys.platform != "win32":
        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
        if xdg_runtime:
            return Path(xdg_runtime) / "pyscrob"
    return data_dir()


def restrict_permissions(path: Path) -> None:
    """Apply owner-only 0600 permissions on POSIX systems (no-op on Windows)."""
    if sys.platform != "win32":
        os.chmod(path, 0o600)
