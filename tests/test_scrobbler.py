import unittest
import asyncio
from collections.abc import Sequence

from pyscrob.models import ScrobbleRecord, Track
from pyscrob.scrobbler import BASE_BACKOFF_SEC, BATCH_LIMIT, MAX_BACKOFF_SEC, ScrobbleWorker
from pyscrob.storage import Storage


class FakeLastFmClient:
    def __init__(self, should_fail: bool = False) -> None:
        self.should_fail = should_fail
        self.sent: list[ScrobbleRecord] = []

    async def scrobble_batch(self, records: Sequence[ScrobbleRecord]) -> None:
        if self.should_fail:
            raise ConnectionError("offline")
        self.sent.extend(records)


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
        worker = ScrobbleWorker(self.db, client, on_scrobble_success=succeeded.append)  # type: ignore[arg-type]

        # First attempt fails -> stays pending, backoff starts
        ok = await worker.flush_once()
        self.assertFalse(ok)
        self.assertEqual(worker._backoff, BASE_BACKOFF_SEC)
        self.assertEqual(self.db.get_pending_scrobbles()[0].attempts, 1)

        # Network recovers -> batch succeeds, backoff resets, hook fires
        client.should_fail = False
        ok = await worker.flush_once()
        self.assertTrue(ok)
        self.assertEqual(worker._backoff, 0.0)
        self.assertEqual(self.db.get_pending_scrobbles(), [])
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(len(succeeded), 1)

    async def test_empty_queue_returns_true_with_zero_backoff(self) -> None:
        empty_db = Storage(":memory:")
        try:
            client = FakeLastFmClient()
            worker = ScrobbleWorker(empty_db, client)  # type: ignore[arg-type]
            ok = await worker.flush_once()
            self.assertTrue(ok)
            self.assertEqual(worker._backoff, 0.0)
            self.assertEqual(client.sent, [])
        finally:
            empty_db.close()

    async def test_exponential_backoff_caps_at_max(self) -> None:
        client = FakeLastFmClient(should_fail=True)
        worker = ScrobbleWorker(self.db, client)  # type: ignore[arg-type]

        seen_backoffs: list[float] = []
        for _ in range(7):
            ok = await worker.flush_once()
            self.assertFalse(ok)
            seen_backoffs.append(worker._backoff)

        # 15 -> 30 -> 60 -> 120 -> 240 -> 300 -> 300
        self.assertEqual(seen_backoffs[0], BASE_BACKOFF_SEC)
        self.assertEqual(seen_backoffs[-1], MAX_BACKOFF_SEC)
        self.assertEqual(seen_backoffs[-2], MAX_BACKOFF_SEC)
        self.assertEqual(self.db.get_pending_scrobbles()[0].attempts, 7)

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
        worker = ScrobbleWorker(self.db, client)  # type: ignore[arg-type]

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
        worker = ScrobbleWorker(self.db, client)  # type: ignore[arg-type]

        task = asyncio.create_task(worker.run())
        # Give the startup flush a tick to drain the 1 track from setUp
        await asyncio.sleep(0.02)
        self.assertEqual(len(client.sent), 1)

        # Enqueue a second track and wake the sleeping worker immediately
        self.db.enqueue_scrobble(
            ScrobbleRecord(
                track=Track(artist="Deftones", title="Street Carp", duration_sec=161.0),
                timestamp=1700000900,
                player_name="firefox",
            )
        )
        worker.notify()
        await asyncio.sleep(0.02)
        self.assertEqual(len(client.sent), 2)

        worker.stop()
        await asyncio.wait_for(task, timeout=1.0)
        self.assertTrue(task.done())


if __name__ == "__main__":
    unittest.main()

