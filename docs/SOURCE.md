# What she showed, and what this does

Sources, all read on 2026-12-29:

- [The post](https://x.com/poteto/status/2137749795133354178) and its ten slides.
- [The post it quotes](https://x.com/poteto/status/2137630422595231887), on the three skills.
- [Her interview with Matt Palmer](https://www.youtube.com/watch?v=7_kbBlaCQ9k), read through a [third-party transcript](https://www.usetranscribe.io/yt/7_kbBlaCQ9k/software-factories-future) that has transcription errors.

She has not published her code and says more details will follow. Where the slides give only a phrase, the mechanism here is a guess.

| Slide | She showed | Here |
|---|---|---|
| Projects | Coordinator, Feature Engine and Performance Engine, with four other people working in them | Three roles in `.agents/projects`, on one machine. Not multiplayer |
| Projects | Merge queue is the sole writer, no PRs, batches of 3 or fewer, core changes alone, no merge commits | `queue.py` and a git hook |
| Velocity, Substance, Agents | 4,654 commits in 7 days, 1 revert, 227 defects stopped before `main`, 67,223 agents | `factory stats` counts the same kinds of things. Her numbers are not a claim about this |
| Blinded | 2 builders and 2 reviewers on 4 independent models | Same shape. The default models are four from one vendor |
| Blinded | Exact-SHA gate on Linux, macOS and Windows, fail-closed O(log N) bisect | Bisect and exact SHA run here. macOS and Windows need GitHub Actions, and that path has only been tested with a stand-in for GitHub |
| Skills | Edit, blinded A/B eval, ship or drop, scheduled audits | `factory skill eval`, `factory audit` |
| Skills Stack | Short judgment files in `.agents/skills`; code, types and tests hold the mechanics | Seven skills with a size limit that a check enforces |
| Shift Left | Formal proofs, fault injection, deterministic simulation, ABBA benchmarks, 3-OS gate | See [SHIFT-LEFT.md](SHIFT-LEFT.md). The proof here checks every input to the landing decision for up to 8 entries. It is not a theorem prover |
| Your Setup | Block only on live repros, 1 to 2 rounds, delete rules with zero lift | `blinded.py`, `skilleval.py` |

From the interview:

| She said | Here |
|---|---|
| A factory is a trigger on a loop. Fix the loop before you automate it | `factory intake` files work at any time. It lands unattended only while `factory trust` passes |
| Prose and human review are the most expensive layers. Move checks into code | Checks run fastest first. Skills have a size limit |
| Rerun evals when a new model comes out | An eval receipt names its models, and `factory audit` reports stale ones |
| Do not build a factory before you have a product | Said first in the README |

`factory idea` is not hers. She stays "quite in the loop" with her coordinator. This goes further than she says she does, so read a sample of what lands.
