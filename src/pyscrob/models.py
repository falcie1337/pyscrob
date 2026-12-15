from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class PlaybackStatus(StrEnum):
    """Normalized MPRIS PlaybackStatus values."""

    PLAYING = "Playing"
    PAUSED = "Paused"
    STOPPED = "Stopped"

    @classmethod
    def from_mpris(cls, raw: str | None) -> PlaybackStatus:
        return _MPRIS_STATUS_MAP.get(raw or "", cls.STOPPED)


_MPRIS_STATUS_MAP: dict[str, PlaybackStatus] = {s.value: s for s in PlaybackStatus}


@dataclass(frozen=True, slots=True)
class Track:
    """Normalized metadata for a single track."""

    artist: str
    title: str
    album: str = ""
    duration_sec: float = 0.0
    mpris_track_id: str = ""

    @property
    def is_scrobbleable_metadata(self) -> bool:
        """Last.fm requires at least a non-empty artist and title."""
        return bool(self.artist.strip() and self.title.strip())


@dataclass(frozen=True, slots=True)
class PlayerSnapshot:
    """Point-in-time state emitted by mpris.py for a specific media player."""

    player_name: str  # e.g. "spotify", "mpv", "firefox"
    bus_name: str     # full D-Bus name, e.g. "org.mpris.MediaPlayer2.spotify"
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
