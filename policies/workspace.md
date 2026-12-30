# Workspace and continuation

Resolve explicit repository paths and read each target's own guidance. Inspect
the package root (instructions and checkpoints), target root (product files) and
command working directory separately. Set commands' working directory explicitly;
never create a product inside the package merely because it is the launch folder.
Directory access does not imply target instruction discovery. Missing access
requires the host's native directory/workspace controls, never a permission bypass.
Inspect Git root, branch/HEAD, staged diff, unstaged diff and untracked files before editing.
For a new repository with no HEAD or a non-Git folder, record that fact and use a
file inventory; do not interpret a failed Git command as a clean workspace.
An ambiguous target blocks mutations, not independent research.

## Task start

Before changing a repository, read its `## Agent playbook` section in `AGENTS.md` or
`CLAUDE.md` when present ([template](../templates/agent-playbook.md)): base branch,
gates, deliverable and commit style, worktrees, live pass, graph mode, pitfalls. A
dry run or an answer about a repository's task start reads it too (reading runs
nothing): never assume its base. It adds repository facts only; it never widens
permissions or overrides these policies.
Without one, discover the same facts from the repository and say which you inferred.

Start from the latest base unless the user specified another revision. An
unattended run uses read-only Git and neither fetches nor moves branches. Use
the explicit checkout and the repository-context controls in
[external workers](external-workers.md#run) for native Git commands. Verify the
requested worktree's root, Git directory and common directory; never accept an
unexpected repository or an already active Git operation for a branch move.
For an interactive task needing the latest base, fetch only the exact base ref:
`git -C <repo> fetch --no-tags origin refs/heads/<base>` (a full fetch can fail on
duplicate refs). Verify `git rev-parse --verify "FETCH_HEAD^{commit}"` and
`git rev-parse --verify "origin/<base>^{commit}"` both succeed and return the same
full commit ID. Retain the fetched ID as `<base-oid>` before any other fetch. A
new branch or worktree starts from this verified base commit.

Before deciding whether to rebase a continued branch, check whether it exists on
origin with `git -C <checkout> ls-remote --exit-code origin "refs/heads/<branch>"`.
Use an exact match; exit 2 means absent, any other error means unknown. Local
remote-tracking refs alone cannot show whether another checkout pushed the branch.
Before moving either kind of branch, require tracked files to be clean
(`git -C <checkout> -c core.fsmonitor=false status --porcelain --untracked-files=no --ignore-submodules=none`
prints nothing) and a complete tracked inventory (reject skip-worktree or
assume-unchanged entries in `git ls-files -v -z`). Inspect `git ls-files --stage -z`
for gitlinks (mode 160000): a clean superproject does not prove that a populated
submodule has no ignored or hidden local files. Refuse automatic branch movement
if a submodule is populated or its absence/identity cannot be verified.

If the exact remote branch exists, fetch only its own ref with
`git -C <checkout> fetch --no-tags origin refs/heads/<branch>`. Verify
`git rev-parse --verify "FETCH_HEAD^{commit}"` matches
`git rev-parse --verify "origin/<branch>^{commit}"` immediately after that fetch;
retain the full commit ID as `<own-head-oid>`. With a clean, verified inventory,
catch up only to its own pinned head:
`git -C <checkout> merge --ff-only --no-autostash <own-head-oid> --no-overwrite-ignore`.
This refuses ignored-file collisions and includes commits from PR Steward or
`/ship`. Immediately before moving, revalidate the checkout identity, branch, HEAD,
pinned ref and checked inventory; stop on drift. If the branch is behind its head
but tracked files are dirty, or if the merge refuses, stop and report. On a
failed probe, fetch or identity check, never move a branch using stale refs.

Rebase a continued branch with
`git -C <checkout> -c rebase.updateRefs=false rebase --no-autostash <base-oid>`
only if its origin ref is absent, its publication status is not uncertain and no
upstream is configured (a deleted remote branch may still have been published).
Require both `git -C <checkout> config --get "branch.<branch>.remote"` and
`git -C <checkout> config --get "branch.<branch>.merge"` to report no configured
value (exit 1 with no output; other errors are unknown). Its tracked inventory
must pass the checks above, and both revision counts must succeed and show no
known pushed commits (`git -C <checkout> rev-list --count HEAD --not --remotes`
equals `git -C <checkout> rev-list --count origin/<base>..HEAD`). Rebase also
requires `git -C <checkout> ls-files --others -z` to succeed with no output.
Do not exclude ignored files: a replayed intermediate commit can overwrite one
even if neither tip tracks it. Recheck the checkout identity, HEAD, branch, both
upstream settings, tracked and other-path inventory, that the base ref still
matches its pinned commit, and that the exact origin branch is still absent
immediately before rebasing. This is not an atomic remote lease; a peer can
publish concurrently. On a conflict, abort only the rebase this task started
(`git -C <checkout> rebase --abort`) and report it.
If a branch fails these checks, leave it and report how far behind it is
(`git -C <checkout> rev-list --count HEAD..origin/<base>`), only against the verified
base; otherwise that distance is unknown. Never stash or
force-push to catch up.
`@claude` and `@claude stop` pull request comments post as the user, so post them
only when the user asks. Never move the primary checkout for a task whose branch
lives in a worktree. A repository without a remote or base is reported, not
guessed. Follow [Graphify at task start](#graphify-at-task-start) after this step.

If `mcp__ccd_directory__request_directory` is among your tools (deferred ones
included), add each checkout you work in that is outside this chat's folders (the
target, its worktree, another repository the task changes) with it, so the app shows
its diffs and links its pull requests; this never makes it a later task's target.
Otherwise say nothing about it. Use absolute paths or `git -C`: a `cd` into an added
folder persists.

When the user wants a pull request and the host lists a `/ship` that only the user can
type, tell them at delivery that they can type it: it pushes, opens the pull request,
reviews it and works on feedback and failing checks, and never merges. Never invoke it
yourself. A typed `/ship` authorizes only that loop, and its commits and pull request
follow the playbook's commit style. Otherwise say nothing about it.

Existing edits belong to the user unless this task demonstrably created them.
Never reset, stash, revert or overwrite unrelated changes. When an edited area
overlaps the task, inspect it and preserve intent; ask only for a real conflict.
Before creating a file, check that its path is free, even when the request calls it
new: a tool or script never overwrites a file this task did not create. Extend that
file and keep what its callers use, or report the conflict.
Preserve existing encoding and line endings, including mixed endings. Inspect the
diff for whole-file normalization after a small edit; reapply only the owned edit
when the editing tool causes unrelated churn. Follow repository formatting rules.
Unless the repository says otherwise, work-item numbers go in commits and pull
requests, never in code comments, docs or new test names.
Do not change a repository-wide architecture document for ticket notes. Change
that document only when the user task actually includes architecture work.

Use native worktree facilities for risky isolated changes or separate jobs.
Verify the starting commit: worktrees do not automatically include uncommitted
changes and provider defaults can start from a different branch. Supply a scoped
patch or explicit starting state only when required and preserve the original.
For a new worktree, verify the intended base from current repository evidence;
never assume `main` or `master`, or treat a surviving old remote ref as the default.
Do not copy credentials into a worktree. Within a job a second writer in the same
working tree must wait; parallel writers need their own worktrees on disjoint files
([delegation](delegation.md)); no custom lock service. Recheck drift before applying results.
Retain dirty or active worktrees; never force-remove them on task completion.
A session started by another session (a side session) saves only its assigned work
before its final message where removing its worktree cannot take it: an authorized
commit on its own branch when its brief asks for one, otherwise a binary patch at
a fresh, unused `<Tinker root>/.tinker/patches/<slug>.patch`, named in its report.
Revalidate the recorded checkout identity and exact starting state; inspect the
complete current inventory and actual changes, not just assigned path names.
Use the [external workers](external-workers.md#run) repository-context controls
and its [identity, inventory and diff-review safeguards](external-workers.md#before-accepting).
Only in a dedicated checkout with a verified clean starting index and non-ignored
working tree, unchanged starting HEAD, and every current change verified as
task-owned within its assignment, may it use `git -C <checkout> add -A`. Recheck
the complete staged diff before committing or exporting it against that starting
commit. Verify any already authorized own-branch commit's exact assigned delta.

With dirty or uncommitted carried-in starting state, or unowned current changes,
preserve the actual index and inherited edits: no blanket staging or net HEAD
patch that includes them, even on an assigned path with mixed ownership. Export
only an independently verifiable, separable assigned delta from the recorded
starting state without changing inherited state to construct it. On unexpected
identity or HEAD drift, or if starting state, ownership or separation cannot be
verified, retain the worktree and report its exact location and the blocked
handoff instead. It never pushes.

For explicitly requested multi-repository changes, identify every target and its
allowed mutation scope. Work and verify per repository; record dependency order
and report partial completion if one fails. No cross-repository atomicity promise.

Prefer native session resume within a host. For substantial or delegated work, or
when the user requests a handoff, create
`.tinker/tasks/<UUID>.md` under the Tinker checkout, with an optional ticket
label in its contents. Use the [checkpoint template](../templates/job.md).
Create the UUID once, reuse it for that task, and never
select a task merely because it is newest. Record objective, exact repo/worktree
paths, revisions, original dirty changes, owned changes, real checks/results,
acceptance criteria, actual worker contributions, current host/session and writer,
authorization scope and remaining work. Update at meaningful handoffs and before
stopping, when the Lead holds writing ownership. No secrets or private
reasoning. Do not create task reports in target product repositories. Installed
hooks and `status` read only the front matter (task id, status, repository,
worktree, host session) and never edit a checkpoint; presence is not a release.

Before resuming, treat the handoff as a starting point: compare actual paths,
revisions and relevant file state with it first and recheck what it says to verify;
stale checks/approvals scoped to a different action are not transferable. Clarify
ambiguous task identity. A cross-host handoff transfers facts, not provider session
IDs or a promise of conversation migration. Stop or pause the old session and its
helpers, mark the checkpoint released, then let the new host claim it after state
revalidation. If ownership is active or uncertain, do not start another writer;
ask the user to stop the previous session. Checkpoints are not automatic locks.
Multiple jobs use separate handoffs. Ordinary questions require no checkpoint.
Cleanup: delete only owned artifacts, after checking they are inactive, inside the
authorized root and no longer needed. Never follow links during deletion.
- When a task ends, delete the build output and tool copies it put under
  `.tinker/evidence/<task>/` (`bin`, `obj`, `node_modules`, installed tools): the
  commit rebuilds them, and logs, test results, screenshots and reports stay. Stop
  and remove the containers and volumes the task started, unless its checkpoint
  keeps one and says who needs it and until when. The report names what went and
  what stayed; without a shell, it gives the commands.
- A Lead that started side sessions runs `python scripts/cleanup.py` once none of
  them is working, and its report names what that removed. The script deletes only
  idle leftovers: Tinker temp folders after 3 days and Claude scratchpads after 7.
  The graph-cache scan only reports Graphify rollback backups (age cannot prove
  their swap completed). Docker space and evidence build output are also report-only.
Sessions are never cleaned up: archive, end or delete a session (this one, a side
session or any other) only when the user names it in that request; finished and idle
sessions stay open.

## Graphify at task start

Read the graph mode from the trusted playbook. `Graph: auto` keeps the baseline
refresh after fetch per [Graphify](../.agents/skills/tinker-graphify/SKILL.md).
`Graph: off` suppresses proactive graph work and suggestions; an explicit user
request still routes to the skill. With `Graph: on-demand` or no graph setting,
suggest a local code graph only when it could pay for itself across future
work. No mode or suggestion widens native permissions.

For a standard or broad implementation or investigation with a concrete need
to navigate across components repeatedly, assess once after the exact checkout
and baseline are known. Do not assess for a narrow edit, a one-off lookup, an
unattended run, a declined suggestion in this task, an unknown/dirty checkout
or unknown baseline. Continue from source if the shell or probe is unavailable.
Use the normal task-start evidence for cleanliness; do not clean, commit, fetch,
or move a checkout merely to assess or enable a graph.

```text
python scripts/graphify_project.py <absolute-primary-path> --action recommend --baseline-branch <branch> --clean-checkouts --task-size <standard|broad>
```

Include `--worktree-path <absolute-worktree-path>` for a registered linked
worktree. Pass `--clean-checkouts` only if you already observed that the primary
and the selected checkout are clean. The probe does not run Git status again.
It reads bounded committed tree metadata (not file contents), counts ordinary
source files and source areas, and checks whether a local cache already matches
the selected committed HEAD without invoking Graphify. The size heuristic is
200 source files, or 60 across at least 3 areas with 5 files each; a bounded
partial inventory can prove eligibility but its counts are only lower bounds.
Common test, generated and vendor paths and Git links do not count. This is a conservative signal, not a complexity measurement.

Only on `recommend: true`, make one optional suggestion per repository and
task: name the real navigation need, offer to create or refresh a local code-only
graph, and keep working from source without waiting. Do not promise speed or token
savings, repeat the offer after a decline, or treat a suggestion as permission to
build, install, upload, publish, schedule, or change the playbook. Note the offer
or decline in the task's existing checkpoint, if any, so it survives a handoff.
On approval, use the graph skill's normal clean-HEAD checks; the recommendation
does not validate the installed CLI or authorize queries.

## Slices

A change that spans two or more areas the playbook gates separately (such as an
importer, an API and a web page), or is estimated at 8 points or more, is split into
slices before its first code change, whatever the Triage line says. Smaller changes
skip this.

- Order the slices by dependency, the shared contract first. Each one is finished and
  verified on its own by a named playbook gate or focused tests.
- Write them into the task's checkpoint, under `## Slices` in the
  [template](../templates/job.md): `Slice 1`, `Slice 2`, ..., each with its scope,
  files, gate and status, then the decisions and interfaces they share.
- Run them one at a time: implement a slice, run its gate, record the result and
  status in the checkpoint, then start the next. Never start a slice on a red gate.
- After a green slice, when the conversation has grown large, offer to continue in a
  fresh session, which resumes from the checkpoint. Unattended, keep going.
- Run slices in parallel only when they touch disjoint files and share no contract,
  each in its own worktree the user agreed to. Never put two writers on a shared seam
  (a contract, schema, migration or shared component).
- Slices are steps of one task, not work items: create none unless asked.
