import os
import unittest
from pathlib import Path
from unittest.mock import patch

from pyscrob import paths


class TestPaths(unittest.TestCase):
    def test_linux_xdg_overrides(self) -> None:
        env = {
            "XDG_CONFIG_HOME": "/tmp/xdg_cfg",
            "XDG_DATA_HOME": "/tmp/xdg_data",
            "XDG_RUNTIME_DIR": "/run/user/1000",
        }
        with (
            patch("pyscrob.paths.sys.platform", "linux"),
            patch.dict(os.environ, env, clear=True),
            patch("pyscrob.paths.Path.home", side_effect=RuntimeError("should not be called")),
        ):
            self.assertEqual(paths.config_dir(), Path("/tmp/xdg_cfg/pyscrob"))
            self.assertEqual(paths.data_dir(), Path("/tmp/xdg_data/pyscrob"))
            self.assertEqual(paths.runtime_dir(), Path("/run/user/1000/pyscrob"))

    def test_linux_defaults_without_xdg(self) -> None:
        fake_home = Path("/tmp/fakehome")
        with (
            patch("pyscrob.paths.sys.platform", "linux"),
            patch.dict(os.environ, {}, clear=True),
            patch("pyscrob.paths.Path.home", return_value=fake_home),
        ):
            self.assertEqual(paths.config_dir(), fake_home / ".config" / "pyscrob")
            self.assertEqual(paths.data_dir(), fake_home / ".local" / "share" / "pyscrob")
            # Falls back to data_dir() when XDG_RUNTIME_DIR is unset
            self.assertEqual(paths.runtime_dir(), fake_home / ".local" / "share" / "pyscrob")

    def test_windows_paths(self) -> None:
        env = {
            "APPDATA": "/fake/AppData/Roaming",
            "LOCALAPPDATA": "/fake/AppData/Local",
            "XDG_RUNTIME_DIR": "/should/be/ignored",
        }
        with (
            patch("pyscrob.paths.sys.platform", "win32"),
            patch.dict(os.environ, env, clear=True),
            patch("pyscrob.paths.Path.home", side_effect=RuntimeError("should not be called")),
        ):
            self.assertEqual(paths.config_dir(), Path("/fake/AppData/Roaming/pyscrob"))
            self.assertEqual(paths.data_dir(), Path("/fake/AppData/Local/pyscrob"))
            self.assertEqual(paths.runtime_dir(), Path("/fake/AppData/Local/pyscrob"))

    def test_macos_paths(self) -> None:
        fake_home = Path("/Users/tester")
        with (
            patch("pyscrob.paths.sys.platform", "darwin"),
            patch.dict(os.environ, {}, clear=True),
            patch("pyscrob.paths.Path.home", return_value=fake_home),
        ):
            expected = fake_home / "Library" / "Application Support" / "pyscrob"
            self.assertEqual(paths.config_dir(), expected)
            self.assertEqual(paths.data_dir(), expected)
            self.assertEqual(paths.runtime_dir(), expected)

    def test_restrict_permissions_only_runs_chmod_on_posix(self) -> None:
        target = Path("/tmp/pyscrob.db")

        with patch("pyscrob.paths.sys.platform", "linux"), patch("pyscrob.paths.os.chmod") as mock_chmod:
            paths.restrict_permissions(target)
            mock_chmod.assert_called_once_with(target, 0o600)

        with patch("pyscrob.paths.sys.platform", "win32"), patch("pyscrob.paths.os.chmod") as mock_chmod:
            paths.restrict_permissions(target)
            mock_chmod.assert_not_called()


if __name__ == "__main__":
    unittest.main()

