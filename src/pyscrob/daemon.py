from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from pyscrob.backends import create_backend
from pyscrob.backends.base import MediaBackend
from pyscrob.models import EditRule, PlayerSnapshot, ScrobbleRecord, SettingKey, Track
from pyscrob.scrobbler import (
    HANDLED_SCROBBLE_ERRORS,
    FailureKind,
    LastFmClient,
    ScrobbleClient,
    ScrobbleStore,
    ScrobbleWorker,
    classify_scrobble_error,
)
from pyscrob.storage import Storage
from pyscrob.tracker import ScrobbleTracker, TrackerResult

log = logging.getLogger(__name__)

DEFAULT_TICK_INTERVAL_SEC = 1.0
DEFAULT_NOW_PLAYING_TIMEOUT_SEC = 10.0


class DaemonConfigError(RuntimeError):
    """Raised when required daemon configuration (such as Last.fm auth) is missing."""


class DaemonClient(ScrobbleClient, Protocol):
    """Submission + Now Playing interface required by ScrobbleDaemon."""

    async def update_now_playing(self, track: Track) -> None: ...


class DaemonStore(ScrobbleStore, Protocol):
    """Persistence interface required by ScrobbleDaemon."""

    def enqueue_scrobble(self, record: ScrobbleRecord) -> int: ...

    def find_edit_rule(self, raw_artist: str, raw_title: str) -> EditRule | None: ...


@dataclass(frozen=True, slots=True)
class DaemonConfig:
    """Runtime settings for ScrobbleDaemon."""

    tick_interval_sec: float = DEFAULT_TICK_INTERVAL_SEC
    now_playing_timeout_sec: float = DEFAULT_NOW_PLAYING_TIMEOUT_SEC
    allowed_players: set[str] | None = None
    ignored_players: set[str] | None = None


def load_lastfm_credentials(storage: Storage) -> tuple[str, str, str]:
    """Load Last.fm API key, secret, and session key from env / SQLite storage."""
    api_key = (
        os.environ.get("PYSCROB_API_KEY") or storage.get_kv(SettingKey.LASTFM_API_KEY) or ""
    ).strip()
    api_secret = (
        os.environ.get("PYSCROB_API_SECRET") or storage.get_kv(SettingKey.LASTFM_API_SECRET) or ""
    ).strip()
    session_key = (storage.get_kv(SettingKey.LASTFM_SESSION_KEY) or "").strip()

    if not (api_key and api_secret and session_key):
        raise DaemonConfigError(
            "Last.fm credentials or session key missing. Run 'pyscrob auth' first."
        )
    return api_key, api_secret, session_key


def apply_saved_edit_rules(store: DaemonStore, track: Track) -> Track:
    """Apply persisted case-insensitive metadata overrides from storage, if present."""
    rule = store.find_edit_rule(track.artist, track.title)
    if rule is None:
        return track
    return replace(
        track,
        artist=rule["artist"] if rule["artist"] is not None else track.artist,
        title=rule["title"] if rule["title"] is not None else track.title,
        album=rule["album"] if rule["album"] is not None else track.album,
    )


class ScrobbleDaemon:
    """Orchestrates backend snapshot capture, tracking, persistence, and Last.fm submission."""

    def __init__(
        self,
        backend: MediaBackend,
        queue: asyncio.Queue[PlayerSnapshot],
        store: DaemonStore,
        client: DaemonClient,
        *,
        tracker: ScrobbleTracker | None = None,
        worker: ScrobbleWorker | None = None,
        config: DaemonConfig | None = None,
    ) -> None:
        self._backend = backend
        self._queue = queue
        self._store = store
        self._client = client
        self._config = config or DaemonConfig()
        self._tracker = tracker or ScrobbleTracker(
            transform=lambda track: apply_saved_edit_rules(store, track)
        )
        self._worker = worker or ScrobbleWorker(store, client)
        self._stop_event = asyncio.Event()
        self._now_playing_task: asyncio.Task[None] | None = None
        self._fatal_error: BaseException | None = None

    @property
    def tracker(self) -> ScrobbleTracker:
        return self._tracker

    @property
    def worker(self) -> ScrobbleWorker:
        return self._worker

    def request_stop(self) -> None:
        """Signal the daemon to shut down gracefully."""
        self._stop_event.set()
        self._worker.stop()

    def _enqueue_scrobbles(self, records: list[ScrobbleRecord]) -> None:
        if not records:
            return
        for record in records:
            self._store.enqueue_scrobble(record)
        self._worker.notify()

    async def _send_now_playing(self, track: Track) -> None:
        try:
            await asyncio.wait_for(
                self._client.update_now_playing(track),
                timeout=self._config.now_playing_timeout_sec,
            )
            log.info("Now playing: %s - %s", track.artist, track.title)
        except HANDLED_SCROBBLE_ERRORS as exc:
            kind = classify_scrobble_error(exc)
            if kind is FailureKind.AUTH:
                log.error(
                    "Last.fm rejected Now Playing due to auth failure (%s); "
                    "run 'pyscrob auth' to re-authenticate.",
                    exc,
                )
            else:
                log.warning("Failed to update Now Playing (%s - %s): %s", track.artist, track.title, exc)

    def _on_now_playing_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        if (exc := task.exception()) is not None:
            self._fatal_error = exc
            self._stop_event.set()

    def _dispatch_now_playing(self, track: Track) -> None:
        """Send Now Playing without blocking snapshot processing; latest track wins."""
        if self._now_playing_task is not None and not self._now_playing_task.done():
            self._now_playing_task.cancel()
        task = asyncio.create_task(self._send_now_playing(track), name="daemon-now-playing")
        task.add_done_callback(self._on_now_playing_done)
        self._now_playing_task = task

    def _dispatch_result(self, result: TrackerResult) -> None:
        self._enqueue_scrobbles(result.scrobbles)
        if result.now_playing is not None:
            self._dispatch_now_playing(result.now_playing)

    async def _snapshot_loop(self) -> None:
        while not self._stop_event.is_set():
            snapshot = await self._queue.get()
            result = self._tracker.handle_snapshot(snapshot)
            self._dispatch_result(result)

    async def _threshold_loop(self) -> None:
        while not self._stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._config.tick_interval_sec,
                )
            self._enqueue_scrobbles(self._tracker.check_scrobbles())

    async def run(self) -> None:
        """Run the full scrobbling pipeline until stopped or a fatal error occurs."""
        log.info("Starting pyscrob daemon...")
        async with self._backend:
            stop_waiter = asyncio.create_task(self._stop_event.wait(), name="daemon-stop-waiter")
            snapshot_task = asyncio.create_task(self._snapshot_loop(), name="daemon-snapshot-loop")
            threshold_task = asyncio.create_task(self._threshold_loop(), name="daemon-threshold-loop")
            worker_task = asyncio.create_task(self._worker.run(), name="daemon-scrobble-worker")

            watched: set[asyncio.Task[object]] = {
                stop_waiter,
                snapshot_task,
                threshold_task,
                worker_task,
            }
            all_tasks = set(watched)

            try:
                while not self._stop_event.is_set():
                    done, watched = await asyncio.wait(
                        watched, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        if task is stop_waiter:
                            continue
                        exc = task.exception()
                        if exc is not None:
                            raise exc
                        if task is worker_task and self._worker.auth_failed:
                            log.warning(
                                "Scrobble submission paused due to auth failure; "
                                "continuing to queue plays offline."
                            )
                            continue
                        # Any other loop exiting unexpectedly terminates the daemon
                        self._stop_event.set()
            finally:
                self._stop_event.set()
                self._worker.stop()
                if self._now_playing_task is not None:
                    all_tasks.add(self._now_playing_task)
                for task in all_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*all_tasks, return_exceptions=True)

                # Flush any tracks that crossed the threshold before final shutdown
                self._enqueue_scrobbles(self._tracker.check_scrobbles())

            if self._fatal_error is not None:
                raise self._fatal_error

        log.info("pyscrob daemon stopped.")


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, callback: Callable[[], None]) -> None:
    """Register SIGINT/SIGTERM handlers on POSIX; no-op on platforms without signal support."""
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, ValueError):
            loop.add_signal_handler(sig, callback)


async def run_daemon(
    config: DaemonConfig | None = None,
    db_path: Path | str | None = None,
) -> None:
    """Initialize all production components and run the background scrobbling daemon."""
    cfg = config or DaemonConfig()
    with Storage(db_path) as storage:
        api_key, api_secret, session_key = load_lastfm_credentials(storage)
        client = LastFmClient(api_key, api_secret, session_key)
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = create_backend(
            queue=queue,
            allowed_players=cfg.allowed_players,
            ignored_players=cfg.ignored_players,
        )
        daemon = ScrobbleDaemon(
            backend=backend,
            queue=queue,
            store=storage,
            client=client,
            config=cfg,
        )
        _install_signal_handlers(asyncio.get_running_loop(), daemon.request_stop)
        await daemon.run()
