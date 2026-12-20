from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys
import webbrowser
from collections.abc import Sequence
from typing import Any

from pyscrob.ipc import IpcError, send_ipc_command
from pyscrob.models import PlayerSnapshot, SettingKey


def _resolve_credential(
    env_var: str,
    stored_value: str | None,
    prompt: str,
    *,
    secret: bool = False,
) -> str:
    value = os.environ.get(env_var) or stored_value
    if value:
        return value.strip()
    reader = getpass.getpass if secret else input
    return reader(prompt).strip()


def _format_auth_error(exc: Exception) -> str:
    import pylast

    from pyscrob.scrobbler import AUTH_WS_CODES, ws_error_code

    if isinstance(exc, pylast.WSError):
        code = ws_error_code(exc)
        if code in {pylast.STATUS_TOKEN_UNAUTHORIZED, pylast.STATUS_TOKEN_EXPIRED}:
            return f"Authorization was not approved or expired on Last.fm: {exc}"
        if code in AUTH_WS_CODES:
            return f"Last.fm rejected your API credentials: {exc}"
        return f"Last.fm authentication error: {exc}"
    if isinstance(exc, (pylast.NetworkError, OSError, TimeoutError)):
        return f"Could not reach Last.fm (network error): {exc}"
    return f"Last.fm authentication failed: {exc}"


def auth_cmd(args: argparse.Namespace) -> int:
    # Lazy imports keep CLI startup fast when pylast isn't needed
    from pyscrob.scrobbler import HANDLED_SCROBBLE_ERRORS, WebAuthFlow
    from pyscrob.storage import Storage

    with Storage() as storage:
        api_key = _resolve_credential(
            "PYSCROB_API_KEY",
            storage.get_kv(SettingKey.LASTFM_API_KEY),
            "Last.fm API key: ",
        )
        api_secret = _resolve_credential(
            "PYSCROB_API_SECRET",
            storage.get_kv(SettingKey.LASTFM_API_SECRET),
            "Last.fm API secret (hidden): ",
            secret=True,
        )

        if not api_key or not api_secret:
            print("Error: Last.fm API key and secret are both required.", file=sys.stderr)
            return 1

        try:
            flow = WebAuthFlow(api_key, api_secret)
            print(f"\nAuthorize pyscrob in your browser:\n  {flow.auth_url}\n")
            webbrowser.open(flow.auth_url)
            input("Press Enter AFTER clicking 'Yes, allow access' on Last.fm... ")
            session_key = flow.fetch_session_key()
        except HANDLED_SCROBBLE_ERRORS as exc:
            print(f"Error: {_format_auth_error(exc)}", file=sys.stderr)
            return 1

        storage.set_kv(SettingKey.LASTFM_API_KEY, api_key)
        storage.set_kv(SettingKey.LASTFM_API_SECRET, api_secret)
        storage.set_kv(SettingKey.LASTFM_SESSION_KEY, session_key)
        print("Authenticated! Session saved to pyscrob.db.")
    return 0


def configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _format_duration(seconds: float) -> str:
    mins, secs = divmod(max(0, int(seconds)), 60)
    return f"{mins}:{secs:02d}"


def _run_ipc(cmd: str, args: dict[str, Any] | None = None) -> dict[str, Any] | None:
    try:
        return asyncio.run(send_ipc_command(cmd, args))
    except IpcError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return None


def _format_status(data: dict[str, Any]) -> str:
    lines: list[str] = []
    active = data.get("active")
    if isinstance(active, dict):
        lines.append(
            f"[{active['player_name']}] {active['status']} | "
            f"{active['artist']} - {active['title']}"
        )
        elapsed = _format_duration(float(active.get("elapsed_sec", 0.0)))
        threshold = active.get("threshold_sec")
        if threshold is not None:
            progress = f"{elapsed} / {_format_duration(float(threshold))} threshold"
        else:
            progress = f"{elapsed} (too short to scrobble)"
        flags: list[str] = []
        if active.get("scrobbled"):
            flags.append("scrobbled")
        if active.get("skipped"):
            flags.append("skipped")
        suffix = f" [{', '.join(flags)}]" if flags else ""
        loved = active.get("loved")
        loved_part = "" if loved is None else f" | Loved: {'yes' if loved else 'no'}"
        lines.append(f"Progress: {progress}{suffix}{loved_part}")
    else:
        lines.append("Status: idle (no active player)")

    stats = data.get("stats", {})
    lines.append(
        f"Queue: {stats.get('pending', 0)} pending | {stats.get('total_sent', 0)} sent"
    )
    if data.get("auth_failed"):
        lines.append("Warning: Last.fm auth failed — run 'pyscrob auth' to re-authenticate.")
    return "\n".join(lines)


def status_cmd(args: argparse.Namespace) -> int:
    data = _run_ipc("status")
    if data is None:
        return 1
    print(_format_status(data))
    return 0


def skip_cmd(args: argparse.Namespace) -> int:
    data = _run_ipc("skip")
    if data is None:
        return 1
    print(f"Skipped scrobble: {data['artist']} - {data['title']}")
    return 0


def edit_cmd(args: argparse.Namespace) -> int:
    if (
        args.artist is None
        and args.title is None
        and args.album is None
        and args.album_artist is None
    ):
        print(
            "Error: specify at least one of --artist, --title, --album, or --album-artist.",
            file=sys.stderr,
        )
        return 1
    data = _run_ipc(
        "edit",
        {
            "artist": args.artist,
            "title": args.title,
            "album": args.album,
            "album_artist": args.album_artist,
            "save": args.save,
        },
    )
    if data is None:
        return 1
    saved_note = " (saved rule)" if data.get("saved") else ""
    album_artist = data.get("album_artist")
    aa_note = (
        f" [album artist: {album_artist}]"
        if album_artist and album_artist != data.get("artist")
        else ""
    )
    print(f"Updated track: {data['artist']} - {data['title']}{aa_note}{saved_note}")
    return 0


def love_cmd(args: argparse.Namespace) -> int:
    data = _run_ipc("love")
    if data is None:
        return 1
    action = "Loved" if data.get("loved", True) else "Unloved"
    print(f"{action} on Last.fm: {data['artist']} - {data['title']}")
    return 0


def stop_cmd(args: argparse.Namespace) -> int:
    data = _run_ipc("stop")
    if data is None:
        return 1
    print("Stopping pyscrob daemon.")
    return 0


def daemon_cmd(args: argparse.Namespace) -> int:
    from pyscrob.daemon import DaemonConfigError, run_daemon

    try:
        asyncio.run(run_daemon())
    except (DaemonConfigError, IpcError, NotImplementedError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def _format_snapshot(snap: PlayerSnapshot) -> str:
    if snap.track:
        return (
            f"[{snap.player_name}] {snap.status.value:7} | "
            f"{snap.track.artist} - {snap.track.title} "
            f"({_format_duration(snap.track.duration_sec)})"
        )
    return f"[{snap.player_name}] {snap.status.value:7} | (no track)"


async def _run_watch() -> None:
    from pyscrob.backends import create_backend

    queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
    async with create_backend(queue):
        print("Watching media players... (press Ctrl-C to stop)")
        while True:
            snap = await queue.get()
            print(_format_snapshot(snap))


def watch_cmd(args: argparse.Namespace) -> int:
    asyncio.run(_run_watch())
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pyscrob",
        description="A lightweight cross-platform Last.fm CLI scrobbler tool.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="enable debug logging",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    auth = subparsers.add_parser("auth", help="authenticate with Last.fm")
    auth.set_defaults(func=auth_cmd)

    daemon = subparsers.add_parser("daemon", help="start the background scrobbling daemon")
    daemon.set_defaults(func=daemon_cmd)

    status = subparsers.add_parser("status", help="show current playback and daemon status")
    status.set_defaults(func=status_cmd)

    skip = subparsers.add_parser("skip", help="skip scrobbling the currently playing track")
    skip.set_defaults(func=skip_cmd)

    edit = subparsers.add_parser("edit", help="edit metadata for the currently playing track")
    edit.add_argument("-a", "--artist", help="override track artist")
    edit.add_argument("-t", "--title", help="override track title")
    edit.add_argument("-A", "--album", help="override track album")
    edit.add_argument(
        "-B",
        "--album-artist",
        help="override album artist (defaults to --artist when changing track artist)",
    )
    edit.add_argument(
        "-s",
        "--save",
        action="store_true",
        help="persist this override as a rewrite rule for future plays",
    )
    edit.set_defaults(func=edit_cmd)

    love = subparsers.add_parser(
        "love",
        help="love or unlove the currently playing track on Last.fm",
    )
    love.set_defaults(func=love_cmd)

    stop = subparsers.add_parser("stop", help="stop the running background daemon")
    stop.set_defaults(func=stop_cmd)

    watch = subparsers.add_parser("watch", help="debug: print live media player events to stdout")
    watch.set_defaults(func=watch_cmd)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.verbose)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
