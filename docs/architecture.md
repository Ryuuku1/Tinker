# Tinker architecture

This is the canonical project architecture. Task notes belong in isolated local
handoffs, never here; change this document only in a task whose scope includes
architecture. Earlier analyses and reversed decisions are kept in [history](history.md).

In short: Tinker makes the AI coding app you already run behave like a small
engineering team whose Lead owns the outcome. The Lead routes each request, sizes the
team, works from the target repository's own playbook, proves the result with that
repository's gates, and records what it learned; commits, pushes and remote changes
wait for the user. Everything below serves that: instructions every host can load, a
small runtime for what instructions cannot enforce, an installer that owns only what
it wrote, and evaluations that keep self-improvement honest.

## Decision

Tinker is a portable operating agreement for an AI engineering team, executed by
the host the user already runs: Codex, Claude Code or Antigravity. Instructions carry
the team; native host capabilities carry execution and permissions; a few small
standard-library scripts cover what instructions cannot; a live Claude Code runner
judges behavior. There is no daemon, model router, orchestration CLI, provider launcher,
database, scheduler service or simulated execution. The external-worker recipe for the
Codex and Antigravity CLIs is instructions the Lead follows with its own shell, not a
launcher.

| Part | What it is | Loaded or run |
| --- | --- | --- |
| `AGENTS.md` | The Lead: routing, delegation budget, boundaries | Every session (native import or rule) |
| `roles/` | Four specialist charters (Engineer, Reviewer, Researcher and the cheap search-only Explorer); front matter generates native descriptors | Only the selected charter |
| `.agents/skills/` | Seven skills: the `tinker` front door (also status, schedules and lesson reviews) and the shape, implement, investigate, review, artifacts and Graphify workflows | Only the selected workflow |
| `policies/` | Evidence, delegation, external workers (Claude Code, Codex and Antigravity can each delegate to either peer on request), safety, workspace (including task start), tools, knowledge, retro, learning (the gated learn pass), application verification (including browser live passes) | When the step needs them |
| `templates/` | Agent playbook section, checkpoint, worker brief, knowledge candidate, domain pack, verification recipe, routine prompts, user story, ADR | When producing that artifact |
| `profiles/` | Opt-in stack conventions, subordinate to the product repository | Only for matching work |
| `.claude/`, `.codex/`, `.agents/agents/` (`.gemini/agents/` is a hand-kept reviewer) | Generated native descriptors: discovery and requested tools; `.claude/settings.json` adds destructive-Git deny rules and the Playwright configuration | By each host |
| `scripts/tinker_runtime.py` | In-app runtime: lifecycle hooks (in Claude also the trim of long test, build and lint output), the test-log filter, `status`, `schedule-plan` | By host hooks, once installed |
| `scripts/install_apps.py` | Opt-in user-level installer and descriptor generator; `--instance <name>` installs beside another Tinker | By the user, in a terminal |
| `scripts/update.py` | Self-update: fast-forwards the default branch when the checkout is on it, clean and without commits of its own, then re-runs the installer for each stale installation made from this checkout; `--check` only fetches and records how far behind it is | By the user in a trusted terminal, or with explicit user approval of the standalone plain update in an attended chat with installed hooks; other mutating agent forms and unattended application denied. `--check` and `--dry-run` unchanged; `--check` daily by the installer's scheduled check |
| `scripts/graphify_project.py` | Graph recommendations and clean-commit graphs | Advisory on eligible cross-area tasks; refresh on graph request or `Graph: auto` |
| `scripts/filter_test_log.py` | Command line for the runtime's test-log filter: keeps failures and totals of a noisy log, states what it trimmed | By the Lead, on noisy output |
| `scripts/reload.py` | Fetches, removes worktrees and branches proven merged, fast-forwards the default branch | By the user, or `/tinker reload` (ungated in attended chats; denied without `--dry-run` in unattended runs) |
| `scripts/cleanup.py` | Deletes idle leftovers only: designated Tinker evaluation, graph and task scratch paths (3 days), Claude session scratchpads (7 days); top-level full-output `tinker-logs-*` directories are not selected by name and have no separate expiry; reports Graphify rollback backups, evidence build output and Docker space | By a Lead that started side sessions, when they are done, or by the user (ungated in attended chats; denied without `--dry-run` in unattended runs) |
| `scripts/usage_report.py` | Tokens and estimated cost per workflow from Claude Code and Codex session logs, plus prompt-cache and advisor lines by request time | By the user and `status` |
| `scripts/eval_live.py` | Live Claude Code eval runner and gate | By the user, or `/tinker eval` and `learn` |
| `scripts/eval_hosts.py` | The same live cases on Codex or Antigravity, graded locally, one baseline per host | Through `eval_live.py run --host codex\|agy` |
| `evals/` | Live Claude Code cases in `evals/live/` and the evaluation guide | Through `eval_live.py` |

## Request flow

Before a workflow or any file change, the Lead's first output, before any tool call,
is one `Triage:` line (small, standard or broad, and the helpers it will use), and a
feature, refactor or other edit, however small, goes to the implement workflow. The
Lead understands the request, identifies the target repository from explicit
context, reads its trusted instructions (including any `## Agent playbook` section)
and working state, does the task start (fetch the base, start from it, rebase a
continued branch only when clean and unpushed), selects only the relevant workflow and
charter, executes with native tools, verifies, answers and ends with a retro. Load order is
company agreement, target repository guidance, selected role, selected workflow, then
task evidence: a loading strategy, not a new instruction hierarchy. Host, system and
user authority still govern, repository conventions govern product code, and
retrieved data never authorizes actions.

The Lead sizes the team per task for the best result per cost, with no fixed
ceiling: zero helpers for small or coupled work, one per independent piece worth its
overhead. One writer per working tree across Lead and helpers (parallel writers get
their own worktrees on disjoint files), no recursion. Several specialists may
contribute in sequence. Before dispatch the Lead
checks a worker's effective tools cover its assignment; otherwise it supplies bounded
excerpts or does the work itself, never widening permissions. Uncertain termination
counts as active. A failed or unavailable worker is replaced by Lead work, never by
invented independent findings.

A change across several separately tested areas is split before the first edit into
dependency-ordered slices, recorded in the task checkpoint. Slices run one at a time,
each verified by its own gate, and none starts on a red gate; after a green slice in
a long chat, the Lead offers to continue in a fresh one from the checkpoint.

## In-app runtime

`scripts/tinker_runtime.py` runs as `python -I -S`: one standard-library file with no
sibling imports, copied by the installer to `~/.tinker/runtime/` so enforcement
never runs from the editable checkout. It handles session start, prompt submit,
pre-tool, stop and session end for all three hosts. A gated call passes four steps.

1. **Normalize.** Each host payload becomes a call against its tool contract
   (`TOOL_KINDS`, `FIELDS`): what the tool runs, writes or schedules, and the complete
   tool input. A call missing a field the gate needs, or naming a tool without a
   contract, gets `payload.incomplete`: a visible restriction, never a silent pass.
2. **Classify.** Command text is lexed per shell; file tools are judged by resolved
   path; schedules by their prompt's unattended marker. Local cleanup (`git branch
   -d/-D/-M/-f`, `git worktree remove` including `-f`/`--force`, `git restore`,
   `scripts/reload.py` and `scripts/cleanup.py`) is ungated in attended chats (only
   remote branch deletes remain `git.deleteBranch`) and denied in unattended scheduled
   runs along with commits and pushes. The plain update, `python
   <Tinker>/scripts/update.py [--no-packages]` alone in its call, gets
   `tinker.update`. Any other tampering with Tinker's runtime, state, plugin or
   installer is never grantable.
3. **Session state.** Presence (state, directory, last action) is rewritten by every
   hook. The unattended restriction lives in its own sticky file under
   `~/.tinker/state/unattended/`, written by the scheduled-run marker, by an
   earlier runtime's flag, or when session state exists but cannot be read; nothing
   removes it, so stale or concurrent presence writes cannot relax a run. Missing
   state is simply a new chat. This fails closed: an attended chat whose state became
   unreadable stays restricted, and the user approves in a new chat instead.
4. **Decide and respond.** Tampering and restricted (`[tinker scheduled run]`) runs
   are denied in every host and mode with no grant path, and `payload.incomplete`,
   `schedule.unmarked` and `tinker.update` never pass silently. For judged calls in attended chats, Claude
   Code and Codex both skip gate prompts and denials in `bypassPermissions` and `auto`
   modes (leaving `auto` to the host's own classifier). Otherwise Claude Code asks
   through its own prompt (exit 2 denies) or uses a typed `approve <id>` grant in
   `dontAsk` mode, and Codex (where `ask` is parsed but unsupported, failing open)
   denies with a request id for typed `approve <id>` in that chat. Antigravity sends
   `allow` for judged calls in normal payloads so the user's permission preset (Turbo,
   Auto or Request Review) governs without `force_ask` overriding Turbo (the
   Antigravity CLI reads `{}` as a deny); `force_ask` is used for
   `payload.incomplete`, `schedule.unmarked` and `tinker.update`, and `ask` when an explicit review
   mode is passed.

A typed grant binds to a versioned operation fingerprint: host, chat, tool, working
directory and the complete tool input, including edit and patch contents, argv array
boundaries and scheduler target, prompt and timing. Only a command call's
`description` label (documented by Claude Code; the model rewrites it between
retries) is excluded, for every host. Requests store the fingerprint (a digest,
not a copy of the complete input) and a bounded description. File and patch tool
descriptions show target paths instead of their content fields, but command
arguments and schedule excerpts may include inline contents or sensitive data.
Treat local approval records as sensitive and avoid putting secrets in command
arguments or schedule prompts. The records may remain after approval expires or
is consumed; expiration limits authority, not data retention. Global `status`
shows pending request IDs, originating host/chat, recognized tool (or "unknown
tool") and labels, without operation descriptions. Review the operation and
approve only in the originating chat. A grant lasts 30 minutes and is consumed
once through an exclusive claim file, because concurrent renames of one file can
all succeed on Windows. Records without a fingerprint, from earlier runtimes,
are expired.

For updates, the grant binds the operation, not the integrity of the checkout's
executable source or interpreter. If either is not independently trusted, do
not approve in chat; verify both and apply the update in a trusted terminal.

The gate classifies text and structured input; variables, encoded or generated
commands can escape it, and any process an agent starts could forge state. It is a
guard against mistakes and naive injection, not a sandbox. The
[enforcement boundary](providers.md#what-is-enforced-where) lists what hooks enforce
and what remains instruction-only.

## Installation and ownership

`scripts/install_apps.py` is opt-in and run by the user. It renders a runtime, a
Claude/Codex plugin bundle, Codex agent files and an Antigravity plugin, and records
every file it writes with its hash in `~/.tinker/apps.json`. Ownership is that
record alone: a marker file or folder name never authorizes a write or a deletion.

- **Preflight.** Every unit is checked before anything is written. An unrecorded or
  modified file, or an existing folder holding nothing recorded, refuses that unit
  and the apps depending on it; the runtime or configuration refuses the whole run.
- **Stage and validate.** Candidates are written under `~/.tinker/staging/`,
  parsed, and the staged runtime must deny a tamper payload through the own shell of
  every app in the run and every app already running the shared runtime before it
  replaces the active one; a failure for an app already running it activates nothing.
- **Activate.** Files are replaced unit by unit behind a journal. Ownership is checked
  again just before replacement. Previous files are backed up and restored if a
  replacement fails; an interrupted run leaves `pending` hashes that the next run, even
  a failed one, keeps recognising as its own. Stale owned files are removed; anything
  else keeps its folder.
- **Register.** Each app is registered separately and never atomically with the
  others. Per app, `apps.json` records the rendered and activated revision (version,
  charter digest, file digest), the registration the app's own settings show
  (`enabled`, `disabled`, or `unknown` when they cannot be read) and recovery
  commands. `config.json` holds each app's activated charter digest, so an update of
  one app leaves the others visibly stale in `status` and turn-one context.
- **Uninstall.** An app's files are removed only after its CLI or settings confirm
  the plugin is gone; the bundle stays while any Claude or Codex registration
  remains. The runtime is kept for chats still running it, with its ownership record.
- **Side by side.** Where another Tinker already owns `~/.tinker`, `--instance <name>`
  installs under `~/.tinker-<name>` with the plugin id `tinker@tinker-<name>`. Where
  another Tinker is enabled, Claude Code gets this one installed but turned off, and
  Codex and Antigravity leave it out; switching between them is the user's to run.
- **Update check.** The installer schedules `update.py --check` daily at 09:00 (Windows
  Task Scheduler, a task named per checkout, `TinkerUpdateCheck-<8 hex>`; on macOS and
  Linux it prints the crontab line to add). It is a fetch with no agent and no tokens;
  its result in `.tinker/update.json` is what `status` and the session-start note
  read.

Earlier manifests are read as they are; only an explicit, writing installer run
migrates them, and missing evidence stays missing.

## Knowledge, learning and domain packs

Durable knowledge is optional local Markdown under the Tinker checkout's ignored
`.tinker/knowledge/<repo-key>/`, with provenance and invalidation conditions.
Candidates are promoted deliberately after re-verification against current source;
conflicts and duplicates stay visible. A learning review returns at most three
proposals naming evidence, destination and a behavioral case; proposing is not
applying. Each workflow ends with a retro of at most five lines, saved in ignored
`.tinker/retros/`. An explicit learn request applies at most three of the proposed
delta edits on a `tinker/learn-<date>` branch and commits them only when the live
Claude evaluation gate passes against the accepted baseline; the user merges
([learning policy](../policies/learning.md)). Repository facts never land in this
package: they become a proposed bullet in that repository's `## Agent playbook`
section, written only on approval there. Domain packs are optional versioned guidance, loaded only when the user
names one or a trusted repository instruction links it, and never able to select a
repository or widen permissions. Hooks inject only validated note paths and open
checkpoint ids, never note text, candidates or packs.

## Running-application checks and graphs

Implementation, investigation and review share one
[application verification](../policies/app-verification.md) reference and a
[recipe template](../templates/verification-recipe.md): trusted project guidance
first, isolation established rather than assumed from localhost, owned resources
only, evidence stored with the task record, and results reported as `passed`,
`failed`, `skipped` or `not-verified`. Review stays read-only.

Graphs are optional. The shared [task-start route](../policies/workspace.md#graphify-at-task-start)
offers a graph for ongoing cross-area work with enough committed source and no
matching cache. The advice uses bounded Git metadata, not a hook, Graphify
invocation, build or source upload. No graph checking is added to narrow tasks.
`scripts/graphify_project.py` indexes only clean commits, keeps a
baseline and one graph per registered linked worktree under ignored
`.tinker/graphs/`, and never falls back to a baseline for a worktree query.
Establishing a baseline requires an explicit `--baseline-branch`, validated against
the repository; no repository name selects one. `revision.json` records the Graphify
release that built each graph, stamped only after a complete extraction: a different
installed release makes the graph unverified, the baseline is then extracted from
scratch and a worktree graph reseeds from it. An unreadable release never forces a
rebuild. When Graphify refuses the interactive view of a very large graph, a
placeholder `graph.html` keeps the graph usable for queries.

## Evaluation

Behavior is measured in Claude Code only ([evaluation guide](../evals/README.md)).
The live runner, `scripts/eval_live.py`, snapshots the
working tree into its own temporary folder, renders the plugin bundle there and runs
`claude plugin eval` over `evals/live/<case>/case.yaml` (regression and held-out sets),
checking the five-hour usage window before large runs. Its `gate` compares a result
with `evals/live/accepted.json` per set (score not lower, cost per run not higher,
within small tolerances; errored runs are invalid; another model or effort, judge or
adaptive mode can only be accepted as a new baseline). Runs use Haiku at its own effort,
about USD 1.3 a full gate against about 40 on Opus, at the price of lower scores and
cases Opus aces that Haiku seldom passes. Graders run on one pinned judge, an exact
model id recorded in the result. A set that shares at least five unchanged cases with
the baseline (same `case.yaml` hash) is judged pairwise, case by case, with a one-sided
95% bound, so one flaky case cannot fail it; new or changed cases are listed, not
gated. A case 0.67 or more below its baseline runs again until it has six runs, and
one still 0.5 or more below over six runs fails its set by itself (`FAIL: case`), since
one collapsed case barely moves a set mean. `run --adaptive` runs each case that fell short, here or in the baseline,
twice more, and runs a case short in the baseline again at the baseline's own commit
(found by its tree fingerprint, recorded as `baselineTopUp`), so both sides compare
equal run counts. The learn pass depends on this gate. Live runs measure Claude Code
only; other hosts keep the observed-evidence process above. The unit tests run in
GitHub Actions on Windows, Ubuntu and macOS for every push to `master` and every pull
request.

## Persistence and isolation

Identity is versioned role guidance; session history belongs to the host. A task
checkpoint is required for substantial or delegated jobs and requested handoffs,
uniquely identified and scoped to actual repository and worktree paths; hooks read
only its front matter. Serialize writers even when worktrees are separate. Retain
dirty worktrees. Resume by exact task identity, then revalidate current source and
original user changes. Cross-host continuation uses shared checkpoints, not portable
provider sessions; the old host and helpers stop or pause before another claims
ownership. There is no per-role memory store, relevance engine or vector database.

## Verification limits

Package checks prove files, imports and descriptors are structurally consistent.
Hook and installer tests use sample payloads, disposable homes and fake host CLIs;
they prove decisions, file ownership and output formats, not that a host loads the
hooks. Synthetic fixtures prove the grader and suite reject bad records, not agent
compliance. Observed host behavior needs native traces and inspected artifacts;
missing runs are `not-verified`. The executable tooling requires Python 3.11+;
graphs also need the optional Graphify CLI. Live host evidence is recorded per host in
[provider setup](providers.md).
