"""From one idea to a finished result: plan, build and land each task in order, then check the result against the idea.

A failed task ends the turn, and the next turn plans again knowing why. The loop ends when the check finds nothing
missing, or at the turn or spending limit. Killed at any point, `factory idea --resume` goes on from what is on disk."""

from __future__ import annotations

import secrets
import time
from dataclasses import asdict, dataclass, replace

from factory import agents, blinded, projects, queue
from factory.gitio import Repo, load_config, main_branch
from factory.model import FactoryError, TaskState
from factory.store import Store, only_one, read_json, write_json

UNREPORTED = 2.0  # dollars charged for a run that reported no cost, until a run of its role has reported one
OWNER = "idea"  # marks the claims of `factory idea`; the lock allows one at a time, so what an earlier one left is dead
LISTED = "An open task above is part of this only if you list it again, with exactly its title."

PLAN = """The operator asked for this:

{idea}

File the tasks that deliver it, in the order they must land, most urgent first. Each one lands on main before the
next is built, so each must leave the product working. Make the first one the thinnest version a person can use.
File as few as will do it. One is fine. Add nothing the operator did not ask for.
{listed}"""

CHECK = """The operator asked for this:

{idea}

So far:

{done}

Run the product in src/ the way the operator would, and judge whether they have what they asked for.
Write report.md: how to run it, what you tried, and what you saw. If the operator has what they asked for, write [] to
tasks.json. Otherwise file only what is missing or broken, in the order it must land. If a task failed, plan around
the reason. If no task above is done, nothing was changed: then write [] only if the product already did all of this,
and say so in report.md. Add nothing the operator did not ask for.
{listed}"""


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
    """Write it down. It is the one this process works on, so every agent started from here on counts as its cost."""
    store.idea = idea.id
    write_json(store.dir / "ideas" / f"{idea.id}.json", asdict(idea))
    return idea


def start(store: Store, text: str) -> Idea:
    if not text.strip():
        raise FactoryError("say what you want built")
    return save(store, Idea(f"i{secrets.token_hex(4)}", text.strip(), time.time()))


def latest(store: Store, id: str | None = None) -> Idea:
    """The newest unfinished idea, or the one with this id."""
    raws = [read_json(p) for p in (store.dir / "ideas").glob("[!.]*.json")]
    raws = [r for r in raws if r["state"] != "done" and id in (None, r["id"])]
    if not raws:
        raise FactoryError(f"there is no unfinished idea {id or ''}".rstrip())
    raw = max(raws, key=lambda r: r["created"])
    return Idea(**{**raw, "tasks": tuple(raw["tasks"])})


def costs(store: Store, idea: Idea) -> list[tuple[float, bool]]:
    """What each agent run of this idea cost, and whether it reported that. A run that did not, or that has no end
    because the factory was killed, is charged the most that a run of its role had reported by then."""
    most: dict[str, float] = {}
    found = []
    events = store.events("agent_start", "agent")
    ended = {e.data.get("run") for e in events if e.kind == "agent"}
    for e in events:
        if e.kind == "agent_start" and e.data["run"] in ended:
            continue
        role, cost = e.data["role"], e.data.get("cost_usd")
        if cost is not None:
            most[role] = max(cost, most.get(role, 0.0))
        if e.data.get("idea") == idea.id:
            found.append((most.get(role, UNREPORTED) if cost is None else cost, cost is not None))
    return found


def spent(store: Store, idea: Idea) -> float:
    return sum(cost for cost, _ in costs(store, idea))


def _drain(repo: Repo, store: Store, say) -> str:
    """Land what is queued. Returns why the queue stopped, or ""."""
    while line := queue.step(repo, store):
        say(line)
        if line.startswith("halted: "):
            return f"the queue {line}. Fix the cause, or run `factory queue drop ID` for the entry that causes it"
    return ""


def _turn(repo: Repo, store: Store, idea: Idea) -> Idea:
    if idea.turns == 0:
        slot, goal = "builder_a", PLAN.format(idea=idea.text, listed=LISTED)
    else:  # a model that built none of it judges the result
        tasks = [store.task(id) for id in idea.tasks]
        done = "\n".join(f"- {t.state}: {t.title}" + (f"\n  {t.note}" if t.state is TaskState.FAILED and not t.source.startswith("trigger:") else "")
                         for t in tasks)  # a trigger's note can quote its alert, which this agent must not see
        slot, goal = "reviewer_1", CHECK.format(idea=idea.text, done=done, listed=LISTED)
    asked, report = projects.coordinate(repo, store, slot, goal)
    if not asked and idea.turns == 0:
        raise FactoryError("the coordinator filed no task for this idea; say more about what you want")
    if not asked and not report.strip():
        raise FactoryError("the check found nothing missing but wrote no report.md, so nothing shows that it ran the product; "
                           "`factory idea --resume` checks again")
    return save(store, replace(idea, turns=idea.turns + 1, tasks=(*idea.tasks, *(t.id for t in asked)), planned=len(asked),
                               report=report, state="open" if asked else "done"))


def run(repo: Repo, store: Store, idea: Idea, max_usd: float, max_turns: int, say=print) -> Idea:
    """Work on the idea until it is done or must stop. The caller holds the lock that `_cmd_idea` takes."""
    idea = save(store, replace(idea, state="open", note=""))

    def stop(why: str) -> Idea:
        return save(store, replace(idea, state="stopped", note=why))

    def approved(task) -> bool | None:
        return blinded.approved(store, task.head, load_config(repo, main_branch(repo)).queue.reviews_required)

    first_turn = idea.turns
    while True:
        if halted := _drain(repo, store, say):
            return stop(halted)
        turn = [store.task(id) for id in idea.tasks[len(idea.tasks) - idea.planned:]]
        waiting = [t for t in turn if t.state not in projects.FINISHED]
        if any(t.state is TaskState.FAILED for t in turn):
            for t in waiting:
                if t.source == "coordinator" and t.created >= int(idea.created) and t.state is TaskState.OPEN:  # else it is not only ours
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
        if task.state is not TaskState.HELD or not approved(task):
            say(f"building {task.title!r} (${cost:.2f} so far)")
            task = projects.work_task(repo, store, task.id, retry=True, owner=OWNER)
        if task is None:
            return stop(f"task {waiting[0].id} is being worked on by another process")
        if task.state is TaskState.HELD:  # a built commit is kept unless a reviewer turned it down
            verdict = approved(task)
            if verdict:
                return stop(f"task {task.id} is built and held. See `factory task show {task.id}`; `factory approve {task.id}` submits it")
            if verdict is None:
                return stop(f"task {task.id} is built, but a reviewer gave no usable verdict on it twice; --resume asks again")
            task = store.save_task(replace(task, state=TaskState.FAILED))
        if task.state is TaskState.FAILED:
            say(f"failed {task.title!r}: {task.note.strip().splitlines()[0]}")


def summary(store: Store, idea: Idea) -> str:
    tasks = [store.task(id) for id in idea.tasks]
    lines = [f"{idea.state}: {idea.note}" if idea.note else idea.state]
    if not any(t.state is TaskState.DONE for t in tasks):
        lines.append("nothing was changed: no work for this idea landed")
    lines += [f"  {t.state:9}  {t.title}" for t in tasks]
    runs = costs(store, idea)
    lines.append(f"cost: ${spent(store, idea):.2f}, as reported by the agents")
    if guessed := sum(not reported for _, reported in runs):
        lines[-1] += f"; {guessed} of {len(runs)} runs reported no cost and are estimated"
    if idea.state != "done":
        lines.append(f"`factory idea --resume {idea.id}` goes on with it")
    if idea.report.strip():
        lines.append(("\n" if idea.state == "done" else "\nThe last check, before any later work:\n") + idea.report.strip())
    return "\n".join(lines)


def _cmd_idea(args) -> int:
    repo = Repo()
    store = Store(repo)
    if not args.text and not args.resume:
        raise FactoryError("give an idea, or --resume the last one")
    if not queue.armed(repo):
        raise FactoryError("main is not protected here; run `factory init`, set the checks, commit, then `factory arm`")
    with only_one(store.dir / "idea.lock", "another `factory idea` is running in this repo; wait for it, or stop it first"):
        agents.stop_orphans(store)
        idea = latest(store, args.text) if args.resume else start(store, args.text)
        idea = run(repo, store, idea, args.max_usd, args.max_turns, say=lambda line: print(line, flush=True))
        print(summary(store, idea))
    return 0 if idea.state == "done" else 1


def register(sub) -> None:
    p = sub.add_parser("idea", help="plan, build, review, land and check one idea")
    p.add_argument("text", nargs="?", help="what you want; with --resume, the id of an idea")
    p.add_argument("--resume", action="store_true", help="go on with the last unfinished idea")
    p.add_argument("--max-usd", type=float, default=25.0, help="stop before the next step once this much is spent (default 25)")
    p.add_argument("--max-turns", type=int, default=4, help="rounds of planning and checking (default 4)")
    p.set_defaults(func=_cmd_idea)
