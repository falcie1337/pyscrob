import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import pylast

from pyscrob import cli
from pyscrob.config import AppConfig, ConfigWriteUnavailableError, PlayerMode, PlayersConfig
from pyscrob.ipc import DaemonNotRunningError
from pyscrob.models import PlaybackStatus, PlayerSnapshot, SettingKey, Track
from pyscrob.storage import Storage


class TestCli(unittest.TestCase):
    def test_format_snapshot_with_and_without_track(self) -> None:
        with_track = PlayerSnapshot(
            player_name="mpv",
            source_id="src-mpv",
            status=PlaybackStatus.PLAYING,
            track=Track(artist="Deftones", title="Digital Bath", duration_sec=255.0),
        )
        self.assertEqual(
            cli._format_snapshot(with_track),
            "[mpv] Playing | Deftones - Digital Bath (4:15)",
        )

        without_track = PlayerSnapshot(
            player_name="mpv",
            source_id="src-mpv",
            status=PlaybackStatus.STOPPED,
            track=None,
        )
        self.assertEqual(
            cli._format_snapshot(without_track),
            "[mpv] Stopped | (no track)",
        )

    def test_build_parser_wires_all_subcommands(self) -> None:
        parser = cli.build_parser()
        for cmd, expected_func in (
            ("auth", cli.auth_cmd),
            ("start", cli.start_cmd),
            ("status", cli.status_cmd),
            ("skip", cli.skip_cmd),
            ("edit", cli.edit_cmd),
            ("love", cli.love_cmd),
            ("stop", cli.stop_cmd),
            ("players", cli.players_cmd),
            ("config", cli.config_cmd),
            ("watch", cli.watch_cmd),
        ):
            with self.subTest(command=cmd):
                before = parser.parse_args(["-v", cmd])
                self.assertTrue(before.verbose)
                self.assertEqual(before.command, cmd)
                self.assertIs(before.func, expected_func)

                after = parser.parse_args([cmd, "--verbose"])
                self.assertTrue(after.verbose)
                self.assertEqual(after.command, cmd)

                default = parser.parse_args([cmd])
                self.assertFalse(default.verbose)

        edit_args = parser.parse_args(
            ["edit", "--artist", "Deftones", "--title", "Change", "--album", "White Pony", "--save"]
        )
        self.assertEqual(edit_args.artist, "Deftones")
        self.assertEqual(edit_args.title, "Change")
        self.assertEqual(edit_args.album, "White Pony")
        self.assertTrue(edit_args.save)

        short_edit = parser.parse_args(
            [
                "edit",
                "-a",
                "Crush 40",
                "-t",
                "Open Your Heart",
                "-A",
                "SA OST",
                "-B",
                "SEGA SOUND TEAM",
                "-s",
            ]
        )
        self.assertEqual(short_edit.artist, "Crush 40")
        self.assertEqual(short_edit.title, "Open Your Heart")
        self.assertEqual(short_edit.album, "SA OST")
        self.assertEqual(short_edit.album_artist, "SEGA SOUND TEAM")
        self.assertTrue(short_edit.save)

    def test_format_status_active_idle_and_auth_warning(self) -> None:
        active_out = cli._format_status(
            {
                "active": {
                    "player_name": "mpv",
                    "status": "Playing",
                    "artist": "Deftones",
                    "title": "Digital Bath",
                    "elapsed_sec": 75.0,
                    "threshold_sec": 127.5,
                    "scrobbled": False,
                    "skipped": True,
                    "loved": True,
                },
                "stats": {"total_sent": 10, "pending": 2},
                "auth_failed": True,
            }
        )
        self.assertIn("[mpv] Playing | Deftones - Digital Bath", active_out)
        self.assertIn("1:15 / 2:07 threshold [skipped] | Loved: yes", active_out)
        self.assertIn("2 pending | 10 sent", active_out)
        self.assertIn("Last.fm auth failed", active_out)

        not_loved_out = cli._format_status(
            {
                "active": {
                    "player_name": "mpv",
                    "status": "Playing",
                    "artist": "Tool",
                    "title": "Schism",
                    "elapsed_sec": 10.0,
                    "threshold_sec": 200.0,
                    "scrobbled": False,
                    "skipped": False,
                    "loved": False,
                },
                "stats": {"total_sent": 0, "pending": 0},
                "auth_failed": False,
            }
        )
        self.assertIn("Loved: no", not_loved_out)

        idle_out = cli._format_status(
            {"active": None, "stats": {"total_sent": 3, "pending": 0}, "auth_failed": False}
        )
        self.assertIn("idle (no active player)", idle_out)
        self.assertIn("0 pending | 3 sent", idle_out)

    def test_ipc_cli_commands_and_not_running_error(self) -> None:
        parser = cli.build_parser()

        # edit without any metadata flags rejects locally without IPC
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(cli.edit_cmd(parser.parse_args(["edit"])), 1)
        self.assertIn("--artist", stderr.getvalue())

        # status / skip / edit / love / unlove / stop happy paths
        for argv, payload, expected_text in (
            (
                ["status"],
                {"active": None, "stats": {"total_sent": 5, "pending": 1}, "auth_failed": False},
                "1 pending | 5 sent",
            ),
            (["skip"], {"artist": "Tool", "title": "Schism"}, "Skipped scrobble: Tool - Schism"),
            (
                ["edit", "--title", "Fixed", "--save"],
                {"artist": "Tool", "title": "Fixed", "album_artist": "Tool", "saved": True},
                "Updated track: Tool - Fixed (saved rule)",
            ),
            (
                ["edit", "-a", "Crush 40", "-B", "SEGA SOUND TEAM"],
                {
                    "artist": "Crush 40",
                    "title": "Open Your Heart",
                    "album_artist": "SEGA SOUND TEAM",
                    "saved": False,
                },
                "Updated track: Crush 40 - Open Your Heart [album artist: SEGA SOUND TEAM]",
            ),
            (
                ["love"],
                {"artist": "Tool", "title": "Schism", "loved": True},
                "Loved on Last.fm: Tool - Schism",
            ),
            (
                ["love"],
                {"artist": "Tool", "title": "Schism", "loved": False},
                "Unloved on Last.fm: Tool - Schism",
            ),
            (["stop"], {"stopping": True}, "Stopping pyscrob daemon."),
        ):
            with self.subTest(argv=argv):
                stdout = io.StringIO()
                args = parser.parse_args(argv)
                with (
                    patch("pyscrob.cli.send_ipc_command", return_value=payload),
                    redirect_stdout(stdout),
                ):
                    self.assertEqual(args.func(args), 0)
                self.assertIn(expected_text, stdout.getvalue())

        # DaemonNotRunningError yields exit code 1 with clean stderr
        stderr = io.StringIO()
        with (
            patch("pyscrob.cli.send_ipc_command", side_effect=DaemonNotRunningError("not running")),
            redirect_stderr(stderr),
        ):
            self.assertEqual(cli.status_cmd(parser.parse_args(["status"])), 1)
        self.assertIn("not running", stderr.getvalue())

    def test_auth_cmd_rejects_empty_credentials(self) -> None:
        mem_db = Storage(":memory:")
        stderr = io.StringIO()
        args = cli.build_parser().parse_args(["auth"])
        with (
            patch("pyscrob.storage.Storage", return_value=mem_db),
            patch.dict(os.environ, {}, clear=True),
            patch("builtins.input", return_value="   "),
            patch("pyscrob.cli.getpass.getpass", return_value=""),
            redirect_stderr(stderr),
        ):
            exit_code = cli.auth_cmd(args)

        self.assertEqual(exit_code, 1)
        self.assertIn("required", stderr.getvalue())

    def test_auth_cmd_success_persists_credentials_and_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pyscrob.db"
            fake_flow = MagicMock()
            fake_flow.auth_url = "https://www.last.fm/api/auth/?token=abc"
            fake_flow.fetch_session_key.return_value = "perm-session-key"

            stdout = io.StringIO()
            args = cli.build_parser().parse_args(["auth"])
            env = {"PYSCROB_API_KEY": "my-key", "PYSCROB_API_SECRET": "my-secret"}
            with (
                patch("pyscrob.storage.Storage", side_effect=lambda: Storage(db_path)),
                patch("pyscrob.scrobbler.WebAuthFlow", return_value=fake_flow) as mock_flow_cls,
                patch("pyscrob.cli.webbrowser.open") as mock_open,
                patch("builtins.input", return_value=""),
                patch.dict(os.environ, env, clear=True),
                redirect_stdout(stdout),
            ):
                exit_code = cli.auth_cmd(args)

            self.assertEqual(exit_code, 0)
            mock_flow_cls.assert_called_once_with("my-key", "my-secret")
            mock_open.assert_called_once_with(fake_flow.auth_url)
            self.assertIn("Authenticated!", stdout.getvalue())

            with Storage(db_path) as check_db:
                self.assertEqual(check_db.get_kv(SettingKey.LASTFM_API_KEY), "my-key")
                self.assertEqual(check_db.get_kv(SettingKey.LASTFM_API_SECRET), "my-secret")
                self.assertEqual(check_db.get_kv(SettingKey.LASTFM_SESSION_KEY), "perm-session-key")

    def test_auth_cmd_handles_rejected_authorization_invalid_key_and_network_error(self) -> None:
        cases = [
            (
                "rejected_token",
                None,
                pylast.WSError(None, "14", "This token has not been authorized"),
                "not approved or expired",
            ),
            (
                "invalid_api_key",
                pylast.WSError(None, "10", "Invalid API key"),
                None,
                "rejected your API credentials",
            ),
            (
                "network_error",
                None,
                pylast.NetworkError(None, "connection refused"),
                "network error",
            ),
        ]

        for label, init_exc, fetch_exc, expected_msg in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "pyscrob.db"
                fake_flow = MagicMock()
                fake_flow.auth_url = "https://www.last.fm/api/auth/?token=xyz"
                if fetch_exc is not None:
                    fake_flow.fetch_session_key.side_effect = fetch_exc

                flow_kwargs = (
                    {"side_effect": init_exc}
                    if init_exc is not None
                    else {"return_value": fake_flow}
                )

                stderr = io.StringIO()
                stdout = io.StringIO()
                args = cli.build_parser().parse_args(["auth"])
                env = {"PYSCROB_API_KEY": "bad-key", "PYSCROB_API_SECRET": "bad-secret"}
                with (
                    patch("pyscrob.storage.Storage", side_effect=lambda: Storage(db_path)),
                    patch("pyscrob.scrobbler.WebAuthFlow", **flow_kwargs),
                    patch("pyscrob.cli.webbrowser.open"),
                    patch("builtins.input", return_value=""),
                    patch.dict(os.environ, env, clear=True),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    exit_code = cli.auth_cmd(args)

                self.assertEqual(exit_code, 1)
                self.assertIn(expected_msg, stderr.getvalue())
                # Nothing should be persisted when auth fails
                with Storage(db_path) as check_db:
                    self.assertIsNone(check_db.get_kv(SettingKey.LASTFM_API_KEY))
                    self.assertIsNone(check_db.get_kv(SettingKey.LASTFM_API_SECRET))
                    self.assertIsNone(check_db.get_kv(SettingKey.LASTFM_SESSION_KEY))

    def test_start_cmd_foreground_reports_missing_auth_and_unsupported_platform(self) -> None:
        from pyscrob.daemon import DaemonConfigError

        args = cli.build_parser().parse_args(["start", "--foreground"])
        self.assertTrue(args.foreground)
        for exc, expected in (
            (DaemonConfigError("Run 'pyscrob auth' first."), "pyscrob auth"),
            (NotImplementedError("No media backend implemented"), "No media backend"),
        ):
            with self.subTest(exc=type(exc).__name__):
                stderr = io.StringIO()
                with (
                    patch("pyscrob.daemon.run_daemon", side_effect=exc),
                    redirect_stderr(stderr),
                ):
                    exit_code = cli.start_cmd(args)

                self.assertEqual(exit_code, 1)
                self.assertIn(expected, stderr.getvalue())

    def test_start_cmd_background_spawns_detached_process_and_checks_readiness(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(["-v", "start"])
        self.assertFalse(args.foreground)

        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp) / "pyscrob"
            db_path = data_path / "pyscrob.db"
            with Storage(db_path) as db:
                db.set_kv(SettingKey.LASTFM_API_KEY, "k")
                db.set_kv(SettingKey.LASTFM_API_SECRET, "s")
                db.set_kv(SettingKey.LASTFM_SESSION_KEY, "sk")

            fake_proc = MagicMock()
            fake_proc.pid = 4242
            fake_proc.poll.return_value = None
            stdout = io.StringIO()

            with (
                patch("pyscrob.cli._is_daemon_running", return_value=False),
                patch("pyscrob.cli.ensure_default_config", return_value=(data_path / "config.toml", True)),
                patch("pyscrob.cli.load_config", return_value=AppConfig()),
                patch("pyscrob.storage.Storage", side_effect=lambda: Storage(db_path)),
                patch("pyscrob.backends.ensure_platform_supported"),
                patch("pyscrob.cli.data_dir", return_value=data_path),
                patch("pyscrob.cli.subprocess.Popen", return_value=fake_proc) as mock_popen,
                patch("pyscrob.cli._wait_for_daemon_ready", return_value=(True, None)),
                redirect_stdout(stdout),
            ):
                exit_code = cli.start_cmd(args)

            self.assertEqual(exit_code, 0)
            spawned_cmd = mock_popen.call_args.args[0]
            self.assertEqual(spawned_cmd[-4:], ["pyscrob.cli", "-v", "start", "--foreground"])
            self.assertIn("PID 4242", stdout.getvalue())
            self.assertIn("daemon.log", stdout.getvalue())
            self.assertIn("Whitelist mode is active", stdout.getvalue())
            self.assertTrue((data_path / "daemon.log").exists())

    def test_start_cmd_background_rejects_already_running_and_early_exit(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(["start"])

        stderr = io.StringIO()
        with (
            patch("pyscrob.cli._is_daemon_running", return_value=True),
            patch("pyscrob.cli.subprocess.Popen") as mock_popen,
            redirect_stderr(stderr),
        ):
            self.assertEqual(cli.start_cmd(args), 1)
        mock_popen.assert_not_called()
        self.assertIn("already running", stderr.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp) / "pyscrob"
            db_path = data_path / "pyscrob.db"
            with Storage(db_path) as db:
                db.set_kv(SettingKey.LASTFM_API_KEY, "k")
                db.set_kv(SettingKey.LASTFM_API_SECRET, "s")
                db.set_kv(SettingKey.LASTFM_SESSION_KEY, "sk")

            fake_proc = MagicMock()
            fake_proc.pid = 9999
            stderr = io.StringIO()
            with (
                patch("pyscrob.cli._is_daemon_running", return_value=False),
                patch("pyscrob.cli.ensure_default_config", return_value=(data_path / "config.toml", False)),
                patch("pyscrob.cli.load_config", return_value=AppConfig()),
                patch("pyscrob.storage.Storage", side_effect=lambda: Storage(db_path)),
                patch("pyscrob.backends.ensure_platform_supported"),
                patch("pyscrob.cli.data_dir", return_value=data_path),
                patch("pyscrob.cli.subprocess.Popen", return_value=fake_proc),
                patch("pyscrob.cli._wait_for_daemon_ready", return_value=(False, 1)),
                redirect_stderr(stderr),
            ):
                self.assertEqual(cli.start_cmd(args), 1)
            self.assertIn("failed to start", stderr.getvalue())
            self.assertIn("daemon.log", stderr.getvalue())

    def test_players_and_config_cli_commands(self) -> None:
        parser = cli.build_parser()

        # players list merges seen players with config whitelist status
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pyscrob.db"
            with Storage(db_path) as db:
                db.record_seen_player("spotify_player")
                db.record_seen_player("firefox")

            cfg = AppConfig(players=PlayersConfig(mode=PlayerMode.WHITELIST, allowed=("spotify_player",)))
            stdout = io.StringIO()
            with (
                patch("pyscrob.cli.load_config", return_value=cfg),
                patch("pyscrob.storage.Storage", side_effect=lambda: Storage(db_path)),
                redirect_stdout(stdout),
            ):
                self.assertEqual(cli.players_cmd(parser.parse_args(["players"])), 0)

            out = stdout.getvalue()
            self.assertIn("Player mode: whitelist", out)
            self.assertIn("[x] spotify_player (allowed, seen)", out)
            self.assertIn("[ ] firefox (not allowed, seen)", out)

        # config init + show work without tomlkit; config set surfaces helpful error when missing
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            stdout = io.StringIO()
            with (
                patch("pyscrob.cli.config_path", return_value=cfg_file),
                patch("pyscrob.cli.ensure_default_config", return_value=(cfg_file, True)),
                redirect_stdout(stdout),
            ):
                self.assertEqual(cli.config_cmd(parser.parse_args(["config", "init"])), 0)
            self.assertIn("Created default config", stdout.getvalue())

            stdout = io.StringIO()
            with (
                patch("pyscrob.cli.config_path", return_value=cfg_file),
                patch("pyscrob.cli.load_config", return_value=AppConfig()),
                redirect_stdout(stdout),
            ):
                self.assertEqual(cli.config_cmd(parser.parse_args(["config", "show"])), 0)
            show_out = stdout.getvalue()
            self.assertIn("[cleaning]", show_out)
            self.assertIn("first_artist_only  = false", show_out)
            self.assertIn("parse_youtube      = true", show_out)
            self.assertIn("strip_remastered   = true", show_out)
            self.assertIn("strip_release_type = true", show_out)
            self.assertIn("strip_edition      = true", show_out)
            self.assertIn("strip_explicit     = true", show_out)

            stderr = io.StringIO()
            with (
                patch(
                    "pyscrob.cli.set_config_value",
                    side_effect=ConfigWriteUnavailableError("install pyscrob[config]"),
                ),
                redirect_stderr(stderr),
            ):
                self.assertEqual(
                    cli.config_cmd(parser.parse_args(["config", "set", "scrobbling.threshold_percent", "60"])),
                    1,
                )
            self.assertIn("pyscrob[config]", stderr.getvalue())

    def test_help_flag_works_before_and_between_subcommands(self) -> None:
        self.assertEqual(cli._normalize_help_argv(["-h", "config"]), ["config", "-h"])
        self.assertEqual(cli._normalize_help_argv(["--help", "config", "set"]), ["config", "set", "-h"])
        self.assertEqual(cli._normalize_help_argv(["config", "-h", "set"]), ["config", "set", "-h"])
        self.assertEqual(
            cli._normalize_help_argv(["edit", "-t", "--", "-h"]),
            ["edit", "-t", "--", "-h"],
        )

        for argv, expected_snippets in (
            (["-h"], ["pyscrob -h <command>", "config", "players"]),
            (["-h", "config"], ["usage: pyscrob config", "Sections in config.toml:", "cleaning.first_artist_only"]),
            (["-h", "config", "set"], ["usage: pyscrob config set", "Supported keys:", "cleaning.first_artist_only"]),
            (["config", "-h", "set"], ["usage: pyscrob config set", "Supported keys:"]),
            (["-h", "players"], ["usage: pyscrob players", "whitelist (default)", "blacklist"]),
        ):
            with self.subTest(argv=argv):
                stdout = io.StringIO()
                with redirect_stdout(stdout), self.assertRaises(SystemExit) as ctx:
                    cli.main(argv)
                self.assertEqual(ctx.exception.code, 0)
                output = stdout.getvalue()
                for snippet in expected_snippets:
                    self.assertIn(snippet, output)

    def test_main_handles_keyboard_interrupt_cleanly(self) -> None:
        stdout = io.StringIO()
        with (
            patch("pyscrob.cli.configure_logging"),
            patch("pyscrob.cli.watch_cmd", side_effect=KeyboardInterrupt),
            redirect_stdout(stdout),
        ):
            exit_code = cli.main(["watch"])

        self.assertEqual(exit_code, 130)
        self.assertIn("Stopped.", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
