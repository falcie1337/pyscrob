from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys
import webbrowser
from collections.abc import Sequence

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


def status_cmd(args: argparse.Namespace) -> int:
    print("Status: nothing playing yet")
    return 0


def daemon_cmd(args: argparse.Namespace) -> int:
    from pyscrob.daemon import DaemonConfigError, run_daemon

    try:
        asyncio.run(run_daemon())
    except (DaemonConfigError, NotImplementedError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def _format_snapshot(snap: PlayerSnapshot) -> str:
    if snap.track:
        mins, secs = divmod(int(snap.track.duration_sec), 60)
        return (
            f"[{snap.player_name}] {snap.status.value:7} | "
            f"{snap.track.artist} - {snap.track.title} "
            f"({mins}:{secs:02d})"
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
