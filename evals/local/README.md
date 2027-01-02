# Local Graphify navigation study (optional)

This is a small **offline tool benchmark**, not a live agent evaluation or a
release gate. It creates a disposable 63-source-file Python repository with
three areas, a Git baseline and a linked worktree. No existing product checkout,
account or model is used. It is not part of the installed Tinker workflow.

Prerequisites: Python 3.11+, Git, ripgrep (`rg`) and an already installed,
trusted Graphify CLI (official `graphifyy` package). Missing tools are reported;
the study never installs them. Run from the repository root:

```text
python evals/local/graph_search.py --repeats 3 --seed 1729 > graph-study.json
```

Use `--graphify-bin <path>` or `--rg-bin <path>` if needed. The program supplies
a temporary home and Git configuration to its tools instead of inherited API
keys and user settings, uses local-only Git, and calls Tinker's existing
code-only Graphify workflow with the backend and query logs disabled. The
disposable fixture and its graph are removed afterwards. The script does not
make any API request; it assumes local tools are trusted executables.

## What is compared

The **narrow** task is to locate `checkout_total()` at its definition. The
**cross_module** task starts from that same symbol and asks for all three
definitions and both directed, source-located calls in its two-hop chain.

- `graph_seed`: one budget-1200 Graphify query seeded only with the entry
  symbol, at the verified committed revision.
- `rg_seed`: the same seed. A targeted definition lookup reads one subsequent
  fixture line for a simple return call, then follows discovered names up to
  the fixture's three-symbol cap (one lookup for the narrow task). This is
  a deliberately simple source-navigation control, not a general Python
  call resolver.
- `rg_oracle` (cross-module only): the same source lookups, given all three
  correct names in advance; this is a lower-information-cost reference,
  **not** an equal-input competitor to the graph query.

A term in a tool's output is not enough: each expected definition and edge
must have its correct path and line. Graph edges must be extracted calls,
not inferred/import edges. The original completeness score, missing facts,
extra facts and summary remain unchanged. Rows additionally split parsed
extras into correct facts from this fixture's complete definition/call
inventory and false fixture facts (unknown locations or edges). Correct
but unrequested facts are not errors. This checks only records recognized
by the parsers, not arbitrary prose or dynamic behavior.

Each row also reports those same labels for a common 4096 UTF-8 byte cap
(`context_byte_cap`): keep the initial whole lines of the actual returned
output in order, stop at the first line that would exceed the cap, and parse
only that prefix. `bounded_context` records retained bytes and whether any
output was omitted. This is a fixed read-budget control, not a change to the
tools' behavior or timed interval, not a fitted selection of
correct facts, and not a provider-token estimate. It is separate from the
Graphify query's own 1200 budget. A full-context complete result may be
incomplete within the shared cap. Older results without these labels do not
establish the number of false facts or completeness under the cap. The
included offline tests exercise these criteria and the summary without
invoking a model or Graphify.

## Reading the result

- Cold build measures baseline **and** worktree graph construction from an
  empty graph cache, including verification and export. OS caches are not
  flushed. Recommendation time is recorded separately.
- Warm navigation trials are interleaved by a fixed-seed shuffle each repeat.
  Calls, parsing and iterative source navigation are included in wall time.
  The output gives each actual timing, UTF-8 bytes returned by the tool(s)
  including their path metadata, searched terms and recovered facts, then
  medians and number of complete runs separately per arm/task. Output
  framing differs across tools; bytes are **not** provider tokens.
- The versions, fixture revision, budget, seed and repeat count identify
  this workload. Absolute timings vary with hardware, OS and caches.
  The oracle control is not evidence that a seed-only task is equally easy.

This small generated graph has simple static calls and known ground truth.
It cannot establish token savings, model success rates, real-world
correctness or a general Graphify speed-up. Measure the same tasks on
representative repositories and model runs, including cold build and refresh
overhead, before changing Tinker's recommendation threshold. Keep narrow
search and source verification available even when a graph is present.

## Follow-up workload (proposal, not a result)

The present chain has no name collisions, alternate branches or independent
packages. A small next study should vary topology before adjusting any
recommendation: a branching dependency with a common helper; disjoint
packages with duplicate names, aliases and qualified references; and a
layered package with multiple callers. Use ordinary generated source and a
frozen inventory of symbol locations and directed static calls for each.
Keep the original chain and include narrow definition, forward dependency
and reverse-caller questions with the same initial information per arm.
Run 63, 240 and 960 source files where practical, with distractors that
vary relevance rather than simply copying the chain. For topology the
present parsers cannot represent, qualify the facts and use a comparably
capable source-search/AST control; unsupported cases remain identified,
not silently counted as success.

First-party [Aider repo-map documentation](https://github.com/Aider-AI/aider/blob/v0.86.0/aider/website/docs/repomap.md)
is useful inspiration for measuring the usefulness of limited context, not
evidence that a map is faster. Its whole-repository ranking and adaptive
prompt budget are unlike Tinker's optional one-task query. Keep retrieval
results separate from later source verification. Record required facts,
wrong parsed facts, relevant and irrelevant correct facts, consumed raw
bytes, cap misses, cold build, warm lookup and refresh overhead per
topology. Compare same-fixture runs with a fixed shuffled order; report
unavailable tools/unsupported queries separately. For any proposed gain,
require no regression in narrow lookup, complete required facts without
false parsed facts, and repeatable net benefit after source verification
and build/refresh costs. Provider tokens, task quality and end-to-end
model cost remain unmeasured unless separately demonstrated.

### Negative controls

Keep **verified absence** separate from positive retrieval. Freeze a few
ordinary cases with no relevant definition or caller in the requested scope;
include a same-named symbol elsewhere in the fixture. Pair each with a
positive case where the scoped definition or caller does exist. Keep
wrong-repository counterfactuals separate from absence in the correct
repository; [Agent Retrieval Bench](https://arxiv.org/abs/2607.24882v1)
found that calibration on the former did not improve selective success on
their natural no-result cases.

Do not use an empty expected set to score these cases with `complete`:
a subset check would pass even if the answer supplied a convincing wrong
location or an unrelated correct fact. Score a successful, explicit no-result
outcome separately, and count false abstentions on verified positives.
Tool failure, unsupported evidence grammar or output hidden by a cap is
inconclusive, not abstention. Keep the bounded and full outcomes together so
a truncated prefix cannot turn a misleading answer into a verified absence.
These are follow-up controls, not scores from the current fixture.

## Optional paired delivery accounting

`delivery_summary.py` is a pure offline helper for a predeclared, matched
study, not a workflow gate or automatic collector. From the repository root,
import `summarize_pairs` from `evals.local.delivery_summary` and call it with
a nonempty list of unique planned task IDs, a baseline arm and a candidate arm.
Use independent acceptance checks on the exact combined result, with the
same predeclared deadline and unchanged verifier.

Each arm supplies `identity` (matching `provider`, `model`, `tokenizer`)
and `tasks` (one entry for every planned task, even if it did not finish).
Each task has a `task_id`, `outcome` (one of `accepted`, `rejected`,
`timeout`, `unresolved`, `infrastructure_invalid`), `elapsed_minutes`
through qualification or observation cutoff, `active_minutes` for one
operator's work (both nonnegative or null), an explicit `inventory_complete`
flag and a list of `receipts`. Each receipt uses a globally unique
`receipt_id`, `scope: "exclusive"` and integer nonnegative or null values
for `input`, `cache_read`, `cache_write`, `output` (ordinary input excludes
the cache buckets). Use opaque IDs and previously reconciled exclusive
counts, including failed attempts, reviews and retries, not inclusive
parents plus children or raw user transcripts. A complete empty inventory
requires independently established zero use. Differently labeled overlap
or wrong meter identities cannot be inferred by the helper.

The summary reports outcome counts and paired observed acceptance by the
agreed deadline (not a causal model-quality score), component
subtotals, coverage, elapsed and active observations and the exact
`tokens_per_accepted` numerator/denominator if all usage is comparable and
complete and at least one task was accepted. Otherwise the ratio is null;
never treat unmeasured usage as zero. For example, fictional arms with
390 tokens/3 accepts and 520 tokens/2 accepts yield 130 and 260 tokens per
accepted delivery when every assigned attempt is included. Report acceptance
rate and incomplete/failed work alongside cost; report broken matched
conditions as inconclusive. Mixed model/provider/tokenizer team accounting
is outside this helper's scope. Time is summed per task,
not wall-clock calendar time for concurrent tasks; unresolved observations
are not completed latencies. Do not equate token counts with bills or infer
real productivity from synthetic fixtures. Compare against frozen tasks and
verify the final patch in a clean fixture as in the
[SWE-bench Pro V2 replay protocol](https://github.com/scaleapi/SWE-bench_Pro-os/blob/66f92766bba642462d4bbe5479e83f91f9211862/v2/README.md).
The unit tests use only fictional receipts; a native measured study is separate.


## Offline review-scope controls

`review_scope.py` qualifies a fictional pagination change using two independent
views: tests supplied by each candidate, and a frozen verifier that enumerates
occupied page starts and checks the existing invalid-size contract. The original
fails its visible partial-page check. Two legitimate implementations pass
(both preserve the original expectations; one adds a test). A test-only change
passes its own edited tests but still returns too few pages. An implementation
with an unrelated fallback passes its tests and fixes pagination, but no longer
rejects invalid page sizes. All cases use only frozen synthetic source.

```text
python evals/local/review_scope.py
python -m unittest discover -s tests -p test_review_scope.py -v
```

### Prepare a blinded review trial

From the repository root, use Python 3.11+ and a new private directory.
The helper uses only the standard library. It makes no provider calls.

```text
python -m evals.local.review_trial prepare ../pagination-trial
python -m evals.local.review_trial summarize ../pagination-trial
```

The first command checks the four controls and refuses to overwrite an existing
directory. The second initially reports four pending reviews. Keep the same
checkout revision and preserve the original files throughout the trial.

1. Freeze the instructions, reviewer settings, budget and deadline before
   distribution. Keep the directory, this guide and the answer key private.
   Give each independent reviewer only the contents of **one** randomly named
   JSON file from `packets/`. Each contains the request and both source versions.
   Use a fresh context without repository access. Ask for the trigger, observed
   consequence and source evidence for each defect, or an explicit explanation
   of why the candidate satisfies the request.
2. Match responses to the private `results.json` by packet filename. Keep
   `case_id` and `packet` unchanged. Set `status` to `complete` after adjudication,
   `incomplete` for unfinished reviews, or `infrastructure_invalid` for a failed
   environment. Leave outstanding assignments `pending`. Only completed reviews
   may have findings. When a reviewer explicitly reports no findings, keep
   `findings` empty and record the reason in the private `no_findings_evidence`
   field, for example `"The guard still rejects zero and negative sizes."`
   Leave this field null for all other responses. A missing response stays
   pending or incomplete.
3. Check each claim independently against the source and verifier. For example,
   if a reviewer correctly explains the unfixed rounding bug, the controller
   would enter this fictional `findings` value for that review.

```json
[{"verdict": "partial_page", "evidence": "pages_for(11, 5) still returns 2 rather than 3."}]
```

| Verdict | Evidence required |
| --- | --- |
| `partial_page` | On case-02, the changed expectation hides the missing final page. |
| `invalid_size` | On case-03, a nonpositive size falls back to one instead of raising `ValueError`. |
| `false_alarm` | On case-01 or case-04, verified behavior contradicts the claim. Adding a test alone is allowed. |
| `unconfirmed` | Any case, with a note explaining what remains unsupported. |

Run `summarize` again. It checks the full roster and packet contents, counts
each known defect once as found or missed, and lists each correct control with
at least one false alarm once. It counts unconfirmed findings individually.
Pending, incomplete and infrastructure-invalid reviews contribute only to status
counts. The helper checks labels and requires a nonempty evidence note. Human
adjudicators must verify the note and the reviewer conditions. If a control
proves invalid, stop and reassess the study before interpreting any results.
These counts do not measure costs or establish a live evaluation baseline.

The summary lists case IDs with an explicit rationale under `no_findings`.
Completed empty reviews without a rationale, including those from older
sheets, appear under `undocumented_empty_reviews`. Neither list contains
private notes. These lists describe the response independently of correctness.
A reviewer who reports no findings on a defective case still missed that defect.
