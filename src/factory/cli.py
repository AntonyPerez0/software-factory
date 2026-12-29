"""`factory <command>`. Each module registers its own commands."""

from __future__ import annotations

import argparse
import importlib
import os
import sys

from factory.model import FactoryError

MODULES = ("setup", "gate", "queue", "mutate", "sim", "bench", "blinded", "projects", "idea", "skilleval", "audit", "stats")
# Commands that start agents or land work. An agent that the factory started may not run them, or it could start a factory of its own.
OPERATOR_ONLY = ("idea", "coordinate", "work", "build", "review", "approve", "submit", "revert", "queue", "skill eval", "skill ablate", "audit")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="factory", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in MODULES:
        importlib.import_module(f"factory.{name}").register(sub)
    args = parser.parse_args(argv)
    command = f"{args.command} {getattr(args, 'skill_command', '')}".strip()
    if os.environ.get("FACTORY_AGENT") and command.startswith(OPERATOR_ONLY):
        print(f"factory: `{command}` is not for agents the factory started. Leave your change in this directory; the factory takes it from here.", file=sys.stderr)
        return 2
    try:
        return args.func(args) or 0
    except FactoryError as e:
        print(f"factory: {e}", file=sys.stderr)
        return 2
