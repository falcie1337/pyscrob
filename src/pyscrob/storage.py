from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pyscrob.models import ScrobbleRecord, Track


def default_db_path() -> Path:
    """Return $XDG_DATA_HOME/pyscrob/pyscrob.db (default: ~/.local/share/pyscrob/pyscrob.db)."""
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
    return base / "pyscrob" / "pyscrob.db"


SCHEMA = """
CREATE TABLE IF NOT EXISTS scrobbles (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    artist       TEXT    NOT NULL,
    title        TEXT    NOT NULL,
    album        TEXT    NOT NULL DEFAULT '',
    duration_sec REAL    NOT NULL DEFAULT 0.0,
    timestamp    INTEGER NOT NULL,
    player_name  TEXT    NOT NULL DEFAULT '',
    status       TEXT    NOT NULL DEFAULT 'pending',
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT    NOT NULL DEFAULT '',
    sent_at      INTEGER
);

CREATE INDEX IF NOT EXISTS idx_scrobbles_status_ts
    ON scrobbles (status, timestamp);

CREATE TABLE IF NOT EXISTS edit_rules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_artist   TEXT    NOT NULL,
    raw_title    TEXT    NOT NULL,
    new_artist   TEXT,
    new_title    TEXT,
    new_album    TEXT,
    created_at   INTEGER NOT NULL,
    UNIQUE (raw_artist, raw_title)
);

CREATE TABLE IF NOT EXISTS kv_store (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Storage:
    """SQLite backend for the offline scrobble queue, local stats, saved edits, and session key."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        if db_path == ":memory:":
            self._conn = sqlite3.connect(":memory:")
        else:
            path = Path(db_path) if db_path is not None else default_db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not path.exists()
            self._conn = sqlite3.connect(path)
            if is_new:
                # Restrict DB permissions since it holds the Last.fm session key
                os.chmod(path, 0o600)

        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Storage:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    # --- Offline Queue & Scrobble History ---

    def enqueue_scrobble(self, record: ScrobbleRecord) -> int:
        """Persist a new scrobble as 'pending' and assign its SQLite row ID."""
        cur = self._conn.execute(
            """
            INSERT INTO scrobbles (artist, title, album, duration_sec, timestamp, player_name, status)
            VALUES (?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                record.track.artist,
                record.track.title,
                record.track.album,
                record.track.duration_sec,
                record.timestamp,
                record.player_name,
            ),
        )
        self._conn.commit()
        assert cur.lastrowid is not None
        record.id = cur.lastrowid
        return record.id

    def get_pending_scrobbles(self, limit: int = 50) -> list[ScrobbleRecord]:
        """Fetch up to `limit` oldest pending scrobbles (Last.fm batch max is 50)."""
        rows = self._conn.execute(
            """
            SELECT id, artist, title, album, duration_sec, timestamp, player_name, attempts
            FROM scrobbles
            WHERE status = 'pending'
            ORDER BY timestamp ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        return [
            ScrobbleRecord(
                id=row["id"],
                track=Track(
                    artist=row["artist"],
                    title=row["title"],
                    album=row["album"],
                    duration_sec=row["duration_sec"],
                ),
                timestamp=row["timestamp"],
                player_name=row["player_name"],
                attempts=row["attempts"],
            )
            for row in rows
        ]

    def mark_sent(self, record_ids: Sequence[int]) -> None:
        """Mark scrobbles as successfully submitted to Last.fm."""
        if not record_ids:
            return
        now = int(time.time())
        placeholders = ",".join("?" for _ in record_ids)
        self._conn.execute(
            f"UPDATE scrobbles SET status = 'sent', sent_at = ?, last_error = '' WHERE id IN ({placeholders})",
            (now, *record_ids),
        )
        self._conn.commit()

    def mark_failed(self, record_ids: Sequence[int], error: str) -> None:
        """Record a failed submission attempt while keeping rows 'pending' for retry."""
        if not record_ids:
            return
        placeholders = ",".join("?" for _ in record_ids)
        self._conn.execute(
            f"UPDATE scrobbles SET attempts = attempts + 1, last_error = ? WHERE id IN ({placeholders})",
            (error, *record_ids),
        )
        self._conn.commit()

    # --- Persisted Manual Edit Rules (`pyscrob edit --save`) ---

    def save_edit_rule(
        self,
        raw_artist: str,
        raw_title: str,
        new_artist: str | None = None,
        new_title: str | None = None,
        new_album: str | None = None,
    ) -> None:
        """Insert or update a saved metadata rewrite rule for a specific raw track."""
        self._conn.execute(
            """
            INSERT INTO edit_rules (raw_artist, raw_title, new_artist, new_title, new_album, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(raw_artist, raw_title) DO UPDATE SET
                new_artist = excluded.new_artist,
                new_title  = excluded.new_title,
                new_album  = excluded.new_album,
                created_at = excluded.created_at
            """,
            (
                raw_artist.casefold(),
                raw_title.casefold(),
                new_artist,
                new_title,
                new_album,
                int(time.time()),
            ),
        )
        self._conn.commit()

    def find_edit_rule(self, raw_artist: str, raw_title: str) -> dict[str, str | None] | None:
        """Look up a saved manual edit for the given raw MPRIS artist + title."""
        row = self._conn.execute(
            """
            SELECT new_artist, new_title, new_album
            FROM edit_rules
            WHERE raw_artist = ? AND raw_title = ?
            """,
            (raw_artist.casefold(), raw_title.casefold()),
        ).fetchone()
        if row is None:
            return None
        return {
            "artist": row["new_artist"],
            "title": row["new_title"],
            "album": row["new_album"],
        }

    # --- Local Stats (`pyscrob stats`) ---

    def get_stats(self, top_limit: int = 5, recent_limit: int = 5) -> dict[str, Any]:
        """Return summary statistics from local scrobble history."""
        total_sent = self._conn.execute(
            "SELECT COUNT(*) FROM scrobbles WHERE status = 'sent'"
        ).fetchone()[0]
        pending_count = self._conn.execute(
            "SELECT COUNT(*) FROM scrobbles WHERE status = 'pending'"
        ).fetchone()[0]

        top_artists = [
            {"artist": row["artist"], "plays": row["plays"]}
            for row in self._conn.execute(
                """
                SELECT artist, COUNT(*) AS plays
                FROM scrobbles
                GROUP BY artist
                ORDER BY plays DESC
                LIMIT ?
                """,
                (top_limit,),
            ).fetchall()
        ]

        recent = [
            {
                "artist": row["artist"],
                "title": row["title"],
                "status": row["status"],
                "timestamp": row["timestamp"],
            }
            for row in self._conn.execute(
                """
                SELECT artist, title, status, timestamp
                FROM scrobbles
                ORDER BY timestamp DESC
                LIMIT ?
                """,
                (recent_limit,),
            ).fetchall()
        ]

        return {
            "total_sent": total_sent,
            "pending": pending_count,
            "top_artists": top_artists,
            "recent": recent,
        }

    # --- Key-Value Store (session key, etc.) ---

    def get_kv(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv_store WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else None

    def set_kv(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO kv_store (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self._conn.commit()
