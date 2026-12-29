"""Compare one benchmark at two commits, interleaved A B B A, and say faster, slower, same or invalid.

Faster and same need every run on both sides to print the same result. Work that was left out is not speed.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shlex
import shutil
import statistics
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from factory.config import Bench
from factory.model import CheckResult, FactoryError, Verdict

METRICS = ("instructions", "cpu", "wall", "rss")
ALPHA = 0.05
MIN_GAIN = 0.02
# Two-sided sign flips over 2 pairs a round: 2 / 2**(2 * rounds) must be able to go below ALPHA.
MIN_ROUNDS = 3

# Runs one command and writes "exit wall cpu maxrss" to a file. It is a separate small process because a new
# process inherits the peak memory of whoever started it, and this one starts from a few MB, not from ours.
LAUNCHER = """
import os, sys, time
folder = sys.argv[1]
with open(folder + "/cmd", encoding="utf-8") as f:
    cmd = f.read()
out = os.open(folder + "/out", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
if os.name == "nt":
    import subprocess
    began = time.perf_counter()
    code, cpu, rss = subprocess.call(cmd, shell=True, stdout=out), 0, 0
    wall = time.perf_counter() - began
else:
    import signal
    files = [(os.POSIX_SPAWN_DUP2, out, 1)]
    began = time.perf_counter()
    pid = os.posix_spawn("/bin/sh", ["sh", "-c", cmd], os.environ, file_actions=files, setsigdef=[signal.SIGPIPE])
    _, status, used = os.wait4(pid, 0)
    wall = time.perf_counter() - began
    code, cpu = os.waitstatus_to_exitcode(status), used.ru_utime + used.ru_stime
    rss = used.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
with open(folder + "/usage", "w", encoding="utf-8") as f:
    f.write(f"{code} {wall!r} {cpu!r} {rss}")
"""


class Invalid(Exception):
    """This measurement cannot support a verdict."""


@dataclass(frozen=True)
class BenchResult:
    name: str
    metric: str
    verdict: str  # faster | slower | same | invalid
    base: tuple[float, ...] = ()
    head: tuple[float, ...] = ()
    ratio: float | None = None  # median head / median base
    p: float | None = None
    order: str = ""
    outputs: tuple[str, str] = ("", "")  # stdout hash per side, or "varies"
    reason: str = ""

    def __str__(self) -> str:
        lines = [f"{self.name}: {self.verdict}" + (f" ({self.reason})" if self.reason else "")]
        if self.ratio is not None:
            for side, xs in (("base", self.base), ("head", self.head)):
                span = f"range {_show(min(xs), self.metric)} to {_show(max(xs), self.metric)}"
                lines.append(f"  {side} median {_show(statistics.median(xs), self.metric)}, {span}, {len(xs)} runs")
            lines.append(f"  ratio {self.ratio:.4f}, p {self.p:.4f}, metric {self.metric}, order {self.order}")
            lines.append(f"  stdout {self.outputs[0]} at base, {self.outputs[1]} at head")
        return "\n".join(lines)


def _show(x: float, metric: str) -> str:
    if metric == "rss":
        return f"{x / 2**20:.1f} MB"
    return f"{x:,.0f}" if metric == "instructions" else f"{x * 1000:.2f} ms"


def measure(cmd: str, cwd: Path, metric: str, timeout: int) -> tuple[float, str]:
    """Run once. Returns the metric (seconds, bytes or a count) for that run alone, and a hash of its stdout."""
    from factory.gate import run_command  # gate imports this module

    if metric not in METRICS:
        raise Invalid(f"unknown metric {metric!r}; use {', '.join(METRICS)}")
    if os.name == "nt" and metric != "wall":
        raise Invalid(f"{metric} cannot be measured on Windows; use wall")
    if metric == "instructions" and not shutil.which("perf"):
        raise Invalid("perf is not installed, so instructions cannot be counted")
    with tempfile.TemporaryDirectory(prefix="bench-", ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        wrapped = cmd
        if metric == "instructions":
            wrapped = f"perf stat -x, -e instructions:u -o {shlex.quote(tmp + '/perf')} -- sh -c {shlex.quote(cmd)}"
        (folder / "cmd").write_text(wrapped, encoding="utf-8")
        (folder / "launch.py").write_text(LAUNCHER, encoding="utf-8")
        ran = run_command(f'"{sys.executable}" -I -S "{folder / "launch.py"}" "{tmp}"', cwd, timeout)
        if ran.code is None:
            raise Invalid(f"timed out after {timeout}s: {cmd}")
        if ran.code or not (folder / "usage").exists():
            raise Invalid(f"the launcher failed: {ran.output[-500:].strip()}")
        code, wall, cpu, rss = (folder / "usage").read_text(encoding="utf-8").split()
        counted = _instructions(folder / "perf") if metric == "instructions" else None
        if metric == "instructions" and counted is None:
            raise Invalid(f"perf could not count instructions here: {ran.output[-500:].strip() or 'counter not supported'}")
        if code != "0":
            raise Invalid(f"exited {code}: {cmd}\n{ran.output[-500:].strip()}")
        out = (folder / "out").read_bytes()
    if not out.strip():
        raise Invalid(f"printed nothing, so it may not have run: {cmd}")
    value = {"instructions": counted, "wall": float(wall), "cpu": float(cpu), "rss": float(rss)}[metric]
    return value, hashlib.sha256(out).hexdigest()[:12]


def _instructions(report: Path) -> float | None:
    if not report.exists():
        return None
    for line in report.read_text(encoding="utf-8").splitlines():
        count, *rest = line.split(",")
        if "instructions:u" in rest and count.isdigit():
            return float(count)
    return None


def paired_p(base: list[float], head: list[float]) -> float:
    """Exact two-sided permutation test. Under no change, swapping the labels inside any pair is as likely as not.

    The statistic is the rank sum, so one wild run cannot hide or create a difference.
    """
    pooled = base + head
    rank = [sum((x > y) - (x < y) for y in pooled) for x in pooled]
    shifts = [h - b for b, h in zip(rank, rank[len(base) :])]
    sums = Counter({0: 1})
    for d in shifts:
        step: Counter = Counter()
        for total, ways in sums.items():
            step[total + d] += ways
            step[total - d] += ways
        sums = step
    return sum(ways for total, ways in sums.items() if abs(total) >= abs(sum(shifts))) / 2 ** len(shifts)


def decide(base: list[float], head: list[float], max_regression: float) -> tuple[str, float, float]:
    """Verdict, ratio of medians and p for paired samples."""
    if statistics.median(base) <= 0:
        raise Invalid("the base run is too short for this clock")
    ratio, p = statistics.median(head) / statistics.median(base), paired_p(base, head)
    if p < ALPHA and ratio > 1 + max_regression:
        return "slower", ratio, p
    if p < ALPHA and ratio < 1 - MIN_GAIN:
        return "faster", ratio, p
    return "same", ratio, p


def compare(repo, base: str, sha: str, bench: Bench) -> BenchResult:
    order = "ABBA" * bench.rounds
    try:
        if bench.rounds < MIN_ROUNDS:
            raise Invalid(f"{bench.rounds} rounds can never reach p < {ALPHA}; use at least {MIN_ROUNDS}")
        with repo.checkout(base) as a, repo.checkout(sha) as b:
            trees, labels = {"A": a, "B": b}, {"A": f"base {base[:12]}", "B": f"head {sha[:12]}"}
            samples: dict[str, list[float]] = {"A": [], "B": []}
            hashes: dict[str, set[str]] = {"A": set(), "B": set()}

            def run(side: str) -> tuple[float, str]:
                try:
                    return measure(bench.run, trees[side], bench.metric, bench.timeout)
                except Invalid as e:
                    raise Invalid(f"{labels[side]}: {e}") from None

            for side in "AB":
                run(side)  # warmup, discarded
            for side in order:
                value, digest = run(side)
                samples[side].append(value)
                hashes[side].add(digest)
            verdict, ratio, p = decide(samples["A"], samples["B"], bench.max_regression)
            if bench.metric == "rss" and verdict != "slower":
                floor = measure("echo x", a, "rss", bench.timeout)[0]
                if statistics.median(samples["A"]) <= floor * 1.02:
                    raise Invalid(f"base uses less than the {_show(floor, 'rss')} this tool can see; growth could hide below it")
    except Invalid as e:
        return BenchResult(bench.name, bench.metric, "invalid", order=order, reason=str(e))
    missed = verdict == "same" and ratio > 1 + bench.max_regression
    reason = "past max_regression but within the noise; use more rounds or a steadier metric" if missed else ""
    outputs = tuple(min(h) if len(h) == 1 else "varies" for h in hashes.values())
    if verdict != "slower" and len(hashes["A"] | hashes["B"]) != 1:
        reason = f"it would be {verdict}, but not every run printed the same result, so the two sides may not have done the same work"
        verdict = "invalid"
    return BenchResult(bench.name, bench.metric, verdict, tuple(samples["A"]), tuple(samples["B"]), ratio, p, order, outputs, reason)


def named_in(run: str, paths: list[str]) -> list[str]:
    """The paths that a bench command runs: `python3 bench/parse.py`, `cd bench && ./parse.py`, `python3 -m bench.parse`."""
    words = {str(PurePosixPath(w)).removeprefix("./") for w in re.findall(r"[^\s\"'`;&|()<>=]+", run.replace("\\", "/"))}
    words |= {w.replace(".", "/") + ".py" for w in words}
    return [p for p in paths if any(p == w or p.endswith("/" + w) for w in words)]


def bench_checks(repo, base: str, sha: str, benches) -> list[CheckResult]:
    """RED for a slowdown, ERROR for what could not be measured. A change may alter what the bench prints: that is green, and the detail says so."""
    out = []
    for bench in benches:
        began = time.monotonic()
        r = compare(repo, base, sha, bench)
        verdict = Verdict.RED if r.verdict == "slower" else Verdict.ERROR if r.ratio is None else Verdict.GREEN
        out.append(CheckResult(f"bench:{bench.name}", verdict, len(r.base) + len(r.head), time.monotonic() - began, str(r)))
    return out


def _command(args: argparse.Namespace) -> int:
    from factory.sim import working_config

    repo, cfg = working_config()
    bench = next((b for b in cfg.benches if b.name == args.name), None)
    if bench is None:
        raise FactoryError(f"no bench {args.name!r}; have: {', '.join(b.name for b in cfg.benches) or 'none'}")
    head = repo.sha(args.head)
    base = repo.sha(args.base) if args.base else repo.git("merge-base", cfg.main, head)
    if hasattr(os, "getloadavg"):
        print(f"load {os.getloadavg()[0]:.1f} on {os.cpu_count()} cores")
    r = compare(repo, base, head, bench)
    print(f"base {base[:12]}, head {head[:12]}\n{r}")
    return {"slower": 1, "invalid": 2}.get(r.verdict, 0)


def register(sub) -> None:
    p = sub.add_parser("bench", help="compare one benchmark at two commits")
    p.add_argument("name")
    p.add_argument("--base", help="default: where HEAD left main")
    p.add_argument("--head", default="HEAD")
    p.set_defaults(func=_command)
