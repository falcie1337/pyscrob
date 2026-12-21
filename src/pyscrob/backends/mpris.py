from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import replace
from typing import Any, Self

from dbus_fast import BusType, DBusError, Variant
from dbus_fast.aio import MessageBus

from pyscrob.models import PlaybackStatus, PlayerSnapshot, Track

log = logging.getLogger(__name__)

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
USEC_PER_SEC = 1_000_000.0
DEFAULT_POLL_INTERVAL_SEC = 2.0

_MPRIS_STATUS_MAP: dict[str, PlaybackStatus] = {s.value: s for s in PlaybackStatus}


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


def _parse_artist(raw_artist: Any) -> str:
    if isinstance(raw_artist, list):
        return ", ".join(name for item in raw_artist if (name := str(item).strip()))
    if raw_artist is not None:
        return str(raw_artist).strip()
    return ""


def parse_metadata(raw_metadata: dict[str, Any] | None) -> Track | None:
    """Convert an MPRIS Metadata dict into a normalized Track."""
    if not raw_metadata:
        return None

    track = Track(
        artist=_parse_artist(_get_unwrapped(raw_metadata, "xesam:artist")),
        title=str(_get_unwrapped(raw_metadata, "xesam:title") or "").strip(),
        album=str(_get_unwrapped(raw_metadata, "xesam:album") or "").strip(),
        album_artist=_parse_artist(_get_unwrapped(raw_metadata, "xesam:albumArtist")),
        duration_sec=_usec_to_sec(_get_unwrapped(raw_metadata, "mpris:length")),
        source_track_id=str(_get_unwrapped(raw_metadata, "mpris:trackid") or ""),
    )
    return track if track.is_scrobbleable_metadata else None


class MprisBackend:
    """Linux MediaBackend watching the D-Bus session bus for MPRIS media players."""

    def __init__(
        self,
        queue: asyncio.Queue[PlayerSnapshot],
        allowed_players: set[str] | None = None,
        ignored_players: set[str] | None = None,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    ) -> None:
        self.queue = queue
        self.allowed_players = (
            {p.lower() for p in allowed_players} if allowed_players is not None else None
        )
        self.ignored_players = {p.lower() for p in ignored_players} if ignored_players else set()
        self._poll_interval_sec = poll_interval_sec

        self._bus: MessageBus | None = None
        self._snapshots: dict[str, PlayerSnapshot] = {}
        self._callbacks: dict[str, tuple[Any, Any]] = {}
        self._attaching: dict[str, int] = {}
        self._versions: dict[str, int] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    def _bump_version(self, bus_name: str) -> int:
        version = self._versions.get(bus_name, 0) + 1
        self._versions[bus_name] = version
        return version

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
        for name in names:
            if name.startswith(MPRIS_PREFIX):
                await self._attach_player(name)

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

        for props_iface, callback in self._callbacks.values():
            props_iface.off_properties_changed(callback)
        self._callbacks.clear()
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
            for bus_name in list(self._callbacks):
                await self._refresh_player(bus_name)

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

        self._apply_state_update(
            bus_name,
            new_status=parse_mpris_status(_get_unwrapped(props, "PlaybackStatus")),
            new_track=parse_metadata(_get_unwrapped(props, "Metadata")),
            source="refresh",
        )

    def _build_initial_snapshot(
        self,
        bus_name: str,
        player_name: str,
        initial: dict[str, Any],
    ) -> PlayerSnapshot:
        return PlayerSnapshot(
            player_name=player_name,
            source_id=bus_name,
            status=parse_mpris_status(_get_unwrapped(initial, "PlaybackStatus")),
            track=parse_metadata(_get_unwrapped(initial, "Metadata")),
            position_sec=_usec_to_sec(_get_unwrapped(initial, "Position")),
        )

    def _subscribe_player(self, bus_name: str, props_iface: Any) -> None:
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

    async def _attach_player(self, bus_name: str) -> None:
        if self._bus is None or bus_name in self._callbacks or bus_name in self._attaching:
            return

        player_name = extract_player_name(bus_name)
        if not self._is_player_allowed(player_name):
            log.debug("Ignoring player %s (%s)", player_name, bus_name)
            return

        attach_version = self._bump_version(bus_name)
        self._attaching[bus_name] = attach_version
        try:
            intro = await self._bus.introspect(bus_name, MPRIS_PATH)
            proxy = self._bus.get_proxy_object(bus_name, MPRIS_PATH, intro)
            props_iface = proxy.get_interface(PROPS_IFACE)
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
        self.queue.put_nowait(snapshot)
        self._subscribe_player(bus_name, props_iface)
        log.info(
            "Attached to MPRIS player: %s (%s) [%s | %s]",
            player_name,
            bus_name,
            snapshot.status.value,
            f"{snapshot.track.artist} - {snapshot.track.title}" if snapshot.track else "(no track)",
        )

    def _apply_state_update(
        self,
        bus_name: str,
        *,
        new_status: PlaybackStatus,
        new_track: Track | None,
        source: str,
    ) -> None:
        current = self._snapshots.get(bus_name)
        if current is None:
            return

        snapshot = replace(current, status=new_status, track=new_track)
        if snapshot == current:
            return

        self._snapshots[bus_name] = snapshot
        log.debug(
            "MPRIS snapshot (%s) [%s]: %s | %s",
            source,
            snapshot.player_name,
            snapshot.status.value,
            f"{snapshot.track.artist} - {snapshot.track.title}" if snapshot.track else "(no track)",
        )
        self.queue.put_nowait(snapshot)

    def _handle_properties_changed(self, bus_name: str, changed: dict[str, Variant]) -> None:
        if "PlaybackStatus" not in changed and "Metadata" not in changed:
            return
        current = self._snapshots.get(bus_name)
        if current is None:
            return

        self._bump_version(bus_name)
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
        self._apply_state_update(
            bus_name,
            new_status=new_status,
            new_track=new_track,
            source="signal",
        )

    def _detach_player(self, bus_name: str) -> None:
        self._bump_version(bus_name)
        self._attaching.pop(bus_name, None)
        entry = self._callbacks.pop(bus_name, None)
        if entry is not None:
            props_iface, callback = entry
            props_iface.off_properties_changed(callback)

        previous = self._snapshots.pop(bus_name, None)
        if previous is not None:
            log.info("Detached from MPRIS player: %s", previous.player_name)
            self.queue.put_nowait(
                replace(previous, status=PlaybackStatus.STOPPED, track=None)
            )
