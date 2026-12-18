import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from pyscrob import cli
from pyscrob.models import PlaybackStatus, PlayerSnapshot, Track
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
