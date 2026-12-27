from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from collections.abc import Set as AbstractSet
from dataclasses import replace
from typing import Any, Self

from dbus_fast import BusType, DBusError, InterfaceNotFoundError, Variant
from dbus_fast.aio import MessageBus

from pyscrob.models import PlaybackStatus, PlayerSnapshot, Track

log = logging.getLogger(__name__)

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
USEC_PER_SEC = 1_000_000.0
DEFAULT_POLL_INTERVAL_SEC = 2.0
RESTART_START_WINDOW_SEC = 3.0       # covers Seeked(0) and a 2s poll tick after wrap-around
RESTART_MIN_DROP_SEC = 10.0          # minimum backward jump for standard tracks
RESTART_DURATION_DROP_RATIO = 0.75   # Pano-style: backward jump > 75% of track duration

_MPRIS_STATUS_MAP: dict[str, PlaybackStatus] = {s.value: s for s in PlaybackStatus}
_WATCHED_PROPS = frozenset({"PlaybackStatus", "Metadata", "Position"})


class _TrackFormat:
    """Lazy log formatter avoiding string allocations when DEBUG logging is disabled."""

    __slots__ = ("_track",)

    def __init__(self, track: Track | None) -> None:
        self._track = track

    def __str__(self) -> str:
        if self._track is None:
            return "(no track)"
        return f"{self._track.artist} - {self._track.title}"


def is_track_restart(prev_pos: float, new_pos: float, duration_sec: float) -> bool:
    """Detect whether a backward position jump represents a genuine track restart/loop."""
    if new_pos < 0.0 or prev_pos <= new_pos:
        return False

    drop = prev_pos - new_pos

    # Criterion 1 (Pano-style proportional jump): dropped > 75% of track duration
    if duration_sec > 0.0 and drop > duration_sec * RESTART_DURATION_DROP_RATIO:
        return True

    # Criterion 2 (return to start window): returned to <= 3s after playing past the start
    min_drop = (
        min(RESTART_MIN_DROP_SEC, duration_sec * 0.25)
        if duration_sec > 0.0
        else RESTART_MIN_DROP_SEC
    )
    return (
        new_pos <= RESTART_START_WINDOW_SEC
        and prev_pos > RESTART_START_WINDOW_SEC
        and drop >= min_drop
    )


def parse_mpris_status(raw: str | None) -> PlaybackStatus:
    return _MPRIS_STATUS_MAP.get(raw or "", PlaybackStatus.STOPPED)


def extract_player_name(bus_name: str) -> str:
    """Turn 'org.mpris.MediaPlayer2.firefox.instance_1_23' into 'firefox'."""
    short = bus_name.removeprefix(MPRIS_PREFIX)
    return short.split(".instance", maxsplit=1)[0].lower()


def _unwrap(value: Any) -> Any:
    """Extract the underlying Python value if dbus-fast wrapped it in a Variant."""
    return value.value if isinstance(value, Variant) else value


def _get_unwrapped(mapping: dict[str, Any], key: str) -> Any:
    return _unwrap(mapping.get(key))


def _usec_to_sec(raw: Any) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return max(0.0, raw / USEC_PER_SEC)
    return 0.0


def _parse_artist_list(raw_artist: Any) -> tuple[str, ...]:
    if isinstance(raw_artist, list):
        return tuple(name for item in raw_artist if (name := str(item).strip()))
    if raw_artist is not None and (name := str(raw_artist).strip()):
        return (name,)
    return ()


def parse_metadata(raw_metadata: dict[str, Any] | None) -> Track | None:
    """Convert an MPRIS Metadata dict into a normalized Track."""
    if not raw_metadata:
        return None

    artists = _parse_artist_list(_get_unwrapped(raw_metadata, "xesam:artist"))
    album_artists = _parse_artist_list(_get_unwrapped(raw_metadata, "xesam:albumArtist"))
    track = Track(
        artist=", ".join(artists),
        title=str(_get_unwrapped(raw_metadata, "xesam:title") or "").strip(),
        album=str(_get_unwrapped(raw_metadata, "xesam:album") or "").strip(),
        album_artist=", ".join(album_artists),
        duration_sec=_usec_to_sec(_get_unwrapped(raw_metadata, "mpris:length")),
        source_track_id=str(_get_unwrapped(raw_metadata, "mpris:trackid") or ""),
        artists=artists,
        album_artists=album_artists,
        url=str(_get_unwrapped(raw_metadata, "xesam:url") or "").strip(),
    )
    return track if track.is_scrobbleable_metadata else None


class MprisBackend:
    """Linux MediaBackend watching the D-Bus session bus for MPRIS media players."""

    def __init__(
        self,
        queue: asyncio.Queue[PlayerSnapshot],
        allowed_players: AbstractSet[str] | None = None,
        ignored_players: AbstractSet[str] | None = None,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        on_player_seen: Callable[[str], None] | None = None,
    ) -> None:
        self.queue = queue
        self.allowed_players = (
            {p.lower() for p in allowed_players} if allowed_players is not None else None
        )
        self.ignored_players = {p.lower() for p in ignored_players} if ignored_players else set()
        self._poll_interval_sec = poll_interval_sec
        self._on_player_seen = on_player_seen

        self._bus: MessageBus | None = None
        self._snapshots: dict[str, PlayerSnapshot] = {}
        self._callbacks: dict[str, tuple[Any, Any]] = {}
        self._seek_callbacks: dict[str, tuple[Any, Any]] = {}
        self._last_positions: dict[str, float] = {}
        self._attaching: dict[str, int] = {}
        self._versions: dict[str, int] = {}
        self._version_seq: int = 0
        self._tasks: set[asyncio.Task[Any]] = set()

    def _bump_version(self, bus_name: str) -> int:
        self._version_seq += 1
        self._versions[bus_name] = self._version_seq
        return self._version_seq

    def _spawn_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    async def __aenter__(self) -> Self:
        try:
            await self.start()
        except BaseException:
            await self.stop()
            raise
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        await self.stop()

    def _is_player_allowed(self, player_name: str) -> bool:
        if self.allowed_players is not None:
            return player_name in self.allowed_players
        return player_name not in self.ignored_players

    async def start(self) -> None:
        """Connect to the session bus, attach existing players, and watch for new ones."""
        self._bus = await MessageBus(bus_type=BusType.SESSION).connect()

        dbus_intro = await self._bus.introspect("org.freedesktop.DBus", "/org/freedesktop/DBus")
        dbus_obj = self._bus.get_proxy_object(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", dbus_intro
        )
        dbus_iface = dbus_obj.get_interface("org.freedesktop.DBus")

        dbus_iface.on_name_owner_changed(self._on_name_owner_changed)

        names: list[str] = await dbus_iface.call_list_names()
        mpris_names = [name for name in names if name.startswith(MPRIS_PREFIX)]
        if mpris_names:
            await asyncio.gather(*(self._attach_player(name) for name in mpris_names))

        if self._poll_interval_sec > 0:
            self._spawn_task(self._poll_loop())

    async def stop(self) -> None:
        """Cancel pending tasks, clear subscriptions, and cleanly disconnect from D-Bus."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

        for bus_name in list(self._callbacks.keys() | self._seek_callbacks.keys()):
            self._unsubscribe_player(bus_name)
        self._last_positions.clear()
        self._attaching.clear()
        self._snapshots.clear()
        self._versions.clear()

        if self._bus is not None:
            self._bus.disconnect()
            self._bus = None

    def _on_name_owner_changed(self, name: str, old_owner: str, new_owner: str) -> None:
        if not name.startswith(MPRIS_PREFIX):
            return

        log.debug(
            "MPRIS NameOwnerChanged [%s]: old=%s new=%s",
            name,
            old_owner or "<none>",
            new_owner or "<none>",
        )
        if old_owner:
            self._detach_player(name)
        if new_owner:
            self._spawn_task(self._attach_player(name))

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.warning("Unexpected error in background MPRIS task: %s", exc, exc_info=exc)

    async def _poll_loop(self) -> None:
        """Reconcile attached players periodically in case a player drops PropertiesChanged."""
        while True:
            await asyncio.sleep(self._poll_interval_sec)
            bus_names = list(self._callbacks)
            if bus_names:
                await asyncio.gather(*(self._refresh_player(name) for name in bus_names))

    async def _refresh_player(self, bus_name: str) -> None:
        entry = self._callbacks.get(bus_name)
        current = self._snapshots.get(bus_name)
        if entry is None or current is None:
            return

        # Bumping version upfront ensures newer refreshes/signals/detaches supersede this call
        refresh_version = self._bump_version(bus_name)
        props_iface, _ = entry
        try:
            props = await props_iface.call_get_all(PLAYER_IFACE)
        except DBusError as exc:
            log.debug("Could not refresh %s: %s", bus_name, exc)
            return

        # Discard stale GetAll response if a fresher refresh/signal/detach arrived while in flight
        if self._versions.get(bus_name) != refresh_version:
            return

        new_pos = _usec_to_sec(_get_unwrapped(props, "Position")) if "Position" in props else None
        changed = self._apply_state_update(
            bus_name,
            new_status=parse_mpris_status(_get_unwrapped(props, "PlaybackStatus")),
            new_track=parse_metadata(_get_unwrapped(props, "Metadata")),
            new_pos=new_pos,
            source="refresh",
        )
        if not changed and new_pos is not None:
            self._handle_position_update(bus_name, new_pos, source="refresh")

    def _build_initial_snapshot(
        self,
        bus_name: str,
        player_name: str,
        initial: dict[str, Any],
    ) -> PlayerSnapshot:
        status = parse_mpris_status(_get_unwrapped(initial, "PlaybackStatus"))
        track = parse_metadata(_get_unwrapped(initial, "Metadata"))
        pos_sec = (
            0.0
            if status == PlaybackStatus.STOPPED or track is None
            else _usec_to_sec(_get_unwrapped(initial, "Position"))
        )
        return PlayerSnapshot(
            player_name=player_name,
            source_id=bus_name,
            status=status,
            track=track,
            position_sec=pos_sec,
        )

    def _subscribe_player(
        self,
        bus_name: str,
        props_iface: Any,
        player_iface: Any | None = None,
    ) -> None:
        def on_props_changed(
            interface_name: str,
            changed: dict[str, Variant],
            invalidated: list[str],
        ) -> None:
            if interface_name != PLAYER_IFACE:
                return
            if changed:
                self._handle_properties_changed(bus_name, changed)
            if "PlaybackStatus" in invalidated or "Metadata" in invalidated:
                log.debug("MPRIS invalidated [%s]: %s", bus_name, invalidated)
                self._spawn_task(self._refresh_player(bus_name))

        props_iface.on_properties_changed(on_props_changed)
        self._callbacks[bus_name] = (props_iface, on_props_changed)

        if player_iface is not None and hasattr(player_iface, "on_seeked"):
            def on_seeked(position_usec: int) -> None:
                # Invalidate any in-flight GetAll poll so stale pre-seek positions are discarded
                self._bump_version(bus_name)
                self._handle_position_update(
                    bus_name,
                    _usec_to_sec(position_usec),
                    source="seeked",
                )

            player_iface.on_seeked(on_seeked)
            self._seek_callbacks[bus_name] = (player_iface, on_seeked)

    async def _attach_player(self, bus_name: str) -> None:
        if self._bus is None or bus_name in self._callbacks or bus_name in self._attaching:
            return

        player_name = extract_player_name(bus_name)
        if self._on_player_seen is not None:
            self._on_player_seen(player_name)
        if not self._is_player_allowed(player_name):
            log.debug("Ignoring player %s (%s)", player_name, bus_name)
            return

        attach_version = self._bump_version(bus_name)
        self._attaching[bus_name] = attach_version
        player_iface: Any | None = None
        try:
            intro = await self._bus.introspect(bus_name, MPRIS_PATH)
            proxy = self._bus.get_proxy_object(bus_name, MPRIS_PATH, intro)
            props_iface = proxy.get_interface(PROPS_IFACE)
            with contextlib.suppress(InterfaceNotFoundError):
                player_iface = proxy.get_interface(PLAYER_IFACE)
            initial = await props_iface.call_get_all(PLAYER_IFACE)
        except DBusError as exc:
            log.debug("Could not attach to %s: %s", bus_name, exc)
            return
        finally:
            if self._attaching.get(bus_name) == attach_version:
                del self._attaching[bus_name]

        # Abort if backend stopped, player detached, or a newer owner replaced it while awaiting
        if (
            self._bus is None
            or bus_name in self._callbacks
            or self._versions.get(bus_name) != attach_version
        ):
            log.debug("Discarding stale attach for %s", bus_name)
            return

        snapshot = self._build_initial_snapshot(bus_name, player_name, initial)
        self._snapshots[bus_name] = snapshot
        self._last_positions[bus_name] = snapshot.position_sec
        self.queue.put_nowait(snapshot)
        self._subscribe_player(bus_name, props_iface, player_iface)
        log.info(
            "Attached to MPRIS player: %s (%s) [%s | %s]",
            player_name,
            bus_name,
            snapshot.status.value,
            _TrackFormat(snapshot.track),
        )

    def _apply_state_update(
        self,
        bus_name: str,
        *,
        new_status: PlaybackStatus,
        new_track: Track | None,
        source: str,
        new_pos: float | None = None,
    ) -> bool:
        current = self._snapshots.get(bus_name)
        if current is None:
            return False

        if new_status == current.status and new_track == current.track:
            return False

        track_changed = new_track != current.track
        if new_status == PlaybackStatus.STOPPED or new_track is None:
            pos_sec = 0.0
        elif new_pos is not None:
            pos_sec = new_pos
        elif track_changed:
            pos_sec = 0.0
        else:
            pos_sec = self._last_positions.get(bus_name, current.position_sec)
        snapshot = replace(
            current,
            status=new_status,
            track=new_track,
            position_sec=pos_sec,
            restarted=False,
        )
        self._snapshots[bus_name] = snapshot
        self._last_positions[bus_name] = pos_sec
        log.debug(
            "MPRIS snapshot (%s) [%s]: %s | %s",
            source,
            snapshot.player_name,
            snapshot.status.value,
            _TrackFormat(snapshot.track),
        )
        self.queue.put_nowait(snapshot)
        return True

    def _handle_position_update(self, bus_name: str, new_pos: float, *, source: str) -> None:
        current = self._snapshots.get(bus_name)
        if current is None:
            return

        prev_pos = self._last_positions.get(bus_name, current.position_sec)
        self._last_positions[bus_name] = new_pos

        if (
            current.status == PlaybackStatus.PLAYING
            and current.track is not None
            and is_track_restart(prev_pos, new_pos, current.track.duration_sec)
        ):
            log.debug(
                "MPRIS repeat/restart (%s) [%s]: %.1fs -> %.1fs | %s",
                source,
                current.player_name,
                prev_pos,
                new_pos,
                _TrackFormat(current.track),
            )
            self.queue.put_nowait(replace(current, position_sec=new_pos, restarted=True))

    def _handle_properties_changed(self, bus_name: str, changed: dict[str, Variant]) -> None:
        if not (_WATCHED_PROPS & changed.keys()):
            return
        current = self._snapshots.get(bus_name)
        if current is None:
            return

        self._bump_version(bus_name)
        new_pos = _usec_to_sec(_get_unwrapped(changed, "Position")) if "Position" in changed else None
        state_changed = False
        if "PlaybackStatus" in changed or "Metadata" in changed:
            new_status = (
                parse_mpris_status(_get_unwrapped(changed, "PlaybackStatus"))
                if "PlaybackStatus" in changed
                else current.status
            )
            new_track = (
                parse_metadata(_get_unwrapped(changed, "Metadata"))
                if "Metadata" in changed
                else current.track
            )
            state_changed = self._apply_state_update(
                bus_name,
                new_status=new_status,
                new_track=new_track,
                new_pos=new_pos,
                source="signal",
            )
        if not state_changed and new_pos is not None:
            self._handle_position_update(bus_name, new_pos, source="signal")

    def _unsubscribe_player(self, bus_name: str) -> None:
        entry = self._callbacks.pop(bus_name, None)
        if entry is not None:
            props_iface, callback = entry
            props_iface.off_properties_changed(callback)

        seek_entry = self._seek_callbacks.pop(bus_name, None)
        if seek_entry is not None:
            player_iface, seek_cb = seek_entry
            player_iface.off_seeked(seek_cb)

    def _detach_player(self, bus_name: str) -> None:
        # Removing the version entry invalidates any in-flight attach/refresh without leaking keys
        self._versions.pop(bus_name, None)
        self._attaching.pop(bus_name, None)
        self._last_positions.pop(bus_name, None)
        self._unsubscribe_player(bus_name)

        previous = self._snapshots.pop(bus_name, None)
        if previous is not None:
            log.info("Detached from MPRIS player: %s", previous.player_name)
            self.queue.put_nowait(
                replace(
                    previous,
                    status=PlaybackStatus.STOPPED,
                    track=None,
                    position_sec=0.0,
                    restarted=False,
                )
            )
