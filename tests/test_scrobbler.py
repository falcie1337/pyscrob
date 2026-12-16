import unittest
from collections.abc import Sequence

from pyscrob.models import ScrobbleRecord, Track
from pyscrob.scrobbler import BASE_BACKOFF_SEC, ScrobbleWorker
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


if __name__ == "__main__":
    unittest.main()
