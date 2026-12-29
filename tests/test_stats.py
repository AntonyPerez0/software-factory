import unittest
from unittest import mock

from helpers import RepoCase

from factory import stats, store as store_module
from factory.model import Task
from factory.store import Store

DAY = 86400


class Peak(unittest.TestCase):
    def test_counts_overlap_only(self):
        self.assertEqual(stats.peak([]), 0)
        self.assertEqual(stats.peak([(0, 10), (10, 20)]), 1)
        self.assertEqual(stats.peak([(0, 10), (5, 20), (6, 7), (12, 30)]), 3)


class Stats(RepoCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.repo)
        self.now = 1_800_000_000.0
        self.repo.git("checkout", "-q", "main")

    def emit(self, kind, ago=0.0, **data):
        with mock.patch.object(store_module.time, "time", return_value=self.now - ago):
            self.store.emit(kind, **data)

    def land(self, entry, files, ago=0.0, task=None):
        sha = self.commit(files, f"work {entry}\n\nFactory-Entry: {entry}")
        self.emit("land", ago, entry=entry, title=entry, task=task, sha=sha, seconds=1.0)
        return sha

    def rows(self, days=7):
        return {k: v for _, rows in stats.measure(self.repo, self.store, days, self.now) for k, v in rows}

    def test_an_idle_factory_claims_nothing(self):
        rows = self.rows()
        for label in ("landings", "per day", "peak hour", "commits that touch tests", "by project", "spawned", "failed", "cost"):
            self.assertEqual(rows[label], "none yet", label)
        self.assertTrue(rows["clean"].startswith("none yet"))
        self.assertNotIn("%", str(rows))

    def test_landings_and_reverts(self):
        self.land("old", {"a": "0"}, ago=30 * DAY)
        bad = self.land("e1", {"a": "1"}, ago=DAY)
        self.land("e2", {"tests/test_a.py": "1", "a": "2"}, ago=100)
        self.land("e3", {"contest.py": "1"}, ago=50)
        self.emit("revert", sha=bad, entry="r1")
        self.assertTrue(self.rows()["clean"].startswith("100% (3 of 3)"))
        self.land("r1", {"a": "0"}, ago=10)
        rows = self.rows()
        self.assertEqual((rows["landings"], rows["per day"], rows["reverts"]), ("4", "0.6 over 7 days", "1"))
        self.assertTrue(rows["clean"].startswith("75% (3 of 4)"))
        self.assertTrue(rows["peak hour"].startswith("3, at 2027-01-15"))
        self.assertEqual(rows["commits that touch tests"], "25% (1 of 4)")

    def test_a_landing_that_git_does_not_have_is_not_counted(self):
        self.emit("land", entry="ghost", title="x", task=None, sha=self.base, seconds=1.0)
        self.assertEqual(self.rows()["landings"], "none yet")

    def test_a_landing_without_a_record_is_reported(self):
        self.commit({"a": "1"}, "x\n\nFactory-Entry: e9")
        self.assertIn("1 commits on main", self.rows()["not counted"])

    def test_substance(self):
        self.store.save_task(Task("t1", "t", "", "performance-engine"))
        self.land("e1", {"a": "1"}, task="t1")
        self.land("e2", {"a": "2"})
        self.emit("bounce", entry="e3", reason="red", cause="gate")
        self.emit("bounce", ago=9 * DAY, entry="e4", reason="red", cause="gate")
        for cause in ("conflict", "conflict", "dropped"):
            self.emit("bounce", entry="e5", reason="x", cause=cause)
        self.emit("bounce", entry="e6", reason="from before causes were recorded")
        found = {"sha": "s1", "title": "Off by one", "live": True}
        self.emit("review", task="t1", findings=[found, {**found, "title": "advice", "live": False}])
        self.emit("review", task="t1", findings=[{**found, "title": "off by one"}])
        rows = self.rows()
        self.assertEqual(rows["tasks done"], "1")
        self.assertEqual(rows["caught before main"], "2 (1 bounces by a red gate, 1 review findings with a live repro)")
        self.assertEqual(rows["other bounces"], "conflict 2, dropped 1, unknown 1")
        self.emit("review", task="t2", findings=[{**found, "sha": "s2"}])
        self.assertTrue(self.rows()["caught before main"].startswith("3 (1 bounces by a red gate, 2 review"))
        self.assertEqual(rows["by project"], "performance-engine 1, no task 1")

    def test_agents(self):
        self.emit("agent", ago=0, role="builder", model="a", seconds=10, ok=True, cost_usd=0.5)
        self.emit("agent", ago=5, role="builder", model="b", seconds=10, ok=False)
        self.emit("agent", ago=100, role="builder", model="b", seconds=10, ok=True)
        rows = self.rows()
        self.assertEqual((rows["spawned"], rows["failed"], rows["peak at once"]), ("3", "33% (1 of 3)", "2"))
        self.assertEqual(rows["cost"], "$0.50, reported by 1 of 3 runs")


if __name__ == "__main__":
    unittest.main()
