import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

        counts = self.db.get_queue_counts()
        self.assertEqual(counts, {"total_sent": 1, "pending": 1})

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

    def test_seen_players_records_deduplicates_and_normalizes(self) -> None:
        self.assertEqual(self.db.get_seen_players(), [])
        self.db.record_seen_player("  Spotify_Player ")
        self.db.record_seen_player("firefox")
        self.db.record_seen_player("SPOTIFY_PLAYER")
        self.db.record_seen_player("   ")
        self.assertEqual(set(self.db.get_seen_players()), {"spotify_player", "firefox"})
        self.assertEqual(len(self.db.get_seen_players()), 2)

    def test_mark_permanently_failed_removes_from_pending_queue(self) -> None:
        rec = ScrobbleRecord(
            track=Track(artist="Deftones", title="Bad Payload", duration_sec=200.0),
            timestamp=1700000500,
            player_name="mpv",
        )
        row_id = self.db.enqueue_scrobble(rec)
        self.assertTrue(self.db.has_pending_scrobbles())

        self.db.mark_permanently_failed([row_id], "Invalid parameters")
        self.assertFalse(self.db.has_pending_scrobbles())
        self.assertEqual(self.db.get_pending_scrobbles(), [])
        stats = self.db.get_stats()
        self.assertEqual(stats["pending"], 0)
        self.assertEqual(stats["total_sent"], 0)

    def test_file_backed_storage_creates_dirs_restricts_permissions_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nested" / "pyscrob.db"
            with Storage(db_path) as db:
                db.set_kv("session_key", "persisted-sk")
                db.enqueue_scrobble(
                    ScrobbleRecord(
                        track=Track(artist="Tool", title="Schism", duration_sec=407.0),
                        timestamp=1700000700,
                        player_name="mpv",
                    )
                )

            self.assertTrue(db_path.exists())
            if sys.platform != "win32":
                mode = stat.S_IMODE(os.stat(db_path).st_mode)
                self.assertEqual(mode, 0o600)

            with Storage(db_path) as reopened:
                self.assertEqual(reopened.get_kv("session_key"), "persisted-sk")
                pending = reopened.get_pending_scrobbles()
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0].track.title, "Schism")

    def test_default_storage_uses_paths_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_data = Path(tmp) / "pyscrob"
            with patch("pyscrob.storage.data_dir", return_value=custom_data):
                with Storage() as db:
                    db.set_kv("k", "v")
            self.assertTrue((custom_data / "pyscrob.db").exists())

    def test_migrates_legacy_database_without_album_artist_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE scrobbles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    artist TEXT NOT NULL,
                    title TEXT NOT NULL,
                    album TEXT NOT NULL DEFAULT '',
                    duration_sec REAL NOT NULL DEFAULT 0.0,
                    timestamp INTEGER NOT NULL,
                    player_name TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    sent_at INTEGER
                );
                CREATE TABLE edit_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    raw_artist TEXT NOT NULL,
                    raw_title TEXT NOT NULL,
                    new_artist TEXT,
                    new_title TEXT,
                    new_album TEXT,
                    created_at INTEGER NOT NULL,
                    UNIQUE (raw_artist, raw_title)
                );
                CREATE TABLE kv_store (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO kv_store (key, value) VALUES ('lastfm_session_key', 'keep-me');
                """
            )
            conn.close()

            with Storage(db_path) as db:
                self.assertEqual(db.get_kv("lastfm_session_key"), "keep-me")
                db.enqueue_scrobble(
                    ScrobbleRecord(
                        track=Track(
                            artist="Crush 40",
                            title="Open Your Heart",
                            album="Sonic Adventure OST",
                            album_artist="SEGA SOUND TEAM",
                            duration_sec=313.0,
                        ),
                        timestamp=1700001000,
                        player_name="spotify_player",
                    )
                )
                db.save_edit_rule(
                    "Crush 40",
                    "Open Your Heart",
                    new_artist="Crush 40",
                    new_album_artist="SEGA SOUND TEAM",
                )
                self.assertEqual(db.get_pending_scrobbles()[0].track.album_artist, "SEGA SOUND TEAM")
                rule = db.find_edit_rule("crush 40", "open your heart")
                self.assertIsNotNone(rule)
                assert rule is not None
                self.assertEqual(rule["album_artist"], "SEGA SOUND TEAM")


if __name__ == "__main__":
    unittest.main()
