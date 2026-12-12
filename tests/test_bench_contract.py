"""Contract tests for Slice B (SPEC + bench) that pass without Slice A.

The bench is exercised against a mock core with the exact shape bench.py
assumes from Slice A:

    Client(host, port).hello() / .teleport(source, args) -> (value, stats)
                      / .fetch_raw() -> rows
    serve(port, dataset_size) -> context manager
    run_function(source, rows, args) -> value

The mock's run_function uses exec purely as a test double for the real
AST-whitelisted sandbox (Slice A); nothing here is a sandbox.
"""

import contextlib
import importlib.util
import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import bench  # noqa: E402


# --------------------------------------------------------------------------
# Mock Slice A
# --------------------------------------------------------------------------

REGIONS = ("north", "south", "east", "west")


def fake_rows(n):
    return [
        {
            "id": i,
            "region": REGIONS[i % len(REGIONS)],
            "product": f"product-{i % 7}",
            "units": (i % 20) + 1,
            "price_cents": 100 + (i % 50) * 10,
            "ts": 1_700_000_000 + i,
        }
        for i in range(n)
    ]


def fake_run_function(source, rows, args):
    """Test double for teleport.sandbox.run_function (NOT a sandbox)."""
    namespace = {}
    exec(source, namespace)  # noqa: S102 - mock only; real one is Slice A
    return namespace["f"](rows, **args)


def make_mock_core(fail_substring=None):
    state = {}  # port -> dataset_size, set by serve(), read by Client

    @contextlib.contextmanager
    def fake_serve(port, dataset_size):
        state[port] = dataset_size
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(5)
        listener.settimeout(0.1)
        stop = threading.Event()

        def accept_loop():
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                    conn.close()  # only the bench readiness probe connects
                except socket.timeout:
                    continue
                except OSError:
                    return

        thread = threading.Thread(target=accept_loop, daemon=True)
        thread.start()
        try:
            yield object()
        finally:
            stop.set()
            listener.close()
            thread.join(timeout=2)

    class FakeClient:
        def __init__(self, host, port):
            self.host = host
            self.port = port
            self.rows = fake_rows(state[port])

        def hello(self):
            return {"dataset_size": len(self.rows), "regions": list(REGIONS)}

        def teleport(self, source, args):
            if fail_substring and fail_substring in source:
                raise RuntimeError("mock teleport failure")
            value = fake_run_function(source, self.rows, args)
            stats = {
                "bytes_in": 4 + len(source.encode()) + len(json.dumps(args)),
                "bytes_out": 4 + len(json.dumps(value)),
                "steps": 123,
            }
            return value, stats

        def fetch_raw(self):
            return [dict(r) for r in self.rows]

        def close(self):
            pass

    return bench.Core(client_factory=FakeClient, serve=fake_serve,
                      run_function=fake_run_function,
                      interface_notes=["mock core"])


# --------------------------------------------------------------------------
# Workload sources are valid sandbox-subset strings
# --------------------------------------------------------------------------

class WorkloadSourceTests(unittest.TestCase):
    def test_expected_workloads_present(self):
        self.assertEqual(
            [w["name"] for w in bench.WORKLOADS],
            ["filter-count", "group-by-sum", "top-k", "aggregate"])

    def test_workload_sources_are_valid_subset(self):
        for workload in bench.WORKLOADS:
            with self.subTest(workload=workload["name"]):
                self.assertEqual(
                    bench.validate_subset_source(workload["source"]), [])

    def test_validator_rejects_escapes_and_non_subset(self):
        bad_sources = {
            "import": "def f(rows):\n    import os\n    return 1\n",
            "dunder attribute": "def f(rows):\n    return rows.__class__\n",
            "non-whitelisted attribute":
                "def f(rows):\n    return rows.pop()\n",
            "non-whitelisted call": "def f(rows):\n    return open('x')\n",
            "undefined name": "def f(rows):\n    return secret\n",
            "try/except":
                "def f(rows):\n    try:\n        return 1\n"
                "    except Exception:\n        return 2\n",
            "f-string": "def f(rows):\n    return f'{len(rows)}'\n",
            "class": "def f(rows):\n    class C:\n        pass\n    return 1\n",
            "two top-level defs":
                "def f(rows):\n    return 1\ndef g(rows):\n    return 2\n",
            "wrong first param": "def f(data):\n    return 1\n",
            "syntax error": "def f(rows:\n",
        }
        for label, source in bad_sources.items():
            with self.subTest(case=label):
                self.assertNotEqual(bench.validate_subset_source(source), [])

    def test_choose_args_uses_discovery_rows(self):
        rows = fake_rows(400)
        args = bench.choose_args("filter-count", rows)
        self.assertIn(args["region"], REGIONS)
        self.assertIsInstance(args["min_units"], int)
        self.assertEqual(bench.choose_args("top-k", rows), {"k": 10})
        self.assertEqual(bench.choose_args("group-by-sum", rows), {})


# --------------------------------------------------------------------------
# Byte accounting
# --------------------------------------------------------------------------

class ByteAccountingTests(unittest.TestCase):
    def test_teleport_bytes_from_server_stats(self):
        out = bench.teleport_bytes(
            {"bytes_out": 300, "bytes_in": 50}, "src", {}, 1)  # client perspective
        self.assertEqual(out["bytes_up"], 300)
        self.assertEqual(out["bytes_down"], 50)
        self.assertEqual(out["bytes_total"], 350)
        self.assertEqual(out["bytes_source"], "server-stats")

    def test_teleport_bytes_estimated_without_stats(self):
        out = bench.teleport_bytes({}, "def f(rows):\n    return 1\n", {}, 1)
        self.assertEqual(out["bytes_source"], "estimated-frame")
        self.assertGreater(out["bytes_up"], len("def f(rows):\n    return 1\n"))
        self.assertGreater(out["bytes_down"], 4)

    def test_fetch_raw_bytes_scale_with_rows(self):
        small = bench.fetch_raw_bytes(fake_rows(10))
        large = bench.fetch_raw_bytes(fake_rows(1000))
        self.assertEqual(small["bytes_source"], "estimated-frame")
        self.assertGreater(large["bytes_down"], small["bytes_down"] * 50)


# --------------------------------------------------------------------------
# End-to-end bench against the mock core: results schema
# --------------------------------------------------------------------------

class BenchRunTests(unittest.TestCase):
    def assert_results_schema(self, results, sizes):
        self.assertEqual(results["schema_version"], bench.SCHEMA_VERSION)
        for key in ("generated_at", "environment", "methodology",
                    "caveats", "sizes"):
            self.assertIn(key, results)
        self.assertEqual([s["dataset_size"] for s in results["sizes"]],
                         list(sizes))
        for size_entry in results["sizes"]:
            self.assertEqual(size_entry["actual_rows"],
                             size_entry["dataset_size"])
            self.assertIn("hello", size_entry)
            self.assertEqual(
                [w["name"] for w in size_entry["workloads"]],
                [w["name"] for w in bench.WORKLOADS])
            for workload in size_entry["workloads"]:
                self.assertNotIn("error", workload)
                self.assertTrue(workload["results_match"])
                self.assertIn("args", workload)
                self.assertIn("result", workload)
                for mode in ("teleport", "fetch_raw"):
                    stats = workload[mode]
                    for key in ("repetitions", "median_ms", "min_ms",
                                "max_ms", "mean_ms", "bytes_up",
                                "bytes_down", "bytes_total", "bytes_source"):
                        self.assertIn(key, stats, f"{mode}.{key}")
                    self.assertLessEqual(stats["min_ms"], stats["median_ms"])
                    self.assertLessEqual(stats["median_ms"], stats["max_ms"])
                self.assertIn("fetch_only_median_ms", workload["fetch_raw"])
                self.assertIn("local_compute_median_ms", workload["fetch_raw"])
                self.assertIsNotNone(workload["speedup_median"])
                self.assertIsNotNone(workload["byte_reduction_ratio"])
                # The whole point: teleport moves far fewer bytes.
                self.assertLess(workload["teleport"]["bytes_total"],
                                workload["fetch_raw"]["bytes_total"])
                self.assertGreater(workload["byte_reduction_ratio"], 1.0)
        json.dumps(results)  # must be JSON-serialisable as written

    def test_run_benchmark_with_mock_core(self):
        results = bench.run_benchmark(
            make_mock_core(), sizes=(100, 1000), reps=2, log=lambda *_: None)
        self.assert_results_schema(results, (100, 1000))
        for size_entry in results["sizes"]:
            for workload in size_entry["workloads"]:
                self.assertEqual(workload["teleport"]["repetitions"], 2)
                self.assertEqual(workload["teleport"]["bytes_source"],
                                 "server-stats")
                self.assertEqual(workload["fetch_raw"]["bytes_source"],
                                 "estimated-frame")

    def test_workload_error_is_recorded_not_raised(self):
        core = make_mock_core(fail_substring="totals")
        results = bench.run_benchmark(core, sizes=(100,), reps=1,
                                      log=lambda *_: None)
        workloads = {w["name"]: w
                     for w in results["sizes"][0]["workloads"]}
        self.assertIn("error", workloads["group-by-sum"])
        self.assertNotIn("error", workloads["filter-count"])

    def test_main_quick_writes_results_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "results.json"
            rc = bench.main(["--quick", "--out", str(out)],
                            core=make_mock_core())
            self.assertEqual(rc, 0)
            results = json.loads(out.read_text(encoding="utf-8"))
            self.assert_results_schema(results, bench.QUICK_SIZES)


# --------------------------------------------------------------------------
# Defensive import of Slice A
# --------------------------------------------------------------------------

class LoadCoreTests(unittest.TestCase):
    def test_load_core_missing_slice_a_is_clear(self):
        if importlib.util.find_spec("teleport.client") is not None:
            self.skipTest("Slice A present; load_core should succeed instead")
        with self.assertRaises(bench.BenchUnavailable) as ctx:
            bench.load_core()
        message = str(ctx.exception)
        self.assertIn("teleport.client.Client", message)
        self.assertIn("teleport.server.serve", message)
        self.assertIn("teleport.sandbox.run_function", message)


if __name__ == "__main__":
    unittest.main()
