#!/usr/bin/env python3
"""Compatibility entrypoint for ``pallas plugin community author``."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pallas.console.cli.commands.community_plugin_author_cmd import cmd_validate_index  # noqa: E402
from pallas.console.cli.main import main as pallas_main  # noqa: E402

__all__ = ["cmd_validate_index", "main"]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    return pallas_main(["plugin", "community", "author", *args])


if __name__ == "__main__":
    raise SystemExit(main())
