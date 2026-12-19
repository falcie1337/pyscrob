import asyncio
import os
import unittest
from collections.abc import Sequence
from typing import Self
from unittest.mock import patch

import pylast

from pyscrob.daemon import (
    DaemonConfig,
    DaemonConfigError,
    ScrobbleDaemon,
    apply_saved_edit_rules,
    load_lastfm_credentials,
)
from pyscrob.models import PlaybackStatus, PlayerSnapshot, ScrobbleRecord, SettingKey, Track
from pyscrob.storage import Storage
from pyscrob.tracker import ScrobbleTracker


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeBackend:
    def __init__(self, queue: asyncio.Queue[PlayerSnapshot]) -> None:
        self.queue = queue
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        await self.stop()

    def emit(self, snapshot: PlayerSnapshot) -> None:
        self.queue.put_nowait(snapshot)


class FakeDaemonClient:
    def __init__(
        self,
        *,
        now_playing_exc: Exception | None = None,
        scrobble_exc: Exception | None = None,
    ) -> None:
        self.now_playing_exc = now_playing_exc
        self.scrobble_exc = scrobble_exc
        self.now_playing: list[Track] = []
        self.scrobbled: list[ScrobbleRecord] = []
        self.now_playing_called = asyncio.Event()
        self.batch_attempted = asyncio.Event()
        self.batch_sent = asyncio.Event()

    async def update_now_playing(self, track: Track) -> None:
        self.now_playing_called.set()
        if self.now_playing_exc is not None:
            raise self.now_playing_exc
        self.now_playing.append(track)

    async def scrobble_batch(self, records: Sequence[ScrobbleRecord]) -> None:
        self.batch_attempted.set()
        if self.scrobble_exc is not None:
            raise self.scrobble_exc
        self.scrobbled.extend(records)
        self.batch_sent.set()


class TestDaemonCredentials(unittest.TestCase):
    def test_load_lastfm_credentials_from_storage_and_env_override(self) -> None:
        with Storage(":memory:") as db:
            db.set_kv(SettingKey.LASTFM_API_KEY, "db-key")
            db.set_kv(SettingKey.LASTFM_API_SECRET, "db-secret")
            db.set_kv(SettingKey.LASTFM_SESSION_KEY, "db-sk")

            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(load_lastfm_credentials(db), ("db-key", "db-secret", "db-sk"))

            env = {"PYSCROB_API_KEY": "env-key", "PYSCROB_API_SECRET": "env-secret"}
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(load_lastfm_credentials(db), ("env-key", "env-secret", "db-sk"))

    def test_load_lastfm_credentials_raises_when_missing(self) -> None:
        with Storage(":memory:") as db:
            db.set_kv(SettingKey.LASTFM_API_KEY, "only-key")
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(DaemonConfigError):
                    load_lastfm_credentials(db)


class TestScrobbleDaemon(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = Storage(":memory:")
        self.clock = FakeClock()
        self.queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        self.backend = FakeBackend(self.queue)

    def tearDown(self) -> None:
        self.db.close()

    def _make_daemon(
        self,
        client: FakeDaemonClient,
        *,
        tick_interval_sec: float = 0.01,
    ) -> ScrobbleDaemon:
        tracker = ScrobbleTracker(
            transform=lambda track: apply_saved_edit_rules(self.db, track),
            clock=self.clock,
            wall_clock=lambda: 1700000000,
        )
        return ScrobbleDaemon(
            backend=self.backend,
            queue=self.queue,
            store=self.db,
            client=client,
            tracker=tracker,
            config=DaemonConfig(tick_interval_sec=tick_interval_sec),
        )

    async def test_full_pipeline_now_playing_threshold_scrobble_and_clean_shutdown(self) -> None:
        client = FakeDaemonClient()
        daemon = self._make_daemon(client)
        song = Track(artist="Deftones", title="Digital Bath", album="White Pony", duration_sec=255.0)

        run_task = asyncio.create_task(daemon.run())
        self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, song))

        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)
        self.assertEqual(client.now_playing, [song])
        self.assertEqual(client.scrobbled, [])

        # Advance past 50% threshold (127.5s) -> threshold loop queues & worker submits
        self.clock.advance(130.0)
        await asyncio.wait_for(client.batch_sent.wait(), timeout=1.0)

        self.assertEqual(len(client.scrobbled), 1)
        self.assertEqual(client.scrobbled[0].track, song)
        self.assertFalse(self.db.has_pending_scrobbles())
        self.assertEqual(self.db.get_stats()["total_sent"], 1)

        daemon.request_stop()
        await asyncio.wait_for(run_task, timeout=1.0)
        self.assertTrue(self.backend.started)
        self.assertTrue(self.backend.stopped)

    async def test_saved_edit_rules_applied_to_now_playing_and_scrobble(self) -> None:
        self.db.save_edit_rule(
            "deftones",
            "change - remastered",
            new_title="Change (In the House of Flies)",
            new_album="White Pony",
        )
        client = FakeDaemonClient()
        daemon = self._make_daemon(client)
        raw_song = Track(artist="Deftones", title="Change - Remastered", duration_sec=300.0)

        run_task = asyncio.create_task(daemon.run())
        self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, raw_song))

        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)
        self.assertEqual(client.now_playing[0].title, "Change (In the House of Flies)")
        self.assertEqual(client.now_playing[0].album, "White Pony")

        self.clock.advance(160.0)
        await asyncio.wait_for(client.batch_sent.wait(), timeout=1.0)
        self.assertEqual(client.scrobbled[0].track.title, "Change (In the House of Flies)")
        self.assertEqual(client.scrobbled[0].track.album, "White Pony")

        daemon.request_stop()
        await asyncio.wait_for(run_task, timeout=1.0)

    async def test_now_playing_network_error_does_not_crash_pipeline(self) -> None:
        client = FakeDaemonClient(now_playing_exc=ConnectionError("offline"))
        daemon = self._make_daemon(client)
        song = Track(artist="Tool", title="Schism", duration_sec=400.0)

        run_task = asyncio.create_task(daemon.run())
        self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, song))
        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)

        # Even though Now Playing failed, threshold scrobble still succeeds
        self.clock.advance(210.0)
        await asyncio.wait_for(client.batch_sent.wait(), timeout=1.0)
        self.assertEqual(len(client.scrobbled), 1)

        daemon.request_stop()
        await asyncio.wait_for(run_task, timeout=1.0)

    async def test_auth_failure_in_worker_continues_queuing_offline_plays(self) -> None:
        client = FakeDaemonClient(scrobble_exc=pylast.WSError(None, "9", "Invalid session key"))
        daemon = self._make_daemon(client)
        song1 = Track(artist="Deftones", title="Knife Prty", duration_sec=280.0)
        song2 = Track(artist="Deftones", title="Korea", duration_sec=200.0)

        run_task = asyncio.create_task(daemon.run())
        self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, song1))
        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)

        # Trigger song 1 scrobble -> worker hits auth error and stops submitting
        self.clock.advance(150.0)
        await asyncio.wait_for(client.batch_attempted.wait(), timeout=1.0)
        await asyncio.sleep(0.02)
        self.assertTrue(daemon.worker.auth_failed)
        self.assertFalse(run_task.done())

        # Play song 2 while worker is paused -> must still be tracked and persisted offline
        client.now_playing_called.clear()
        self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, song2))
        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)
        self.clock.advance(110.0)

        daemon.request_stop()
        await asyncio.wait_for(run_task, timeout=1.0)

        pending = self.db.get_pending_scrobbles()
        self.assertEqual([r.track.title for r in pending], ["Knife Prty", "Korea"])

    async def test_shutdown_flushes_threshold_crossed_track_before_exit(self) -> None:
        # Large tick interval ensures threshold loop doesn't fire before stop
        client = FakeDaemonClient()
        daemon = self._make_daemon(client, tick_interval_sec=60.0)
        song = Track(artist="Meshuggah", title="Bleed", duration_sec=442.0)

        run_task = asyncio.create_task(daemon.run())
        self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, song))
        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)

        self.clock.advance(250.0)
        daemon.request_stop()
        await asyncio.wait_for(run_task, timeout=1.0)

        # Track crossed threshold before shutdown and must be safely persisted
        pending = self.db.get_pending_scrobbles()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].track.title, "Bleed")

    async def test_unexpected_task_exception_propagates_and_stops_backend(self) -> None:
        client = FakeDaemonClient(now_playing_exc=RuntimeError("unexpected bug"))
        daemon = self._make_daemon(client)
        song = Track(artist="Deftones", title="Minerva", duration_sec=257.0)

        run_task = asyncio.create_task(daemon.run())
        self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, song))

        with self.assertRaisesRegex(RuntimeError, "unexpected bug"):
            await asyncio.wait_for(run_task, timeout=1.0)

        self.assertTrue(self.backend.stopped)

    async def test_slow_now_playing_does_not_block_newer_snapshots(self) -> None:
        first_started = asyncio.Event()
        first_cancelled = asyncio.Event()
        second_done = asyncio.Event()

        class SlowFirstClient(FakeDaemonClient):
            async def update_now_playing(self, track: Track) -> None:
                if track.title == "Track 1":
                    first_started.set()
                    try:
                        await asyncio.sleep(10.0)
                    except asyncio.CancelledError:
                        first_cancelled.set()
                        raise
                self.now_playing.append(track)
                second_done.set()

        client = SlowFirstClient()
        daemon = self._make_daemon(client)
        t1 = Track(artist="Artist", title="Track 1", duration_sec=200.0)
        t2 = Track(artist="Artist", title="Track 2", duration_sec=200.0)

        run_task = asyncio.create_task(daemon.run())
        self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, t1))
        await asyncio.wait_for(first_started.wait(), timeout=1.0)

        # Emit Track 2 while Track 1's Now Playing is still hung -> must cancel Track 1 & send Track 2
        self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, t2))
        await asyncio.wait_for(first_cancelled.wait(), timeout=1.0)
        await asyncio.wait_for(second_done.wait(), timeout=1.0)
        self.assertEqual(client.now_playing, [t2])

        daemon.request_stop()
        await asyncio.wait_for(run_task, timeout=1.0)


if __name__ == "__main__":
    unittest.main()
