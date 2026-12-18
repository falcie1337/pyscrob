import asyncio
import unittest
from unittest.mock import patch

from pyscrob.backends import create_backend
from pyscrob.backends.mpris import MprisBackend
from pyscrob.models import PlayerSnapshot

class TestCreateBackend(unittest.TestCase):
    def test_linux_returns_mpris_backend_with_normalized_filters(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        with patch("pyscrob.backends.sys.platform", "linux"):
            backend = create_backend(
                    queue,
                    allowed_players={"Spotify", "MPV"},
                    ignored_players={"VLC"},
                    )
        
        self.assertIsInstance(backend, MprisBackend)
        assert isinstance(backend, MprisBackend)
        self.assertEqual(backend.allowed_players, {"spotify", "mpv"})
        self.assertEqual(backend.ignored_players, {"vlc"})

    def test_unsupported_platforms_raise_not_implemented(self) -> None:
        queue: asyncio.Queue[PlayerSnapshot] = asyncio.Queue()
        for platform in ("win32", "darwin"):
            with self.subTest(platform=platform), patch("pyscrob.backends.sys.platform", platform):
                with self.assertRaises(NotImplementedError):
                    create_backend(queue)


if __name__ == "__main__":
    unittest.main()

