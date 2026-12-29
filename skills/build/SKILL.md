---
name: build
description: "Take an idea to a finished, tested result through the software factory. Use ONLY when the operator says \"software factory\" or \"the factory\" in their request, or types /software-factory:build. Never use it for an ordinary request to build, add, change, or fix software."
---

# Build

The operator asked for the software factory by name. They give the idea. You run the factory and bring back something they can use. You do not write the product code. Agents that cannot see each other build and review it.

`factory` is not on your PATH. Wherever this skill, a message, or AGENTS.md says `factory`, run it by its path:

    sh "${CLAUDE_PLUGIN_ROOT}/scripts/factory" doctor

## 1. Settle the idea

Say back in two or three sentences what you will build, for whom, and what is left out. Choose sensible defaults and name them. Ask at most one round of questions, and only about something a wrong guess would waste: who uses it, or what it must never do. Do not ask about tools, frameworks, or design. If the request is clear, start.

## 2. Get the repo ready

Run `factory doctor`. If it finds a hook and config, go to step 3.

**Nothing exists yet.** Make a new folder with `git init -b main`. Write the thinnest skeleton that runs, with one test that checks real behavior. Choose a stack that needs little setup. Commit.

**The repo has code.** Its tests are the bar for everything that lands. If there are none, the first task is a test for what the product does today.

Then:

1. Run `factory init`. In `factory.toml`, replace the example check with the real commands, fastest first, and give each a `work` pattern that counts what ran. Turn on `[mutation]` for the source folders.
2. Run the checks once. `git status` must show no file that they wrote: add each to `.gitignore`, or it lands with the first change or turns its gate red.
3. Commit it all to main, with the `.gitignore`. Run `factory gate`. It must be green. Break the code once and see it go red, then undo that.
4. Run `factory arm`. After this, only the queue moves `main`. In a repo the operator already had, say so and get a yes first.

## 3. Run it

Write the idea out in full, with the choices from step 1, because the agents see only this text. Start it in the background, since it can take an hour or more:

    factory idea "..."

It plans, builds, reviews, tests, and lands each step, then checks the result against the idea. It stops after 60 agents. Raise that with `--max-agents` only when the operator agrees. If it pauses at a usage limit, say so and resume when the limit resets. Tell them in one line what is planned, and again when something lands or fails.

If it stops, read the reason. Fix what blocks it, such as a missing tool or a wrong check, then run `factory idea --resume`. It goes on with the last unfinished idea, or with the one whose id you add. A repo runs one idea at a time. Never weaken a check, edit `.git/factory`, or remove the hook to get something through. If it says that nothing was changed, no work landed, even when it ends as done: the report must show that the product already did this. If the same step fails twice for the same reason, tell the operator what you found and what you suggest.

## 4. Hand it over

Run the product yourself and use it the way they would. Do not pass on the factory's report as proof. If something is wrong, start another `factory idea` that says what.

Tell them what it does and how to open it, with a screenshot or real output. Then what you chose for them and what is missing. Keep commits, agents, and gates out of it unless they ask.

If the repo has a remote, push `main` when their instructions allow it. In a cloud session, work that is not pushed is lost, so offer a repo or send the files.

## Ask first

Deploying, spending money, deleting data, sending messages, and publishing are always theirs to approve. So is anything else that cannot be undone.
