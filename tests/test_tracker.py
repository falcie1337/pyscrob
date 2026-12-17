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


if __name__ == "__main__":
    unittest.main()
