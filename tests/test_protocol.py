"""Framing, dataset, and client/server round-trips over real sockets."""

import json
import socket
import struct
import threading
import unittest

from teleport import protocol
from teleport.client import TeleportClient, TeleportError
from teleport.dataset import FIELDS, SIZES, generate_rows
from teleport.protocol import FrameError, FrameIO, encode_frame
from teleport.server import TeleportServer

GROUP_BY = (
    "def f(rows):\n"
    "    totals = {}\n"
    "    for r in rows:\n"
    "        totals[r['region']] = totals.get(r['region'], 0) "
    "+ r['units'] * r['price_cents']\n"
    "    return totals"
)


class DatasetTests(unittest.TestCase):
    def test_deterministic_and_shaped(self):
        first = generate_rows(1000, seed=42)
        second = generate_rows(1000, seed=42)
        other = generate_rows(1000, seed=7)
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertEqual(len(first), 1000)
        for row in first[:50]:
            self.assertEqual(sorted(row.keys()), sorted(FIELDS))
            self.assertIsInstance(row["id"], int)
            self.assertGreaterEqual(row["units"], 1)
            self.assertGreater(row["price_cents"], 0)
        self.assertEqual([r["id"] for r in first[:3]], [1, 2, 3])

    def test_sizes(self):
        for size in SIZES:
            self.assertEqual(len(generate_rows(size)), size)


class FramingTests(unittest.TestCase):
    def test_encode_frame_layout(self):
        frame = encode_frame({"type": "HELLO"})
        (length,) = struct.unpack(">I", frame[:4])
        self.assertEqual(length, len(frame) - 4)
        self.assertEqual(json.loads(frame[4:].decode("utf-8")), {"type": "HELLO"})

    def test_socketpair_round_trip_and_byte_counts(self):
        left, right = socket.socketpair()
        try:
            sender, receiver = FrameIO(left), FrameIO(right)
            sent = sender.send({"type": "TELEPORT", "id": 1, "source": "def f(rows):\n    return 1"})
            message = receiver.recv()
            self.assertEqual(message["id"], 1)
            self.assertEqual(sender.bytes_out, sent)
            self.assertEqual(receiver.bytes_in, sent)
            # Back-to-back frames stay aligned.
            sender.send({"type": "STATS"})
            sender.send({"type": "STATS"})
            self.assertEqual(receiver.recv()["type"], "STATS")
            self.assertEqual(receiver.recv()["type"], "STATS")
        finally:
            left.close()
            right.close()

    def test_clean_eof_returns_none(self):
        left, right = socket.socketpair()
        left.close()
        try:
            self.assertIsNone(FrameIO(right).recv())
        finally:
            right.close()

    def test_invalid_json_then_recovery(self):
        left, right = socket.socketpair()
        try:
            payload = b"not json"
            left.sendall(struct.pack(">I", len(payload)) + payload)
            io = FrameIO(right)
            with self.assertRaises(FrameError) as caught:
                io.recv()
            self.assertEqual(caught.exception.code, "invalid_json")
            FrameIO(left).send({"type": "STATS"})
            self.assertEqual(io.recv()["type"], "STATS")
        finally:
            left.close()
            right.close()

    def test_oversize_and_zero_frames(self):
        left, right = socket.socketpair()
        try:
            io = FrameIO(right)
            left.sendall(struct.pack(">I", protocol.MAX_FRAME_BYTES + 1))
            with self.assertRaises(FrameError) as caught:
                io.recv()
            self.assertEqual(caught.exception.code, "frame_too_large")
        finally:
            left.close()
            right.close()

        left, right = socket.socketpair()
        try:
            io = FrameIO(right)
            left.sendall(struct.pack(">I", 0))
            with self.assertRaises(FrameError) as caught:
                io.recv()
            self.assertEqual(caught.exception.code, "invalid_frame")
        finally:
            left.close()
            right.close()

    def test_non_object_and_truncated_frames(self):
        left, right = socket.socketpair()
        try:
            payload = b"[1, 2]"
            left.sendall(struct.pack(">I", len(payload)) + payload)
            with self.assertRaises(FrameError) as caught:
                FrameIO(right).recv()
            self.assertEqual(caught.exception.code, "invalid_message")
        finally:
            left.close()
            right.close()

        left, right = socket.socketpair()
        try:
            left.sendall(struct.pack(">I", 10) + b"abc")
            left.close()
            with self.assertRaises(FrameError) as caught:
                FrameIO(right).recv()
            self.assertEqual(caught.exception.code, "connection_closed")
        finally:
            right.close()


class ClientServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = TeleportServer("127.0.0.1", 0, size=1000, seed=42).start()
        cls.host, cls.port = cls.server.address
        cls.rows = generate_rows(1000, seed=42)

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def client(self):
        return TeleportClient(self.host, self.port, timeout=10)

    def test_hello_metadata(self):
        with self.client() as client:
            info = client.dataset_info
            self.assertEqual(info["rows"], 1000)
            self.assertEqual(info["fields"], FIELDS)
            self.assertIn("north", info["regions"])
            self.assertEqual(client.server_info["protocol"], protocol.PROTOCOL_VERSION)
            self.assertIn("step_budget", client.server_info["limits"])

    def test_teleport_group_by(self):
        expected = {}
        for r in self.rows:
            expected[r["region"]] = (
                expected.get(r["region"], 0) + r["units"] * r["price_cents"]
            )
        with self.client() as client:
            value, stats = client.teleport(GROUP_BY)
        self.assertEqual(value, expected)
        self.assertGreater(stats["steps"], 0)
        self.assertGreater(stats["bytes_out"], 0)
        self.assertGreater(stats["bytes_in"], 0)
        self.assertIn("duration_ms", stats)
        self.assertIn("round_trip_ms", stats)

    def test_teleport_with_args(self):
        with self.client() as client:
            result = client.teleport(
                "def f(rows, region, minimum):\n"
                "    return sum(r['units'] for r in rows"
                " if r['region'] == region and r['units'] >= minimum)",
                {"region": "east", "minimum": 25},
            )
        expected = sum(
            r["units"] for r in self.rows
            if r["region"] == "east" and r["units"] >= 25
        )
        self.assertEqual(result.value, expected)

    def test_escape_rejected_and_server_survives(self):
        with self.client() as client:
            with self.assertRaises(TeleportError) as caught:
                client.teleport("def f(rows):\n    import os\n    return 1")
            self.assertEqual(caught.exception.code, "forbidden_syntax")
            with self.assertRaises(TeleportError) as caught:
                client.teleport("def f(rows):\n    rows.append({})\n    return 1")
            self.assertEqual(caught.exception.code, "forbidden_mutation")
            # Same connection still works after errors.
            result = client.teleport("def f(rows):\n    return len(rows)")
            self.assertEqual(result.value, 1000)

    def test_client_limits_tighten_only(self):
        with self.client() as client:
            with self.assertRaises(TeleportError) as caught:
                client.teleport(
                    "def f(rows):\n    while True:\n        pass",
                    limits={"step_budget": 1000, "deadline_seconds": 30},
                )
            self.assertEqual(caught.exception.code, "step_limit_exceeded")
            with self.assertRaises(TeleportError) as caught:
                client.teleport(
                    "def f(rows):\n    return 1", limits={"bogus": 1}
                )
            self.assertEqual(caught.exception.code, "invalid_limits")

    def test_fetch_raw_baseline_and_byte_savings(self):
        with self.client() as client:
            teleported = client.teleport(
                "def f(rows):\n"
                "    return sum(1 for r in rows if r['region'] == 'north')"
            )
            raw = client.fetch_raw()
        self.assertEqual(raw.rows, self.rows)
        self.assertEqual(raw.stats["rows"], 1000)
        teleport_wire = teleported.stats["bytes_in"] + teleported.stats["bytes_out"]
        self.assertGreater(raw.stats["bytes_in"], 20 * teleport_wire)

    def test_server_stats(self):
        with self.client() as client:
            before = client.stats()
            client.teleport("def f(rows):\n    return len(rows)")
            with self.assertRaises(TeleportError):
                client.teleport("def f(rows):\n    return open('x')")
            after = client.stats()
        self.assertEqual(after["executions"], before["executions"] + 1)
        self.assertEqual(after["rejections"], before["rejections"] + 1)
        self.assertEqual(after["teleports"], before["teleports"] + 2)
        self.assertGreater(after["bytes_in"], before["bytes_in"])
        self.assertGreater(after["bytes_out"], before["bytes_out"])
        self.assertGreaterEqual(after["connections"], 1)

    def test_concurrent_clients(self):
        expected = sum(1 for r in self.rows if r["region"] == "west")
        results = []
        errors = []

        def worker():
            try:
                with self.client() as client:
                    for _ in range(5):
                        result = client.teleport(
                            "def f(rows):\n"
                            "    return sum(1 for r in rows"
                            " if r['region'] == 'west')"
                        )
                        results.append(result.value)
            except Exception as exc:  # noqa: BLE001 - reported via assert
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(results, [expected] * 20)

    def test_unknown_message_and_bad_json_over_socket(self):
        with socket.create_connection((self.host, self.port), timeout=10) as sock:
            io = FrameIO(sock)
            io.send({"type": "HELLO"})
            self.assertEqual(io.recv()["type"], "HELLO_ACK")
            io.send({"type": "BOGUS", "id": 7})
            reply = io.recv()
            self.assertEqual(reply["type"], "ERROR")
            self.assertEqual(reply["id"], 7)
            self.assertEqual(reply["code"], "unknown_message")
            payload = b"{broken"
            sock.sendall(struct.pack(">I", len(payload)) + payload)
            reply = io.recv()
            self.assertEqual(reply["type"], "ERROR")
            self.assertEqual(reply["code"], "invalid_json")
            # Connection still usable after a bad-JSON frame.
            io.send({"type": "STATS"})
            self.assertEqual(io.recv()["type"], "STATS")


if __name__ == "__main__":
    unittest.main()
