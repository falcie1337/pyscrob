import asyncio
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from pyscrob.backends import create_backend, ensure_platform_supported, is_platform_supported
from pyscrob.models import PlayerSnapshot


class TestCreateBackend(unittest.TestCase):
    def test_linux_dispatches_to_mpris_backend_with_filters(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        fake_instance = MagicMock()
        fake_mpris_cls = MagicMock(return_value=fake_instance)
        fake_mpris_mod = types.ModuleType("pyscrob.backends.mpris")
        setattr(fake_mpris_mod, "MprisBackend", fake_mpris_cls)

        on_seen = MagicMock()
        with (
            patch("pyscrob.backends.sys.platform", "linux"),
            patch.dict(sys.modules, {"pyscrob.backends.mpris": fake_mpris_mod}),
        ):
            self.assertTrue(is_platform_supported())
            ensure_platform_supported()
            backend = create_backend(
                queue,
                allowed_players={"Spotify", "MPV"},
                ignored_players={"VLC"},
                on_player_seen=on_seen,
            )

        self.assertIs(backend, fake_instance)
        fake_mpris_cls.assert_called_once_with(
            queue=queue,
            allowed_players={"Spotify", "MPV"},
            ignored_players={"VLC"},
            on_player_seen=on_seen,
        )

    def test_unsupported_platforms_raise_not_implemented(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        for platform in ("win32", "darwin"):
            with self.subTest(platform=platform), patch("pyscrob.backends.sys.platform", platform):
                self.assertFalse(is_platform_supported())
                with self.assertRaises(NotImplementedError):
                    ensure_platform_supported()
                with self.assertRaises(NotImplementedError):
                    create_backend(queue)


if __name__ == "__main__":
    unittest.main()
