from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable

from pyscrob.backends.base import MediaBackend
from pyscrob.models import PlayerSnapshot


def create_backend(
    queue: asyncio.Queue[PlayerSnapshot],
    allowed_players: set[str] | None = None,
    ignored_players: set[str] | None = None,
    on_player_seen: Callable[[str], None] | None = None,
) -> MediaBackend:
    """Instantiate the appropriate MediaBackend for the current operating system."""
    if sys.platform.startswith("linux"):
        from pyscrob.backends.mpris import MprisBackend

        return MprisBackend(
            queue=queue,
            allowed_players=allowed_players,
            ignored_players=ignored_players,
            on_player_seen=on_player_seen,
        )

    raise NotImplementedError(
        f"No media backend implemented for platform '{sys.platform}' yet."
    )
