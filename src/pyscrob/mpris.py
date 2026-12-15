from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any

from dbus_fast import BusType, DBusError, Variant
from dbus_fast.aio import MessageBus

from pyscrob.models import PlaybackStatus, PlayerSnapshot, Track

log = logging.getLogger(__name__)

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"


def extract_player_name(bus_name: str) -> str:
    """Turn 'org.mpris.MediaPlayer2.firefox.instance_1_23' into 'firefox'."""
    short = bus_name.removeprefix(MPRIS_PREFIX)
    # Browsers and multi-instance players (mpv, firefox, chromium) append '.instance...'
    return short.split(".instance", maxsplit=1)[0].lower()


def _unwrap(value: Any) -> Any:
    """Extract the underlying Python value if dbus-fast wrapped it in a Variant."""
    return value.value if isinstance(value, Variant) else value


def parse_metadata(raw_metadata: dict[str, Any] | None) -> Track | None:
    """Convert an MPRIS Metadata dict into a normalized Track."""
    if not raw_metadata:
        return None

    raw_artist = _unwrap(raw_metadata.get("xesam:artist"))
    if isinstance(raw_artist, list):
        artist = ", ".join(str(a).strip() for a in raw_artist if str(a).strip())
    elif raw_artist is not None:
        artist = str(raw_artist).strip()
    else:
        artist = ""

    title = str(_unwrap(raw_metadata.get("xesam:title")) or "").strip()
    album = str(_unwrap(raw_metadata.get("xesam:album")) or "").strip()

    raw_length = _unwrap(raw_metadata.get("mpris:length"))
    duration_sec = (
            max(0.0, raw_length / 1_000_000.0)
            if isinstance(raw_length, (int, float))
            else 0.0
            )

    track_id = str(_unwrap(raw_metadata.get("mpris:trackid")) or "")

    track = Track(
        artist=artist,
        title=title,
        album=album,
        duration_sec=duration_sec,
        mpris_track_id=track_id,
    )
    return track if track.is_scrobbleable_metadata else None


class MprisListener:
    """Watches the D-Bus session bus for MPRIS media players and emits PlayerSnapshots."""

    def __init__(
        self,
        queue: asyncio.Queue[PlayerSnapshot],
        allowed_players: set[str] | None = None,
        ignored_players: set[str] | None = None,
    ) -> None:
        self.queue = queue
        self.allowed_players = {p.lower() for p in allowed_players} if allowed_players else None
        self.ignored_players = {p.lower() for p in ignored_players} if ignored_players else set()

        self._bus: MessageBus | None = None
        self._snapshots: dict[str, PlayerSnapshot] = {}
        self._callbacks: dict[str, tuple[Any, Any]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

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

        # Watch for players opening or closing while the daemon runs
        dbus_iface.on_name_owner_changed(self._on_name_owner_changed)

        # Attach to any players already running when pyscrob starts
        names: list[str] = await dbus_iface.call_list_names()
        for name in names:
            if name.startswith(MPRIS_PREFIX):
                await self._attach_player(name)

    async def stop(self) -> None:
        """Cancel pending tasks and cleanly disconnect from D-Bus."""
        for task in list(self._tasks):
            task.cancel()
        if self._bus is not None:
            self._bus.disconnect()
            self._bus = None

    def _on_name_owner_changed(self, name: str, old_owner: str, new_owner: str) -> None:
        if not name.startswith(MPRIS_PREFIX):
            return

        if new_owner and not old_owner:
            # New player appeared: schedule async attach and keep a strong task reference
            task = asyncio.create_task(self._attach_player(name))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif old_owner and not new_owner:
            self._detach_player(name)

    async def _attach_player(self, bus_name: str) -> None:
        if self._bus is None or bus_name in self._callbacks:
            return

        player_name = extract_player_name(bus_name)
        if not self._is_player_allowed(player_name):
            log.debug("Ignoring player %s (%s)", player_name, bus_name)
            return

        try:
            intro = await self._bus.introspect(bus_name, MPRIS_PATH)
            proxy = self._bus.get_proxy_object(bus_name, MPRIS_PATH, intro)
            props_iface = proxy.get_interface(PROPS_IFACE)
            initial = await props_iface.call_get_all(PLAYER_IFACE)
        except DBusError as exc:
            # Short-lived players (like a browser tab closing mid-introspect) can vanish here
            log.debug("Could not attach to %s: %s", bus_name, exc)
            return

        status = PlaybackStatus.from_mpris(_unwrap(initial.get("PlaybackStatus")))
        track = parse_metadata(_unwrap(initial.get("Metadata")))
        raw_pos = _unwrap(initial.get("Position"))
        pos_sec = max(0.0, float(raw_pos) / 1_000_000.0) if raw_pos is not None else 0.0

        snapshot = PlayerSnapshot(
            player_name=player_name,
            bus_name=bus_name,
            status=status,
            track=track,
            position_sec=pos_sec,
        )
        self._snapshots[bus_name] = snapshot
        self.queue.put_nowait(snapshot)

        def on_props_changed(
            interface_name: str,
            changed: dict[str, Variant],
            invalidated: list[str],
        ) -> None:
            if interface_name != PLAYER_IFACE:
                return
            self._handle_properties_changed(bus_name, changed)

        props_iface.on_properties_changed(on_props_changed)
        self._callbacks[bus_name] = (props_iface, on_props_changed)
        log.info("Attached to MPRIS player: %s (%s)", player_name, bus_name)

    def _handle_properties_changed(self, bus_name: str, changed: dict[str, Variant]) -> None:
        current = self._snapshots.get(bus_name)
        if current is None:
            return

        new_status = current.status
        new_track = current.track
        updated = False

        if "PlaybackStatus" in changed:
            new_status = PlaybackStatus.from_mpris(_unwrap(changed["PlaybackStatus"]))
            updated = True

        if "Metadata" in changed:
            new_track = parse_metadata(_unwrap(changed["Metadata"]))
            updated = True

        if not updated:
            return

        snapshot = replace(current, status=new_status, track=new_track)
        if snapshot == current:
            return

        self._snapshots[bus_name] = snapshot
        self.queue.put_nowait(snapshot)

    def _detach_player(self, bus_name: str) -> None:
        entry = self._callbacks.pop(bus_name, None)
        if entry is not None:
            props_iface, callback = entry
            props_iface.off_properties_changed(callback)

        previous = self._snapshots.pop(bus_name, None)
        if previous is not None:
            log.info("Detached from MPRIS player: %s", previous.player_name)
            # Notify downstream tracker that playback on this player ended
            self.queue.put_nowait(
                replace(previous, status=PlaybackStatus.STOPPED, track=None)
            )
