from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pyscrob.models import (
    ArtistPlayCount,
    EditRule,
    QueueCounts,
    RecentScrobble,
    ScrobbleRecord,
    ScrobbleStats,
    ScrobbleStatus,
    Track,
)
from pyscrob.paths import data_dir, restrict_permissions


SCHEMA = """
CREATE TABLE IF NOT EXISTS scrobbles (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    artist       TEXT    NOT NULL,
    title        TEXT    NOT NULL,
    album        TEXT    NOT NULL DEFAULT '',
    album_artist TEXT    NOT NULL DEFAULT '',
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
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_artist       TEXT    NOT NULL,
    raw_title        TEXT    NOT NULL,
    new_artist       TEXT,
    new_title        TEXT,
    new_album        TEXT,
    new_album_artist TEXT,
    created_at       INTEGER NOT NULL,
    UNIQUE (raw_artist, raw_title)
);

CREATE TABLE IF NOT EXISTS kv_store (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seen_players (
    player_name  TEXT    PRIMARY KEY,
    last_seen_at INTEGER NOT NULL
);
"""


class Storage:
    """SQLite backend for the offline scrobble queue, local stats, saved edits, and session key."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        is_memory = db_path == ":memory:"
        if is_memory:
            self._conn = sqlite3.connect(":memory:")
        else:
            path = Path(db_path) if db_path is not None else data_dir() / "pyscrob.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not path.exists()
            self._conn = sqlite3.connect(path)
            if is_new:
                # Restrict DB permissions since it holds the Last.fm session key
                restrict_permissions(path)

        self._conn.row_factory = sqlite3.Row
        if not is_memory:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.executescript(SCHEMA)
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        """Idempotently add newer columns when opening an existing pyscrob.db."""
        migrations = (
            ("scrobbles", "album_artist", "TEXT NOT NULL DEFAULT ''"),
            ("edit_rules", "new_album_artist", "TEXT"),
        )
        with self._conn:
            for table, column, definition in migrations:
                existing = {
                    row["name"]
                    for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if column not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Storage:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    # --- Offline Queue & Scrobble History ---

    def enqueue_scrobble(self, record: ScrobbleRecord) -> int:
        """Persist a new scrobble as 'pending' and assign its SQLite row ID."""
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO scrobbles (
                    artist, title, album, album_artist, duration_sec, timestamp, player_name, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.track.artist,
                    record.track.title,
                    record.track.album,
                    record.track.album_artist,
                    record.track.duration_sec,
                    record.timestamp,
                    record.player_name,
                    ScrobbleStatus.PENDING,
                ),
            )
        if cur.lastrowid is None:
            raise RuntimeError("INSERT into scrobbles did not produce a row ID")
        record.id = cur.lastrowid
        return record.id

    def has_pending_scrobbles(self) -> bool:
        """Return True if at least one scrobble is waiting to be sent."""
        row = self._conn.execute(
            "SELECT 1 FROM scrobbles WHERE status = ? LIMIT 1",
            (ScrobbleStatus.PENDING,),
        ).fetchone()
        return row is not None

    def get_pending_scrobbles(self, limit: int = 50) -> list[ScrobbleRecord]:
        """Fetch up to `limit` oldest pending scrobbles (Last.fm batch max is 50)."""
        rows = self._conn.execute(
            """
            SELECT id, artist, title, album, album_artist, duration_sec, timestamp, player_name, attempts
            FROM scrobbles
            WHERE status = ?
            ORDER BY timestamp ASC
            LIMIT ?
            """,
            (ScrobbleStatus.PENDING, limit),
        ).fetchall()

        return [
            ScrobbleRecord(
                id=row["id"],
                track=Track(
                    artist=row["artist"],
                    title=row["title"],
                    album=row["album"],
                    album_artist=row["album_artist"],
                    duration_sec=row["duration_sec"],
                ),
                timestamp=row["timestamp"],
                player_name=row["player_name"],
                attempts=row["attempts"],
            )
            for row in rows
        ]

    def _update_scrobbles_by_ids(
        self,
        set_clause: str,
        params: tuple[Any, ...],
        record_ids: Sequence[int],
    ) -> None:
        if not record_ids:
            return
        placeholders = ",".join(["?"] * len(record_ids))
        with self._conn:
            self._conn.execute(
                f"UPDATE scrobbles SET {set_clause} WHERE id IN ({placeholders})",
                (*params, *record_ids),
            )

    def mark_sent(self, record_ids: Sequence[int]) -> None:
        """Mark scrobbles as successfully submitted to Last.fm."""
        self._update_scrobbles_by_ids(
            "status = ?, sent_at = ?, last_error = ''",
            (ScrobbleStatus.SENT, int(time.time())),
            record_ids,
        )

    def mark_failed(self, record_ids: Sequence[int], error: str) -> None:
        """Record a failed submission attempt while keeping rows 'pending' for retry."""
        self._update_scrobbles_by_ids(
            "attempts = attempts + 1, last_error = ?",
            (error,),
            record_ids,
        )

    def mark_permanently_failed(self, record_ids: Sequence[int], error: str) -> None:
        """Mark scrobbles as permanently failed so unrecoverable payloads stop retrying."""
        self._update_scrobbles_by_ids(
            "status = ?, attempts = attempts + 1, last_error = ?",
            (ScrobbleStatus.FAILED, error),
            record_ids,
        )

    # --- Persisted Manual Edit Rules (`pyscrob edit --save`) ---

    def save_edit_rule(
        self,
        raw_artist: str,
        raw_title: str,
        new_artist: str | None = None,
        new_title: str | None = None,
        new_album: str | None = None,
        new_album_artist: str | None = None,
    ) -> None:
        """Insert or update a saved metadata rewrite rule for a specific raw track."""
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO edit_rules (
                    raw_artist, raw_title, new_artist, new_title, new_album, new_album_artist, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(raw_artist, raw_title) DO UPDATE SET
                    new_artist       = excluded.new_artist,
                    new_title        = excluded.new_title,
                    new_album        = excluded.new_album,
                    new_album_artist = excluded.new_album_artist,
                    created_at       = excluded.created_at
                """,
                (
                    raw_artist.casefold(),
                    raw_title.casefold(),
                    new_artist,
                    new_title,
                    new_album,
                    new_album_artist,
                    int(time.time()),
                ),
            )

    def find_edit_rule(self, raw_artist: str, raw_title: str) -> EditRule | None:
        """Look up a saved manual edit for the given raw artist + title."""
        row = self._conn.execute(
            """
            SELECT new_artist, new_title, new_album, new_album_artist
            FROM edit_rules
            WHERE raw_artist = ? AND raw_title = ?
            """,
            (raw_artist.casefold(), raw_title.casefold()),
        ).fetchone()
        if row is None:
            return None
        return EditRule(
            artist=row["new_artist"],
            title=row["new_title"],
            album=row["new_album"],
            album_artist=row["new_album_artist"],
        )

    # --- Local Stats (`pyscrob stats`) ---

    def get_queue_counts(self) -> QueueCounts:
        """Return lightweight pending and sent scrobble counts."""
        counts = {
            row["status"]: row["cnt"]
            for row in self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM scrobbles GROUP BY status"
            ).fetchall()
        }
        return QueueCounts(
            total_sent=counts.get(ScrobbleStatus.SENT, 0),
            pending=counts.get(ScrobbleStatus.PENDING, 0),
        )

    def get_stats(self, top_limit: int = 5, recent_limit: int = 5) -> ScrobbleStats:
        """Return summary statistics from local scrobble history."""
        counts = self.get_queue_counts()

        top_artists: list[ArtistPlayCount] = [
            ArtistPlayCount(artist=row["artist"], plays=row["plays"])
            for row in self._conn.execute(
                """
                SELECT artist, COUNT(*) AS plays
                FROM scrobbles
                GROUP BY artist
                ORDER BY plays DESC, artist ASC
                LIMIT ?
                """,
                (top_limit,),
            ).fetchall()
        ]

        recent: list[RecentScrobble] = [
            RecentScrobble(
                artist=row["artist"],
                title=row["title"],
                status=row["status"],
                timestamp=row["timestamp"],
            )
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

        return ScrobbleStats(
            total_sent=counts["total_sent"],
            pending=counts["pending"],
            top_artists=top_artists,
            recent=recent,
        )

    # --- Key-Value Store (session key, etc.) ---

    def get_kv(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv_store WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else None

    def set_kv(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO kv_store (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # --- Discovered Media Players ---

    def record_seen_player(self, player_name: str) -> None:
        """Record a recognized media player name so users can whitelist/ignore it via CLI."""
        normalized = player_name.strip().lower()
        if not normalized:
            return
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO seen_players (player_name, last_seen_at)
                VALUES (?, ?)
                ON CONFLICT(player_name) DO UPDATE SET last_seen_at = excluded.last_seen_at
                """,
                (normalized, int(time.time())),
            )

    def get_seen_players(self) -> list[str]:
        """Return recognized media player names ordered by most recently seen."""
        rows = self._conn.execute(
            "SELECT player_name FROM seen_players ORDER BY last_seen_at DESC, player_name ASC"
        ).fetchall()
        return [row["player_name"] for row in rows]
