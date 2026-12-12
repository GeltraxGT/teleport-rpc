"""Wire protocol: length-prefixed JSON frames over TCP.

Frame format (binding, CONTRACT.md)::

    +----------------------+---------------------------+
    | 4-byte BE length N   | N bytes of UTF-8 JSON     |
    +----------------------+---------------------------+

Messages (JSON objects with a ``type`` field; JSON values only):

  HELLO      client -> server  {type, client?}
  HELLO_ACK  server -> client  {type, protocol, dataset, limits}
  TELEPORT   client -> server  {type, id, source, args, limits?}
  RESULT     server -> client  {type, id, value, stats}
  ERROR      server -> client  {type, id, code, message}
  STATS      client -> server  {type}
  STATS      server -> client  {type, stats}
  FETCH_RAW  client -> server  {type, id}          (benchmark baseline)
  RAW        server -> client  {type, id, rows, stats}

``id`` is a client-chosen JSON scalar echoed back in RESULT/ERROR/RAW
so requests can be correlated. FETCH_RAW exists only so the benchmark
can measure the fetch-everything-then-compute baseline; teleport mode
never sends the dataset.
"""

from __future__ import annotations

import json
import socket
import struct
from typing import Optional

__all__ = [
    "PROTOCOL_VERSION",
    "MAX_FRAME_BYTES",
    "HELLO", "HELLO_ACK", "TELEPORT", "RESULT", "ERROR",
    "STATS", "FETCH_RAW", "RAW",
    "FrameError",
    "encode_frame",
    "FrameIO",
]

PROTOCOL_VERSION = 1

# Generous enough for a FETCH_RAW of the 100k-row dataset (~10 MiB of
# JSON); anything larger is treated as a broken or hostile peer.
MAX_FRAME_BYTES = 64 * 1024 * 1024

HELLO = "HELLO"
HELLO_ACK = "HELLO_ACK"
TELEPORT = "TELEPORT"
RESULT = "RESULT"
ERROR = "ERROR"
STATS = "STATS"
FETCH_RAW = "FETCH_RAW"
RAW = "RAW"

_HEADER = struct.Struct(">I")


class FrameError(Exception):
    """A framing/encoding failure. ``code`` goes into ERROR frames."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def encode_frame(message: dict) -> bytes:
    """Encode one message dict as a length-prefixed frame."""
    if not isinstance(message, dict):
        raise FrameError("invalid_message", "message must be a JSON object")
    try:
        payload = json.dumps(
            message, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise FrameError("invalid_message", f"message is not JSON-encodable: {exc}")
    if len(payload) > MAX_FRAME_BYTES:
        raise FrameError(
            "frame_too_large",
            f"frame of {len(payload)} bytes exceeds {MAX_FRAME_BYTES}",
        )
    return _HEADER.pack(len(payload)) + payload


class FrameIO:
    """Send/receive framed messages on a socket, counting wire bytes.

    ``bytes_in``/``bytes_out`` count full frames (header + payload) —
    exactly what crosses the wire, which is what the benchmark reports.
    """

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.bytes_in = 0
        self.bytes_out = 0

    def send(self, message: dict) -> int:
        """Send one message; returns frame size in bytes."""
        frame = encode_frame(message)
        self.sock.sendall(frame)
        self.bytes_out += len(frame)
        return len(frame)

    def recv(self) -> Optional[dict]:
        """Receive one message, or None on a clean EOF at a frame boundary.

        Raises FrameError for oversize frames, truncated frames, and
        payloads that are not JSON objects. After an oversize header
        the stream cannot be resynchronised, so callers should close
        the connection; after invalid JSON the frame boundary is known
        and the connection can continue.
        """
        header = self._recv_exactly(_HEADER.size, allow_eof=True)
        if header is None:
            return None
        (length,) = _HEADER.unpack(header)
        if length > MAX_FRAME_BYTES:
            raise FrameError(
                "frame_too_large",
                f"declared frame length {length} exceeds {MAX_FRAME_BYTES}",
            )
        if length == 0:
            raise FrameError("invalid_frame", "zero-length frame")
        payload = self._recv_exactly(length)
        try:
            message = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FrameError("invalid_json", f"payload is not valid JSON: {exc}")
        if not isinstance(message, dict):
            raise FrameError("invalid_message", "message must be a JSON object")
        return message

    def _recv_exactly(self, count: int, allow_eof: bool = False) -> Optional[bytes]:
        chunks = []
        remaining = count
        while remaining > 0:
            chunk = self.sock.recv(remaining)
            if not chunk:
                if allow_eof and not chunks:
                    return None
                raise FrameError(
                    "connection_closed",
                    f"connection closed mid-frame ({count - remaining}/{count} bytes)",
                )
            self.bytes_in += len(chunk)
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
