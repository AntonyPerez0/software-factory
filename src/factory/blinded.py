"""Two blinded builders, two blinded reviewers, at most two rounds.

Agents get clones that hold only the history they need: no remote, no reflog, no other candidate.
A review blocks only through a script that reproduces the defect when the factory runs it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from factory import agents, gate, mutate
from factory.config import Config
from factory.gitio import Repo, load_config, main_branch
from factory.model import FactoryError, ReviewReceipt, Task, TaskState
from factory.store import Store

BUILDERS = ("builder_a", "builder_b")
REVIEWERS = ("reviewer_1", "reviewer_2")
IDENTITY = ("factory", "factory@localhost")
CODE_REVIEW = ".agents/skills/code-review"
REPRO_TIMEOUT = 120

BUILD_PROMPT = """{charter}

# Task

{task}

# How to work

- This directory is a fresh checkout of the repository. Follow AGENTS.md and the skills in .agents/skills.
- Make the smallest change that does the task.
- Add tests that fail without your change.
- Run the project's checks (the [[check]] commands in factory.toml) and leave them passing.
- If factory.toml has [mutation], small bugs are planted on the lines you change, and your tests must fail on each.
  Where no test could notice one, because the behavior stays the same, end your answer with this on a line of its own:
  Mutant-Equivalent: path:line reason
- Commit nothing special. The files you leave here are taken as they are.
- If you decide against a change, leave the files alone and say why.
"""

FIX_PROMPT = """
# Defects to fix

Your change is already in this checkout. Each script below exits 1 because of a defect in it.
Fix the cause so that each script exits 0. Change nothing else.

{repros}
"""

CLAIMS = (" A line `Mutant-Equivalent: path:line reason` above a diff is a claim that no test could notice a small bug on that line. "
          "Check it. Do not prefer a change whose claim is false.")

REVIEW_PROMPT = """Review work done for the task below. {intro}
{skill}Run the code. You may change anything in this directory; nothing you change is kept.

# Task

{task}

# Verdict

Write verdict.json in this directory, with exactly these keys:

{{"prefer": {prefer}, "findings": [{{"on": {on}, "title": "one line", "repro": "shell script"}}]}}

- Take about ten minutes. After you, the factory runs every check in factory.toml and, if it has [mutation], plants
  bugs to see whether the tests notice. Do not repeat either. Look for what they cannot see.
- "prefer" is the change you would land. "neither" means that nothing here should land.
- A finding blocks only if its repro shows the defect: a shell script, run from the root of a fresh checkout,
  that exits 1 while the defect is there and 0 once it is fixed. It is run twice.
- Leave "repro" out if you have no such script. The finding is then advice.
- Describe the defect in the title. Do not compare changes there.
"""


@dataclass(frozen=True)
class Outcome:
    head: str | None
    rounds: int
    one_shot: bool
    reason: str = ""


@dataclass(frozen=True)
class Candidate:
    slot: str
    sha: str


@dataclass(frozen=True)
class Finding:
    sha: str
    title: str
    repro: str
    live: bool = False


@dataclass(frozen=True)
class Review:
    slot: str
    prefer: str | None  # a sha, "neither", or None when there was no usable verdict
    findings: tuple[Finding, ...] = ()

    @property
    def approves(self) -> bool:
        return self.prefer not in (None, "neither")


# isolation


@contextmanager
def room():
    """A temp directory with the same neutral name every factory checkout has."""
    with tempfile.TemporaryDirectory(prefix="work-", ignore_cleanup_errors=True) as tmp:
        yield Path(tmp).resolve()


def clone(repo: Repo, sha: str, base: str, dest: Path) -> Path:
    """A standalone repo at `sha`, detached, whose main branch is `base`. Pushing into an empty repo,
    unlike `git clone`, records neither a remote nor the path it came from."""
    main = main_branch(repo)
    repo.git("init", "--quiet", "--template=", "-b", "unborn", str(dest))
    with open(dest / ".git" / "config", "a", encoding="utf-8") as f:
        # The reflog would record who runs the factory.
        f.write("[receive]\n\tshallowUpdate = true\n")
        f.write(f"[core]\n\tlogAllRefUpdates = false\n[user]\n\tname = {IDENTITY[0]}\n\temail = {IDENTITY[1]}\n")
    for source, name in ((base, main), (sha, "candidate")):  # one at a time: git cannot push two refs from a shallow repo
        repo.git("push", "--quiet", "--no-verify", str(dest), f"{source}:refs/heads/{name}")
    repo.git("checkout", "--quiet", "--detach", sha, cwd=dest)
    repo.git("branch", "--quiet", "-D", "candidate", cwd=dest)
    return dest


def commit_tree(repo: Repo, tree: str, base: str, message: str, at: int) -> str:
    who = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
           for key, value in (("NAME", IDENTITY[0]), ("EMAIL", IDENTITY[1]), ("DATE", f"@{at} +0000"))}
    return repo.git("commit-tree", tree, "-p", base, "-F", "-", input=message, env=who)


def snapshot(repo: Repo, tree: Path, base: str, scratch: Path) -> str:
    """The tree SHA of everything in `tree` that git does not ignore, written into the main repo.
    Uses the main repo's git dir and its own index, so nothing done to the clone's .git matters."""
    env = {"GIT_DIR": str(repo.common), "GIT_WORK_TREE": str(tree), "GIT_INDEX_FILE": str(scratch / "index")}
    repo.git("read-tree", base, env=env, cwd=tree)
    repo.git("add", "-A", env=env, cwd=tree)
    return repo.git("write-tree", env=env, cwd=tree)


def assert_blind(cfg: Config, text: str, *foreign: str) -> None:
    """Raise if what the factory wrote names a model or a slot. `foreign` is text it only passes on."""
    for part in sorted(filter(None, foreign), key=len, reverse=True):
        text = text.replace(part, "\0")
    for name in (*cfg.models, *(m.name for m in cfg.models.values())):
        if _name(name).search(text):
            raise FactoryError(f"blinding broken: an agent would be shown {name!r}")


def _name(name: str) -> re.Pattern:
    return re.compile(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", re.IGNORECASE)


def _seed(*parts: str) -> str:
    return hashlib.sha256(":".join(parts).encode("utf-8")).hexdigest()


def _parallel(fn, items) -> list:
    with ThreadPoolExecutor(len(items)) as pool:
        futures = [pool.submit(fn, i) for i in items]
        try:
            return [f.result() for f in futures]
        except BaseException:
            for f in futures:
                f.cancel()
            while wait(futures, timeout=0.2).not_done:  # one that was still being set up may start an agent only now
                agents.stop_all()
            raise


# building


def models_config(repo: Repo, base: str) -> Config:
    cfg = load_config(repo, base)
    if not cfg.models:
        raise FactoryError("factory.toml has no [models]")
    return cfg


def read_charter(repo: Repo, rev: str, project: str) -> str:
    path = f".agents/projects/{project}.md"
    text = repo.show(rev, path)
    if text is None:
        raise FactoryError(f"no charter {path} at {rev[:12]}")
    return text


def builds(id: str) -> str:
    """Where the commits of a task's builders are kept."""
    return f"refs/factory/build/{id}/"


def forget_builds(repo: Repo, id: str) -> None:
    for ref in repo.git("for-each-ref", "--format=%(refname)", builds(id)).splitlines():
        repo.git("update-ref", "-d", ref)


def task_text(task: Task) -> str:
    """What builders and reviewers are told, and the commit message of every candidate."""
    return "\n".join(f"{task.title}\n\n{task.body}".strip().splitlines())


def _repro_text(findings) -> str:
    return "\n\n".join(f"## {f.title}\n\n```sh\n{f.repro.rstrip()}\n```" for f in findings)


def _build(repo: Repo, store: Store, cfg: Config, task: Task, base: str, slot: str, round: int,
           start: str, repros: tuple[Finding, ...] = ()) -> tuple[Candidate | None, str]:
    """One builder's work as one commit on `base`, or None and why it dropped out."""
    ref = f"{builds(task.id)}{slot[-1]}{round}"
    if round == 1 and repo.run("rev-parse", "--verify", "--quiet", f"{ref}^").stdout.strip() == base:
        return Candidate(slot, repo.sha(ref)), ""  # finished before a crash cut off the rest of the task
    charter, text = read_charter(repo, base, task.project), task_text(task)
    prompt = BUILD_PROMPT.format(charter=charter, task=text)
    if repros:
        prompt += FIX_PROMPT.format(repros=_repro_text(repros))
    assert_blind(cfg, prompt, charter, text, _repro_text(repros))
    with room() as tmp:
        tree = clone(repo, start, base, tmp / "src")
        try:
            said = agents.run_agent(store, cfg.models[slot], prompt, tree, cfg.limits.agent_timeout, "builder")
            made = snapshot(repo, tree, base, tmp)
        except agents.AgentError:
            raise
        except FactoryError as e:
            return None, str(e)
    if made in (repo.git("rev-parse", f"{base}^{{tree}}"), repo.git("rev-parse", f"{start}^{{tree}}")):
        return None, f"changed nothing: {said.strip()[-500:]}"
    # A builder may name its own model in a reason, and the reviewers will read it.
    waived = mutate.trailers({at: why for at, why in {**mutate.waivers(mutate.carried_waivers(repo, base, start, made)), **mutate.waivers(said)}.items()
                              if not any(_name(n).search(f"{at[0]} {why}") for n in (*cfg.models, *(m.name for m in cfg.models.values())))})
    sha = commit_tree(repo, made, base, f"{text}\n\n{waived}".strip(), task.created)
    repo.git("update-ref", ref, sha)
    return Candidate(slot, sha), ""


# reviewing


def parse_verdict(text: str, labels: dict[str, str]) -> tuple[str, tuple[Finding, ...]]:
    """`labels` maps x and y to SHAs. Raises ValueError on anything but the exact format."""
    raw = json.loads(text)
    if not isinstance(raw, dict) or set(raw) != {"prefer", "findings"} or not isinstance(raw["findings"], list):
        raise ValueError("expected exactly the keys prefer and findings")
    if raw["prefer"] not in (*labels, "neither"):
        raise ValueError(f"bad prefer: {raw['prefer']!r}")
    findings = []
    for f in raw["findings"]:
        if not isinstance(f, dict) or not {"on", "title"} <= set(f) <= {"on", "title", "repro"}:
            raise ValueError("bad finding keys")
        if not all(isinstance(v, str) for v in f.values()) or f["on"] not in labels or not f["title"].strip():
            raise ValueError("bad finding value")
        findings.append(Finding(labels[f["on"]], " ".join(f["title"].split()), f.get("repro", "")))
    return labels.get(raw["prefer"], "neither"), tuple(findings)


def _repro_codes(repo: Repo, base: str, sha: str, script: str) -> list[int | None]:
    """Exit codes of two runs, each in its own clone, so a model's script never runs next to the real .git."""
    codes = []
    for _ in range(2):
        with room() as tmp:
            codes.append(gate.run_command(script, clone(repo, sha, base, tmp / "src"), REPRO_TIMEOUT).code)
    return codes


def _review_one(repo: Repo, store: Store, cfg: Config, base: str, text: str, slot: str, labels: dict[str, str]) -> Review:
    skill = repo.git("ls-tree", "--full-tree", "-r", "--name-only", base, "--", CODE_REVIEW).splitlines()
    names = " or ".join(f'"{label}"' for label in labels)
    if len(labels) == 2:
        intro = ("x/ and y/ are two separate changes for it, each a checkout with the change applied. "
                 "x.diff and y.diff show each change against the same base.")
    else:
        intro = "x/ is a checkout with the change applied. x.diff shows the change."
    claims = {sha: mutate.trailers(mutate.waivers(repo.git("log", "-1", "--format=%B", sha))) for sha in labels.values()}
    if any(claims.values()):
        intro += CLAIMS
    prompt = REVIEW_PROMPT.format(
        intro=intro, task=text, prefer=f'{names} or "neither"', on=names,
        skill=f"Follow the skill in {CODE_REVIEW}. " if skill else "")
    with room() as tmp:
        for label, sha in labels.items():
            clone(repo, sha, base, tmp / label)
            diff = repo.run("diff-tree", "-r", "-p", base, sha).stdout
            (tmp / f"{label}.diff").write_text(f"{claims[sha]}\n\n{diff}".lstrip(), encoding="utf-8")
            assert_blind(cfg, repo.git("cat-file", "commit", sha), text)
        # From main, so a change to the skill cannot steer its own review.
        for path in skill:
            (tmp / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp / path).write_text(repo.show(base, path) or "", encoding="utf-8")
        assert_blind(cfg, "\n".join(sorted(os.listdir(tmp))))
        assert_blind(cfg, prompt, text)
        try:
            agents.run_agent(store, cfg.models[slot], prompt, tmp, cfg.limits.agent_timeout, "reviewer")
            prefer, findings = parse_verdict((tmp / "verdict.json").read_text(encoding="utf-8"), labels)
        except (FactoryError, OSError, ValueError):
            return Review(slot, None)
    checked = (replace(f, live=bool(f.repro.strip()) and _repro_codes(repo, base, f.sha, f.repro) == [1, 1]) for f in findings)
    return Review(slot, prefer, tuple(checked))


def _review(repo: Repo, store: Store, cfg: Config, base: str, text: str, shas: list[str], seed: str, round: int) -> list[Review]:
    def one(slot: str) -> Review:
        order = sorted(shas, reverse=int(_seed(seed, slot), 16) % 2 == 1)
        return _review_one(repo, store, cfg, base, text, slot, dict(zip("xy", order)))

    reviews = _parallel(one, REVIEWERS)
    if silent := [r.slot for r in reviews if r.prefer is None]:  # no usable verdict says nothing about the change; ask once more
        again = {r.slot: r for r in _parallel(one, silent)}
        reviews = [again.get(r.slot, r) for r in reviews]
    for r in reviews:
        store.emit("review", task=seed, round=round, reviewer=cfg.models[r.slot].name, prefer=r.prefer,
                   findings=[asdict(f) for f in r.findings])
    return reviews


def _put_receipts(store: Store, cfg: Config, head: str, reviews: list[Review], round: int, blocked: bool = False) -> int:
    for r in reviews:
        receipt = ReviewReceipt(head, cfg.models[r.slot].name, r.approves and not blocked, round)
        store.put_receipt("review", f"{head}-{r.slot}", asdict(receipt) | {"answered": blocked or r.prefer is not None})
    return 0 if blocked else sum(r.approves for r in reviews)


def approved(store: Store, head: str, needed: int) -> bool | None:
    """Whether enough reviewers approved exactly `head`. None if it hangs on one that gave no usable verdict."""
    receipts = store.receipts("review", prefix=head)
    yes = sum(r["approved"] for r in receipts)
    silent = sum(not r.get("answered", True) for r in receipts)
    return True if yes >= needed else None if yes + silent >= needed else False


def _live(reviews: list[Review], sha: str) -> tuple[Finding, ...]:
    return tuple(f for r in reviews for f in r.findings if f.live and f.sha == sha)


def _diff_lines(repo: Repo, base: str, sha: str) -> int:
    diff = repo.run("diff-tree", "-r", "-p", "-U0", base, sha).stdout
    return sum(line[:1] in ("+", "-") for line in diff.splitlines())


# the loop


def build_task(repo: Repo, store: Store, task: Task) -> Outcome:
    """Build and review one task. Saves the head, or a FAILED or HELD state with the reason."""
    base = repo.sha(main_branch(repo))
    cfg = models_config(repo, base)
    text = task_text(task)

    def finish(head: str | None, rounds: int, reason: str = "") -> Outcome:
        result = "built" if not reason else "held" if head else "failed"
        out = Outcome(head, rounds, one_shot=result == "built" and rounds == 1, reason=reason)
        state = {"built": task.state, "held": TaskState.HELD, "failed": TaskState.FAILED}[result]
        store.save_task(replace(task, head=head, state=state, note=f"{task.note}\n{reason}".strip()))
        store.emit("task", task=task.id, result=result, one_shot=out.one_shot, rounds=rounds)
        return out

    def attempt(slot: str) -> tuple[Candidate | None, str | agents.AgentError]:
        try:
            return _build(repo, store, cfg, task, base, slot, 1, base)
        except agents.AgentError as e:
            return None, e

    built = _parallel(attempt, BUILDERS)
    if all(isinstance(why, agents.AgentError) for _, why in built):  # the task stays claimed, so it goes on from here
        raise agents.AgentError("neither builder could run: " + "; ".join(str(why) for _, why in built))
    # Keyed by SHA: two builders that made the same change are one candidate, so a repro on it counts for both.
    candidates = list({c.sha: c for c, _ in built if c}.values())
    if not candidates:
        return finish(None, 1, "no builder delivered:\n" + "\n".join(str(why) for _, why in built))

    for round in range(1, cfg.limits.review_rounds + 1):
        reviews = _review(repo, store, cfg, base, text, [c.sha for c in candidates], task.id, round)
        best = min(candidates, key=lambda c: (
            bool(_live(reviews, c.sha)),
            -sum(r.prefer == c.sha for r in reviews),
            _diff_lines(repo, base, c.sha),
            _seed(task.id, c.slot),
        ))
        blockers = _live(reviews, best.sha)
        if not blockers:
            approvals = _put_receipts(store, cfg, best.sha, reviews, round)
            needed = cfg.queue.reviews_required
            return finish(best.sha, round, "" if approvals >= needed else (
                f"{approvals} of {needed} reviewers approved; `factory review {best.sha[:12]}` asks them again"))
        if round == cfg.limits.review_rounds:
            break
        fixed, why = _build(repo, store, cfg, task, base, best.slot, round + 1, best.sha, blockers)
        if fixed is None:
            return finish(None, round + 1, f"the fix was not delivered ({why}):\n{_repro_text(blockers)}")
        unfixed = [f for f in blockers if _repro_codes(repo, base, fixed.sha, f.repro) != [0, 0]]
        if unfixed:
            return finish(None, round + 1, f"the fix did not make these exit 0:\n{_repro_text(unfixed)}")
        candidates = [fixed]
    return finish(None, round, f"still blocked after round {round}:\n{_repro_text(blockers)}")


def review_commit(repo: Repo, store: Store, head: str, base: str) -> Outcome:
    """Review one commit. What the factory built names nobody and is shown as it is. What a person wrote is shown without
    trailers like Co-Authored-By and with every name covered. No other line is left out: it may be a waiver, which lands."""
    cfg = models_config(repo, repo.sha(main_branch(repo)))
    shown, people = head, set(repo.git("log", "--format=%an%n%ae%n%cn%n%ce", f"{base}..{head}").splitlines())
    if people != set(IDENTITY):
        message = repo.git("log", "--reverse", "--format=%B", f"{base}..{head}").splitlines()
        text = "\n".join(line for line in message if not re.match(r"[\w-]+-by:", line, re.IGNORECASE)).strip()
        for name in sorted(filter(None, {*people, *cfg.models, *(m.name for m in cfg.models.values())}), key=len, reverse=True):
            text = _name(name).sub("[name]", text)
        shown = commit_tree(repo, repo.git("rev-parse", f"{head}^{{tree}}"), base, text, 0)
    text = repo.git("log", "-1", "--format=%B", shown)
    reviews = _review(repo, store, cfg, base, text, [shown], head, 1)
    blockers = _live(reviews, shown)
    approvals = _put_receipts(store, cfg, head, reviews, 1, blocked=bool(blockers))
    if blockers:
        return Outcome(None, 1, False, f"blocked:\n{_repro_text(blockers)}")
    needed = cfg.queue.reviews_required
    short = "" if approvals >= needed else f"{approvals} of {needed} reviewers approved"
    return Outcome(head, 1, not short, short)


def _cmd_build(args) -> int:
    from factory import projects  # projects imports this module

    repo = Repo()
    task = projects.work_task(repo, Store(repo), args.task, submit=args.submit, retry=True)
    if task is None:
        raise FactoryError(f"task {args.task} is being worked on, or is already submitted or done")
    print(projects.describe(task))
    return int(task.state is TaskState.FAILED)


def _cmd_review(args) -> int:
    repo = Repo()
    head = repo.sha(args.rev)
    base = repo.git("merge-base", main_branch(repo), head)
    if base == head:
        raise FactoryError(f"{args.rev} is already on main")
    out = review_commit(repo, Store(repo), head, base)
    print(out.reason or f"approved {head[:12]}")
    return int(bool(out.reason))


def register(sub) -> None:
    p = sub.add_parser("build", help="build one task with two blinded builders and two blinded reviewers")
    p.add_argument("task")
    p.add_argument("--submit", action="store_true", help="put the result in the merge queue")
    p.set_defaults(func=_cmd_build)
    p = sub.add_parser("review", help="have the two reviewers look at a commit you wrote")
    p.add_argument("rev")
    p.set_defaults(func=_cmd_review)
