from __future__ import annotations

import asyncio
import logging
import webbrowser
from collections.abc import Callable, Sequence
from typing import Any

import pylast

from pyscrob.models import ScrobbleRecord, Track
from pyscrob.storage import Storage

log = logging.getLogger(__name__)

BASE_BACKOFF_SEC = 15.0
MAX_BACKOFF_SEC = 300.0
BATCH_LIMIT = 50  # Last.fm track.scrobble max batch size

DEFAULT_API_KEY = ""
DEFAULT_API_SECRET = ""


class LastFmClient:
    """Async-friendly wrapper around pylast.LastFMNetwork."""

    def __init__(self, api_key: str, api_secret: str, session_key: str) -> None:
        self._network = pylast.LastFMNetwork(
            api_key=api_key,
            api_secret=api_secret,
            session_key=session_key,
        )

    async def update_now_playing(self, track: Track) -> None:
        await asyncio.to_thread(
            self._network.update_now_playing,
            artist=track.artist,
            title=track.title,
            album=track.album or None,
            duration=int(track.duration_sec) if track.duration_sec > 0 else None,
        )

    async def scrobble_batch(self, records: Sequence[ScrobbleRecord]) -> None:
        payload: list[dict[str, Any]] = []
        for rec in records:
            item: dict[str, Any] = {
                "artist": rec.track.artist,
                "title": rec.track.title,
                "timestamp": rec.timestamp,
            }
            if rec.track.album:
                item["album"] = rec.track.album
            if rec.track.duration_sec > 0:
                item["duration"] = int(rec.track.duration_sec)
            payload.append(item)

        await asyncio.to_thread(self._network.scrobble_many, payload)

    async def love_track(self, track: Track) -> None:
        def _love() -> None:
            self._network.get_track(track.artist, track.title).love()

        await asyncio.to_thread(_love)


def authenticate_interactive(api_key: str, api_secret: str) -> str:
    """Run Last.fm's web auth flow once and return the permanent session key."""
    network = pylast.LastFMNetwork(api_key=api_key, api_secret=api_secret)
    skg = pylast.SessionKeyGenerator(network)
    url = skg.get_web_auth_url()

    print(f"\nAuthorize pyscrob in your browser:\n  {url}\n")
    webbrowser.open(url)
    input("Press Enter AFTER clicking 'Yes, allow access' on Last.fm... ")

    session_key: str = skg.get_web_auth_session_key(url)
    return session_key


class ScrobbleWorker:
    """Background task that drains pending scrobbles from SQLite to Last.fm."""

    def __init__(
        self,
        storage: Storage,
        client: LastFmClient,
        on_scrobble_success: Callable[[ScrobbleRecord], None] | None = None,
    ) -> None:
        self._storage = storage
        self._client = client
        self._on_scrobble_success = on_scrobble_success
        self._wake = asyncio.Event()
        self._backoff = 0.0
        self._stopped = False

    def notify(self) -> None:
        """Wake the worker immediately when a new scrobble is queued."""
        self._wake.set()

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()

    async def flush_once(self) -> bool:
        """Try to send one batch of pending scrobbles. Returns True if queue made progress or was empty."""
        pending = self._storage.get_pending_scrobbles(limit=BATCH_LIMIT)
        if not pending:
            self._backoff = 0.0
            return True

        ids = [rec.id for rec in pending if rec.id is not None]
        try:
            await self._client.scrobble_batch(pending)
        except Exception as exc:
            log.warning("Scrobble batch failed (%d tracks); will retry: %s", len(pending), exc)
            self._storage.mark_failed(ids, str(exc))
            self._backoff = (
                BASE_BACKOFF_SEC if self._backoff == 0.0 else min(self._backoff * 2, MAX_BACKOFF_SEC)
            )
            return False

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
            if ok and self._storage.get_pending_scrobbles(limit=1):
                continue

            timeout = self._backoff if self._backoff > 0 else 60.0
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            except TimeoutError:
                pass
