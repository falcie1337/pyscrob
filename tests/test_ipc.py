import asyncio
import json
import os
import socket
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from pyscrob.ipc import (
    SOCKET_FILENAME,
    TCP_META_FILENAME,
    DaemonAlreadyRunningError,
    DaemonNotRunningError,
    IpcCommandError,
    IpcError,
    IpcServer,
    send_ipc_command,
)


async def _echo_handler(cmd: str, args: dict[str, Any]) -> dict[str, Any]:
    if cmd == "fail":
        raise IpcCommandError("rejected by handler")
    return {"echo_cmd": cmd, "echo_args": args}


class TestIpcTcpTransport(unittest.IsolatedAsyncioTestCase):
    async def test_round_trip_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            server = IpcServer(_echo_handler, runtime_path=runtime, transport="tcp")
            async with server:
                meta_path = runtime / TCP_META_FILENAME
                self.assertTrue(meta_path.exists())

                res = await send_ipc_command(
                    "ping",
                    {"x": 42},
                    runtime_path=runtime,
                    transport="tcp",
                )
                self.assertEqual(res, {"echo_cmd": "ping", "echo_args": {"x": 42}})

                with self.assertRaisesRegex(IpcCommandError, "rejected by handler"):
                    await send_ipc_command("fail", runtime_path=runtime, transport="tcp")

            self.assertFalse((runtime / TCP_META_FILENAME).exists())

    async def test_tcp_rejects_invalid_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            server = IpcServer(_echo_handler, runtime_path=runtime, transport="tcp")
            async with server:
                meta = json.loads((runtime / TCP_META_FILENAME).read_text(encoding="utf-8"))
                reader, writer = await asyncio.open_connection(meta["host"], meta["port"])
                try:
                    writer.write(b'{"cmd":"ping","args":{},"token":"wrong-token"}\n')
                    await writer.drain()
                    resp = json.loads((await reader.readline()).decode("utf-8"))
                finally:
                    writer.close()
                    await writer.wait_closed()

                self.assertFalse(resp["ok"])
                self.assertIn("Unauthorized", resp["error"])

    async def test_duplicate_server_rejected_and_stale_metadata_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            # Find an unused closed port to simulate a crashed daemon's stale metadata
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", 0))
                dead_port = probe.getsockname()[1]

            (runtime / TCP_META_FILENAME).write_text(
                json.dumps({"host": "127.0.0.1", "port": dead_port, "token": "stale"}),
                encoding="utf-8",
            )

            # Starting server should overwrite stale metadata cleanly
            s1 = IpcServer(_echo_handler, runtime_path=runtime, transport="tcp")
            async with s1:
                # Second live server must fail fast
                s2 = IpcServer(_echo_handler, runtime_path=runtime, transport="tcp")
                with self.assertRaises(DaemonAlreadyRunningError):
                    await s2.start()

    async def test_send_raises_not_running_when_endpoint_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DaemonNotRunningError):
                await send_ipc_command("status", runtime_path=Path(tmp), transport="tcp")

    async def test_mid_request_disconnect_and_timeout_raise_ipc_error(self) -> None:
        async def drop_connection(
            _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.close()
            await writer.wait_closed()

        release_hang = asyncio.Event()

        async def hang_connection(
            _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                await release_hang.wait()
            finally:
                writer.close()
                await writer.wait_closed()

        for label, handler, timeout in (
            ("disconnect", drop_connection, 1.0),
            ("timeout", hang_connection, 0.05),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                runtime = Path(tmp)
                srv = await asyncio.start_server(handler, host="127.0.0.1", port=0)
                port = srv.sockets[0].getsockname()[1]
                (runtime / TCP_META_FILENAME).write_text(
                    json.dumps({"host": "127.0.0.1", "port": port, "token": "t"}),
                    encoding="utf-8",
                )
                try:
                    with self.assertRaises(IpcError):
                        await send_ipc_command(
                            "status",
                            runtime_path=runtime,
                            transport="tcp",
                            timeout=timeout,
                        )
                finally:
                    release_hang.set()
                    srv.close()
                    await srv.wait_closed()


@unittest.skipIf(sys.platform == "win32", "Unix domain sockets are POSIX-only")
class TestIpcUnixTransport(unittest.IsolatedAsyncioTestCase):
    async def test_unix_socket_round_trip_permissions_and_duplicate_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            sock_path = runtime / SOCKET_FILENAME

            # Create a stale file at the socket path -> server should replace it
            sock_path.write_text("stale", encoding="utf-8")

            s1 = IpcServer(_echo_handler, runtime_path=runtime, transport="unix")
            async with s1:
                self.assertTrue(sock_path.exists())
                mode = stat.S_IMODE(os.stat(sock_path).st_mode)
                self.assertEqual(mode, 0o600)

                res = await send_ipc_command(
                    "status",
                    runtime_path=runtime,
                    transport="unix",
                )
                self.assertEqual(res, {"echo_cmd": "status", "echo_args": {}})

                s2 = IpcServer(_echo_handler, runtime_path=runtime, transport="unix")
                with self.assertRaises(DaemonAlreadyRunningError):
                    await s2.start()

            self.assertFalse(sock_path.exists())
            with self.assertRaises(DaemonNotRunningError):
                await send_ipc_command("status", runtime_path=runtime, transport="unix")


if __name__ == "__main__":
    unittest.main()
