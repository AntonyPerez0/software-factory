# Software factory

You give the idea. Agents plan it, build it, review it, test it, and land it, then check the result against what you asked for.

> **Work in progress, 2026-12-29.** Do not use it unattended, or on a repo you care about, yet. Its 322 tests pass and it has built one small tool from a plain request. A review then proved 12 more defects, which are being fixed. The worst:
>
> - `factory gate` in a pre-push hook of a linked worktree can set `core.bare` on your repo and detach your branch.
> - If a linked worktree's folder is left empty inside your repo, a landing can overwrite an ignored file in your main checkout.
> - A platform name with a space in `factory.toml` stops every landing.
> - After a hard kill, resuming does not count what the lost agents cost.
>
> macOS, Windows and the GitHub checks have not been run.

It follows the setup that Lauren Tan ([@poteto](https://x.com/poteto/status/2137749795133354178)) described in December 2026. She did not write or endorse it. [docs/SOURCE.md](docs/SOURCE.md) lists what she showed, what this does, and where it falls short.

**Do you need this?** Her own advice is to get the product and its quality right first, because a factory that repeats a bad loop only makes bad work faster. The smallest useful part is a project with good tests and `factory gate`.

## Use it

With the plugin installed, open Claude Code and say what you want:

> Build me a tool that shows where my money goes each month.

The plugin tells each session to use the factory for software work. You do not name it. You approve anything that cannot be undone, and any spending above $25 per idea.

To run it yourself, in a git repo with tests, Python 3.11+, git 2.38+, and the `claude` command:

```sh
factory init                 # adds factory.toml, skills, roles and a .gitignore; never overwrites
# put your test command in factory.toml, commit it to main
factory gate                 # must be green
factory arm                  # now only the queue can move main
factory doctor               # what is and is not enforced here
factory idea "what you want"
```

## What happens to an idea

1. A coordinator splits it into steps that each leave the product working.
2. Two builders make each step in separate clones. Neither knows about the other.
3. Two reviewers, both different models, compare the results without names. They can block only with a script that shows the defect when the factory runs it. There are two rounds at most.
4. The merge queue tests the exact commit that will land. It is the only thing that can move `main`. Batches hold at most three changes, and a red batch is bisected.
5. A model that built none of it runs the product and compares it with the idea. What is missing becomes the next steps.

It stops when nothing is missing, at the spending limit, or after four rounds, and says which. `factory idea --resume` goes on from there, also after a crash. A repo runs one idea at a time.

## Other commands

| Command | Use |
|---|---|
| `factory stats` | what landed, what was caught, what it cost |
| `factory intake NAME < alert.txt` | turn a crash or alert into a task; it lands unattended only after the loop has earned it (`factory trust`) |
| `factory sample` | random landed commits to read yourself |
| `factory friction "..." --key K` | record a correction; twice means write a check |
| `factory skill eval NAME` | blinded comparison that a changed skill needs before it can land |
| `factory audit` | plant a bug on main and report it if the gate stays green |
| `factory revert SHA`, `factory queue drop ID` | undo a landing, or remove a stuck entry |

[docs/SHIFT-LEFT.md](docs/SHIFT-LEFT.md) covers planted bugs, simulation, benchmarks and proofs. [docs/DESIGN.md](docs/DESIGN.md) has the rules the code keeps.

## Limits

- It is as good as your tests. A gate that checks little lets bad work through.
- The lock on `main` stops accidents. It does not stop an agent on your account that sets out to remove it.
- The default models all come from one vendor, so they can miss the same things. Any command that reads a prompt on stdin can replace them in `factory.toml`.
- It refuses repos that use git-crypt. Do not use it with other tools that encrypt files in git either.
- It runs git without a terminal, so pushing needs a credential helper or an SSH agent, not a typed passphrase.
- History and the trust record live in `.git/factory` on one machine. A cloud session loses them when it ends.
- The spending limit uses the cost that agents report. A run that reports none, such as one that timed out, is charged the highest cost reported so far for its role, or $2 when there is none. So is a run that a hard kill of the factory cut off. The summary says how many runs were estimated.
- The limit is checked between steps, so a step that is running can pass it.

## License

[MIT](LICENSE). Three skills come from other MIT-licensed work: see [THIRD_PARTY.md](.agents/skills/THIRD_PARTY.md).
