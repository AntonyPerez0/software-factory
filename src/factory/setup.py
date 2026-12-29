"""Install the kit into a repo, and say what is and is not enforced there."""

from __future__ import annotations

import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import Iterator

from factory import projects
from factory.config import CONFIG_PATH, Config, parse
from factory.gitio import Repo, main_branch
from factory.model import FactoryError
from factory.skilleval import IDENTITY, LINK, SKILLS, link_skills, lint
from factory.store import Store

OK, MISSING, UNKNOWN = "ok", "MISSING", "not checked"
SYSTEMS = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}
VENDORS = {"claude": "Anthropic", "gpt": "OpenAI", "codex": "OpenAI", "gemini": "Google", "grok": "xAI", "composer": "Cursor"}
AGENTS_LINE = (
    "Never move `main` yourself. Commit one finished change, run `factory gate` and `factory review HEAD`, then `factory submit HEAD`. "
    "Skills are in `.agents/skills`."
)


def _top() -> Repo:
    return Repo(Repo().git("rev-parse", "--show-toplevel"))


def kit() -> Path:
    """The files that init copies: inside an installed package, or at the root of a source checkout."""
    here = Path(__file__).resolve()
    for root in (here.parent / "kit", here.parents[2]):
        if (root / SKILLS).is_dir():
            return root
    raise FactoryError("this install of factory does not contain the kit")


def config_text(main: str, remote: str | None) -> str:
    text = (Path(__file__).parent / "templates" / CONFIG_PATH).read_text(encoding="utf-8")
    text = text.replace('main = "main"', f'main = "{main}"', 1)
    if remote is None:
        return re.sub(r"^#remote.*\n", "", text, flags=re.MULTILINE)
    return re.sub(r"^#remote ?", "", text, flags=re.MULTILINE).replace('# remote = "origin"', f'remote = "{remote}"', 1)


def init(repo: Repo, remote: str | None = None) -> tuple[list[str], list[str]]:
    """Write the kit into the repo. Return what was written and what was already there and left alone."""
    if remote is not None:
        repo.git("remote", "get-url", "--", remote)
    source, root = kit(), repo.root
    main = "main" if repo.ok("rev-parse", "--verify", "--quiet", "refs/heads/main") else repo.run("symbolic-ref", "--short", "HEAD").stdout.strip() or "main"
    files = {CONFIG_PATH: config_text(main, remote)}
    kept = [p for p in sorted((source / ".agents").rglob("*")) if p.is_file()]
    for path in (*kept, source / "AGENTS.md", source / "CLAUDE.md", source / ".github/workflows/gate.yml"):
        files[path.relative_to(source).as_posix()] = path.read_text(encoding="utf-8")
    written, skipped = [], []
    for name, text in files.items():
        target = root / name
        if target.exists() or target.is_symlink():
            skipped.append(name)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        written.append(name)
    if (root / LINK).exists() or (root / LINK).is_symlink():
        skipped.append(LINK)
    else:
        written.append(f"{LINK} ({link_skills(root)})")
    return written, skipped


# -- doctor


def _contents(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _skill_link(root: Path) -> tuple[str, str]:
    skills, link = root / SKILLS, root / LINK
    if not skills.is_dir():
        return MISSING, f"no {SKILLS}"
    if not link.exists():
        return MISSING, f"no {LINK}, so Claude Code does not see the skills; run `factory init`"
    if link.resolve() == skills.resolve():
        return OK, f"{LINK} points at {SKILLS}"
    if _contents(link) == _contents(skills):
        return OK, f"{LINK} is a copy and matches {SKILLS}"
    return MISSING, f"{LINK} differs from {SKILLS}; delete it and run `factory init`"


def _hook(repo: Repo, main: str) -> tuple[str, str]:
    """Ask git to prepare a move of main and then abort it. Only the hook's own refusal counts."""
    ref = f"refs/heads/{main}"
    old = repo.run("rev-parse", "--verify", "--quiet", ref).stdout.strip()
    if not old:
        return MISSING, f"there is no branch {main}"
    new = repo.git("commit-tree", f"{old}^{{tree}}", "-p", old, "-m", "probe", env=IDENTITY)
    r = repo.run("update-ref", "--stdin", input=f"start\nupdate {ref} {new} {old}\nprepare\nabort\n")
    if r.returncode and "only the merge queue moves" in r.stderr:
        return OK, f"git refused a trial move of {main}"
    return MISSING, f"anyone can move {main}; run `factory arm`"


def _platforms(cfg: Config) -> tuple[str, str]:
    gated = set()
    for p in cfg.platforms:
        named = f"{p.name} {p.job}".lower()
        gated |= {SYSTEMS.get(platform.system())} if p.runner == "local" else {s for s in SYSTEMS.values() if s in named}
    left = [s for s in SYSTEMS.values() if s not in gated]
    names = ", ".join(f"{p.name} ({p.runner})" for p in cfg.platforms)
    return (MISSING, f"{names}; not gated: {', '.join(left)}") if left else (OK, names)


def _gh(repo: Repo, path: str, query: str) -> str | None:
    exe = shutil.which("gh")
    if not exe:
        return None
    r = subprocess.run([exe, "api", path, "--jq", query], cwd=repo.root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.stdout.strip() if r.returncode == 0 else None


def _protection(repo: Repo, cfg: Config) -> tuple[str, str]:
    if not cfg.remote:
        return UNKNOWN, "factory.toml names no remote"
    url = repo.run("remote", "get-url", cfg.remote).stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if not m:
        return UNKNOWN, f"{cfg.remote} is not on GitHub"
    protected = _gh(repo, f"repos/{m[1]}/branches/{cfg.main}", ".protected")
    rules = _gh(repo, f"repos/{m[1]}/rules/branches/{cfg.main}", "length")
    if protected == "true" or (rules or "0") != "0":
        return OK, f"GitHub has rules for {cfg.main}; check there that only the queue's account may push"
    if protected is None or rules is None:
        return UNKNOWN, "`gh api` did not answer"
    return MISSING, f"anyone with write access can push to {cfg.main} on {cfg.remote}"


def _models(cfg: Config) -> Iterator[tuple[str, str, str]]:
    if not cfg.models:
        yield MISSING, "models", "none, so nothing can build or review"
        return
    names = [m.name for m in cfg.models.values()]
    absent = sorted({m.cmd[0] for m in cfg.models.values() if not shutil.which(m.cmd[0])})
    yield (MISSING, "models", f"not on PATH: {', '.join(absent)}") if absent else (OK, "models", f"{', '.join(names)}; their commands are on PATH")
    vendors = sorted({next((v for prefix, v in VENDORS.items() if prefix in n.lower()), f"unknown ({n})") for n in names})
    yield OK if len(vendors) == 4 else MISSING, "vendors", f"{len(vendors)} of 4: {', '.join(vendors)}" + ("" if len(vendors) == 4 else "; models from one vendor share blind spots")


def doctor(repo: Repo) -> Iterator[tuple[str, str, str]]:
    """Yield (status, what, detail). `ok` is only for something this looked at just now."""
    main = main_branch(repo)
    text = repo.show(f"refs/heads/{main}", CONFIG_PATH)
    if text is None:
        if not (repo.root / CONFIG_PATH).is_file():
            raise FactoryError(f"no {CONFIG_PATH}; run `factory init`")
        yield MISSING, "config on main", f"commit {CONFIG_PATH} to {main}; the rest of this list reads your working copy"
        text = (repo.root / CONFIG_PATH).read_text(encoding="utf-8")
    else:
        yield OK, "config on main", f"{CONFIG_PATH} at {main}"
    cfg = parse(text)
    for what, (status, detail) in {
        "hook": _hook(repo, cfg.main),
        "platforms": _platforms(cfg),
        "remote protection": _protection(repo, cfg),
        "skill link": _skill_link(repo.root),
    }.items():
        yield status, what, detail
    yield from _models(cfg)
    yield (OK, "mutation", f"configured for {', '.join(cfg.mutation.files)}") if cfg.mutation else (MISSING, "mutation", "nothing shows that the tests notice a bug")
    yield (OK, "simulation", f"configured with {cfg.sim.seeds} seeds") if cfg.sim else (MISSING, "simulation", "no [sim]")
    yield (OK, "benchmarks", f"configured: {', '.join(b.name for b in cfg.benches)}") if cfg.benches else (MISSING, "benchmarks", "a slower change can land")
    proofs = [c.name for c in cfg.checks if "proof" in c.name.lower()]
    yield (OK, "proof", f"configured: {', '.join(proofs)}") if proofs else (MISSING, "proof", "no check with proof in its name")
    n, problems = lint(repo.root)
    yield (OK, "skill budget", f"{n} skills") if n and not problems else (MISSING, "skill budget", "; ".join(problems) or "no skills")
    store = Store(repo)
    trusted, measures = projects.trust_status(store.events(), store.tasks(), cfg.trust)
    yield OK if trusted else MISSING, "trust", ("alerts may land work unattended" if trusted else "work from alerts waits for `factory approve`") + f" ({'; '.join(measures)})"


# -- commands


def cmd_init(args) -> None:
    repo = _top()
    written, skipped = init(repo, args.remote)
    for name in written:
        print(f"wrote    {name}")
    for name in skipped:
        print(f"skipped  {name} (already there)")
    if "AGENTS.md" in skipped and "factory submit" not in (repo.root / "AGENTS.md").read_text(encoding="utf-8", errors="replace"):
        print(f"\nAdd this line to AGENTS.md:\n  {AGENTS_LINE}")
    if "CLAUDE.md" in skipped and "@AGENTS.md" not in (repo.root / "CLAUDE.md").read_text(encoding="utf-8", errors="replace"):
        print("\nAdd this line to CLAUDE.md, or Claude Code does not read AGENTS.md:\n  @AGENTS.md")
    if CONFIG_PATH in skipped:
        if args.remote:
            print(f"\n{CONFIG_PATH} was left alone, so --remote changed nothing in it.")
        return
    print("\nNext:\n  1. Edit the first [[check]] in factory.toml. It fails until you do.\n  2. Commit these files to your main branch.")
    print("  3. Run `factory gate`, `factory arm`, then `factory doctor`.")
    if args.remote:
        print("  4. Set the repository variable FACTORY_SOURCE that .github/workflows/gate.yml describes, then push the workflow.")


def cmd_doctor(args) -> None:
    for status, what, detail in doctor(_top()):
        print(f"{status:11}  {what}: {detail}")


def register(sub) -> None:
    p = sub.add_parser("init", help="write the kit into this repo; never overwrites")
    p.add_argument("--remote", metavar="NAME", help="also gate on GitHub's Linux, macOS and Windows runners, and push main here")
    p.set_defaults(func=cmd_init)
    sub.add_parser("doctor", help="say what is and is not enforced here").set_defaults(func=cmd_doctor)
