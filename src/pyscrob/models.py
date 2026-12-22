from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TypedDict


class PlaybackStatus(StrEnum):
    """OS-agnostic playback states emitted by any MediaBackend."""

    PLAYING = "Playing"
    PAUSED = "Paused"
    STOPPED = "Stopped"


class ScrobbleStatus(StrEnum):
    """Persistence states for queued scrobble records."""

    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class SettingKey(StrEnum):
    """Well-known keys stored in the SQLite key-value store."""

    LASTFM_API_KEY = "lastfm_api_key"
    LASTFM_API_SECRET = "lastfm_api_secret"
    LASTFM_SESSION_KEY = "lastfm_session_key"


class EditRule(TypedDict):
    """Persisted metadata override for a raw track."""

    artist: str | None
    title: str | None
    album: str | None
    album_artist: str | None


class ArtistPlayCount(TypedDict):
    """Aggregated local play count for a single artist."""

    artist: str
    plays: int


class RecentScrobble(TypedDict):
    """Summary entry for a recent local scrobble."""

    artist: str
    title: str
    status: str
    timestamp: int


class ScrobbleStats(TypedDict):
    """Summary statistics returned by Storage.get_stats()."""

    total_sent: int
    pending: int
    top_artists: list[ArtistPlayCount]
    recent: list[RecentScrobble]


@dataclass(frozen=True, slots=True)
class Track:
    """Normalized metadata for a single track."""

    artist: str
    title: str
    album: str = ""
    album_artist: str = ""
    duration_sec: float = 0.0
    source_track_id: str = ""

    @property
    def is_scrobbleable_metadata(self) -> bool:
        """Last.fm requires at least a non-empty artist and title."""
        return bool(self.artist.strip() and self.title.strip())


def apply_track_edit(
    track: Track,
    *,
    artist: str | None = None,
    title: str | None = None,
    album: str | None = None,
    album_artist: str | None = None,
) -> Track:
    """Apply metadata overrides; changing artist fills album_artist unless explicitly set."""
    effective_album_artist = (
        album_artist
        if album_artist is not None
        else (artist if artist is not None else track.album_artist)
    )
    return replace(
        track,
        artist=artist if artist is not None else track.artist,
        title=title if title is not None else track.title,
        album=album if album is not None else track.album,
        album_artist=effective_album_artist,
    )


@dataclass(frozen=True, slots=True)
class PlayerSnapshot:
    """Point-in-time playback state emitted by a MediaBackend for a specific media player."""

    player_name: str  # e.g. "spotify", "mpv", "firefox"
    source_id: str    # backend-specific unique player identifier
    status: PlaybackStatus
    track: Track | None = None
    position_sec: float = 0.0
    restarted: bool = False  # True when playback looped/restarted to the beginning of the same track


@dataclass(slots=True)
class ScrobbleRecord:
    """A track that met the scrobble threshold and is ready for SQLite / Last.fm."""

    track: Track
    timestamp: int          # Unix epoch seconds when playback started
    player_name: str
    id: int | None = None   # SQLite row ID once persisted
    attempts: int = 0

