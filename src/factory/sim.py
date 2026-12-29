"""Deterministic simulation: one seed replays one run, byte for byte."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from factory import config
from factory.config import Sim
from factory.gitio import Repo
from factory.model import CheckResult, FactoryError, Verdict


def _run(tree: Path, s: Sim, seed: int):
    from factory.gate import run_command  # gate imports this module

    return run_command(s.run.replace("{seed}", str(seed)), tree, s.timeout)


def _first_difference(a: str, b: str) -> str:
    left, right = a.splitlines(keepends=True), b.splitlines(keepends=True)
    n = next((i for i, (x, y) in enumerate(zip(left, right)) if x != y), min(len(left), len(right)))
    x, y = (repr(lines[n][:200]) if n < len(lines) else "nothing" for lines in (left, right))
    return f"line {n + 1} was {x}, then {y}"


def sim_check(tree: Path, s: Sim) -> CheckResult:
    began = time.monotonic()

    def result(verdict: Verdict, work: int, detail: str) -> CheckResult:
        return CheckResult("sim", verdict, work, time.monotonic() - began, detail)

    outputs = set()
    for seed in range(s.seeds):
        first = _run(tree, s, seed)
        if first.code in (126, 127):
            return result(Verdict.ERROR, seed, f"the simulation command cannot run: {s.run}\n{first.output[-2000:]}")
        if first.code is None:
            return result(Verdict.RED, seed + 1, f"seed {seed} timed out after {s.timeout}s. Replay: factory sim --seed {seed}\n{first.output[-2000:]}")
        second = _run(tree, s, seed)
        if first.code != second.code or first.output != second.output:
            how = f"exit {first.code}, then {second.code}" if first.code != second.code else _first_difference(first.output, second.output)
            return result(Verdict.RED, seed + 1, f"seed {seed} is not deterministic: {how}")
        if first.code != 0:
            return result(Verdict.RED, seed + 1, f"seed {seed} exited {first.code}. Replay: factory sim --seed {seed}\n{first.output[-2000:]}")
        if not first.output.strip():
            return result(Verdict.RED, seed, f"seed {seed} printed nothing, so a replay proves nothing; print the event trace")
        outputs.add(first.output)
    detail = f"{s.seeds} seeds replayed byte for byte"
    if s.seeds > 1 and len(outputs) == 1:
        detail += "; every seed printed the same output, so check that the simulation uses its seed"
    return result(Verdict.GREEN, s.seeds, detail)


def working_config() -> tuple[Repo, config.Config]:
    """The repo at its top level, with factory.toml as it is on disk now."""
    repo = Repo(Repo(".").git("rev-parse", "--show-toplevel"))
    path = repo.root / config.CONFIG_PATH
    if not path.is_file():
        raise FactoryError(f"no {config.CONFIG_PATH} in {repo.root}; run `factory init`")
    return repo, config.parse(path.read_text(encoding="utf-8"))


def _command(args: argparse.Namespace) -> int:
    repo, cfg = working_config()
    if cfg.sim is None:
        raise FactoryError(f"no [sim] section in {config.CONFIG_PATH}")
    if args.seed is None:
        r = sim_check(repo.root, cfg.sim)
        print(f"sim {r.verdict}: {r.detail}")
        return {Verdict.GREEN: 0, Verdict.RED: 1, Verdict.ERROR: 2}[r.verdict]
    ran = _run(repo.root, cfg.sim, args.seed)
    sys.stdout.write(ran.output)
    if ran.code is None:
        print(f"factory: timed out after {cfg.sim.timeout}s", file=sys.stderr)
        return 1
    return ran.code


def register(sub) -> None:
    p = sub.add_parser("sim", help="run every simulation seed twice, or replay one")
    p.add_argument("--seed", type=int, help="replay this seed and print its output unchanged")
    p.set_defaults(func=_command)
