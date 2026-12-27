import asyncio
import os
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Self
from unittest.mock import patch

import pylast

from pyscrob.daemon import (
    DaemonConfig,
    DaemonConfigError,
    ScrobbleDaemon,
    load_lastfm_credentials,
)
from pyscrob.ipc import IpcCommandError, IpcServer, send_ipc_command
from pyscrob.models import PlaybackStatus, PlayerSnapshot, ScrobbleRecord, SettingKey, Track
from pyscrob.processor import DEFAULT_CLEANING_RULES, CleaningRules, TrackProcessor
from pyscrob.storage import Storage
from pyscrob.tracker import ScrobbleRules, ScrobbleTracker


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
        love_exc: Exception | None = None,
    ) -> None:
        self.now_playing_exc = now_playing_exc
        self.scrobble_exc = scrobble_exc
        self.love_exc = love_exc
        self.now_playing: list[Track] = []
        self.scrobbled: list[ScrobbleRecord] = []
        self.loved: set[tuple[str, str]] = set()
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

    async def is_track_loved(self, track: Track) -> bool:
        if self.love_exc is not None:
            raise self.love_exc
        return (track.artist, track.title) in self.loved

    async def love_track(self, track: Track) -> None:
        if self.love_exc is not None:
            raise self.love_exc
        self.loved.add((track.artist, track.title))

    async def unlove_track(self, track: Track) -> None:
        if self.love_exc is not None:
            raise self.love_exc
        self.loved.discard((track.artist, track.title))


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
        cleaning: CleaningRules = DEFAULT_CLEANING_RULES,
    ) -> ScrobbleDaemon:
        tracker = ScrobbleTracker(
            transform=TrackProcessor(cleaning=cleaning, edit_lookup=self.db.find_edit_rule),
            clock=self.clock,
            wall_clock=lambda: 1700000000,
        )
        return ScrobbleDaemon(
            backend=self.backend,
            queue=self.queue,
            store=self.db,
            client=client,
            tracker=tracker,
            config=DaemonConfig(tick_interval_sec=tick_interval_sec, cleaning=cleaning),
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

    async def test_ipc_commands_status_edit_love_skip_and_stop(self) -> None:
        client = FakeDaemonClient()
        daemon = self._make_daemon(client)
        song = Track(artist="Deftones", title="Change (Acoustic)", duration_sec=300.0)

        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            ipc_server = IpcServer(daemon.handle_command, runtime_path=runtime, transport="tcp")
            run_task = asyncio.create_task(daemon.run(ipc_server=ipc_server))

            for _ in range(50):
                if ipc_server.endpoint_path is not None:
                    break
                await asyncio.sleep(0.01)

            # 1. Idle status + errors when no active track exists
            idle = await send_ipc_command("status", runtime_path=runtime, transport="tcp")
            self.assertIsNone(idle["active"])
            self.assertEqual(idle["stats"], {"total_sent": 0, "pending": 0})
            with self.assertRaises(IpcCommandError):
                await send_ipc_command("skip", runtime_path=runtime, transport="tcp")
            with self.assertRaises(IpcCommandError):
                await send_ipc_command("love", runtime_path=runtime, transport="tcp")
            with self.assertRaises(IpcCommandError):
                await send_ipc_command("unknown_cmd", runtime_path=runtime, transport="tcp")

            # 2. Emit track, check status, edit with --save, and verify Now Playing + rule saved
            self.backend.emit(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, song))
            await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)
            self.clock.advance(45.0)

            active_status = await send_ipc_command("status", runtime_path=runtime, transport="tcp")
            self.assertEqual(active_status["active"]["title"], "Change (Acoustic)")
            self.assertEqual(active_status["active"]["elapsed_sec"], 45.0)
            self.assertEqual(active_status["active"]["threshold_sec"], 150.0)

            client.now_playing_called.clear()
            edited = await send_ipc_command(
                "edit",
                {
                    "artist": "Deftones",
                    "title": "Change (In the House of Flies)",
                    "album": "White Pony",
                    "save": True,
                },
                runtime_path=runtime,
                transport="tcp",
            )
            self.assertEqual(edited["title"], "Change (In the House of Flies)")
            self.assertEqual(edited["album_artist"], "Deftones")
            self.assertTrue(edited["saved"])
            await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)
            self.assertEqual(client.now_playing[-1].title, "Change (In the House of Flies)")
            self.assertEqual(client.now_playing[-1].album_artist, "Deftones")
            saved_rule = self.db.find_edit_rule("Deftones", "Change (Acoustic)")
            self.assertIsNotNone(saved_rule)
            assert saved_rule is not None
            self.assertEqual(saved_rule["title"], "Change (In the House of Flies)")

            # 3. Love toggles: unloved -> loved -> unloved, and status reflects loved state
            loved = await send_ipc_command("love", runtime_path=runtime, transport="tcp")
            self.assertEqual(loved["title"], "Change (In the House of Flies)")
            self.assertTrue(loved["loved"])
            self.assertIn(("Deftones", "Change (In the House of Flies)"), client.loved)

            status_loved = await send_ipc_command("status", runtime_path=runtime, transport="tcp")
            self.assertIs(status_loved["active"]["loved"], True)

            unloved = await send_ipc_command("love", runtime_path=runtime, transport="tcp")
            self.assertFalse(unloved["loved"])
            self.assertEqual(client.loved, set())

            status_unloved = await send_ipc_command("status", runtime_path=runtime, transport="tcp")
            self.assertIs(status_unloved["active"]["loved"], False)

            # 4. Love network failure surfaces cleanly without crashing daemon
            client.love_exc = ConnectionError("offline")
            with self.assertRaisesRegex(IpcCommandError, "Failed to update loved status"):
                await send_ipc_command("love", runtime_path=runtime, transport="tcp")
            client.love_exc = None

            # 5. Skip suppresses scrobbling even after crossing threshold
            skipped = await send_ipc_command("skip", runtime_path=runtime, transport="tcp")
            self.assertEqual(skipped["title"], "Change (In the House of Flies)")
            self.clock.advance(200.0)
            await asyncio.sleep(0.03)
            self.assertEqual(client.scrobbled, [])

            # 6. Stop shuts daemon down cleanly
            stopped = await send_ipc_command("stop", runtime_path=runtime, transport="tcp")
            self.assertTrue(stopped["stopping"])
            await asyncio.wait_for(run_task, timeout=1.0)
            self.assertTrue(self.backend.stopped)

    async def test_status_reports_custom_scrobble_rules_threshold(self) -> None:
        client = FakeDaemonClient()
        rules = ScrobbleRules(
            min_track_duration_sec=45.0,
            threshold_percent=60.0,
            max_threshold_sec=120.0,
        )
        tracker = ScrobbleTracker(clock=self.clock, wall_clock=lambda: 1700000000, rules=rules)
        daemon = ScrobbleDaemon(
            backend=self.backend,
            queue=self.queue,
            store=self.db,
            client=client,
            tracker=tracker,
            config=DaemonConfig(tick_interval_sec=0.01, scrobbling=rules),
        )
        song = Track(artist="Tool", title="Lateralus", duration_sec=500.0)
        daemon.tracker.handle_snapshot(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, song))
        status = await daemon.handle_command("status", {})
        self.assertEqual(status["active"]["threshold_sec"], 120.0)

    async def test_default_processor_cleans_tracks_and_respects_saved_edit_precedence(self) -> None:
        client = FakeDaemonClient()
        daemon = self._make_daemon(client, cleaning=CleaningRules(first_artist_only=True))

        # 1. Multi-artist + dirty title/album gets cleaned for both Now Playing and scrobble
        multi = Track(
            artist="Artist One, Artist Two",
            title="Track Name - 2011 Remaster [Explicit]",
            album="Great Album (Deluxe Edition)",
            album_artist="Artist One, Artist Two",
            duration_sec=200.0,
            artists=("Artist One", "Artist Two"),
            album_artists=("Artist One", "Artist Two"),
        )
        run_task = asyncio.create_task(daemon.run())
        self.backend.emit(PlayerSnapshot("spotify", "src-sp", PlaybackStatus.PLAYING, multi))
        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)
        self.assertEqual(client.now_playing[-1].artist, "Artist One")
        self.assertEqual(client.now_playing[-1].album_artist, "Artist One")
        self.assertEqual(client.now_playing[-1].title, "Track Name")
        self.assertEqual(client.now_playing[-1].album, "Great Album")

        self.clock.advance(110.0)
        await asyncio.wait_for(client.batch_sent.wait(), timeout=1.0)
        self.assertEqual(client.scrobbled[-1].track.artist, "Artist One")
        self.assertEqual(client.scrobbled[-1].track.title, "Track Name")

        # 2. Single artist containing a comma stays intact
        client.now_playing_called.clear()
        tyler = Track(
            artist="Tyler, The Creator",
            title="EARFQUAKE [Explicit]",
            album="IGOR",
            album_artist="Tyler, The Creator",
            duration_sec=190.0,
            artists=("Tyler, The Creator",),
            album_artists=("Tyler, The Creator",),
        )
        self.backend.emit(PlayerSnapshot("spotify", "src-sp", PlaybackStatus.PLAYING, tyler))
        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)
        self.assertEqual(client.now_playing[-1].artist, "Tyler, The Creator")
        self.assertEqual(client.now_playing[-1].title, "EARFQUAKE")

        # 3. Saved edit rule keyed on raw_track overrides only specified fields
        self.db.save_edit_rule(
            "Tyler, The Creator",
            "NMW - Remastered",
            new_title="NEW MAGIC WAND",
        )
        client.now_playing_called.clear()
        raw_override = Track(
            artist="Tyler, The Creator",
            title="NMW - Remastered",
            album="IGOR (Deluxe Edition)",
            duration_sec=195.0,
            artists=("Tyler, The Creator",),
        )
        self.backend.emit(PlayerSnapshot("spotify", "src-sp", PlaybackStatus.PLAYING, raw_override))
        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)
        self.assertEqual(client.now_playing[-1].title, "NEW MAGIC WAND")
        self.assertEqual(client.now_playing[-1].album, "IGOR")

        # 4. YouTube video from firefox splits Artist - Title and strips video noise
        client.now_playing_called.clear()
        yt = Track(
            artist="DeftonesVEVO",
            title="Deftones - Digital Bath (Official Music Video)",
            album="",
            duration_sec=255.0,
            artists=("DeftonesVEVO",),
        )
        self.backend.emit(PlayerSnapshot("firefox", "src-ff", PlaybackStatus.PLAYING, yt))
        await asyncio.wait_for(client.now_playing_called.wait(), timeout=1.0)
        self.assertEqual(client.now_playing[-1].artist, "Deftones")
        self.assertEqual(client.now_playing[-1].title, "Digital Bath")

        daemon.request_stop()
        await asyncio.wait_for(run_task, timeout=1.0)


if __name__ == "__main__":
    unittest.main()
