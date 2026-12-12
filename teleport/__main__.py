"""Allow `python -m teleport ...` as an alias for the `teleport` CLI."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
