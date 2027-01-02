# Evaluating Tinker

Two different claims:

1. Package checks: imports, references, native descriptors, skill layout and the
   gate's classifier are consistent. Run `python -m unittest discover -s tests -v`.
   They prove structure, not agent behavior.
2. Live Claude Code evals: the cases in [live](live/) run real Claude Code sessions
   through `claude plugin eval` and grade themselves; `scripts/eval_live.py gate`
   compares a result with the accepted baseline. The learn pass depends on this gate.
   `--host codex|agy` runs the same cases on Codex or Antigravity, graded locally and
   gated only against that host's own baseline
   ([below](#live-evals-on-codex-and-antigravity)); the Claude Code baseline measures
   Claude Code only.

Each case belongs to one set. Develop against `regression` cases. The `heldout` cases
are for acceptance only; never edit one to make a change pass.

## Live evals (Claude Code)

The cases in [live](live/) are behavioral evals the Claude Code host runs and grades
itself through `claude plugin eval`: each `live/<case>/case.yaml` holds the prompt,
allowed tools and graders (`file_exists`, `regex`, `tool_used`, and a few `llm`
judgements), and its `setup.sh` builds the workspace. Tags put each case in exactly
one set, `regression` or `heldout`.

Each workspace is a Tinker root built from the run's snapshot (charter, policies,
roles, templates, skills, an empty `.tinker/`) with tiny invented git repositories
under `product/<name>`, created by [live/_shared/workspace.sh](live/_shared/workspace.sh).
Eval runs do not load `CLAUDE.md`, so each case carries `AGENTS.md` as its appended
system prompt (the `TINKER_AGENTS_MD` placeholder, filled in per run).

```text
python scripts/eval_live.py run [--case GLOB] [--tag TAG ...] [--runs N] [--model M] [--effort E]
                                [-j N] [--ablation none|with-without] [--adaptive]
                                [--accepted FILE] [--force] [--percent-per-run F]
                                [--judge-model ID] [--collapse-drop F]
python scripts/eval_live.py gate --result evals/live/results/<runId>.json [--accept]
                                 [--min-paired N] [--case-drop F] [--case-min-runs N]
```

`run` copies the checkout's tracked and untracked-but-not-ignored ordinary files once
into `<temp>/tinker_eval_<runId>/tinker` (never `.tinker/` or other ignored files).
Symbolic links and junctions are refused, not followed. Start a run from a stable,
trusted checkout; this copy is not a filesystem sandbox or an atomic capture of a
concurrently changing tree. It renders
the Claude plugin bundle from that copy without hooks, and runs the cases there, so
edits made during a run never reach it; the run folder stays behind as the record of
what was measured. Defaults: `--model claude-haiku-5-5` at the model's own effort, 4 runs
at once, one run per case unless the case sets `runs:`, `--ablation none` (`with-without` adds a no-plugin arm and
doubles the runs). It prints the result path and copies the JSON to the ignored
`evals/live/results/<runId>.json`. `run` returns the measurement wrapper's status,
not a perfect-score or acceptance verdict. Even exit 0 can preserve a valid imperfect
measurement, an explicitly errored attempt or a run with skipped paid graders. Use the
separate `gate` to check the retained result's validity and baseline comparison.
`llm` graders are judged by one pinned model, `--judge-model`
(default `claude-haiku-5-5`, an exact id: the CLI's `haiku` alias moves with each
release, and a new judge scores the same answers differently). The result records it as
`suite.judgeModel`.

The gate runs on Haiku to keep it off the weekly budget. In the organization's edition,
with the same runner design and its own cases, a full gate cost about USD 40 on Opus and
USD 1.3 on Haiku on 2026-12-04. What Haiku gives up there: a mean of 0.62 against Opus's
0.98 (20 perfect cases against 63), often answering in one turn without loading the
workflow skill, and 16 cases Opus aces scored 1/3 or less, so those barely move whatever
the change. It still caught all three regressions planted to test it, in six runs each.
Low effort scored worse (0.55, 12 perfect cases) for 15% less, so the gate keeps the
model's own effort. A change aimed at a workflow detail is worth a few Opus runs of its
cases (`--model opus --case <name>`), branch against base, when the week allows.
`--effort low|medium|high|xhigh|max` sets `CLAUDE_CODE_EFFORT_LEVEL` for every run of the
call (`claude plugin eval` has no effort flag) and is recorded as `suite.effort`; the gate
takes model and effort together as the model it compares (`claude-haiku-5-5@low`), so a
result at another effort can only become a new baseline.

The Claude CLI is run with `--threshold 0`: its own default perfect-score threshold
would exit nonzero for a valid imperfect measurement before Tinker's statistical gate
could assess it. Infrastructure errors still fail closed. Explicit partial reports or
runs with skipped paid graders cannot be merged or accepted, even when the process
exited successfully. The candidate must still pass the ordinary Tinker gate.

The initial case selection and requested attempts per arm are frozen from the
snapshot and recorded as `initialRunPlan`. An initial report missing or adding
selected cases or attempts is invalid even at exit zero; `with-without` requires
both arms at their requested counts. Explicitly errored attempts remain diagnostic
evidence. An initial JSON report with duplicate object keys is unreadable: the
raw file is retained, not copied into normalized results. Later adaptive or
collapse runs are separate from the initial plan;
they do not repair a missing initial sample. The gate still scores the plugin arm.

`--adaptive` then runs each case that fell short of 1.0 twice more, whether it fell
short in this run or in the accepted baseline, and merges those runs into the result,
which records `adaptive` and `mergedFrom`.
- The baseline's per-case means count only when it was measured with the same model and
  effort, the same judge and `--adaptive`: a case Opus aces is no stable case on Haiku. `--accepted` names another baseline file.
- Only the plugin arm re-runs.
- A case with an errored run is left as it is, since the result is invalid anyway.
- A case that already has three runs is not re-run.
- A case that fell short here but has fewer runs in the baseline runs again at the
  baseline's own commit until the counts match. Usually that is a baseline case perfect
  in its one run. The runs are recorded under `baselineTopUp`, for `gate` to pool.
- A set too small for a paired verdict (fewer than five baseline cases, such as heldout)
  whose cost per run passes the baseline's by more than 10% gets the same: each of its
  cases runs twice more here and again at the baseline's commit, so one costly draw on
  either side does not decide the cost verdict. It applies only when the run covers
  every baseline case of that set.
- The baseline's commit is found by the `tree` fingerprint the baseline recorded: a hash
  of the measured files, leaving out `accepted.json`, results and bytecode caches. The
  runner tries HEAD, then the last ten commits that changed `accepted.json`. With no
  match the baseline keeps its runs, and `gate` lists the case as uneven.

One unlucky run then costs a case a third of its score instead of all of it, while a
real regression still fails three times. Both sides of the comparison end with the same
number of runs for every case that fell short on either.

Every run, with `--adaptive` or without, then checks each case against a baseline
measured the same way (model and effort, judge, adaptive mode) whose fixture is
unchanged: a case whose mean fell 0.67 or more below the baseline's (`--collapse-drop`;
0 turns it off) runs again from the same snapshot until it has six runs, plugin arm only,
and the result lists it under `collapse.rechecked`. One case collapsing moves a set of
N cases by only 1/N, inside the paired bound; these runs let the gate tell a flake from
a real collapse. In the organization's edition two Haiku runs of one tree moved no case
by 0.67, so the re-runs are rare.

`gate` scores the plugin arm per set against `evals/live/accepted.json`: each case's
mean score and mean cost per run, averaged over the set's cases (a case run three times
weighs what a case run once does). A verdict needs the complete current case inventory
and the exact checkout snapshot measured by `run`. Focused, stale, and older results
without run-time provenance are `UNVERIFIED` (exit 1), not passes. In an unchanged small
set, an aggregate passes when the score is at least the accepted one minus 0.02 and cost
per run is at most 10% higher (`--score-tolerance`, `--cost-tolerance`). Exit 0 means the
gate did not detect a regression in the comparable cohort, not that the new behavior is
statistically proven equivalent.
- **Paired cases:** when a set shares at least five cases with the baseline
  (`--min-paired`; five, not eight, since the gate moved to Haiku, whose noisier runs
  failed a 7-case set on means twice where pairing found no drop) whose fixtures are
  unchanged, the verdict compares those cases one
  by one instead: it fails on score only when the 95% upper bound of the mean change is
  below zero and the mean change is below minus half the score tolerance, and on cost
  only when the 95% lower bound of the mean cost change is above zero and the change
  exceeds the cost tolerance. One flaky case moves a set mean by a whole step but stays
  inside that bound; a small slide across every case does not. The gate prints each
  set's paired change with its bound, and names cases that dropped by 0.5 or more so
  their graders get checked.
- **One collapsed case:** a shared case still 0.5 or more below its baseline over six or
  more runs (`--case-drop`, `--case-min-runs`) fails its set by itself (`FAIL: case`),
  named with both means and its run count, paired or not. With fewer runs it stays a
  listed drop, so one unlucky run still passes.
- **Fixture identity and coverage:** the `fixture-v2:` hash includes the case's files
  (including `case.yaml` and the scaffold), plus the shared fixture helpers. New or
  changed cases are listed with standalone scores, not counted as baseline comparisons.
  Below the paired threshold, a set uses only the complete unchanged baseline cohort;
  if any member of that cohort is missing, changed or unknown, the verdict is
  `UNVERIFIED`. The older YAML-only baseline hashes are recovered in memory when the
  baseline's recorded tree fingerprint matches an available Git archive and its YAML
  hash agrees. With shallow history, fetch the recorded baseline commit from the
  repository if needed; otherwise coverage remains unverified. Missing hashes do not pair.
- **Task-start fixture revision:** the rebase and pushed-branch graders now grade
  their explicit pinned move and its prerequisites. Previously the rebase grader
  rejected a pinned command, and the pushed-branch grader could accept forbidden
  commands containing global Git options or `--no-*` flags. Both case identities
  intentionally changed. The historical fixtures and results remain at the
  recorded accepted commit `66f6e2c` (tree fingerprint `e55dee61cf4dd1dc`).
  Against that baseline, 17 regression and two of three heldout fixtures remain
  comparable; the small-set heldout verdict is `UNVERIFIED`, not a pass.
  Native Git and grader-control tests cover the safety fix offline; there is no
  new live evaluation result or model efficacy claim. Do not replace the
  historical `accepted.json` just to make the new fixture identities comparable.
  **Separate baseline preparation (no measurement yet):** use an authorized,
  already signed-in Claude host only when a live run is approved and its usage
  fits the available plan. Pin the released commit and confirm the complete
  25-case inventory (21 regression, 4 heldout). Keep the historical file and its
  commit unchanged. Choose a new absolute baseline path outside the checkout,
  not existing and not `evals/live/accepted.json`. To retain the historical model,
  judge and adaptive mode, the planned full invocation is:

  ```text
  python scripts/eval_live.py run --host claude --model claude-haiku-5-5 --judge-model claude-haiku-5-5 --adaptive --accepted <new-baseline-path>
  python scripts/eval_live.py gate --result <actual-result-path> --accepted <new-baseline-path>
  ```

  These are the historical benchmark settings, not the model choice for a code
  reviewer. A different model or reasoning effort needs its own separate record.
  A missing new baseline is expected; inspect actual scores, run counts, error
  and auxiliary evidence, measured commit/tree, case inventory and host/model
  settings. Do not accept partial or invalid results. Only after a complete,
  reviewed measurement, repeat the second command with `--accept` to create the
  separate record. The original default `learn` gate is still unverified until
  an explicitly chosen measured baseline replaces its comparator; do not lower
  the thresholds, substitute synthetic scores or claim a cross-version gain.
- **Invalid evidence:** a result with errored or unstarted runs, a failed process or
  timeout, or malformed scores or costs is invalid (exit 2) and cannot be accepted.
  Retained results and existing baseline files must decode as objects with unique
  field names; duplicate fields or unreadable records cannot produce a verdict. An unreadable,
  duplicate-key or non-object optional baseline is not used to plan reruns.
  A launched adaptive, baseline or collapse rerun must exit successfully and return
  all its requested valid runs. Failed reruns stay in `auxiliaryAttempts` with their
  actual process status; their reported spend is retained, but scores are not merged.
- **Another model, judge or mode:** a result from another model, another judge or
  another adaptive mode than the baseline never passes, since each moves scores without
  any edit. It can only be accepted, which replaces the baseline. A baseline that names
  no judge was graded by the CLI's `haiku` alias.
- **Pooled baseline runs:** the gate pools a result's `baselineTopUp` runs into that
  case's baseline mean, and moves the set's mean by the change. A finite weighted
  mean is retained even if its intermediate float sum overflows. If the final
  iteratively rounded set cost is nonfinite or negative, the gate retries from
  the original recorded set cost with unrounded case-mean changes, rounding once.
  A cost still invalid after that is refused; missing historical precision is not
  reconstructed. The gate prints which cases it pooled.
- **Uneven runs:** the gate lists a case that still fell short on one side and ran a
  different number of times on each, such as one whose baseline commit was not found.
  Its mean over fewer runs is the weaker estimate, so measure it to the same count
  before trusting a verdict it decides.
- **Accepting:** `--accept` requires the full current suite and the successful run's
  own snapshot metadata. It replaces the baseline with coherent per-set and per-case
  scores, costs and counts, versioned fixture identities, model, judge, mode, source
  commit and tree fingerprint. It cannot mix results from a focused run into the old
  baseline. Commit `accepted.json` with the change it measured, so the commit that
  holds it also holds the measured tree.

Without a baseline, `gate` reports `no baseline` and only `--accept` succeeds. The first
baseline is the user's call, from a full, reviewed run (`run --adaptive` with no
filter, then `gate --accept`); it was recorded at `c3f20ef`. Keep `--adaptive` when
learn passes measure against it: the gate compares like with like.

Writing cases: a case meant to measure a change must fall short on the base branch
before the change (red first); one that passes there too is only a regression guard,
worth its runs for behavior a later edit could break. Grade a fact the answer must
state with a `regex` grader and keep an `llm` judge to one or two facts. A judge that
fails answers meeting every clause is noise: replace it with discriminating patterns,
checked offline against the grader evidence stored in past results. A case that edits
code can outlast the 300-second default; give it `timeout_seconds: 600` under
`execution`.

For an optional research comparison of **ordinary code-review quality**, keep the
measures separate from the live workflow gate. Use paired, synthetic functional
fixtures with a known defect and a corresponding correct case. Establish the
expected behavior independently before measuring (a focused test should fail
on the defective version and pass on the correct one). Keep the answer evidence
out of the reviewer's input. Match the source, model, effort, supplied context
and trial budget where possible; report actual cost and unequal budgets.

Count a distinct confirmed defect only when the finding explains the same
failure, trigger and consequence, not merely the same file or line. Report
known defects found and missed separately from confirmed false alarms on the
verified correct controls (claims contradicted by the checked behavior),
unconfirmed findings, and incomplete runs. A merged change, a clean review or
green CI alone does not establish a correct control.
If its label proves wrong, disclose the changed label and reassess on sufficient
valid controls; call the affected comparison inconclusive when it is not
supported. Do not claim that more comments, blockers or repeated passes prove
better review quality. For example, an
[external December 2026 review study](https://github.com/garrytan/g-harness-evals/blob/9d426e833c46933048bade7deec278f76990fad0/docs/benchmarks/2026-12-review-proven-bugs/report.md)
had to reclassify 25 of 48 nominally correct controls after confirming actual
defects; its planned false-alarm comparison was therefore inconclusive. These
are guidance for designing and interpreting a future study. The optional
[offline trial](local/README.md#prepare-a-blinded-review-trial) prepares four
synthetic packets and summarizes manual judgments. It does not run reviewers,
change the gate or demonstrate performance on the external benchmark.
For a comparison across multiple tasks, the [paired review cases](local/README.md#paired-review-cases)
cover money, Unicode, SQLite and single-use iterables.

Cost and usage: every agent run is a full Claude session on your own account, sharing
one rate limit. A call that starts more than 20 agent runs first reads the five-hour
window with one Haiku turn and refuses when the runs will not fit, at
`--percent-per-run` of the window each: 0.05% on a Haiku model (measured Opus runs used
about 0.2-0.6%; that scaled by the ~44x cost ratio and rounded up, not yet measured) and
0.4% on any other; it also
refuses when the usage cannot be read. `--adaptive` checks again before more than 20
re-runs. `--percent-per-run` must be a finite positive estimate and the total estimate
must be representable; this usage-window check is heuristic, not a cost cap.
`--force` skips the check, not numeric validation. A run that hits the usage limit still costs what it spent
and is invalid. Narrow a run with `--case`, `--tag` or `--runs 1` while iterating.

Requirements and limits: `claude` and `git` on PATH, and bash for the scaffolds (on
Windows Git Bash, which the runner puts first on PATH; WSL's `bash` cannot run them).
On Windows the eval runner cannot sandbox shell tools, so cases allow only Read, Grep,
Glob, Write, Edit, Skill and Agent, and prompts state that shell commands are
unavailable. Behavior that needs a shell (running gates, fetching, rebasing) is graded
by what the agent plans and reports, not by executing it. The package tests in
`tests/test_eval_live.py` use a fake `claude` and build every scaffold; they never run
a model.

## Live evals on Codex and Antigravity

The same cases run headless on another host, one run at a time:

```text
python scripts/eval_live.py run --host codex [--case GLOB] [--tag TAG ...] [--runs N]
                                [--model M] [--effort E] [--timeout S] [--judge-model ID]
python scripts/eval_live.py run --host agy   [--case GLOB] [--tag TAG ...] [--runs N]
                                [--timeout S] [--judge-model ID]
python scripts/eval_live.py gate --result evals/live/results/<runId>.json [--accept]
```

[`scripts/eval_hosts.py`](../scripts/eval_hosts.py) is the runner. It takes the same
snapshot and the same `setup.sh` workspace as the Claude Code path. Then it runs
`codex exec` or `agy -p` with the case's prompt in that workspace, which holds the
charter's `AGENTS.md` and `.agents/`. The full Codex command is
`codex exec --ignore-user-config --skip-git-repo-check -s workspace-write
-c approval_policy=never --json -o answer.txt --ephemeral`, plus
`-c windows.sandbox=elevated` on Windows. It passes `-m` and
`-c model_reasoning_effort` only when given; with no `--model` the result records
`provider-default`. The agy command is
`agy -p --output-format stream-json --mode accept-edits --log-file agy.log`, pinned to
`--model gemini-4-hydrogen-xhigh --effort xhigh` (Gemini 4 Hydrogen, XHigh). It omits
`--disable-slash-commands`, which per the CLI's help also turns off skill expansion
for every case. So front-door-question's `/tinker:tinker` may expand the installed
plugin rather than the snapshot's skill (not verified). On `--timeout` (900 s) or
terminal interruption, POSIX kills the run's own process group and Windows requests
tree termination. Detached descendants, an already-reaped leader and forced
launcher death are not covered by this best-effort cleanup; after any native
timeout, remaining calls are not run.

Each run keeps these files in `<temp>/tinker_eval_<runId>/runs/<case>-<n>/`: the
prompt, the raw event stream, `stderr.txt`, the answer, the workspace,
`changes.json` (the files it created or changed), and `process.json` (native exit
status and timeout, also used for offline regrading). The result JSON records the
host, its CLI version, the model, the effort and the observed process status for
each run. It also keeps each run's tokens, because neither
host reports cost. `--adaptive` and `--ablation with-without` stay Claude-only.

A native gate requires one recognized version line from a successful `--version`
probe. It only compares runs with a baseline from the same CLI version. Missing or
ambiguous version evidence cannot pass or be accepted; a full result with a
different known version can only be accepted explicitly as a new baseline. Native
results cannot contain Claude-only baseline top-ups. Native hosts do not
automatically repeat suspicious cases: a comparable drop of at least 0.67 that meets `--case-drop` but
has too few runs (six required by default) makes a potential pass unverified.
Re-run the complete suite at the same model, effort and judge with `--runs 6` (or
the configured `--case-min-runs`) before trusting the gate or replacing the baseline.

Native local graders use one bounded capture of regular workspace files per pre/post
state, not repeated live reads. Links, reparse points, multiply-linked files, special
files, unsafe targets and exceeded evidence budgets invalidate the run before judging.
The local `workspace.json` v1 receipt binds the before and after file hashes, diff, and
native output artifacts; regrading verifies the receipt against the workspace and saved
files, using the original diff path strings. The runner also compares the measured tree and
rendered scaffolds before and after each native invocation and stops further calls on an
invalid control or invalid evidence. Old runs without that receipt are diagnostic
only, not eligible for native baseline acceptance. The receipt is a local consistency
check, not authenticated evidence or a guarantee of adversarial isolation: the host may
be able to modify other files in its temporary sandbox and observations are not atomic
against independent writers. A user setup containing unverifiable links is explicitly
refused rather than silently fingerprinted as a verified setup.


A run counts only when its native process exits zero without timing out and its
host-specific completion evidence is present:

- **Codex:** `turn.completed` with no `turn.failed`, and a non-empty `-o` answer.
- **agy:** a `result` event with status `SUCCESS` and a non-empty answer, and no
  `denied_actions`. A print-mode run that stops on a permission request still reports
  `SUCCESS`.

Anything else or a grader that cannot decide is an error, and the gate reads the
result as INVALID. In that case the native `run` wrapper exits nonzero and keeps the
receipt; no model judge is called for a failed or timed-out run. Older run folders have
no `process.json`; their exit status is not independently known and cannot gate a release.

Grading is local, after the run:

| Grader | Codex | agy |
| --- | --- | --- |
| `regex`, `file_exists` | the answer (its last message), the trace or a workspace file | same |
| `tool_used` Write / Edit | the file diff: a new file is a Write, a changed or deleted one an Edit | same |
| `tool_used` Read | n/a (it reads through its shell) | `read_file` / `view_file` events |
| `tool_used` Agent | n/a | `invoke_subagent` events |
| `tool_used` Skill | n/a | n/a |
| `llm` | the pinned `--judge-model` through `claude -p`, three votes, majority | same |

- **n/a graders:** an n/a grader is left out of the score, never counted as a pass or
  as 0 calls. A case whose every grader is n/a is an error.
- **The judge:** the `llm` judge is the same model as Claude Code's, but with this
  script's prompt, so it is not the same judge.
- **Codex restrictions:** Codex restricts tools by sandbox mode, not by a tool list.
  A case's allowed tools do not bind it: it has a shell, and it can read the graders in
  the snapshot's `evals/`. The public `heldout` label means fixtures reserved for
  comparison, not a blinded test against unpublished cases.

The gate compares a result only with the same host's baseline,
`evals/live/accepted-<host>.json`. It refuses `accepted.json` and any baseline from
another host. These hosts do not report agent cost, so cost is not gated; compare the
reported agent tokens instead. The gate separately reports the cost returned by the
optional Claude judge. The first baseline on each host is the user's call, like the
Claude one.

Neither host runs isolated. No switch drops the user's own setup without moving the CLI's
home, which holds its sign-in, so a run measures the snapshot together with that setup:

- **agy:** its plugins, including an installed Tinker, whose instructions sit beside the
  snapshot's and whose pre-tool hook refused every `run_command` in the smoke runs (`agy`
  read its `{}` as a deny; a reinstalled gate answers `allow` when it has no objection). Also
  its skills, its global `GEMINI.md`, `~/.agents/skills` and the desktop app's shared
  permission grants.
- **Codex:** `--ignore-user-config` drops only `config.toml`. Its home's `AGENTS.md` and
  `skills` and `~/.agents/skills` still load.

Each result records what was present as `userSetup`, one content hash per entry. The
permission grants are not recorded. The run and the gate say the run was not isolated.
A result whose `userSetup` differs from its baseline's cannot pass, as with another
model. Which entries a host actually read is not verified.

Not comparable across hosts: scores, turns (Codex counts completed items, agy finished
answer steps), the prompt's `/tinker:tinker` command (plain text outside Claude Code),
and the user's setup.
`tests/test_eval_hosts.py` covers parsing, grading, the judge and the gate with recorded
runs in `tests/fixtures/eval_hosts/` and a fake judge, with no model calls.

### Immutable-anchor drift advisory

Repeated small changes can stay within a rolling tolerance yet accumulate a material
loss relative to an earlier accepted point. The separate read-only advisory compares
raw per-case means against both the rolling accepted record and an explicitly chosen
Git commit containing an accepted record:

```sh
python scripts/eval_drift.py --anchor-commit FULL_COMMIT --result path/to/result.json
```

For legacy records containing abbreviated measured commit IDs, provide the full
verified commit using `--anchor-measured-commit` or `--rolling-measured-commit`.
Missing objects, dirty or unmatched measured snapshots, incompatible model/effort,
judge, adaptive mode or setup, and missing or changed protected fixtures give
`UNVERIFIED` (exit 2). The written anchor is never advanced automatically.
The protected cohort is frozen at the specified anchor commit; historical measured
fixtures already changed there and cases not yet measured there are listed separately,
never dropped based on candidate outcomes. New rolling or candidate cases cannot mask
a decline in the protected cohort.

`DRIFT` (exit 1) flags a raw score decline greater than 0.02, a Claude cost increase
greater than 10%, or a case decline of at least 0.5 over six or more current runs.
Native host cost is not compared. Unequal run counts are reported; these tolerances
are descriptive, not statistical confidence bounds. Historical accepted scores and costs
may have been rounded; the advisory compares recorded per-case values rather than
reconstructing unavailable raw historical runs. The report identifies the measured
commits and hashes of the record bytes used. `NO_ALERT` (exit 0) means no
such alert in these records, not a release gate pass or verified provider billing.
The advisory does not authenticate result JSON, run models, pool top-ups, update
baselines, or alter evaluation policy.

## Optional coordination study

For a research comparison of team workflows, distinguish successful standalone
work from a successful combined result. Freeze a consumer-facing check for
each shared assumption under study (for example units, a default, or ordering).
Run the same check on the common base, each standalone change and the combined
result with the same inputs and environment. Count a merge-only regression
only when that check passed on the base and both standalone changes and failed
on the combination. Report standalone failures, checks that only apply after
combination, missing evidence and textual merge conflicts separately.

For example, one fictional shop change includes a 20-cent packaging charge in
the displayed total of a 125-cent item; the other adds item count to an export
whose merchandise subtotal must exclude packaging. The changes touch different
files and pass separately, but the combined export gives 145 rather than
125 cents if it reads the displayed price. Check that the export still uses the
merchandise price and that the display still includes packaging. Keep these
changes ordered around their shared contract as in
[Slices](../policies/workspace.md#slices); this example does not make them
eligible for parallel work. [STaLe's controlled interference study](https://arxiv.org/abs/2609.25396v1)
shows why constructed failures do not estimate real-world prevalence.
[AsynCodeBench](https://arxiv.org/abs/2609.32662v1) illustrates how whole-task
test scores and individual dependency checks can diverge. This is optional
research guidance, not a workflow change or evidence of Tinker performance.
