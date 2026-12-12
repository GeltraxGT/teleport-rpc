"""Teleport RPC: code moves to the data.

Ship a small sandboxed function to the server; it executes next to the
dataset; only the result returns. See CONTRACT.md.
"""

__version__ = "0.1.0"

__all__ = [
    "Limits",
    "SandboxError",
    "SandboxResult",
    "TeleportClient",
    "TeleportError",
    "TeleportResult",
    "TeleportServer",
    "generate_rows",
    "run_function",
    "__version__",
]

_EXPORTS = {
    "Limits": ".sandbox",
    "SandboxError": ".sandbox",
    "SandboxResult": ".sandbox",
    "run_function": ".sandbox",
    "TeleportClient": ".client",
    "TeleportError": ".client",
    "TeleportResult": ".client",
    "TeleportServer": ".server",
    "generate_rows": ".dataset",
}


def __getattr__(name):
    # Lazy exports: importing the package must not import the server
    # module (python3 -m teleport.server would execute it twice).
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(module_name, __name__)
    return getattr(module, name)
