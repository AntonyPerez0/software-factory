"""Skills are code: size budgets, blinded A/B runs, and a receipt for the exact skill tree that won."""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from math import comb
from pathlib import Path

from factory import agents, gate
from factory.config import Model
from factory.gitio import Repo, load_config, main_branch
from factory.model import FactoryError
from factory.store import Store

SKILLS = ".agents/skills"
LINK = ".claude/skills"
SUITES = "evals"
MAX_SKILL_LINES = 70
MAX_DESCRIPTION = 400
MAX_DESCRIPTIONS = 3000
MAX_AGENTS_LINES = 40
TRIALS = 6
PARALLEL = 4
GRADE_TIMEOUT = 300
ALPHA = 0.1  # how often a skill that does nothing may ship, over all the runs below together
RUNS = 3  # each run looks at the counts again, so each gets an equal share of ALPHA
IDENTITY = {f"GIT_{role}_{part}": "factory" for role in ("AUTHOR", "COMMITTER") for part in ("NAME", "EMAIL")}  # scratch commits
# Any of these in a prompt or a path tells the agent that it is being measured.
LEAKS = re.compile(
    r"(?<![a-z])(eval\w*|test|judge|experiment|rubric|score|compare|benchmark|candidate|arena)(?![a-z])", re.IGNORECASE
)


# -- layout and size budgets


def link_skills(root: Path) -> str:
    """Point .claude/skills at .agents/skills, which Claude Code does not read by itself. Copy where links fail."""
    link = root / LINK
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to("../.agents/skills", target_is_directory=True)
        return "linked"
    except OSError:
        shutil.copytree(root / SKILLS, link)
        return "copied"


def _frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    pairs = re.findall(r"^([\w-]+):[ \t]*(.*)$", m[1] if m else "", re.MULTILINE)
    return {k: v.strip().strip("\"'") for k, v in pairs}


def lint(root: Path) -> tuple[int, list[str]]:
    """Return how many skills were read, and every broken budget."""
    problems, total = [], 0
    folders = sorted(p for p in (root / SKILLS).glob("*") if p.is_dir())
    for folder in folders:
        name = folder.name
        try:
            text = (folder / "SKILL.md").read_text(encoding="utf-8")
        except FileNotFoundError:
            problems.append(f"{name}: no SKILL.md")
            continue
        meta = _frontmatter(text)
        description = meta.get("description", "")
        total += len(description)
        if meta.get("name") != name:
            problems.append(f"{name}: frontmatter name is {meta.get('name')!r}, the directory is {name!r}")
        if not description:
            problems.append(f"{name}: no one-line description")
        if len(description) > MAX_DESCRIPTION:
            problems.append(f"{name}: description has {len(description)} characters, the limit is {MAX_DESCRIPTION}")
        if (n := len(text.splitlines())) > MAX_SKILL_LINES:
            problems.append(f"{name}: SKILL.md has {n} lines, the limit is {MAX_SKILL_LINES}")
    if total > MAX_DESCRIPTIONS:
        problems.append(f"all descriptions together have {total} characters, the limit is {MAX_DESCRIPTIONS}")
    agents_md = root / "AGENTS.md"
    if agents_md.exists() and (n := len(agents_md.read_text(encoding="utf-8").splitlines())) > MAX_AGENTS_LINES:
        problems.append(f"AGENTS.md has {n} lines, the limit is {MAX_AGENTS_LINES}")
    return len(folders), problems


# -- the decision, fixed before any run


def fisher(a_pass: int, a_n: int, b_pass: int, b_n: int) -> float:
    """One-sided Fisher exact p: how often chance alone gives B at least this many of the passes."""
    passes = a_pass + b_pass
    return sum(comb(b_n, k) * comb(a_n, passes - k) for k in range(b_pass, min(b_n, passes) + 1)) / comb(a_n + b_n, passes)


def decide(a_pass: int, a_n: int, b_pass: int, b_n: int, longer: bool) -> str:
    """Return ship, drop or inconclusive for skill version B against version A.

    A longer skill must show a gain with p < 0.1 / 3, because it may be judged after each of 3 runs. A shorter or
    equal one must not pass less often. Small runs see only large effects. With 6 trials an arm, the smallest gain
    that ships is 4 more passes (0/6 to 4/6, or 2/6 to 6/6). With 18, after 3 runs, it is 5 to 7 more (0/18 to 5/18,
    or 13/18 to 18/18). If A already passes 3 of 6 or 14 of 18, no result can ship: write a harder case.
    The rule for shorter text has no significance test. "ship" there means that no loss was seen, and a real loss
    of one pass in six goes unseen about a third of the time in one run of 6 trials, and more often over 3 runs.
    When neither version ever passes, the cases cannot show a loss, so the answer is inconclusive.
    """
    if not a_n or not b_n or a_pass == b_pass == 0:
        return "inconclusive"
    if not longer:
        return "ship" if b_pass * a_n >= a_pass * b_n else "drop"
    if fisher(a_pass, a_n, b_pass, b_n) < ALPHA / RUNS:
        return "ship"
    return "drop" if fisher(b_pass, b_n, a_pass, a_n) < ALPHA / RUNS else "inconclusive"


def settled(receipt: dict) -> bool:
    """Whether running the same comparison again may not change this answer."""
    return receipt["verdict"] == "ship" or receipt.get("runs", 1) >= RUNS


# -- trials


@dataclass(frozen=True)
class Case:
    name: str
    prompt: str
    timeout: int
    trials: int | None
    project: Path
    grade: Path


def load_cases(suite: Path) -> list[Case]:
    cases = []
    for file in sorted(suite.glob("*/case.toml")):
        folder = file.parent
        where = f"{SUITES}/{suite.name}/{folder.name}"
        try:
            raw = tomllib.loads(file.read_text(encoding="utf-8"))
            case = Case(folder.name, raw.pop("prompt").strip(), raw.pop("timeout"), raw.pop("trials", None), folder / "project", folder / "grade.py")
        except (tomllib.TOMLDecodeError, KeyError, AttributeError) as e:
            raise FactoryError(f"{where}/case.toml: needs prompt and timeout ({e})") from None
        if raw:
            raise FactoryError(f"{where}/case.toml: unknown key: {', '.join(raw)}")
        if not case.project.is_dir() or not case.grade.is_file():
            raise FactoryError(f"{where}: needs project/ and grade.py")
        refuse_leaks(case.prompt, f"the prompt of {where}")
        cases.append(case)
    if not cases:
        raise FactoryError(f"no cases in {SUITES}/{suite.name}; write one before you change the skill")
    return cases


def refuse_leaks(text: str, where: str) -> None:
    if m := LEAKS.search(text):
        raise FactoryError(f"{where} contains {m[0]!r}, which tells the agent that it is being measured")


def _grade(case: Case, tree: Path) -> bool:
    cmd = f'"{sys.executable}" "{case.grade}"'
    return gate.run_command(cmd, tree, GRADE_TIMEOUT, {"PYTHONDONTWRITEBYTECODE": "1"}).code == 0


def _lay_out(tree: Path, case: Case, skills: Path, name: str, version: Path | None) -> None:
    """What one agent sees: the project, the shared skills, and one version of the skill under study."""
    skip = shutil.ignore_patterns("__pycache__")
    shutil.copytree(case.project, tree, symlinks=True, ignore=skip)
    (tree / SKILLS).mkdir(parents=True, exist_ok=True)
    sources = {p.name: p for p in skills.glob("*") if p.is_dir() and p.name != name}
    if version:
        sources[name] = version
    for folder, source in sources.items():
        shutil.copytree(source, tree / SKILLS / folder, ignore=skip, dirs_exist_ok=True)
    link_skills(tree)


def run_arms(
    store: Store, model: Model, cases: list[Case], skills: Path, name: str, arms: dict[str, Path | None], trials: int | None, keep: Path
) -> dict[str, tuple[int, int]]:
    """Run every arm on the same prompts, interleaved. Return (passes, trials) for each arm.

    An agent that fails to run stops everything, because counting it would blame one arm for an outage.
    """

    def one(job: tuple[int, Case, str]) -> tuple[str, bool]:
        k, case, arm = job
        with tempfile.TemporaryDirectory(prefix="work-", ignore_cleanup_errors=True) as tmp:
            tree = Path(tmp).resolve() / "src"
            refuse_leaks(str(tree), "the working directory")
            _lay_out(tree, case, skills, name, arms[arm])
            agents.run_agent(store, model, case.prompt, tree, case.timeout, "trial")
            passed = _grade(case, tree)
            shutil.move(tree, keep / f"{case.name}-{arm}-{k}-{'pass' if passed else 'fail'}")
        return arm, passed

    for case in cases:
        with tempfile.TemporaryDirectory(prefix="work-", ignore_cleanup_errors=True) as tmp:
            tree = Path(tmp) / "src"
            _lay_out(tree, case, skills, name, None)
            if _grade(case, tree):
                raise FactoryError(f"{SUITES}/{name}/{case.name}/grade.py passes before any work is done")

    shutil.rmtree(keep, ignore_errors=True)
    keep.mkdir(parents=True)
    order = list(arms)
    counts = {case.name: trials or case.trials or TRIALS for case in cases}
    jobs = [(k, c, arm) for k in range(max(counts.values())) for c in cases if k < counts[c.name] for arm in (order if k % 2 == 0 else order[::-1])]
    pool = ThreadPoolExecutor(PARALLEL)
    try:
        results = list(pool.map(one, jobs))
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        agents.stop_all()
        raise
    finally:
        pool.shutdown()
    return {arm: (sum(ok for a, ok in results if a == arm), sum(a == arm for a, _ in results)) for arm in arms}


# -- which versions


def snapshot(repo: Repo) -> str:
    """Commit the skills and suites in the working tree on top of HEAD, without touching the index or a branch."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        repo.git("read-tree", "HEAD", env=env)
        for path in (SKILLS, SUITES):
            if (repo.root / path).exists():
                repo.git("add", "-A", "--", path, env=env)
        tree = repo.git("write-tree", env=env)
    return repo.git("commit-tree", tree, "-p", "HEAD", "-m", "working tree", env=IDENTITY)


def tree_sha(repo: Repo, rev: str, path: str) -> str | None:
    r = repo.run("rev-parse", "--verify", "--quiet", f"{rev}:{path}")
    return r.stdout.strip() if r.returncode == 0 else None


def _main(repo: Repo) -> str:
    return repo.sha(f"refs/heads/{main_branch(repo)}")


def _model(repo: Repo, main: str, slot: str) -> Model:
    models = load_config(repo, main).models
    if slot not in models:
        raise FactoryError(f"no model {slot!r} in factory.toml on main")
    return models[slot]


@contextmanager
def _edited(repo: Repo, name: str, head: str):
    """Check out the edited version. Yield its root, its cases and the tree SHA of the skill."""
    tree = tree_sha(repo, head, f"{SKILLS}/{name}")
    if tree is None:
        raise FactoryError(f"no {SKILLS}/{name} in the edited version")
    with repo.checkout(head) as root:
        yield root, load_cases(root / SUITES / name), tree


def _size(skill: Path) -> int:
    return sum(p.stat().st_size for p in skill.rglob("*") if p.is_file())


def eval_skill(repo: Repo, store: Store, name: str, head: str | None = None, trials: int | None = None, slot: str = "builder_a") -> dict:
    """Compare the edited skill with the one on main, and write a receipt for the edited skill's tree.

    A skill that main already has, or that is new, is compared with no skill at all. Running again on the same
    versions, cases and model adds to the earlier counts. After `RUNS` runs, or once it ships, the answer is final and
    comes back without a run, so nobody can repeat it until it is lucky. Another version, case or model starts at zero.
    """
    main = _main(repo)
    model = _model(repo, main, slot)
    head = repo.sha(head) if head else snapshot(repo)
    tree, base = (tree_sha(repo, rev, f"{SKILLS}/{name}") for rev in (head, main))
    base = None if base == tree else base
    same = {"skill": name, "base": base, "suite": tree_sha(repo, head, f"{SUITES}/{name}"), "models": [model.name]}
    prior = tree and store.receipt("skill", tree)
    if not prior or any(prior.get(k) != v for k, v in same.items()):
        prior = {"a": [0, 0], "b": [0, 0], "runs": 0}
    elif settled(prior):
        return prior
    with _edited(repo, name, head) as (new, cases, tree), repo.checkout(main) as old:
        a, b = (old / SKILLS / name if base else None), new / SKILLS / name
        keep = store.dir / "trials" / tree[:12]
        got = run_arms(store, model, cases, new / SKILLS, name, {"a": a, "b": b}, trials, keep)
        longer = base is None or _size(b) > _size(a)
    (a_pass, a_n), (b_pass, b_n) = (map(sum, zip(got[arm], prior[arm])) for arm in "ab")
    receipt = {
        **same,
        "verdict": decide(a_pass, a_n, b_pass, b_n, longer),
        "a": [a_pass, a_n],
        "b": [b_pass, b_n],
        "p": round(fisher(a_pass, a_n, b_pass, b_n), 4),
        "longer": longer,
        "runs": prior.get("runs", 1) + 1,
        "at": time.time(),
    }
    store.put_receipt("skill", tree, receipt)
    store.emit("skill_eval", tree=tree, **receipt)
    return receipt


# -- ablation


def sections(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Split at `## ` headings outside code fences. Return what comes first, then (title, block) pairs."""
    blocks, fenced = [["", ""]], False
    for line in text.splitlines(keepends=True):
        fenced ^= line.startswith("```")
        if line.startswith("## ") and not fenced:
            blocks.append([line[3:].strip(), ""])
        blocks[-1][1] += line
    return blocks[0][1], [(title, block) for title, block in blocks[1:]]


def ablate(repo: Repo, store: Store, name: str, trials: int | None = None, slot: str = "builder_a") -> dict[str, tuple[int, int]]:
    """Run the working tree's skill whole, and once without each section. The key "" is the whole skill."""
    model = _model(repo, _main(repo), slot)
    with _edited(repo, name, snapshot(repo)) as (root, cases, tree), tempfile.TemporaryDirectory(prefix="work-") as tmp:
        whole = root / SKILLS / name
        intro, parts = sections((whole / "SKILL.md").read_text(encoding="utf-8"))
        if not parts:
            raise FactoryError(f"{name} has no sections to remove")
        arms: dict[str, Path | None] = {"whole": whole}
        for i in range(len(parts)):
            cut = Path(tmp) / str(i)
            shutil.copytree(whole, cut)
            rest = "".join(block for j, (_, block) in enumerate(parts) if j != i)
            (cut / "SKILL.md").write_text(intro + rest, encoding="utf-8")
            arms[f"without{i}"] = cut
        got = run_arms(store, model, cases, root / SKILLS, name, arms, trials, store.dir / "trials" / f"{tree[:12]}-cuts")
    if not got["whole"][0]:
        raise FactoryError(f"the whole skill never passed, so a cut cannot show a loss; outputs are in {store.dir / 'trials'}")
    return {"": got["whole"], **{title: got[f"without{i}"] for i, (title, _) in enumerate(parts)}}


# -- commands


def _repo() -> Repo:
    return Repo(Repo().git("rev-parse", "--show-toplevel"))


def cmd_eval(args) -> int:
    repo = _repo()
    store = Store(repo)
    r = eval_skill(repo, store, args.name, args.head, args.trials, args.model)
    against = "the version on main" if r["base"] else "no skill"
    print(f"{r['verdict']}: {args.name} passed {r['b'][0]}/{r['b'][1]}, {against} passed {r['a'][0]}/{r['a'][1]}, p={r['p']}, {r['models'][0]}")
    if settled(r):
        print("This answer is final for this exact skill, its cases and the model. Change one of them to measure again.")
    else:
        print(f"Run {r['runs']} of at most {RUNS}. Another run adds to these counts.")
    print(f"Read the outputs in {store.dir / 'trials'} before you trust the count.")
    return 0 if r["verdict"] == "ship" else 1


def cmd_ablate(args) -> None:
    repo = _repo()
    got = ablate(repo, Store(repo), args.name, args.trials, args.model)
    whole, n = got.pop("")
    print(f"whole skill: {whole}/{n}")
    for title, (passed, m) in got.items():
        print(f"without {title!r}: {passed}/{m}, {'no loss seen' if passed * n >= whole * m else 'loss'}")
    print("A section with no loss seen is one to cut. Confirm the cut with `factory skill eval`.")


def cmd_lint(args) -> int:
    n, problems = lint(Path.cwd())
    for p in problems:
        print(p)
    print(f"linted {n} skills")
    return 1 if problems else 0


def _count(text: str) -> int:
    if (n := int(text)) < 1:
        raise ValueError
    return n


def register(sub) -> None:
    skill = sub.add_parser("skill", help="compare, cut and lint the skills in .agents/skills").add_subparsers(dest="skill_command", required=True)
    p = skill.add_parser("eval", help="blinded comparison with main; writes the receipt the queue needs")
    p.add_argument("--head", help="commit that holds the edit (default: the working tree)")
    p.set_defaults(func=cmd_eval)
    q = skill.add_parser("ablate", help="remove one section at a time and report what nobody misses")
    q.set_defaults(func=cmd_ablate)
    for each in (p, q):
        each.add_argument("name")
        each.add_argument("--trials", type=_count, help=f"trials per case and version (default: the case's own, or {TRIALS})")
        each.add_argument("--model", default="builder_a", metavar="SLOT")
    skill.add_parser("lint", help="check size budgets").set_defaults(func=cmd_lint)
