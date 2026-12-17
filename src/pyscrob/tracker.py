from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from pyscrob.models import PlaybackStatus, PlayerSnapshot, ScrobbleRecord, Track

log = logging.getLogger(__name__)

MIN_TRACK_DURATION_SEC = 30.0
MAX_SCROBBLE_THRESHOLD_SEC = 240.0  # Last.fm: 50% of track OR 4 minutes, whichever is first


def scrobble_threshold(duration_sec: float) -> float | None:
    """Return seconds of playback needed to scrobble, or None if track is too short."""
    if duration_sec < MIN_TRACK_DURATION_SEC:
        return None
    return min(duration_sec * 0.5, MAX_SCROBBLE_THRESHOLD_SEC)


@dataclass(slots=True)
class PlaySession:
    """Tracks effective listening time and live CLI overrides for one play on one player."""

    player_name: str
    source_id: str
    raw_track: Track             # Unmodified metadata from MPRIS (used for track-change detection & --save)
    track: Track                 # Active metadata after rules / live CLI edits (what gets scrobbled)
    status: PlaybackStatus
    started_at: int              # Unix timestamp when playback began (sent to Last.fm)
    elapsed_sec: float = 0.0     # Accumulated playback time while Playing
    resumed_at: float | None = None  # Monotonic timestamp of last transition to Playing
    scrobbled: bool = False
    skipped: bool = False

    def current_elapsed(self, now: float) -> float:
        if self.resumed_at is None:
            return self.elapsed_sec
        return self.elapsed_sec + max(0.0, now - self.resumed_at)

    def pause_timer(self, now: float) -> None:
        if self.resumed_at is not None:
            self.elapsed_sec += max(0.0, now - self.resumed_at)
            self.resumed_at = None

    def resume_timer(self, now: float) -> None:
        if self.resumed_at is None:
            self.resumed_at = now

    def is_ready_to_scrobble(self, now: float) -> bool:
        if self.scrobbled or self.skipped:
            return False
        threshold = scrobble_threshold(self.track.duration_sec)
        if threshold is None:
            return False
        return self.current_elapsed(now) >= threshold


@dataclass(slots=True)
class TrackerResult:
    """Side effects emitted by the tracker for daemon.py to dispatch."""

    now_playing: Track | None = None
    scrobbles: list[ScrobbleRecord] = field(default_factory=list)


class ScrobbleTracker:
    """Consumes PlayerSnapshots and decides when to update Now Playing or queue a scrobble."""

    def __init__(
        self,
        transform: Callable[[Track], Track | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], int] = lambda: int(time.time()),
    ) -> None:
        self._transform = transform
        self._clock = clock
        self._wall_clock = wall_clock
        self._sessions: dict[str, PlaySession] = {}
        self._active_bus: str | None = None

    def handle_snapshot(self, snapshot: PlayerSnapshot) -> TrackerResult:
        """Process an incoming PlayerSnapshot from mpris.py."""
        now = self._clock()
        result = TrackerResult()
        existing = self._sessions.get(snapshot.source_id)

        # Case 1: Player stopped or has no valid track metadata
        if snapshot.status == PlaybackStatus.STOPPED or snapshot.track is None:
            if existing is not None:
                self._finalize_session(existing, now, result)
                del self._sessions[snapshot.source_id]
                if self._active_bus == snapshot.source_id:
                    self._active_bus = None
            return result

        # Case 2: Same track on the same player (e.g. Playing <-> Paused)
        if existing is not None and existing.raw_track == snapshot.track:
            was_playing = existing.status == PlaybackStatus.PLAYING
            existing.status = snapshot.status

            if snapshot.status == PlaybackStatus.PLAYING:
                existing.resume_timer(now)
                self._active_bus = snapshot.source_id
                if not was_playing and not existing.skipped:
                    result.now_playing = existing.track
            else:
                existing.pause_timer(now)
                self._maybe_emit_scrobble(existing, now, result)

            return result

        # Case 3: New track started on this player
        if existing is not None:
            self._finalize_session(existing, now, result)

        cleaned = self._apply_transform(snapshot.track)
        skipped = cleaned is None
        active_track = cleaned if cleaned is not None else snapshot.track

        session = PlaySession(
            player_name=snapshot.player_name,
            source_id=snapshot.source_id,
            raw_track=snapshot.track,
            track=active_track,
            status=snapshot.status,
            started_at=self._wall_clock(),
            skipped=skipped,
        )

        if snapshot.status == PlaybackStatus.PLAYING:
            session.resume_timer(now)
            self._active_bus = snapshot.source_id
            if not session.skipped:
                result.now_playing = session.track

        self._sessions[snapshot.source_id] = session
        return result

    def check_scrobbles(self) -> list[ScrobbleRecord]:
        """Called periodically (e.g. every 1s) by daemon.py to flush tracks that hit the threshold."""
        now = self._clock()
        result = TrackerResult()
        for session in self._sessions.values():
            self._maybe_emit_scrobble(session, now, result)
        return result.scrobbles

    def get_active_session(self) -> PlaySession | None:
        """Return the currently playing session, or the most recent paused one."""
        if self._active_bus and self._active_bus in self._sessions:
            return self._sessions[self._active_bus]
        for session in self._sessions.values():
            if session.status == PlaybackStatus.PLAYING:
                return session
        return next(iter(self._sessions.values()), None)

    def skip_current(self) -> PlaySession | None:
        """Suppress scrobbling for the active track (triggered by `pyscrob skip`)."""
        session = self.get_active_session()
        if session is not None:
            session.skipped = True
            log.info("Skipping scrobble: %s - %s", session.track.artist, session.track.title)
        return session

    def edit_current(
        self,
        artist: str | None = None,
        title: str | None = None,
        album: str | None = None,
    ) -> PlaySession | None:
        """Live-edit metadata for the active track (triggered by `pyscrob edit`)."""
        session = self.get_active_session()
        if session is None:
            return None

        session.track = replace(
            session.track,
            artist=artist if artist is not None else session.track.artist,
            title=title if title is not None else session.track.title,
            album=album if album is not None else session.track.album,
        )
        log.info("Live-edited track to: %s - %s", session.track.artist, session.track.title)
        return session

    def _apply_transform(self, track: Track) -> Track | None:
        if self._transform is None:
            return track
        return self._transform(track)

    def _finalize_session(
        self, session: PlaySession, now: float, result: TrackerResult
    ) -> None:
        session.pause_timer(now)
        self._maybe_emit_scrobble(session, now, result)

    def _maybe_emit_scrobble(
        self, session: PlaySession, now: float, result: TrackerResult
    ) -> None:
        if session.is_ready_to_scrobble(now):
            session.scrobbled = True
            record = ScrobbleRecord(
                track=session.track,
                timestamp=session.started_at,
                player_name=session.player_name,
            )
            result.scrobbles.append(record)
            log.info("Queued scrobble: %s - %s", record.track.artist, record.track.title)
