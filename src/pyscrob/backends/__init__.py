from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from collections.abc import Set as AbstractSet

from pyscrob.backends.base import MediaBackend
from pyscrob.models import PlayerSnapshot


def is_platform_supported() -> bool:
    """Return True if a MediaBackend implementation exists for the current OS."""
    return sys.platform.startswith("linux")


def ensure_platform_supported() -> None:
    """Raise NotImplementedError when the current OS has no MediaBackend implementation."""
    if not is_platform_supported():
        raise NotImplementedError(
            f"No media backend implemented for platform '{sys.platform}' yet."
        )


def create_backend(
    queue: asyncio.Queue[PlayerSnapshot],
    allowed_players: AbstractSet[str] | None = None,
    ignored_players: AbstractSet[str] | None = None,
    on_player_seen: Callable[[str], None] | None = None,
) -> MediaBackend:
    """Instantiate the appropriate MediaBackend for the current operating system."""
    ensure_platform_supported()
    from pyscrob.backends.mpris import MprisBackend

    return MprisBackend(
        queue=queue,
        allowed_players=allowed_players,
        ignored_players=ignored_players,
        on_player_seen=on_player_seen,
    )
