"""The scheduled look at the factory itself: can the gate still fail, and is what it relied on still true?"""

from __future__ import annotations

import itertools
import random
import re
import time
from dataclasses import dataclass, replace

from factory import gate, mutate, skilleval
from factory.config import Check, Config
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
    """Plant one bug on main. The mutation test must notice it, and so must the checks, which are what the gate runs."""
    if s.cfg.mutation is None:
        return [Finding("mutation", "nothing proves that the tests can fail", "Add [mutation] to factory.toml.")]
    # main's files as one commit on an empty one, so that every line on main counts as changed.
    empty = s.repo.git("commit-tree", s.repo.git("mktree", input=""), "-m", "empty", env=skilleval.IDENTITY)
    whole = s.repo.git("commit-tree", f"{s.main}^{{tree}}", "-p", empty, "-m", "main", env=skilleval.IDENTITY)
    noticed: list[Check] = []

    def ask_the_checks() -> None:
        # By exit code. A count that merely drops would let a bug through while enough other tests still pass.
        failing = (c for c in s.cfg.checks if gate.run_command(c.run, tree, c.timeout).code != 0)
        noticed.extend(itertools.islice(failing, 1))

    with s.repo.checkout(whole) as tree:
        got = mutate.mutation_check(s.repo, tree, empty, whole, replace(s.cfg.mutation, max_mutants=1), on_kill=ask_the_checks)
        # A check that is not green without the bug either has not noticed it.
        clean = gate.run_check(noticed[0], tree) if noticed else None
    if got.verdict is Verdict.ERROR:
        return [Finding("mutation", "the tests on main cannot judge a planted bug", got.detail)]
    if got.verdict is Verdict.RED:
        return [Finding("mutation", "a bug planted on main was not caught", got.detail)]
    if got.detail.startswith("no mutable"):
        return [Finding("mutation", "no bug could be planted on main", f"[mutation] matches no code: {got.detail}")]
    if clean is None:
        names = ", ".join(c.name for c in s.cfg.checks)
        return [Finding("checks", "no check fails with a bug planted on main", f"The [mutation] test fails on that bug, and these still exit 0: {names}. Look for an exit code that is lost, as in `test | tee log`, or for tests that no check runs.")]
    if clean.verdict is not Verdict.GREEN:
        return [Finding("checks", f"check {clean.name!r} is not green on main", f"So nobody can tell whether it notices a planted bug.\n{clean.detail}")]
    return []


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


def _measured(s: Subject, name: str) -> bool:
    """Whether this exact skill has an answer for these cases and this model. Asking again until it says ship would prove nothing."""
    receipt = s.store.receipt("skill", skilleval.tree_sha(s.repo, s.main, f"{skilleval.SKILLS}/{name}")) or {}
    now = {"suite": skilleval.tree_sha(s.repo, s.main, f"{skilleval.SUITES}/{name}"), "models": [s.cfg.models["builder_a"].name]}
    return all(receipt.get(k) == v for k, v in now.items())


def evals(s: Subject, run: bool = False) -> list[Finding]:
    """Skills on main whose evidence is missing, or comes from a model that is gone."""
    found = []
    for name in _skills(s):
        if not _has_suite(s, name) or not (why := _stale(s, name)):
            continue
        if run and not _measured(s, name):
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
    p.add_argument("--run-evals", action="store_true", help="run skill evals that are missing or that name a model no longer configured; this calls models")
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
