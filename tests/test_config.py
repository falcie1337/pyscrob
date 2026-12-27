import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pyscrob.config import (
    AppConfig,
    ConfigError,
    ConfigWriteUnavailableError,
    PlayerMode,
    ensure_default_config,
    load_config,
    set_config_value,
    update_player_list,
)
from pyscrob.processor import CleaningRules


class _FakeTomlkit:
    """Minimal pure-Python stand-in for tomlkit so CLI mutation logic is tested without it installed."""

    @staticmethod
    def table() -> dict[str, object]:
        return {}

    @staticmethod
    def parse(text: str) -> dict[str, object]:
        import tomllib

        return tomllib.loads(text)

    @staticmethod
    def dumps(doc: dict[str, object]) -> str:
        import json

        lines: list[str] = []
        for section, values in doc.items():
            lines.append(f"[{section}]")
            assert isinstance(values, dict)
            for k, v in values.items():
                lines.append(f"{k} = {json.dumps(v)}")
        return "\n".join(lines) + "\n"


class TestConfig(unittest.TestCase):
    def test_load_defaults_when_missing_and_init_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            cfg = load_config(path)
            self.assertEqual(cfg, AppConfig())
            self.assertEqual(cfg.players.mode, PlayerMode.WHITELIST)
            self.assertEqual(cfg.players.to_backend_filters(), (set(), None))
            self.assertEqual(cfg.scrobbling.min_track_duration_sec, 30.0)
            self.assertEqual(cfg.scrobbling.threshold_percent, 50.0)
            self.assertEqual(cfg.scrobbling.max_threshold_sec, 240.0)
            self.assertEqual(cfg.cleaning, CleaningRules())
            self.assertFalse(cfg.cleaning.first_artist_only)
            self.assertTrue(cfg.cleaning.parse_youtube)
            self.assertTrue(cfg.cleaning.strip_remastered)
            self.assertTrue(cfg.cleaning.strip_release_type)
            self.assertTrue(cfg.cleaning.strip_edition)
            self.assertTrue(cfg.cleaning.strip_explicit)

            created_path, created = ensure_default_config(path)
            self.assertEqual(created_path, path)
            self.assertTrue(created)
            self.assertEqual(load_config(path), AppConfig())

            # Calling ensure_default_config again must not overwrite existing user config
            path.write_text('[players]\nmode = "blacklist"\n', encoding="utf-8")
            _, created_again = ensure_default_config(path)
            self.assertFalse(created_again)
            self.assertEqual(load_config(path).players.mode, PlayerMode.BLACKLIST)

    def test_load_custom_config_normalizes_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                """
[players]
mode = "blacklist"
allowed = ["Spotify", " spotify ", ""]
ignored = ["Firefox", "firefox", "Chromium"]

[scrobbling]
min_track_duration_sec = 45
threshold_percent = 75
max_threshold_sec = 180

[cleaning]
first_artist_only = true
parse_youtube = false
strip_remastered = false
strip_release_type = true
strip_edition = false
strip_explicit = true
""",
                encoding="utf-8",
            )
            cfg = load_config(path)
            self.assertEqual(cfg.players.mode, PlayerMode.BLACKLIST)
            self.assertEqual(cfg.players.allowed, ("spotify",))
            self.assertEqual(cfg.players.ignored, ("firefox", "chromium"))
            self.assertEqual(cfg.players.to_backend_filters(), (None, {"firefox", "chromium"}))
            self.assertEqual(cfg.scrobbling.min_track_duration_sec, 45.0)
            self.assertEqual(cfg.scrobbling.threshold_percent, 75.0)
            self.assertEqual(cfg.scrobbling.max_threshold_sec, 180.0)
            self.assertEqual(
                cfg.cleaning,
                CleaningRules(
                    first_artist_only=True,
                    parse_youtube=False,
                    strip_remastered=False,
                    strip_release_type=True,
                    strip_edition=False,
                    strip_explicit=True,
                ),
            )

    def test_invalid_configs_raise_config_error(self) -> None:
        bad_payloads = [
            '[players]\nmode = "allowlist"\n',
            "[players]\nallowed = [123]\n",
            "[scrobbling]\nmin_track_duration_sec = -5\n",
            "[scrobbling]\nthreshold_percent = 0\n",
            "[scrobbling]\nthreshold_percent = 120\n",
            "[scrobbling]\nthreshold_percent = true\n",
            "[scrobbling]\nmax_threshold_sec = 0\n",
            '[cleaning]\nfirst_artist_only = "true"\n',
            "[cleaning]\nparse_youtube = 1\n",
            "[cleaning]\nstrip_remaster = false\n",
            "[unknown]\nx = 1\n",
            'cleaning = "bad"\n',
            "not valid toml = [",
        ]
        for idx, text in enumerate(bad_payloads):
            with self.subTest(case=idx), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "config.toml"
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config(path)

    def test_writes_fail_gracefully_without_tomlkit_after_generating_default_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            with patch.dict(sys.modules, {"tomlkit": None}):
                with self.assertRaises(ConfigWriteUnavailableError) as ctx:
                    set_config_value("scrobbling.threshold_percent", "60", path=path)

            # Default config.toml is still generated so the user can edit it manually
            self.assertTrue(path.exists())
            self.assertIn("pyscrob[config]", str(ctx.exception))
            self.assertIn(str(path), str(ctx.exception))

    def test_set_config_value_and_update_player_list_with_tomlkit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            with patch.dict(sys.modules, {"tomlkit": _FakeTomlkit()}):
                cfg = set_config_value("scrobbling.min_track_duration_sec", "40", path=path)
                self.assertEqual(cfg.scrobbling.min_track_duration_sec, 40.0)

                cfg = set_config_value("scrobbling.threshold_percent", "60", path=path)
                self.assertEqual(cfg.scrobbling.threshold_percent, 60.0)

                cfg = set_config_value("scrobbling.max_threshold_sec", "300", path=path)
                self.assertEqual(cfg.scrobbling.max_threshold_sec, 300.0)

                cfg = update_player_list("allowed", "Spotify_Player", add=True, path=path)
                cfg = update_player_list("allowed", "mpv", add=True, path=path)
                cfg = update_player_list("allowed", "spotify_player", add=True, path=path)
                self.assertEqual(cfg.players.allowed, ("spotify_player", "mpv"))

                cfg = update_player_list("allowed", "mpv", add=False, path=path)
                self.assertEqual(cfg.players.allowed, ("spotify_player",))

                # Invalid edit must fail without corrupting config.toml
                with self.assertRaises(ConfigError):
                    set_config_value("scrobbling.threshold_percent", "150", path=path)
                self.assertEqual(load_config(path).scrobbling.threshold_percent, 60.0)

                cfg = set_config_value("cleaning.first_artist_only", "true", path=path)
                self.assertTrue(cfg.cleaning.first_artist_only)
                cfg = set_config_value("cleaning.first_artist_only", "off", path=path)
                self.assertFalse(cfg.cleaning.first_artist_only)
                cfg = set_config_value("cleaning.strip_remastered", "yes", path=path)
                self.assertTrue(cfg.cleaning.strip_remastered)
                cfg = set_config_value("cleaning.strip_explicit", "false", path=path)
                self.assertFalse(cfg.cleaning.strip_explicit)

                with self.assertRaises(ConfigError):
                    set_config_value("cleaning.first_artist_only", "maybe", path=path)
                self.assertFalse(load_config(path).cleaning.first_artist_only)


if __name__ == "__main__":
    unittest.main()
