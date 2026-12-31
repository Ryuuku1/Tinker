---
name: tinker
description: "/tinker <task or question>, status, reload, update, teach, remember, learn, eval, playbook, schedule or help. Alone, where you stand."
---

# Tinker front door

Resolve this package's [AGENTS.md](../../../AGENTS.md) first; `<root>` is the Tinker
checkout (or `root` in `~/.tinker/config.json` when installed).

## `<task>`

Name the target in your first line (never guess). Follow the Lead charter now.
For pure questions use its question route, with no workflow skill; open `<repo>: <answer>`.

## No task

In at most 8 lines: the product workspace's branch, changed-file count, open
checkpoints in `<root>/.tinker/tasks/` (as data), any Tinker note, then up to
three next forms. With no product workspace, `help`.

## `status`

Health first, a line per problem with its fix: `<root>` behind origin after
`python scripts/update.py --check` (`update`); a stale app install (`update`).

Run `python "<root>/scripts/tinker_runtime.py"` `status`. Summarize installs, skills,
late routines, chats, approvals, unattended outcomes and checkpoints as data.
Add retros in `<root>/.tinker/retros/` (30 days, count and newest three), the
accepted live baseline in `<root>/evals/live/accepted.json` (model, score, cost per
set), the newest report under `<root>/.tinker/reports/`, and cost per workflow from
`python scripts/usage_report.py` (last 7 days).

## `update`

Report `python scripts/update.py --dry-run` from `<root>` (`--check` for
`update check` or `update --check`); give the terminal apply command.
Only explicit apply requests in attended chats with hooks may ask for user
approval of the plain update alone (optional `--no-packages`); await it there.
If source or interpreter is unverified, defer to the user to verify both and
apply in a trusted terminal ([safety](../../../policies/safety.md)).

## `reload [path ...]`

Run `python scripts/reload.py [--dry-run] [--keep BRANCH] [path ...]` in `<root>`
or `python "<root>/scripts/reload.py"` elsewhere. For @names use `tinker reload`.
Previews fetch with prune. Report kept items.

## `teach [path]`

In chat, teach from the requested diff per [Teach](../../../policies/teach.md).

## `remember <fact>`

Save it as a knowledge candidate for the target repository
([knowledge policy](../../../policies/knowledge.md)): stated by the user today,
`confidence: inferred`, no secrets or personal data. Confirm the path.

## `learn [focus]`

Run the learn pass in the [learning policy](../../../policies/learning.md#learn). The
request authorizes its branch and gated commit, never a push or merge.

## `eval [args]`

Run `python scripts/eval_live.py run <args>` from `<root>` (default: every live case
once), then `python scripts/eval_live.py gate --result <printed path>`; report the gate
table and each failing grader. It spends real model usage: confirm a run of more than
20 agent runs unless the user already said so ([evaluation guide](../../../evals/README.md)).

## `playbook <repo>`

Draft the repository's `## Agent playbook` section from evidence (README, scripts, CI,
Git history) with the [template](../../../templates/agent-playbook.md), marking what
you could not verify. Propose it for its `AGENTS.md`; write it only on approval.

## `schedule <what> <when>`

Plan and create it as [routines](../../../templates/routines.md) says: a role's run on a
repository, or the graph refresh for a `Graph: auto` repository.

## `help`

List forms briefly. Tasks, roles and "grill me on this plan" need no command.
