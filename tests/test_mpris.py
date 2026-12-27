import asyncio
import importlib.util
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from pyscrob.backends import create_backend
from pyscrob.models import PlaybackStatus, PlayerSnapshot, Track

if importlib.util.find_spec("dbus_fast") is None:
    raise unittest.SkipTest("dbus-fast is not installed; skipping Linux MPRIS tests")

from dbus_fast import DBusError, Variant  # noqa: E402

from pyscrob.backends.mpris import (  # noqa: E402
    PLAYER_IFACE,
    MprisBackend,
    extract_player_name,
    is_track_restart,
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
            "xesam:albumArtist": Variant("as", [" Deftones "]),
            "xesam:url": Variant("s", " https://www.youtube.com/watch?v=abc "),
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
                album_artist="Deftones",
                duration_sec=255.0,
                source_track_id="/track/1",
                artists=("Deftones", "Chino Moreno"),
                album_artists=("Deftones",),
                url="https://www.youtube.com/watch?v=abc",
            ),
        )

        # Single-element MPRIS lists preserve commas inside artist names
        for name in ("Tyler, The Creator", "Black Country, New Road"):
            with self.subTest(artist=name):
                single = parse_metadata({"xesam:artist": Variant("as", [name]), "xesam:title": "Song"})
                self.assertIsNotNone(single)
                assert single is not None
                self.assertEqual(single.artist, name)
                self.assertEqual(single.artists, (name,))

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

    def test_is_track_restart_hybrid_heuristic(self) -> None:
        # Criterion 1: proportional backward jump > 75% of track duration (even outside 3s window)
        self.assertTrue(is_track_restart(398.0, 4.5, 400.0))
        self.assertTrue(is_track_restart(190.0, 20.0, 200.0))

        # Criterion 2: return to <= 3s start window after playing past start
        self.assertTrue(is_track_restart(20.0, 0.0, 200.0))
        self.assertTrue(is_track_restart(28.0, 1.0, 30.0))
        self.assertTrue(is_track_restart(10.0, 1.0, 30.0))
        self.assertTrue(is_track_restart(20.0, 0.0, 0.0))  # unknown duration fallback

        # Non-restarts: forward progress, micro-jitter at start, mid-song rewinds, negative pos
        self.assertFalse(is_track_restart(10.0, 12.0, 200.0))
        self.assertFalse(is_track_restart(2.0, 0.0, 200.0))
        self.assertFalse(is_track_restart(5.0, 0.0, 200.0))
        self.assertFalse(is_track_restart(230.0, 210.0, 313.0))
        self.assertFalse(is_track_restart(150.0, 40.0, 200.0))
        self.assertFalse(is_track_restart(50.0, -1.0, 200.0))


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
            position_sec=123.0,
        )
        backend._last_positions[bus_name] = 123.0
        backend._bump_version(bus_name)

        backend._detach_player(bus_name)
        props_iface.off_properties_changed.assert_called_once_with(callback)
        stopped_snap = queue.get_nowait()
        self.assertEqual(stopped_snap.status, PlaybackStatus.STOPPED)
        self.assertIsNone(stopped_snap.track)
        self.assertEqual(stopped_snap.position_sec, 0.0)
        self.assertFalse(stopped_snap.restarted)
        self.assertNotIn(bus_name, backend._versions)
        self.assertNotIn(bus_name, backend._last_positions)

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

    async def test_refresh_player_catches_missed_track_switch_and_ignores_position_only_ticks(
        self,
    ) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.spotify"
        song1 = Track(
            artist="Crush 40",
            title="Open Your Heart",
            duration_sec=313.0,
            artists=("Crush 40",),
        )
        backend._snapshots[bus_name] = PlayerSnapshot(
            player_name="spotify",
            source_id=bus_name,
            status=PlaybackStatus.PLAYING,
            track=song1,
            position_sec=10.0,
        )

        props_iface = MagicMock()
        # First poll: Position moved to 120s, but status & track are unchanged -> no snapshot
        props_iface.call_get_all = AsyncMock(
            return_value={
                "PlaybackStatus": Variant("s", "Playing"),
                "Metadata": Variant(
                    "a{sv}",
                    {
                        "xesam:artist": Variant("as", ["Crush 40"]),
                        "xesam:title": Variant("s", "Open Your Heart"),
                        "mpris:length": Variant("x", 313_000_000),
                    },
                ),
                "Position": Variant("x", 120_000_000),
            }
        )
        backend._callbacks[bus_name] = (props_iface, MagicMock())

        await backend._refresh_player(bus_name)
        self.assertTrue(queue.empty())

        # Second poll: track switched silently without PropertiesChanged -> emits new snapshot
        props_iface.call_get_all = AsyncMock(
            return_value={
                "PlaybackStatus": Variant("s", "Playing"),
                "Metadata": Variant(
                    "a{sv}",
                    {
                        "xesam:artist": Variant("as", ["SEGA SOUND TEAM"]),
                        "xesam:title": Variant("s", "CRISIS CITY : ACT2"),
                        "mpris:length": Variant("x", 210_000_000),
                    },
                ),
                "Position": Variant("x", 2_000_000),
            }
        )
        await backend._refresh_player(bus_name)
        snap = queue.get_nowait()
        self.assertEqual(snap.status, PlaybackStatus.PLAYING)
        self.assertIsNotNone(snap.track)
        assert snap.track is not None
        self.assertEqual(snap.track.title, "CRISIS CITY : ACT2")

        # DBusError during refresh is swallowed cleanly
        props_iface.call_get_all = AsyncMock(
            side_effect=DBusError("org.freedesktop.DBus.Error.NoReply", "timed out")
        )
        await backend._refresh_player(bus_name)
        self.assertTrue(queue.empty())

    async def test_invalidated_metadata_property_triggers_refresh(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.firefox"
        backend._snapshots[bus_name] = PlayerSnapshot(
            player_name="firefox",
            source_id=bus_name,
            status=PlaybackStatus.PLAYING,
            track=Track(artist="Old", title="Track", duration_sec=180.0),
        )

        props_iface = MagicMock()
        props_iface.call_get_all = AsyncMock(
            return_value={
                "PlaybackStatus": Variant("s", "Stopped"),
                "Metadata": Variant("a{sv}", {}),
            }
        )
        backend._subscribe_player(bus_name, props_iface)
        _, callback = backend._callbacks[bus_name]

        # Simulate D-Bus PropertiesChanged with empty `changed` and `invalidated=["Metadata"]`
        callback(PLAYER_IFACE, {}, ["Metadata"])
        await asyncio.gather(*list(backend._tasks))

        snap = queue.get_nowait()
        self.assertEqual(snap.status, PlaybackStatus.STOPPED)
        self.assertIsNone(snap.track)

    async def test_stale_refresh_reply_does_not_overwrite_newer_signal(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.spotify_player"
        old_track = Track(artist="Jun Senoue", title="Won't Stop, Just Go!", duration_sec=200.0)
        backend._snapshots[bus_name] = PlayerSnapshot(
            player_name="spotify_player",
            source_id=bus_name,
            status=PlaybackStatus.PLAYING,
            track=old_track,
        )

        get_all_started = asyncio.Event()
        release_get_all = asyncio.Event()

        async def slow_stale_get_all(_iface: str) -> dict[str, Variant]:
            get_all_started.set()
            await release_get_all.wait()
            return {
                "PlaybackStatus": Variant("s", "Playing"),
                "Metadata": Variant(
                    "a{sv}",
                    {
                        "xesam:artist": Variant("as", ["Jun Senoue"]),
                        "xesam:title": Variant("s", "Won't Stop, Just Go!"),
                        "mpris:length": Variant("x", 200_000_000),
                    },
                ),
            }

        props_iface = MagicMock()
        props_iface.call_get_all = slow_stale_get_all
        backend._callbacks[bus_name] = (props_iface, MagicMock())

        # Start in-flight refresh that will return the stale old track
        refresh_task = asyncio.create_task(backend._refresh_player(bus_name))
        await asyncio.wait_for(get_all_started.wait(), timeout=1.0)

        # Meanwhile, a fresher signal arrives with the new track
        backend._handle_properties_changed(
            bus_name,
            {
                "Metadata": Variant(
                    "a{sv}",
                    {
                        "xesam:artist": Variant("as", ["SEGA SOUND TEAM"]),
                        "xesam:title": Variant("s", "Theme of E-102"),
                        "mpris:length": Variant("x", 240_000_000),
                    },
                )
            },
        )
        first_snap = queue.get_nowait()
        self.assertIsNotNone(first_snap.track)
        assert first_snap.track is not None
        self.assertEqual(first_snap.track.title, "Theme of E-102")

        # Now let the stale GetAll reply arrive -> must be discarded!
        release_get_all.set()
        await asyncio.wait_for(refresh_task, timeout=1.0)
        self.assertTrue(queue.empty())
        current = backend._snapshots[bus_name]
        self.assertIsNotNone(current.track)
        assert current.track is not None
        self.assertEqual(current.track.title, "Theme of E-102")

    async def test_overlapping_refreshes_discard_older_out_of_order_reply(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.spotify_player"
        backend._snapshots[bus_name] = PlayerSnapshot(
            player_name="spotify_player",
            source_id=bus_name,
            status=PlaybackStatus.PLAYING,
            track=Track(artist="Initial", title="Song 0", duration_sec=200.0),
        )

        first_started = asyncio.Event()
        release_first = asyncio.Event()
        call_count = 0

        async def out_of_order_get_all(_iface: str) -> dict[str, Variant]:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                first_started.set()
                await release_first.wait()
                title = "Stale Song 1"
            else:
                title = "Fresh Song 2"
            return {
                "PlaybackStatus": Variant("s", "Playing"),
                "Metadata": Variant(
                    "a{sv}",
                    {
                        "xesam:artist": Variant("as", ["Artist"]),
                        "xesam:title": Variant("s", title),
                        "mpris:length": Variant("x", 200_000_000),
                    },
                ),
            }

        props_iface = MagicMock()
        props_iface.call_get_all = out_of_order_get_all
        backend._callbacks[bus_name] = (props_iface, MagicMock())

        # Start Refresh #1 (slow, stale), then start Refresh #2 (fast, fresh)
        refresh1 = asyncio.create_task(backend._refresh_player(bus_name))
        await asyncio.wait_for(first_started.wait(), timeout=1.0)

        await backend._refresh_player(bus_name)
        snap = queue.get_nowait()
        self.assertIsNotNone(snap.track)
        assert snap.track is not None
        self.assertEqual(snap.track.title, "Fresh Song 2")

        # Release Refresh #1 -> older reply must be discarded and must not revert to Stale Song 1
        release_first.set()
        await asyncio.wait_for(refresh1, timeout=1.0)
        self.assertTrue(queue.empty())
        current = backend._snapshots[bus_name]
        self.assertIsNotNone(current.track)
        assert current.track is not None
        self.assertEqual(current.track.title, "Fresh Song 2")

    async def test_concurrent_attach_deduplicates_and_mid_attach_detach_aborts(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.mpv"

        introspect_started = asyncio.Event()
        release_introspect = asyncio.Event()
        introspect_calls = 0

        props_iface = MagicMock()
        props_iface.call_get_all = AsyncMock(
            return_value={
                "PlaybackStatus": Variant("s", "Playing"),
                "Metadata": Variant(
                    "a{sv}",
                    {
                        "xesam:artist": Variant("as", ["Tool"]),
                        "xesam:title": Variant("s", "Schism"),
                        "mpris:length": Variant("x", 400_000_000),
                    },
                ),
            }
        )
        fake_proxy = MagicMock()
        fake_proxy.get_interface.return_value = props_iface

        async def slow_introspect(_bus: str, _path: str) -> object:
            nonlocal introspect_calls
            introspect_calls += 1
            introspect_started.set()
            await release_introspect.wait()
            return object()

        fake_bus = MagicMock()
        fake_bus.introspect = slow_introspect
        fake_bus.get_proxy_object.return_value = fake_proxy
        backend._bus = fake_bus

        # 1. Two concurrent attaches for the same player only invoke introspect/subscribe once
        t1 = asyncio.create_task(backend._attach_player(bus_name))
        await asyncio.wait_for(introspect_started.wait(), timeout=1.0)
        t2 = asyncio.create_task(backend._attach_player(bus_name))
        await asyncio.wait_for(t2, timeout=1.0)
        release_introspect.set()
        await asyncio.wait_for(t1, timeout=1.0)

        self.assertEqual(introspect_calls, 1)
        props_iface.on_properties_changed.assert_called_once()
        self.assertEqual(queue.qsize(), 1)
        queue.get_nowait()

        # 2. Player disappearing mid-attach aborts without registering zombie state/callbacks
        backend._detach_player(bus_name)
        queue.get_nowait()  # consume STOPPED snapshot from detach
        props_iface.on_properties_changed.reset_mock()
        introspect_started.clear()
        release_introspect.clear()

        t3 = asyncio.create_task(backend._attach_player(bus_name))
        await asyncio.wait_for(introspect_started.wait(), timeout=1.0)
        backend._detach_player(bus_name)
        release_introspect.set()
        await asyncio.wait_for(t3, timeout=1.0)

        self.assertNotIn(bus_name, backend._callbacks)
        self.assertNotIn(bus_name, backend._snapshots)
        self.assertNotIn(bus_name, backend._attaching)
        props_iface.on_properties_changed.assert_not_called()
        self.assertTrue(queue.empty())

    async def test_on_player_seen_fires_even_when_player_is_not_whitelisted(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        seen: list[str] = []
        backend = MprisBackend(queue, allowed_players=set(), on_player_seen=seen.append)
        backend._bus = MagicMock()

        await backend._attach_player("org.mpris.MediaPlayer2.firefox.instance_1_18")
        await backend._attach_player("org.mpris.MediaPlayer2.spotify_player")

        self.assertEqual(seen, ["firefox", "spotify_player"])
        self.assertEqual(backend._callbacks, {})
        self.assertTrue(queue.empty())

    async def test_position_wrap_around_and_seeked_emit_restarted_without_false_triggers(
        self,
    ) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.soloist"
        song = Track(
            artist="Crush 40",
            title="Open Your Heart",
            duration_sec=313.0,
            artists=("Crush 40",),
        )
        backend._snapshots[bus_name] = PlayerSnapshot(
            player_name="soloist",
            source_id=bus_name,
            status=PlaybackStatus.PLAYING,
            track=song,
            position_sec=0.0,
        )
        backend._last_positions[bus_name] = 0.0

        def make_props(pos_sec: float) -> dict[str, Variant]:
            return {
                "PlaybackStatus": Variant("s", "Playing"),
                "Metadata": Variant(
                    "a{sv}",
                    {
                        "xesam:artist": Variant("as", ["Crush 40"]),
                        "xesam:title": Variant("s", "Open Your Heart"),
                        "mpris:length": Variant("x", 313_000_000),
                    },
                ),
                "Position": Variant("x", int(pos_sec * 1_000_000)),
            }

        props_iface = MagicMock()
        player_iface = MagicMock()
        backend._subscribe_player(bus_name, props_iface, player_iface)

        # Forward progress ticks emit nothing
        for pos in (10.0, 120.0, 230.0):
            props_iface.call_get_all = AsyncMock(return_value=make_props(pos))
            await backend._refresh_player(bus_name)
        self.assertTrue(queue.empty())

        # Mid-song rewind (230s -> 210s) is outside REPEAT_START_WINDOW_SEC -> must NOT trigger repeat
        props_iface.call_get_all = AsyncMock(return_value=make_props(210.0))
        await backend._refresh_player(bus_name)
        self.assertTrue(queue.empty())

        # Loop wrap-around (210s -> 1.5s) -> emits restarted=True while stored snapshot keeps restarted=False
        props_iface.call_get_all = AsyncMock(return_value=make_props(1.5))
        await backend._refresh_player(bus_name)
        snap = queue.get_nowait()
        self.assertTrue(snap.restarted)
        self.assertEqual(snap.position_sec, 1.5)
        self.assertFalse(backend._snapshots[bus_name].restarted)

        # Advance again and fire MPRIS Seeked(0) -> emits restarted=True immediately
        backend._last_positions[bus_name] = 90.0
        _, seek_cb = backend._seek_callbacks[bus_name]
        seek_cb(0)
        seek_snap = queue.get_nowait()
        self.assertTrue(seek_snap.restarted)
        self.assertEqual(seek_snap.position_sec, 0.0)

        # PropertiesChanged carrying Position also detects restarts
        backend._last_positions[bus_name] = 180.0
        backend._handle_properties_changed(bus_name, {"Position": Variant("x", 1_000_000)})
        prop_snap = queue.get_nowait()
        self.assertTrue(prop_snap.restarted)
        self.assertEqual(prop_snap.position_sec, 1.0)

    async def test_seeked_invalidates_inflight_get_all_to_prevent_duplicate_restart(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        backend = MprisBackend(queue)
        bus_name = "org.mpris.MediaPlayer2.soloist"
        song = Track(
            artist="Crush 40",
            title="Open Your Heart",
            duration_sec=180.0,
            artists=("Crush 40",),
        )
        backend._snapshots[bus_name] = PlayerSnapshot(
            player_name="soloist",
            source_id=bus_name,
            status=PlaybackStatus.PLAYING,
            track=song,
            position_sec=178.0,
        )
        backend._last_positions[bus_name] = 178.0

        get_all_started = asyncio.Event()
        release_get_all = asyncio.Event()

        def make_props(pos_sec: float) -> dict[str, Variant]:
            return {
                "PlaybackStatus": Variant("s", "Playing"),
                "Metadata": Variant(
                    "a{sv}",
                    {
                        "xesam:artist": Variant("as", ["Crush 40"]),
                        "xesam:title": Variant("s", "Open Your Heart"),
                        "mpris:length": Variant("x", 180_000_000),
                    },
                ),
                "Position": Variant("x", int(pos_sec * 1_000_000)),
            }

        async def slow_stale_get_all(_iface: str) -> dict[str, Variant]:
            get_all_started.set()
            await release_get_all.wait()
            return make_props(179.0)

        props_iface = MagicMock()
        props_iface.call_get_all = slow_stale_get_all
        player_iface = MagicMock()
        backend._subscribe_player(bus_name, props_iface, player_iface)
        _, seek_cb = backend._seek_callbacks[bus_name]

        # 1. Start in-flight GetAll poll that will return pre-loop 179s
        refresh_task = asyncio.create_task(backend._refresh_player(bus_name))
        await asyncio.wait_for(get_all_started.wait(), timeout=1.0)

        # 2. Track loops and Seeked(0) fires while GetAll is suspended -> emits restarted=True once
        seek_cb(0)
        first = queue.get_nowait()
        self.assertTrue(first.restarted)
        self.assertEqual(first.position_sec, 0.0)
        self.assertEqual(backend._last_positions[bus_name], 0.0)

        # 3. Stale GetAll(179s) completes -> must be discarded without reverting _last_positions
        release_get_all.set()
        await asyncio.wait_for(refresh_task, timeout=1.0)
        self.assertEqual(backend._last_positions[bus_name], 0.0)
        self.assertTrue(queue.empty())

        # 4. Next normal poll at 2.0s must NOT see a fake 179s -> 2s restart
        props_iface.call_get_all = AsyncMock(return_value=make_props(2.0))
        await backend._refresh_player(bus_name)
        self.assertTrue(queue.empty())
        self.assertEqual(backend._last_positions[bus_name], 2.0)


if __name__ == "__main__":
    unittest.main()
