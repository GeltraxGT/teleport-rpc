"""Command-line interface for Teleport RPC.

Exit codes: 0 = success, 2 = usage / bad input, 1 = runtime failure
(including the core client/server modules not being present yet).

The core (``teleport.client`` / ``teleport.server``, slice A) is imported
lazily inside each command so that ``--help`` and argument validation work
in a tree where the core has not landed, and so a missing core produces a
clear, actionable error instead of a traceback at import time.

Because the CLI was written in parallel with the core, the adapter below
accepts the reasonable shapes of that API (a ``serve`` function or a
``TeleportServer`` class; a ``TeleportClient`` class or a module-level
call function) and inspects signatures rather than assuming one spelling.
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import sys
import threading

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_SIZE = 10_000
SIZE_CHOICES = (1_000, 10_000, 100_000)

DEMO_SOURCE = '''def f(rows, region):
    total = 0
    count = 0
    for row in rows:
        if row["region"] == region:
            total += row["units"] * row["price_cents"]
            count += 1
    return {"region": region, "orders": count, "revenue_cents": total}
'''
DEMO_ARGS = {"region": "north"}


class CoreMissingError(RuntimeError):
    """The slice-A core modules are not importable."""


class CliError(RuntimeError):
    """Runtime failure reported to the user without a traceback."""


def _load_module(name: str):
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        raise CoreMissingError(
            f"teleport core is not available: could not import {name} ({exc}). "
            "The client/server core (slice A) has not landed in this tree yet; "
            "install/merge it, then retry. `teleport --help` works without it."
        ) from exc


def _accepted_kwargs(callable_obj, candidates: dict) -> dict:
    """Filter *candidates* to names the callable actually accepts."""
    try:
        params = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return dict(candidates)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidates)
    return {k: v for k, v in candidates.items() if k in params}


def _first_attr(module, names):
    for name in names:
        obj = getattr(module, name, None)
        if obj is not None:
            return obj
    return None


def _make_server(server_mod, host: str, port: int, size: int):
    """Return (server_object_or_None, blocking_serve_callable)."""
    serve_fn = _first_attr(server_mod, ("serve", "run_server", "main"))
    cls = _first_attr(
        server_mod, ("TeleportServer", "Server", "TeleportRPCServer")
    )
    if cls is not None:
        kwargs = _accepted_kwargs(
            cls,
            {
                "host": host,
                "port": port,
                "size": size,
                "dataset_size": size,
                "rows": size,
                "n": size,
                "address": (host, port),
            },
        )
        try:
            server = cls(**kwargs) if kwargs else cls(host, port)
        except TypeError:
            server = cls(host, port)
        return server, None
    if serve_fn is not None:
        return None, serve_fn
    raise CliError(
        "teleport.server exposes neither a server class "
        "(TeleportServer/Server) nor a serve() function; cannot start."
    )


def _call_serve_fn(serve_fn, host: str, port: int, size: int):
    kwargs = _accepted_kwargs(
        serve_fn,
        {
            "host": host,
            "port": port,
            "size": size,
            "dataset_size": size,
            "rows": size,
            "n": size,
        },
    )
    if kwargs:
        return serve_fn(**kwargs)
    return serve_fn(host, port)


def _serve_blocking(server) -> None:
    for name in ("serve_forever", "serve", "run", "start"):
        method = getattr(server, name, None)
        if callable(method):
            method()
            # start() may be non-blocking; join its thread if it has one.
            thread = getattr(server, "thread", None) or getattr(
                server, "_thread", None
            )
            if name == "start" and thread is not None:
                thread.join()
            return
    raise CliError("server object has no serve_forever()/serve()/run() method.")


def _server_port(server, fallback: int) -> int:
    for attr in ("port", "actual_port", "bound_port"):
        value = getattr(server, attr, None)
        if isinstance(value, int) and value:
            return value
    sock = getattr(server, "socket", None) or getattr(server, "_socket", None)
    if sock is not None:
        try:
            return int(sock.getsockname()[1])
        except Exception:
            pass
    server_address = getattr(server, "server_address", None)
    if server_address:
        try:
            return int(server_address[1])
        except Exception:
            pass
    return fallback


def _stop_server(server) -> None:
    for name in ("shutdown", "stop", "close"):
        method = getattr(server, name, None)
        if callable(method):
            try:
                method()
            except Exception:
                pass
            return


def _unwrap_result(result):
    """Return (value, stats_or_None) from whatever the client returns."""
    if isinstance(result, dict) and "value" in result and (
        "stats" in result or result.get("type") == "RESULT" or "id" in result
    ):
        return result["value"], result.get("stats")
    value = getattr(result, "value", None)
    if value is not None or hasattr(result, "value"):
        return value, getattr(result, "stats", None)
    return result, None


def _call_client(client_mod, source: str, args: dict, host: str, port: int):
    cls = _first_attr(client_mod, ("TeleportClient", "Client", "TeleportRPCClient"))
    if cls is not None:
        kwargs = _accepted_kwargs(
            cls, {"host": host, "port": port, "address": (host, port)}
        )
        try:
            client = cls(**kwargs) if kwargs else cls(host, port)
        except TypeError:
            client = cls(host, port)
        try:
            # Prefer a context manager if the client offers one.
            if hasattr(client, "__enter__") and hasattr(client, "__exit__"):
                with client as entered:
                    return _invoke(entered or client, source, args)
            return _invoke(client, source, args)
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
    fn = _first_attr(client_mod, ("teleport", "run", "call", "execute"))
    if fn is None:
        raise CliError(
            "teleport.client exposes neither a client class "
            "(TeleportClient/Client) nor a teleport()/run() function."
        )
    params = {}
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        pass
    kwargs = _accepted_kwargs(
        fn, {"host": host, "port": port, "args": args, "source": source}
    )
    if "source" in kwargs:
        return fn(**kwargs)
    if "args" in params or "host" in params or "port" in params:
        return fn(source, **kwargs)
    if args:
        return fn(source, args, host, port)
    return fn(source, host, port)


def _invoke(client, source: str, args: dict):
    method = _first_attr(client, ("teleport", "run", "call", "execute", "invoke"))
    if method is None:
        raise CliError(
            "client object has no teleport()/run()/call() method."
        )
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        params = {}
    if "args" in params:
        return method(source, args=args)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return method(source, **args)
    # Positional second parameter (whatever it is named) takes the args dict;
    # a lone `source` parameter means args are bound by keyword names.
    positional = [
        p
        for p in params.values()
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2:
        return method(source, args)
    if args:
        return method(source, **args)
    return method(source)


def _print_result(result, out) -> None:
    value, stats = _unwrap_result(result)
    print(json.dumps(value, indent=2, sort_keys=True, default=str), file=out)
    if stats:
        print(f"stats: {json.dumps(stats, sort_keys=True, default=str)}", file=out)


def cmd_serve(args, out, err) -> int:
    server_mod = _load_module("teleport.server")
    server, serve_fn = _make_server(server_mod, args.host, args.port, args.size)
    print(
        f"teleport server on {args.host}:{args.port} "
        f"(dataset: {args.size:,} rows) — Ctrl-C to stop",
        file=out,
    )
    try:
        if serve_fn is not None:
            _call_serve_fn(serve_fn, args.host, args.port, args.size)
        else:
            _serve_blocking(server)
    except KeyboardInterrupt:
        print("stopped", file=out)
    return 0


def cmd_run(args, out, err) -> int:
    try:
        with open(args.file, encoding="utf-8") as fh:
            source = fh.read()
    except OSError as exc:
        print(f"error: cannot read {args.file}: {exc.strerror or exc}", file=err)
        return 2
    if "def " not in source:
        print(
            f"error: {args.file} must contain a function definition, "
            "e.g. `def f(rows): ...`",
            file=err,
        )
        return 2
    fn_args: dict = {}
    if args.args:
        try:
            fn_args = json.loads(args.args)
        except json.JSONDecodeError as exc:
            print(f"error: --args is not valid JSON: {exc}", file=err)
            return 2
        if not isinstance(fn_args, dict):
            print("error: --args must be a JSON object, e.g. '{\"k\": 5}'", file=err)
            return 2
    client_mod = _load_module("teleport.client")
    result = _call_client(client_mod, source, fn_args, args.host, args.port)
    _print_result(result, out)
    return 0


def cmd_demo(args, out, err) -> int:
    """In-process server + client round trip on an ephemeral port."""
    server_mod = _load_module("teleport.server")
    client_mod = _load_module("teleport.client")
    print("Teleport RPC demo — code moves to the data.", file=out)
    print(f"Shipping this {len(DEMO_SOURCE.encode('utf-8'))}-byte function "
          f"to a server holding {args.size:,} rows:\n", file=out)
    print(DEMO_SOURCE, file=out)

    server, serve_fn = _make_server(server_mod, args.host, 0, args.size)
    if serve_fn is not None:
        # A blocking serve() with no handle can't be driven in-process;
        # run it on a daemon thread and hope it binds the requested port.
        # Port 0 would hide the bound port, so use the default port here.
        thread = threading.Thread(
            target=_call_serve_fn,
            args=(serve_fn, args.host, args.port, args.size),
            daemon=True,
        )
        thread.start()
        port = args.port
        result = _call_client(client_mod, DEMO_SOURCE, DEMO_ARGS, args.host, port)
        _print_result(result, out)
        return 0

    start = getattr(server, "start", None)
    thread = None
    if callable(start):
        start()
    else:
        thread = threading.Thread(target=_serve_blocking, args=(server,), daemon=True)
        thread.start()
    try:
        port = _server_port(server, args.port)
        result = _call_client(client_mod, DEMO_SOURCE, DEMO_ARGS, args.host, port)
    finally:
        _stop_server(server)
    print("Result (only this came back):", file=out)
    _print_result(result, out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="teleport",
        description="Teleport RPC: ship a sandboxed function to the data; "
        "only the result returns.",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p_serve = sub.add_parser("serve", help="run a teleport server")
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_serve.add_argument(
        "--size",
        type=int,
        default=DEFAULT_SIZE,
        choices=SIZE_CHOICES,
        help="dataset size in rows (default %(default)s)",
    )
    p_serve.set_defaults(func=cmd_serve)

    p_run = sub.add_parser(
        "run", help="teleport the function in FILE.py to a server"
    )
    p_run.add_argument("file", help="file containing `def f(rows, ...): ...`")
    p_run.add_argument("--host", default=DEFAULT_HOST)
    p_run.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_run.add_argument(
        "--args",
        default=None,
        metavar="JSON",
        help='JSON object of arguments bound after `rows`, e.g. \'{"k": 5}\'',
    )
    p_run.set_defaults(func=cmd_run)

    p_demo = sub.add_parser(
        "demo", help="in-process server + client example (no setup)"
    )
    p_demo.add_argument("--host", default=DEFAULT_HOST)
    p_demo.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="fallback port if the server cannot report its own")
    p_demo.add_argument(
        "--size", type=int, default=DEFAULT_SIZE, choices=SIZE_CHOICES
    )
    p_demo.set_defaults(func=cmd_demo)
    return parser


def main(argv=None, out=None, err=None) -> int:
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help(err)
        return 2
    try:
        return args.func(args, out, err)
    except CoreMissingError as exc:
        print(f"error: {exc}", file=err)
        return 1
    except CliError as exc:
        print(f"error: {exc}", file=err)
        return 1
    except (ConnectionError, OSError) as exc:
        print(f"error: could not reach the teleport server: {exc}", file=err)
        return 1
    except Exception as exc:  # server ERROR frames etc. surface as runtime failure
        print(f"error: {type(exc).__name__}: {exc}", file=err)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
