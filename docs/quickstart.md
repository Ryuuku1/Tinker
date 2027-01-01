# Tinker quickstart

Try one small, local fix in a coding host you already use. The goal is a corrected
result you can verify, not an installed plugin or a live evaluation baseline.
Five minutes is a target to measure after setup, not a measured result.

## 1. Check your setup

Start with Git, a Tinker checkout and one already-signed-in host. See the
[prerequisites and checkout steps](../README.md#set-up) if you need them. Use
Python 3.11 for this walkthrough. The [expanded package test run](https://github.com/Ryuuku1/Tinker/actions/runs/53181617550)
failed on Python 3.15; that run does not establish 3.15 compatibility.

From the Tinker checkout, run `python scripts/tinker.py status` (`python3` on
macOS and Linux). This is a local preflight and does not invoke a model. You do
not need optional skills, a graph, or a browser plugin for this example.

## 2. Create the fictional example

In a new disposable folder outside the Tinker checkout, save these two files.
Use only this folder as the product target. It needs no remote, real data or
dependencies.

`packing.py`

```python
def boxes_for(items):
    return items // 4
```

`test_packing.py`

```python
import unittest

from packing import boxes_for


class PackingTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(boxes_for(0), 0)

    def test_exact_box(self):
        self.assertEqual(boxes_for(4), 1)

    def test_partial_box(self):
        self.assertEqual(boxes_for(5), 2)
```

## 3. Open one host and try it

Use the existing [project-mode instructions](../README.md#3-choose-how-to-run-it).
Keep the Tinker checkout separate from the disposable example folder.

| Host | Where to check that Tinker loaded |
| --- | --- |
| [Claude Code](providers.md#claude-code) | Open the checkout in project mode and use `/tinker:tinker help` once the skill is visible. |
| [Codex](providers.md#codex) | Open the checkout as a project and inspect its skills; use `tinker help` in that chat. |
| [Antigravity](providers.md#antigravity) | Open the checkout as an active project, inspect its rule and skills in Customizations, then use `tinker help` in that chat. |

**Installed** means the host reports registration, if you chose to install it.
**Loaded** means the intended workspace shows Tinker's instructions or skill
and the front door responds. Neither verifies the task, hooks or permissions.
**Verified for this task** means the actual check ran on the stated source.
If the skill is missing or the folder is inaccessible, use the host's normal
workspace controls and [verification guide](providers.md#evidence-status);
don't call an ordinary host reply a Tinker run.

In your Tinker chat, replace the folder placeholder with the example's actual
path. Use `python3` in place of `python` if that was your preflight command.

> In `<absolute path to the disposable folder>`, investigate why five items
> return one box instead of two. Run `python -m unittest -v` there before
> changing anything, fix only `packing.py`, then rerun the same check. Leave
> the tests unchanged. Don't commit, push or use another repository.

## 4. Check the handoff

The expected baseline is one failure out of three tests; after the fix, expect
three passing tests. These are expected results, not a recorded run. Look for
the cause, the one-file change, and the actual before/after check receipts:
command, working directory, source revision or fingerprint, exit status, and
result. If the check didn't run, mark the outcome unverified and keep the
blocker visible. See the [evidence policy](../policies/evidence.md#check-receipts-and-final-handoff).

Measure from opening this guide (with the prerequisites ready) to the first
handoff you can verify. Record elapsed time, retries and anything you had to
correct. Setup time, if any, is a separate observation.
