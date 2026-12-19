import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import pylast

from pyscrob import cli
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
            ("daemon", cli.daemon_cmd),
            ("status", cli.status_cmd),
            ("watch", cli.watch_cmd),
        ):
            with self.subTest(command=cmd):
                args = parser.parse_args(["-v", cmd])
                self.assertTrue(args.verbose)
                self.assertEqual(args.command, cmd)
                self.assertIs(args.func, expected_func)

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

    def test_daemon_cmd_reports_missing_auth_and_unsupported_platform(self) -> None:
        from pyscrob.daemon import DaemonConfigError

        args = cli.build_parser().parse_args(["daemon"])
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
                    exit_code = cli.daemon_cmd(args)

                self.assertEqual(exit_code, 1)
                self.assertIn(expected, stderr.getvalue())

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
