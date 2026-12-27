from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from pyscrob.models import (
    PlaybackStatus,
    PlayerSnapshot,
    ScrobbleRecord,
    Track,
    apply_track_edit,
)

log = logging.getLogger(__name__)

MIN_TRACK_DURATION_SEC = 30.0
DEFAULT_THRESHOLD_PERCENT = 50.0
MAX_SCROBBLE_THRESHOLD_SEC = 240.0  # Last.fm: 50% of track OR 4 minutes, whichever is first


@dataclass(frozen=True, slots=True)
class ScrobbleRules:
    """Configurable timing thresholds controlling when a track becomes scrobbleable."""

    min_track_duration_sec: float = MIN_TRACK_DURATION_SEC
    threshold_percent: float = DEFAULT_THRESHOLD_PERCENT
    max_threshold_sec: float = MAX_SCROBBLE_THRESHOLD_SEC


DEFAULT_SCROBBLE_RULES = ScrobbleRules()


def _default_wall_clock() -> int:
    return int(time.time())


def scrobble_threshold(
    duration_sec: float,
    rules: ScrobbleRules = DEFAULT_SCROBBLE_RULES,
) -> float | None:
    """Return seconds of playback needed to scrobble, or None if track is too short."""
    if duration_sec < rules.min_track_duration_sec:
        return None
    return min(duration_sec * (rules.threshold_percent / 100.0), rules.max_threshold_sec)


@dataclass(slots=True)
class PlaySession:
    """Tracks effective listening time and live CLI overrides for one play on one player."""

    player_name: str
    source_id: str
    raw_track: Track                 # Unmodified metadata from backend (track-change detection & --save)
    track: Track                     # Active metadata after rules / live CLI edits (what gets scrobbled)
    status: PlaybackStatus
    started_at: int                  # Unix timestamp when playback began (sent to Last.fm)
    elapsed_sec: float = 0.0         # Accumulated playback time while Playing
    resumed_at: float | None = None  # Monotonic timestamp of last transition to Playing
    scrobbled: bool = False
    skipped: bool = False
    loved: bool | None = None        # Cached Last.fm loved state (None = not yet checked)
    last_active_seq: int = 0         # Monotonic interaction order for multi-player selection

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

    def is_ready_to_scrobble(
        self,
        now: float,
        rules: ScrobbleRules = DEFAULT_SCROBBLE_RULES,
    ) -> bool:
        if self.scrobbled or self.skipped:
            return False
        threshold = scrobble_threshold(self.track.duration_sec, rules)
        if threshold is None:
            return False
        return self.current_elapsed(now) >= threshold

    def try_scrobble(
        self,
        now: float,
        rules: ScrobbleRules = DEFAULT_SCROBBLE_RULES,
    ) -> ScrobbleRecord | None:
        """Emit a ScrobbleRecord once if the threshold has been reached."""
        if not self.is_ready_to_scrobble(now, rules):
            return None
        self.scrobbled = True
        record = ScrobbleRecord(
            track=self.track,
            timestamp=self.started_at,
            player_name=self.player_name,
        )
        log.info("Queued scrobble: %s - %s", record.track.artist, record.track.title)
        return record

    def finalize(
        self,
        now: float,
        rules: ScrobbleRules = DEFAULT_SCROBBLE_RULES,
    ) -> ScrobbleRecord | None:
        """Pause the session timer and emit a final scrobble if ready."""
        self.pause_timer(now)
        return self.try_scrobble(now, rules)

    def mark_skipped(self) -> None:
        self.skipped = True
        log.info("Skipping scrobble: %s - %s", self.track.artist, self.track.title)

    def apply_edit(
        self,
        artist: str | None = None,
        title: str | None = None,
        album: str | None = None,
        album_artist: str | None = None,
    ) -> None:
        self.track = apply_track_edit(
            self.track,
            artist=artist,
            title=title,
            album=album,
            album_artist=album_artist,
        )
        self.loved = None
        log.info("Live-edited track to: %s - %s", self.track.artist, self.track.title)


@dataclass(slots=True)
class TrackerResult:
    """Side effects emitted by the tracker for callers to dispatch."""

    now_playing: Track | None = None
    scrobbles: list[ScrobbleRecord] = field(default_factory=list)


TrackTransform = Callable[[Track, str], Track | None]


class ScrobbleTracker:
    """Consumes PlayerSnapshots and decides when to update Now Playing or queue a scrobble."""

    def __init__(
        self,
        transform: TrackTransform | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], int] = _default_wall_clock,
        rules: ScrobbleRules = DEFAULT_SCROBBLE_RULES,
    ) -> None:
        self._transform = transform
        self._clock = clock
        self._wall_clock = wall_clock
        self._rules = rules
        self._sessions: dict[str, PlaySession] = {}
        self._seq: int = 0

    @property
    def rules(self) -> ScrobbleRules:
        return self._rules

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def handle_snapshot(self, snapshot: PlayerSnapshot) -> TrackerResult:
        """Process an incoming PlayerSnapshot from a MediaBackend."""
        now = self._clock()
        result = TrackerResult()
        existing = self._sessions.get(snapshot.source_id)

        if snapshot.status == PlaybackStatus.STOPPED or snapshot.track is None:
            self._handle_stop(snapshot.source_id, existing, now, result)
        elif existing is not None and existing.raw_track == snapshot.track:
            self._handle_same_track(existing, snapshot, now, result)
        else:
            self._handle_new_track(existing, snapshot, snapshot.track, now, result)

        return result

    def check_scrobbles(self) -> list[ScrobbleRecord]:
        """Called periodically (e.g. every 1s) to flush tracks that hit the threshold."""
        now = self._clock()
        return [
            record
            for session in self._sessions.values()
            if (record := session.try_scrobble(now, self._rules)) is not None
        ]

    def current_elapsed(self, session: PlaySession) -> float:
        """Return effective playback seconds elapsed for `session` using the tracker's clock."""
        return session.current_elapsed(self._clock())

    def get_active_session(self) -> PlaySession | None:
        """Return the most recently active playing session, or most recently active paused one."""
        if not self._sessions:
            return None
        return max(
            self._sessions.values(),
            key=lambda s: (s.status == PlaybackStatus.PLAYING, s.last_active_seq),
        )

    def skip_current(self) -> PlaySession | None:
        """Suppress scrobbling for the active track (triggered by `pyscrob skip`)."""
        session = self.get_active_session()
        if session is not None:
            session.mark_skipped()
        return session

    def edit_current(
        self,
        artist: str | None = None,
        title: str | None = None,
        album: str | None = None,
        album_artist: str | None = None,
    ) -> PlaySession | None:
        """Live-edit metadata for the active track (triggered by `pyscrob edit`)."""
        session = self.get_active_session()
        if session is None:
            return None
        session.apply_edit(artist=artist, title=title, album=album, album_artist=album_artist)
        return session

    def _handle_stop(
        self,
        source_id: str,
        existing: PlaySession | None,
        now: float,
        result: TrackerResult,
    ) -> None:
        if existing is None:
            return
        if (record := existing.finalize(now, self._rules)) is not None:
            result.scrobbles.append(record)
        del self._sessions[source_id]

    def _handle_same_track(
        self,
        session: PlaySession,
        snapshot: PlayerSnapshot,
        now: float,
        result: TrackerResult,
    ) -> None:
        if snapshot.restarted and snapshot.status == PlaybackStatus.PLAYING:
            self._handle_new_track(session, snapshot, session.raw_track, now, result)
            return

        old_status = session.status
        session.status = snapshot.status
        if snapshot.status != old_status:
            session.last_active_seq = self._next_seq()

        if snapshot.status == PlaybackStatus.PLAYING:
            self._activate_playing(
                session,
                now,
                result,
                emit_now_playing=(old_status != PlaybackStatus.PLAYING),
            )
        elif (record := session.finalize(now, self._rules)) is not None:
            result.scrobbles.append(record)

    def _handle_new_track(
        self,
        existing: PlaySession | None,
        snapshot: PlayerSnapshot,
        track: Track,
        now: float,
        result: TrackerResult,
    ) -> None:
        if existing is not None and (record := existing.finalize(now, self._rules)) is not None:
            result.scrobbles.append(record)

        cleaned = self._apply_transform(track, snapshot.player_name)
        session = PlaySession(
            player_name=snapshot.player_name,
            source_id=snapshot.source_id,
            raw_track=track,
            track=cleaned if cleaned is not None else track,
            status=snapshot.status,
            started_at=self._wall_clock(),
            skipped=cleaned is None,
            last_active_seq=self._next_seq(),
        )

        if snapshot.status == PlaybackStatus.PLAYING:
            self._activate_playing(session, now, result, emit_now_playing=True)

        self._sessions[snapshot.source_id] = session

    def _activate_playing(
        self,
        session: PlaySession,
        now: float,
        result: TrackerResult,
        *,
        emit_now_playing: bool,
    ) -> None:
        session.resume_timer(now)
        if emit_now_playing and not session.skipped:
            result.now_playing = session.track

    def _apply_transform(self, track: Track, player_name: str) -> Track | None:
        if self._transform is None:
            return track
        return self._transform(track, player_name)
