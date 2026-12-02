"""Compatibility entrypoint for older shortcuts; opens the local web UI."""
from __future__ import annotations

from . import web_local


def main(argv: list[str] | None = None) -> int:
    return web_local.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
