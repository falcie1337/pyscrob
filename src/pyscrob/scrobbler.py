from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Sequence
from enum import StrEnum
from typing import Any, Protocol

import pylast

from pyscrob.models import ScrobbleRecord, Track

log = logging.getLogger(__name__)

BASE_BACKOFF_SEC = 15.0
MAX_BACKOFF_SEC = 300.0
IDLE_POLL_INTERVAL_SEC = 60.0
BATCH_LIMIT = 50  # Last.fm track.scrobble max batch size

TRANSIENT_WS_CODES: frozenset[int] = frozenset({
    pylast.STATUS_OPERATION_FAILED,         # 8
    pylast.STATUS_OFFLINE,                  # 11
    pylast.STATUS_TEMPORARILY_UNAVAILABLE,  # 16
    pylast.STATUS_RATE_LIMIT_EXCEEDED,      # 29
})

AUTH_WS_CODES: frozenset[int] = frozenset({
    pylast.STATUS_AUTH_FAILED,        # 4
    pylast.STATUS_INVALID_SK,         # 9
    pylast.STATUS_INVALID_API_KEY,    # 10
    pylast.STATUS_INVALID_SIGNATURE,  # 13
    pylast.STATUS_API_KEY_SUSPENDED,  # 26
})

HANDLED_SCROBBLE_ERRORS: tuple[type[Exception], ...] = (
    pylast.PyLastError,
    OSError,
    TimeoutError,
)


class FailureKind(StrEnum):
    """Classification of Last.fm submission failures."""

    TRANSIENT = "transient"  # Network/outage/rate-limit: retry with exponential backoff
    AUTH = "auth"            # Invalid/revoked credentials: keep tracks pending, stop worker
    PERMANENT = "permanent"  # Rejected payload/method: mark rows failed so queue stays unblocked


def ws_error_code(exc: pylast.WSError) -> int | None:
    """Normalize pylast.WSError status codes (XML attribute strings or ints) to int."""
    raw = exc.get_id()
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and (stripped := raw.strip()).isdigit():
        return int(stripped)
    return None


def classify_scrobble_error(exc: Exception) -> FailureKind | None:
    """Classify a submission exception, or return None if it is an unexpected bug."""
    if isinstance(exc, (pylast.NetworkError, pylast.MalformedResponseError, OSError, TimeoutError)):
        return FailureKind.TRANSIENT
    if isinstance(exc, pylast.WSError):
        code = ws_error_code(exc)
        if code in TRANSIENT_WS_CODES:
            return FailureKind.TRANSIENT
        if code in AUTH_WS_CODES:
            return FailureKind.AUTH
        return FailureKind.PERMANENT
    if isinstance(exc, pylast.PyLastError):
        return FailureKind.TRANSIENT
    return None


class ScrobbleClient(Protocol):
    """Minimal submission interface required by ScrobbleWorker."""

    async def scrobble_batch(self, records: Sequence[ScrobbleRecord]) -> None: ...


class ScrobbleStore(Protocol):
    """Minimal persistence interface required by ScrobbleWorker."""

    def get_pending_scrobbles(self, limit: int = 50) -> list[ScrobbleRecord]: ...

    def has_pending_scrobbles(self) -> bool: ...

    def mark_sent(self, record_ids: Sequence[int]) -> None: ...

    def mark_failed(self, record_ids: Sequence[int], error: str) -> None: ...

    def mark_permanently_failed(self, record_ids: Sequence[int], error: str) -> None: ...


def _record_to_payload(record: ScrobbleRecord) -> dict[str, Any]:
    item: dict[str, Any] = {
        "artist": record.track.artist,
        "title": record.track.title,
        "timestamp": record.timestamp,
    }
    if record.track.album:
        item["album"] = record.track.album
    if record.track.album_artist:
        item["album_artist"] = record.track.album_artist
    if record.track.duration_sec > 0:
        item["duration"] = int(record.track.duration_sec)
    return item


class LastFmClient:
    """Async-friendly wrapper around pylast.LastFMNetwork."""

    def __init__(self, api_key: str, api_secret: str, session_key: str) -> None:
        self._network = pylast.LastFMNetwork(
            api_key=api_key,
            api_secret=api_secret,
            session_key=session_key,
        )
        self._username: str | None = None

    async def update_now_playing(self, track: Track) -> None:
        await asyncio.to_thread(
            self._network.update_now_playing,
            artist=track.artist,
            title=track.title,
            album=track.album or None,
            album_artist=track.album_artist or None,
            duration=int(track.duration_sec) if track.duration_sec > 0 else None,
        )

    async def scrobble_batch(self, records: Sequence[ScrobbleRecord]) -> None:
        payload = [_record_to_payload(rec) for rec in records]
        await asyncio.to_thread(self._network.scrobble_many, payload)

    async def is_track_loved(self, track: Track) -> bool:
        def _check_loved() -> bool:
            if not self._username:
                self._username = self._network.get_authenticated_user().get_name()
            try:
                loved = pylast.Track(
                    track.artist,
                    track.title,
                    self._network,
                    username=self._username,
                ).get_userloved()
            except pylast.WSError as exc:
                # Last.fm returns code 6 ("Track not found") for tracks not yet indexed
                if ws_error_code(exc) == pylast.STATUS_INVALID_PARAMS:
                    return False
                raise
            return bool(loved)

        return await asyncio.to_thread(_check_loved)

    async def love_track(self, track: Track) -> None:
        def _love() -> None:
            self._network.get_track(track.artist, track.title).love()

        await asyncio.to_thread(_love)

    async def unlove_track(self, track: Track) -> None:
        def _unlove() -> None:
            self._network.get_track(track.artist, track.title).unlove()

        await asyncio.to_thread(_unlove)


class WebAuthFlow:
    """Two-step Last.fm web authorization flow decoupled from terminal I/O."""

    def __init__(self, api_key: str, api_secret: str) -> None:
        network = pylast.LastFMNetwork(api_key=api_key, api_secret=api_secret)
        self._skg = pylast.SessionKeyGenerator(network)
        self.auth_url: str = self._skg.get_web_auth_url()

    def fetch_session_key(self) -> str:
        """Exchange the authorized token for a permanent Last.fm session key."""
        session_key: str = self._skg.get_web_auth_session_key(self.auth_url)
        return session_key


class ScrobbleWorker:
    """Background task that drains pending scrobbles from storage to Last.fm."""

    def __init__(
        self,
        storage: ScrobbleStore,
        client: ScrobbleClient,
        on_scrobble_success: Callable[[ScrobbleRecord], None] | None = None,
    ) -> None:
        self._storage = storage
        self._client = client
        self._on_scrobble_success = on_scrobble_success
        self._wake = asyncio.Event()
        self._backoff = 0.0
        self._stopped = False
        self._auth_failed = False

    @property
    def backoff_sec(self) -> float:
        """Current retry backoff interval in seconds (0.0 when healthy)."""
        return self._backoff

    @property
    def auth_failed(self) -> bool:
        """True if Last.fm rejected credentials and re-authentication is required."""
        return self._auth_failed

    def notify(self) -> None:
        """Wake the worker immediately when a new scrobble is queued."""
        self._wake.set()

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()

    def _handle_batch_error(
        self,
        exc: Exception,
        pending: Sequence[ScrobbleRecord],
        ids: Sequence[int],
    ) -> bool:
        kind = classify_scrobble_error(exc)
        if kind is FailureKind.AUTH:
            log.error(
                "Last.fm authentication failed (%s). %d track(s) remain queued; "
                "run 'pyscrob auth' to re-authenticate.",
                exc,
                len(pending),
            )
            self._storage.mark_failed(ids, str(exc))
            self._auth_failed = True
            self.stop()
            return False

        if kind is FailureKind.PERMANENT:
            log.error(
                "Scrobble batch permanently rejected (%d tracks); marking failed: %s",
                len(pending),
                exc,
            )
            self._storage.mark_permanently_failed(ids, str(exc))
            self._backoff = 0.0
            return True

        log.warning("Scrobble batch failed (%d tracks); will retry: %s", len(pending), exc)
        self._storage.mark_failed(ids, str(exc))
        self._backoff = (
            BASE_BACKOFF_SEC if self._backoff == 0.0 else min(self._backoff * 2, MAX_BACKOFF_SEC)
        )
        return False

    async def flush_once(self) -> bool:
        """Try to send one batch of pending scrobbles. Returns True if queue made progress or was empty."""
        pending = self._storage.get_pending_scrobbles(limit=BATCH_LIMIT)
        if not pending:
            self._backoff = 0.0
            return True

        ids = [rec.id for rec in pending if rec.id is not None]
        try:
            await self._client.scrobble_batch(pending)
        except HANDLED_SCROBBLE_ERRORS as exc:
            return self._handle_batch_error(exc, pending, ids)

        self._storage.mark_sent(ids)
        self._backoff = 0.0
        log.info("Scrobbled %d track(s) to Last.fm", len(pending))

        if self._on_scrobble_success is not None:
            for rec in pending:
                self._on_scrobble_success(rec)
        return True

    async def run(self) -> None:
        """Main background loop—drains any backlog on startup, then waits for notify() or backoff."""
        while not self._stopped:
            self._wake.clear()
            ok = await self.flush_once()

            # If a full batch succeeded and more are waiting, loop immediately
            if ok and self._storage.has_pending_scrobbles():
                continue

            timeout = self._backoff if self._backoff > 0 else IDLE_POLL_INTERVAL_SEC
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
