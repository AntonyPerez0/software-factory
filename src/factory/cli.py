"""`factory <command>`. Each module registers its own commands."""

from __future__ import annotations

import argparse
import importlib
import sys

from factory.model import FactoryError

MODULES = ("setup", "gate", "queue", "mutate", "sim", "bench", "blinded", "projects", "skilleval", "audit", "stats")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="factory", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in MODULES:
        importlib.import_module(f"factory.{name}").register(sub)
    args = parser.parse_args(argv)
    try:
        return args.func(args) or 0
    except FactoryError as e:
        print(f"factory: {e}", file=sys.stderr)
        return 2
