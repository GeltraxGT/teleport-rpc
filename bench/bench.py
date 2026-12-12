#!/usr/bin/env python3
"""Teleport RPC benchmark: ship the function vs fetch the dataset.

Compares, for each workload and dataset size:

* **teleport** -- send ``source`` + ``args`` to the server, it runs next to
  the dataset, only the result comes back;
* **fetch-raw** -- download the whole dataset, then run the *same* function
  locally in the sandbox.

Reports bytes in each direction and median latency (localhost).

Assumed Slice A interface (binding contract, CONTRACT.md). This module
imports it lazily and defensively: importing ``bench.bench`` never requires
Slice A, and a missing/renamed piece produces one clear error naming the
expected interface instead of a bare ``ImportError`` traceback. If the real
names differ, the coordinator reconciles the small adapter layer below
(``load_core`` / ``_call_teleport`` / ``_call_fetch_raw``) at integration.

    teleport.client.Client(host, port)
        .hello()                    -> dict (dataset metadata)
        .teleport(source, args)     -> (value, stats)
                                       stats: dict with bytes_in / bytes_out
                                       (bytes_in = client->server,
                                        bytes_out = server->client)
        .fetch_raw()                -> rows (list of dicts)
    teleport.server.serve(port, dataset_size)
        context manager, or returns a server/thread handle, or blocks
        (run in a daemon thread here either way)
    teleport.sandbox.run_function(source, rows, args) -> value
        (or (value, stats))

Usage:
    python bench/bench.py              # 1k / 10k / 100k, writes bench/results.json
    python bench/bench.py --quick      # 1k only, 3 reps
    python -m bench.bench --sizes 1000,10000 --reps 7 --out /tmp/r.json
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import platform
import queue
import socket
import statistics
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

# Allow `python bench/bench.py` from the repo root (teleport/ is a sibling).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

SCHEMA_VERSION = 1
DEFAULT_SIZES = (1000, 10000, 100000)
# Repetitions per workload when --reps is not given: fewer at 100k because
# fetch-raw moves ~10 MB of JSON per rep there.
DEFAULT_REPS = {1000: 15, 10000: 9, 100000: 5}
QUICK_SIZES = (1000,)
QUICK_REPS = 3

EXPECTED_INTERFACE = """\
expected Slice A interface (see CONTRACT.md / SPEC.md):
  teleport.client.Client(host, port)
      .hello() -> dict
      .teleport(source, args) -> (value, stats dict with bytes_in/bytes_out)
      .fetch_raw() -> rows
  teleport.server.serve(port, dataset_size)  # context/thread helper
  teleport.sandbox.run_function(source, rows, args) -> value"""


class BenchUnavailable(RuntimeError):
    """Slice A core is missing or does not expose the expected interface."""


# --------------------------------------------------------------------------
# Workloads. Sources stay inside the contract sandbox subset: no imports, no
# attribute access except whitelisted methods, no lambdas, no f-strings, no
# augmented assignment, no unpacking targets -- deliberately plainer than
# the subset allows, so a stricter-than-contract interpreter still runs
# them. Loop bodies are kept node-lean so 100k rows fits the default
# 2,000,000-step budget under per-AST-node step counting.
# --------------------------------------------------------------------------

WORKLOADS: tuple[dict[str, Any], ...] = (
    {
        "name": "filter-count",
        "description": "Count rows in one region at/above a units threshold. "
                       "Tiny result, full scan: teleport's best case.",
        "source": (
            "def f(rows, region, min_units):\n"
            "    count = 0\n"
            "    for r in rows:\n"
            "        if r[\"region\"] == region:\n"
            "            if r[\"units\"] >= min_units:\n"
            "                count = count + 1\n"
            "    return count\n"
        ),
        "default_args": {"region": "north", "min_units": 5},
    },
    {
        "name": "group-by-sum",
        "description": "Revenue (units * price_cents) summed per region. "
                       "Small dict result.",
        "source": (
            "def f(rows):\n"
            "    totals = {}\n"
            "    for r in rows:\n"
            "        k = r[\"region\"]\n"
            "        totals[k] = totals.get(k, 0) + r[\"units\"] * r[\"price_cents\"]\n"
            "    return totals\n"
        ),
        "default_args": {},
    },
    {
        "name": "top-k",
        "description": "Ids of the k highest-revenue rows. Builds and sorts "
                       "one tuple per row server-side; returns k ids.",
        "source": (
            "def f(rows, k):\n"
            "    pairs = []\n"
            "    for r in rows:\n"
            "        pairs.append((0 - r[\"units\"] * r[\"price_cents\"], r[\"id\"]))\n"
            "    pairs = sorted(pairs)\n"
            "    out = []\n"
            "    for p in pairs[:k]:\n"
            "        out.append(p[1])\n"
            "    return out\n"
        ),
        "default_args": {"k": 10},
    },
    {
        "name": "aggregate",
        "description": "Percentile-ish aggregate over per-row revenue: "
                       "count, total, mean, p50/p90/p99, max.",
        "source": (
            "def f(rows):\n"
            "    values = []\n"
            "    for r in rows:\n"
            "        values.append(r[\"units\"] * r[\"price_cents\"])\n"
            "    values = sorted(values)\n"
            "    n = len(values)\n"
            "    total = sum(values)\n"
            "    return {\n"
            "        \"count\": n,\n"
            "        \"total\": total,\n"
            "        \"mean\": total / n,\n"
            "        \"p50\": values[n // 2],\n"
            "        \"p90\": values[(n * 90) // 100],\n"
            "        \"p99\": values[(n * 99) // 100],\n"
            "        \"max\": values[n - 1],\n"
            "    }\n"
        ),
        "default_args": {},
    },
)

WORKLOAD_BY_NAME = {w["name"]: w for w in WORKLOADS}


def choose_args(workload_name: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pick workload args from a discovery fetch of the actual dataset.

    Region names / units ranges are Slice A's choice, so hard-coding them
    here could silently benchmark an empty filter. One untimed fetch-raw
    per dataset size (also used for the row-count sanity check) lets the
    filter target the most common region with a ~75th-percentile units
    threshold, whatever the generator produces.
    """
    workload = WORKLOAD_BY_NAME[workload_name]
    args = dict(workload["default_args"])
    if workload_name == "filter-count" and rows:
        counts: dict[Any, int] = {}
        for r in rows:
            region = r.get("region")
            counts[region] = counts.get(region, 0) + 1
        if counts:
            args["region"] = max(counts, key=lambda k: counts[k])
        units = sorted(r.get("units", 0) for r in rows)
        if units:
            args["min_units"] = units[(len(units) * 3) // 4]
    return args


# --------------------------------------------------------------------------
# Sandbox-subset validation of workload sources (contract subset). The real
# enforcement is Slice A's interpreter; this is a cheap guard so a bench
# workload can never drift outside the subset and fail only at run time.
# --------------------------------------------------------------------------

WHITELISTED_BUILTINS = frozenset({
    "len", "sum", "min", "max", "sorted", "abs", "round", "int", "float",
    "str", "bool", "list", "dict", "set", "tuple", "range", "enumerate",
    "zip",
})
WHITELISTED_METHODS = frozenset({
    "get", "keys", "values", "items",                 # dict
    "lower", "upper", "strip", "split",               # str
    "startswith", "endswith",                         # str
    "append",                                         # list
})

_ALLOWED_NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg,
    ast.Return, ast.Assign, ast.AugAssign, ast.Expr,
    ast.If, ast.For, ast.While, ast.Break, ast.Continue, ast.Pass,
    ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
    ast.USub, ast.UAdd, ast.Not, ast.Invert,
    ast.And, ast.Or,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.Is, ast.IsNot,
    ast.Call, ast.keyword, ast.Name, ast.Load, ast.Store,
    ast.Constant, ast.List, ast.Tuple, ast.Set, ast.Dict,
    ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
    ast.comprehension, ast.Subscript, ast.Slice, ast.Attribute,
    ast.Lambda,  # contract: local values only; workloads don't use it
)


def validate_subset_source(source: str) -> list[str]:
    """Return a list of subset violations in ``source`` ([] means valid).

    Checks the shape the contract binds: exactly one top-level
    ``def f(rows, ...)``, only allowed AST nodes, attribute access only to
    whitelisted methods, calls only to whitelisted builtins / whitelisted
    methods / locally defined functions, no dunders, and every loaded name
    defined locally or whitelisted.
    """
    problems: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"syntax error: {exc}"]

    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        return ["source must be a single function definition"]
    fn = tree.body[0]
    if fn.decorator_list:
        problems.append("decorators are not in the subset")
    params = [a.arg for a in fn.args.args]
    if not params or params[0] != "rows":
        problems.append("first parameter must be 'rows'")
    if fn.args.vararg or fn.args.kwarg or fn.args.kwonlyargs:
        problems.append("*args/**kwargs/keyword-only params are not in the subset")

    defined: set[str] = set(params)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            defined.add(node.name)
            defined.update(a.arg for a in node.args.args)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            defined.add(node.id)
        elif isinstance(node, ast.comprehension):
            for sub in ast.walk(node.target):
                if isinstance(sub, ast.Name):
                    defined.add(sub.id)
        elif isinstance(node, ast.Lambda):
            defined.update(a.arg for a in node.args.args)

    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            problems.append(f"node {type(node).__name__} is not in the subset")
            continue
        if isinstance(node, ast.Attribute):
            if node.attr not in WHITELISTED_METHODS:
                problems.append(f"attribute {node.attr!r} is not whitelisted")
            if "__" in node.attr:
                problems.append(f"dunder attribute {node.attr!r} is forbidden")
        elif isinstance(node, ast.Name):
            if "__" in node.id:
                problems.append(f"dunder name {node.id!r} is forbidden")
            elif isinstance(node.ctx, ast.Load) and \
                    node.id not in defined and node.id not in WHITELISTED_BUILTINS:
                problems.append(f"name {node.id!r} is not defined locally or whitelisted")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                if func.id not in WHITELISTED_BUILTINS and func.id not in defined:
                    problems.append(f"call to {func.id!r} is not whitelisted")
            elif isinstance(func, ast.Attribute):
                if func.attr not in WHITELISTED_METHODS:
                    problems.append(f"method call {func.attr!r} is not whitelisted")
            else:
                problems.append("call target must be a name or whitelisted method")
            for kw in node.keywords:
                if kw.arg is None:
                    problems.append("**kwargs in calls are not in the subset")
    return problems


# --------------------------------------------------------------------------
# Core adapter (Slice A). Everything Slice-A-shaped goes through here so
# integration reconciliation is a one-place change, and tests can inject a
# mock core with the same shape.
# --------------------------------------------------------------------------

@dataclass
class Core:
    client_factory: Callable[[str, int], Any]
    serve: Callable[[int, int], Any]
    run_function: Callable[[str, list, dict], Any]
    interface_notes: list[str] = field(default_factory=list)


def _first_attr(obj: Any, names: tuple[str, ...]) -> tuple[Optional[Any], Optional[str]]:
    for name in names:
        attr = getattr(obj, name, None)
        if attr is not None:
            return attr, name
    return None, None


def load_core() -> Core:
    """Import Slice A defensively; raise BenchUnavailable with the expected
    interface if anything is missing or renamed beyond the known aliases."""
    import importlib

    notes: list[str] = []
    missing: list[str] = []
    modules: dict[str, Any] = {}
    for mod_name in ("teleport.client", "teleport.server", "teleport.sandbox"):
        try:
            modules[mod_name] = importlib.import_module(mod_name)
        except Exception as exc:  # ImportError or a broken module
            missing.append(f"{mod_name} ({type(exc).__name__}: {exc})")
    if missing:
        raise BenchUnavailable(
            "Teleport core (Slice A) is not available: missing "
            + "; ".join(missing) + "\n" + EXPECTED_INTERFACE)

    client_cls, name = _first_attr(modules["teleport.client"], ("Client",))
    if client_cls is None:
        missing.append("teleport.client.Client")
    serve, name = _first_attr(
        modules["teleport.server"], ("serve", "serve_in_thread", "run_server"))
    if serve is None:
        missing.append("teleport.server.serve")
    elif name != "serve":
        notes.append(f"server helper is teleport.server.{name}, not serve")
    run_fn, name = _first_attr(
        modules["teleport.sandbox"], ("run_function", "run", "execute"))
    if run_fn is None:
        missing.append("teleport.sandbox.run_function")
    elif name != "run_function":
        notes.append(f"sandbox entry is teleport.sandbox.{name}, not run_function")
    if missing:
        raise BenchUnavailable(
            "Teleport core (Slice A) interface mismatch: missing "
            + "; ".join(missing) + "\n" + EXPECTED_INTERFACE)
    return Core(client_factory=client_cls, serve=serve,
                run_function=run_fn, interface_notes=notes)


@contextlib.contextmanager
def running_server(core: Core, host: str, port: int, dataset_size: int):
    """Start the server however ``serve`` is shaped, wait until it accepts.

    Handles: context manager factory, returns a handle with
    start/shutdown/close/stop, or blocks forever (daemon thread; the bench
    process exiting is the teardown, so each size uses a fresh port).
    Assumes the server accepts more than one sequential connection (the
    readiness probe plus the bench client).
    """
    outcome: queue.Queue = queue.Queue()

    def _start() -> None:
        try:
            outcome.put(("ok", core.serve(port, dataset_size)))
        except Exception as exc:  # surfaced below if it failed fast
            outcome.put(("error", exc))

    thread = threading.Thread(target=_start, daemon=True,
                              name=f"teleport-server-{dataset_size}")
    thread.start()

    handle: Any = None
    cm = None
    try:
        status, payload = outcome.get(timeout=0.5)
        if status == "error":
            raise BenchUnavailable(
                f"teleport.server.serve({port}, {dataset_size}) failed: "
                f"{payload!r}\n" + EXPECTED_INTERFACE)
        handle = payload
    except queue.Empty:
        handle = None  # still running: assume a blocking serve()

    if handle is not None and hasattr(handle, "__enter__"):
        cm = handle
        handle = cm.__enter__()
    elif handle is not None and hasattr(handle, "start"):
        handle.start()

    deadline = time.monotonic() + 15.0
    while True:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                break
        except OSError:
            if time.monotonic() > deadline:
                raise BenchUnavailable(
                    f"server did not accept on {host}:{port} within 15s "
                    f"(dataset_size={dataset_size})")
            time.sleep(0.02)

    try:
        yield handle
    finally:
        if cm is not None:
            cm.__exit__(None, None, None)
        elif handle is not None:
            for method in ("shutdown", "close", "stop"):
                fn = getattr(handle, method, None)
                if callable(fn):
                    with contextlib.suppress(Exception):
                        fn()
                    break


def _open_client(core: Core, host: str, port: int) -> Any:
    client = core.client_factory(host, port)
    if hasattr(client, "__enter__"):
        client = client.__enter__()
    connect = getattr(client, "connect", None)
    if callable(connect):
        connect()
    return client


def _close_client(client: Any) -> None:
    for method in ("close", "__exit__"):
        fn = getattr(client, method, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                fn() if method == "close" else fn(None, None, None)
            return


def _call_hello(client: Any) -> dict[str, Any]:
    hello = getattr(client, "hello", None)
    if not callable(hello):
        return {"note": "client has no hello(); skipped"}
    result = hello()
    return result if isinstance(result, dict) else {"hello": result}


def _split_value_stats(result: Any) -> tuple[Any, dict[str, Any]]:
    """Normalise (value, stats) | {'value':..,'stats':..} | bare value."""
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        return result[0], result[1]
    if isinstance(result, dict) and "value" in result and "stats" in result:
        stats = result["stats"] if isinstance(result["stats"], dict) else {}
        return result["value"], stats
    return result, {}


def _call_teleport(client: Any, source: str, args: dict) -> tuple[Any, dict]:
    fn, _ = _first_attr(client, ("teleport", "call", "run", "execute"))
    if fn is None:
        raise BenchUnavailable(
            "client has no teleport(source, args) method\n" + EXPECTED_INTERFACE)
    return _split_value_stats(fn(source, args))


def _call_fetch_raw(client: Any) -> list:
    fn, _ = _first_attr(client, ("fetch_raw", "fetch_all", "get_rows"))
    if fn is None:
        raise BenchUnavailable(
            "client has no fetch_raw() method\n" + EXPECTED_INTERFACE)
    rows = fn()
    if isinstance(rows, tuple) and rows and isinstance(rows[0], list):
        rows = rows[0]  # RawResult(rows, stats)
    if isinstance(rows, dict) and "rows" in rows:
        rows = rows["rows"]
    if not isinstance(rows, list):
        raise BenchUnavailable(f"fetch_raw() returned {type(rows).__name__}, expected list of rows")
    return rows


def _call_run_function(core: Core, source: str, rows: list, args: dict) -> Any:
    result = core.run_function(source, rows, args)
    if hasattr(result, "value"):  # SandboxResult(value, steps, duration_ms)
        return result.value
    value, _stats = _split_value_stats(result)
    return value


# --------------------------------------------------------------------------
# Byte accounting. Teleport bytes come from server stats when provided;
# otherwise (and always for fetch-raw, whose API returns only rows) they
# are estimated as the contract wire frame: 4-byte BE length + compact
# UTF-8 JSON of the message. Every figure records which source it came
# from, so estimated numbers are never presented as measured.
# --------------------------------------------------------------------------

def _frame_bytes(message: dict[str, Any]) -> int:
    return 4 + len(json.dumps(message, separators=(",", ":"),
                              ensure_ascii=False).encode("utf-8"))


def teleport_bytes(stats: dict, source: str, args: dict, value: Any) -> dict[str, Any]:
    up = next((stats[k] for k in
               ("bytes_up", "request_bytes", "bytes_out", "sent_bytes")
               if isinstance(stats.get(k), (int, float))), None)
    down = next((stats[k] for k in
                 ("bytes_down", "response_bytes", "bytes_in", "received_bytes")
                 if isinstance(stats.get(k), (int, float))), None)
    if up is not None and down is not None:
        return {"bytes_up": int(up), "bytes_down": int(down),
                "bytes_total": int(up) + int(down), "bytes_source": "server-stats"}
    up = _frame_bytes({"type": "TELEPORT", "id": 1, "source": source, "args": args})
    down = _frame_bytes({"type": "RESULT", "id": 1, "value": value, "stats": stats})
    return {"bytes_up": up, "bytes_down": down, "bytes_total": up + down,
            "bytes_source": "estimated-frame"}


def fetch_raw_bytes(rows: list) -> dict[str, Any]:
    up = _frame_bytes({"type": "FETCH_RAW", "id": 1})
    down = _frame_bytes({"type": "RAW_RESULT", "id": 1, "rows": rows})
    return {"bytes_up": up, "bytes_down": down, "bytes_total": up + down,
            "bytes_source": "estimated-frame"}


# --------------------------------------------------------------------------
# Benchmark driver
# --------------------------------------------------------------------------

def _latency_summary(samples_ms: list[float]) -> dict[str, Any]:
    return {
        "repetitions": len(samples_ms),
        "median_ms": statistics.median(samples_ms),
        "min_ms": min(samples_ms),
        "max_ms": max(samples_ms),
        "mean_ms": statistics.fmean(samples_ms),
    }


def _values_match(a: Any, b: Any) -> bool:
    """Deep equality with float tolerance (JSON round-trip vs local)."""
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) \
            and abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(a)))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_values_match(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_values_match(x, y) for x, y in zip(a, b))
    return a == b


def _free_port(host: str) -> int:
    with socket.socket() as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _bench_workload(core: Core, client: Any, workload: dict,
                    args: dict, reps: int) -> dict[str, Any]:
    source = workload["source"]
    entry: dict[str, Any] = {
        "name": workload["name"],
        "description": workload["description"],
        "args": args,
        "source_bytes": len(source.encode("utf-8")),
    }
    try:
        # Warmup (untimed): also the correctness cross-check. Teleport and
        # local-sandbox-on-fetched-rows must agree, or the comparison is
        # meaningless and we say so in the results instead of hiding it.
        warm_value, _ = _call_teleport(client, source, args)
        warm_rows = _call_fetch_raw(client)
        local_value = _call_run_function(core, source, warm_rows, args)
        entry["result"] = warm_value
        entry["results_match"] = _values_match(warm_value, local_value)

        teleport_ms: list[float] = []
        teleport_byte_rows: list[dict] = []
        fetch_ms: list[float] = []
        fetch_only_ms: list[float] = []
        local_ms: list[float] = []
        fetch_byte_rows: list[dict] = []

        for _ in range(reps):
            start = time.perf_counter()
            value, stats = _call_teleport(client, source, args)
            teleport_ms.append((time.perf_counter() - start) * 1000.0)
            teleport_byte_rows.append(teleport_bytes(stats, source, args, value))

            start = time.perf_counter()
            rows = _call_fetch_raw(client)
            fetched_at = time.perf_counter()
            _call_run_function(core, source, rows, args)
            done_at = time.perf_counter()
            fetch_only_ms.append((fetched_at - start) * 1000.0)
            local_ms.append((done_at - fetched_at) * 1000.0)
            fetch_ms.append((done_at - start) * 1000.0)
            fetch_byte_rows.append(fetch_raw_bytes(rows))

        def median_bytes(rows_: list[dict]) -> dict[str, Any]:
            return {
                "bytes_up": int(statistics.median(r["bytes_up"] for r in rows_)),
                "bytes_down": int(statistics.median(r["bytes_down"] for r in rows_)),
                "bytes_total": int(statistics.median(r["bytes_total"] for r in rows_)),
                "bytes_source": rows_[0]["bytes_source"],
            }

        entry["teleport"] = {**_latency_summary(teleport_ms),
                             **median_bytes(teleport_byte_rows)}
        entry["fetch_raw"] = {**_latency_summary(fetch_ms),
                              **median_bytes(fetch_byte_rows),
                              "fetch_only_median_ms": statistics.median(fetch_only_ms),
                              "local_compute_median_ms": statistics.median(local_ms)}
        entry["speedup_median"] = (
            entry["fetch_raw"]["median_ms"] / entry["teleport"]["median_ms"]
            if entry["teleport"]["median_ms"] > 0 else None)
        entry["byte_reduction_ratio"] = (
            entry["fetch_raw"]["bytes_total"] / entry["teleport"]["bytes_total"]
            if entry["teleport"]["bytes_total"] > 0 else None)
    except Exception as exc:
        # A workload that blows the step budget at 100k, say, is a result,
        # not a reason to lose the other eleven measurements.
        entry["error"] = f"{type(exc).__name__}: {exc}"
    return entry


def run_benchmark(core: Core, sizes: tuple[int, ...] = DEFAULT_SIZES,
                  reps: Optional[int] = None, host: str = "127.0.0.1",
                  log: Callable[[str], None] = print) -> dict[str, Any]:
    """Run all workloads at each size; return the results document."""
    results: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "host": host,
        },
        "methodology": {
            "transport": "TCP localhost, one reused connection per dataset "
                         "size; connect + HELLO excluded from timings",
            "teleport_timing": "client.teleport(source, args) round trip",
            "fetch_raw_timing": "client.fetch_raw() + local "
                                "sandbox.run_function(source, rows, args); "
                                "fetch-only and local-compute medians also "
                                "reported separately",
            "latency": "median of repetitions (min/max/mean also recorded); "
                       "one untimed warmup per workload, which doubles as "
                       "the teleport-vs-local correctness check",
            "bytes": "teleport from server stats when provided "
                     "(bytes_in=client->server, bytes_out=server->client), "
                     "else estimated contract frame (4-byte BE length + "
                     "compact JSON); fetch-raw always estimated-frame "
                     "because fetch_raw() returns rows only. Each figure "
                     "carries bytes_source saying which.",
            "args": "filter-count args chosen from one untimed discovery "
                    "fetch per size (most common region, ~75th-percentile "
                    "units) so selectivity is meaningful for any dataset "
                    "generator",
            "repetitions": reps if reps is not None else
                           {str(k): v for k, v in DEFAULT_REPS.items()},
        },
        "caveats": [
            "Localhost: latency excludes real network RTT and bandwidth, "
            "which is exactly where teleport wins; byte counts are the "
            "portable result, latency ratios are a lower bound.",
            "Fetch-raw baseline is naive JSON of every row. Columnar "
            "encoding, compression, projection, or server-side filtering "
            "(i.e. a query API) would shrink its bytes a lot; teleport's "
            "advantage is against shipping the dataset, not against a "
            "good query engine.",
            "Compute is the same interpreter on the same CPU both ways; "
            "teleport does not make the function faster, it avoids moving "
            "the data and re-parsing it client-side.",
            "Results are small by construction. A function returning most "
            "of the dataset gains nothing and pays source upload.",
            "One client, no concurrency, no TLS/auth, warm caches, "
            "dataset resident in server memory.",
        ],
        "interface_notes": core.interface_notes,
        "sizes": [],
    }

    for size in sizes:
        size_reps = reps if reps is not None else DEFAULT_REPS.get(size, 5)
        port = _free_port(host)
        log(f"dataset_size={size} port={port} reps={size_reps}")
        with running_server(core, host, port, size):
            client = _open_client(core, host, port)
            try:
                hello = _call_hello(client)
                discovery_rows = _call_fetch_raw(client)
                size_entry: dict[str, Any] = {
                    "dataset_size": size,
                    "actual_rows": len(discovery_rows),
                    "hello": hello,
                    "workloads": [],
                }
                if len(discovery_rows) != size:
                    size_entry["note"] = (
                        f"fetch_raw returned {len(discovery_rows)} rows for "
                        f"dataset_size={size}")
                for workload in WORKLOADS:
                    args = choose_args(workload["name"], discovery_rows)
                    entry = _bench_workload(core, client, workload, args, size_reps)
                    size_entry["workloads"].append(entry)
                    if "error" in entry:
                        log(f"  {workload['name']}: ERROR {entry['error']}")
                    else:
                        log(f"  {workload['name']}: "
                            f"teleport {entry['teleport']['median_ms']:.2f} ms / "
                            f"{entry['teleport']['bytes_total']} B, "
                            f"fetch-raw {entry['fetch_raw']['median_ms']:.2f} ms / "
                            f"{entry['fetch_raw']['bytes_total']} B, "
                            f"match={entry['results_match']}")
                results["sizes"].append(size_entry)
            finally:
                _close_client(client)
    return results


def write_results(results: dict[str, Any], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return out_path


def main(argv: Optional[list[str]] = None, core: Optional[Core] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Teleport RPC benchmark: teleport vs fetch-raw.")
    parser.add_argument("--quick", action="store_true",
                        help="1k rows, 3 reps (smoke run)")
    parser.add_argument("--sizes", default=None,
                        help="comma-separated dataset sizes, e.g. 1000,10000")
    parser.add_argument("--reps", type=int, default=None,
                        help="repetitions per workload (default: per-size)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--out", default=str(Path(__file__).resolve().parent
                                             / "results.json"),
                        help="results JSON path (default bench/results.json)")
    args = parser.parse_args(argv)

    # Fail fast if a workload ever drifts outside the sandbox subset.
    for workload in WORKLOADS:
        problems = validate_subset_source(workload["source"])
        if problems:
            print(f"workload {workload['name']} violates the sandbox subset: "
                  + "; ".join(problems), file=sys.stderr)
            return 2

    if core is None:
        try:
            core = load_core()
        except BenchUnavailable as exc:
            print(str(exc), file=sys.stderr)
            return 2

    if args.sizes:
        sizes = tuple(int(s) for s in args.sizes.split(",") if s.strip())
    elif args.quick:
        sizes = QUICK_SIZES
    else:
        sizes = DEFAULT_SIZES
    reps = args.reps if args.reps is not None else (QUICK_REPS if args.quick else None)

    results = run_benchmark(core, sizes=sizes, reps=reps, host=args.host)
    out = write_results(results, Path(args.out))
    print(f"wrote {out}")
    failed = [w["name"] for s in results["sizes"] for w in s["workloads"]
              if "error" in w or w.get("results_match") is False]
    if failed:
        print(f"warning: workloads with errors/mismatches: {failed}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
