"""The merge queue: the only writer of main."""

from __future__ import annotations

import os
import re
import secrets
import shlex
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Mapping, NamedTuple

from factory import blinded, gate, mutate
from factory.config import Config
from factory.gitio import GitError, Repo, load_config, main_branch
from factory.model import Entry, EntryState, FactoryError, TaskState, Verdict
from factory.store import Store, only_one


@dataclass(frozen=True)
class Gate:
    prefix: int


@dataclass(frozen=True)
class Land:
    prefix: int
    bounce: int | None


@dataclass(frozen=True)
class Halt:
    reason: str


Action = Gate | Land | Halt


class Refusal(NamedTuple):
    """Why an entry never reaches the gate."""

    cause: str  # review | receipt | conflict | empty
    why: str


def plan(n: int, results: Mapping[int, Verdict], again: Verdict | None = None) -> Action:
    """The next move for a stack of n entries. Keys of results are prefix lengths; 0 is main itself.

    ERROR may come from an entry or from an outage, and only an entry judged alone can be told from one: it failed,
    then main was judged, then it failed again. `again` is that second answer for prefix 1. A Gate of a prefix that
    results already holds asks for it.
    """
    if results.get(0) is Verdict.RED:
        return Halt("main itself is red; submit a fix, or run `factory gate` on it again if that was a fluke")
    if results.get(0) is Verdict.ERROR:
        return Halt("the gate cannot judge main either")
    if Verdict.ERROR in results.values():
        if 1 not in results:
            return Gate(1)
        if results[1] is Verdict.GREEN:
            return Land(max(k for k, v in results.items() if v is Verdict.GREEN), None)
        if 0 not in results:
            return Gate(0)
        if results[1] is Verdict.ERROR and again is None:
            return Gate(1)
        return Land(1, None) if again is Verdict.GREEN else Land(0, 1)
    if n not in results:
        return Gate(n)
    if results[n] is Verdict.GREEN:
        return Land(n, None)
    green = max((k for k, v in results.items() if v is Verdict.GREEN), default=0)
    red = min(k for k, v in results.items() if v is Verdict.RED and k > green)
    if red - green > 1:
        return Gate((green + red) // 2)
    if green not in results:
        return Gate(0)  # main was only assumed green; prove it before blaming entry 1
    return Land(green, red)


def _crash_point(name: str) -> None:
    """The simulation replaces this to kill the queue at a named point."""


def _stamp() -> tuple[str, int]:
    """A new entry's id and time. The id sorts by age, also within one second."""
    now = time.time_ns()
    return f"{now:x}-{secrets.token_hex(2)}", now // 10**9


def _warn(message: str) -> None:
    print(f"factory: warning: {message}", file=sys.stderr)


def _pin(id: str) -> str:
    return f"refs/factory/entries/{id}"


def submit(repo: Repo, store: Store, head: str, title: str, body: str = "", task: str | None = None) -> Entry:
    """Queue exactly `head`. Submitting a head that is already queued returns that entry."""
    head = repo.sha(head)
    title = " ".join(title.split())
    if not title:
        raise FactoryError("an entry needs a title")
    if task:
        store.task(task)
    if not repo.ok("merge-base", f"refs/heads/{main_branch(repo)}", head):
        raise FactoryError(f"{head[:12]} shares no history with main")
    for entry in store.entries(EntryState.QUEUED):
        if entry.head == head:
            return entry
    id, now = _stamp()
    repo.git("update-ref", _pin(id), head)  # or git gc may drop a head that no branch holds
    return store.save_entry(Entry(id, head, title, body.strip(), now, task))


def _lock(store: Store):
    return only_one(store.dir / "queue.lock", "another process is running the queue")


def _finish(repo: Repo, store: Store, entry: Entry, sha: str | None = None, reason: str = "", cause: str = "") -> None:
    """Record that an entry landed as `sha`, or bounced for `reason`, of which `cause` is the kind. The entry is saved last, so a crash repeats this safely."""
    kind = "land" if sha else "bounce"
    if not any(e.data.get("entry") == entry.id for e in store.events(kind)):
        extra = {"sha": sha, "seconds": round(time.time() - entry.submitted, 3)} if sha else {"cause": cause, "reason": reason}
        store.emit(kind, entry=entry.id, title=entry.title, task=entry.task, **extra)
    _crash_point("emitted")
    if entry.task:
        task = store.task(entry.task)
        store.save_task(replace(task, state=TaskState.DONE) if sha else replace(task, state=TaskState.FAILED, note=reason))
    _crash_point("task saved")
    store.update_entry(entry, state=EntryState.LANDED if sha else EntryState.BOUNCED, landed_sha=sha, reason=reason)
    _crash_point("entry saved")
    if sha:
        repo.run("update-ref", "-d", _pin(entry.id))


def _trailer(repo: Repo, *revs: str) -> dict[str, str]:
    """Entry id -> commit, for the commits git log selects."""
    out = repo.git("log", "--format=%H %(trailers:key=Factory-Entry,valueonly,separator=%x2C)", *revs)
    return {id: sha for sha, _, id in (line.partition(" ") for line in out.splitlines()) if id}


def _paths(repo: Repo, tree: Path, *args: str) -> set[PurePosixPath]:
    return {PurePosixPath(p) for p in repo.git(*args, "-z", cwd=tree).split("\0") if p}


def _covered(repo: Repo, tree: Path, old: str, new: str) -> bool:
    """Whether old..new adds a file where `tree` has one that git does not track. `read-tree` would replace it if it is ignored."""
    added = _paths(repo, tree, "diff", "--name-only", "--no-renames", "--diff-filter=A", old, new)
    folders = {folder for path in added for folder in path.parents}
    mine = _paths(repo, tree, "ls-files", "--others")
    return any(path in added or path in folders or not added.isdisjoint(path.parents) for path in mine)


def _work_tree(repo: Repo, admin: Path) -> Path:
    """The folder that belongs to the git folder `admin`. Only git's own answer from inside it counts: a folder may be
    away, or be an empty mount point from where git finds some other checkout."""
    link = admin / "gitdir"
    folders = [Path(admin, os.fsdecode(link.read_bytes()).strip()).parent] if link.exists() else [admin.parent, repo.root]
    for folder in filter(Path.is_dir, folders):
        r = repo.run("rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", cwd=folder)
        top, _, found = r.stdout.strip().partition("\n")
        if not r.returncode and Path(found).resolve() == admin.resolve():
            return Path(top)
    raise FactoryError(f"{folders[0]} is not there now, or git does not know it as a checkout of this repo")


def _follow(repo: Repo, tree: Path, old: str, new: str) -> None:
    """Bring the files of one checkout from `old` to `new`, as a fast-forward merge would: edits to other files stay."""
    repo.run("update-index", "-q", "--refresh", cwd=tree)
    if _covered(repo, tree, old, new):
        raise FactoryError(f"files of yours that git does not track are where {new[:12]} puts its own")
    repo.git("read-tree", "-m", "-u", old, new, cwd=tree)


def _sync_worktrees(repo: Repo, ref: str, old: str, new: str) -> None:
    """Every checkout of main follows, or is detached at `old`. If it stayed on main, its files would lack the landed
    change, and the next `git commit -a` there would undo that change. Main has moved, so nothing here may raise."""
    main = ref.removeprefix("refs/heads/")
    for admin in (repo.common, *sorted((repo.common / "worktrees").glob("*"))):
        at = f"--git-dir={admin}"
        if repo.run(at, "symbolic-ref", "--quiet", "HEAD").stdout.strip() != ref:
            continue
        if admin == repo.common and repo.run(at, "rev-parse", "--is-bare-repository").stdout.strip() == "true":
            continue
        tree = admin
        try:
            tree = _work_tree(repo, admin)
            _follow(repo, tree, old, new)
        except (FactoryError, OSError) as e:
            r = repo.run(at, "update-ref", "--no-deref", "-m", "factory: leave main", "HEAD", old)
            now = f"could not be detached, so do not commit there: {r.stderr.strip()}" if r.returncode else f"is now detached at {old[:12]}"
            _warn(f"{tree} cannot follow {main} and {now}. Once nothing is in the way, run `git switch {main}` there. The reason: {e}")


def _authority(store: Store) -> Path:
    return store.dir / "landing"


def _advance(repo: Repo, store: Store, ref: str, old: str, new: str) -> None:
    """Move main from exactly old to exactly new, with the hook's permission for that one step."""
    path = _authority(store)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(f"{old} {new}\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)
    _crash_point("authorized")
    try:
        repo.git("update-ref", "-m", "factory: land", ref, new, old)
    except GitError:
        path.unlink()
        raise
    _crash_point("main moved")
    _sync_worktrees(repo, ref, old, new)
    _crash_point("worktrees synced")
    path.unlink()
    _crash_point("authority removed")


def _recover(repo: Repo, store: Store, ref: str) -> None:
    """Finish what a killed queue had started: main may have moved with nothing recorded."""
    if _authority(store).exists():
        old, new = _authority(store).read_text(encoding="utf-8").split()
        if repo.sha(ref) == new:
            _sync_worktrees(repo, ref, old, new)
        _authority(store).unlink()
    for entry in store.entries(EntryState.QUEUED):
        # An entry lands after its head was made, so its commit is never an ancestor of that head.
        if sha := _trailer(repo, f"{entry.head}..{ref}").get(entry.id):
            _finish(repo, store, entry, sha=sha)


def _push(repo: Repo, remote: str, ref: str) -> None:
    """Bring the remote's main to ours if the queue landed our tip. A failure is retried on the next step."""
    tip = repo.sha(ref)
    seen = repo.run("rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{ref.removeprefix('refs/heads/')}").stdout.strip()
    if seen == tip or not _trailer(repo, "-1", tip):
        return
    env = {"GIT_TERMINAL_PROMPT": "0"}
    listed = repo.run("ls-remote", remote, ref, env=env)
    theirs = next((line.split()[0] for line in listed.stdout.splitlines() if line.split()[1] == ref), "")
    if listed.returncode:
        _warn(f"cannot reach {remote}; main is not pushed: {listed.stderr.strip()}")
    elif theirs and not repo.is_ancestor(theirs, tip):
        _warn(f"{remote} has {theirs[:12]} on its main, which this queue did not land; main is not pushed")
    else:
        r = repo.run("push", "--quiet", f"--force-with-lease={ref}:{theirs}", remote, f"{tip}:{ref}", env=env)
        if r.returncode:
            _warn(f"pushing main failed: {r.stderr.strip()}")


def _review_problem(store: Store, entry: Entry, required: int) -> str | None:
    receipts = store.receipts("review", prefix=entry.head)
    approved = {r["reviewer"] for r in receipts if r["approved"] is True and r["sha"] == entry.head}
    if len(approved) < required:
        return f"{len(approved)} of {required} reviewers approved; run `factory review {entry.head[:12]}`, then submit it again"
    return None


def _merge(repo: Repo, tip: str, head: str) -> tuple[str | None, Refusal | None]:
    """The tree of `tip` with the change that `head` holds, or None and the reason."""
    r = repo.run("merge-tree", "--write-tree", "--name-only", "--no-messages", tip, head)
    if r.returncode > 1:
        raise GitError(f"git merge-tree failed: {r.stderr.strip()}")
    tree, *files = r.stdout.splitlines()
    if r.returncode:
        return None, Refusal("conflict", f"conflicts with main in {', '.join(files)}")
    if tree == repo.git("rev-parse", f"{tip}^{{tree}}"):
        return None, Refusal("empty", "changes nothing that is not already on main")
    return tree, None


def _squash(repo: Repo, tip: str, entry: Entry) -> tuple[str | None, Refusal | None]:
    """One commit on `tip` that holds the entry's change, or None and the reason. Same input, same SHA.

    Of the messages in between it keeps only the waivers, which the gate reads."""
    tree, problem = _merge(repo, tip, entry.head)
    if not tree:
        return None, problem
    name, email = repo.git("log", "-1", "--format=%an%x00%ae", entry.head).split("\0")
    date = f"@{entry.submitted} +0000"
    waivers = mutate.carried_waivers(repo, repo.git("merge-base", tip, entry.head), entry.head, tree)
    trailers = "\n".join(filter(None, (waivers, f"Factory-Entry: {entry.id}", entry.task and f"Factory-Task: {entry.task}")))
    message = "\n\n".join(part for part in (entry.title, entry.body, trailers) if part) + "\n"
    env = {
        "GIT_AUTHOR_NAME": name or "unknown",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_NAME": "factory",
        "GIT_COMMITTER_EMAIL": "factory@localhost",
        "GIT_COMMITTER_DATE": date,
    }
    return repo.git("commit-tree", tree, "-p", tip, "-F", "-", input=message, env=env), None


def _stack(repo: Repo, store: Store, cfg: Config, main: str) -> tuple[list[tuple[Entry, str]], list[tuple[Entry, Refusal]]]:
    """The oldest entries as commits stacked on main, and those that cannot be stacked, with the reason."""
    stack: list[tuple[Entry, str]] = []
    refused: list[tuple[Entry, Refusal]] = []
    for entry in store.entries(EntryState.QUEUED):
        if len(stack) == cfg.queue.batch_max:
            break
        if why := _review_problem(store, entry, cfg.queue.reviews_required):
            refused.append((entry, Refusal("review", why)))
            continue
        base = repo.git("merge-base", main, entry.head)
        core = any(cfg.is_core(p) for p in repo.changed(base, entry.head))
        if core and stack:
            break
        tip = stack[-1][1] if stack else main
        sha, problem = _squash(repo, tip, entry)
        if sha and (why := gate.skill_problem(repo, store, tip, sha)):
            problem = Refusal("receipt", why)
        if problem:
            if stack:
                break  # it may only clash with an entry that is about to bounce; judge it against main next time
            refused.append((entry, problem))
            continue
        stack.append((entry, sha))
        if core:
            break
    return stack, refused


def _line(reason: str) -> str:
    return " ".join(reason.splitlines()[:2])


def step(repo: Repo, store: Store) -> str:
    """Judge and land one batch. Returns a one-line summary, "" when the queue is empty, "halted: ..." when it must stop."""
    with _lock(store):
        branch = main_branch(repo)
        ref = f"refs/heads/{branch}"
        _recover(repo, store, ref)
        main = repo.sha(ref)
        cfg = load_config(repo, main)
        if cfg.main != branch:
            raise FactoryError(f"HEAD's config names {branch} as main, but the config there names {cfg.main}")
        if cfg.remote:
            _push(repo, cfg.remote, ref)

        done = []
        stack, refused = _stack(repo, store, cfg, main)
        for entry, problem in refused:
            _finish(repo, store, entry, reason=problem.why, cause=problem.cause)
            done.append(f"bounced {entry.title!r}: {_line(problem.why)}")
        if not stack:
            return "; ".join(done)

        if not armed(repo):
            _warn(f"nothing stops others from moving {branch}; run `factory arm`")
        shas = [main, *(sha for _, sha in stack)]
        repo.git("update-ref", "refs/factory/stack", shas[-1])  # or git gc may drop what no branch holds yet; the next batch replaces it
        results: dict[int, Verdict] = {}
        again = None
        why: dict[int, str] = {}
        while isinstance(action := plan(len(stack), results, again), Gate):
            prefix = action.prefix
            # After an ERROR only new answers count: a stored one says nothing about whether the gate can answer now.
            judged = gate.gate_change(repo, store, shas[prefix], main, fresh=Verdict.ERROR in results.values())
            _crash_point("gated")
            why[prefix] = judged.why
            if judged.verdict is Verdict.ERROR and prefix and not judged.asked_of_main:
                action = Halt(f"the gate could not judge the first {prefix} entries, and main cannot show whose fault that is")
                break
            if prefix in results:
                again = judged.verdict
            else:
                results[prefix] = judged.verdict
        if isinstance(action, Halt):
            reason = f"{action.reason}: {judged.why}"
            store.emit("halt", reason=reason)
            return "; ".join([f"halted: {_line(reason)}", *done])

        if action.prefix:
            _advance(repo, store, ref, main, shas[action.prefix])
            for entry, sha in stack[: action.prefix]:
                _finish(repo, store, entry, sha=sha)
                done.append(f"landed {entry.title!r} as {sha[:12]}")
            if cfg.remote:
                _push(repo, cfg.remote, ref)
        if action.bounce:
            entry, reason, cause = stack[action.bounce - 1][0], why[action.bounce], "gate"
            if again is Verdict.ERROR:
                cause = "unjudged"
                reason = f"twice the gate could not judge it, while main is green: {reason}"
            _finish(repo, store, entry, reason=reason, cause=cause)
            done.append(f"bounced {entry.title!r}: {_line(reason)}")
        return "; ".join(done)


HOOK_MARK = "# factory: only the merge queue moves main"
HOOK = f"""#!/bin/sh
{HOOK_MARK}
[ "$1" = prepared ] || exit 0
while read -r old new ref; do
  [ "$ref" = @REF@ ] || continue
  dir=$(git rev-parse --git-common-dir)
  case $new in
  *[!0]*)
    [ "$old $new" = "$(cat "$dir/factory/landing" 2>/dev/null)" ] && continue
    # reset, worktree add and pack-refs rewrite main to the value it already has
    [ "$new" = "$(git rev-parse --verify --quiet "$ref")" ] && continue
    ;;
  *)
    # pack-refs drops the loose copy of a packed ref; a real deletion holds the lock on packed-refs
    [ ! -e "$dir/packed-refs.lock" ] && grep -qxF "$old $ref" "$dir/packed-refs" 2>/dev/null && continue
    ;;
  esac
  echo "factory: only the merge queue moves $ref. Commit on a branch, then run: factory submit" >&2
  exit 1
done
exit 0
"""


def _hook(repo: Repo) -> tuple[Path, str]:
    return repo.common / "hooks/reference-transaction", HOOK.replace("@REF@", shlex.quote(f"refs/heads/{main_branch(repo)}"))


def _elsewhere(repo: Repo, folder: Path) -> str | None:
    """core.hooksPath, if it makes git ignore `folder`. A relative one names a different folder in every worktree."""
    r = repo.run("config", "--type=path", "core.hooksPath")
    value = r.stdout.strip()
    return None if r.returncode or (Path(value).is_absolute() and Path(value).resolve() == folder.resolve()) else value


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def refuses(repo: Repo) -> bool:
    """Ask git to prepare a move of main and then abort it. Only the hook's own refusal counts."""
    ref = f"refs/heads/{main_branch(repo)}"
    old = repo.sha(ref)
    new = blinded.commit_tree(repo, repo.git("rev-parse", f"{old}^{{tree}}"), old, "probe", 0)
    r = repo.run("update-ref", "--stdin", input=f"start\nupdate {ref} {new} {old}\nprepare\nabort\n")
    return r.returncode != 0 and "only the merge queue moves" in r.stderr


def armed(repo: Repo) -> bool:
    """Whether the hook that guards main is in place for every worktree. One merged with somebody else's has to prove itself."""
    path, text = _hook(repo)
    found = _read(path)
    if _elsewhere(repo, path.parent) is not None or not os.access(path, os.X_OK):
        return False
    return found == text or (HOOK_MARK in found and refuses(repo))


def arm(repo: Repo) -> Path:
    """Install the hook that refuses every other writer of main. Never touch a hook, or a hooks folder, that is not ours."""
    if (repo.common / "git-crypt").exists():
        raise FactoryError("this repo uses git-crypt, which the factory does not support: a builder could commit a secret that is encrypted twice")
    path, text = _hook(repo)
    if (value := _elsewhere(repo, path.parent)) is not None:
        raise FactoryError(
            f"core.hooksPath is {value!r}, so git does not run {path}. "
            f"Copy the hooks you need to {path.parent}, run `git config core.hooksPath {shlex.quote(str(path.parent))}`, then arm again"
        )
    if path.resolve() != repo.common.resolve() / "hooks" / path.name:
        raise FactoryError(f"{path} is reached through a link, so other repos may run it too; make it a real file in a real folder, then arm again")
    found = _read(path)
    ours = re.escape(HOOK).replace(re.escape("@REF@"), r"[^\n]*")  # ours, perhaps for a branch that is no longer main
    if not found or re.fullmatch(ours, found):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    elif text.removeprefix("#!/bin/sh\n") not in found:
        part = path.with_name("reference-transaction.factory")
        part.write_text(text, encoding="utf-8", newline="\n")
        raise FactoryError(f"{path} already exists and is not ours; add all of {part.name} from the same folder to it, or move it away, then arm again")
    path.chmod(0o755)
    if repo.ok("rev-parse", "--verify", "--quiet", f"refs/heads/{main_branch(repo)}") and not refuses(repo):
        raise FactoryError(f"{path} is in place, but git still let a trial move of main through; if you merged two hooks, ours must run too")
    return path


def revert(repo: Repo, store: Store, rev: str) -> Entry:
    """Submit the inverse of a commit on main as an ordinary entry, after the same review as any other."""
    sha = repo.sha(rev)
    main = repo.sha(f"refs/heads/{main_branch(repo)}")
    if not repo.is_ancestor(sha, main):
        raise FactoryError(f"{sha[:12]} is not on main")
    title = repo.git("log", "-1", "--format=%s", sha)
    before = repo.run("rev-parse", "--verify", "--quiet", f"{sha}^^{{tree}}").stdout.strip() or repo.git("mktree", input="")
    undo = repo.git("commit-tree", before, "-p", sha, "-m", "undo")
    tree, problem = _merge(repo, main, undo)
    if not tree:
        raise FactoryError(f"cannot revert {sha[:12]}: it {problem.why}")
    head = repo.git("commit-tree", tree, "-p", main, "-m", f'Revert "{title}"\n\nThis reverts commit {sha}.')
    if load_config(repo, main).queue.reviews_required:
        if problem := blinded.review_commit(repo, store, head, main).reason:
            raise FactoryError(f"the revert {head[:12]} was not approved: {problem}")
    entry = submit(repo, store, head, f"revert: {title}", f"Reverts {sha}.")
    store.emit("revert", sha=sha, entry=entry.id)
    return entry


def _cmd_submit(args) -> None:
    repo = Repo()
    head = repo.sha(args.rev)
    title = args.title or repo.git("log", "-1", "--format=%s", head)
    entry = submit(repo, Store(repo), head, title, args.body, args.task)
    print(f"queued {entry.id} {head[:12]} {entry.title}")


def _cmd_run(args) -> int:
    repo = Repo()
    store = Store(repo)
    while True:
        summary = step(repo, store)
        if summary:
            print(summary, flush=True)
            if summary.startswith("halted: "):
                return 1
        elif args.watch:
            time.sleep(args.watch)
        else:
            return 0


def _cmd_status(args) -> None:
    repo = Repo()
    store = Store(repo)
    print(f"main {repo.sha('refs/heads/' + main_branch(repo))[:12]}, {'armed' if armed(repo) else 'NOT ARMED: run `factory arm`'}")
    for e in store.entries():
        if e.state is not EntryState.LANDED:
            print(f"{e.state} {e.id} {e.head[:12]} {e.title}{': ' + _line(e.reason) if e.reason else ''}")


def drop(repo: Repo, store: Store, id: str) -> None:
    """Bounce one waiting entry by hand, such as one whose gate cannot give an answer."""
    with _lock(store):
        entry = next((e for e in store.entries(EntryState.QUEUED) if e.id == id), None)
        if entry is None:
            raise FactoryError(f"no entry {id} is waiting")
        _finish(repo, store, entry, reason="dropped by the operator", cause="dropped")


def _cmd_drop(args) -> None:
    repo = Repo()
    drop(repo, Store(repo), args.id)


def _cmd_arm(args) -> None:
    print(f"armed: {arm(Repo())}")


def _cmd_revert(args) -> None:
    repo = Repo()
    entry = revert(repo, Store(repo), args.sha)
    print(f"queued {entry.id} {entry.head[:12]} {entry.title}")


def register(sub) -> None:
    p = sub.add_parser("submit", help="put one exact commit in the merge queue")
    p.add_argument("rev")
    p.add_argument("--title", help="default: the commit's subject")
    p.add_argument("--body", default="")
    p.add_argument("--task", metavar="ID")
    p.set_defaults(func=_cmd_submit)

    q = sub.add_parser("queue", help="run the merge queue, or show it").add_subparsers(dest="action", required=True)
    p = q.add_parser("run", help="land entries until the queue is empty")
    p.add_argument("--watch", type=int, metavar="SECONDS", help="keep running and look for new entries this often")
    p.set_defaults(func=_cmd_run)
    q.add_parser("status", help="show main and what waits or bounced").set_defaults(func=_cmd_status)

    p = q.add_parser("drop", help="bounce one waiting entry by hand")
    p.add_argument("id")
    p.set_defaults(func=_cmd_drop)

    sub.add_parser("arm", help="install the hook that lets only the queue move main").set_defaults(func=_cmd_arm)
    p = sub.add_parser("revert", help="submit the revert of a commit on main")
    p.add_argument("sha")
    p.set_defaults(func=_cmd_revert)
