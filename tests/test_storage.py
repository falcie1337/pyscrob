import unittest

from pyscrob.models import ScrobbleRecord, Track
from pyscrob.storage import Storage


class TestStorage(unittest.TestCase):
    def setUp(self) -> None:
        self.db = Storage(":memory:")

    def tearDown(self) -> None:
        self.db.close()

    def test_queue_retry_and_stats(self) -> None:
        r1 = ScrobbleRecord(
            track=Track(artist="Deftones", title="Digital Bath", album="White Pony", duration_sec=255.0),
            timestamp=1700000100,
            player_name="firefox",
        )
        row_id = self.db.enqueue_scrobble(r1)
        self.assertEqual(row_id, 1)
        self.assertTrue(self.db.has_pending_scrobbles())

        pending = self.db.get_pending_scrobbles()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].track.title, "Digital Bath")

        # Empty sequences are safe no-ops
        self.db.mark_failed([], "ignored")
        self.db.mark_sent([])

        # Simulate offline failure -> stays pending with attempts=1
        self.db.mark_failed([row_id], "network unreachable")
        pending = self.db.get_pending_scrobbles()
        self.assertEqual(pending[0].attempts, 1)

        # Simulate successful flush -> moves to sent
        self.db.mark_sent([row_id])
        self.assertFalse(self.db.has_pending_scrobbles())
        self.assertEqual(self.db.get_pending_scrobbles(), [])

        # Add a second still-pending scrobble to verify grouped status counts
        self.db.enqueue_scrobble(
            ScrobbleRecord(
                track=Track(artist="Tool", title="Lateralus", duration_sec=564.0),
                timestamp=1700000200,
                player_name="mpv",
            )
        )

        stats = self.db.get_stats()
        self.assertEqual(stats["total_sent"], 1)
        self.assertEqual(stats["pending"], 1)
        self.assertEqual(stats["top_artists"][0]["artist"], "Deftones")

    def test_edit_rules_upsert_and_case_insensitive_lookup(self) -> None:
        self.assertIsNone(self.db.find_edit_rule("Unknown", "Track"))

        self.db.save_edit_rule("Deftones", "Change (In the House of Flies) - Remastered", new_title="Change")
        self.db.save_edit_rule("deftones", "Change (In the House of Flies) - Remastered", new_title="Change (In the House of Flies)")

        rule = self.db.find_edit_rule("DEFTONES", "change (in the house of flies) - remastered")
        self.assertIsNotNone(rule)
        assert rule is not None
        self.assertEqual(rule["title"], "Change (In the House of Flies)")

    def test_kv_store(self) -> None:
        self.assertIsNone(self.db.get_kv("session_key"))
        self.db.set_kv("session_key", "abc123")
        self.assertEqual(self.db.get_kv("session_key"), "abc123")


if __name__ == "__main__":
    unittest.main()
