from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence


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


def watch_cmd(args: argparse.Namespace) -> int:
    print("Watch: mpris.py not wired yet")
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
