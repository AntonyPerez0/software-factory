# Shift left
Five kinds of bug that reviews miss, and the gate that catches each one before `main` moves. Mutation, sim and bench run on a `local` platform only. `factory gate REV` shows the verdicts.

## Edge-case math and state bugs: proofs
Any prover fits as a `[[check]]` whose `work` regex counts what was proved. Set `min_work` to today's count, so that deleting a goal is RED too.
```toml
[[check]]  # Lean. Audit.lean has one `#print axioms NAME` per theorem. A `sorry` still exits 0, so it is counted as a skip.
name = "lean"
run = '''lake build && lake env lean Audit.lean > audit.txt && echo "proved $(grep -c "^'" audit.txt), sorry $(grep -c sorryAx audit.txt)"'''
work = 'proved (\d+)'    # proved 12, sorry 0
skips = 'sorry (\d+)'
[[check]]  # Kani. Proves each harness up to its unwind bound.
name = "kani"
run = "cargo kani"
work = 'Complete - (\d+) successfully verified harnesses'    # Complete - 4 successfully verified harnesses, 0 failures, 4 total.
[[check]]  # TLC. Counts states, not goals: every reachable state of the model you wrote down.
name = "tlc"
run = "java -cp tla2tools.jar tlc2.TLC -config Queue.cfg Queue.tla"
work = '(\d+) distinct states found, 0 states left on queue'    # 721 states generated, 112 distinct states found, 0 states left on queue.
```
The TLC check was run by hand: GREEN on a sound model, RED on a broken one. The Lean and Kani checks are untested here. This repo uses no theorem prover on itself. Its own proof is by exhaustion: `tests/test_plan.py` tries every possible input of `plan()` for up to 8 entries. See it fail: change a comparison in `plan()`.

## Weak tests: planted bugs
```toml
[mutation]
test = "python3 -m pytest -q tests/unit"    # fast; it runs once per planted bug
files = ["src/**"]
```
Small bugs go into the lines you changed, at most 20, one at a time. A bug that no test notices is RED, with its line, before and after. The edits are textual. Python mutants that do not parse are dropped; in other languages a mutant that does not compile counts as killed. A mutant that changes no behaviour is waived with a commit trailer: `Mutant-Equivalent: src/a.py:12 why`. Line numbers are those of the gated commit, so a waiver can miss if an entry ahead of yours moves the line. See it fail: delete an assertion about a line you changed.

## Flaky races: deterministic simulation
```toml
[sim]
run = "python3 tests/sim.py {seed}"    # prints its event trace
```
Each of 20 seeds runs twice. A failing seed, a silent run, or one byte of difference is RED. `factory sim --seed N` replays one. The simulation must own the clock, the scheduler and the random numbers. See it fail: print the wall-clock time in the trace.

## Silent speed and memory regressions: ABBA benches
```toml
[[bench]]
name = "parse"
run = "python3 bench/parse.py"    # prints its result, so it cannot skip the work unseen
metric = "instructions"    # hardware counters through Linux perf; or cpu, wall, rss
```
Base and head run A B B A, 10 samples a side, in two clean checkouts. RED needs the ratio of medians past 1.05 and p < 0.05. What cannot be measured is ERROR, never a pass and never another metric: no perf counters (common in VMs), a nonzero exit, no output, or memory below the floor of about 11 MB. `rss` is the largest single process. Windows has `wall` only. `cpu` and `wall` are noisy: on a shared 4-core VM, 5 rounds caught a 10% slowdown in about two of three tries and 25% in 19 of 20. Use `instructions`, or more `rounds`, where that matters. Benches come from main's config and also run at base. Land the bench script first, then the `[[bench]]` lines, or base fails and the gate says ERROR. See it fail: add 25% more work, commit, and run `factory bench parse`.

## Broken main and silent skips: fail-closed merge gate
```toml
[[check]]
name = "unit"
run = "python3 -m pytest -q"
work = '(\d+) passed'
min_work = 100
skips = '(\d+) skipped'
[[platform]]    # one each for Linux, macOS and Windows, and `remote = "origin"` at the top
name = "macos"
runner = "github"
job = "gate (macos-latest)"
```
Every platform must be green for that exact SHA. A missing, cancelled or skipped job is not green, and neither is a check that ran too little or skipped too much. See it fail: skip one test.
