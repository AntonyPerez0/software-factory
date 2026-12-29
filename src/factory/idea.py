"""From one idea to a finished result: plan, build and land each task in order, then check the result against the idea.

A failed task ends the turn, and the next turn plans again knowing why. The loop ends when the check finds nothing
missing, or at the turn or spending limit. Killed at any point, `factory idea --resume` goes on from what is on disk."""

from __future__ import annotations

import secrets
import time
from dataclasses import asdict, dataclass, replace

from factory import projects, queue
from factory.gitio import Repo
from factory.model import FactoryError, TaskState
from factory.store import Store, read_json, write_json

PLAN = """The operator asked for this:

{idea}

File the tasks that deliver it, in the order they must land, most urgent first. Each one lands on main before the
next is built, so each must leave the product working. Make the first one the thinnest version a person can use.
File as few as will do it. One is fine. Add nothing the operator did not ask for."""

CHECK = """The operator asked for this:

{idea}

So far:

{done}

Run the product in src/ the way the operator would, and judge whether they have what they asked for.
Write report.md: how to run it, what you tried, and what you saw. If the operator has what they asked for, write [] to
tasks.json. Otherwise file only what is missing or broken, in the order it must land. If a task failed, plan around
the reason. Add nothing the operator did not ask for."""


@dataclass(frozen=True)
class Idea:
    id: str
    text: str
    created: float
    state: str = "open"  # open | done | stopped
    turns: int = 0
    tasks: tuple[str, ...] = ()
    planned: int = 0  # how many of the last tasks belong to the current turn
    note: str = ""
    report: str = ""


def save(store: Store, idea: Idea) -> Idea:
    write_json(store.dir / "ideas" / f"{idea.id}.json", asdict(idea))
    return idea


def start(store: Store, text: str) -> Idea:
    if not text.strip():
        raise FactoryError("say what you want built")
    return save(store, Idea(f"i{secrets.token_hex(4)}", text.strip(), time.time()))


def latest(store: Store) -> Idea:
    raws = [read_json(p) for p in (store.dir / "ideas").glob("[!.]*.json")]
    if not raws:
        raise FactoryError("there is no idea to resume")
    raw = max(raws, key=lambda r: r["created"])
    return Idea(**{**raw, "tasks": tuple(raw["tasks"])})


def spent(store: Store, idea: Idea) -> float:
    return sum(e.data.get("cost_usd") or 0 for e in store.events("agent") if e.at >= idea.created)


def _drain(repo: Repo, store: Store, say) -> str:
    """Land what is queued. Returns why the queue stopped, or ""."""
    while line := queue.step(repo, store):
        say(line)
        if line.startswith("halted: "):
            return f"the queue {line}. Fix the cause, or run `factory queue drop ID` for the entry that causes it"
    return ""


def _turn(repo: Repo, store: Store, idea: Idea) -> Idea:
    if idea.turns == 0:
        slot, goal = "builder_a", PLAN.format(idea=idea.text)
    else:  # a model that built none of it judges the result
        tasks = [store.task(id) for id in idea.tasks]
        done = "\n".join(f"- {t.state}: {t.title}" + (f"\n  {t.note}" if t.state is TaskState.FAILED else "") for t in tasks)
        slot, goal = "reviewer_1", CHECK.format(idea=idea.text, done=done)
    filed, report = projects.coordinate(repo, store, slot, goal)
    if not filed and idea.turns == 0:
        raise FactoryError("the coordinator filed no task for this idea; say more about what you want")
    filed.sort(key=lambda t: t.priority)
    return save(store, replace(idea, turns=idea.turns + 1, tasks=(*idea.tasks, *(t.id for t in filed)), planned=len(filed),
                               report=report or idea.report, state="open" if filed else "done"))


def run(repo: Repo, store: Store, idea: Idea, max_usd: float, max_turns: int, say=print) -> Idea:
    idea = save(store, replace(idea, state="open", note=""))

    def stop(why: str) -> Idea:
        return save(store, replace(idea, state="stopped", note=why))

    first_turn = idea.turns
    while True:
        if halted := _drain(repo, store, say):
            return stop(halted)
        turn = [store.task(id) for id in idea.tasks[len(idea.tasks) - idea.planned:]]
        waiting = [t for t in turn if t.state not in projects.FINISHED]
        if any(t.state is TaskState.FAILED for t in turn):
            for t in waiting:
                store.save_task(replace(t, state=TaskState.FAILED, note="not started: an earlier task failed, so the rest is planned again"))
            waiting = []
        if (cost := spent(store, idea)) >= max_usd:
            return stop(f"spent ${cost:.2f} of the ${max_usd:.2f} limit")
        if not waiting:
            if idea.turns - first_turn >= max_turns:
                return stop(f"not finished after {max_turns} rounds of planning")
            say("checking the result against the idea" if idea.turns else "planning")
            idea = _turn(repo, store, idea)
            if idea.state == "done":
                return idea
            for id in idea.tasks[-idea.planned:]:
                say(f"planned {store.task(id).title!r}")
            continue
        task = waiting[0]
        say(f"building {task.title!r} (${cost:.2f} so far)")
        built = projects.work_task(repo, store, task.id, retry=True)
        if built is None:
            return stop(f"task {task.id} is being worked on by another process")
        if built.state is TaskState.HELD:
            built = store.save_task(replace(built, state=TaskState.FAILED))
        if built.state is TaskState.FAILED:
            say(f"failed {task.title!r}: {built.note.strip().splitlines()[0]}")


def summary(store: Store, idea: Idea) -> str:
    tasks = [store.task(id) for id in idea.tasks]
    lines = [f"{idea.state}: {idea.note}" if idea.note else idea.state]
    lines += [f"  {t.state:9}  {t.title}" for t in tasks]
    lines.append(f"cost: ${spent(store, idea):.2f}, as reported by the agents")
    if idea.report:
        lines.append(f"\n{idea.report.strip()}")
    return "\n".join(lines)


def _cmd_idea(args) -> int:
    repo = Repo()
    store = Store(repo)
    if bool(args.text) == args.resume:
        raise FactoryError("give an idea, or --resume the last one")
    if not queue.armed(repo):
        raise FactoryError("main is not protected here; run `factory init`, set the checks, commit, then `factory arm`")
    idea = latest(store) if args.resume else start(store, args.text)
    idea = run(repo, store, idea, args.max_usd, args.max_turns, say=lambda line: print(line, flush=True))
    print(summary(store, idea))
    return 0 if idea.state == "done" else 1


def register(sub) -> None:
    p = sub.add_parser("idea", help="plan, build, review, land and check one idea")
    p.add_argument("text", nargs="?")
    p.add_argument("--resume", action="store_true", help="go on with the last idea")
    p.add_argument("--max-usd", type=float, default=25.0, help="stop before the next step once this much is spent (default 25)")
    p.add_argument("--max-turns", type=int, default=4, help="rounds of planning and checking (default 4)")
    p.set_defaults(func=_cmd_idea)
