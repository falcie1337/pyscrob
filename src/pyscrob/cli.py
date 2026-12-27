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
from dataclasses import fields
from pathlib import Path
from typing import Any, Literal

from pyscrob.config import (
    SETTABLE_KEYS,
    AppConfig,
    ConfigError,
    PlayerMode,
    config_path,
    ensure_default_config,
    load_config,
    set_config_value,
    update_player_list,
)
from pyscrob.ipc import IpcError, send_ipc_command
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
        except IpcError:
            time.sleep(DAEMON_POLL_STEP_SEC)
    exit_code = proc.poll()
    return exit_code is None, exit_code


def _print_restart_hint_if_running() -> None:
    if _is_daemon_running():
        print("Note: Restart the daemon ('pyscrob stop && pyscrob start') to apply changes.")


def _format_config(cfg: AppConfig, path: Path) -> str:
    allowed = ", ".join(cfg.players.allowed) if cfg.players.allowed else "(none)"
    ignored = ", ".join(cfg.players.ignored) if cfg.players.ignored else "(none)"
    cleaning_fields = fields(cfg.cleaning)
    width = max(len(f.name) for f in cleaning_fields)
    cleaning_lines = [
        f"  {f.name:<{width}} = {str(getattr(cfg.cleaning, f.name)).lower()}"
        for f in cleaning_fields
    ]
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
            "[cleaning]",
            *cleaning_lines,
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


_PLAYER_LIST_ACTIONS: dict[str, tuple[Literal["allowed", "ignored"], bool, str]] = {
    "allow": ("allowed", True, "Allowed player: {player} (allowed: {items})"),
    "disallow": ("allowed", False, "Removed from allowed players: {player}"),
    "ignore": ("ignored", True, "Ignored player: {player} (ignored: {items})"),
    "unignore": ("ignored", False, "Removed from ignored players: {player}"),
}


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
        if action in _PLAYER_LIST_ACTIONS:
            list_name, add, template = _PLAYER_LIST_ACTIONS[action]
            cfg = update_player_list(list_name, args.player, add=add)
            items = ", ".join(getattr(cfg.players, list_name))
            print(template.format(player=args.player.strip().lower(), items=items))
            _print_restart_hint_if_running()
            return 0
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def _spawn_background_daemon(verbose: bool) -> int:
    from pyscrob.backends import ensure_platform_supported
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
        ensure_platform_supported()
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


def _normalize_help_argv(argv: Sequence[str]) -> list[str]:
    """Allow `-h`/`--help` before subcommands (e.g. `pyscrob -h config` -> `pyscrob config -h`)."""
    args = list(argv)
    end = args.index("--") if "--" in args else len(args)
    help_indices = {i for i in range(end) if args[i] in ("-h", "--help")}
    if not help_indices:
        return args
    filtered = [arg for i, arg in enumerate(args[:end]) if i not in help_indices]
    return [*filtered, "-h", *args[end:]]


def build_parser() -> argparse.ArgumentParser:
    fmt = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="pyscrob",
        description="A lightweight cross-platform Last.fm CLI scrobbler.",
        epilog=(
            "Tip: Run `pyscrob -h <command>` or `pyscrob <command> -h` for detailed help and examples.\n"
            "     Examples: pyscrob -h config, pyscrob -h players, pyscrob -h edit"
        ),
        formatter_class=fmt,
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
        "auth",
        parents=[verbose_parent],
        help="authenticate with Last.fm",
        description=(
            "Authorize pyscrob with your Last.fm account and save the permanent session key\n"
            "in pyscrob.db. Reads PYSCROB_API_KEY and PYSCROB_API_SECRET from the environment,\n"
            "reuses stored credentials, or prompts interactively.\n\n"
            "If the daemon is already running, restart it (`pyscrob stop && pyscrob start`)\n"
            "after re-authenticating."
        ),
        formatter_class=fmt,
    )
    auth.set_defaults(func=auth_cmd)

    start = subparsers.add_parser(
        "start",
        parents=[verbose_parent],
        help="start the background scrobbling daemon",
        description=(
            "Start the scrobbling daemon. By default, detaches into the background and writes\n"
            "logs to `daemon.log` in the data directory. Generates a default `config.toml`\n"
            "automatically if one does not exist yet."
        ),
        epilog=(
            "Examples:\n"
            "  pyscrob start           # run detached in the background\n"
            "  pyscrob start -f -v     # run in foreground with debug logging"
        ),
        formatter_class=fmt,
    )
    start.add_argument(
        "-f",
        "--foreground",
        action="store_true",
        help="run in the foreground instead of detaching into the background",
    )
    start.set_defaults(func=start_cmd)

    status = subparsers.add_parser(
        "status",
        parents=[verbose_parent],
        help="show current playback and daemon status",
        description=(
            "Query the running daemon via local IPC and display the active player, current\n"
            "track, scrobble threshold progress, Last.fm loved state, and local queue counts."
        ),
        formatter_class=fmt,
    )
    status.set_defaults(func=status_cmd)

    skip = subparsers.add_parser(
        "skip",
        parents=[verbose_parent],
        help="skip scrobbling the currently playing track",
        description=(
            "Suppress scrobbling for the currently active track. Only affects the current\n"
            "playback session."
        ),
        formatter_class=fmt,
    )
    skip.set_defaults(func=skip_cmd)

    edit = subparsers.add_parser(
        "edit",
        parents=[verbose_parent],
        help="edit metadata for the currently playing track",
        description=(
            "Live-edit metadata for the currently playing track and update Now Playing.\n"
            "Flags can be combined in a single command. Changing --artist also updates\n"
            "--album-artist unless -B/--album-artist is explicitly provided.\n"
            "Pass -s/--save to persist a case-insensitive rewrite rule for future plays."
        ),
        epilog=(
            "Examples:\n"
            '  pyscrob edit -a "Deftones" -t "Change (In the House of Flies)" -A "White Pony" -s\n'
            '  pyscrob edit -a "Crush 40" -B "SEGA SOUND TEAM"'
        ),
        formatter_class=fmt,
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
        description=(
            "Toggle the loved state of the currently playing track on Last.fm\n"
            "(loves it if unloved, unloves it if already loved)."
        ),
        formatter_class=fmt,
    )
    love.set_defaults(func=love_cmd)

    stop = subparsers.add_parser(
        "stop",
        parents=[verbose_parent],
        help="stop the running background daemon",
        description=(
            "Gracefully stop the running background daemon and flush any track that has\n"
            "already crossed the scrobble threshold."
        ),
        formatter_class=fmt,
    )
    stop.set_defaults(func=stop_cmd)

    players = subparsers.add_parser(
        "players",
        parents=[verbose_parent],
        help="list detected media players and manage whitelist/blacklist",
        description=(
            "Inspect media players discovered by pyscrob and control which ones are tracked.\n"
            "Running `pyscrob players` with no subcommand defaults to `list`.\n\n"
            "Modes:\n"
            "  whitelist (default)  Only scrobble players explicitly added with `allow`.\n"
            "  blacklist            Scrobble all players except those added with `ignore`.\n\n"
            "Modifying lists via CLI requires optional `pyscrob[config]` (`tomlkit`);\n"
            "restart the daemon afterward to apply changes."
        ),
        epilog=(
            "Examples:\n"
            "  pyscrob players\n"
            "  pyscrob players allow spotify_player\n"
            "  pyscrob players mode blacklist\n"
            "  pyscrob players ignore firefox"
        ),
        formatter_class=fmt,
    )
    players.set_defaults(func=players_cmd, players_action="list")
    players_sub = players.add_subparsers(dest="players_action")

    players_sub.add_parser(
        "list",
        parents=[verbose_parent],
        help="list detected and configured players",
        description="List all players seen by pyscrob or configured in config.toml and their status.",
        formatter_class=fmt,
    )
    players_mode = players_sub.add_parser(
        "mode",
        parents=[verbose_parent],
        help="set filtering mode (whitelist or blacklist)",
        description="Switch player filtering between `whitelist` (opt-in) and `blacklist` (opt-out).",
        formatter_class=fmt,
    )
    players_mode.add_argument("mode", choices=["whitelist", "blacklist"])
    for action_name, help_text, desc_text in (
        ("allow", "add a player to the whitelist", "Allow a media player to be scrobbled in whitelist mode."),
        ("disallow", "remove a player from the whitelist", "Remove a media player from the whitelist."),
        ("ignore", "add a player to the blacklist", "Ignore a media player in blacklist mode."),
        ("unignore", "remove a player from the blacklist", "Remove a media player from the blacklist."),
    ):
        sub = players_sub.add_parser(
            action_name,
            parents=[verbose_parent],
            help=help_text,
            description=desc_text,
            formatter_class=fmt,
        )
        sub.add_argument("player", help="player name (as shown by 'pyscrob players')")

    settable_keys_block = "\n".join(f"  {key}" for key in SETTABLE_KEYS)
    config = subparsers.add_parser(
        "config",
        parents=[verbose_parent],
        help="inspect, initialize, or edit config.toml settings",
        description=(
            "Inspect, create, or update declarative settings in `config.toml`.\n"
            "Running `pyscrob config` with no subcommand defaults to `show`.\n\n"
            "Sections in config.toml:\n"
            "  [players]     Whitelist/blacklist mode and allowed/ignored player lists.\n"
            "  [scrobbling]  Minimum track length, play percentage, and max delay cap.\n"
            "  [cleaning]    first_artist_only, YouTube parsing, and trailing tag filters.\n\n"
            "Editing via `config set` requires optional `pyscrob[config]` (`tomlkit`),\n"
            "or you can edit the file directly in any text editor."
        ),
        epilog=(
            "Examples:\n"
            "  pyscrob config\n"
            "  pyscrob config path\n"
            "  pyscrob config init\n"
            "  pyscrob config set cleaning.first_artist_only true\n"
            "  pyscrob config set scrobbling.threshold_percent 60\n\n"
            f"Settable keys:\n{settable_keys_block}"
        ),
        formatter_class=fmt,
    )
    config.set_defaults(func=config_cmd, config_action="show")
    config_sub = config.add_subparsers(dest="config_action")
    config_sub.add_parser(
        "show",
        parents=[verbose_parent],
        help="show effective settings",
        description="Print the config.toml path and all effective settings currently loaded.",
        formatter_class=fmt,
    )
    config_sub.add_parser(
        "path",
        parents=[verbose_parent],
        help="print path to config.toml",
        description="Print the resolved platform-specific path to config.toml.",
        formatter_class=fmt,
    )
    config_sub.add_parser(
        "init",
        parents=[verbose_parent],
        help="create a starter config.toml if missing",
        description="Write a commented default config.toml if one does not already exist.",
        formatter_class=fmt,
    )
    config_set = config_sub.add_parser(
        "set",
        parents=[verbose_parent],
        help="update a setting in config.toml (requires pyscrob[config])",
        description=(
            "Update a single scalar setting in config.toml and validate the result.\n"
            "Boolean keys accept true/false, yes/no, on/off, or 1/0.\n"
            "Restart the daemon afterward to apply changes."
        ),
        epilog=(
            f"Supported keys:\n{settable_keys_block}\n\n"
            "Examples:\n"
            "  pyscrob config set cleaning.first_artist_only true\n"
            "  pyscrob config set cleaning.strip_edition false\n"
            "  pyscrob config set scrobbling.threshold_percent 60"
        ),
        formatter_class=fmt,
    )
    config_set.add_argument("key", help="setting key (e.g. cleaning.first_artist_only)")
    config_set.add_argument("value", help="new value")

    watch = subparsers.add_parser(
        "watch",
        parents=[verbose_parent],
        help="debug: print live media player events to stdout",
        description=(
            "Connect directly to the OS media backend and stream raw player snapshots to\n"
            "stdout without scrobbling. Useful for debugging player metadata or discovering\n"
            "player names for `pyscrob players allow`."
        ),
        formatter_class=fmt,
    )
    watch.set_defaults(func=watch_cmd)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(_normalize_help_argv(raw_argv))
    configure_logging(args.verbose)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
