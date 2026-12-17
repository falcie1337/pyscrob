from __future__ import annotations

import asyncio
import argparse
import logging
from collections.abc import Sequence


def auth_cmd(args: argparse.Namespace) -> int:
    import getpass
    import os

    from pyscrob.scrobbler import DEFAULT_API_KEY, DEFAULT_API_SECRET, authenticate_interactive
    from pyscrob.storage import Storage

    with Storage() as storage:
        api_key = (
            os.environ.get("PYSCROB_API_KEY")
            or storage.get_kv("lastfm_api_key")
            or DEFAULT_API_KEY
            or input("Last.fm API key: ").strip()
        )
        api_secret = (
            os.environ.get("PYSCROB_API_SECRET")
            or storage.get_kv("lastfm_api_secret")
            or DEFAULT_API_SECRET
            or getpass.getpass("Last.fm API secret (hidden): ").strip()
        )

        session_key = authenticate_interactive(api_key, api_secret)

        if api_key != DEFAULT_API_KEY:
            storage.set_kv("lastfm_api_key", api_key)
            storage.set_kv("lastfm_api_secret", api_secret)
        storage.set_kv("lastfm_session_key", session_key)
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
    print("Daemon: not wired yet")
    return 0


async def _run_watch() -> None:
    from pyscrob.models import PlayerSnapshot
    from pyscrob.backends import create_backend

    queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
    backend = create_backend(queue)
    await backend.start()
    print("Watching MPRIS players... (press C-c to stop)")

    try:
        while True:
            snap = await queue.get()
            if snap.track:
                mins, secs = divmod(int(snap.track.duration_sec), 60)
                print(
                    f"[{snap.player_name}] {snap.status.value:7} | "
                    f"{snap.track.artist} - {snap.track.title} "
                    f"({mins}:{secs:02d})"
                        )
            else:
                print(f"[{snap.player_name}] {snap.status.value:7} | (no track)")
    finally:
        await backend.stop()


def watch_cmd(args: argparse.Namespace) -> int:
    try:
        asyncio.run(_run_watch())
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pyscrob",
        description="A lightweight UNIX MPRIS Last.fm CLI scrobbler tool.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="enable debug logging",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    daemon = subparsers.add_parser("daemon", help="start the background scrobbling daemon")
    daemon.set_defaults(func=daemon_cmd)

    status = subparsers.add_parser("status", help="show current playback and daemon status")
    status.set_defaults(func=status_cmd)

    watch = subparsers.add_parser("watch", help="debug: print live MPRIS events to stdout")
    watch.set_defaults(func=watch_cmd)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.verbose)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
