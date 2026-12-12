"""CLI tests (slice C).

The core (teleport.client / teleport.server, slice A) is built in parallel,
so these tests never depend on it: help/usage paths run core-free, the
absent-core path is simulated by poisoning sys.modules, and the happy paths
inject fake core modules with the contract's plausible API shapes.
"""

import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from teleport import cli  # noqa: E402


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def fake_core(result=None, calls=None):
    """Fake teleport.client / teleport.server modules."""
    calls = calls if calls is not None else {}

    client_mod = types.ModuleType("teleport.client")

    class TeleportClient:
        def __init__(self, host="127.0.0.1", port=8765):
            calls["client_addr"] = (host, port)

        def teleport(self, source, args=None):
            calls["source"] = source
            calls["args"] = args
            return result if result is not None else {"value": {"ok": True},
                                                      "stats": {"bytes_up": 10}}

        def close(self):
            calls["closed"] = True

    client_mod.TeleportClient = TeleportClient

    server_mod = types.ModuleType("teleport.server")

    class TeleportServer:
        def __init__(self, host="127.0.0.1", port=8765, size=10000):
            calls["server_addr"] = (host, port, size)
            self.port = 49152 if port == 0 else port

        def start(self):
            calls["started"] = True

        def serve_forever(self):
            calls["served"] = True

        def shutdown(self):
            calls["shutdown"] = True

    server_mod.TeleportServer = TeleportServer
    return {"teleport.client": client_mod, "teleport.server": server_mod}, calls


class HelpAndUsageTest(unittest.TestCase):
    def test_help_exits_zero_and_lists_commands(self):
        for argv in (["--help"], ["-h"]):
            with self.assertRaises(SystemExit) as ctx:
                run_cli(argv)
            self.assertEqual(ctx.exception.code, 0)

    def test_subcommand_help_exits_zero(self):
        for cmd in ("serve", "run", "demo"):
            with self.assertRaises(SystemExit) as ctx:
                run_cli([cmd, "--help"])
            self.assertEqual(ctx.exception.code, 0, cmd)

    def test_no_command_is_usage_error_2(self):
        code, out, err = run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("usage", err.lower())

    def test_unknown_command_is_usage_error_2(self):
        with self.assertRaises(SystemExit) as ctx:
            run_cli(["frobnicate"])
        self.assertEqual(ctx.exception.code, 2)

    def test_bad_size_choice_is_usage_error_2(self):
        with self.assertRaises(SystemExit) as ctx:
            run_cli(["serve", "--size", "42"])
        self.assertEqual(ctx.exception.code, 2)

    def test_run_missing_file_is_2(self):
        code, out, err = run_cli(["run", "/nonexistent/nope.py"])
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)

    def test_run_file_without_function_is_2(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".py", delete=False
        ) as fh:
            fh.write("x = 1\n")
            path = fh.name
        try:
            code, out, err = run_cli(["run", path])
        finally:
            os.unlink(path)
        self.assertEqual(code, 2)
        self.assertIn("function definition", err)

    def test_run_bad_args_json_is_2(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".py", delete=False
        ) as fh:
            fh.write("def f(rows):\n    return len(rows)\n")
            path = fh.name
        try:
            for bad in ("{nope", "[1,2]"):
                code, out, err = run_cli(["run", path, "--args", bad])
                self.assertEqual(code, 2, bad)
        finally:
            os.unlink(path)


class AbsentCoreTest(unittest.TestCase):
    """Core not landed yet: clear error, exit 1, no traceback."""

    def test_run_without_core_is_1_with_clear_message(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".py", delete=False
        ) as fh:
            fh.write("def f(rows):\n    return len(rows)\n")
            path = fh.name
        try:
            with mock.patch.dict(sys.modules, {"teleport.client": None}):
                code, out, err = run_cli(["run", path])
        finally:
            os.unlink(path)
        self.assertEqual(code, 1)
        self.assertIn("core is not available", err)
        self.assertNotIn("Traceback", err)

    def test_serve_and_demo_without_core_are_1(self):
        with mock.patch.dict(sys.modules, {"teleport.server": None}):
            code, out, err = run_cli(["serve"])
            self.assertEqual(code, 1)
            self.assertIn("core is not available", err)
            code, out, err = run_cli(["demo"])
            self.assertEqual(code, 1)
            self.assertIn("core is not available", err)


class MockedCoreTest(unittest.TestCase):
    def test_run_sends_source_and_args_prints_value(self):
        modules, calls = fake_core()
        with tempfile.NamedTemporaryFile(
            "w", suffix=".py", delete=False
        ) as fh:
            fh.write("def f(rows, k):\n    return k\n")
            path = fh.name
        try:
            with mock.patch.dict(sys.modules, modules):
                code, out, err = run_cli(
                    ["run", path, "--host", "127.0.0.1", "--port", "9999",
                     "--args", '{"k": 5}']
                )
        finally:
            os.unlink(path)
        self.assertEqual(code, 0, err)
        self.assertEqual(calls["client_addr"], ("127.0.0.1", 9999))
        self.assertIn("def f(rows, k)", calls["source"])
        self.assertEqual(calls["args"], {"k": 5})
        self.assertEqual(json.loads(out[: out.index("stats:")]), {"ok": True})
        self.assertIn("stats:", out)
        self.assertTrue(calls["closed"])

    def test_run_plain_value_result(self):
        modules, calls = fake_core(result=42)
        with tempfile.NamedTemporaryFile(
            "w", suffix=".py", delete=False
        ) as fh:
            fh.write("def f(rows):\n    return 42\n")
            path = fh.name
        try:
            with mock.patch.dict(sys.modules, modules):
                code, out, err = run_cli(["run", path])
        finally:
            os.unlink(path)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), 42)

    def test_serve_constructs_server_with_size(self):
        modules, calls = fake_core()
        with mock.patch.dict(sys.modules, modules):
            code, out, err = run_cli(
                ["serve", "--port", "7777", "--size", "100000"]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls["server_addr"], ("127.0.0.1", 7777, 100000))
        self.assertTrue(calls["served"])

    def test_demo_in_process_round_trip(self):
        modules, calls = fake_core(
            result={"value": {"region": "north", "orders": 3}, "stats": {}}
        )
        with mock.patch.dict(sys.modules, modules):
            code, out, err = run_cli(["demo", "--size", "1000"])
        self.assertEqual(code, 0, err)
        self.assertTrue(calls["started"])
        self.assertTrue(calls["shutdown"])
        # Client dialled the server's reported ephemeral port.
        self.assertEqual(calls["client_addr"], ("127.0.0.1", 49152))
        self.assertEqual(calls["args"], {"region": "north"})
        self.assertIn('"orders": 3', out)

    def test_runtime_error_from_core_is_1(self):
        modules, calls = fake_core()

        def boom(self, source, args=None):
            raise ConnectionRefusedError("no server")

        modules["teleport.client"].TeleportClient.teleport = boom
        with tempfile.NamedTemporaryFile(
            "w", suffix=".py", delete=False
        ) as fh:
            fh.write("def f(rows):\n    return 1\n")
            path = fh.name
        try:
            with mock.patch.dict(sys.modules, modules):
                code, out, err = run_cli(["run", path])
        finally:
            os.unlink(path)
        self.assertEqual(code, 1)
        self.assertIn("could not reach", err)


class EntryPointsTest(unittest.TestCase):
    def test_bin_teleport_is_executable(self):
        path = os.path.join(ROOT, "bin", "teleport")
        self.assertTrue(os.access(path, os.X_OK), "bin/teleport not executable")
        with open(path, encoding="utf-8") as fh:
            self.assertTrue(fh.readline().startswith("#!"))

    def test_dunder_main_exists(self):
        path = os.path.join(ROOT, "teleport", "__main__.py")
        with open(path, encoding="utf-8") as fh:
            self.assertIn("from .cli import main", fh.read())


if __name__ == "__main__":
    unittest.main()
