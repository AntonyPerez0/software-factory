"""The merge queue: the only writer of main."""

from __future__ import annotations

import os
import secrets
import shlex
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping

from factory import blinded, gate
from factory.config import Config
from factory.gitio import GitError, Repo, load_config, main_branch
from factory.model import Entry, EntryState, FactoryError, TaskState, Verdict
from factory.store import Store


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


def plan(n: int, results: Mapping[int, Verdict]) -> Action:
    """The next move for a stack of n entries. Keys of results are prefix lengths; 0 is main itself."""
    for prefix, verdict in sorted(results.items()):
        if verdict is Verdict.ERROR:
            return Halt(f"the gate could not judge {f'the first {prefix} entries' if prefix else 'main'}")
    if results.get(0) is Verdict.RED:
        return Halt("main itself is red; submit a fix, or run `factory gate` on it again if that was a fluke")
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


@contextmanager
def _lock(store: Store):
    """One queue process at a time. The OS releases this lock when the process dies."""
    store.dir.mkdir(parents=True, exist_ok=True)
    with open(store.dir / "queue.lock", "a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise FactoryError("another process is running the queue") from None
        yield


def _finish(repo: Repo, store: Store, entry: Entry, sha: str | None = None, reason: str = "") -> None:
    """Record that an entry landed as `sha`, or bounced. The entry is saved last, so a crash repeats this safely."""
    kind = "land" if sha else "bounce"
    if not any(e.data.get("entry") == entry.id for e in store.events(kind)):
        extra = {"sha": sha, "seconds": round(time.time() - entry.submitted, 3)} if sha else {"reason": reason}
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


def _clean_at(repo: Repo, tree: Path, rev: str) -> bool:
    return all(repo.ok("diff-index", "--quiet", *cached, rev, "--", cwd=tree) for cached in ([], ["--cached"]))


def _sync_worktrees(repo: Repo, ref: str, old: str, new: str) -> None:
    """Move the files of clean worktrees that have main checked out. Leave edited ones alone."""
    for block in repo.git("worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        tree = Path(lines[0].removeprefix("worktree "))
        if f"branch {ref}" not in lines or not tree.is_dir():
            continue
        repo.run("update-index", "-q", "--refresh", cwd=tree)
        if _clean_at(repo, tree, new):
            continue
        if not _clean_at(repo, tree, old) or not repo.ok("read-tree", "-m", "-u", old, new, cwd=tree):
            _warn(f"{tree} has local changes, so its files stay at {old[:12]} while main is at {new[:12]}")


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


def _squash(repo: Repo, tip: str, entry: Entry) -> tuple[str | None, str]:
    """One commit on `tip` that holds the entry's change, or None and the reason. Same input, same SHA."""
    r = repo.run("merge-tree", "--write-tree", "--name-only", "--no-messages", tip, entry.head)
    if r.returncode > 1:
        raise GitError(f"git merge-tree failed: {r.stderr.strip()}")
    tree, *files = r.stdout.splitlines()
    if r.returncode:
        return None, f"conflicts with main in {', '.join(files)}"
    if tree == repo.git("rev-parse", f"{tip}^{{tree}}"):
        return None, "changes nothing that is not already on main"
    name, email = repo.git("log", "-1", "--format=%an%x00%ae", entry.head).split("\0")
    date = f"@{entry.submitted} +0000"
    trailers = f"Factory-Entry: {entry.id}" + (f"\nFactory-Task: {entry.task}" if entry.task else "")
    message = "\n\n".join(part for part in (entry.title, entry.body, trailers) if part) + "\n"
    env = {
        "GIT_AUTHOR_NAME": name or "unknown",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_NAME": "factory",
        "GIT_COMMITTER_EMAIL": "factory@localhost",
        "GIT_COMMITTER_DATE": date,
    }
    return repo.git("commit-tree", tree, "-p", tip, "-F", "-", input=message, env=env), ""


def _stack(repo: Repo, store: Store, cfg: Config, main: str) -> tuple[list[tuple[Entry, str]], list[tuple[Entry, str]]]:
    """The oldest entries as commits stacked on main, and those that cannot be stacked, with the reason."""
    stack: list[tuple[Entry, str]] = []
    refused: list[tuple[Entry, str]] = []
    for entry in store.entries(EntryState.QUEUED):
        if len(stack) == cfg.queue.batch_max:
            break
        if problem := _review_problem(store, entry, cfg.queue.reviews_required):
            refused.append((entry, problem))
            continue
        base = repo.git("merge-base", main, entry.head)
        core = any(cfg.is_core(p) for p in repo.changed(base, entry.head))
        if core and stack:
            break
        tip = stack[-1][1] if stack else main
        sha, problem = _squash(repo, tip, entry)
        if sha:
            problem = gate.skill_problem(repo, store, tip, sha)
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
            _finish(repo, store, entry, reason=problem)
            done.append(f"bounced {entry.title!r}: {_line(problem)}")
        if not stack:
            return "; ".join(done)

        shas = [main, *(sha for _, sha in stack)]
        results: dict[int, Verdict] = {}
        why: dict[int, str] = {}
        while isinstance(action := plan(len(stack), results), Gate):
            results[action.prefix], why[action.prefix] = gate.gate_change(repo, store, shas[action.prefix], main)
            _crash_point("gated")
        if isinstance(action, Halt):
            reason = f"{action.reason}: {[*why.values()][-1]}"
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
            entry, reason = stack[action.bounce - 1][0], why[action.bounce]
            _finish(repo, store, entry, reason=reason)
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
    path = repo.root / repo.git("rev-parse", "--git-path", "hooks/reference-transaction")
    return path, HOOK.replace("@REF@", shlex.quote(f"refs/heads/{main_branch(repo)}"))


def armed(repo: Repo) -> bool:
    """Whether the hook that guards main is in place and executable."""
    path, text = _hook(repo)
    return path.is_file() and path.read_text(encoding="utf-8") == text and os.access(path, os.X_OK)


def arm(repo: Repo) -> Path:
    """Install the hook that refuses every other writer of main."""
    path, text = _hook(repo)
    if path.exists() and HOOK_MARK not in path.read_text(encoding="utf-8", errors="replace"):
        raise FactoryError(f"{path} already exists and is not ours; merge the two by hand or move it away, then arm again")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return path


def revert(repo: Repo, store: Store, rev: str) -> Entry:
    """Submit the inverse of a commit on main as an ordinary entry, after the same review as any other."""
    sha = repo.sha(rev)
    main = repo.sha(f"refs/heads/{main_branch(repo)}")
    if not repo.is_ancestor(sha, main):
        raise FactoryError(f"{sha[:12]} is not on main")
    title = repo.git("log", "-1", "--format=%s", sha)
    with repo.checkout(main) as tree:
        repo.git("revert", "--no-edit", sha, cwd=tree)
        head = repo.git("rev-parse", "HEAD", cwd=tree)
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
        _finish(repo, store, entry, reason="dropped by the operator")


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
