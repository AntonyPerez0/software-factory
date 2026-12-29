"""`factory <command>`. Each module registers its own commands."""

from __future__ import annotations

import argparse
import importlib
import os
import signal
import sys
import threading

from factory.model import FactoryError

MODULES = ("setup", "gate", "queue", "mutate", "sim", "bench", "blinded", "projects", "idea", "skilleval", "audit", "stats")
# Commands that start agents or land work. An agent that the factory started may not run them, or it could start a factory of its own.
OPERATOR_ONLY = ("idea", "coordinate", "work", "build", "review", "approve", "submit", "revert", "queue", "skill eval", "skill ablate", "audit")


def _stop_like_ctrl_c() -> None:
    """Agents run in their own sessions, so only our own clean-up can stop them. A signal that would just end us skips it."""
    if threading.current_thread() is threading.main_thread():
        for sig in filter(None, (getattr(signal, name, None) for name in ("SIGTERM", "SIGHUP"))):
            if signal.getsignal(sig) is signal.SIG_DFL:  # nohup ignores SIGHUP, and that must hold
                signal.signal(sig, signal.default_int_handler)


def main(argv: list[str] | None = None) -> int:
    _stop_like_ctrl_c()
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
    except KeyboardInterrupt:
        print("factory: stopped" + (". `factory idea --resume` goes on from here" if args.command == "idea" else ""), file=sys.stderr)
        return 130
