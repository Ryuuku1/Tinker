# Evidence

Choose evidence proportional to the claim. Record command, working directory,
revision or relevant file/diff fingerprint, exit status and concise result when
running checks. Keep the raw result in the native session or a local task record
when continuation needs it; redact secrets before copying output.

Claude's log trimming saves full streams in a randomly named temporary directory
with private creation permissions on POSIX; the Windows temporary directory's
access controls depend on the host. If storage fails, keep the original tool
output. Saved logs can contain raw sensitive data and persist for inspection:
do not share them unredacted, and remove them when no longer needed.

## Check receipts and final handoff

For each material check (including a failing baseline or retry), put these fields
in the **final answer**, not only in the session or checkpoint:

- **Command** (with secrets redacted); **cwd**; **revision/fingerprint** of the
  actual checked source; **exit status** (observed integer, `not-run` or `unknown`);
  **result** (observed counts, failures, skips and scope, or reason unavailable).

One compact line per check is enough: `Command: … | cwd: … | revision/fingerprint: … | exit status: … | result: …`.
Group identical source identities once if unambiguous. For dirty source, HEAD
alone does not identify what was tested: include the tracked diff fingerprint
and explicitly fingerprint relevant untracked files. Do not copy the revision
of Tinker when the check ran against another repository. If a value cannot be
established, report it as `not-verified` or `unknown`, never omit or invent it.
A skipped/unavailable check must still have a row, with its planned command and
reason; do not make up a numeric exit status. An observed process exit of zero
still does not establish that the check ran any tests.

## Before every native check

Treat source capture and the check as a pair, in this order, for **each** run:

1. Immediately before executing the native command, capture the source actually
   about to be tested. For a regression, do this **after adding the new test but
   before the fix**, and again after the fix before the green run. Record relevant
   untracked source/test files explicitly; a dirty pre-fix state is not just HEAD.
2. Preserve that snapshot in the native session (or an authorized evidence file).
   Run the actual check directly via the native host, not through an evidence
   helper. Capture its observed exit status and summary before a filter or later
   command can obscure them.
3. Pair that exact pre-run snapshot with its observed result. Repeat from step 1
   for each check or retry. A post-run hash or the next run's snapshot cannot be
   substituted for missing pre-run evidence. If the check itself changes tested
   source, take an additional snapshot afterward, retain both, and rerun against
   the final source when needed.

The read-only [check evidence helper](../scripts/check_evidence.py) is available
from the Tinker root in project and installed modes. A standalone call to
`python scripts/check_evidence.py snapshot --cwd "<product cwd>" --file "<new test path>"`
records HEAD, SHA-256 of the tracked diff, whether untracked files exist, and
explicit source/test file SHA-256s. Use one `--file` for each relevant untracked or
non-Git file; omit `--file` when none are relevant. Retain the JSON printed in the
native tool output; saving it in an evidence file outside the product is optional.
It uses the checkout containing `--cwd`, not inherited Git repository/index
overrides. If the check itself redirects Git to different source, capture that
source separately. The diff uses the captured full HEAD object ID, and the helper
rejects an observed HEAD change or loss before capture finishes. This is not an
atomic filesystem snapshot; capture and test in a stable checkout. It leaves the
tracked diff unverified when index flags can
hide changes (skip-worktree or assume-unchanged). Fingerprint relevant files
explicitly in that case, as well as ignored files and internal changes of dirty
submodules when relevant. Do not lose earlier snapshots when taking new ones.

The native stdout plus the directly observed process status and summary are enough
for the final answer. If formatting a receipt is useful, run
`python scripts/check_evidence.py receipt --snapshot-json "<prior snapshot JSON>" --command "<actual command>" --exit-status <observed status> --result "<observed summary>"`
(or `--snapshot-file "<snapshot.json>"` instead of `--snapshot-json`). The supplied
command is data, never executed; the helper cannot approve actions, infer a
passing suite, attest the supplied status or enforce generated text. Redact secrets
from both command and result before supplying them, and keep any raw sensitive
output in the native session. Its own exit status describes formatting only.

In restricted/headless sessions use separate, permitted calls: e.g. the available
Python interpreter, the helper's absolute path and an explicit `--cwd`. No shell
pipeline, combined `cd` + command, shell variable, redirect, access to a saved tool
output or evidence-file write is required. If the helper is unavailable, attempt
native read-only identity capture before the test (e.g. `git -C "<product cwd>" rev-parse HEAD`
and the tracked diff plus explicit new-file fingerprints if supported). Do not
circumvent a denial; report exactly what could not be captured and why, with
`not-verified` as appropriate. Do not defer the attempt until after the edit.
Use `not-run` or `unknown` if the check's exit status is unavailable, with the
reason in the result. The helper is optional when native evidence already
supplies the fields; the pre-check capture and final handoff contract are not.
Before answering, compare every final check row with its corresponding native
evidence; restore missing fields if recorded, otherwise label them unavailable.

- Code: inspect actual changed files and run checks appropriate to changed behavior.
- Defect: observed symptom, root-cause evidence and regression proof; label unproven
  hypotheses. Show a failing reproduction before a fix when feasible.
- Review: scope, comparison base, inspected final content, finding location,
  consequence and evidence. No findings means no findings in that scope, not proof
  of correctness. An edit to reviewed content invalidates that part of the review.
- Research: repository references or current primary sources, with uncertainty
  separated from fact. Do not fabricate browsing, citations or graph queries.
- Product/design: concrete acceptance examples and usable flows or artifacts;
  distinguish observed behavior from recommendations and untested mockups.
- Documentation/delivery: inspectable artifacts and source-backed instructions;
  clearly separate prepared, executed and published outcomes.
- Team contribution: actual native helper identity, returned evidence and its
  inspected scope. An assignment, timeout or Lead role switch is not a review.

An exit code of zero is insufficient when no tests were discovered. Build success
does not imply tests ran. Skipped, crashed, timed-out and unavailable checks stay
visible; inspect both process status and test-runner summary. Never filter away
failure or skipped-test totals. After changing tested behavior, rerun affected
checks. A pre-existing failure is still a failure, with attribution if established.
For CI claims, inspect the current workflow, trigger and tested revision; distinguish
checks configured to run, checks required by repository rules and observed results.
CI success covers only its executed scope, not unrun local or application checks.
Delivery claims need observed evidence matching the deployed revision or artifact
to the environment. Inaccessible operational checks remain `not-verified`; provide
scoped verification steps for someone with access without sending them unasked.
Call a failure flaky only with matching failure/history evidence. A retry needs
authorization if it writes remote state; retain the original failure and retry result.
Trimming noisy output such as banners, progress lines and out-of-scope warnings
must keep actionable errors, failure blocks, stack traces and totals, and state
what was trimmed. Review reading may skip lockfile content only where
[tool guidance](tools.md) allows; never omit a lockfile from the change inventory.

Use `succeeded`, `failed`, `partial`, `skipped`, `blocked` or `not-verified` when a
status helps. `succeeded` applies only to demonstrated scope. A task can be partial
while its completed checks passed. Missing evidence is `not-verified`.
Do not infer elapsed time, token usage or reductions from character counts.
Provider-reported usage may be quoted with its measurement scope.

The final answer owns all material failures and limitations. Native traces,
observed artifacts and explicit unknowns provide observability without a status
engine or private reasoning transcript.
