# Tinker

Tinker is a software team that lives inside the AI coding app you already use:
**Claude Code, Codex or Antigravity**. Tell the Lead the outcome you want and which
repository it is for. It sizes the job, brings in only the specialists it needs
(product, design, engineering, testing, review, research, writing, delivery), does
the work you authorized, and hands back the result with its evidence: the gates it
ran, what failed or was skipped, and what is still open. Nothing runs outside your
app: no daemon, server or launcher. Tinker works on any number of unrelated projects;
it keeps no automatic project list, and each project carries its own facts.

| You ask for | You get back |
| --- | --- |
| A feature, refactor or any other edit, however small | The change in the project's own style, verified by its own gates |
| A bug, failure or flaky test | The root cause with evidence, the fix, and regression coverage (ideally a test that failed before the fix) |
| A review of a diff, branch or PR | Findings with `path:line`; nothing changes |
| A rough idea, or a plan to test | A brief with user flows and acceptance criteria, or a grilling that settles the plan one decision at a time |
| Stories, docs, diagrams, ADRs, release notes | Markdown first; GitHub issues or a project board only on approval |
| A question about the code | The answer, with `path:line` evidence |

## Why Tinker

- **One team, any host.** One charter, one set of roles and policies, installed
  natively into each app. A job checkpointed in one host continues in another from
  evidence, not from the other app's conversation.
- **Evidence, not optimism.** Every task runs the project's own gates, narrowest
  first, and reports failed, skipped and unavailable checks exactly. A running UI,
  API or CLI change is also checked in the running app when its playbook says how.
- **Right-sized.** The Lead keeps small jobs to itself and fans out only when helpers
  pay for themselves. In Claude Code the Explorer searches on the small model, noisy
  test output arrives trimmed to failures and totals, and `usage_report.py` shows
  tokens and cost per workflow.
- **Your work stays safe.** New work starts from the fresh base branch without
  stashing, resetting or force-pushing your edits. Commits, pushes, publishing and
  remote changes wait for your word, the installed gate asks before risky commands,
  and product repositories never receive Tinker's files.
- **It learns, under test.** Every task ends with a retro. `/tinker learn` turns
  recent retros into at most three edits on a branch and commits them only when the
  live eval gate (real Claude Code sessions, a regression and a held-out set, graded
  by a pinned judge) passes the configured score and cost tolerances. You review and merge.
  A rolling comparison is not proof against cumulative drift or an absolute improvement.
- **It keeps itself current.** A daily check with no agent and no tokens tells a new
  chat when Tinker is behind, and `update.py` pulls and reinstalls.

## Contents

- [Quickstart](docs/quickstart.md) - first verified task in a disposable folder
- [Set up](#set-up) - prerequisites, install, first project, optional extras
- [Use it](#use-it) - requests, the `/tinker` front door, the team
- [How a task runs](#how-a-task-runs) - playbooks, task start, retros and learning
- [Reference](#reference) - graphs, install details, platforms, hosts, validation

## Set up

### 1. Prerequisites

| Need | For | Check |
| --- | --- | --- |
| Git | everything | `git --version` |
| Python 3.11+ | installer, hooks, helper scripts, tests | `python --version`, `python3` on macOS and Linux (or use [uv](https://docs.astral.sh/uv/): `uv run --no-project --python 3.12 python ...`) |
| At least one host, signed in | running the team | `claude --version`, `codex --version`, or the Antigravity app |
| [Graphify](https://github.com/Graphify-Labs/graphify#install) (optional) | code graphs for big repositories | `uv tool install graphifyy`, then `graphify --version` |
| Node.js 18+ (optional) | browser live passes in Claude Code | `node --version` |
| Node.js 22.20+ with `npx` (optional) | design and engineering skills (`--skills`) | `node --version` and `npx --version` |
| bash (optional) | live evals; on Windows, Git Bash | `bash --version` |

On Windows, if `python` opens the Microsoft Store, the store alias is shadowing a real
install: install Python (or use `uv`) and turn the alias off under Settings, Apps,
Advanced app settings, App execution aliases.

On macOS and Linux, type `python3` wherever this guide says `python`. The `python3`
that comes with macOS is often 3.9, which the installer refuses: install 3.11 or newer
from python.org, Homebrew (`brew install python`) or `uv`, and run the installer with
it. The hooks keep running the interpreter that installed them.

### 2. Get Tinker

Clone it once to a stable folder outside your projects; the installed hooks and your
local notes point at this path, so pick one you will keep.

```bash
git clone https://github.com/Ryuuku1/Tinker.git ~/dev/Tinker
cd ~/dev/Tinker
python scripts/tinker.py status  # quick local preflight; does not invoke a model
python -m unittest discover -s tests
```

The tests take a few minutes and should end with `OK` (some are skipped on purpose,
for example where Windows cannot create a symlink).

### 3. Choose how to run it

**A. Project mode (no install).** Open this checkout as the project in your host and
give it access to the product folder:

| Host | Start |
| --- | --- |
| Claude Code | `claude --plugin-dir . --add-dir <absolute-product-path>` from this checkout |
| Codex CLI | `codex --add-dir <absolute-product-path>` from this checkout |
| Codex app | Add/open this folder as a project, then grant the product folder |
| Antigravity | Open this folder as a project; grant product access through its controls |

Trust the project when the host asks, or it will not load local configuration. In
Claude Code, chats opened here also get Tinker's [project settings](#claude-code-extras).

**B. Installed in the apps (recommended for daily use).** Every chat, in any project,
starts with the Lead, this checkout's notes and open checkpoints, and an approval gate
for risky commands. Run the installer yourself in a terminal (the gate refuses it from
inside an agent):

```bash
python scripts/install_apps.py --dry-run     # shows what it will write and register
python scripts/install_apps.py               # or: --app claude|codex|antigravity
```

A completed dry run is a file/command plan, not confirmation that a host exists or
loaded the plugin. Installer activation for Claude/Codex requires the expected entry
in the selected home's settings in addition to the CLI response. If `CODEX_HOME`
or `CLAUDE_CONFIG_DIR` redirects a host elsewhere, native registration/removal is
refused until the directory matches the selected home; missing or skipped native
commands leave pending render-only work. Then restart the apps. Codex plugin
registration does not prove that the hooks were discovered or trusted. The upstream
Codex CLI 0.175.0 stable release introduced
[Agent Plugins hook discovery](https://github.com/openai/codex/blob/rust-v0.175.0/codex-rs/core/tests/suite/hooks.rs#L4804-L4885);
older builds may register the plugin without loading its hooks. Update the actual
CLI or Desktop host if needed, restart it, and verify that the Tinker entries appear
in `/hooks` before reviewing and trusting them after every install. If they do not
appear, do not assume the Tinker gate is active. In Claude Code the front door is
`/tinker:tinker` and the teammates are `tinker:<role>`.
Uninstall with `python scripts/install_apps.py --uninstall`.

Where another Tinker installation already owns `~/.tinker` or is enabled (for example
an organization's edition with the same plugin id), install beside it under a name of
your own, and pass the same name to every later install, `--uninstall` and `status`:

```bash
python scripts/install_apps.py --instance personal --dry-run
python scripts/install_apps.py --instance personal   # ~/.tinker-personal, tinker@tinker-personal
```

Claude Code then gets this one installed but turned off, so a chat never runs both;
the installer prints how to switch, for every project or just one. Codex and
Antigravity are left out while the other one is enabled there. Project mode works on
such a machine too.
Details: [install reference](#install-reference).

### 4. Check it works

Ask a chat for `tinker help`, then `tinker status` (in Claude Code the skill is
namespaced: `/tinker:tinker help`). Help lists the front-door forms; status shows each
app's install state, open checkpoints, recent retros and the eval baseline. If a host does not show Tinker's skills or agents,
see [provider setup and verification limits](docs/providers.md).

### 5. Give each project a playbook

In a chat, ask:

```text
tinker playbook <absolute-product-path>
```

Tinker drafts a `## Agent playbook` section for that project's own `AGENTS.md` from its
README, scripts, CI files and Git history: base branch, gate commands, commit style,
worktrees, a live-pass recipe, `Graph: auto|on-demand|off` and pitfalls
([template](templates/agent-playbook.md)). It shows the change and writes it only when
you approve. Projects without one still work; Tinker infers the facts each time and
says so. Do this once per project, and let `/tinker learn` refine it over time.

### 6. Optional extras

#### Claude Code extras

- **Destructive-Git guard.** Chats opened in this checkout load `.claude/settings.json`,
  which denies force pushes, `reset --hard`, `clean`, discarding `checkout`/`switch`,
  `stash clear` and ref/reflog pruning, while leaving local branch, worktree and
  `restore` cleanup allowed. It has no ask rules, so bypass mode never stops for an
  approval. Installed mode gets the equivalent from the approval gate.
- **Browser live passes.** Install the official Playwright plugin once:
  `claude plugin install playwright@claude-plugins-official`. Chats opened here are
  already configured for it (isolated profile, `localhost` and `127.0.0.1` only).
  For chats opened in other folders, copy the `env` block from
  [providers](docs/providers.md#claude-code) into `~/.claude/settings.json`. A UI change
  then gets a live pass you can watch when its playbook has a `Live pass` recipe.

#### Design and engineering skills

UI work loads third-party design skills ([frontend design](policies/frontend-design.md)):
Impeccable for every UI edit, Emil Kowalski's motion and polish skills, Taste for sites
with no design system, and UI UX Pro Max as a lookup. Code work loads three pinned
engineering skills (below). They are not part of this repository; install them at user
level, for every project, with Node.js 22.20+ and `npx`, as required by the
[pinned skills CLI](https://github.com/vercel-labs/skills/blob/v1.7.6/package.json).
Re-run after a pin changes:

```bash
python scripts/install_apps.py --skills --dry-run   # shows the npx commands
python scripts/install_apps.py --skills             # or: --app claude|codex|antigravity
```

It runs the pinned `skills` and `impeccable` CLIs with telemetry off and without
Impeccable's design hook (enable that per project with `/impeccable hooks on`). Emil
Kowalski's skills, Taste, UI UX Pro Max and the engineering skills request full commit
SHAs from their upstream repositories. Impeccable's pinned CLI downloads its current
skill and is checked by exit status only. `--design-skills` still works as an alias.
For the skills CLI, Tinker checks that the JSON results report every reviewed skill,
requested source/ref and selected agent as installed globally. Source hashes are
reported as matching the reviewed checkout or unverified (Git line endings can
differ). This is an after-install report check, not an independent commit or installed-file
verification; a failed check does not roll back third-party writes.
`skills-lock.json` records the reviewed versions. Taste 2.5.1 brings its own Stop hook. Claude Code adds it once that skill
is invoked, and it holds a turn only while a Taste build is armed. The [design skills study](docs/design-skills.md) explains why each
source was chosen and how to bump or roll back a pin. Unlike the Tinker install, this
works next to another Tinker installation.

#### Engineering skills

Code changes, defects and reviews use superpowers, ponytail and three pinned skills
(addyosmani's `security-and-hardening` and `deprecation-and-migration`, Trail of Bits'
`sharp-edges`) at named steps ([engineering skills](policies/engineering-skills.md)):
test first, root cause before a fix, fresh evidence before "done", and security,
removal and misuse checks on backend changes. Each has a fallback, so a host without
them applies the rule by hand. The [engineering skills study](docs/engineering-skills.md)
lists the reviewed versions and how to install the two plugins.

#### Routines

Ask `tinker schedule <what> <when>` to create, in your host's own scheduler, a role's
run on a repository or a daily graph refresh for projects with `Graph: auto`
([routines](templates/routines.md)). They run unattended, so they only report.
New plan IDs distinguish repositories and tasks; existing schedules keep their own IDs.

#### First live eval baseline (needed for `/tinker learn`)

`learn` keeps an edit only when the live evaluation gate passes, and the gate needs a
baseline. Record it yourself once, on the machine and Claude account you use for
Tinker (each run is a real Claude session and uses your plan):

```bash
python scripts/eval_live.py run --adaptive             # every case once on Haiku, a short one twice more
python scripts/eval_live.py gate --result evals/live/results/<runId>.json --accept
git add evals/live/accepted.json && git commit -m "chore(evals): accept the first live baseline"
```

Read the failing graders before accepting: the first run is also where case wording
gets tuned. The gate runs on Haiku (about USD 1.3 a full gate, about 40 on Opus);
add `--model opus` to a few runs of the cases a change aims at when the week allows. See the [evaluation guide](evals/README.md#live-evals-claude-code).

### 7. Keep it up to date

Tinker's default branch is now `main`. For an older clone, first check
`git status -sb` and `git remote -v`. If you are on a clean `master` with
no local commits, no existing local `main` and the usual Tinker `origin`,
run these commands once from the clone. Stop if any command fails.

```bash
git fetch origin --prune
git branch -m master main
git branch --set-upstream-to=origin/main main
git remote set-head origin -a
```

If you have local work or a custom branch setup, preserve it and check
your tracking branches before updating. The updater does not rename branches.

```bash
python scripts/update.py --dry-run   # fetches, then says what it would pull and reinstall
python scripts/update.py             # fast-forwards, reinstalls stale apps and refreshes packages
python scripts/update.py --no-packages  # skip third-party skills
```

`update.py` requires the default branch, clean tracked files and no local-only commits
before pulling or reinstalling, even when there is nothing to pull. It also refuses
untracked Markdown the installer would bundle, including ignored drafts; unrelated
local artifacts stay in place. It then re-runs the installer for each stale installation
from this checkout with the apps, interpreter and `--instance` it recorded.

`/tinker update` previews by default. Prefer applying it in a trusted,
user-controlled terminal. If you explicitly request application in an attended
chat with installed hooks, only the plain updater call, alone and optionally
with `--no-packages`, can ask for approval. You must confirm in that chat.
Other mutating agent forms and unattended application remain denied; checks
and previews are unchanged. Approving lets the updater pull, reinstall
recorded apps and refresh managed packages (unless skipped); it does not
attest the checkout's executable source or interpreter. If either is
unverified, do not approve in chat: verify both first, then update yourself
in a trusted terminal.

A completed run records its result in `.tinker/update.json` unless it is a dry
run. `/tinker status` and the session-start note read that file. Restart
refreshed apps afterward.

Manual updates, scheduled checks and dry runs serialize on a native lock in
`.tinker/update.lock`. Use a local filesystem with reliable native locking;
network mounts are unsupported. The guard directory persists between runs and
must not be removed or renamed, including its Windows lease file. A dry run may
create this lock bookkeeping but does not record an update result. Before
migrating, stop any older update or check against this checkout. Only remove an
old regular `.tinker/update.lock` file after verifying it is abandoned. If the
updater is forcibly interrupted or it times out waiting for Git, a subprocess
may still be alive.
The next update refuses to proceed while `.tinker/update.lock/in-progress`
exists. After verifying the earlier updater and its subprocesses have stopped,
remove only that marker, not the guard directory or lease.

Reinstalls by the updater leave the scheduled check alone, including a disabled task
or a custom interval. Manual updates can refresh skills even when Git is current.
After installing Tinker, run `python scripts/install_apps.py --skills --app codex`
(add `--instance NAME` for a named installation) to enroll an app. Successful installs
record the apps in that instance's `skills.json`. Enrollment selects apps for later
refreshes, not attested content. An enrolled app can receive new entries in `skills-lock.json`. For older installations without records, detection
requires the complete bundle including Impeccable under `~/.agents/skills` and
matching sources in `~/.agents/.skill-lock.json`. A source mismatch skips the bundle. The reviewed
pins still apply, and Impeccable fetches its current bundle. Graphify, other global
packages and host applications stay untouched.
Use `--dry-run` to preview. A package failure returns a nonzero exit and is recorded.

The daily `update.py --check` is a `git fetch` with no agent and no tokens, so a new
chat says when Tinker is behind. On Windows the installer schedules it at 09:00
through Task Scheduler, which can catch up missed runs when logged in after sleep
or restart (`--update-check-hours 1-23` checks more often, `0` removes it).
`python scripts/update.py --schedule` and `--unschedule` manage the Windows task
and leave another checkout's script alone. On macOS and Linux these commands
print manual crontab setup or removal instructions and return a nonzero exit;
they do not edit the crontab or provide catch-up. Check the scheduling message
separately: successful app installation or uninstallation does not prove that
the daily check was created or removed.

`/tinker status` shows the installer's recorded app status, including stale or
unknown records, not which revision a running chat has loaded. A current record
is not proof that the host discovered or trusted its hooks. Your local state under
`.tinker/` (notes, checkpoints, retros, graphs, eval results) is git-ignored and
survives pulls.

```bash
python scripts/reload.py --dry-run [path ...]   # what a cleanup would remove; drop --dry-run to do it
python scripts/usage_report.py --days 7         # tokens and estimated cost per workflow, and the cache lines
python scripts/cleanup.py --dry-run             # idle temp leftovers it would delete; drop --dry-run to do it
```

`reload.py` fetches, removes only clean, unlocked, unused worktrees whose tips are
ancestors of the fetched default branch, and fast-forwards the default branch before
asking Git to delete eligible local branches without force. Exact squash, rebase or
merged pull request evidence is reported but does not permit automatic deletion.
Tinker also retains active-task, locked, dirty, ignored/untracked and hidden-index
(assume-unchanged or skip-worktree) checkouts. It conservatively requires a fully
visible clean main checkout before switching or fast-forwarding, even when ignored
artifacts would not collide. An unoccupied default moves via a non-forced local Git
fetch of the exact verified commit; Git refuses a destination checked out elsewhere.
Tinker rechecks repository identity, ancestry, task status and branch tips, but
cleanup is not atomic with activity in other sessions. `--dry-run` still fetches
origin, but doesn't change local branches or worktrees.
Attended chats run it without a gate prompt; unattended scheduled runs deny it without
`--dry-run`. `cleanup.py` deletes only what nothing has written to for a while: Tinker's
designated evaluation, graph and task scratch paths after 3 days and Claude session
scratchpads after 7 (a session parked on Friday is four days idle by Monday). It skips
links and Windows reparse points from the selected roots down through managed entries,
rechecks entries before deletion, and keeps locked
folders. An idle temp candidate containing either the selected or executing Tinker checkout
is kept, even after the retention limit; uncertain checkout containment also keeps it. It never makes a shared or unverifiable file writable to retry deletion. The
dedicated graph-cache scan only reports Graphify rollback backups: the backup's age
cannot prove its swap completed, so even old backups are kept. Evidence build output and
Docker space are also report-only. The idle sweep does not select top-level full-output
`tinker-logs-*` directories by name. Tinker has no separate expiry for those logs;
a containing eligible scratch directory may still be cleaned. These checks are
not atomic with concurrent filesystem changes; attended and unattended runs treat
it the same way.

**Cleanup lock migration.** Before the first writing sweep with the new lock, stop
all older sweeps and upgrade or disable any jobs that could still run them against
the same temp root. Writing sweeps on a supported local filesystem hold a native
lock at the persistent `<temp>/tinker-cleanup.lock` directory. Older checkouts
intentionally skip while that directory exists. A crash releases the native lock,
not the directory. Do not remove or rename the directory (or its Windows lease) to
resolve contention. A regular legacy marker is never reclaimed by time or by the
script. If it is verified abandoned, an operator may remove only that old file
after confirming all older sweeps have stopped. The POSIX directory's permissions
respect the umask; Windows uses the current account's local temp permissions.
Cleanup is supported only on a local filesystem with reliable native lock
semantics. The operator must keep the default temp root or `--temp` on such a
filesystem; network-mounted or shared filesystems (including NFS and SMB) are
not supported. Tinker does not automatically detect filesystem types or verify
that a successful locking call actually excludes other processes. If the OS
reports an error other than recognized lock contention, cleanup refuses to
proceed rather than falling back to another lock path. Do not select another
temp root to run concurrent cleanup against the same targets.
`--dry-run` never creates the guard or lease; a preview without one is advisory
and is not serialized with another sweep.

`usage_report.py` reads ordinary descendant files under the selected Claude Code and
Codex session-log roots (the roots themselves may be aliases). Linked/reparse descendants
are skipped without following them. If encountered, the report counts skipped entries,
not missing transcripts; pathname checks are not atomic with concurrent filesystem changes.
An explicit empty `--claude-dir` or `--codex-dir` is rejected; use `.` intentionally for the
current directory. Claude rows are priced at list prices, Codex rows
show tokens only, and Antigravity is not measured. Claude workflow and cache views share
one observed compatible usage receipt per response identity across eligible files,
including resumed copies and cumulative streaming observations. Unidentifiable or
incompatible responses are omitted. Request-only observations are reconciled within
a file, not across unrelated files without explicit message identity. Invalid or
untimed observations are flagged
with count-only quality diagnostics (JSON: `usage_quality`); a valid observed snapshot
is not necessarily the final billable one. Workflow coverage is by file modification
time; copies are attributed to the oldest eligible file by modification time, an
attribution heuristic rather than verified request origin. Direct and nested helpers are
grouped under the outer root session inferred from eligible paths; an old parent transcript
is not read to recover a workflow label. If reserved directory names make the
standard and custom project-root layouts ambiguous and exactly one eligible parent
cannot be identified, observed helper usage remains counted without assigning it to
either guessed parent, and coverage is flagged partial. Cache coverage uses the
earliest and latest observed request timestamps across copies, excluding a response
from cache metrics when any of its timestamps is missing, malformed or future, or
its main/helper attribution is inconsistent. Tool-call counts and shares use observed
lower-bound counts (anonymous tool blocks are not summed across repeated snapshots).
Malformed JSON, duplicate keys, invalid UTF-8 and nonfinite numbers are rejected;
unreadable eligible files are flagged. Discovery errors (an inaccessible selected root,
a failed directory listing or unreadable entry metadata) also mark coverage partial
and are counted in `usage_quality.discovery_errors` without printing paths or claiming
a number of missing transcripts. Observed totals are preserved; an inaccessible
root is not evidence that no sessions occurred. Missing optional roots still yield
empty reports. An explicit Claude request with a damaged message is an incomplete
observation, even if its usage fields are unavailable. Missing records cannot be
inventoried.
Codex counts each compatible
cumulative thread trajectory once, sums distinct workers under their root session,
and separates gross input into ordinary, cache-read and cache-write tokens. Ambiguous
copies, invalid records or declared inherited forks are omitted and flagged as partial.
Codex's exact native context-window limit marker replaces cumulative counters with
synthetic context counts. When its shape and preceding observed total agree, only
the compatible observed prefix before the earliest such marker is counted and
flagged as partial; later cumulative records are not interpreted as spend.
A damaged known event envelope is similarly an unverified boundary, flagged
separately rather than assumed to be a token-count or context-window event.
Observed counter changes are not verified billable requests or complete provider spend.
Below the table, a few cache lines count
only requests made in the window: the share read from the prompt cache, the cost split,
likely expired-cache rebuilds (a heuristic using the previous observed pure TTL),
compactions and a new chat's first request per folder. History-dependent estimates
are omitted for incomplete histories; expiry and compaction do not span model changes.
The cache lines also report the helpers' share and advisor calls (main and helper,
priced at the advisor's own model); `--cache-detail` adds the rest.

## Use it

### Terminal commands

On Windows run `.\tinker.cmd` from the checkout or put the checkout on your user
PATH for `tinker`. On other systems use `python3 /path/to/Tinker/scripts/tinker.py`
or alias that command to `tinker`. Commands run locally without a chat.

```text
tinker update check
tinker update --dry-run
tinker update
tinker usage 14
tinker status
tinker status --animate
tinker project add api ../my-api
tinker project add web ../my-web
tinker project group product api web
tinker project list
tinker reload @product --dry-run
tinker reload @api --keep feature/in-progress
tinker watch review --app codex --hours 48 --path ../my-api
tinker teach ../my-api
```

In PowerShell quote names such as `'@product'` to avoid splatting. Paths work
directly. With no targets, reload uses the current repository. It validates all
names and repositories before fetching, then handles each checkout separately.
It preserves linked worktrees with active, paused or blocked Tinker checkpoints.
Use `--keep` for work outside Tinker. Preview still fetches with prune.
`tinker project add NAME PATH` remembers the repository's verified main checkout,
even when PATH selects a linked worktree that reload may later retire. Existing
names are not rewritten. If an older name points to a removed worktree, remove
and re-add the name at the main checkout (recreate any groups that used it).
`tinker project remove NAME` forgets a name without deleting files. Remove groups
before their members. The registry lives in the checkout's ignored `.tinker/projects/`.
On a local filesystem with reliable native locks, cooperating project commands
serialize writes to each registry. The adjacent `.json.lock` file is persistent;
do not delete or rename it. Stop older project writers before upgrading to this
protocol. Listing and resolving projects are still read-only.
Use `--instance NAME` after the command for a named registry or status if several
installations share a checkout. Update refreshes all installations of this checkout.

`tinker status --animate` is an optional, brief ASCII workshop display of one
last-recorded chat presence snapshot, not live task progress. It draws on stderr
only when both streams are terminals and keeps the normal status report on
stdout. Redirected streams, CI, narrow or dumb terminals, `NO_COLOR` and
`TINKER_NO_ANIMATION=1` use the plain report instead. If the output encoding
cannot preserve the report, a note explains that non-ASCII characters and literal
backslashes are escaped; use UTF-8 output to copy Unicode paths directly.
No model, polling service or background script is started. See
[Appearance](docs/appearance.md) for the host-native options.

`watch` adds a local expectation to `status`. It never schedules a job. The most
recent recorded unattended run for that app and working directory counts, regardless
of its task or result. For Antigravity, the native hook records a fully idle stop
and its termination reason, not the assistant's final message. A stop does not prove
success. Remove a watch with `tinker watch review --remove`. Status also
reports observed skill revisions, missing files and the last recorded skill refresh.

`teach` prints a short example from the first text change and three questions.
It prefers the net change from HEAD to the working tree, then checks staged and
unstaged changes separately if the net view has no text change; the heading says
which view it shows. Use `--save` to remember the last file, date and revision
locally. For an explanation of the code and feedback on your answers, use
`/tinker teach` in chat.

Send ordinary requests, naming the product repository:

```text
Team, implement customer invitations in <absolute-product-path>.
Work through design, implementation, testing and review. Preserve my existing edits.

Grill me on this plan for <absolute-product-path> before we build anything: ...

Investigate why the export job times out in <absolute-product-path>; fix it.

Review my staged changes in <absolute-product-path>.

Designer, propose a clearer onboarding flow for <absolute-product-path>. Design only.
```

For a new product, give its destination folder and acceptance criteria. No slash
command, ticket id or role name is required; you may address any specialist by role.

### The `/tinker` front door

Shortcuts, not required syntax. In Claude Code type `/tinker:tinker <form>`; in other
hosts, invoke the `tinker` skill or just say the form ("tinker status").

| Form | Does |
| --- | --- |
| `/tinker <task>` | Routes the task to the right workflow in this chat; a question gets a direct answer with `path:line` evidence |
| `/tinker` | Where you stand: branch, changed files, open checkpoints and up to three next steps |
| `/tinker status` | Health (checkout behind its remote at the last update check, stale installs), install state, open checkpoints, recent retros, the eval baseline, the newest report, cost per workflow |
| `/tinker update [check]` | Previews Git, app and package updates and gives the terminal command to apply them. Use `check` for Git only |
| `/tinker reload [path ...]` | Pulls the default branch and removes worktrees and branches proven merged; reports what it kept |
| `/tinker teach [path]` | Explains a change with a worked example and three questions |
| `/tinker remember <fact>` | Saves the fact as a knowledge candidate that every host reads |
| `/tinker playbook <repo>` | Drafts that repository's `## Agent playbook` section for your approval |
| `/tinker learn [focus]` | Turns recent retros into at most three gated edits on a `tinker/learn-<date>` branch |
| `/tinker eval [args]` | Runs the live eval cases and the gate (asks first before more than 20 runs) |
| `/tinker schedule <what> <when>` | Creates a scheduled run in the host's scheduler: a role's task on a repository, or the daily graph refresh |
| `/tinker help` | Lists these forms |

### Your team

| Role | Responsibility |
| --- | --- |
| [Lead](AGENTS.md) | Own the outcome, coordinate and integrate |
| [Engineer](roles/engineer.md) | Implementation and defect investigation |
| [Reviewer](roles/reviewer.md) | Independent assessment of actual changes |
| [Researcher](roles/researcher.md) | Evidence-backed technical answers |
| [Explorer](roles/explorer.md) | Cheap read-only search: files, symbols, callers, conventions |

Product, design, writing, testing and delivery expertise lives in the workflows,
which the Lead runs itself. Roles are persistent instructions; real workers are
native host agents, used only when useful: the Lead sizes the team per task for the best result per cost, with no
fixed ceiling, one writer per working tree and no recursive delegation. Small jobs
stay with the Lead. UI work also follows [frontend design](policies/frontend-design.md): a design gate
before the first edit, the design skills it picks, an anti-generic floor and screenshot evidence. Unavailable helpers mean transparent Lead
work; role switching is never presented as independent review. The Explorer is the
one cost-tiered helper: in Claude Code it runs on the small model at low effort with
only its own charter (no `CLAUDE.md`); the other helpers run on Opus, so none inherits
a Fable chat's model. Fable runs only as the advisor, called at real forks
([delegation](policies/delegation.md#advisor)); pin it with
`"advisorModel": "claude-fable-5-2"` in your Claude Code user settings.

Claude Code, Codex and Antigravity can each delegate to either of the other two.
Only the Lead delegates. Each CLI uses its own quota. For example, the Codex CLI joins as an [external worker](policies/external-workers.md)
only when you ask in plain words, in any language: "consult Codex" for one read-only
second opinion, "use Codex too for these tasks", or "parallelize with Codex" to hand it
the eligible pieces, each edit in its own worktree. It covers only the tasks you name
("this session" means the rest of that chat); there is no command, automation or
quota trigger, and the Lead never offers it. It verifies Codex's work, reports its
tokens and does not ask again within that scope, though in Claude Code's default
permission mode the installed gate still asks once per `codex exec`. The Antigravity
CLI joins the same way on "consult Antigravity", "use Antigravity too for these
tasks" or "parallelize with Antigravity" (or Gemini), pinned for now to Gemini 4
Hydrogen at xhigh. Ask to "consult Claude Code" or "parallelize with Claude Code"
from Codex or Antigravity. Host approval rules still apply.

### Workflows

Six workflows sit behind the front door: **shape** (briefs, user flows and
acceptance criteria, plus a grill mode that settles a plan one decision at a time and
looks up what the code already answers), **implement**, **investigate**, **review**,
**artifacts** (user stories, documentation, diagrams, ADRs and release notes, saved as
Markdown first, GitHub issues or a project board only on approval) and **Graphify**;
the front door itself covers status, schedules and lesson reviews. Implementation and review
follow a minimalism ladder: does the code need to exist, does the codebase or the
standard library already cover it, and never trim validation or error handling to
save lines. Research uses the Researcher charter; testing and delivery stay with the Lead. Running UI,
API or CLI changes are checked per [application verification](policies/app-verification.md).
Optional [domain packs](templates/domain-pack.md) load only when you name one or the
repository's instructions link it.

## How a task runs

1. **Target.** The Lead uses the repository you name or the current product
   workspace, never a guess, and reads its own instructions and `## Agent playbook`.
2. **Task start.** It fetches the base branch for new work. For a continued branch it
   checks origin first: a published branch can only fast-forward to its own pinned
   remote head without overwriting ignored files. Rebasing requires an unpublished
   branch with no upstream and a clean checkout with no untracked or ignored files.
   Populated or unverified submodules defer automatic movement. It never stashes,
   resets or force-pushes your work ([task start](policies/workspace.md#task-start)).
   With `Graph: auto`, the graph refreshes in the background.
3. **Work and verify.** The workflow runs the playbook's gates, narrowest first, and
   reports failed, skipped and unavailable checks exactly
   ([evidence policy](policies/evidence.md)). Noisy test output can go through
   `python scripts/filter_test_log.py`, which keeps failures and totals and says what
   it dropped. In Claude with the installed hooks, a plain foreground test, build or
   lint output over 200 lines can arrive trimmed that way, with the hook's full input
   stream saved in the temp folder. Background results, the checked background and
   return-code hints, true or malformed `noOutputExpected`, non-null `bashEditDiff`,
   and malformed checked stream/status fields keep the original output. This is not
   general metadata preservation ([hook behavior](docs/providers.md#hook-contracts-and-tool-names)).
   Substantial or delegated work keeps a checkpoint in `.tinker/tasks/`.
4. **Deliver.** Changes are left as the playbook says. Commits, pushes, publishing
   and remote changes happen only when you ask.
   The [Evidence Card](docs/evidence-card.md) shows an optional summary with a
   worked visual comparison.
5. **Retro.** The final message ends with a short retro, also saved to the ignored
   `.tinker/retros/`. It may propose one small edit; nothing is applied then.
6. **Learn.** `/tinker learn` reads recent retros, applies at most three edits to
   Tinker on a `tinker/learn-<date>` branch, runs the live eval gate and commits only
   if it passes. Facts about a project become a proposed bullet in its playbook
   instead. You review and merge; nothing is pushed
   ([learning policy](policies/learning.md)).

## Reference

### On-demand Graphify graphs

For ongoing work across a larger or modular repository, Tinker can suggest a
local, code-only Graphify index when the current commit does not have a
matching graph. It checks a bounded inventory of committed paths, not source
contents, and does not run or install Graphify to make the suggestion. The
recommendation is optional and does not pause work; the benefit depends on
reuse and the time it takes to build the graph. Small tasks use targeted
search. Set `Graph: off` in the project playbook to mute proactive graph work,
or keep the default `Graph: on-demand`. See [the task-start rules](policies/workspace.md#graphify-at-task-start).

Graphify runs for an explicit graph request, a broad topology question that source
inspection cannot settle, or task start in a project whose playbook says
`Graph: auto`. Graphs live under this checkout's ignored `.tinker/graphs/`, a baseline
plus one per registered linked worktree; product repositories receive no graph output.

The primary checkout must be clean and on the baseline branch you pass with
`--baseline-branch` (no repository has a built-in default). The helper does not fetch.
It refreshes the baseline before indexing a selected worktree's clean committed
`HEAD`, selected by absolute path or by a ticket matching exactly one registered path
or branch. Dirty worktrees are unavailable until committed. Extraction reads a
temporary detached checkout of each commit, so ignored or hidden local files never
enter a graph.

```text
python scripts/graphify_project.py <absolute-primary-path> --action recommend --baseline-branch <branch> --clean-checkouts --task-size broad
python scripts/graphify_project.py <absolute-primary-path> --baseline-branch <branch>
python scripts/graphify_project.py <absolute-primary-path> --worktree-path <absolute-worktree-path> --baseline-branch <branch>
python scripts/graphify_project.py <absolute-primary-path> --action status --worktree-path <absolute-worktree-path>
python scripts/graphify_project.py <absolute-primary-path> --action query --worktree-path <absolute-worktree-path> --query "<topology question>" --budget 1200
python scripts/graphify_project.py <absolute-primary-path> --action cleanup --worktree-path <absolute-worktree-path>
```

`status` returns graph and HTML paths only when the recorded source and revision
match the clean `HEAD` and recorded baseline commit (a baseline records its own
`HEAD` as its seed). Explicit status and extraction also check that the graph and
manifest are readable JSON objects. On output streams that cannot represent this
JSON text losslessly, the helper escapes it so decoding keeps the exact path.
This is a revision and file-format check, not proof of semantic graph completeness.
Recommendation remains metadata-only;
queries do not fall back to an older graph. Cleanup removes only that worktree's
transient `cache/`. Each graph records the
Graphify release that built it; after an upgrade the baseline is extracted from scratch
and worktree graphs reseed from it, because node ids change between releases. An explicit
incomplete extraction marker on an owned graph also triggers recovery, even when release
detection is unavailable. Observed baseline revision or known-release disagreement during
ensure stops that request rather than labeling a seed with different metadata; this is not
an atomic concurrency guarantee. A graph
too large for Graphify's interactive view gets a placeholder `graph.html` and still
answers queries. If Graphify is missing or extraction fails, the Lead continues from
source files and reports the graph status.
The helper disables LLM backends and local query logging in its Graphify calls.
Including documents or media may need a model backend; discuss its data path first.

### Install reference

The installer renders a small bundle under `~/.tinker/` (`~/.tinker-<name>/` with
`--instance <name>`), stages and self-tests it, and
registers it with `claude`, `codex` and as an Antigravity plugin. It replaces or
deletes only files it recorded with their hash, restores the previous files if an
update fails, and reports each app separately: one app can be current while another
is stale or waiting for a scoped installer retry. Recovery guidance identifies the
app and instance; repeat the same home and interpreter options in your terminal.
Force pushes, protected-branch pushes,
remote branch deletion, discarding work, recursive deletes, remote changes, publishing
and credential changes are gated, while local branch, worktree and `restore` cleanup
runs without a gate prompt in attended chats. In Claude Code and Codex
`bypassPermissions` and `auto` modes the gate skips prompts and denials for judged
calls, and in Antigravity it sends `allow` on normal judged calls so your permission
preset (Turbo, Auto or Request Review) governs without `force_ask` overriding Turbo.
Unjudged calls (`payload.incomplete`), unmarked schedules (`schedule.unmarked`) and
the Tinker update (`tinker.update`) never pass silently. An agent can ask to run the
update only as `python <Tinker>/scripts/update.py`, optionally with `--no-packages`,
alone in its call. Any other tampering with Tinker's runtime, state, plugin or installer
and unattended (`[tinker scheduled run]`) sessions (including local cleanup, commits
and pushes) remain denied in every host and mode. It also
schedules the daily update check of [section 7](#7-keep-it-up-to-date). See
[per-app details and limits](docs/providers.md#optional-user-level-install).

### Continue or switch hosts

Substantial or delegated work gets a checkpoint at `.tinker/tasks/<UUID>.md` in this
checkout; the Lead gives you its path. A change across several separately tested areas
is planned there as slices, run and verified one at a time; after a green slice in a
long chat, the Lead offers to continue in a fresh one from the checkpoint. Ask "Prepare
this job for handoff and stop its helpers", stop the old session, then in the other
host say:

```text
Continue the job from <absolute-checkpoint-path>. Recheck the repository state first.
```

The next host resumes from evidence, not the other provider's conversation. Never
run two hosts on the same job at once. Notes live as source-backed Markdown under the
ignored `.tinker/knowledge/`; checkpoints and notes never enter product repositories.

### What is where

| Path | Holds |
| --- | --- |
| `AGENTS.md` | The Lead charter, loaded in every session |
| `.agents/skills/` | The front door and the six workflows |
| `roles/` | Specialist charters; their front matter generates the native agents |
| `policies/` | Evidence, safety, workspace (task start), delegation, external workers, tools, knowledge, retro, learning, app verification |
| `templates/` | Agent playbook, checkpoint, worker brief, ADR, user story, routines, domain pack, recipes |
| `scripts/` | Installer, hook runtime, self-update, Graphify helper, live eval runner, test-log filter, merged-branch cleanup, usage report |
| `evals/` | Live Claude cases under `evals/live/` and the [evaluation guide](evals/README.md) |
| `.claude/`, `.codex/`, `.agents/agents/` | Generated native descriptors and Claude project settings; `.gemini/agents/` holds the hand-kept Antigravity reviewer |
| `.tinker/` (ignored) | Your local state: checkpoints, retros, notes, graphs, reports, evidence |

### Boundaries and validation

Local work proceeds within your request. Commits, pushes, publishing, deployment,
external messages and destructive actions need explicit authorization. Native
permissions enforce access; instructions alone are not a sandbox, and the installed
gate classifies command text, so it guards against mistakes rather than sandboxing.

Run `python -m unittest discover -s tests` for package, installer, gate and runner
checks, and `claude plugin validate --json .` for the Claude manifest (warnings about
the missing author and the root `CLAUDE.md` are expected). These prove structure, not
agent behavior. The [evaluation guide](evals/README.md) covers the live Claude cases;
a configured host is not automatically verified.
See [architecture](docs/architecture.md), [design history](docs/history.md) and
[extension guidance](docs/extending.md). Original Gemini CLI files remain as
secondary compatibility; they do not constitute Antigravity support.
