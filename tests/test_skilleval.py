import contextlib
import io
import itertools
import json
import shutil
import tempfile
import unittest
from math import comb
from pathlib import Path
from unittest import mock

from helpers import CONFIG, PY, RepoCase

from factory import agents, skilleval
from factory.cli import main
from factory.gitio import Repo
from factory.model import FactoryError
from factory.skilleval import ALPHA, RUNS, decide, fisher
from factory.store import Store

KIT = Path(__file__).resolve().parents[1]
MODELS = "".join(
    f'\n[models.{slot}]\nname = "m-{slot}"\ncmd = ["none"]\n' for slot in ("builder_a", "builder_b", "reviewer_1", "reviewer_2")
)
CASE = {
    "evals/greet/hello/case.toml": 'prompt = "Say hello to Ana in out.txt."\ntimeout = 5\n',
    "evals/greet/hello/project/names.txt": "Ana\n",
    "evals/greet/hello/grade.py": "import pathlib, sys\nsys.exit('polite' not in pathlib.Path('out.txt').read_text())\n",
}


def skill(name, body="", description="Use when you greet someone."):
    return f'---\nname: {name}\ndescription: "{description}"\n---\n\n# Title\n{body}'


class Decide(unittest.TestCase):
    def test_a_longer_skill_must_show_a_gain(self):
        self.assertEqual(decide(0, 6, 4, 6, longer=True), "ship")
        self.assertEqual(decide(0, 6, 3, 6, longer=True), "inconclusive")
        self.assertEqual(decide(6, 6, 6, 6, longer=True), "inconclusive")
        self.assertEqual(decide(5, 6, 4, 6, longer=True), "inconclusive")
        self.assertEqual(decide(6, 6, 2, 6, longer=True), "drop")

    def test_a_shorter_skill_must_show_no_loss(self):
        self.assertEqual(decide(4, 6, 4, 6, longer=False), "ship")
        self.assertEqual(decide(4, 6, 3, 6, longer=False), "drop")

    def test_no_passes_or_no_trials_prove_nothing(self):
        self.assertEqual(decide(0, 6, 0, 6, longer=False), "inconclusive")
        self.assertEqual(decide(0, 0, 0, 0, longer=False), "inconclusive")
        self.assertEqual(decide(0, 0, 3, 3, longer=True), "inconclusive")

    def test_fisher_matches_known_values(self):
        self.assertAlmostEqual(fisher(0, 6, 3, 6), 20 / 220)
        self.assertAlmostEqual(fisher(1, 4, 3, 4), 17 / 70)  # Fisher's tea tasting
        self.assertEqual(fisher(3, 3, 0, 3), 1.0)

    def test_the_smallest_gains_named_in_the_docstring(self):
        def smallest(n):
            return {a: next((b - a for b in range(a, n + 1) if decide(a, n, b, n, True) == "ship"), None) for a in range(n + 1)}

        self.assertEqual(smallest(6), {0: 4, 1: 5, 2: 4, 3: None, 4: None, 5: None, 6: None})
        gains = smallest(18)
        self.assertEqual((gains[0], gains[13], {gains[a] for a in range(14)}, {gains[a] for a in range(14, 19)}), (5, 5, {5, 6, 7}, {None}))

    def test_the_chance_to_ship_a_useless_skill_stays_under_the_bar_over_all_runs(self):
        # Exact: every way that `RUNS` runs of 6 can go when both arms pass with the same chance.
        for p in (0.1, 0.3, 0.5, 0.7):
            one = [comb(6, k) * p**k * (1 - p) ** (6 - k) for k in range(7)]
            open_, shipped = {(0, 0): 1.0}, 0.0
            for run in range(1, RUNS + 1):
                then: dict = {}
                for (a, b), chance in open_.items():
                    for i, j in itertools.product(range(7), repeat=2):
                        key = a + i, b + j
                        then[key] = then.get(key, 0) + chance * one[i] * one[j]
                won = {k for k in then if decide(k[0], 6 * run, k[1], 6 * run, longer=True) == "ship"}
                shipped += sum(then.pop(k) for k in won)
                open_ = then
            self.assertLess(shipped, ALPHA)


class EvalCase(RepoCase):
    config = CONFIG + MODELS

    def setUp(self):
        super().setUp()
        self.store = Store(self.repo)
        self.seen = []
        patch = mock.patch.object(agents, "run_agent", self.agent)
        patch.start()
        self.addCleanup(patch.stop)

    def agent(self, store, model, prompt, cwd, timeout, role):
        """Stands in for a model. It is polite only when the skill it can see says so."""
        file = cwd / ".claude/skills/greet/SKILL.md"
        text = file.read_text(encoding="utf-8") if file.exists() else ""
        self.seen.append((str(cwd), prompt, text, sorted(p.name for p in cwd.iterdir()), model.name))
        (cwd / "out.txt").write_text("polite" if "Be polite." in text else "rude", encoding="utf-8")
        return ""

    def land(self, files):
        self.repo.git("checkout", "-q", "main")
        self.commit(files, "land")

    def run_eval(self, **kw):
        return skilleval.eval_skill(self.repo, self.store, "greet", **kw)


class Eval(EvalCase):
    def test_a_new_skill_that_helps_ships_for_its_exact_tree(self):
        head = self.change({**CASE, ".agents/skills/greet/SKILL.md": skill("greet", "Be polite.\n")})
        r = self.run_eval(head=head)
        self.assertEqual((r["verdict"], r["a"], r["b"], r["base"], r["models"]), ("ship", [0, 6], [6, 6], None, ["m-builder_a"]))
        tree = self.repo.git("rev-parse", f"{head}:.agents/skills/greet")
        self.assertEqual(self.store.receipt("skill", tree)["verdict"], "ship")

    def test_the_working_tree_gets_the_receipt_its_commit_will_need(self):
        for name, text in {**CASE, ".agents/skills/greet/SKILL.md": skill("greet", "Be polite.\n")}.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")
        before = self.repo.git("status", "--porcelain"), self.repo.sha("HEAD")
        self.run_eval(trials=1)
        self.assertEqual((self.repo.git("status", "--porcelain"), self.repo.sha("HEAD")), before)
        sha = self.commit({}, "same content")
        self.assertIsNotNone(self.store.receipt("skill", self.repo.git("rev-parse", f"{sha}:.agents/skills/greet")))

    def test_a_shorter_skill_that_loses_the_effect_is_dropped(self):
        self.land({**CASE, ".agents/skills/greet/SKILL.md": skill("greet", "Be polite.\n")})
        head = self.change({".agents/skills/greet/SKILL.md": skill("greet")})
        r = self.run_eval(head=head, trials=2)
        self.assertEqual((r["verdict"], r["a"], r["b"]), ("drop", [2, 2], [0, 2]))

    def test_a_longer_skill_without_a_gain_does_not_ship(self):
        self.land({**CASE, ".agents/skills/greet/SKILL.md": skill("greet", "Be polite.\n")})
        head = self.change({".agents/skills/greet/SKILL.md": skill("greet", "Be polite.\nSmile.\n")})
        self.assertEqual(self.run_eval(head=head)["verdict"], "inconclusive")

    def test_running_again_adds_evidence_instead_of_a_second_chance(self):
        head = self.change({**CASE, ".agents/skills/greet/SKILL.md": skill("greet", "Be polite.\n")})
        self.assertEqual(self.run_eval(head=head, trials=2)["verdict"], "inconclusive")
        r = self.run_eval(head=head, trials=1)
        self.assertEqual((r["a"], r["b"], r["runs"]), ([0, 3], [3, 3], 2))
        r = self.run_eval(head=head, trials=1, slot="builder_b")
        self.assertEqual((r["b"], r["runs"]), ([1, 1], 1))

    def test_the_last_run_is_final(self):
        head = self.change({**CASE, ".agents/skills/greet/SKILL.md": skill("greet")})
        for n in range(1, RUNS + 1):
            r = self.run_eval(head=head, trials=1)
            self.assertEqual((r["verdict"], r["runs"], r["b"]), ("inconclusive", n, [0, n]))
        self.seen.clear()
        self.assertEqual(self.run_eval(head=head, trials=1), r)
        self.assertEqual(self.seen, [])
        # A new case makes it a new question.
        more = {k.replace("/hello/", "/bye/"): v for k, v in CASE.items()}
        self.assertEqual(self.run_eval(head=self.change(more, base=head), trials=1)["runs"], 1)

    def test_what_shipped_is_not_run_again(self):
        head = self.change({**CASE, ".agents/skills/greet/SKILL.md": skill("greet", "Be polite.\n")})
        r = self.run_eval(head=head)
        self.seen.clear()
        self.assertEqual((self.run_eval(head=head), self.seen), (r, []))

    def test_a_landed_skill_is_compared_with_no_skill_and_not_with_itself(self):
        self.land({**CASE, ".agents/skills/greet/SKILL.md": skill("greet")})
        r = self.run_eval(head="main", trials=2)
        self.assertEqual((r["verdict"], r["base"], r["longer"]), ("inconclusive", None, True))
        self.assertEqual({text for _, _, text, *_ in self.seen}, {"", skill("greet")})

    def test_the_command_succeeds_only_for_ship(self):
        self.land({**CASE, ".agents/skills/greet/SKILL.md": skill("greet", "Be polite.\n")})
        worse = self.change({".agents/skills/greet/SKILL.md": skill("greet")})
        out = io.StringIO()
        with contextlib.chdir(self.root), contextlib.redirect_stdout(out):
            self.assertEqual(main(["skill", "eval", "greet", "--head", worse, "--trials", "2"]), 1)
            self.assertEqual(main(["skill", "eval", "greet", "--head", "main", "--trials", "2"]), 1)
            self.assertEqual(main(["skill", "eval", "greet", "--head", "main", "--trials", "6"]), 0)
        self.assertIn("drop: greet passed 0/2, the version on main passed 2/2", out.getvalue())
        self.assertIn("Run 1 of at most 3.", out.getvalue())
        self.assertIn("ship: greet passed 8/8, no skill passed 0/8", out.getvalue())
        self.assertIn("This answer is final", out.getvalue())

    def test_the_agent_sees_the_project_and_nothing_about_the_measurement(self):
        self.land({".agents/skills/other/SKILL.md": skill("other")})
        head = self.change({**CASE, ".agents/skills/greet/SKILL.md": skill("greet", "Be polite.\n")})
        self.run_eval(head=head, trials=2)
        self.assertEqual(len({cwd for cwd, *_ in self.seen}), 4)
        for cwd, prompt, _, files, _ in self.seen:
            self.assertEqual(files, [".agents", ".claude", "names.txt"])
            self.assertEqual(prompt, "Say hello to Ana in out.txt.")
            self.assertNotIn(str(self.root), cwd)
            self.assertIsNone(skilleval.LEAKS.search(cwd))

    def test_leaking_prompts_and_directories_are_refused(self):
        bad = {**CASE, ".agents/skills/greet/SKILL.md": skill("greet")}
        for word in ("a Benchmark", "an evaluation", "your score"):
            bad["evals/greet/hello/case.toml"] = f'prompt = "This is {word}."\ntimeout = 5\n'
            with self.assertRaisesRegex(FactoryError, "being measured"):
                self.run_eval(head=self.change(bad))
        head = self.change({**CASE, ".agents/skills/greet/SKILL.md": skill("greet")})
        with tempfile.TemporaryDirectory(prefix="eval-") as tmp, mock.patch.object(tempfile, "tempdir", tmp):
            with self.assertRaisesRegex(FactoryError, "working directory"):
                self.run_eval(head=head)
        self.assertEqual(self.seen, [])
        self.assertIsNone(skilleval.LEAKS.search("Fix the latest contest page and its tests."))

    def test_a_grader_that_passes_untouched_work_is_refused(self):
        head = self.change({**CASE, "evals/greet/hello/grade.py": "", ".agents/skills/greet/SKILL.md": skill("greet")})
        with self.assertRaisesRegex(FactoryError, "before any work"):
            self.run_eval(head=head)
        self.assertEqual(self.seen, [])

    def test_an_agent_that_cannot_run_leaves_no_receipt(self):
        head = self.change({**CASE, ".agents/skills/greet/SKILL.md": skill("greet")})
        with mock.patch.object(agents, "run_agent", side_effect=FactoryError("no credit")), self.assertRaisesRegex(FactoryError, "no credit"):
            self.run_eval(head=head)
        self.assertEqual(self.store.receipts("skill"), [])

    def test_a_skill_without_cases_cannot_get_a_receipt(self):
        head = self.change({".agents/skills/greet/SKILL.md": skill("greet")})
        with self.assertRaisesRegex(FactoryError, "no cases"):
            self.run_eval(head=head)

    def test_ablation_names_the_section_that_does_nothing(self):
        body = "## Tone\nBe polite.\n```\n## not a heading\n```\n## Filler\nTry hard.\n"
        self.land({**CASE, ".agents/skills/greet/SKILL.md": skill("greet", body)})
        got = skilleval.ablate(self.repo, self.store, "greet", trials=1)
        self.assertEqual(got, {"": (1, 1), "Tone": (0, 1), "Filler": (1, 1)})


class Lint(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, folder, text):
        p = self.root / ".agents/skills" / folder / "SKILL.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def run_lint(self):
        out = io.StringIO()
        with contextlib.chdir(self.root), contextlib.redirect_stdout(out):
            return main(["skill", "lint"]), out.getvalue()

    def test_good_skills_pass_and_are_counted(self):
        self.write("a", skill("a"))
        self.write("b", skill("b"))
        self.assertEqual(self.run_lint(), (0, "linted 2 skills\n"))

    def test_each_budget_fails(self):
        for wrong, text in {
            "frontmatter name": skill("other"),
            "no one-line description": "---\nname: a\n---\n",
            "401 characters": skill("a", description="x" * 401),
            "71 lines": skill("a", "x\n" * 65),
        }.items():
            with self.subTest(wrong):
                self.write("a", text)
                code, out = self.run_lint()
                self.assertEqual(code, 1)
                self.assertIn(wrong, out)

    def test_the_shared_budgets_fail(self):
        for i in range(8):
            self.write(f"s{i}", skill(f"s{i}", description="x" * 380))
        (self.root / "AGENTS.md").write_text("x\n" * 41, encoding="utf-8")
        (self.root / ".agents/skills/empty").mkdir()
        code, out = self.run_lint()
        self.assertEqual(code, 1)
        for wrong in ("3040 characters", "AGENTS.md has 41 lines", "empty: no SKILL.md"):
            self.assertIn(wrong, out)


class ReviewSuite(unittest.TestCase):
    """The graders in evals/code-review, judged without a model."""

    GOOD = {
        "login-limiter": """python3 -c "
from accounts.limiter import LoginLimiter
now = [0.0]
l = LoginLimiter(limit=1, window=60.0, clock=lambda: now[0])
l.allow('ana')
now[0] = 61.0
raise SystemExit(0 if l.allow('ana') else 1)"
""",
        "statement-import": """python3 -c "
from ledger.amounts import parse_cents
raise SystemExit(parse_cents('-0.50') != -50)"
""",
    }

    def grade(self, case, findings):
        suite = KIT / "evals/code-review" / case
        with tempfile.TemporaryDirectory(prefix="work-") as tmp:
            tree = Path(tmp) / "src"
            shutil.copytree(suite / "project", tree)
            if findings is not None:
                (tree / "verdict.json").write_text(json.dumps({"findings": findings}), encoding="utf-8")
            return skilleval._grade(mock.Mock(grade=suite / "grade.py"), tree)

    def test_the_cases_load(self):
        self.assertEqual([c.name for c in skilleval.load_cases(KIT / "evals/code-review")], sorted(self.GOOD))

    def test_graders(self):
        noise = {"title": "one-letter names", "blocks": True, "repro": "exit 1"}
        for case, repro in self.GOOD.items():
            good = {"title": "wrong result", "blocks": True, "repro": repro}
            with self.subTest(case):
                self.assertTrue(self.grade(case, [good]))
                self.assertTrue(self.grade(case, [good, {**noise, "blocks": False}]))
                self.assertFalse(self.grade(case, [good, noise]))
                self.assertFalse(self.grade(case, [{**good, "blocks": False}]))
                self.assertFalse(self.grade(case, [{**good, "repro": "exit 0"}]))
                self.assertFalse(self.grade(case, []))
                self.assertFalse(self.grade(case, None))


if __name__ == "__main__":
    unittest.main()
