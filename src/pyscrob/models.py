from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class PlaybackStatus(StrEnum):
    """OS-agnostic playback states emitted by any MediaBackend"""

    PLAYING = "Playing"
    PAUSED = "Paused"
    STOPPED = "Stopped"


@dataclass(frozen=True, slots=True)
class Track:
    """Normalized metadata for a single track."""

    artist: str
    title: str
    album: str = ""
    duration_sec: float = 0.0
    source_track_id: str = ""

    @property
    def is_scrobbleable_metadata(self) -> bool:
        """Last.fm requires at least a non-empty artist and title."""
        return bool(self.artist.strip() and self.title.strip())


@dataclass(frozen=True, slots=True)
class PlayerSnapshot:
    """Point-in-time state emitted by mpris.py for a specific media player."""

    player_name: str  # e.g. "spotify", "mpv", "firefox"
    source_id: str     # full D-Bus name, e.g. "org.mpris.MediaPlayer2.spotify"
    status: PlaybackStatus
    track: Track | None = None
    position_sec: float = 0.0


@dataclass(slots=True)
class ScrobbleRecord:
    """A track that met the scrobble threshold and is ready for SQLite / Last.fm."""

    track: Track
    timestamp: int          # Unix epoch seconds when playback started
    player_name: str
    id: int | None = None   # SQLite row ID once persisted
    attempts: int = 0

