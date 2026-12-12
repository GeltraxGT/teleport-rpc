"""Client: ship a function to the data, get only the result back.

Example::

    with TeleportClient("127.0.0.1", 8765) as client:
        result = client.teleport(
            "def f(rows, region):\\n"
            "    return sum(r['units'] for r in rows if r['region'] == region)",
            {"region": "north"},
        )
        print(result.value, result.stats)

``teleport()`` returns a :class:`TeleportResult` (unpackable as
``value, stats``). Stats merge the server's execution stats
(``steps``, ``duration_ms``) with locally measured wire bytes for that
request (``bytes_in`` = response frame, ``bytes_out`` = request frame)
and ``round_trip_ms``.
"""

from __future__ import annotations

import socket
import time
from typing import Any, NamedTuple, Optional

from . import protocol

__all__ = ["TeleportClient", "TeleportError", "TeleportResult", "RawResult"]


class TeleportError(Exception):
    """The server replied ERROR (or the connection broke)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class TeleportResult(NamedTuple):
    value: Any
    stats: dict


class RawResult(NamedTuple):
    rows: list
    stats: dict


class TeleportClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 8765,
                 timeout: Optional[float] = 30.0):
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._io = protocol.FrameIO(self._sock)
        self._next_id = 1
        self.server_info: dict = {}
        self._hello()

    # -- lifecycle -------------------------------------------------------
    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "TeleportClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def dataset_info(self) -> dict:
        return self.server_info.get("dataset", {})

    # -- requests --------------------------------------------------------
    def _hello(self) -> None:
        self._io.send({"type": protocol.HELLO, "client": "teleport-rpc/0.1"})
        reply = self._recv()
        if reply.get("type") != protocol.HELLO_ACK:
            raise TeleportError(
                "protocol_error", f"expected HELLO_ACK, got {reply.get('type')!r}"
            )
        self.server_info = reply

    def teleport(self, source: str, args: Optional[dict] = None,
                 limits: Optional[dict] = None) -> TeleportResult:
        """Run ``source`` (a single function def) next to the dataset.

        ``args`` binds JSON values to parameters after ``rows`` by
        name. ``limits`` may tighten (never loosen) server limits.
        Raises :class:`TeleportError` with the sandbox error code on
        rejection.
        """
        request = {
            "type": protocol.TELEPORT,
            "id": self._take_id(),
            "source": source,
            "args": args or {},
        }
        if limits is not None:
            request["limits"] = limits
        reply, stats = self._round_trip(request)
        stats.update(reply.get("stats") or {})
        return TeleportResult(value=reply.get("value"), stats=stats)

    def fetch_raw(self) -> RawResult:
        """Fetch the whole dataset (benchmark baseline only)."""
        request = {"type": protocol.FETCH_RAW, "id": self._take_id()}
        reply, stats = self._round_trip(request)
        stats.update(reply.get("stats") or {})
        return RawResult(rows=reply.get("rows") or [], stats=stats)

    def hello(self) -> dict:
        """Dataset metadata from the HELLO handshake."""
        return dict(self.server_info)

    def stats(self) -> dict:
        """Server-wide stats snapshot."""
        self._io.send({"type": protocol.STATS})
        reply = self._recv()
        if reply.get("type") != protocol.STATS:
            raise TeleportError(
                "protocol_error", f"expected STATS, got {reply.get('type')!r}"
            )
        return reply.get("stats") or {}

    # -- plumbing --------------------------------------------------------
    def _take_id(self) -> int:
        request_id = self._next_id
        self._next_id += 1
        return request_id

    def _round_trip(self, request: dict):
        bytes_in_before = self._io.bytes_in
        bytes_out_before = self._io.bytes_out
        started = time.monotonic()
        self._io.send(request)
        reply = self._recv()
        round_trip_ms = (time.monotonic() - started) * 1000.0
        if reply.get("id") != request["id"]:
            raise TeleportError(
                "protocol_error",
                f"response id {reply.get('id')!r} does not match request {request['id']!r}",
            )
        stats = {
            "bytes_out": self._io.bytes_out - bytes_out_before,
            "bytes_in": self._io.bytes_in - bytes_in_before,
            "round_trip_ms": round(round_trip_ms, 3),
        }
        return reply, stats

    def _recv(self) -> dict:
        try:
            reply = self._io.recv()
        except protocol.FrameError as exc:
            raise TeleportError(exc.code, exc.message)
        if reply is None:
            raise TeleportError("connection_closed", "server closed the connection")
        if reply.get("type") == protocol.ERROR:
            raise TeleportError(
                reply.get("code") or "error", reply.get("message") or "server error"
            )
        return reply


# Short alias used by bench/CLI adapters.
Client = TeleportClient
