"""What the factory did, counted from events and git. A number that cannot be counted says "none yet"."""

from __future__ import annotations

import re
import time
from collections import Counter
from typing import NamedTuple

from factory.gitio import Repo, main_branch
from factory.store import Store

NONE = "none yet"
TEST_PATH = re.compile(r"(^|[/_.-])(tests?|specs?)([/_.-]|$)", re.IGNORECASE)


class Commit(NamedTuple):
    sha: str
    entry: str
    subject: str


def landed_commits(repo: Repo) -> list[Commit]:
    """Commits on main that the queue made, newest first."""
    out = repo.git("log", "--format=%H%x09%(trailers:key=Factory-Entry,valueonly,separator=%x2C)%x09%s", f"refs/heads/{main_branch(repo)}")
    commits = (Commit(*line.split("\t", 2)) for line in out.split("\n"))
    return [c for c in commits if c.entry]


def share(part: int, whole: int) -> str:
    return f"{part / whole:.0%} ({part} of {whole})" if whole else NONE


def peak(spans: list[tuple[float, float]]) -> int:
    """The most spans that overlap at any moment. One that starts as another ends does not overlap it."""
    running = most = 0
    for _, step in sorted([(start, 1) for start, _ in spans] + [(end, -1) for _, end in spans]):
        running += step
        most = max(most, running)
    return most


def measure(repo: Repo, store: Store, days: int, now: float) -> list[tuple[str, list[tuple[str, str]]]]:
    since = now - days * 86400
    every_land = store.events("land")
    landed_entries = {e.data["entry"] for e in every_land}
    on_main = {c.sha for c in landed_commits(repo)}
    lands = [e for e in every_land if e.at >= since and e.data["sha"] in on_main]
    # A revert counts once it lands, not when somebody asks for it.
    reverts = [e for e in store.events("revert") if e.data["entry"] in landed_entries]
    undone = {e.data["sha"] for e in reverts}
    in_window = {e.data["entry"] for e in lands}
    hours = Counter(int(e.at // 3600) for e in lands)
    hour, most = max(hours.items(), key=lambda kv: kv[1], default=(0, 0))

    velocity = [
        ("landings", str(len(lands)) if lands else NONE),
        ("per day", f"{len(lands) / days:.1f} over {days} days" if lands else NONE),
        ("peak hour", f"{most}, at {time.strftime('%Y-%m-%d %H:00 UTC', time.gmtime(hour * 3600))}" if lands else NONE),
        ("reverts", str(sum(e.data["entry"] in in_window for e in reverts))),
        ("clean", share(sum(e.data["sha"] not in undone for e in lands), len(lands)) + "; clean means landed and not reverted so far"),
    ]
    if lost := len(on_main - {e.data["sha"] for e in every_land}):
        velocity.append(("not counted", f"{lost} commits on main that the queue made and this clone has no record of"))

    bounces = [e for e in store.events("bounce") if e.at >= since]
    red = sum(e.data.get("cause") == "gate" for e in bounces)
    # Two reviewers who prove one defect under one title count once.
    live = {(f.get("sha"), f.get("title", "").casefold()) for e in store.events("review") if e.at >= since for f in e.data["findings"] if f.get("live")}
    others = Counter(e.data.get("cause", "unknown") for e in bounces if e.data.get("cause") != "gate")
    tested = sum(any(TEST_PATH.search(p) for p in repo.changed(f"{e.data['sha']}^", e.data["sha"])) for e in lands)
    projects = {t.id: t.project for t in store.tasks()}
    by_project = Counter(projects.get(e.data["task"], "no task") for e in lands)
    substance = [
        ("tasks done", str(len({e.data["task"] for e in lands} - {None}))),
        ("caught before main", f"{red + len(live)} ({red} bounces by a red gate, {len(live)} review findings with a live repro)"),
        ("other bounces", ", ".join(f"{cause} {n}" for cause, n in others.most_common()) or "0"),
        ("commits that touch tests", share(tested, len(lands))),
        ("by project", ", ".join(f"{name} {n}" for name, n in by_project.most_common()) or NONE),
    ]

    runs = [e for e in store.events("agent") if e.at >= since]
    costs = [e.data["cost_usd"] for e in runs if e.data.get("cost_usd") is not None]
    agents = [
        ("spawned", str(len(runs)) if runs else NONE),
        ("failed", share(sum(not e.data["ok"] for e in runs), len(runs))),
        ("peak at once", str(peak([(e.at - e.data["seconds"], e.at) for e in runs])) if runs else NONE),
        ("cost", f"${sum(costs):.2f}, reported by {len(costs)} of {len(runs)} runs" if costs else "not reported" if runs else NONE),
    ]
    return [("velocity", velocity), ("substance", substance), ("agents", agents)]


def cmd_stats(args) -> None:
    repo = Repo()
    print(f"last {args.days} days")
    for section, rows in measure(repo, Store(repo), args.days, time.time()):
        print(f"\n{section}")
        for label, value in rows:
            print(f"  {label}: {value}")


def _days(text: str) -> int:
    if (n := int(text)) < 1:
        raise ValueError
    return n


def register(sub) -> None:
    p = sub.add_parser("stats", help="landings, catches, agents and cost, from events and git")
    p.add_argument("--days", type=_days, default=7)
    p.set_defaults(func=cmd_stats)
