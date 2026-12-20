from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal, Self

from pyscrob.paths import restrict_permissions, runtime_dir

log = logging.getLogger(__name__)

SOCKET_FILENAME = "daemon.sock"
TCP_META_FILENAME = "daemon.json"
MAX_MESSAGE_BYTES = 65_536
DEFAULT_TIMEOUT_SEC = 5.0

TransportKind = Literal["unix", "tcp"]
CommandHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class IpcError(RuntimeError):
    """Base error for daemon IPC transport and protocol failures."""


class DaemonAlreadyRunningError(IpcError):
    """Raised when starting an IPC server while another daemon is already listening."""


class DaemonNotRunningError(IpcError):
    """Raised when a CLI command cannot reach a running daemon."""


class IpcCommandError(IpcError):
    """Raised when the running daemon rejects a command (e.g. no active track)."""


def default_transport() -> TransportKind:
    """Use Unix domain sockets on POSIX and authenticated loopback TCP on Windows."""
    return "tcp" if sys.platform == "win32" else "unix"


def _encode_message(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


async def _read_message(reader: asyncio.StreamReader) -> dict[str, Any]:
    raw = await reader.readline()
    if not raw:
        raise IpcError("Connection closed before receiving a complete message.")
    if len(raw) > MAX_MESSAGE_BYTES:
        raise IpcError("IPC message exceeded maximum allowed size.")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IpcError(f"Malformed JSON IPC message: {exc}") from exc
    if not isinstance(parsed, dict):
        raise IpcError("IPC message must be a JSON object.")
    return parsed


async def _is_unix_endpoint_alive(sock_path: Path) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(sock_path)), timeout=1.0)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


async def _is_tcp_endpoint_alive(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=1.0)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


def _read_tcp_metadata(meta_path: Path) -> tuple[str, int, str]:
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DaemonNotRunningError("pyscrob daemon is not running.") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise IpcError(f"Invalid daemon endpoint file {meta_path}: {exc}") from exc

    host = raw.get("host")
    port = raw.get("port")
    token = raw.get("token")
    if not isinstance(host, str) or not isinstance(port, int) or not isinstance(token, str):
        raise IpcError(f"Incomplete daemon endpoint metadata in {meta_path}.")
    return host, port, token


class IpcServer:
    """Transport-agnostic local IPC server dispatching JSON commands to a handler."""

    def __init__(
        self,
        handler: CommandHandler,
        *,
        runtime_path: Path | None = None,
        transport: TransportKind | None = None,
    ) -> None:
        self._handler = handler
        self._runtime_path = runtime_path
        self._transport: TransportKind = transport or default_transport()
        self._server: asyncio.AbstractServer | None = None
        self._endpoint_path: Path | None = None
        self._token: str | None = None

    @property
    def transport(self) -> TransportKind:
        return self._transport

    @property
    def endpoint_path(self) -> Path | None:
        return self._endpoint_path

    async def __aenter__(self) -> Self:
        try:
            await self.start()
        except BaseException:
            await self.stop()
            raise
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        await self.stop()

    async def start(self) -> None:
        base_dir = self._runtime_path if self._runtime_path is not None else runtime_dir()
        base_dir.mkdir(parents=True, exist_ok=True)

        if self._transport == "unix":
            await self._start_unix(base_dir / SOCKET_FILENAME)
        else:
            await self._start_tcp(base_dir / TCP_META_FILENAME)

    async def _start_unix(self, sock_path: Path) -> None:
        if sock_path.exists():
            if await _is_unix_endpoint_alive(sock_path):
                raise DaemonAlreadyRunningError(
                    f"pyscrob daemon is already running (socket: {sock_path})."
                )
            with contextlib.suppress(FileNotFoundError):
                sock_path.unlink()

        self._server = await asyncio.start_unix_server(
            self._handle_connection,
            path=str(sock_path),
            limit=MAX_MESSAGE_BYTES,
        )
        restrict_permissions(sock_path)
        self._endpoint_path = sock_path
        log.debug("IPC listening on Unix socket: %s", sock_path)

    async def _start_tcp(self, meta_path: Path) -> None:
        if meta_path.exists():
            try:
                host, port, _ = _read_tcp_metadata(meta_path)
            except IpcError:
                pass
            else:
                if await _is_tcp_endpoint_alive(host, port):
                    raise DaemonAlreadyRunningError(
                        f"pyscrob daemon is already running (tcp://{host}:{port})."
                    )
            with contextlib.suppress(FileNotFoundError):
                meta_path.unlink()

        self._token = secrets.token_hex(32)
        self._server = await asyncio.start_server(
            self._handle_connection,
            host="127.0.0.1",
            port=0,
            limit=MAX_MESSAGE_BYTES,
        )
        sock = self._server.sockets[0]
        _, port = sock.getsockname()[:2]
        meta_path.write_text(
            json.dumps({"host": "127.0.0.1", "port": port, "token": self._token}),
            encoding="utf-8",
        )
        restrict_permissions(meta_path)
        self._endpoint_path = meta_path
        log.debug("IPC listening on 127.0.0.1:%d (%s)", port, meta_path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        if self._endpoint_path is not None:
            with contextlib.suppress(FileNotFoundError):
                self._endpoint_path.unlink()
            self._endpoint_path = None
        self._token = None

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            request = await asyncio.wait_for(_read_message(reader), timeout=DEFAULT_TIMEOUT_SEC)
            response = await self._dispatch_request(request)
            writer.write(_encode_message(response))
            await writer.drain()
        except (IpcError, OSError, TimeoutError) as exc:
            log.debug("IPC connection error: %s", exc)
            with contextlib.suppress(OSError):
                writer.write(_encode_message({"ok": False, "error": str(exc)}))
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _dispatch_request(self, request: dict[str, Any]) -> dict[str, Any]:
        if self._token is not None:
            provided = request.get("token")
            if not isinstance(provided, str) or not secrets.compare_digest(provided, self._token):
                return {"ok": False, "error": "Unauthorized IPC request."}

        cmd = request.get("cmd")
        args = request.get("args", {})
        if not isinstance(cmd, str) or not cmd:
            return {"ok": False, "error": "Missing or invalid command name."}
        if not isinstance(args, dict):
            return {"ok": False, "error": "Command args must be a JSON object."}

        try:
            data = await self._handler(cmd, args)
        except IpcCommandError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            log.exception("Unexpected error handling IPC command '%s'", cmd)
            return {"ok": False, "error": f"Internal daemon error: {exc}"}

        return {"ok": True, "data": data}


async def send_ipc_command(
    cmd: str,
    args: dict[str, Any] | None = None,
    *,
    runtime_path: Path | None = None,
    transport: TransportKind | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Send a single IPC command to the running daemon and return its response payload."""
    base_dir = runtime_path if runtime_path is not None else runtime_dir()
    kind: TransportKind = transport or default_transport()
    payload: dict[str, Any] = {"cmd": cmd, "args": args or {}}

    if kind == "unix":
        sock_path = base_dir / SOCKET_FILENAME
        if not sock_path.exists():
            raise DaemonNotRunningError("pyscrob daemon is not running.")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(sock_path)),
                timeout=timeout,
            )
        except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
            raise DaemonNotRunningError("pyscrob daemon is not running.") from exc
    else:
        meta_path = base_dir / TCP_META_FILENAME
        host, port, token = _read_tcp_metadata(meta_path)
        payload["token"] = token
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=timeout,
            )
        except (ConnectionRefusedError, OSError, TimeoutError) as exc:
            raise DaemonNotRunningError("pyscrob daemon is not running.") from exc

    try:
        writer.write(_encode_message(payload))
        await writer.drain()
        response = await asyncio.wait_for(_read_message(reader), timeout=timeout)
    except TimeoutError as exc:
        raise IpcError("Timed out waiting for daemon response.") from exc
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()

    if not response.get("ok"):
        raise IpcCommandError(str(response.get("error") or "Unknown daemon error."))
    data = response.get("data")
    return data if isinstance(data, dict) else {}
