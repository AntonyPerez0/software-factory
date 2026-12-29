"""Judge one exact commit. Everything that is not proven green is RED or ERROR."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Callable, Iterable, NamedTuple

from factory.config import CONFIG_PATH, Check, Config, Platform
from factory.gitio import Repo, load_config, main_branch
from factory.model import CheckResult, FactoryError, GateReceipt, Verdict
from factory.store import Store

POLL_SECONDS = 15
DEADLINE_SECONDS = 3600
TAIL = 2000
SKILLS = ".agents/skills"


class Ran(NamedTuple):
    code: int | None  # None = timed out
    output: str
    seconds: float


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        if proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        # Also after a normal exit: a check may leave a server running in its process group.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)


def run_command(cmd: str, cwd: Path, timeout: int, env: dict | None = None) -> Ran:
    """Run a shell command. No process of its group outlives this call."""
    start = time.monotonic()
    # A file, not a pipe: a stray grandchild that holds a pipe open would hang the read.
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(
            cmd,
            shell=True,
            cwd=cwd,
            env={**os.environ, **(env or {})},
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            code = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            _kill_tree(proc)
            proc.wait()
        out.seek(0)
        output = out.read().decode("utf-8", "replace").replace("\r\n", "\n")
    return Ran(code, output, time.monotonic() - start)


def _count(pattern: str, output: str) -> int:
    """Sum of group 1 over all matches, since one command may report several suites."""
    return sum(int(m[1].replace(",", "")) for m in re.finditer(pattern, output) if m[1])


def run_check(check: Check, cwd: Path) -> CheckResult:
    """GREEN needs exit 0, enough work, and not too many skips."""
    ran = run_command(check.run, cwd, check.timeout)
    work = 0
    if ran.code is None:
        verdict, why = Verdict.RED, f"timed out after {check.timeout}s"
    elif ran.code in (126, 127):
        verdict, why = Verdict.ERROR, f"command not found or not executable (exit {ran.code}): {check.run}"
    elif ran.code:
        verdict, why = Verdict.RED, f"exit {ran.code}"
    else:
        try:
            work = _count(check.work, ran.output)
            skipped = _count(check.skips, ran.output) if check.skips else 0
        except ValueError as e:
            verdict, why = Verdict.ERROR, f"the work or skips regex did not capture a number: {e}"
        else:
            if work < check.min_work:
                verdict, why = Verdict.RED, f"did {work} units of work, needs {check.min_work}"
            elif skipped > check.max_skips:
                verdict, why = Verdict.RED, f"skipped {skipped}, at most {check.max_skips} allowed"
            else:
                return CheckResult(check.name, Verdict.GREEN, work, ran.seconds)
    return CheckResult(check.name, verdict, work, ran.seconds, f"{why}\n{ran.output[-TAIL:]}".strip())


def combine(verdicts: Iterable[Verdict]) -> Verdict:
    seen = set(verdicts)
    if Verdict.RED in seen:
        return Verdict.RED
    return Verdict.GREEN if seen == {Verdict.GREEN} else Verdict.ERROR


def _run_steps(repo: Repo, tree: Path, sha: str, steps: Iterable[Callable[[], list[CheckResult]]]) -> list[CheckResult]:
    """Run steps in order, up to the first that is not green or that leaves `tree` different from `sha`."""
    results: list[CheckResult] = []
    for step in steps:
        got = step()
        if not got or any(r.verdict is Verdict.GREEN and r.work < 1 for r in got):
            got = [*got, CheckResult("gate", Verdict.ERROR, 0, 0, "a configured check did no work")]
        results += got
        if repo.run("rev-parse", "HEAD", cwd=tree).stdout.strip() != sha:
            results.append(CheckResult("tree", Verdict.RED, 0, 0, f"{got[-1].name} moved HEAD away from {sha}"))
        elif dirty := repo.git("status", "--porcelain", "--untracked-files=no", cwd=tree):
            results.append(CheckResult("tree", Verdict.RED, 0, 0, f"{got[-1].name} changed tracked files:\n{dirty[:TAIL]}"))
        if combine(r.verdict for r in results) is not Verdict.GREEN:
            break
    return results


def _check_steps(tree: Path, cfg: Config) -> list[Callable[[], list[CheckResult]]]:
    return [lambda c=c: [run_check(c, tree)] for c in cfg.checks]


def _receipt(store: Store, sha: str, platform: str, cfg: Config, results: list[CheckResult], keep: bool = True) -> GateReceipt:
    """Record a judgement. ERROR is no judgement, so it is never kept."""
    receipt = GateReceipt(sha, platform, cfg.hash, combine(r.verdict for r in results), tuple(results))
    if keep and receipt.verdict is not Verdict.ERROR:
        store.put_gate(receipt)
    store.emit(
        "gate",
        sha=sha,
        platform=platform,
        verdict=receipt.verdict,
        seconds=round(sum(r.seconds for r in results), 3),
        failed=[r.name for r in results if r.verdict is not Verdict.GREEN],
    )
    return receipt


def gate_local(repo: Repo, store: Store, sha: str, base: str | None, cfg: Config, platform: str) -> GateReceipt:
    """Checks in a clean checkout of `sha`. Mutation, sim and benches too when there is a base."""
    from factory import bench, mutate, sim  # they import this module

    with repo.checkout(sha) as tree:
        steps = _check_steps(tree, cfg)
        if base and cfg.mutation:
            steps.append(lambda: [mutate.mutation_check(repo, tree, base, sha, cfg.mutation)])
        if base and cfg.sim:
            steps.append(lambda: [sim.sim_check(tree, cfg.sim)])
        if base and cfg.benches:
            steps.append(lambda: bench.bench_checks(repo, base, sha, cfg.benches))
        # Without a base the diff-dependent steps did not run, and a receipt has no room to say so.
        complete = base is not None or not (cfg.mutation or cfg.sim or cfg.benches)
        return _receipt(store, sha, platform, cfg, _run_steps(repo, tree, sha, steps), keep=complete)


def _gh(repo: Repo, *args: str):
    exe = shutil.which("gh")
    if not exe:
        raise FactoryError("a github platform needs the `gh` command")
    try:
        r = subprocess.run(
            [exe, *args], cwd=repo.root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120
        )
    except subprocess.TimeoutExpired as e:
        raise FactoryError(f"gh {' '.join(args[:2])} hung") from e
    if r.returncode:
        raise FactoryError(f"gh {' '.join(args[:2])} failed: {r.stderr.strip()}")
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise FactoryError(f"gh {' '.join(args[:2])} printed bad JSON: {e}") from None


def _github_job(repo: Repo, sha: str, job: str) -> tuple[Verdict, str] | None:
    """The verdict of `job` over every run of exactly `sha`, or None while one may still come."""
    listed = _gh(repo, "run", "list", "--commit", sha, "--limit", "50", "--json", "databaseId,headSha,status")
    conclusions: list[str] = []
    runs = [r for r in listed if r["headSha"] == sha]
    for run in runs:
        jobs = [j for j in _gh(repo, "run", "view", str(run["databaseId"]), "--json", "jobs")["jobs"] if j["name"] == job]
        if any(j["status"] != "completed" for j in jobs) or (not jobs and run["status"] != "completed"):
            return None
        conclusions += [j["conclusion"] for j in jobs]
    if not runs:
        return None
    if not conclusions:
        return Verdict.ERROR, f"no job named {job!r} in the runs of {sha}"
    known = {"success": Verdict.GREEN, "failure": Verdict.RED}
    return combine(known.get(c, Verdict.ERROR) for c in conclusions), f"job {job!r} concluded {', '.join(conclusions)}"


def gate_github(repo: Repo, store: Store, sha: str, cfg: Config, platform: Platform) -> GateReceipt:
    """Push `sha` to its own branch and wait for the named job on exactly that SHA."""
    branch = f"refs/heads/factory/gate/{sha}"
    start = time.monotonic()
    repo.git("push", "--quiet", cfg.remote, f"{sha}:{branch}")
    found, trouble = None, "no run appeared"
    while found is None and time.monotonic() - start < DEADLINE_SECONDS:
        try:
            found = _github_job(repo, sha, platform.job)
            trouble = "no finished run"
        except FactoryError as e:  # the network may come back before the deadline
            trouble = str(e)
        if found is None:
            time.sleep(POLL_SECONDS)
    verdict, why = found or (Verdict.ERROR, f"{trouble} for {sha} within {DEADLINE_SECONDS}s")
    green = verdict is Verdict.GREEN
    result = CheckResult(platform.job, verdict, int(green), time.monotonic() - start, "" if green else why)
    if verdict is not Verdict.ERROR:
        repo.run("push", "--quiet", cfg.remote, f":{branch}")
    return _receipt(store, sha, platform.name, cfg, [result])


def run_platform(repo: Repo, store: Store, sha: str, base: str | None, cfg: Config, platform: Platform) -> GateReceipt:
    if platform.runner == "github":
        return gate_github(repo, store, sha, cfg, platform)
    return gate_local(repo, store, sha, base, cfg, platform.name)


def _why(receipt: GateReceipt) -> str:
    bad = next(r for r in receipt.checks if r.verdict is not Verdict.GREEN)
    return f"{receipt.platform}: {bad.name}: {bad.detail}"


def gate_commit(repo: Repo, store: Store, sha: str, base: str | None, cfg: Config) -> tuple[Verdict, str]:
    """Every platform must be GREEN for `sha`. A RED one decides alone, so the rest are not run."""
    if (cfg.mutation or cfg.sim or cfg.benches) and all(p.runner != "local" for p in cfg.platforms):
        return Verdict.ERROR, "mutation, sim and bench need a local platform to run on"
    reasons = []
    for platform in cfg.platforms:
        receipt = store.gate(sha, cfg.hash, platform.name)
        if receipt is None or receipt.verdict is Verdict.ERROR:
            try:
                receipt = run_platform(repo, store, sha, base, cfg, platform)
            except (FactoryError, OSError) as e:
                reasons.append(f"{platform.name}: {e}")
                continue
        if receipt.verdict is Verdict.RED:
            return Verdict.RED, _why(receipt)
        if receipt.verdict is Verdict.ERROR:
            reasons.append(_why(receipt))
    return (Verdict.ERROR, reasons[0]) if reasons else (Verdict.GREEN, "")


def _edits_config(repo: Repo, main: str, sha: str) -> bool:
    return repo.show(main, CONFIG_PATH) != repo.show(sha, CONFIG_PATH)


def gate_change(repo: Repo, store: Store, sha: str, main: str) -> tuple[Verdict, str]:
    """Gate `sha` under the config at `main`, and under its own as well if it edits the config."""
    base = None if sha == main else main
    cfg = load_config(repo, main)
    verdict, why = gate_commit(repo, store, sha, base, cfg)
    if verdict is not Verdict.GREEN or not _edits_config(repo, main, sha):
        return verdict, why
    try:
        own = load_config(repo, sha)
    except FactoryError as e:
        return Verdict.RED, f"its own config is not usable: {e}"
    if own.main != cfg.main:
        return Verdict.RED, "the main branch cannot be renamed through the queue"
    verdict, why = gate_commit(repo, store, sha, base, own)
    return verdict, why and f"under its own config: {why}"


def skill_problem(repo: Repo, store: Store, base: str, sha: str) -> str | None:
    """Why a skill changed in base..sha may not ship, or None."""
    names = {p.split("/")[2] for p in repo.changed(base, sha) if p.startswith(SKILLS + "/") and p.count("/") > 2}
    for name in sorted(names):
        r = repo.run("rev-parse", "--verify", "--quiet", f"{sha}:{SKILLS}/{name}")
        if r.returncode:
            continue  # deleted
        receipt = store.receipt("skill", r.stdout.strip())
        if not receipt or receipt.get("verdict") != "ship":
            return f"skill {name} has no eval receipt with verdict ship for this exact version; run `factory skill eval {name}`"
    return None


def _show(platform: str, results: Iterable[CheckResult]) -> None:
    for r in results:
        print(f"{platform}: {r.name}: {r.verdict} work={r.work} {r.seconds:.1f}s")
        if r.detail:
            print(r.detail)


def _cmd_gate(args) -> int:
    repo = Repo()
    sha = repo.sha(args.rev or "HEAD")
    if args.checks_only:
        repo = Repo(repo.git("rev-parse", "--show-toplevel"))
        if sha != repo.sha("HEAD") or repo.git("status", "--porcelain", "--untracked-files=no"):
            raise FactoryError(f"--checks-only judges the current checkout, which is not a clean {sha[:12]}")
        results = _run_steps(repo, repo.root, sha, _check_steps(repo.root, load_config(repo, sha)))
        _show("here", results)
        verdict = combine(r.verdict for r in results)
    else:
        main = repo.sha(f"refs/heads/{main_branch(repo)}")
        base = repo.git("merge-base", main, sha)
        configs = [load_config(repo, main)]
        if _edits_config(repo, main, sha):
            configs.append(load_config(repo, sha))
        receipts = []
        for cfg in configs:
            for platform in cfg.platforms:
                if args.platform in (None, platform.name):
                    receipts.append(run_platform(repo, Store(repo), sha, None if base == sha else base, cfg, platform))
                    _show(platform.name, receipts[-1].checks)
        if not receipts:
            raise FactoryError(f"no platform named {args.platform}")
        verdict = combine(r.verdict for r in receipts)
    print(f"{sha[:12]} {verdict}")
    return {Verdict.GREEN: 0, Verdict.RED: 1, Verdict.ERROR: 2}[verdict]


def register(sub) -> None:
    p = sub.add_parser("gate", help="judge one commit now, ignoring earlier receipts")
    p.add_argument("rev", nargs="?", help="default HEAD")
    only = p.add_mutually_exclusive_group()
    only.add_argument("--checks-only", action="store_true", help="run the checks in this checkout; what CI runs")
    only.add_argument("--platform", metavar="NAME", help="run one platform")
    p.set_defaults(func=_cmd_gate)
