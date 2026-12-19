import asyncio
import importlib.util
import unittest
from unittest.mock import MagicMock, patch

from pyscrob.backends import create_backend
from pyscrob.models import PlaybackStatus, PlayerSnapshot, Track

if importlib.util.find_spec("dbus_fast") is None:
    raise unittest.SkipTest("dbus-fast is not installed; skipping Linux MPRIS tests")

from dbus_fast import Variant  # noqa: E402

from pyscrob.backends.mpris import (  # noqa: E402
    MprisBackend,
    extract_player_name,
    parse_metadata,
    parse_mpris_status,
)


class TestMprisFactoryIntegration(unittest.TestCase):
    def test_linux_returns_mpris_backend_with_normalized_filters(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        with patch("pyscrob.backends.sys.platform", "linux"):
            backend = create_backend(
                queue,
                allowed_players={"Spotify", "MPV"},
                ignored_players={"VLC"},
            )

        self.assertIsInstance(backend, MprisBackend)
        assert isinstance(backend, MprisBackend)
        self.assertEqual(backend.allowed_players, {"spotify", "mpv"})
        self.assertEqual(backend.ignored_players, {"vlc"})


class TestMprisParsing(unittest.TestCase):
    def test_parse_mpris_status(self) -> None:
        self.assertEqual(parse_mpris_status("Playing"), PlaybackStatus.PLAYING)
        self.assertEqual(parse_mpris_status("Paused"), PlaybackStatus.PAUSED)
        self.assertEqual(parse_mpris_status("Stopped"), PlaybackStatus.STOPPED)
        self.assertEqual(parse_mpris_status("Unknown"), PlaybackStatus.STOPPED)
        self.assertEqual(parse_mpris_status(None), PlaybackStatus.STOPPED)

    def test_extract_player_name(self) -> None:
        self.assertEqual(
            extract_player_name("org.mpris.MediaPlayer2.firefox.instance_1_23"),
            "firefox",
        )
        self.assertEqual(
            extract_player_name("org.mpris.MediaPlayer2.Spotify"),
            "spotify",
        )

    def test_parse_metadata_unwraps_variants_and_formats_artists(self) -> None:
        raw = {
            "xesam:artist": Variant("as", [" Deftones ", "", "Chino Moreno"]),
            "xesam:title": Variant("s", " Digital Bath "),
            "xesam:album": Variant("s", " White Pony "),
            "mpris:length": Variant("x", 255_000_000),
            "mpris:trackid": Variant("o", "/track/1"),
        }
        track = parse_metadata(raw)
        self.assertEqual(
            track,
            Track(
                artist="Deftones, Chino Moreno",
                title="Digital Bath",
                album="White Pony",
                duration_sec=255.0,
                source_track_id="/track/1",
            ),
        )

    def test_parse_metadata_rejects_incomplete_and_sanitizes_duration(self) -> None:
        self.assertIsNone(parse_metadata(None))
        self.assertIsNone(parse_metadata({"xesam:artist": ["Deftones"], "xesam:title": "   "}))

        # Negative and boolean lengths must become 0.0
        neg = parse_metadata({"xesam:artist": "Tool", "xesam:title": "Schism", "mpris:length": -50})
        self.assertIsNotNone(neg)
        assert neg is not None
        self.assertEqual(neg.duration_sec, 0.0)

        bool_len = parse_metadata(
            {"xesam:artist": "Tool", "xesam:title": "Schism", "mpris:length": True}
        )
        self.assertIsNotNone(bool_len)
        assert bool_len is not None
        self.assertEqual(bool_len.duration_sec, 0.0)


class TestMprisBackendState(unittest.IsolatedAsyncioTestCase):
    async def test_player_filtering_allowed_and_ignored(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        allowed_backend = MprisBackend(
            queue, allowed_players={"Spotify"}, ignored_players={"Spotify"}
        )
        self.assertTrue(allowed_backend._is_player_allowed("spotify"))
        self.assertFalse(allowed_backend._is_player_allowed("firefox"))

        empty_whitelist = MprisBackend(queue, allowed_players=set())
        self.assertFalse(empty_whitelist._is_player_allowed("spotify"))
        self.assertFalse(empty_whitelist._is_player_allowed("mpv"))

        ignored_backend = MprisBackend(queue, ignored_players={"Chromium"})
        self.assertFalse(ignored_backend._is_player_allowed("chromium"))
        self.assertTrue(ignored_backend._is_player_allowed("mpv"))

    async def test_properties_changed_emits_only_real_updates(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.mpv"
        track = Track(artist="Deftones", title="Minerva", duration_sec=257.0)
        backend._snapshots[bus_name] = PlayerSnapshot(
            player_name="mpv",
            source_id=bus_name,
            status=PlaybackStatus.PLAYING,
            track=track,
        )

        # Unrelated property is ignored
        backend._handle_properties_changed(bus_name, {"Volume": Variant("d", 0.5)})
        self.assertTrue(queue.empty())

        # Same status is deduplicated
        backend._handle_properties_changed(bus_name, {"PlaybackStatus": Variant("s", "Playing")})
        self.assertTrue(queue.empty())

        # Actual status change emits snapshot
        backend._handle_properties_changed(bus_name, {"PlaybackStatus": Variant("s", "Paused")})
        snap = queue.get_nowait()
        self.assertEqual(snap.status, PlaybackStatus.PAUSED)
        self.assertEqual(snap.track, track)

    async def test_detach_and_stop_clean_up_state_and_tasks(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.mpv"

        props_iface = MagicMock()
        callback = MagicMock()
        backend._callbacks[bus_name] = (props_iface, callback)
        backend._snapshots[bus_name] = PlayerSnapshot(
            player_name="mpv",
            source_id=bus_name,
            status=PlaybackStatus.PLAYING,
            track=Track(artist="Tool", title="Lateralus", duration_sec=564.0),
        )

        backend._detach_player(bus_name)
        props_iface.off_properties_changed.assert_called_once_with(callback)
        stopped_snap = queue.get_nowait()
        self.assertEqual(stopped_snap.status, PlaybackStatus.STOPPED)
        self.assertIsNone(stopped_snap.track)

        # Verify stop() awaits cancelled tasks, clears callbacks/snapshots, and disconnects bus
        pending_task = asyncio.create_task(asyncio.sleep(10))
        backend._tasks.add(pending_task)
        props_iface_2 = MagicMock()
        cb_2 = MagicMock()
        backend._callbacks["org.mpris.MediaPlayer2.vlc"] = (props_iface_2, cb_2)
        backend._snapshots["org.mpris.MediaPlayer2.vlc"] = stopped_snap
        fake_bus = MagicMock()
        backend._bus = fake_bus

        await backend.stop()

        self.assertTrue(pending_task.cancelled())
        self.assertEqual(backend._tasks, set())
        self.assertEqual(backend._callbacks, {})
        self.assertEqual(backend._snapshots, {})
        props_iface_2.off_properties_changed.assert_called_once_with(cb_2)
        fake_bus.disconnect.assert_called_once()
        self.assertIsNone(backend._bus)

    async def test_name_owner_swap_detaches_and_reattaches(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.spotify"
        attached: list[str] = []

        async def fake_attach(name: str) -> None:
            attached.append(name)

        backend._snapshots[bus_name] = PlayerSnapshot(
            player_name="spotify",
            source_id=bus_name,
            status=PlaybackStatus.PLAYING,
        )

        with patch.object(backend, "_attach_player", side_effect=fake_attach):
            backend._on_name_owner_changed(bus_name, ":1.10", ":1.20")
            await asyncio.gather(*list(backend._tasks))

        # Old owner was detached (emitted STOPPED) and new owner was attached
        detached = queue.get_nowait()
        self.assertEqual(detached.status, PlaybackStatus.STOPPED)
        self.assertEqual(attached, [bus_name])

    async def test_async_context_manager_calls_start_and_stop(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        events: list[str] = []

        async def fake_start() -> None:
            events.append("start")

        async def fake_stop() -> None:
            events.append("stop")

        with (
            patch.object(backend, "start", side_effect=fake_start),
            patch.object(backend, "stop", side_effect=fake_stop),
        ):
            async with backend as entered:
                self.assertIs(entered, backend)

        self.assertEqual(events, ["start", "stop"])


if __name__ == "__main__":
    unittest.main()
