#!/bin/sh
# Agents that the factory started must not be told to start a factory.
[ -n "$FACTORY_AGENT" ] && exit 0
cat <<'T'
The operator installed the software-factory plugin. They give the idea, and the factory does the rest.

- When they ask you to build, add, change, or fix software, use the software-factory:build skill before your first edit. Do not write the product code yourself. They do not need to name the factory.
- This replaces other build workflows, such as pstack's poteto-mode, for that work. Their own instructions come first.
- Skip it for questions, research, writing, throwaway scripts, and one-line edits in a repo that has no factory.toml. Skip it when they say to.
T
