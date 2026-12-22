from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import subprocess
import sys
import time
import webbrowser
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pyscrob.config import (
    AppConfig,
    ConfigError,
    PlayerMode,
    config_path,
    ensure_default_config,
    load_config,
    set_config_value,
    update_player_list,
)
from pyscrob.ipc import DaemonNotRunningError, IpcError, send_ipc_command
from pyscrob.models import PlayerSnapshot, SettingKey
from pyscrob.paths import data_dir, restrict_permissions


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


DAEMON_LOG_FILENAME = "daemon.log"
DAEMON_START_TIMEOUT_SEC = 3.0
DAEMON_POLL_STEP_SEC = 0.05


def _detached_popen_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {
            "creationflags": (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            ),
            "close_fds": True,
        }
    return {"start_new_session": True, "close_fds": True}


def _is_daemon_running() -> bool:
    try:
        asyncio.run(send_ipc_command("status", timeout=1.0))
        return True
    except IpcError:
        return False


def _wait_for_daemon_ready(
    proc: subprocess.Popen[bytes],
    *,
    timeout_sec: float = DAEMON_START_TIMEOUT_SEC,
) -> tuple[bool, int | None]:
    """Wait until the spawned daemon answers IPC or exits early."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        exit_code = proc.poll()
        if exit_code is not None:
            return False, exit_code
        try:
            asyncio.run(send_ipc_command("status", timeout=0.5))
            return True, None
        except DaemonNotRunningError:
            time.sleep(DAEMON_POLL_STEP_SEC)
        except IpcError:
            time.sleep(DAEMON_POLL_STEP_SEC)
    return proc.poll() is None, proc.poll()


def _print_restart_hint_if_running() -> None:
    if _is_daemon_running():
        print("Note: Restart the daemon ('pyscrob stop && pyscrob start') to apply changes.")


def _format_config(cfg: AppConfig, path: Path) -> str:
    allowed = ", ".join(cfg.players.allowed) if cfg.players.allowed else "(none)"
    ignored = ", ".join(cfg.players.ignored) if cfg.players.ignored else "(none)"
    return "\n".join(
        [
            f"Config file: {path}",
            "[players]",
            f"  mode    = {cfg.players.mode.value}",
            f"  allowed = {allowed}",
            f"  ignored = {ignored}",
            "[scrobbling]",
            f"  min_track_duration_sec = {cfg.scrobbling.min_track_duration_sec}",
            f"  threshold_percent      = {cfg.scrobbling.threshold_percent}",
            f"  max_threshold_sec      = {cfg.scrobbling.max_threshold_sec}",
        ]
    )


def _format_players(cfg: AppConfig, seen_players: list[str]) -> str:
    lines = [f"Player mode: {cfg.players.mode.value}"]
    allowed_set = set(cfg.players.allowed)
    ignored_set = set(cfg.players.ignored)

    # Preserve discovery recency first, then append any configured players not yet seen
    all_names: list[str] = list(seen_players)
    for name in (*cfg.players.allowed, *cfg.players.ignored):
        if name not in all_names:
            all_names.append(name)

    if not all_names:
        lines.append("No media players detected yet. Play media with 'pyscrob start' or 'pyscrob watch' running.")
        return "\n".join(lines)

    seen_set = set(seen_players)
    for name in all_names:
        origin = "seen" if name in seen_set else "configured"
        if cfg.players.mode is PlayerMode.WHITELIST:
            if name in allowed_set:
                lines.append(f"  [x] {name} (allowed, {origin})")
            else:
                lines.append(f"  [ ] {name} (not allowed, {origin})")
        else:
            if name in ignored_set:
                lines.append(f"  [-] {name} (ignored, {origin})")
            else:
                lines.append(f"  [x] {name} (tracked, {origin})")
    return "\n".join(lines)


def config_cmd(args: argparse.Namespace) -> int:
    action = args.config_action or "show"
    try:
        if action == "path":
            print(config_path())
            return 0
        if action == "init":
            target, created = ensure_default_config()
            if created:
                print(f"Created default config: {target}")
            else:
                print(f"Config already exists: {target}")
            return 0
        if action == "show":
            target = config_path()
            cfg = load_config(target)
            print(_format_config(cfg, target))
            return 0
        if action == "set":
            cfg = set_config_value(args.key, args.value)
            print(f"Updated {args.key} = {args.value}")
            print(_format_config(cfg, config_path()))
            _print_restart_hint_if_running()
            return 0
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def players_cmd(args: argparse.Namespace) -> int:
    from pyscrob.storage import Storage

    action = args.players_action or "list"
    try:
        if action == "list":
            cfg = load_config()
            with Storage() as storage:
                seen = storage.get_seen_players()
            print(_format_players(cfg, seen))
            return 0
        if action == "mode":
            cfg = set_config_value("players.mode", args.mode)
            print(f"Player mode set to: {cfg.players.mode.value}")
            _print_restart_hint_if_running()
            return 0
        if action == "allow":
            cfg = update_player_list("allowed", args.player, add=True)
            print(f"Allowed player: {args.player.strip().lower()} (allowed: {', '.join(cfg.players.allowed)})")
            _print_restart_hint_if_running()
            return 0
        if action == "disallow":
            update_player_list("allowed", args.player, add=False)
            print(f"Removed from allowed players: {args.player.strip().lower()}")
            _print_restart_hint_if_running()
            return 0
        if action == "ignore":
            cfg = update_player_list("ignored", args.player, add=True)
            print(f"Ignored player: {args.player.strip().lower()} (ignored: {', '.join(cfg.players.ignored)})")
            _print_restart_hint_if_running()
            return 0
        if action == "unignore":
            update_player_list("ignored", args.player, add=False)
            print(f"Removed from ignored players: {args.player.strip().lower()}")
            _print_restart_hint_if_running()
            return 0
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def _spawn_background_daemon(verbose: bool) -> int:
    from pyscrob.backends import create_backend
    from pyscrob.daemon import DaemonConfigError, load_lastfm_credentials
    from pyscrob.storage import Storage

    if _is_daemon_running():
        print("Error: pyscrob daemon is already running.", file=sys.stderr)
        return 1

    try:
        ensure_default_config()
        app_cfg = load_config()
        with Storage() as storage:
            load_lastfm_credentials(storage)
        # Validate platform backend support before spawning a detached child
        create_backend(asyncio.Queue())
    except (ConfigError, DaemonConfigError, NotImplementedError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    log_path: Path = data_dir() / DAEMON_LOG_FILENAME
    log_path.parent.mkdir(parents=True, exist_ok=True)
    is_new_log = not log_path.exists()

    cmd = [sys.executable, "-m", "pyscrob.cli"]
    if verbose:
        cmd.append("-v")
    cmd.extend(["start", "--foreground"])

    with log_path.open("ab") as log_file:
        if is_new_log:
            restrict_permissions(log_path)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            **_detached_popen_kwargs(),
        )

    ready, exit_code = _wait_for_daemon_ready(proc)
    if not ready:
        print(
            f"Error: pyscrob daemon failed to start (exit code {exit_code}). "
            f"Check logs: {log_path}",
            file=sys.stderr,
        )
        return 1

    print(f"pyscrob daemon started (PID {proc.pid}).")
    print(f"Logs: {log_path}")
    if app_cfg.players.mode is PlayerMode.WHITELIST and not app_cfg.players.allowed:
        print(
            "Note: Whitelist mode is active with no allowed players yet. "
            "Play media then run 'pyscrob players' to enable players."
        )
    return 0


def start_cmd(args: argparse.Namespace) -> int:
    if not args.foreground:
        return _spawn_background_daemon(verbose=args.verbose)

    from pyscrob.daemon import DaemonConfigError, run_daemon

    try:
        asyncio.run(run_daemon())
    except (ConfigError, DaemonConfigError, IpcError, NotImplementedError) as exc:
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
    from pyscrob.storage import Storage

    queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
    with Storage() as storage:
        async with create_backend(queue, on_player_seen=storage.record_seen_player):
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

    # Allow -v/--verbose after any subcommand without clobbering root -v
    verbose_parent = argparse.ArgumentParser(add_help=False)
    verbose_parent.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="enable debug logging",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    auth = subparsers.add_parser(
        "auth", parents=[verbose_parent], help="authenticate with Last.fm"
    )
    auth.set_defaults(func=auth_cmd)

    start = subparsers.add_parser(
        "start", parents=[verbose_parent], help="start the background scrobbling daemon"
    )
    start.add_argument(
        "-f",
        "--foreground",
        action="store_true",
        help="run in the foreground instead of detaching into the background",
    )
    start.set_defaults(func=start_cmd)

    status = subparsers.add_parser(
        "status", parents=[verbose_parent], help="show current playback and daemon status"
    )
    status.set_defaults(func=status_cmd)

    skip = subparsers.add_parser(
        "skip", parents=[verbose_parent], help="skip scrobbling the currently playing track"
    )
    skip.set_defaults(func=skip_cmd)

    edit = subparsers.add_parser(
        "edit", parents=[verbose_parent], help="edit metadata for the currently playing track"
    )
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
        parents=[verbose_parent],
        help="love or unlove the currently playing track on Last.fm",
    )
    love.set_defaults(func=love_cmd)

    stop = subparsers.add_parser(
        "stop", parents=[verbose_parent], help="stop the running background daemon"
    )
    stop.set_defaults(func=stop_cmd)

    players = subparsers.add_parser(
        "players",
        parents=[verbose_parent],
        help="list detected media players and manage whitelist/blacklist",
    )
    players.set_defaults(func=players_cmd, players_action="list")
    players_sub = players.add_subparsers(dest="players_action")

    players_sub.add_parser("list", parents=[verbose_parent], help="list detected and configured players")
    players_mode = players_sub.add_parser(
        "mode", parents=[verbose_parent], help="set filtering mode (whitelist or blacklist)"
    )
    players_mode.add_argument("mode", choices=["whitelist", "blacklist"])
    for action_name, help_text in (
        ("allow", "add a player to the whitelist"),
        ("disallow", "remove a player from the whitelist"),
        ("ignore", "add a player to the blacklist"),
        ("unignore", "remove a player from the blacklist"),
    ):
        sub = players_sub.add_parser(action_name, parents=[verbose_parent], help=help_text)
        sub.add_argument("player", help="player name (as shown by 'pyscrob players')")

    config = subparsers.add_parser(
        "config",
        parents=[verbose_parent],
        help="inspect, initialize, or edit config.toml settings",
    )
    config.set_defaults(func=config_cmd, config_action="show")
    config_sub = config.add_subparsers(dest="config_action")
    config_sub.add_parser("show", parents=[verbose_parent], help="show effective settings")
    config_sub.add_parser("path", parents=[verbose_parent], help="print path to config.toml")
    config_sub.add_parser(
        "init", parents=[verbose_parent], help="create a starter config.toml if missing"
    )
    config_set = config_sub.add_parser(
        "set",
        parents=[verbose_parent],
        help="update a setting in config.toml (requires pyscrob[config])",
    )
    config_set.add_argument("key", help="setting key (e.g. scrobbling.threshold_percent)")
    config_set.add_argument("value", help="new value")

    watch = subparsers.add_parser(
        "watch", parents=[verbose_parent], help="debug: print live media player events to stdout"
    )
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
