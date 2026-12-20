import unittest

from pyscrob.models import PlaybackStatus, PlayerSnapshot, Track
from pyscrob.tracker import ScrobbleTracker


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
            transform=lambda t: None if "Ad" in t.title else t,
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


if __name__ == "__main__":
    unittest.main()

