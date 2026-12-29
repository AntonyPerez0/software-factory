"""Deterministic simulation of the merge queue on a real repo, with kills and gate faults.

    python3 tests/test_queue_sim.py --seed N

A seed picks the entries, their order, when they are submitted, and where the queue dies. After every step and
every death the invariants must hold. The trace has no times, paths or hashes: one seed always gives the same bytes.
"""

import argparse
import contextlib
import io
import os
import random
import sys
import unittest
from unittest import mock

from helpers import CONFIG, PY, RepoCase

from factory import gate, queue
from factory.gitio import Repo, load_config
from factory.model import CheckResult, EntryState, FactoryError, Verdict
from factory.store import Store

CHECK = """
import pathlib, sys
here = pathlib.Path(".")
print("ran 1")
if any(here.glob("*.mute")):
    sys.exit(127)
sys.exit(any(here.glob("*.bad")) or any(p.with_suffix(".right").exists() for p in here.glob("*.left")))
"""
# clash: all rewrite the same file, so only the first can land. spoiler: a bad entry that clashes with those.
# pair: two entries that are fine alone and red together. mute: the gate can never give an answer for it.
KINDS = ("good", "bad", "core", "spoiler", "clash", "clash", "pair", "mute")


class Killed(BaseException):
    pass


class World:
    def __init__(self, seed: int):
        self.rng = random.Random(seed)
        self.trace = [f"seed {seed}"]
        self.kinds: dict[str, str] = {}  # title -> kind
        self.fuse = 0  # the queue dies at the fuse-th crash point; 0 is never
        self.faults = True
        self.outage = 0  # from the outage-th gate of a step on, until the step ends, no check can answer; 0 is never
        self.stamps = 0
        self.case = RepoCase()
        self.case.config = CONFIG.replace(f"{PY} check.py", f"{PY} -S check.py")
        self.case.setUp()
        self.repo, self.store = self.case.repo, Store(self.case.repo)
        self.real_gate = gate.gate_local
        with mock.patch.dict(os.environ, GIT_AUTHOR_DATE="@1700000000 +0000", GIT_COMMITTER_DATE="@1700000000 +0000"):
            self.base = self.case.change({"check.py": CHECK, "shared.txt": "nobody\n"}, "start")
        self.repo.git("update-ref", "refs/heads/main", self.base)
        self.tree = self.case.root.parent / "tree"
        self.repo.git("worktree", "add", "-q", str(self.tree), "main")
        queue.arm(self.repo)

    def say(self, line: str) -> None:
        self.trace.append(line)

    def stamp(self) -> tuple[str, int]:
        self.stamps += 1
        return f"{self.stamps:03}", 1_700_000_000 + self.stamps // 2

    def crash_point(self, name: str) -> None:
        if self.fuse:
            self.fuse -= 1
            if not self.fuse:
                self.say(f"killed at: {name}")
                raise Killed

    def gate_local(self, *args):
        if self.faults and self.rng.random() < 0.1:
            self.say("gate fault")
            raise FactoryError("simulated fault")
        if self.outage:
            self.outage -= 1
            if not self.outage:
                self.outage = 1
                self.say("outage")
                with mock.patch.object(gate, "run_check", lambda check, cwd: CheckResult(check.name, Verdict.ERROR, 0, 0, "outage")):
                    return self.real_gate(*args)
        return self.real_gate(*args)

    def plans(self) -> list[tuple[str, str, dict]]:
        """(title, kind, files) for each entry, in the order they are submitted."""
        kinds = [*KINDS, *self.rng.choices(KINDS, k=self.rng.randrange(4))]
        out = []
        for i, kind in enumerate(kinds):
            files = {
                "good": [{f"{i}.txt": "x"}],
                "bad": [{f"{i}.bad": "x"}],
                "core": [{f"core/{i}": "x"}],
                "clash": [{"shared.txt": f"{i}\n"}],
                "mute": [{f"{i}.mute": "x"}],
                "spoiler": [{f"{i}.bad": "x", "shared.txt": f"{i}\n"}],
                "pair": [{f"{i}.left": "x"}, {f"{i}.right": "x"}],
            }[kind]
            out += [(f"{kind}-{i}{'ab'[n] if len(files) > 1 else ''}", kind, f) for n, f in enumerate(files)]
        self.rng.shuffle(out)
        return out

    def submit(self, title: str, kind: str, files: dict) -> None:
        onto_main = kind not in ("clash", "spoiler") and self.rng.random() < 0.5
        self.say(f"submit {title}{' on main' if onto_main else ''}")
        head = self.case.change(files, title, base="main" if onto_main else self.base)
        queue.submit(self.repo, self.store, head, title)
        self.kinds[title] = kind

    def step(self) -> str:
        """One queue process: a new Repo and Store, which may die at a crash point."""
        self.fuse = self.rng.randrange(1, 14) if self.faults and self.rng.random() < 0.6 else 0
        self.outage = self.rng.randrange(1, 5) if self.faults and self.rng.random() < 0.2 else 0
        repo = Repo(self.repo.root)
        summary = "killed"
        with contextlib.suppress(Killed):
            summary = queue.step(repo, Store(repo))
        self.fuse = self.outage = 0
        if summary.startswith("halted: "):
            self.say("halted")
        states = {s: [e.title for e in self.store.entries(s)] for s in EntryState}
        self.say(f"main: {' '.join(self.landed())} | bounced: {' '.join(states[EntryState.BOUNCED])}")
        self.check()
        return summary

    def landed(self) -> list[str]:
        return self.repo.git("log", "--reverse", "--format=%s", f"{self.base}..main").split()

    def check(self) -> None:
        """What must hold at every moment, also right after a kill."""
        assert not self.repo.git("rev-list", "--merges", "main"), "merge commit on main"
        values = self.repo.git("reflog", "show", "--format=%H", "refs/heads/main").split()[::-1]
        values = values[values.index(self.base) :]
        cfg = load_config(self.repo, "main")
        for old, new in zip(values, values[1:]):
            assert self.repo.is_ancestor(old, new), "main moved other than forward"
            receipt = self.store.gate(new, cfg.hash, "local")
            assert receipt and receipt.verdict is Verdict.GREEN, "main pointed at a commit without a green receipt"
        landed = self.landed()
        assert len(set(landed)) == len(landed), "an entry landed twice"
        for e in self.store.entries():
            kind = self.kinds[e.title]
            assert not (e.title in landed and kind in ("bad", "spoiler", "mute")), "a bad entry landed"
            assert not (e.state is EntryState.LANDED and e.title not in landed), "an entry is recorded as landed but is not on main"
            assert not (e.state is EntryState.BOUNCED and e.title in landed), "an entry landed and bounced"
            assert not (e.state is EntryState.BOUNCED and kind in ("good", "core")), "a good entry was lost"
            clashed = e.state is EntryState.BOUNCED and kind == "clash"
            assert not clashed or any(self.kinds[t] == "clash" for t in landed), "bounced for a clash with something not on main"

    def finish(self) -> None:
        """What must hold once the queue is empty."""
        assert not self.store.entries(EntryState.QUEUED), "entries are left"
        landed, entries = self.landed(), self.store.entries()
        shas = self.repo.git("rev-list", "main").split()
        for e in entries:
            events = [x for x in self.store.events("land", "bounce") if x.data["entry"] == e.id]
            assert len(events) == 1, f"{e.title} has {len(events)} outcomes"
            assert (e.landed_sha in shas) == (e.state is EntryState.LANDED), f"{e.title} has the wrong landed_sha"
        assert sum(self.kinds[t] == "clash" for t in landed) == 1, "exactly one of the clashing entries can land"
        for pair in {t[:-1] for t, k in self.kinds.items() if k == "pair"}:
            assert sum(t[:-1] == pair for t in landed) == 1, "exactly one of a pair can land"
        assert not (self.store.dir / "landing").exists(), "the landing authority is left behind"
        assert not self.repo.git("status", "--porcelain", cwd=self.tree), "the checkout of main did not follow"
        assert self.repo.git("symbolic-ref", "HEAD", cwd=self.tree) == "refs/heads/main", "the checkout of main left it"
        with self.repo.checkout(self.repo.sha("main")) as tree:
            result = gate.run_check(load_config(self.repo, "main").checks[0], tree)
        assert result.verdict is Verdict.GREEN, "main does not pass its own check"

    def run(self) -> None:
        todo = self.plans()
        while todo:
            for _ in range(min(self.rng.randrange(1, 5), len(todo))):
                self.submit(*todo.pop(0))
            for _ in range(self.rng.randrange(3)):
                self.step()
        while self.rng.random() < 0.8:
            self.step()
        self.faults = False
        for _ in range(len(self.kinds) + 1):
            if not self.step():
                break
        self.finish()
        self.say("ok")


def simulate(seed: int) -> str:
    """Run one seed and return its trace. An AssertionError carries the trace up to the violation."""
    world = World(seed)
    patches = (
        mock.patch.object(queue, "_crash_point", world.crash_point),
        mock.patch.object(queue, "_stamp", world.stamp),
        mock.patch.object(gate, "gate_local", world.gate_local),
        mock.patch.dict(os.environ, GIT_AUTHOR_DATE="@1700000000 +0000", GIT_COMMITTER_DATE="@1700000000 +0000"),
        contextlib.redirect_stderr(io.StringIO()),
    )
    try:
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            world.run()
    except AssertionError as e:
        raise AssertionError("\n".join([*world.trace, f"VIOLATION: {e}"])) from e
    finally:
        world.case.doCleanups()
    return "\n".join(world.trace)


class QueueSimTest(unittest.TestCase):
    def test_seeds_hold_the_invariants_and_replay_exactly(self):
        for seed in (0, 1, 5):
            with self.subTest(seed=seed):
                self.assertEqual(simulate(seed), simulate(seed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, required=True)
    try:
        print(simulate(parser.parse_args().seed))
    except AssertionError as violation:
        print(violation)
        sys.exit(1)
