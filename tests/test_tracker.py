import unittest

from pyscrob.models import PlaybackStatus, PlayerSnapshot, Track
from pyscrob.tracker import ScrobbleRules, ScrobbleTracker, scrobble_threshold


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestScrobbleTracker(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.tracker = ScrobbleTracker(clock=self.clock, wall_clock=lambda: 1700000000)
        self.song = Track(artist="Deftones", title="Be Quiet and Drive", duration_sec=300.0)

    def _snap(self, status: PlaybackStatus, track: Track | None = None) -> PlayerSnapshot:
        return PlayerSnapshot(
            player_name="firefox",
            source_id="org.mpris.MediaPlayer2.firefox",
            status=status,
            track=track if track is not None else self.song,
        )

    def test_pause_does_not_count_toward_threshold(self) -> None:
        res = self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING))
        self.assertEqual(res.now_playing, self.song)

        self.clock.advance(100)  # 100s played (threshold is 150s)
        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PAUSED))

        self.clock.advance(500)  # paused for 500s -> must NOT scrobble
        self.assertEqual(self.tracker.check_scrobbles(), [])

        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING))
        self.clock.advance(50)   # now 150s effective playback -> scrobbles!
        scrobbles = self.tracker.check_scrobbles()
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].track.title, "Be Quiet and Drive")

        # Must not double-scrobble on subsequent ticks
        self.clock.advance(60)
        self.assertEqual(self.tracker.check_scrobbles(), [])

    def test_skip_and_live_edit(self) -> None:
        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING))
        self.tracker.edit_current(title="Be Quiet and Drive (Far Away)")
        self.clock.advance(160)
        scrobbles = self.tracker.check_scrobbles()
        self.assertEqual(scrobbles[0].track.title, "Be Quiet and Drive (Far Away)")

        # Next track skipped before threshold
        song2 = Track(artist="Deftones", title="My Own Summer", duration_sec=215.0)
        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING, song2))
        self.tracker.skip_current()
        self.clock.advance(200)
        self.assertEqual(self.tracker.check_scrobbles(), [])

    def test_short_track_under_30s_never_scrobbles(self) -> None:
        interlude = Track(artist="Deftones", title="Intro", duration_sec=25.0)
        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING, interlude))
        self.clock.advance(25)
        self.assertEqual(self.tracker.check_scrobbles(), [])

    def test_long_track_caps_threshold_at_4_minutes(self) -> None:
        # 10-minute track: 50% would be 300s, but Last.fm caps the threshold at 240s
        epic = Track(artist="Deftones", title="Pink Maggit", duration_sec=600.0)
        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING, epic))
        self.clock.advance(239)
        self.assertEqual(self.tracker.check_scrobbles(), [])

        self.clock.advance(1)
        scrobbles = self.tracker.check_scrobbles()
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].track.title, "Pink Maggit")

    def test_track_switch_flushes_outgoing_scrobble_before_tick(self) -> None:
        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING))
        self.clock.advance(160)  # Past 150s threshold, but check_scrobbles() hasn't run yet

        next_song = Track(artist="Deftones", title="RX Queen", duration_sec=267.0)
        res = self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING, next_song))

        self.assertEqual(len(res.scrobbles), 1)
        self.assertEqual(res.scrobbles[0].track.title, "Be Quiet and Drive")
        self.assertEqual(res.now_playing, next_song)

    def test_stop_finalizes_and_clears_active_session(self) -> None:
        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING))
        self.clock.advance(160)

        res = self.tracker.handle_snapshot(
            PlayerSnapshot(
                player_name="firefox",
                source_id="org.mpris.MediaPlayer2.firefox",
                status=PlaybackStatus.STOPPED,
                track=None,
            )
        )
        self.assertEqual(len(res.scrobbles), 1)
        self.assertIsNone(self.tracker.get_active_session())

    def test_duplicate_snapshot_preserves_timer_and_live_edit(self) -> None:
        # Browsers often re-emit Metadata/Playing for the same track mid-song
        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING))
        self.clock.advance(100)
        self.tracker.edit_current(title="Edited Title")

        # Same raw_track arrives again -> must NOT reset elapsed time or wipe the edit
        res = self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING))
        self.assertIsNone(res.now_playing)

        self.clock.advance(50)  # 100 + 50 = 150s
        scrobbles = self.tracker.check_scrobbles()
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].track.title, "Edited Title")

    def test_transform_returning_none_skips_track(self) -> None:
        tracker = ScrobbleTracker(
            transform=lambda t, _player: None if "Ad" in t.title else t,
            clock=self.clock,
            wall_clock=lambda: 1700000000,
        )
        ad = Track(artist="Spotify", title="Spotify Ad", duration_sec=40.0)
        res = tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING, ad))
        self.assertIsNone(res.now_playing)

        self.clock.advance(35)
        self.assertEqual(tracker.check_scrobbles(), [])

    def test_multiple_players_tracks_active_source(self) -> None:
        p1_song = Track(artist="Deftones", title="Feiticeira", duration_sec=190.0)
        p2_song = Track(artist="Tool", title="Lateralus", duration_sec=564.0)

        self.tracker.handle_snapshot(
            PlayerSnapshot("firefox", "src-firefox", PlaybackStatus.PLAYING, p1_song)
        )
        self.clock.advance(50)
        self.tracker.handle_snapshot(
            PlayerSnapshot("firefox", "src-firefox", PlaybackStatus.PAUSED, p1_song)
        )
        self.tracker.handle_snapshot(
            PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, p2_song)
        )

        active = self.tracker.get_active_session()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.player_name, "mpv")
        self.assertEqual(active.track.title, "Lateralus")

    def test_get_active_session_falls_back_to_most_recent_paused_player(self) -> None:
        s1 = Track(artist="Deftones", title="Feiticeira", duration_sec=190.0)
        s2 = Track(artist="Tool", title="Lateralus", duration_sec=564.0)
        s3 = Track(artist="Meshuggah", title="Bleed", duration_sec=442.0)

        self.tracker.handle_snapshot(PlayerSnapshot("firefox", "src-1", PlaybackStatus.PAUSED, s1))
        self.tracker.handle_snapshot(PlayerSnapshot("mpv", "src-2", PlaybackStatus.PAUSED, s2))
        self.tracker.handle_snapshot(PlayerSnapshot("spotify", "src-3", PlaybackStatus.PLAYING, s3))
        self.tracker.handle_snapshot(PlayerSnapshot("spotify", "src-3", PlaybackStatus.STOPPED, None))

        active = self.tracker.get_active_session()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.player_name, "mpv")

    def test_simultaneous_playback_pausing_one_targets_remaining_playing_player(self) -> None:
        s1 = Track(artist="Deftones", title="Feiticeira", duration_sec=190.0)
        s2 = Track(artist="Tool", title="Lateralus", duration_sec=564.0)

        # Firefox starts playing, then MPV starts playing -> MPV is active
        self.tracker.handle_snapshot(PlayerSnapshot("firefox", "src-ff", PlaybackStatus.PLAYING, s1))
        self.tracker.handle_snapshot(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, s2))
        active = self.tracker.get_active_session()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.player_name, "mpv")

        # MPV pauses while Firefox is still playing -> skip must target Firefox
        self.tracker.handle_snapshot(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PAUSED, s2))
        skipped = self.tracker.skip_current()
        self.assertIsNotNone(skipped)
        assert skipped is not None
        self.assertEqual(skipped.player_name, "firefox")
        self.assertTrue(skipped.skipped)

        # Firefox now pauses too -> most recently paused (Firefox) is active, NOT insertion order
        self.tracker.handle_snapshot(PlayerSnapshot("firefox", "src-ff", PlaybackStatus.PAUSED, s1))
        active_paused = self.tracker.get_active_session()
        self.assertIsNotNone(active_paused)
        assert active_paused is not None
        self.assertEqual(active_paused.player_name, "firefox")

    def test_duplicate_snapshot_does_not_steal_active_player_focus(self) -> None:
        s1 = Track(artist="Deftones", title="Feiticeira", duration_sec=190.0)
        s2 = Track(artist="Tool", title="Lateralus", duration_sec=564.0)

        self.tracker.handle_snapshot(PlayerSnapshot("firefox", "src-ff", PlaybackStatus.PLAYING, s1))
        self.tracker.handle_snapshot(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PLAYING, s2))

        # Noisy duplicate PLAYING snapshot from Firefox must not steal focus from MPV
        self.tracker.handle_snapshot(PlayerSnapshot("firefox", "src-ff", PlaybackStatus.PLAYING, s1))
        active = self.tracker.get_active_session()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.player_name, "mpv")

    def test_resuming_and_pausing_earlier_player_updates_paused_recency(self) -> None:
        s1 = Track(artist="Deftones", title="Feiticeira", duration_sec=190.0)
        s2 = Track(artist="Tool", title="Lateralus", duration_sec=564.0)

        self.tracker.handle_snapshot(PlayerSnapshot("firefox", "src-ff", PlaybackStatus.PAUSED, s1))
        self.tracker.handle_snapshot(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.PAUSED, s2))

        # Resume then re-pause Firefox -> Firefox is now the most recently interacted paused session
        self.tracker.handle_snapshot(PlayerSnapshot("firefox", "src-ff", PlaybackStatus.PLAYING, s1))
        self.tracker.handle_snapshot(PlayerSnapshot("firefox", "src-ff", PlaybackStatus.PAUSED, s1))

        active = self.tracker.get_active_session()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.player_name, "firefox")

        # Stopping Firefox falls back to MPV; stopping MPV leaves None
        self.tracker.handle_snapshot(PlayerSnapshot("firefox", "src-ff", PlaybackStatus.STOPPED, None))
        active = self.tracker.get_active_session()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.player_name, "mpv")

        self.tracker.handle_snapshot(PlayerSnapshot("mpv", "src-mpv", PlaybackStatus.STOPPED, None))
        self.assertIsNone(self.tracker.get_active_session())

    def test_edit_current_artist_fills_album_artist_unless_explicitly_set(self) -> None:
        ost = Track(
            artist="Crush 40, SEGA",
            title="Open Your Heart",
            album="Sonic Adventure OST",
            album_artist="SEGA SOUND TEAM",
            duration_sec=313.0,
        )
        self.tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING, ost))

        # Editing artist alone fills album_artist with the new artist
        session = self.tracker.edit_current(artist="Crush 40")
        self.assertIsNotNone(session)
        assert session is not None
        self.assertEqual(session.track.artist, "Crush 40")
        self.assertEqual(session.track.album_artist, "Crush 40")

        # Editing both sets them independently
        session = self.tracker.edit_current(artist="Jun Senoue", album_artist="SEGA SOUND TEAM")
        assert session is not None
        self.assertEqual(session.track.artist, "Jun Senoue")
        self.assertEqual(session.track.album_artist, "SEGA SOUND TEAM")

        # Editing album_artist alone keeps track artist intact
        session = self.tracker.edit_current(album_artist="Various Artists")
        assert session is not None
        self.assertEqual(session.track.artist, "Jun Senoue")
        self.assertEqual(session.track.album_artist, "Various Artists")

    def test_custom_scrobble_rules_control_min_duration_percent_and_cap(self) -> None:
        rules = ScrobbleRules(
            min_track_duration_sec=60.0,
            threshold_percent=75.0,
            max_threshold_sec=180.0,
        )
        self.assertIsNone(scrobble_threshold(59.0, rules))
        self.assertEqual(scrobble_threshold(100.0, rules), 75.0)
        self.assertEqual(scrobble_threshold(400.0, rules), 180.0)

        tracker = ScrobbleTracker(clock=self.clock, wall_clock=lambda: 1700000000, rules=rules)
        short_song = Track(artist="A", title="Short", duration_sec=45.0)
        tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING, short_song))
        self.clock.advance(45.0)
        self.assertEqual(tracker.check_scrobbles(), [])

        medium_song = Track(artist="A", title="Medium", duration_sec=100.0)
        tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING, medium_song))
        self.clock.advance(74.0)
        self.assertEqual(tracker.check_scrobbles(), [])
        self.clock.advance(1.0)
        self.assertEqual(len(tracker.check_scrobbles()), 1)

    def test_repeat_track_resets_session_before_and_after_scrobble(self) -> None:
        song = Track(artist="Crush 40", title="Open Your Heart", duration_sec=200.0)
        wall_time = [1700000000]
        transform_calls = 0

        def counting_transform(track: Track, _player: str) -> Track:
            nonlocal transform_calls
            transform_calls += 1
            return Track(
                artist=track.artist,
                title=f"{track.title} (clean)",
                album=track.album,
                album_artist=track.album_artist,
                duration_sec=track.duration_sec,
                source_track_id=track.source_track_id,
            )

        tracker = ScrobbleTracker(
            transform=counting_transform,
            clock=self.clock,
            wall_clock=lambda: wall_time[0],
        )

        # Initial start
        start = tracker.handle_snapshot(self._snap(PlaybackStatus.PLAYING, song))
        self.assertIsNotNone(start.now_playing)
        assert start.now_playing is not None
        self.assertEqual(start.now_playing.title, "Open Your Heart (clean)")
        self.assertEqual(transform_calls, 1)

        # Restart after 20s (before 100s threshold):
        # discards previous session without scrobbling, starts fresh session, reapplies transform,
        # updates started_at, and emits a new Now Playing
        self.clock.advance(20.0)
        wall_time[0] = 1700000020
        early = tracker.handle_snapshot(
            PlayerSnapshot(
                player_name="firefox",
                source_id="org.mpris.MediaPlayer2.firefox",
                status=PlaybackStatus.PLAYING,
                track=song,
                position_sec=0.0,
                restarted=True,
            )
        )
        self.assertEqual(early.scrobbles, [])
        self.assertIsNotNone(early.now_playing)
        assert early.now_playing is not None
        self.assertEqual(early.now_playing.title, "Open Your Heart (clean)")
        self.assertEqual(transform_calls, 2)

        # Elapsed timer was reset to 0: advancing 80s (20+80=100) must NOT scrobble yet
        self.clock.advance(80.0)
        self.assertEqual(tracker.check_scrobbles(), [])

        # Advancing remaining 20s reaches full 100s threshold on the new session -> play #1 scrobbles
        self.clock.advance(20.0)
        first = tracker.check_scrobbles()
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].timestamp, 1700000020)
        self.assertEqual(first[0].track.title, "Open Your Heart (clean)")

        # Song finishes and loops back to start -> starts fresh play #2 with new Now Playing
        self.clock.advance(100.0)
        wall_time[0] = 1700000220
        loop = tracker.handle_snapshot(
            PlayerSnapshot(
                player_name="firefox",
                source_id="org.mpris.MediaPlayer2.firefox",
                status=PlaybackStatus.PLAYING,
                track=song,
                position_sec=1.0,
                restarted=True,
            )
        )
        self.assertIsNotNone(loop.now_playing)
        self.assertEqual(loop.scrobbles, [])
        self.assertEqual(transform_calls, 3)

        # Play #2 crosses threshold -> scrobbles a second time cleanly with updated timestamp
        self.clock.advance(99.0)
        self.assertEqual(tracker.check_scrobbles(), [])
        self.clock.advance(1.0)
        second = tracker.check_scrobbles()
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0].timestamp, 1700000220)

        # Looping right after crossing threshold (before check_scrobbles runs) flushes play #3 & starts #4
        self.clock.advance(100.0)
        wall_time[0] = 1700000420
        tracker.handle_snapshot(
            PlayerSnapshot(
                "firefox", "org.mpris.MediaPlayer2.firefox", PlaybackStatus.PLAYING, song, 0.5, True
            )
        )
        self.clock.advance(105.0)  # play #3 crossed threshold, check_scrobbles hasn't run yet
        wall_time[0] = 1700000525
        flush_and_loop = tracker.handle_snapshot(
            PlayerSnapshot(
                "firefox", "org.mpris.MediaPlayer2.firefox", PlaybackStatus.PLAYING, song, 0.5, True
            )
        )
        self.assertEqual(len(flush_and_loop.scrobbles), 1)
        self.assertEqual(flush_and_loop.scrobbles[0].timestamp, 1700000420)
        self.assertIsNotNone(flush_and_loop.now_playing)
        active = tracker.get_active_session()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.started_at, 1700000525)
        self.assertEqual(active.elapsed_sec, 0.0)


if __name__ == "__main__":
    unittest.main()

