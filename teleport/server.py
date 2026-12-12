"""Threaded TCP server: holds the dataset, runs teleported functions.

One thread per connection. Each TELEPORT runs in the sandbox against a
frozen view of the dataset (shared safely across threads because the
sandbox cannot mutate it). Server-wide stats track wire bytes,
executions and rejections.

Run standalone::

    python3 -m teleport.server --host 127.0.0.1 --port 8765 --size 10000
"""

from __future__ import annotations

import argparse
import socketserver
import threading
import time
from typing import Optional, Tuple

from . import dataset as dataset_mod
from . import protocol
from .sandbox import Limits, SandboxError, run_function

__all__ = ["TeleportServer", "main"]


class _Stats:
    def __init__(self):
        self._lock = threading.Lock()
        self.connections = 0
        self.teleports = 0
        self.executions = 0      # teleports that ran to completion
        self.rejections = 0      # teleports refused/failed in the sandbox
        self.fetch_raw = 0
        self.errors = 0          # ERROR frames sent
        self.bytes_in = 0
        self.bytes_out = 0
        self.started_at = time.time()

    def add(self, **deltas) -> None:
        with self._lock:
            for name, delta in deltas.items():
                setattr(self, name, getattr(self, name) + delta)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "connections": self.connections,
                "teleports": self.teleports,
                "executions": self.executions,
                "rejections": self.rejections,
                "fetch_raw": self.fetch_raw,
                "errors": self.errors,
                "bytes_in": self.bytes_in,
                "bytes_out": self.bytes_out,
                "uptime_seconds": round(time.time() - self.started_at, 3),
            }


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: "TeleportServer" = self.server  # type: ignore[assignment]
        server.stats.add(connections=1)
        io = protocol.FrameIO(self.request)
        counted_in = 0
        counted_out = 0

        def sync_bytes() -> None:
            nonlocal counted_in, counted_out
            server.stats.add(
                bytes_in=io.bytes_in - counted_in,
                bytes_out=io.bytes_out - counted_out,
            )
            counted_in, counted_out = io.bytes_in, io.bytes_out

        def send(message: dict) -> None:
            io.send(message)
            sync_bytes()

        def send_error(msg_id, code: str, message: str) -> None:
            server.stats.add(errors=1)
            send({"type": protocol.ERROR, "id": msg_id, "code": code,
                  "message": message})

        while True:
            try:
                message = io.recv()
            except protocol.FrameError as exc:
                sync_bytes()
                try:
                    send_error(None, exc.code, exc.message)
                except OSError:
                    pass
                if exc.code in ("frame_too_large", "connection_closed"):
                    return  # stream cannot be resynchronised
                continue
            except OSError:
                return
            sync_bytes()
            if message is None:
                return
            try:
                self._dispatch(server, message, send, send_error)
            except OSError:
                return

    def _dispatch(self, server, message, send, send_error) -> None:
        msg_type = message.get("type")
        msg_id = message.get("id")

        if msg_type == protocol.HELLO:
            send({
                "type": protocol.HELLO_ACK,
                "protocol": protocol.PROTOCOL_VERSION,
                "dataset": server.metadata,
                "limits": server.limits.to_dict(),
            })
            return

        if msg_type == protocol.STATS:
            send({"type": protocol.STATS, "stats": server.stats.snapshot()})
            return

        if msg_type == protocol.FETCH_RAW:
            server.stats.add(fetch_raw=1)
            send({
                "type": protocol.RAW,
                "id": msg_id,
                "rows": server.rows,
                "stats": {"rows": len(server.rows)},
            })
            return

        if msg_type == protocol.TELEPORT:
            server.stats.add(teleports=1)
            source = message.get("source")
            args = message.get("args") or {}
            if not isinstance(source, str):
                server.stats.add(rejections=1)
                send_error(msg_id, "invalid_request", "source must be a string")
                return
            if not isinstance(args, dict):
                server.stats.add(rejections=1)
                send_error(msg_id, "invalid_request", "args must be an object")
                return
            try:
                limits = Limits.from_dict(message.get("limits"), ceiling=server.limits)
                result = run_function(source, server.frozen_rows, args, limits)
            except SandboxError as exc:
                server.stats.add(rejections=1)
                send_error(msg_id, exc.code, exc.message)
                return
            server.stats.add(executions=1)
            send({
                "type": protocol.RESULT,
                "id": msg_id,
                "value": result.value,
                "stats": {
                    "steps": result.steps,
                    "duration_ms": round(result.duration_ms, 3),
                },
            })
            return

        send_error(msg_id, "unknown_message", f"unknown message type {msg_type!r}")


class TeleportServer(socketserver.ThreadingTCPServer):
    """TCP server holding one dataset. Use as a context manager or
    call :meth:`start`/:meth:`shutdown` explicitly."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, host: str = "127.0.0.1", port: int = 8765,
                 size: int = 10_000, seed: int = 42,
                 limits: Optional[Limits] = None):
        self.rows = dataset_mod.generate_rows(size, seed)
        self.frozen_rows = dataset_mod.freeze_rows(self.rows)
        self.metadata = dataset_mod.dataset_metadata(self.rows, seed)
        self.limits = limits or Limits()
        self.stats = _Stats()
        self._thread: Optional[threading.Thread] = None
        super().__init__((host, port), _Handler)

    @property
    def address(self) -> Tuple[str, int]:
        host, port = self.server_address[:2]
        return host, port

    def start(self) -> "TeleportServer":
        """Serve in a background thread; returns self."""
        self._thread = threading.Thread(
            target=self.serve_forever, name="teleport-server", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "TeleportServer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


def serve(port: int = 8765, dataset_size: int = 10_000,
          host: str = "127.0.0.1", seed: int = 42) -> TeleportServer:
    """Start a server in a background thread; use as context manager."""
    return TeleportServer(host, port, size=dataset_size, seed=seed).start()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Teleport RPC server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--size", type=int, default=10_000,
                        choices=list(dataset_mod.SIZES),
                        help="dataset size (rows)")
    parser.add_argument("--seed", type=int, default=42)
    opts = parser.parse_args(argv)
    server = TeleportServer(opts.host, opts.port, size=opts.size, seed=opts.seed)
    host, port = server.address
    print(f"teleport server on {host}:{port} "
          f"({opts.size} rows, seed {opts.seed})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
