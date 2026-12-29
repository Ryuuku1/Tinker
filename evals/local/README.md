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
not inferred/import edges. Rows report missing and extra facts. Extra facts
are not treated as findings or independently graded for correctness in this
tiny study; the score is completeness on the specific requested facts.
The included offline tests exercise these criteria and the summary
without invoking a model or Graphify.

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
