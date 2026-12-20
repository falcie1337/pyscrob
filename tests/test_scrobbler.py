import asyncio
import unittest
from collections.abc import Sequence
from unittest.mock import MagicMock, patch

import pylast

from pyscrob.models import ScrobbleRecord, Track
from pyscrob.scrobbler import (
    BASE_BACKOFF_SEC,
    BATCH_LIMIT,
    MAX_BACKOFF_SEC,
    FailureKind,
    LastFmClient,
    ScrobbleWorker,
    classify_scrobble_error,
)
from pyscrob.storage import Storage


class FakeLastFmClient:
    def __init__(self, should_fail: bool = False, exc: Exception | None = None) -> None:
        self.should_fail = should_fail
        self.exc = exc
        self.sent: list[ScrobbleRecord] = []
        self.batch_sent = asyncio.Event()

    async def scrobble_batch(self, records: Sequence[ScrobbleRecord]) -> None:
        if self.exc is not None:
            raise self.exc
        if self.should_fail:
            raise ConnectionError("offline")
        self.sent.extend(records)
        self.batch_sent.set()


class TestScrobbleWorker(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = Storage(":memory:")
        self.record = ScrobbleRecord(
            track=Track(artist="Deftones", title="Knife Prty", duration_sec=289.0),
            timestamp=1700000200,
            player_name="firefox",
        )
        self.db.enqueue_scrobble(self.record)

    def tearDown(self) -> None:
        self.db.close()

    async def test_offline_backoff_then_recovery(self) -> None:
        client = FakeLastFmClient(should_fail=True)
        succeeded: list[ScrobbleRecord] = []
        worker = ScrobbleWorker(self.db, client, on_scrobble_success=succeeded.append)

        # First attempt fails -> stays pending, backoff starts
        ok = await worker.flush_once()
        self.assertFalse(ok)
        self.assertEqual(worker.backoff_sec, BASE_BACKOFF_SEC)
        self.assertEqual(self.db.get_pending_scrobbles()[0].attempts, 1)

        # Network recovers -> batch succeeds, backoff resets, hook fires
        client.should_fail = False
        ok = await worker.flush_once()
        self.assertTrue(ok)
        self.assertEqual(worker.backoff_sec, 0.0)
        self.assertEqual(self.db.get_pending_scrobbles(), [])
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(len(succeeded), 1)

    async def test_empty_queue_returns_true_with_zero_backoff(self) -> None:
        with Storage(":memory:") as empty_db:
            client = FakeLastFmClient()
            worker = ScrobbleWorker(empty_db, client)
            ok = await worker.flush_once()
            self.assertTrue(ok)
            self.assertEqual(worker.backoff_sec, 0.0)
            self.assertEqual(client.sent, [])

    async def test_exponential_backoff_caps_at_max(self) -> None:
        client = FakeLastFmClient(should_fail=True)
        worker = ScrobbleWorker(self.db, client)

        seen_backoffs: list[float] = []
        for _ in range(7):
            ok = await worker.flush_once()
            self.assertFalse(ok)
            seen_backoffs.append(worker.backoff_sec)

        # 15 -> 30 -> 60 -> 120 -> 240 -> 300 -> 300
        self.assertEqual(seen_backoffs[0], BASE_BACKOFF_SEC)
        self.assertEqual(seen_backoffs[-1], MAX_BACKOFF_SEC)
        self.assertEqual(seen_backoffs[-2], MAX_BACKOFF_SEC)
        self.assertEqual(self.db.get_pending_scrobbles()[0].attempts, 7)

    async def test_non_retriable_programming_error_propagates(self) -> None:
        client = FakeLastFmClient(exc=TypeError("unexpected bug"))
        worker = ScrobbleWorker(self.db, client)

        with self.assertRaises(TypeError):
            await worker.flush_once()

    async def test_transient_ws_error_retries_with_backoff(self) -> None:
        # pylast parses XML error codes as strings ("16" = Temporarily Unavailable)
        client = FakeLastFmClient(exc=pylast.WSError(None, "16", "Temporarily unavailable"))
        worker = ScrobbleWorker(self.db, client)

        ok = await worker.flush_once()
        self.assertFalse(ok)
        self.assertFalse(worker.auth_failed)
        self.assertEqual(worker.backoff_sec, BASE_BACKOFF_SEC)
        self.assertTrue(self.db.has_pending_scrobbles())
        self.assertEqual(self.db.get_pending_scrobbles()[0].attempts, 1)

    async def test_auth_ws_error_preserves_queue_and_stops_worker(self) -> None:
        # Code "9" = Invalid session key
        client = FakeLastFmClient(exc=pylast.WSError(None, "9", "Invalid session key"))
        worker = ScrobbleWorker(self.db, client)

        await asyncio.wait_for(worker.run(), timeout=1.0)

        self.assertTrue(worker.auth_failed)
        # Tracks must remain pending so user history is not lost before re-auth
        pending = self.db.get_pending_scrobbles()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].attempts, 1)

    async def test_permanent_ws_error_marks_rows_failed_without_blocking_queue(self) -> None:
        # Code "6" = Invalid parameters
        client = FakeLastFmClient(exc=pylast.WSError(None, "6", "Invalid parameters"))
        worker = ScrobbleWorker(self.db, client)

        ok = await worker.flush_once()
        self.assertTrue(ok)
        self.assertFalse(worker.auth_failed)
        self.assertEqual(worker.backoff_sec, 0.0)
        self.assertFalse(self.db.has_pending_scrobbles())
        self.assertEqual(self.db.get_pending_scrobbles(), [])

    async def test_batch_limit_drains_more_than_50_offline_tracks(self) -> None:
        # 1 track already queued in setUp; add 64 more -> 65 total
        for i in range(64):
            self.db.enqueue_scrobble(
                ScrobbleRecord(
                    track=Track(artist="Deftones", title=f"Track {i}", duration_sec=200.0),
                    timestamp=1700000300 + i,
                    player_name="firefox",
                )
            )

        client = FakeLastFmClient()
        worker = ScrobbleWorker(self.db, client)

        # First flush sends at most BATCH_LIMIT (50)
        self.assertTrue(await worker.flush_once())
        self.assertEqual(len(client.sent), BATCH_LIMIT)
        self.assertEqual(len(self.db.get_pending_scrobbles(limit=100)), 15)

        # Second flush drains the remaining 15
        self.assertTrue(await worker.flush_once())
        self.assertEqual(len(client.sent), 65)
        self.assertEqual(self.db.get_pending_scrobbles(), [])

    async def test_run_loop_wakes_on_notify_and_stops_cleanly(self) -> None:
        client = FakeLastFmClient()
        worker = ScrobbleWorker(self.db, client)

        task = asyncio.create_task(worker.run())
        # Wait deterministically for startup flush to drain the 1 track from setUp
        await asyncio.wait_for(client.batch_sent.wait(), timeout=1.0)
        self.assertEqual(len(client.sent), 1)

        # Enqueue a second track and wake the sleeping worker immediately
        client.batch_sent.clear()
        self.db.enqueue_scrobble(
            ScrobbleRecord(
                track=Track(artist="Deftones", title="Street Carp", duration_sec=161.0),
                timestamp=1700000900,
                player_name="firefox",
            )
        )
        worker.notify()
        await asyncio.wait_for(client.batch_sent.wait(), timeout=1.0)
        self.assertEqual(len(client.sent), 2)

        worker.stop()
        await asyncio.wait_for(task, timeout=1.0)
        self.assertTrue(task.done())


class TestClassifyScrobbleError(unittest.TestCase):
    def test_error_classification(self) -> None:
        self.assertEqual(
            classify_scrobble_error(pylast.NetworkError(None, "offline")),
            FailureKind.TRANSIENT,
        )
        self.assertEqual(
            classify_scrobble_error(pylast.MalformedResponseError(None, "bad xml")),
            FailureKind.TRANSIENT,
        )
        self.assertEqual(classify_scrobble_error(TimeoutError("timed out")), FailureKind.TRANSIENT)

        for code in ("8", 11, "16", 29):
            with self.subTest(transient_code=code):
                self.assertEqual(
                    classify_scrobble_error(pylast.WSError(None, code, "transient")),
                    FailureKind.TRANSIENT,
                )

        for code in ("4", "9", 10, "13", 26):
            with self.subTest(auth_code=code):
                self.assertEqual(
                    classify_scrobble_error(pylast.WSError(None, code, "auth")),
                    FailureKind.AUTH,
                )

        for code in ("3", "5", 6, "not-a-number"):
            with self.subTest(permanent_code=code):
                self.assertEqual(
                    classify_scrobble_error(pylast.WSError(None, code, "permanent")),
                    FailureKind.PERMANENT,
                )

        self.assertIsNone(classify_scrobble_error(TypeError("bug")))


class TestLastFmClientLove(unittest.IsolatedAsyncioTestCase):
    async def test_is_track_loved_caches_username_and_handles_track_not_found(self) -> None:
        fake_network = MagicMock()
        fake_user = MagicMock()
        fake_user.get_name.return_value = "alice"
        fake_network.get_authenticated_user.return_value = fake_user

        with patch("pyscrob.scrobbler.pylast.LastFMNetwork", return_value=fake_network):
            client = LastFmClient("key", "secret", "sk")

        track = Track(artist="Deftones", title="Digital Bath", duration_sec=255.0)
        fake_track = MagicMock()
        fake_track.get_userloved.return_value = True

        with patch("pyscrob.scrobbler.pylast.Track", return_value=fake_track) as mock_track_cls:
            self.assertTrue(await client.is_track_loved(track))
            mock_track_cls.assert_called_once_with(
                "Deftones", "Digital Bath", fake_network, username="alice"
            )

            # Second call reuses cached username and treats code 6 ("Track not found") as False
            fake_track.get_userloved.side_effect = pylast.WSError(None, "6", "Track not found")
            self.assertFalse(await client.is_track_loved(track))

        fake_user.get_name.assert_called_once()

        # unlove_track delegates to pylast track.unlove()
        await client.unlove_track(track)
        fake_network.get_track.assert_called_with("Deftones", "Digital Bath")
        fake_network.get_track.return_value.unlove.assert_called_once()

    async def test_album_artist_forwarded_to_now_playing_and_scrobble_many(self) -> None:
        fake_network = MagicMock()
        with patch("pyscrob.scrobbler.pylast.LastFMNetwork", return_value=fake_network):
            client = LastFmClient("key", "secret", "sk")

        track = Track(
            artist="Crush 40",
            title="Open Your Heart",
            album="Sonic Adventure OST",
            album_artist="SEGA SOUND TEAM",
            duration_sec=313.0,
        )
        await client.update_now_playing(track)
        fake_network.update_now_playing.assert_called_once_with(
            artist="Crush 40",
            title="Open Your Heart",
            album="Sonic Adventure OST",
            album_artist="SEGA SOUND TEAM",
            duration=313,
        )

        rec = ScrobbleRecord(track=track, timestamp=1700001000, player_name="spotify_player")
        await client.scrobble_batch([rec])
        fake_network.scrobble_many.assert_called_once_with(
            [
                {
                    "artist": "Crush 40",
                    "title": "Open Your Heart",
                    "timestamp": 1700001000,
                    "album": "Sonic Adventure OST",
                    "album_artist": "SEGA SOUND TEAM",
                    "duration": 313,
                }
            ]
        )


if __name__ == "__main__":
    unittest.main()

