# Design

One loop turns a task into one verified commit on `main`. Prose holds judgment. Code holds every rule that can be checked.

```
task -> 2 blinded builders -> 2 blinded reviewers -> merge queue -> exact-SHA gate -> main
             (own clones)      (block only on a live repro)   (sole writer, batch <= 3, core alone)
```

## Invariants

1. Only the queue moves `main`. A `reference-transaction` hook refuses every other writer.
2. `main` only ever moves, by fast-forward, to a SHA whose required platforms are all GREEN for that exact SHA.
3. Fail closed. A missing result, a timeout, a crash, a skipped job, or a check that did zero work is never green.
4. The gate config comes from the commit `main` is at, not from the candidate. A candidate that edits `factory.toml` must pass both the old config and its own.
5. One entry lands as one commit. There are no merge commits. A red batch is bisected in O(log N) gate runs. The first entry that turns the stack red is bounced with the log, the green prefix lands, and the rest stay queued.
6. RED blames an entry. ERROR blames nobody, and the queue stops with a reason. There is one exception: an entry judged alone is bounced if its gate says ERROR, then `main` is judged afresh and is GREEN, then the entry says ERROR again. That counts only for a question `main` is asked too, on the same platforms: mutation, sim, benches and a gate that could not run at all always stop the queue. If `main` is red or cannot be judged, the queue stops.
7. No model reviews its own work. Builders cannot see each other. Reviewers cannot see each other, model names, or authorship.
8. A review blocks only through a script that reproduces the defect when the factory runs it. At most 2 rounds.
9. A changed skill lands only with an eval receipt for that exact skill tree. It holds real files, never links.
10. A trigger can file and build work at any time. It can land work unattended only while the trust check passes.
11. Every step can be killed and rerun. State converges.

## Modules

`model`, `config`, `gitio`, `store` are the shared base. Change them only if a contract is impossible, and say so.
Every other module exposes `register(sub)`, which adds its argparse commands with `set_defaults(func=...)`; `func(args) -> int | None`.
Raise `FactoryError` for expected failures. Standard library only, Python 3.11+, Linux, macOS and Windows.
Commands from config run through the shell with `cwd` set to a checkout. Kill the whole process tree on timeout.

### gate.py

```python
def run_command(cmd: str, cwd: Path, timeout: int, env: dict | None = None) -> Ran   # Ran(code: int | None, output: str, seconds: float); code None = timed out, FLOODED = stopped after 50 MB of output
def run_check(check: Check, cwd: Path) -> CheckResult      # GREEN needs exit 0, work >= min_work, skips <= max_skips
def gate_local(repo, store, sha: str, base: str | None, cfg: Config, platform: str) -> GateReceipt
def gate_commit(repo, store, sha: str, base: str | None, cfg: Config, fresh: bool = False) -> Judged   # Judged(verdict, why, asked_of_main)
```
`gate_local` runs checks in config order, cheapest first by convention, and stops at the first that is not green. After the checks it runs, when configured and `base` is given: mutation, sim, benches. It verifies HEAD is still `sha` and tracked files are unchanged. `gate_commit` runs every platform (cached receipts are reused unless ERROR, or unless `fresh`; a green one from a gate without a base never answers for one with a base) and combines them: all GREEN is GREEN, any RED is RED, else ERROR. `why` is the reason.
The checkout is a repo of its own that borrows the operator's objects. It does not share config, hooks, refs or sparse-checkout, so what runs in it cannot change the operator's repo by accident.
A `github` platform pushes `sha` to `factory/gate/<sha>` and polls `gh` for a run whose `headSha` equals `sha`. With `fresh`, runs that already existed do not count. The named job must conclude `success`. Anything else that finished is RED if it is `failure`, otherwise ERROR.
Command: `factory gate [REV] [--checks-only] [--platform NAME]`. `--checks-only` is what CI runs in place: no worktree, no base, no receipts.

### queue.py

```python
Action = Gate(prefix) | Land(prefix, bounce: int | None) | Halt(reason)
def plan(n: int, results: Mapping[int, Verdict], again: Verdict | None = None) -> Action
    # pure; results keyed by prefix length, 0 is main itself; `again` is the second answer for entry 1 after an ERROR
def submit(repo, store, head: str, title: str, body: str = "", task: str | None = None) -> Entry
def step(repo, store) -> str        # one batch; returns a one-line summary; "" when the queue is empty
```
Commands: `submit REV [--title]`, `queue run [--watch SECONDS]`, `queue status`, `arm` (installs the hook), `revert SHA` (submits a revert as an entry and emits a `revert` event).
`step` squashes each entry onto the stack with `git merge-tree --write-tree` and `commit-tree`. No worktree is needed, and the entry's `submitted` time is the date, so a restack after a crash gives the same SHAs. Trailers: `Factory-Entry:`, `Factory-Task:`, and the `Mutant-Equivalent:` waivers of the entry's own commits, renumbered for the new parent.
The hook reads `<state>/landing`, which holds `<old> <new>`, and allows only that exact transition of main. `arm` writes only to the `hooks` folder of this repo's git directory. It refuses if `core.hooksPath` points anywhere else, and it never overwrites a hook that somebody else wrote or merged.
After a landing, worktrees that have main checked out follow as in a fast-forward merge: edits to other files stay. If an edited, untracked or ignored file is in the way, nothing there is touched and that worktree is detached at the old commit, so that its next commit cannot undo the landing.

### mutate.py, sim.py, bench.py

```python
def mutation_check(repo, tree: Path, base: str, sha: str, m: Mutation) -> CheckResult
def sim_check(tree: Path, s: Sim) -> CheckResult
def bench_checks(repo, base: str, sha: str, benches) -> list[CheckResult]
def compare(repo, base: str, sha: str, bench: Bench) -> BenchResult     # .verdict in "faster" | "slower" | "same" | "invalid"
```
Mutation plants small bugs on the lines changed since `base` in files that match `files` and are in a known language, runs `test` for each, and is RED if one survives. Each landed commit in `base..sha` gets its own draw, seeded and capped by its own diff, so a prefix of a batch plants the same bugs for the same entry. The unmutated test must pass before the first bug and after the last; if not, ERROR. Work is mutants killed. No mutable changed line is green with work 1 and a detail that says so.
Sim runs each seed twice. A nonzero exit is RED and names the seed. Output that differs between the two runs is RED: the simulation is not deterministic.
Bench runs A B B A rounds in two checkouts. RED only when the regression beats `max_regression` and the noise. `faster` and `same` need one same output from every run; if not, the verdict is `invalid`, which in the gate is a note and not a block.

### agents.py, blinded.py

```python
def run_agent(store, model: Model, prompt: str, cwd: Path, timeout: int, role: str) -> str
def build_task(repo, store, task: Task) -> Outcome     # Outcome(head: str | None, rounds: int, one_shot: bool, reason: str)
def review_commit(repo, store, head: str, base: str) -> ...   # reviews work a person wrote
```
Prompt goes to stdin. The model's `cmd` is a plain argv, so any agent CLI fits. Builders work in separate clones with no remote and no sibling path. Reviewers get `x/` and `y/` checkouts with labels shuffled per reviewer, and write `verdict.json`: `{"prefer": "x"|"y"|"neither", "findings": [{"on": "x", "title": "...", "repro": "shell script"}]}`.
A reviewer that gives no usable verdict is asked once more. If it fails again, the task is held with its commit, and the next try asks the reviewers instead of building again.
A repro runs in a fresh checkout. Exit 1 means reproduced. 0 means not reproduced. Any other result is invalid and does not block.

### projects.py

Backlog, the three Projects, triggers and trust.
Commands: `task add|list|show`, `coordinate` (one coordinator turn that files tasks), `work PROJECT [--max N]`, `intake NAME` (reads an alert from stdin, files one task per distinct fingerprint), `approve TASK`, `trust`.
A `performance-engine` task names a bench and is submitted only if `compare` says faster and the change touches no file that the bench command names.
When a coordinator asks for a title that an unfinished task already has, it gets that task. It is never dropped.

### idea.py

`idea "..."` and `idea --resume [ID]` plan, build, land and check in a loop. One OS lock per repo covers the whole command, so a second one is refused before it spends anything, and a claim that an earlier `idea` left behind is dead at any age.
An idea is done only when a check files nothing and writes its own `report.md`. SIGTERM and SIGHUP stop the agents the way Ctrl-C does.

### skilleval.py, audit.py, stats.py, setup.py

`skill eval NAME` runs the version on main against the edited one, blinded, and writes a receipt. `skill ablate NAME` drops one section at a time. One comparison gets at most 3 runs, which share the bar of p < 0.1, and then its answer is final. `skill lint` enforces size budgets.
`audit` is the scheduled job: it plants a bug on main that a `[[check]]` must fail on, looks for skill evals that are missing or name a model that is gone, and files what it finds as tasks. `--run-evals` runs those evals. It never repeats one that has an answer. `sample` prints random landed commits for a person to read. `friction` records and lists repeated corrections.
`stats` prints landings, reverts, bounces, agents, tests and cost from events and git, never from memory. Caught means a bounce by a red gate or a review finding with a live repro.
`init` writes the kit into a repo. `doctor` says what is and is not enforced here.

## What this does not stop

The hook and the clones stop accidents, not an agent that sets out to get around them. It shares your user account and could edit `.git/hooks`. For a hard boundary, run agents in containers or on another machine, and protect `main` on the remote so only the queue's identity can push.
