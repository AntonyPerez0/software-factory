"""The scheduled look at the factory itself: can the gate still fail, and is what it relied on still true?"""

from __future__ import annotations

import random
import re
import sys
import time
from dataclasses import dataclass, replace

from factory import gate, mutate, skilleval
from factory.config import Config
from factory.gitio import Repo, load_config, main_branch
from factory.model import FactoryError, Task, TaskState, Verdict
from factory.stats import landed_commits
from factory.store import Store


@dataclass(frozen=True)
class Finding:
    key: str  # stable across runs, so one problem is one task
    title: str
    body: str


@dataclass(frozen=True)
class Subject:
    repo: Repo
    store: Store
    main: str  # SHA
    cfg: Config  # as committed on main


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "unnamed"


def canary(s: Subject) -> list[Finding]:
    """Break main on purpose. The test must notice, and a check that does nothing must not be green."""
    found = []
    with s.repo.checkout(s.main) as tree:
        for check in s.cfg.checks:
            silent = replace(check, run=f'"{sys.executable}" -c pass')
            if gate.run_check(silent, tree).verdict is Verdict.GREEN:
                found.append(Finding(slug(check.name), f"check {check.name!r} is green when it does nothing", "Its `work` regex matches empty output. Fix the regex in factory.toml."))
        if s.cfg.mutation is None:
            return [*found, Finding("mutation", "nothing proves that the tests can fail", "Add [mutation] to factory.toml.")]
        nothing = s.repo.git("mktree", input="")
        # Compared with an empty commit, every line on main counts as changed.
        empty = s.repo.git("commit-tree", nothing, "-m", "empty", env=skilleval.IDENTITY)
        got = mutate.mutation_check(s.repo, tree, empty, s.main, replace(s.cfg.mutation, max_mutants=1))
    if got.verdict is Verdict.ERROR:
        found.append(Finding("mutation", "the tests on main cannot judge a planted bug", got.detail))
    elif got.verdict is Verdict.RED:
        found.append(Finding("mutation", "a bug planted on main was not caught", got.detail))
    elif got.detail.startswith("no mutable"):
        found.append(Finding("mutation", "no bug could be planted on main", f"[mutation] matches no code: {got.detail}"))
    return found


def _skills(s: Subject) -> list[str]:
    r = s.repo.run("ls-tree", "-d", "--name-only", f"{s.main}:{skilleval.SKILLS}")
    return r.stdout.split() if r.returncode == 0 else []


def _has_suite(s: Subject, name: str) -> bool:
    return skilleval.tree_sha(s.repo, s.main, f"{skilleval.SUITES}/{name}") is not None


def _stale(s: Subject, name: str) -> str | None:
    receipt = s.store.receipt("skill", skilleval.tree_sha(s.repo, s.main, f"{skilleval.SKILLS}/{name}"))
    if receipt is None:
        return "it has cases and no receipt"
    if gone := set(receipt["models"]) - {m.name for m in s.cfg.models.values()}:
        return f"it was measured on {', '.join(sorted(gone))}, which is no longer configured"
    if receipt["verdict"] != "ship":
        return f"the last run said {receipt['verdict']}: B {receipt['b']}, A {receipt['a']}. Cut the skill, or write cases that show what it is for"
    return None


def evals(s: Subject, run: bool = False) -> list[Finding]:
    """Skills on main whose evidence is missing, or comes from a model that is gone."""
    found = []
    for name in _skills(s):
        if not _has_suite(s, name) or not (why := _stale(s, name)):
            continue
        if run:
            skilleval.eval_skill(s.repo, s.store, name, s.main)
            if not (why := _stale(s, name)):
                continue
        found.append(Finding(slug(name), f"skill {name} needs an eval run", f"{why}. Run `factory skill eval {name} --head {s.main[:12]}`."))
    return found


def coverage(s: Subject) -> list[Finding]:
    bare = [n for n in _skills(s) if not _has_suite(s, n)]
    if not bare:
        return []
    return [Finding("skills", f"{len(bare)} skills have no eval suite", f"Nothing shows that these help: {', '.join(bare)}. Write evals/<skill>/<case>/ for each, or delete it.")]


def receipt(s: Subject) -> list[Finding]:
    missing = [p.name for p in s.cfg.platforms if not (g := s.store.gate(s.main, s.cfg.hash, p.name)) or g.verdict is not Verdict.GREEN]
    if not missing:
        return []
    return [Finding("main", "main has no green receipt", f"{s.main} is not proven on: {', '.join(missing)}. Run `factory gate {s.main[:12]}`.")]


def friction(s: Subject) -> list[Finding]:
    found = []
    for key, texts in friction_by_key(s.store).items():
        if len(texts) > 1:
            body = "Write a type, a lint, or a test that catches it. If no check can, edit a skill.\n" + "\n".join(f"- {t}" for t in texts)
            found.append(Finding(key, f"the same correction came up {len(texts)} times: {key}", body))
    return found


AUDITS = {"canary": canary, "evals": evals, "coverage": coverage, "receipt": receipt, "friction": friction}


def friction_by_key(store: Store) -> dict[str, list[str]]:
    """Corrections by key, leaving out those from before the key was last marked fixed."""
    groups: dict[str, list[str]] = {}
    for e in store.events("friction"):
        if e.data.get("fixed"):
            groups.pop(e.data["key"], None)
        else:
            groups.setdefault(e.data["key"], []).append(e.data["text"])
    return groups


def file_tasks(store: Store, audit: str, findings: list[Finding]) -> None:
    """Keep one open task per problem that this audit still finds, and close the rest."""
    prefix = f"audit-{audit}-"
    current = {prefix + f.key: f for f in findings}
    known = {t.id: t for t in store.tasks() if t.id.startswith(prefix)}
    for id, f in current.items():
        if id not in known or known[id].state in (TaskState.DONE, TaskState.FAILED):
            store.save_task(Task(id, f.title, f.body, "coordinator", priority=1, source="coordinator", created=int(time.time())))
    for id, t in known.items():
        if id not in current and t.state is TaskState.OPEN:
            store.save_task(replace(t, state=TaskState.DONE, note="the audit no longer finds it"))


def run_audit(repo: Repo, store: Store, only: list[str] | None = None, run_evals: bool = False) -> dict[str, list[Finding]]:
    main = repo.sha(f"refs/heads/{main_branch(repo)}")
    subject = Subject(repo, store, main, load_config(repo, main))
    found = {}
    for name in only or AUDITS:
        found[name] = evals(subject, run_evals) if name == "evals" else AUDITS[name](subject)
        file_tasks(store, name, found[name])
    store.emit("audit", main=main, findings={name: len(fs) for name, fs in found.items()})
    return found


def cmd_audit(args) -> int:
    repo = Repo()
    found = run_audit(repo, Store(repo), args.only, args.run_evals)
    for name, findings in found.items():
        print(f"{name}: {len(findings) or 'no'} findings")
        for f in findings:
            print(f"  {f.title}\n    " + f.body.replace("\n", "\n    "))
    return 1 if any(found.values()) else 0


def cmd_sample(args) -> None:
    repo = Repo()
    commits = landed_commits(repo)
    if not commits:
        print("nothing has landed yet")
    for c in random.Random(args.seed).sample(commits, min(args.count, len(commits))):
        print(f"{c.subject}\n  git show {c.sha[:12]}")


def cmd_friction(args) -> None:
    store = Store(Repo())
    if args.list:
        groups = friction_by_key(store)
        for key, texts in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            print(f"{len(texts)}  {key}: {texts[-1]}")
        return
    if args.fixed:
        store.emit("friction", key=slug(args.fixed), fixed=True)
        return
    if not args.text:
        raise FactoryError("say what was wrong, or use --list")
    key = slug(args.key or args.text)
    store.emit("friction", key=key, text=args.text)
    n = len(friction_by_key(store)[key])
    print(f"{key}: {n}" + (". Write a check for it." if n > 1 else ""))


def register(sub) -> None:
    p = sub.add_parser("audit", help="prove the gate can still fail, and file what has gone stale")
    p.add_argument("--only", action="append", choices=list(AUDITS), help="may be repeated")
    p.add_argument("--run-evals", action="store_true", help="run stale skill evals; this calls models")
    p.set_defaults(func=cmd_audit)
    p = sub.add_parser("sample", help="random landed commits for a person to read")
    p.add_argument("count", nargs="?", type=int, default=5)
    p.add_argument("--seed", type=int, help="repeat an earlier sample")
    p.set_defaults(func=cmd_sample)
    p = sub.add_parser("friction", help="record a correction, or list them by count")
    p.add_argument("text", nargs="?")
    p.add_argument("--key", help="group with earlier ones (default: made from the text)")
    p.add_argument("--list", action="store_true")
    p.add_argument("--fixed", metavar="KEY", help="a check now catches it: start its count again")
    p.set_defaults(func=cmd_friction)
