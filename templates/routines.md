# Scheduled runs

Create a schedule only when the user asks (the front door's `schedule <what> <when>`).
Each run is unattended, so consequential operations are denied and its prompt asks
for file tools (a command or fetch that needs an approval would stall it); it reports,
and the user decides in a later, attended chat. Pick times when the machine is
usually on: a laptop that sleeps at night misses night runs. A schedule keeps the
prompt it was created with; update it to adopt a change here.

## Plan and create one

1. Agree on the role (a charter in `roles/`), the absolute repository path, the task
   and a schedule `minute hour * * weekdays`, such as `0 7 * * 1-5`.
2. Run the plan line with `python "<root>/scripts/tinker_runtime.py"` in front, such as
   `schedule-plan --app <claude|codex|antigravity> --role <role> --repo <path> --cron "<cron>" --task "<task>"`.
   It only reads. If it refuses, report why and stop.
3. Check existing routines through the native scheduler before creating or
   updating (for Claude, use `list_scheduled_tasks` if available). Match the
   actual stored prompt's `Routine identity:` JSON line immediately after the
   unattended marker against the plan's `routine_identity`: format, task ID,
   app, role, installation namespace (`.tinker` for default, `.tinker-NAME`
   for a named installation), exact resolved repository path and task. Also verify
   the native target when the scheduler exposes one; identical repository/task
   or display names alone do not prove the installation. The identity describes
   the planned path and task, not a checkout revision or proof of native routing.
   The task is normalized to one line of at most 500 characters; review the
   generated prompt. Tasks that produce the same normalized text have the same
   identity. Changing only the cadence keeps the same plan ID.

   For an older Claude routine, the plan's `legacy_task_id` is a lookup hint only:
   the old scheme could collide across repositories and tasks. A legacy prompt
   lacks the identity record; do not assume it belonged to the default or the
   currently selected installation. Update a potentially matching legacy
   routine only when its exact app, role, installation, repository and task can
   be independently verified. Otherwise stop and give the user the plan; do not create
   a duplicate. Existing schedules keep their native IDs. If a matching routine
   already exists, report it or update its actual ID only as the user requested;
   never create a duplicate or rename, replace or delete a routine merely to
   adopt the new plan ID. If the new ID is occupied by a different routine,
   ownership is ambiguous or existing routines cannot be inspected, stop and give
   the user the plan. To schedule the same task twice at different times, clarify
   that intent and make a second plan with distinct `--task` text rather than
   reusing the existing ID.
4. Use this app's own scheduler, using the plan's fields verbatim:
   - Claude Code: for a new routine, `create_scheduled_task` with `taskId` = the
     plan's `task_id`, its `prompt` and `description`, and `cronExpression` = its
     `cron`. Update only the verified existing `taskId`. Pass
     `notifyOnCompletion` only as the user chose; when updating a task, omit it so an
     existing choice is kept. If the tool is not loaded, search for it first.
   - Codex: `automation_update` with kind `cron`, the plan's `description` as its name,
     its `prompt` and `rrule`, status `ACTIVE` and the plan's `repository` as its
     target. Use Codex's own existing automation ID for an update, not the plan ID.
   - Antigravity: manual. Give the user the plan's `cron` and `prompt` for Scheduled
     Tasks; its runs are unverified.
5. The plan's marked prompt makes the run unattended: pass it verbatim (Claude Code
   asks about an unmarked schedule, Codex only best-effort). Remove a schedule with the
   same scheduler.

## Daily graph refresh

Only for repositories whose `## Agent playbook` says `Graph: auto`: one plan per
repository keeps its baseline current, so the refresh at task start stays incremental.

- Schedule: `30 12 * * 1-5` (weekdays at 12:30), or the user's choice.
- Plan: `schedule-plan --app <claude|codex|antigravity> --role engineer --repo <repository> --cron "30 12 * * 1-5" --task "<task>"`
- Task: Refresh this repository's Graphify baseline on its playbook's base branch with
  scripts/graphify_project.py from the Tinker checkout, in the foreground (a background
  command in a scheduled run may never report back), only if the primary checkout is
  clean and on that branch; otherwise report why it was skipped. Fetch nothing; change
  no product files. If the gate denies the command, report the denial.
