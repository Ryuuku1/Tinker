"""Live eval runner and gate tests: a fake `claude` on PATH stands in for the host, so no test spends model usage.

These prove the runner's bookkeeping (run count, usage refusal, snapshot, bundle, result copy), the gate's verdicts
and the cases' structure, and that every scaffold builds its workspace; they do not run a case against a model.
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import eval_live  # noqa: E402

PYTHON = getattr(sys, "_base_executable", sys.executable)
LIVE = ROOT / "evals" / "live"
GRADER_TYPES = {"file_exists", "regex", "tool_used", "llm"}
CASE_TOOLS = {"Read", "Grep", "Glob", "Write", "Edit", "Skill", "Agent"}
FAKE_CLAUDE = r'''
import json, os, sys
from pathlib import Path
here = Path(__file__).resolve().parent
config = json.loads((here / "fake.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
with open(here / "calls.log", "a", encoding="utf-8") as log:
    log.write(json.dumps({"args": args, "cwd": os.getcwd(), "effort": os.environ.get("CLAUDE_CODE_EFFORT_LEVEL")}) + "\n")
if args[:1] == ["-p"]:
    print(json.dumps({"type": "system", "subtype": "init"}))
    if config.get("usage") is not None:
        print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
            "five_hour": {"utilization": config["usage"], "resetsAt": 1760000000}}}}))
    print("not json")
    sys.exit(0)
if args[:2] == ["plugin", "eval"]:
    result = Path(args[args.index("--json") + 1])
    if config.get("raw_result") is not None:
        result.write_text(config["raw_result"], encoding="utf-8")
        sys.exit(config.get("exit", 0))
    if result.name != "result.json" and config.get("rerun_raw_result") is not None:
        result.write_text(config["rerun_raw_result"], encoding="utf-8")
        sys.exit(config.get("rerun_exit") or 0)
    doc = {"startedAt": "2026-10-19T00:00:00Z", "suite": {"modelOverride": "opus"},
           "costUsd": config.get("initial_cost", 0.5), "cases": config.get("cases") or []}
    if config.get("rerun_score") is not None and "--case" in args and "--runs" in args:  # an --adaptive re-run
        runs = int(args[args.index("--runs") + 1])
        run = {"score": config["rerun_score"], "costUsd": 0.1, "turns": 3}
        doc = {"costUsd": 0.1 * runs, "cases": [{"name": args[args.index("--case") + 1], "arms": {"with": [run] * runs}}]}
    if config.get("partial"):
        doc["partial"] = True
    result.write_text(json.dumps(doc), encoding="utf-8")
    if config.get("simulate_threshold") and not config.get("exit"):
        threshold = float(args[args.index("--threshold") + 1]) if "--threshold" in args else 1.0
        scores = [run["score"] for case in doc["cases"] for run in case["arms"]["with"]]
        if scores and min(scores) < threshold:
            sys.exit(1)
    if config.get("rerun_exit") and "--case" in args and "--runs" in args:
        sys.exit(config["rerun_exit"])
sys.exit(config.get("exit", 0))
'''


def write_case(root, name, tags, runs=None, graders=1):
    folder = Path(root) / "evals" / "live" / name
    folder.mkdir(parents=True, exist_ok=True)
    lines = ['schema_version: "1.1"', f"name: {name}", "description: test case", f"tags: [{', '.join(tags)}]"]
    if runs:
        lines.append(f"runs: {runs}")
    lines += ["context:", "  scaffold_script: setup.sh", "execution:", "  append_system_prompt: TINKER_AGENTS_MD",
              "  max_turns: 5", "  allowed_tools: [Read]", "  prompt: |", "    hello", "graders:"]
    for i in range(graders):
        lines += [f"  - name: g{i}", "    type: regex", "    pattern: 'x'"]
    (folder / "case.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "setup.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    return folder


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def init_gate_checkout(root):
    git(root, "init", "-q")
    (root / ".gitignore").write_text("*.json\n", encoding="utf-8")  # fixture results/baselines are not inputs


def write_gate_result(root, path, doc):
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "snapshot"
        eval_live.snapshot(root, tree)
        stamp = eval_live.measured_snapshot(tree, eval_live.checkout_commit(root))
    path.write_text(json.dumps({**stamp, "suiteExitStatus": 0, **doc}), encoding="utf-8")
    return path


def remove_tree(path):
    """rmtree that also removes read-only files (git objects on Windows), which ignore_errors=True left behind."""
    def retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=retry)
        else:
            shutil.rmtree(path, onerror=retry)
    except OSError:
        pass  # a file still held open; scripts/cleanup.py removes the folder once it has been idle three days


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tinker_evaltest_"))
        self.addCleanup(remove_tree, self.tmp)

    def fake_claude(self, usage=None, exit_code=0, cases=None, rerun_score=None, rerun_exit=None,
                    simulate_threshold=False, partial=False, raw_result=None, rerun_raw_result=None, initial_cost=0.5):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "fake_claude.py").write_text(FAKE_CLAUDE, encoding="utf-8")
        (bin_dir / "fake.json").write_text(json.dumps({"usage": usage, "exit": exit_code, "cases": cases,
                                                       "rerun_score": rerun_score, "rerun_exit": rerun_exit,
                                                       "simulate_threshold": simulate_threshold, "partial": partial,
                                                       "raw_result": raw_result,
                                                       "rerun_raw_result": rerun_raw_result,
                                                       "initial_cost": initial_cost}),
                                            encoding="utf-8")
        if os.name == "nt":
            (bin_dir / "claude.cmd").write_text(f'@"{PYTHON}" "%~dp0fake_claude.py" %*\r\n'
                                                "@exit /b %errorlevel%\r\n", encoding="utf-8")
        else:
            script = bin_dir / "claude"
            script.write_text(f'#!/bin/sh\nexec "{PYTHON}" "$(dirname "$0")/fake_claude.py" "$@"\n')
            script.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")})
        patcher.start()
        self.addCleanup(patcher.stop)
        return bin_dir / "calls.log"

    @staticmethod
    def calls(log):
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    def main(self, *argv, root, temp=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = eval_live.main(list(argv), root=root, temp=temp)
        return code, out.getvalue() + err.getvalue()


class RunCountTests(TempCase):
    def test_counts_cases_runs_and_arms(self):
        write_case(self.tmp, "alpha", ["review", "regression"])
        write_case(self.tmp, "beta", ["story", "regression"], runs=3)
        write_case(self.tmp, "gamma", ["review", "heldout"])
        (self.tmp / "evals" / "live" / "_shared").mkdir()
        count = eval_live.count_runs
        self.assertEqual(count(self.tmp), 5)  # 1 + 3 + 1: one run per case unless it says runs:
        self.assertEqual(count(self.tmp, runs=2), 6)
        self.assertEqual(count(self.tmp, ablation="with-without"), 10)
        self.assertEqual(count(self.tmp, tags=["review"]), 2)
        self.assertEqual(count(self.tmp, tags=["heldout", "story"]), 4)
        self.assertEqual(count(self.tmp, case_glob="b*"), 3)
        self.assertEqual(count(self.tmp, case_glob="none*"), 0)

    def test_explicit_and_declared_run_counts_must_be_positive(self):
        folder = write_case(self.tmp, "alpha", ["regression"])
        for value in (0, -1, "3", True):
            with self.subTest(value=value), self.assertRaisesRegex(eval_live.EvalError, "positive integer"):
                eval_live.count_runs(self.tmp, runs=value)
        path = folder / "case.yaml"
        original = path.read_text(encoding="utf-8")
        for value in ("0", "-1", "invalid", ""):
            with self.subTest(value=value):
                path.write_text(original + f"runs: {value}\n", encoding="utf-8")
                with self.assertRaisesRegex(eval_live.EvalError, "positive integer"):
                    eval_live.count_runs(self.tmp)

    def test_invalid_cli_counts_never_dispatch_to_a_host(self):
        for flag, value in (("--runs", "0"), ("--runs", "-1"), ("--timeout", "0"),
                            ("--timeout", "-2"), ("--jobs", "0"), ("--jobs", "9")):
            with self.subTest(flag=flag, value=value), mock.patch.object(eval_live, "run") as dispatch:
                with self.assertRaises(SystemExit) as error, contextlib.redirect_stderr(io.StringIO()):
                    eval_live.main(["run", flag, value], root=self.tmp)
                self.assertEqual(error.exception.code, 2)
                dispatch.assert_not_called()


class UsageCheckTests(TempCase):
    """Above 20 agent runs the runner probes the five-hour window first; the probe fails closed."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp / "checkout"
        write_case(self.root, "alpha", ["regression"])
        self.prereqs = mock.patch.object(eval_live, "scaffold_env", side_effect=eval_live.EvalError("stop here"))
        self.prereqs.start()  # stop right after the usage decision: these tests never build a run
        self.addCleanup(self.prereqs.stop)

    def outcome(self, *argv, usage):
        log = self.fake_claude(usage=usage)
        log.unlink(missing_ok=True)
        code, out = self.main("run", *argv, root=self.root)
        calls = self.calls(log)
        return code, out, any(c["args"][:1] == ["-p"] for c in calls), "stop here" in out

    def test_refuses_when_the_runs_would_not_fit(self):
        code, out, probed, went_on = self.outcome("--runs", "60", usage=0.99)
        self.assertEqual(code, 1)
        self.assertTrue(probed)
        self.assertFalse(went_on)
        self.assertIn("Not starting 60 eval runs", out)
        self.assertIn("--force", out)
        self.assertRegex(out, r"resets at \d\d:\d\d")

    def test_proceeds_when_the_runs_fit(self):
        code, out, probed, went_on = self.outcome("--runs", "30", usage=0.1)
        self.assertTrue(probed)
        self.assertTrue(went_on)
        self.assertIn("10% used, this run needs ~2% (30 runs)", out)  # 0.05% a run on the default Haiku

    def test_an_opus_run_assumes_its_larger_share(self):
        code, out, probed, went_on = self.outcome("--runs", "30", "--model", "opus", usage=0.9)
        self.assertEqual(code, 1)
        self.assertIn("at about 0.4% of the five-hour window each they need ~12%", out)
        code, out, probed, went_on = self.outcome("--runs", "30", "--model", "opus", "--percent-per-run", "0.1",
                                                  usage=0.9)
        self.assertTrue(went_on)

    def test_unreadable_usage_refuses_unless_forced(self):
        code, out, probed, went_on = self.outcome("--runs", "30", usage=None)
        self.assertEqual(code, 1)
        self.assertFalse(went_on)
        self.assertIn("Could not read the five-hour usage", out)
        code, out, probed, went_on = self.outcome("--runs", "30", "--force", usage=None)
        self.assertFalse(probed)
        self.assertTrue(went_on)

    def test_invalid_percent_per_run_is_rejected_before_run_dispatch(self):
        for value in ("0", "-0", "-0.0", "-1", "nan", "inf", "-inf", "1e309", "1e-9999"):
            with self.subTest(value=value), mock.patch.object(eval_live, "run") as dispatch, \
                    contextlib.redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exc:
                    eval_live.main(["run", "--percent-per-run=" + value], root=self.root)
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("finite positive number", error.getvalue())
                dispatch.assert_not_called()

    def test_invalid_or_unrepresentable_estimate_refuses_before_usage_probe(self):
        with mock.patch.object(eval_live, "five_hour_usage",
                               return_value=(99, eval_live.datetime.now())) as probe:
            for percent in (0, -1, float("nan"), float("inf"), True):
                with self.subTest(percent=percent):
                    refusal = eval_live.usage_refusal("fixture", 30, percent)
                    self.assertIsInstance(refusal, str)
                    self.assertIn("finite positive number", refusal)
            for total, percent in ((30, 1e308), (10**400, 0.1)):
                with self.subTest(total=total, percent=percent):
                    self.assertIn("too large to represent", eval_live.usage_refusal("fixture", total, percent))
            probe.assert_not_called()
        for runs, percent, extra in (("30", "1e308", ()), ("30", "1e308", ("--force",)),
                                     ("2", "1e308", ()), ("1" + "0" * 400, "0.1", ())):
            with self.subTest(runs=runs, percent=percent, extra=extra):
                code, out, probed, went_on = self.outcome("--runs", runs, "--percent-per-run", percent, *extra,
                                                          usage=0.1)
                self.assertEqual(code, 1)
                self.assertIn("too large to represent", out)
                self.assertFalse(probed)
                self.assertFalse(went_on)

    def test_finite_positive_estimates_and_explicit_force_keep_their_meaning(self):
        code, out, probed, went_on = self.outcome("--runs", "30", "--percent-per-run", "101", usage=0.1)
        self.assertEqual(code, 1)
        self.assertIn("Not starting 30 eval runs", out)
        self.assertTrue(probed)
        self.assertFalse(went_on)
        _, _, probed, went_on = self.outcome("--runs", "30", "--percent-per-run", "0.01", usage=0.99)
        self.assertTrue(probed)
        self.assertTrue(went_on)
        _, _, probed, went_on = self.outcome("--runs", "30", "--percent-per-run", "0.1", "--force", usage=None)
        self.assertFalse(probed)
        self.assertTrue(went_on)

    def test_small_positive_estimate_does_not_fit_full_window(self):
        for percent in ("1e-16", "5e-324"):
            with self.subTest(percent=percent):
                code, out, probed, went_on = self.outcome("--runs", "30", "--percent-per-run", percent, usage=1.0)
                self.assertEqual(code, 1)
                self.assertIn("Not starting 30 eval runs", out)
                self.assertTrue(probed)
                self.assertFalse(went_on)
                _, _, probed, went_on = self.outcome("--runs", "30", "--percent-per-run", percent, usage=0.99)
                self.assertTrue(probed)
                self.assertTrue(went_on)
        _, _, probed, went_on = self.outcome("--runs", "30", "--percent-per-run", "1e-16", "--force", usage=1.0)
        self.assertFalse(probed)
        self.assertTrue(went_on)
        with mock.patch.object(eval_live, "five_hour_usage",
                               return_value=(100, eval_live.datetime.now())) as probe, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(eval_live.usage_refusal("fixture", 0, 0.05))
        probe.assert_called_once()

    def test_small_runs_skip_the_probe(self):
        code, out, probed, went_on = self.outcome("--runs", "20", usage=0.99)
        self.assertFalse(probed)
        self.assertTrue(went_on)


class InitialPlanTests(unittest.TestCase):
    """Actual run/gate bookkeeping with a frozen synthetic suite and mock host only."""

    @staticmethod
    def case(name, count=1, without=None, score=1.0, error=None):
        def attempt():
            return {"score": score, "costUsd": 0.001, "turns": 2, "error": error}
        arms = {"with": [attempt() for _ in range(count)]}
        if without is not None:
            arms["without"] = [attempt() for _ in range(without)]
        return {"name": name, "arms": arms}

    def run_report(self, specs, cases, *options, status=0, partial=False, baseline_override=None):
        root = Path("synthetic-root")
        folders = [Path(name) for name in sorted(specs)]
        inventory = {name: {"case": "fixture-v2:" + name, "set": eval_live.case_set(spec)}
                     for name, spec in specs.items()}
        measurement = {"tree": "synthetic-tree", "sourceCommit": "a" * 40, "caseInventory": inventory}
        override = int(options[options.index("--runs") + 1]) if "--runs" in options else None
        baseline_cases = {name: {**inventory[name], "score": 1.0, "costPerRunUsd": 0.001,
                                 "runs": override if override is not None else spec.get("runs", 1)}
                          for name, spec in specs.items()}
        baseline = {"model": eval_live.CLAUDE_MODEL, "judgeModel": eval_live.JUDGE_MODEL,
                    "adaptive": "--adaptive" in options, "cases": baseline_cases,
                    "sets": eval_live.summarize_means(baseline_cases)}
        if baseline_override is not None:
            baseline = baseline_override
        raw = {"suite": {"modelOverride": eval_live.CLAUDE_MODEL}, "cases": cases,
               "costUsd": 0.01, "partial": partial}
        saved, output = [], io.StringIO()

        def read_case(path):
            return specs[path.parent.name]

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(eval_live.shutil, "which", return_value="fake"))
            stack.enter_context(mock.patch.object(eval_live, "case_dirs", return_value=folders))
            stack.enter_context(mock.patch.object(eval_live, "read_case", side_effect=read_case))
            stack.enter_context(mock.patch.object(eval_live, "scaffold_env", return_value={}))
            stack.enter_context(mock.patch.object(eval_live, "checkout_commit", return_value="a" * 40))
            stack.enter_context(mock.patch.object(eval_live, "snapshot"))
            stack.enter_context(mock.patch.object(eval_live, "measured_snapshot", return_value=measurement))
            stack.enter_context(mock.patch.object(eval_live, "render_bundle", return_value=Path("synthetic-bundle")))
            host = stack.enter_context(mock.patch.object(eval_live.subprocess, "run",
                                       return_value=subprocess.CompletedProcess(["fake"], status)))
            stack.enter_context(mock.patch.object(Path, "is_file", return_value=True))
            stack.enter_context(mock.patch.object(Path, "read_text", autospec=True,
                 side_effect=lambda path, **kw: json.dumps(baseline if path.name == "synthetic-baseline.json" else raw)))
            stack.enter_context(mock.patch.object(Path, "write_text", autospec=True,
                                 side_effect=lambda path, content, **kw: saved.append(json.loads(content))))
            stack.enter_context(mock.patch.object(Path, "mkdir"))
            stack.enter_context(mock.patch.object(eval_live.shutil, "copyfile"))
            stack.enter_context(mock.patch.object(eval_live, "accepted_file", return_value=Path("synthetic-baseline.json")))
            stack.enter_context(mock.patch.object(eval_live, "case_hash", side_effect=lambda tree, name: inventory[name]["case"]))
            rerun = stack.enter_context(mock.patch.object(eval_live, "auxiliary_runs",
                                         side_effect=lambda *a, **kw: [{"score": 1.0, "costUsd": 0.001, "turns": 2}]
                                                                        * a[-1]))
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(contextlib.redirect_stderr(output))
            code = eval_live.main(["run", "--force", *options], root=root, temp=Path("synthetic-runs"))
        host.assert_called_once()
        (doc,) = saved
        args = eval_live.parser().parse_args(["gate", "--result", "synthetic-result.json"])
        gate_output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(Path, "is_file", return_value=True))
            stack.enter_context(mock.patch.object(Path, "read_text", autospec=True,
                side_effect=lambda path, **kw: json.dumps(baseline if path.name == "synthetic-baseline.json" else doc)))
            stack.enter_context(mock.patch.object(eval_live, "accepted_file", return_value=Path("synthetic-baseline.json")))
            scratch = stack.enter_context(mock.patch.object(eval_live.tempfile, "TemporaryDirectory"))
            scratch.return_value.__enter__.return_value = "synthetic-scratch"
            stack.enter_context(mock.patch.object(eval_live, "snapshot"))
            stack.enter_context(mock.patch.object(eval_live, "case_dirs", return_value=folders))
            stack.enter_context(mock.patch.object(eval_live, "read_case", side_effect=read_case))
            stack.enter_context(mock.patch.object(eval_live, "case_inventory", return_value=inventory))
            stack.enter_context(mock.patch.object(eval_live, "tree_fingerprint", return_value="synthetic-tree"))
            stack.enter_context(contextlib.redirect_stdout(gate_output))
            gate = eval_live.gate(args, root)
        return code, doc, gate, output.getvalue(), gate_output.getvalue(), rerun.call_count

    def assert_invalid(self, outcome, needle):
        code, doc, gate, output, gate_output, reruns = outcome
        self.assertEqual((code, doc["suiteExitStatus"], gate, reruns), (1, 1, 2, 0), output + gate_output)
        self.assertIn(needle, doc["resultError"])
        self.assertIn("Invalid initial result", output)
        return doc

    def test_explicit_and_manifest_counts_are_not_replaced_by_observed_sample(self):
        for count in (1, 7):
            with self.subTest(count=count):
                doc = self.assert_invalid(self.run_report({"alpha": {"runs": 1}}, [self.case("alpha", count)],
                                                           "--runs", "6"), f"expected 6 initial plugin-arm attempts, got {count}")
                self.assertEqual(doc["initialRunPlan"], {"cases": {"alpha": 6}, "ablation": "none"})
                self.assertEqual(len(doc["cases"][0]["arms"]["with"]), count)
        specs = {"alpha": {"runs": 2}, "beta": {"runs": 3}}
        doc = self.assert_invalid(self.run_report(specs, [self.case("alpha"), self.case("beta", 4)]),
                                  "alpha: expected 2 initial plugin-arm attempts, got 1")
        self.assertEqual(doc["initialRunPlan"]["cases"], {"alpha": 2, "beta": 3})
        code, doc, gate, _, _, _ = self.run_report(specs, [self.case("alpha", 2), self.case("beta", 3)])
        self.assertEqual((code, gate), (0, 0))
        self.assertEqual(doc["initialRunPlan"]["cases"], {"alpha": 2, "beta": 3})

    def test_selected_names_are_exact_and_valid_filter_stays_focused(self):
        specs = {"alpha": {"tags": ["foo"]}, "beta": {"tags": ["bar"]}}
        self.assert_invalid(self.run_report(specs, [self.case("alpha"), self.case("beta")],
                                             "--tag", "foo"), "beta: case not selected")
        self.assert_invalid(self.run_report(specs, [self.case("beta")], "--case", "alpha"), "beta: case not selected")
        self.assert_invalid(self.run_report(specs, [self.case("alpha")]), "missing selected initial cases: beta")
        code, doc, gate, _, output, _ = self.run_report(specs, [self.case("alpha")], "--tag", "foo")
        self.assertEqual((code, gate), (0, 1))
        self.assertEqual(doc["initialRunPlan"]["cases"], {"alpha": 1})
        self.assertIn("incomplete suite", output)

    def test_ablation_requires_the_requested_arms_and_counts(self):
        specs = {"alpha": {"runs": 2}}
        for case, needle in ((self.case("alpha", 2), "missing or malformed no-plugin-arm"),
                             (self.case("alpha", 2, without=1), "expected 2 initial no-plugin-arm attempts, got 1"),
                             (self.case("alpha", 2, without=3), "expected 2 initial no-plugin-arm attempts, got 3")):
            with self.subTest(case=case):
                self.assert_invalid(self.run_report(specs, [case], "--ablation", "with-without"), needle)
        code, doc, gate, _, _, _ = self.run_report(specs, [self.case("alpha", 2, without=2)], "--ablation", "with-without")
        self.assertEqual((code, gate), (0, 0))
        self.assertEqual(doc["initialRunPlan"], {"cases": {"alpha": 2}, "ablation": "with-without"})
        for case in (self.case("alpha", 2), self.case("alpha", 2, without=0)):
            code, _, gate, _, _, _ = self.run_report(specs, [case])
            self.assertEqual((code, gate), (0, 0))
        self.assert_invalid(self.run_report(specs, [self.case("alpha", 2, without=2)]), "unexpected no-plugin-arm")

    def test_invalid_sample_stops_adaptive_but_exact_errored_attempt_is_preserved(self):
        specs = {"alpha": {"runs": 2}}
        self.assert_invalid(self.run_report(specs, [self.case("alpha", score=0.5)], "--adaptive"),
                            "expected 2 initial plugin-arm attempts, got 1")
        case = self.case("alpha", 2, score=0, error="synthetic limit")
        code, doc, gate, _, _, reruns = self.run_report(specs, [case], "--adaptive")
        self.assertEqual((code, doc["suiteExitStatus"], gate, reruns), (0, 0, 2, 0))
        self.assertEqual(doc["cases"], [case])
        self.assertNotIn("resultError", doc)

    def test_host_nonzero_and_explicit_partial_remain_invalid_with_preserved_evidence(self):
        specs = {"alpha": {"runs": 2}}
        case = self.case("alpha")
        code, doc, gate, _, _, reruns = self.run_report(specs, [case], status=7)
        self.assertEqual((code, doc["suiteExitStatus"], gate, reruns), (7, 7, 2, 0))
        self.assertEqual(doc["cases"], [case])
        self.assertIn("expected 2 initial plugin-arm attempts", doc["resultError"])
        case = self.case("alpha", 2)
        code, doc, gate, _, _, reruns = self.run_report(specs, [case], partial=True)
        self.assertEqual((code, doc["suiteExitStatus"], gate, reruns), (1, 0, 2, 0))
        self.assertTrue(doc["partial"])
        self.assertEqual(doc["cases"], [case])

    def test_exact_initial_plan_remains_distinct_from_adaptive_appends(self):
        code, doc, _, _, _, reruns = self.run_report({"alpha": {"runs": 1}}, [self.case("alpha", score=0.5)],
                                                     "--adaptive")
        self.assertEqual((code, reruns), (0, 1))
        self.assertEqual(doc["initialRunPlan"], {"cases": {"alpha": 1}, "ablation": "none"})
        self.assertEqual(len(doc["cases"][0]["arms"]["with"]), 3)

    def test_malformed_optional_baseline_cannot_lose_result_or_steer_reruns(self):
        specs = {"alpha": {"runs": 1}}
        case = self.case("alpha")
        row = {"case": "fixture-v2:alpha", "set": "regression", "score": 0.5,
               "costPerRunUsd": 0.001, "runs": 1}
        base = {"model": eval_live.CLAUDE_MODEL, "judgeModel": eval_live.JUDGE_MODEL,
                "adaptive": True, "cases": {"alpha": row},
                "sets": eval_live.summarize_means({"alpha": row})}
        malformed = (
            {**base, "cases": None},
            {**base, "cases": []},
            {**base, "cases": {"alpha": "invalid"}},
            {**base, "cases": {"alpha": {**row, "case": 17}}},
            {**base, "cases": {"alpha": {**row, "score": -0.5}}},
            {**base, "cases": {"alpha": {**row, "costPerRunUsd": -1}}},
            {**base, "cases": {"alpha": {**row, "runs": "1"}}},
            {**base, "sets": []},
        )
        for baseline in malformed:
            with self.subTest(baseline=baseline):
                code, doc, gate, output, gate_output, reruns = self.run_report(
                    specs, [case], "--adaptive", baseline_override=baseline)
                self.assertEqual((code, doc["suiteExitStatus"], gate, reruns), (0, 0, 2, 0),
                                 output + gate_output)
                self.assertEqual(doc["cases"], [case])
                self.assertEqual(doc["initialRunPlan"], {"cases": {"alpha": 1}, "ablation": "none"})
                self.assertIn("INVALID", gate_output)
        # A valid short baseline still selects the adaptive rerun, even when
        # the new initial attempt is perfect.
        code, doc, _, _, _, reruns = self.run_report(specs, [case], "--adaptive", baseline_override=base)
        self.assertEqual((code, reruns, len(doc["cases"][0]["arms"]["with"])), (0, 1, 3))

    def test_same_total_selection_and_count_drift_is_refused_before_host(self):
        for planned, frozen in (({"alpha": 2}, {"beta": 2}), ({"alpha": 1, "beta": 2}, {"alpha": 2, "beta": 1})):
            with self.subTest(planned=planned, frozen=frozen), contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(eval_live.shutil, "which", return_value="fake"))
                stack.enter_context(mock.patch.object(eval_live, "case_dirs", side_effect=[
                    [Path(name) for name in planned], [Path(name) for name in frozen]]))
                stack.enter_context(mock.patch.object(eval_live, "read_case", side_effect=[
                    {"runs": count} for counts in (planned, frozen) for count in counts.values()]))
                stack.enter_context(mock.patch.object(eval_live, "scaffold_env", return_value={}))
                stack.enter_context(mock.patch.object(eval_live, "checkout_commit", return_value="a" * 40))
                stack.enter_context(mock.patch.object(eval_live, "snapshot"))
                stack.enter_context(mock.patch.object(eval_live, "measured_snapshot", return_value={}))
                stack.enter_context(mock.patch.object(eval_live, "render_bundle", return_value=Path("synthetic-bundle")))
                stack.enter_context(mock.patch.object(Path, "is_file", return_value=False))
                host = stack.enter_context(mock.patch.object(eval_live.subprocess, "run",
                                           return_value=subprocess.CompletedProcess(["fake"], 7)))
                output = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                code = eval_live.main(["run", "--force"], root=Path("synthetic-root"), temp=Path("synthetic-runs"))
                self.assertEqual(code, 1)
                self.assertIn("Case selection or run count changed", output.getvalue())
                host.assert_not_called()


class SnapshotTests(TempCase):
    def test_copies_tracked_and_untracked_files_but_never_ignored_ones(self):
        repo = self.tmp / "repo"
        (repo / ".tinker").mkdir(parents=True)
        git(repo, "init", "-q")
        (repo / ".gitignore").write_text(".tinker/\n*.log\n", encoding="utf-8")
        (repo / "tracked.txt").write_text("t", encoding="utf-8")
        (repo / "gone.txt").write_text("g", encoding="utf-8")
        git(repo, "add", "-A")
        (repo / "gone.txt").unlink()  # tracked, deleted from the working tree
        (repo / "new.txt").write_text("n", encoding="utf-8")
        (repo / ".tinker" / "secret.md").write_text("s", encoding="utf-8")
        (repo / "debug.log").write_text("l", encoding="utf-8")
        dest = self.tmp / "copy"
        eval_live.snapshot(repo, dest)
        names = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
        self.assertEqual(names, [".gitignore", "new.txt", "tracked.txt"])

    def test_snapshot_and_archived_baseline_reject_symlinks(self):
        repo, dest = self.tmp / "repo", self.tmp / "copy"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "ordinary.txt").write_text("checkout fixture\n", encoding="utf-8")
        try:
            (repo / "alias.txt").symlink_to("ordinary.txt")
        except OSError as error:
            self.skipTest(f"Symlinks not available to the test process: {error}")
        with self.assertRaisesRegex(eval_live.EvalError, "symbolic links and junctions"):
            eval_live.snapshot(repo, dest)
        self.assertFalse((dest / "alias.txt").exists())
        git(repo, "add", ".")
        git(repo, "-c", "user.name=eval", "-c", "user.email=eval@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "-qm", "link fixture")
        with self.assertRaisesRegex(eval_live.EvalError, "ordinary files and directories"):
            eval_live.extract_commit(repo, "HEAD", self.tmp / "archive")

    def test_snapshot_rejects_replaced_tracked_parent_directory(self):
        repo = self.tmp / "repo"
        (repo / "nested").mkdir(parents=True)
        git(repo, "init", "-q")
        (repo / "nested" / "file.txt").write_text("ordinary tracked content\n", encoding="utf-8")
        git(repo, "add", ".")
        (repo / "nested").rename(repo / "moved")
        try:
            (repo / "nested").symlink_to("moved", target_is_directory=True)
        except OSError as error:
            self.skipTest(f"Symlinks not available to the test process: {error}")
        with self.assertRaisesRegex(eval_live.EvalError, "symbolic links and junctions"):
            eval_live.snapshot(repo, self.tmp / "copy")

    def test_snapshot_does_not_copy_gitlink_directory_contents(self):
        repo, dest = self.tmp / "repo", self.tmp / "copy"
        (repo / "submodule").mkdir(parents=True)
        git(repo, "init", "-q")
        git(repo, "update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",submodule")
        (repo / "submodule" / "file.txt").write_text("submodule worktree content\n", encoding="utf-8")
        (repo / "tracked.txt").write_text("repository content\n", encoding="utf-8")
        git(repo, "add", "tracked.txt")
        self.assertEqual(eval_live.snapshot(repo, dest), 1)
        self.assertFalse((dest / "submodule").exists())

    def test_refuses_a_folder_outside_git(self):
        with self.assertRaises(eval_live.EvalError):
            eval_live.snapshot(self.tmp, self.tmp / "copy")


class RunTests(TempCase):
    """A whole run against a copy of this checkout, with the fake claude in place of the host."""

    def setUp(self):
        super().setUp()
        self.checkout = self.tmp / "checkout"
        eval_live.snapshot(ROOT, self.checkout)
        git(self.checkout, "init", "-q")
        (self.checkout / ".tinker").mkdir(exist_ok=True)
        (self.checkout / ".tinker" / "private.md").write_text("never copied", encoding="utf-8")
        self.runs = self.tmp / "runs"
        self.runs.mkdir()

    def test_run_renders_a_snapshot_bundle_and_keeps_the_result(self):
        log = self.fake_claude(cases=[{"name": "playbook-gate", "arms": {"with": [
            {"score": 1.0, "costUsd": 0.1, "turns": 2}]}}])
        code, out = self.main("run", "--case", "playbook-gate", root=self.checkout, temp=self.runs)
        self.assertEqual(code, 0, out)
        (run_dir,) = list(self.runs.iterdir())
        tree, bundle = run_dir / "tinker", run_dir / "home" / ".tinker" / "plugin"
        (call,) = [c for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]
        args = call["args"]
        self.assertEqual(Path(call["cwd"]).resolve(), bundle.resolve())
        for flag, value in (("--model", "claude-haiku-5-5"), ("--concurrency", "4"), ("--ablation", "none"),
                            ("--eval-dir", "evals"), ("--case", "playbook-gate"),
                            ("--judge-model", eval_live.JUDGE_MODEL)):
            self.assertEqual(args[args.index(flag) + 1], value, flag)
        for flag in ("--scaffold", "--trust-plugin", "--no-publish"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--allow-tools") + 1:args.index("--allow-tools") + 3], ["Write", "Edit"])
        self.assertNotIn("--runs", args)
        # The snapshot leaves ignored files behind; the bundle has no hooks and carries the filled-in cases.
        self.assertTrue((tree / "AGENTS.md").is_file())
        self.assertFalse((tree / ".tinker").exists())
        self.assertFalse((bundle / "hooks").exists())
        manifest = json.loads((bundle / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "tinker")
        self.assertNotIn("hooks", manifest)
        self.assertTrue((bundle / "skills" / "tinker-implement" / "SKILL.md").is_file())
        roles = {p.stem for p in (tree / "roles").glob("*.md")}  # one agent per role charter
        self.assertEqual({p.stem for p in (bundle / "agents").glob("*.md")}, roles)
        case = (bundle / "evals" / "playbook-gate" / "case.yaml").read_text(encoding="utf-8")
        self.assertNotIn("TINKER_AGENTS_MD", case)
        self.assertIn("    You are the Lead", case)
        self.assertIn(eval_live.ROOT_NOTE, case)
        self.assertRegex(case, r"(?m)^name: playbook-gate\nruns: 1$")
        self.assertEqual((bundle / "evals" / "_shared" / "root.txt").read_text(encoding="utf-8").strip(),
                         tree.as_posix())
        self.assertFalse((bundle / "evals" / "results").exists())
        # The result is copied back into the checkout's ignored results folder.
        (kept,) = list((self.checkout / "evals" / "live" / "results").glob("*.json"))
        self.assertEqual(kept.stem, run_dir.name.removeprefix("tinker_eval_"))
        self.assertIn(f"Result: {kept.as_posix()}", out)  # forward slashes survive bash and PowerShell
        self.assertEqual(json.loads(kept.read_text(encoding="utf-8"))["suite"]["judgeModel"], eval_live.JUDGE_MODEL)

    def test_empty_or_malformed_success_reports_do_not_start_reruns(self):
        good_run = {"score": 1.0, "costUsd": 0.1, "turns": 2}
        good_case = {"name": "playbook-gate", "arms": {"with": [good_run]}}
        malformed = ({}, {"cases": []}, {"cases": {}}, {"cases": [None]},
                     {"cases": [{"name": "playbook-gate", "arms": {"with": []}}]},
                     {"cases": [{"name": "playbook-gate", "arms": {"with": ["bad"]}}]},
                     {"cases": [{"name": "playbook-gate", "arms": {"with": [{}]}}]},
                     {"cases": [good_case, good_case]})
        result_parent = self.checkout / eval_live.LIVE / "results"
        for report in malformed:
            with self.subTest(report=report):
                log = self.fake_claude(raw_result=json.dumps(report))
                log.unlink(missing_ok=True)
                code, out = self.main("run", "--adaptive", "--force", "--case", "playbook-gate",
                                      root=self.checkout, temp=self.runs)
                self.assertEqual(code, 1, out)
                self.assertIn("Invalid initial result", out)
                self.assertEqual(len(self.calls(log)), 1)
                (kept,) = result_parent.glob("*.json")
                doc = json.loads(kept.read_text(encoding="utf-8"))
                self.assertEqual(doc["suiteExitStatus"], 1)
                self.assertEqual(doc["auxiliaryAttempts"], [])
                kept.unlink()

    def test_unparseable_or_nonobject_initial_result_preserves_raw_file(self):
        for raw in ("{bad json", "[]", "null", '"not object"'):
            with self.subTest(raw=raw):
                existing = set(self.runs.iterdir())
                log = self.fake_claude(raw_result=raw)
                log.unlink(missing_ok=True)
                code, out = self.main("run", "--adaptive", "--force", "--case", "playbook-gate",
                                      root=self.checkout, temp=self.runs)
                self.assertEqual(code, 1, out)
                self.assertIn("raw file retained", out)
                self.assertEqual(len(self.calls(log)), 1)
                (run_dir,) = set(self.runs.iterdir()) - existing
                self.assertEqual((run_dir / "result.json").read_text(encoding="utf-8"), raw)
                self.assertEqual(list((self.checkout / eval_live.LIVE / "results").glob("*.json")), [])

    def test_duplicate_initial_result_keys_preserve_raw_file(self):
        good = {"score": 1.0, "costUsd": 0.1, "turns": 2}
        short = [{**good, "score": 0.0}]
        case = {"name": "playbook-gate", "arms": {"with": [good, good]}}
        short_case = {**case, "arms": {"with": short}}
        valid = json.dumps({"suite": {"modelOverride": eval_live.CLAUDE_MODEL}, "cases": [case], "costUsd": 0.2})
        duplicate_cases = valid.replace('"cases": ', f'"cases": {json.dumps([short_case])}, "cases": ', 1)
        duplicate_with = valid.replace('"with": ', f'"with": {json.dumps(short)}, "with": ', 1)
        escaped_with = valid.replace('"with": ', f'"with": {json.dumps(short)}, "' + r'\u0077ith": ', 1)
        identical_with = valid.replace('"with": ', f'"with": {json.dumps([good, good])}, "with": ', 1)
        for raw, key, status in ((duplicate_cases, "cases", 0), (duplicate_with, "with", 0),
                                 (escaped_with, "with", 0), (identical_with, "with", 0),
                                 (duplicate_with, "with", 7)):
            with self.subTest(raw=raw, status=status):
                existing = set(self.runs.iterdir())
                log = self.fake_claude(raw_result=raw, exit_code=status)
                log.unlink(missing_ok=True)
                code, out = self.main("run", "--adaptive", "--force", "--case", "playbook-gate", "--runs", "2",
                                      root=self.checkout, temp=self.runs)
                self.assertEqual(code, status or 1, out)
                self.assertIn(f"duplicate JSON key {key!r}", out)
                self.assertIn("raw file retained", out)
                self.assertEqual(len(self.calls(log)), 1)
                (run_dir,) = set(self.runs.iterdir()) - existing
                self.assertEqual((run_dir / "result.json").read_text(encoding="utf-8"), raw)
                self.assertEqual(list((self.checkout / eval_live.LIVE / "results").glob("*.json")), [])

    def test_snapshot_count_changed_before_host_launch(self):
        log = self.fake_claude()
        with mock.patch.object(eval_live, "selected_case_counts", side_effect=({"playbook-gate": 1}, {})):
            code, out = self.main("run", "--force", "--case", "playbook-gate", root=self.checkout, temp=self.runs)
        self.assertEqual(code, 1, out)
        self.assertIn("run count changed while snapshotting", out)
        self.assertEqual(self.calls(log), [])

    def test_options_pass_through_and_a_failed_eval_keeps_its_exit_code(self):
        log = self.fake_claude(exit_code=1)
        code, out = self.main("run", "--tag", "heldout", "review", "--runs", "2", "--model", "sonnet", "-j", "1",
                              "--ablation", "with-without", "--force", "--keep-temp", root=self.checkout,
                              temp=self.runs)
        self.assertEqual(code, 1)
        (call,) = [c for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]
        args = call["args"]
        self.assertEqual(args[args.index("--tag") + 1:args.index("--tag") + 3], ["heldout", "review"])
        self.assertIn("--keep-temp", args)
        for flag, value in (("--model", "sonnet"), ("--concurrency", "1"), ("--ablation", "with-without"),
                            ("--runs", "2")):
            self.assertEqual(args[args.index(flag) + 1], value, flag)
        self.assertNotIn("--case", args)
        self.assertEqual(len(list((self.checkout / "evals" / "live" / "results").glob("*.json"))), 1)

    def test_threshold_does_not_turn_valid_scores_into_process_errors(self):
        log = self.fake_claude(cases=[{"name": "triage-small-task", "arms": {"with": [
            {"score": 0.9, "costUsd": 0.2, "turns": 3}]}}], rerun_score=1.0, simulate_threshold=True)
        code, out = self.main("run", "--adaptive", "--force", "--case", "triage-small-task",
                              root=self.checkout, temp=self.runs)
        self.assertEqual(code, 0, out)
        calls = [c["args"] for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]
        self.assertGreaterEqual(len(calls), 2)
        for command in calls:
            self.assertEqual(command[command.index("--threshold") + 1], "0")
        (path,) = (self.checkout / eval_live.LIVE / "results").glob("*.json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(doc["suiteExitStatus"], 0)
        self.assertEqual(len(doc["cases"][0]["arms"]["with"]), 3)

    def test_partial_initial_run_does_not_launch_auxiliary_attempts(self):
        log = self.fake_claude(cases=[{"name": "triage-small-task", "arms": {"with": [
            {"score": 0.5, "costUsd": 0.2, "turns": 3}]}}], rerun_score=1.0, partial=True)
        code, out = self.main("run", "--adaptive", "--force", "--case", "triage-small-task",
                              root=self.checkout, temp=self.runs)
        self.assertNotEqual(code, 0, out)
        calls = [c for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]
        self.assertEqual(len(calls), 1)
        (path,) = (self.checkout / eval_live.LIVE / "results").glob("*.json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertIs(doc["partial"], True)
        self.assertEqual(doc["auxiliaryAttempts"], [])

    def test_auxiliary_rejects_partial_extra_case_and_skipped_paid_graders(self):
        run = {"score": 0.9, "costUsd": 0.2, "turns": 3}
        case = {"name": "x", "arms": {"with": [run]}}
        for fields in ({"partial": True}, {"cases": [case, {"name": "other"}]},
                       {"cases": [{"name": "x", "arms": {"with": [{**run, "skippedPaidGraders": True}]}}]}):
            with self.subTest(fields=fields):
                path = self.tmp / "auxiliary.json"
                path.write_text(json.dumps({"costUsd": 0.3, "cases": [case], **fields}), encoding="utf-8")
                doc = {"costUsd": 0.5}
                with mock.patch.object(eval_live.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
                    self.assertEqual(eval_live.auxiliary_runs(doc, [], self.tmp, {}, path, "x", 1), [])
                self.assertEqual(doc["costUsd"], 0.8)
                self.assertIs(doc["auxiliaryAttempts"][0]["usable"], False)

    def test_adaptive_checks_raw_rerun_keys_and_requested_arm_before_gating(self):
        name = "triage-small-task"
        for folder in eval_live.case_dirs(self.checkout):
            if folder.name != name:
                shutil.rmtree(folder)
        # One real fixture makes this a complete suite. A synthetic, commensurate baseline makes a valid rerun pass.
        group = eval_live.case_set(eval_live.read_case(self.checkout / eval_live.LIVE / name / "case.yaml"))
        accepted = self.tmp / "accepted-rerun-control.json"
        expected = {"score": 0.75, "costPerRunUsd": 0.1, "runs": 3}
        accepted.write_text(json.dumps({"model": "opus", "judgeModel": eval_live.JUDGE_MODEL, "adaptive": True,
                                        "sets": {group: expected}, "cases": {name: {
                                            **expected, "set": group, "case": eval_live.case_hash(self.checkout, name)
                                        }}}), encoding="utf-8")
        good = {"score": 0.9, "costUsd": 0.1, "turns": 2}
        initial = [{**good, "score": 0.5}]
        broken = [{**good, "error": "did not finish"}]
        case = {"name": name, "arms": {"with": [good, good]}}
        short = {**case, "arms": {"with": broken}}
        valid = json.dumps({"cases": [case], "costUsd": 0.2})
        duplicate_cases = valid.replace('"cases": ', f'"cases": {json.dumps([short])}, "cases": ', 1)
        duplicate_with = valid.replace('"with": ', f'"with": {json.dumps(broken)}, "' + r'\u0077ith": ', 1)
        duplicate_status = valid.replace('"turns": ', '"error": "did not finish", "error": null, "turns": ', 1)
        extra_arm = valid.replace('"with": ', f'"without": {json.dumps(broken)}, "with": ', 1)
        empty_arm = valid.replace('"with": ', '"without": [], "with": ', 1)
        deep = '{"nested":' + '[' * 10000 + '0' + ']' * 10000 + '}'
        large = json.dumps({"cases": [case], "costUsd": 1e307})
        overflowing = json.dumps({"cases": [case], "costUsd": 1e308})
        for label, raw, status, usable, initial_cost, cost, diagnostic in (
            ("valid", valid, 0, True, 0.5, 0.7, ""),
            ("empty unrequested arm", empty_arm, 0, True, 0.5, 0.7, ""),
            ("duplicate cases", duplicate_cases, 0, False, 0.5, 0.5, "duplicate JSON key 'cases'"),
            ("escaped duplicate arm", duplicate_with, 0, False, 0.5, 0.5, "duplicate JSON key 'with'"),
            ("duplicate nested status", duplicate_status, 0, False, 0.5, 0.5, "duplicate JSON key 'error'"),
            ("unexpected arm", extra_arm, 0, False, 0.5, 0.7, "evidence not merged"),
            ("invalid report with failed process", duplicate_with, 7, False, 0.5, 0.5, "CLI exit 7"),
            ("unreadable nesting", deep, 0, False, 0.5, 0.5, "evidence not merged"),
            ("large finite total", large, 0, True, 1e308, 1e308 + 1e307, ""),
            ("overflowing total", overflowing, 0, False, 1e308, 1e308, "rerun cost total must be finite"),
            ("overflowing total with failed process", overflowing, 7, False, 1e308, 1e308, "CLI exit 7"),
        ):
            with self.subTest(label=label):
                existing = set(self.runs.iterdir())
                log = self.fake_claude(cases=[{**case, "arms": {"with": initial}}],
                                       rerun_exit=status, rerun_raw_result=raw, initial_cost=initial_cost)
                log.unlink(missing_ok=True)
                code, out = self.main("run", "--adaptive", "--force", "--model", "opus", "--accepted", str(accepted),
                                      root=self.checkout, temp=self.runs)
                self.assertEqual(code, 0 if usable else 1, out)
                self.assertIn(diagnostic, out)
                first, again = [c["args"] for c in self.calls(log)]
                self.assertNotIn("--runs", first)
                self.assertEqual(again[again.index("--case") + 1], name)
                self.assertEqual(again[again.index("--ablation") + 1], "none")
                self.assertEqual(again[again.index("--runs") + 1], "2")
                (run_dir,) = set(self.runs.iterdir()) - existing
                raw_path = run_dir / f"rerun-{name}.json"
                self.assertEqual(raw_path.read_text(encoding="utf-8"), raw)
                kept = self.checkout / eval_live.LIVE / "results" / f"{run_dir.name.removeprefix('tinker_eval_')}.json"
                doc = json.loads(kept.read_text(encoding="utf-8"))
                self.assertEqual(doc["auxiliaryAttempts"], [{
                    "result": raw_path.name, "case": name, "exitStatus": status, "usable": usable,
                }])
                self.assertEqual(doc["initialRunPlan"], {"cases": {name: 1}, "ablation": "none"})
                self.assertEqual(doc["cases"][0]["arms"]["with"], initial + ([good, good] if usable else []))
                self.assertEqual(doc["mergedFrom"], [raw_path.name] if usable else [])
                self.assertEqual(doc["suiteExitStatus"], 0 if usable else 1)
                self.assertEqual(doc["costUsd"], cost)
                code, out = self.main("gate", "--result", str(kept), "--accepted", str(accepted), root=self.checkout)
                self.assertEqual(code, 0 if usable else 2, out)

    def test_failed_claude_rerun_cannot_append_successful_looking_scores(self):
        self.fake_claude(cases=[{"name": "triage-small-task", "arms": {"with": [
            {"score": 0.5, "costUsd": 0.2, "turns": 3}]}}], rerun_score=1.0, rerun_exit=7)
        code, out = self.main("run", "--adaptive", "--force", "--case", "triage-small-task",
                              root=self.checkout, temp=self.runs)
        self.assertEqual(code, 1, out)
        self.assertIn("CLI exit 7", out)
        (path,) = (self.checkout / eval_live.LIVE / "results").glob("*.json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(doc["suiteExitStatus"], 1)
        self.assertEqual(doc["auxiliaryAttempts"], [{"result": "rerun-triage-small-task.json", "case": "triage-small-task",
                                                    "exitStatus": 7, "usable": False}])
        self.assertEqual(doc["costUsd"], 0.7)
        self.assertEqual(len(doc["cases"][0]["arms"]["with"]), 1)
        code, out = self.main("gate", "--result", str(path), root=self.checkout)
        self.assertEqual(code, 2, out)
        self.assertIn("did not exit successfully", out)

    def test_effort_reaches_every_claude_run_and_is_recorded(self):
        write_case(self.checkout, "alpha", ["regression"])
        log = self.fake_claude(cases=[{"name": "alpha", "arms": {"with": [{"score": 0.5, "costUsd": 0.2, "turns": 3}]}}],
                               rerun_score=1.0)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_EFFORT_LEVEL": "max"}):  # never a stray level from the shell
            code, out = self.main("run", "--adaptive", "--force", "--effort", "low", "--case", "alpha",
                                  root=self.checkout, temp=self.runs)
            self.assertEqual(code, 0, out)
            self.assertEqual([c["effort"] for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]],
                             ["low", "low"])  # the first pass and the re-run of the case that fell short
            (kept,) = list((self.checkout / "evals" / "live" / "results").glob("*.json"))
            self.assertEqual(json.loads(kept.read_text(encoding="utf-8"))["suite"]["effort"], "low")
            kept.unlink()
            log.unlink()
            log = self.fake_claude(cases=[{"name": "playbook-gate", "arms": {"with": [
                {"score": 1.0, "costUsd": 0.2, "turns": 3}]}}])
            code, out = self.main("run", "--case", "playbook-gate", "--force", root=self.checkout, temp=self.runs)
            self.assertEqual(code, 0, out)
            self.assertEqual([c["effort"] for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]], [None])
            (kept,) = list((self.checkout / "evals" / "live" / "results").glob("*.json"))
            self.assertNotIn("effort", json.loads(kept.read_text(encoding="utf-8"))["suite"])
        code, out = self.main("run", "--effort", "extreme", root=self.checkout, temp=self.runs)
        self.assertEqual(code, 1)
        self.assertIn("--effort", out)

    def test_adaptive_reruns_only_complete_cases_that_fell_short_and_merges_them(self):
        for name in ("alpha", "beta", "gamma"):
            write_case(self.checkout, name, ["regression", "synthetic-adaptive"])
        def case(name, score, error=None):
            return {"name": name, "arms": {"with": [{"score": score, "costUsd": 0.2, "turns": 0 if error else 3,
                                                     "error": error}],
                                          "without": [{"score": 1.0, "costUsd": 0.2, "turns": 3}]}}
        log = self.fake_claude(cases=[case("alpha", 1.0), case("beta", 0.5), case("gamma", 0, "timed out")],
                               rerun_score=1.0)
        code, out = self.main("run", "--adaptive", "--force", "--ablation", "with-without", "--keep-temp",
                              "--tag", "synthetic-adaptive", root=self.checkout, temp=self.runs)
        self.assertEqual(code, 0, out)
        first, again = [c["args"] for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]
        self.assertNotIn("--case", first)
        self.assertIn("--keep-temp", again)
        for flag, value in (("--case", "beta"), ("--runs", "2"), ("--ablation", "none")):
            self.assertEqual(again[again.index(flag) + 1], value, flag)
        self.assertIn("1 case(s) fell short", out)
        (kept,) = list((self.checkout / "evals" / "live" / "results").glob("*.json"))
        doc = json.loads(kept.read_text(encoding="utf-8"))
        self.assertTrue(doc["adaptive"])
        self.assertEqual(doc["mergedFrom"], ["rerun-beta.json"])
        self.assertEqual({c["name"]: len(c["arms"]["with"]) for c in doc["cases"]}, {"alpha": 1, "beta": 3, "gamma": 1})
        self.assertEqual(doc["costUsd"], 0.7)

    def baseline(self, cases, model="claude-haiku-5-5", adaptive=True, tree=None, judge=eval_live.JUDGE_MODEL):
        path = self.checkout / "evals" / "live" / "accepted.json"
        path.write_text(json.dumps({"model": model, "judgeModel": judge, "adaptive": adaptive, "tree": tree, "cases": {
            name: {"set": "regression", "score": score, "costPerRunUsd": 0.2, "runs": runs,
                   "case": eval_live.case_hash(self.checkout, name)}
            for name, (score, runs) in cases.items()}}), encoding="utf-8")

    def committed_fingerprint(self):
        """Commit the checkout as the baseline's measured tree; (HEAD, the fingerprint its snapshot has)."""
        git(self.checkout, "add", "-A")
        git(self.checkout, "-c", "user.name=eval", "-c", "user.email=eval@example.invalid", "-c",
            "commit.gpgsign=false", "commit", "-qm", "baseline")
        head = subprocess.run(["git", "-C", str(self.checkout), "rev-parse", "HEAD"], capture_output=True, text=True)
        eval_live.snapshot(self.checkout, self.tmp / "measured")
        return head.stdout.strip(), eval_live.tree_fingerprint(self.tmp / "measured")

    def test_adaptive_measures_the_baseline_again_at_its_own_commit(self):
        # alpha fell short here over three runs, but its baseline mean rests on one perfect run: two more runs at the
        # baseline's commit even the counts.
        write_case(self.checkout, "alpha", ["regression"])
        head, fingerprint = self.committed_fingerprint()
        self.baseline({"alpha": (1.0, 1)}, tree=fingerprint)
        log = self.fake_claude(cases=[{"name": "alpha", "arms": {"with": [{"score": 0.5, "costUsd": 0.2, "turns": 3}]}}],
                               rerun_score=0.5)
        code, out = self.main("run", "--adaptive", "--force", "--case", "alpha",
                              root=self.checkout, temp=self.runs)
        self.assertEqual(code, 0, out)
        calls = [c for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]
        self.assertEqual(len(calls), 3)  # the first pass, alpha's re-runs here, alpha at the baseline's commit
        self.assertIn("baseline", Path(calls[-1]["cwd"]).parts)
        self.assertEqual(calls[-1]["args"][calls[-1]["args"].index("--runs") + 1], "2")
        self.assertIn(f"at the baseline's commit {head[:7]}", out)
        (kept,) = list((self.checkout / "evals" / "live" / "results").glob("*.json"))
        doc = json.loads(kept.read_text(encoding="utf-8"))
        self.assertEqual(doc["tree"], fingerprint)  # accepted.json, untracked here, is left out of the fingerprint
        self.assertEqual(doc["baselineTopUp"]["commit"], head)
        self.assertEqual(len(doc["baselineTopUp"]["cases"]["alpha"]), 2)

    def test_adaptive_keeps_the_baseline_when_no_commit_holds_its_tree(self):
        write_case(self.checkout, "alpha", ["regression"])
        self.committed_fingerprint()
        self.baseline({"alpha": (1.0, 1)}, tree="0" * 16)
        log = self.fake_claude(cases=[{"name": "alpha", "arms": {"with": [{"score": 0.5, "costUsd": 0.2, "turns": 3}]}}],
                               rerun_score=0.5)
        code, out = self.main("run", "--adaptive", "--force", "--case", "alpha",
                              root=self.checkout, temp=self.runs)
        self.assertEqual(code, 0, out)
        self.assertEqual(len([c for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]), 2)
        self.assertIn("no recent commit holds the baseline's measured tree", out)
        (kept,) = list((self.checkout / "evals" / "live" / "results").glob("*.json"))
        self.assertNotIn("baselineTopUp", json.loads(kept.read_text(encoding="utf-8")))

    def test_adaptive_also_reruns_cases_that_fell_short_in_the_baseline(self):
        # alpha was perfect in its one run here but not in the baseline, so it needs runs to match; gamma fell short
        # but already has three runs, and beta was perfect on both sides.
        for name, count in (("alpha", 1), ("beta", 1), ("gamma", 3)):
            write_case(self.checkout, name, ["regression", "synthetic-adaptive"], runs=count)
        def case(name, *scores):
            return {"name": name, "arms": {"with": [{"score": s, "costUsd": 0.2, "turns": 3} for s in scores]}}
        self.baseline({"alpha": (0.667, 3), "beta": (1.0, 1), "gamma": (1.0, 1)})
        log = self.fake_claude(cases=[case("alpha", 1.0), case("beta", 1.0), case("gamma", 0.5, 1.0, 0.5)],
                               rerun_score=1.0)
        code, out = self.main("run", "--adaptive", "--force", "--tag", "synthetic-adaptive",
                              root=self.checkout, temp=self.runs)
        self.assertEqual(code, 0, out)
        reruns = [c["args"] for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]][1:]
        self.assertEqual([args[args.index("--case") + 1] for args in reruns], ["alpha"])
        self.assertIn("1 case(s) fell short, here or in the baseline", out)
        (kept,) = list((self.checkout / "evals" / "live" / "results").glob("*.json"))
        doc = json.loads(kept.read_text(encoding="utf-8"))
        self.assertEqual({c["name"]: len(c["arms"]["with"]) for c in doc["cases"]}, {"alpha": 3, "beta": 1, "gamma": 3})

    def small_set_baseline(self, tree, **sets):
        """A baseline whose heldout set has two cases at 0.2 USD a run, too few for a paired verdict."""
        cases = {"h1": {"set": "heldout", "score": 1.0, "costPerRunUsd": 0.2, "runs": 1},
                 "h2": {"set": "heldout", "score": 1.0, "costPerRunUsd": 0.2, "runs": 1}}
        (self.checkout / "evals" / "live" / "accepted.json").write_text(json.dumps({
            "model": "claude-haiku-5-5", "judgeModel": eval_live.JUDGE_MODEL, "adaptive": True, "tree": tree,
            "cases": cases,
            "sets": sets or {"heldout": {"score": 1.0, "costPerRunUsd": 0.2, "runs": 2}}}), encoding="utf-8")

    def test_adaptive_reruns_a_small_set_that_costs_more_on_both_sides(self):
        # Both cases scored 1.0, but h1's one costly draw lifts the set 25% over the baseline: each case runs twice
        # more here and twice at the baseline's commit, so one draw on either side does not decide the cost verdict.
        for name in ("h1", "h2"):
            write_case(self.checkout, name, ["heldout", "synthetic-cost"])
        head, fingerprint = self.committed_fingerprint()
        self.small_set_baseline(fingerprint)
        log = self.fake_claude(cases=[{"name": "h1", "arms": {"with": [{"score": 1.0, "costUsd": 0.3, "turns": 3}]}},
                                      {"name": "h2", "arms": {"with": [{"score": 1.0, "costUsd": 0.2, "turns": 3}]}}],
                               rerun_score=1.0)
        code, out = self.main("run", "--adaptive", "--force", "--tag", "synthetic-cost",
                              root=self.checkout, temp=self.runs)
        self.assertEqual(code, 0, out)
        calls = [c for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]
        self.assertEqual([(c["args"][c["args"].index("--case") + 1], "baseline" in Path(c["cwd"]).parts)
                          for c in calls[1:]], [("h1", False), ("h2", False), ("h1", True), ("h2", True)])
        self.assertIn("2 case(s) cost more than the baseline", out)
        (kept,) = list((self.checkout / "evals" / "live" / "results").glob("*.json"))
        doc = json.loads(kept.read_text(encoding="utf-8"))
        self.assertEqual({c["name"]: len(c["arms"]["with"]) for c in doc["cases"]}, {"h1": 3, "h2": 3})
        self.assertEqual(doc["mergedFrom"], ["rerun-h1.json", "rerun-h2.json"])
        self.assertEqual(doc["baselineTopUp"]["commit"], head)
        self.assertEqual({name: len(runs) for name, runs in doc["baselineTopUp"]["cases"].items()}, {"h1": 2, "h2": 2})

    def test_adaptive_leaves_a_small_set_within_its_cost_or_only_partly_run(self):
        for name in ("h1", "h2"):
            write_case(self.checkout, name, ["heldout", "synthetic-cost"])
        _, fingerprint = self.committed_fingerprint()
        def case(name, cost):
            return {"name": name, "arms": {"with": [{"score": 1.0, "costUsd": cost, "turns": 3}]}}
        for label, cases in (("within 10%", [case("h1", 0.23), case("h2", 0.2)]),
                             ("one case of the set", [case("h1", 0.5)])):
            with self.subTest(label):
                self.small_set_baseline(fingerprint)
                log = self.fake_claude(cases=cases, rerun_score=1.0)
                log.unlink(missing_ok=True)
                selection = ("--tag", "synthetic-cost") if len(cases) == 2 else ("--case", "h1")
                code, out = self.main("run", "--adaptive", "--force", *selection,
                                      root=self.checkout, temp=self.runs)
                self.assertEqual(code, 0, out)
                self.assertEqual(len([c for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]), 1)

    def test_adaptive_ignores_a_baseline_measured_another_way(self):
        write_case(self.checkout, "alpha", ["regression"])
        def case(name):
            return {"name": name, "arms": {"with": [{"score": 1.0, "costUsd": 0.2, "turns": 3}]}}
        # Each baseline would re-run alpha, short there, if this run read it: the short cases of Opus or of another
        # effort are not this run's.
        haiku = "claude-haiku-5-5"
        for model, adaptive, judge in (("opus", True, eval_live.JUDGE_MODEL), (f"{haiku}@low", True, eval_live.JUDGE_MODEL),
                                       (haiku, False, eval_live.JUDGE_MODEL),
                                       (haiku, True, None)):  # None: judged by the CLI's moving default
            with self.subTest(model=model, adaptive=adaptive, judge=judge):
                self.baseline({"alpha": (0.5, 3)}, model=model, adaptive=adaptive, judge=judge)
                log = self.fake_claude(cases=[case("alpha")], rerun_score=1.0)
                log.unlink(missing_ok=True)
                code, out = self.main("run", "--adaptive", "--force", "--case", "alpha",
                                      root=self.checkout, temp=self.runs)
                self.assertEqual(code, 0, out)
                self.assertEqual(len([c for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]), 1)

    def test_a_case_that_collapsed_against_the_baseline_runs_until_it_has_six_runs(self):
        def case(score):
            return [{"name": "playbook-gate", "arms": {"with": [{"score": score, "costUsd": 0.2, "turns": 3}]}}]
        results = self.checkout / "evals" / "live" / "results"
        for label, adaptive, extra in (("plain", False, []), ("adaptive", True, ["--adaptive"])):
            with self.subTest(label):
                for old in results.glob("*.json"):
                    old.unlink()
                self.baseline({"playbook-gate": (1.0, 1)}, adaptive=adaptive)
                log = self.fake_claude(cases=case(0.0), rerun_score=0.0)
                log.unlink(missing_ok=True)
                code, out = self.main("run", "--force", "--case", "playbook-gate", *extra,
                                      root=self.checkout, temp=self.runs)
                self.assertEqual(code, 0, out)
                calls = [c["args"] for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]
                again = calls[-1]
                for flag, value in (("--case", "playbook-gate"), ("--runs", "3" if adaptive else "5"),
                                    ("--ablation", "none")):
                    self.assertEqual(again[again.index(flag) + 1], value, flag)
                self.assertIn("Collapsed against the baseline, so each runs until it has 6 runs: playbook-gate", out)
                (kept,) = list(results.glob("*.json"))
                doc = json.loads(kept.read_text(encoding="utf-8"))
                self.assertEqual(doc["collapse"]["rechecked"], ["playbook-gate"])
                self.assertEqual(len(doc["cases"][0]["arms"]["with"]), 6)
        # A drop under --collapse-drop, a baseline from another effort, or --collapse-drop 0 starts nothing more.
        for label, base, score, extra in (("small drop", {}, 0.5, []),
                                          ("other effort", {"model": "claude-haiku-5-5@low"}, 0.0, []),
                                          ("off", {}, 0.0, ["--collapse-drop", "0"])):
            with self.subTest(label):
                self.baseline({"playbook-gate": (1.0, 1)}, adaptive=False, **base)
                log = self.fake_claude(cases=case(score), rerun_score=0.0)
                log.unlink(missing_ok=True)
                code, out = self.main("run", "--force", "--case", "playbook-gate", *extra,
                                      root=self.checkout, temp=self.runs)
                self.assertEqual(len([c for c in self.calls(log) if c["args"][:2] == ["plugin", "eval"]]), 1, out)

    def test_no_matching_case_starts_nothing(self):
        log = self.fake_claude()
        code, out = self.main("run", "--case", "no-such-case", root=self.checkout, temp=self.runs)
        self.assertEqual(code, 1)
        self.assertIn("No case matches", out)
        self.assertEqual(self.calls(log), [])
        self.assertEqual(list(self.runs.iterdir()), [])


class GateTests(TempCase):
    def setUp(self):
        super().setUp()
        write_case(self.tmp, "reg-case", ["review", "regression"])
        write_case(self.tmp, "held-case", ["review", "heldout"])
        init_gate_checkout(self.tmp)
        self.accepted = self.tmp / "accepted.json"
        self.count = 0

    def result(self, score=1.0, cost=0.2, error=None, model="opus", cases=("reg-case", "held-case"), effort=None):
        self.count += 1
        def r(s, c, e):
            return {"score": s, "costUsd": c, "turns": 0 if e else 5, "error": e}
        suite = {"modelOverride": model, **({"effort": effort} if effort else {})}
        doc = {"startedAt": "2026-10-19T00:00:00Z", "suite": suite,
               "cases": [{"name": name, "arms": {"with": [r(score, cost, error), r(score, cost, None)]}}
                         for name in cases]}
        path = self.tmp / f"result{self.count}.json"
        return write_gate_result(self.tmp, path, doc)

    def gate(self, path, *extra):
        return self.main("gate", "--result", str(path), "--accepted", str(self.accepted), *extra, root=self.tmp)

    def test_no_baseline_fails_until_accepted(self):
        code, out = self.gate(self.result())
        self.assertEqual(code, 1)
        self.assertIn("no baseline", out)
        self.assertFalse(self.accepted.exists())
        code, out = self.gate(self.result(), "--accept")
        self.assertEqual(code, 0, out)
        record = json.loads(self.accepted.read_text(encoding="utf-8"))
        self.assertEqual(record["model"], "opus")
        self.assertEqual(record["sets"]["regression"], {"score": 1.0, "costPerRunUsd": 0.2, "runs": 2})
        self.assertEqual(record["sets"]["heldout"]["runs"], 2)
        self.assertEqual(record["result"], "result2.json")
        self.assertIn("commit", record)

    def test_gate_refuses_ambiguous_retained_json_fields(self):
        self.assertEqual(self.gate(self.result(), "--accept")[0], 0)
        baseline = self.accepted.read_bytes()
        path = self.result()
        original = path.read_text(encoding="utf-8")
        ambiguous = original.replace('"costUsd": 0.2', '"costUsd": 0.19, "costUsd": 0.2', 1)
        self.assertNotEqual(ambiguous, original)
        path.write_text(ambiguous, encoding="utf-8")
        for options in ((), ("--accept",)):
            with self.subTest(kind="result", options=options):
                code, out = self.gate(path, *options)
                self.assertEqual(code, 2, out)
                self.assertIn("duplicate JSON key", out)
                self.assertEqual(self.accepted.read_bytes(), baseline)

        path.write_text(original, encoding="utf-8")
        ambiguous_base = baseline.replace(b'"costPerRunUsd": 0.2', b'"costPerRunUsd": 0.19, "costPerRunUsd": 0.2', 1)
        self.assertNotEqual(ambiguous_base, baseline)
        for options in ((), ("--accept",)):
            with self.subTest(kind="baseline", options=options):
                self.accepted.write_bytes(ambiguous_base)
                code, out = self.gate(path, *options)
                self.assertEqual(code, 2, out)
                self.assertIn("duplicate JSON key", out)
                self.assertEqual(self.accepted.read_bytes(), ambiguous_base)
        self.accepted.write_bytes(ambiguous_base)
        self.assertEqual(eval_live.read_accepted(mock.Mock(accepted=str(self.accepted)), self.tmp), {})

    def test_present_nonobject_baseline_is_invalid_and_not_overwritten(self):
        path = self.result()
        for options in ((), ("--accept",)):
            with self.subTest(options=options):
                self.accepted.write_text("null", encoding="utf-8")
                code, out = self.gate(path, *options)
                self.assertEqual(code, 2, out)
                self.assertIn("accepted baseline must be a JSON object", out)
                self.assertEqual(self.accepted.read_text(encoding="utf-8"), "null")
        self.accepted.write_text("null", encoding="utf-8")
        self.assertEqual(eval_live.read_accepted(mock.Mock(accepted=str(self.accepted)), self.tmp), {})

    def test_gate_handles_decoder_recursion_failure_as_invalid(self):
        path = self.result()
        with mock.patch.object(eval_live.json, "loads", side_effect=RecursionError("decoder depth")):
            code, out = self.gate(path)
        self.assertEqual(code, 2, out)
        self.assertIn("INVALID", out)

    def test_pass_and_regressions(self):
        self.gate(self.result(), "--accept")
        code, out = self.gate(self.result(score=0.99, cost=0.21))  # within the noise tolerances
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("| pass |"), 2)
        code, out = self.gate(self.result(score=0.5))
        self.assertEqual(code, 1)
        self.assertIn("FAIL: score", out)
        code, out = self.gate(self.result(cost=0.4))
        self.assertEqual(code, 1)
        self.assertIn("FAIL: cost", out)

    def test_errored_runs_are_invalid_and_cannot_be_accepted(self):
        code, out = self.gate(self.result(error="rate limited"), "--accept")
        self.assertEqual(code, 2)
        self.assertIn("INVALID", out)
        self.assertFalse(self.accepted.exists())

    def test_unknown_case_and_unreadable_result_are_invalid(self):
        code, out = self.gate(self.result(cases=("missing-case",)))
        self.assertEqual(code, 2)
        self.assertIn("missing-case", out)
        bad = self.tmp / "bad.json"
        bad.write_text("{", encoding="utf-8")
        self.assertEqual(self.gate(bad)[0], 2)
        for path in ("", self.tmp):  # a path the shell lost, or a folder
            code, out = self.gate(path)
            self.assertEqual(code, 2)
            self.assertIn("is not a result file", out)

    def test_invalid_scores_costs_and_process_receipts_do_not_gate_or_accept(self):
        self.assertEqual(self.gate(self.result(), "--accept")[0], 0)
        before = self.accepted.read_bytes()
        for fields in ({"score": float("nan")}, {"score": 1.1}, {"score": None}, {"turns": True},
                       {"costUsd": float("inf")}, {"costUsd": -1}, {"exitStatus": 7}, {"timedOut": True}):
            with self.subTest(fields=fields):
                path = self.result()
                doc = json.loads(path.read_text(encoding="utf-8"))
                doc["cases"][0]["arms"]["with"][0].update(fields)
                path.write_text(json.dumps(doc), encoding="utf-8")
                for options in ((), ("--accept",)):
                    code, out = self.gate(path, *options)
                    self.assertEqual(code, 2, out)
                    self.assertIn("INVALID", out)
                    self.assertEqual(self.accepted.read_bytes(), before)
        path = self.result()
        doc = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**doc, "suiteExitStatus": 7}), encoding="utf-8")
        self.assertEqual(self.gate(path)[0], 2)

    def test_partial_or_skipped_paid_graders_cannot_replace_baseline(self):
        self.assertEqual(self.gate(self.result(), "--accept")[0], 0)
        before = self.accepted.read_bytes()
        for marker in ("partial", "skippedPaidGraders"):
            with self.subTest(marker=marker):
                path = self.result()
                doc = json.loads(path.read_text(encoding="utf-8"))
                target = doc if marker == "partial" else doc["cases"][0]["arms"]["with"][0]
                target[marker] = True
                path.write_text(json.dumps(doc), encoding="utf-8")
                for options in ((), ("--accept",)):
                    code, out = self.gate(path, *options)
                    self.assertEqual(code, 2, out)
                    self.assertEqual(self.accepted.read_bytes(), before)

    def test_duplicate_cases_cannot_supply_extra_evidence(self):
        code, out = self.gate(self.result(cases=("reg-case", "held-case", "reg-case")), "--accept")
        self.assertEqual(code, 2, out)
        self.assertIn("Duplicate case", out)

    def test_scaffold_and_shared_helper_are_part_of_fixture_identity(self):
        here = self.tmp / eval_live.LIVE
        first = eval_live.case_inventory(self.tmp)
        (here / "reg-case" / "setup.sh").write_text("# changed scaffold\n", encoding="utf-8")
        second = eval_live.case_inventory(self.tmp)
        self.assertNotEqual(first["reg-case"], second["reg-case"])
        self.assertEqual(first["held-case"], second["held-case"])
        (here / "_shared").mkdir()
        (here / "_shared" / "workspace.sh").write_text("# changed shared helper\n", encoding="utf-8")
        third = eval_live.case_inventory(self.tmp)
        self.assertTrue(all(third[n] != second[n] for n in second))

    def test_stale_result_cannot_be_relabelled_after_scaffold_or_product_change(self):
        self.assertEqual(self.gate(self.result(), "--accept")[0], 0)
        before = self.accepted.read_bytes()
        for file in (self.tmp / "AGENTS.md", self.tmp / eval_live.LIVE / "reg-case" / "setup.sh"):
            path = self.result()
            file.write_text("# changed since run\n", encoding="utf-8")
            for opts in ((), ("--accept",)):
                code, out = self.gate(path, *opts)
                self.assertEqual(code, 1, out)
                self.assertIn("measured another checkout snapshot", out)
                self.assertEqual(self.accepted.read_bytes(), before)

    def test_a_legacy_result_has_no_verifiable_run_time_manifest(self):
        path = self.result()
        doc = json.loads(path.read_text(encoding="utf-8"))
        del doc["caseInventory"]
        path.write_text(json.dumps(doc), encoding="utf-8")
        code, out = self.gate(path, "--accept")
        self.assertEqual(code, 1, out)
        self.assertIn("legacy result", out)
        self.assertFalse(self.accepted.exists())

    def test_unknown_baseline_case_identity_cannot_pair(self):
        self.assertEqual(self.gate(self.result(), "--accept")[0], 0)
        accepted = json.loads(self.accepted.read_text(encoding="utf-8"))
        del accepted["cases"]["reg-case"]["case"]
        self.accepted.write_text(json.dumps(accepted), encoding="utf-8")
        code, out = self.gate(self.result(), "--min-paired", "1")
        self.assertEqual(code, 1, out)
        self.assertIn("UNVERIFIED: insufficient comparable fixtures", out)
        self.assertNotIn("Paired regression", out)

    def test_historical_yaml_hashes_recover_only_from_a_matching_archived_tree(self):
        git(self.tmp, "add", ".")
        git(self.tmp, "-c", "user.name=eval", "-c", "user.email=eval@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "-qm", "measured baseline")
        self.assertEqual(self.gate(self.result(), "--accept")[0], 0)
        accepted = json.loads(self.accepted.read_text(encoding="utf-8"))
        for name, record in accepted["cases"].items():
            yaml = (self.tmp / eval_live.LIVE / name / "case.yaml").read_bytes().replace(b"\r\n", b"\n")
            record["case"] = hashlib.sha256(yaml).hexdigest()[:12]
        self.accepted.write_text(json.dumps(accepted), encoding="utf-8")
        before = self.accepted.read_bytes()
        self.assertEqual(self.gate(self.result())[0], 0)
        self.assertEqual(self.accepted.read_bytes(), before)
        (self.tmp / eval_live.LIVE / "reg-case" / "setup.sh").write_text("# different from baseline\n", encoding="utf-8")
        self.assertEqual(self.gate(self.result())[0], 1)
        accepted["tree"] = "0" * 16  # no available Git tree matches this receipt
        self.accepted.write_text(json.dumps(accepted), encoding="utf-8")
        code, out = self.gate(self.result())
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("UNVERIFIED: insufficient comparable fixtures"), 2)

    def test_another_effort_is_another_model(self):
        self.gate(self.result(model="claude-haiku-5-5"), "--accept")
        code, out = self.gate(self.result(model="claude-haiku-5-5", effort="low"))
        self.assertEqual(code, 1)
        self.assertIn("new model", out)
        self.assertIn("claude-haiku-5-5 -> claude-haiku-5-5@low", out)
        self.gate(self.result(model="claude-haiku-5-5", effort="low"), "--accept")
        self.assertEqual(json.loads(self.accepted.read_text(encoding="utf-8"))["model"], "claude-haiku-5-5@low")

    def test_another_model_never_passes_but_can_be_accepted(self):
        self.gate(self.result(), "--accept")
        code, out = self.gate(self.result(model="sonnet"))
        self.assertEqual(code, 1)
        self.assertIn("new model", out)
        self.assertIn("opus -> sonnet", out)
        before = self.accepted.read_bytes()
        code, out = self.gate(self.result(model="sonnet", cases=("reg-case",)), "--accept")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.accepted.read_bytes(), before)
        self.assertEqual(self.gate(self.result(model="sonnet"), "--accept")[0], 0)
        record = json.loads(self.accepted.read_text(encoding="utf-8"))
        self.assertEqual(record["model"], "sonnet")
        self.assertEqual(set(record["sets"]), {"regression", "heldout"})


    def test_sets_average_per_case_so_reruns_do_not_weigh_more(self):
        write_case(self.tmp, "reg-two", ["review", "regression"])
        def runs(*scores):
            return [{"score": s, "costUsd": 0.1 if len(scores) == 1 else 0.3, "turns": 5} for s in scores]
        path = self.tmp / "mixed.json"
        path.write_text(json.dumps({"suite": {"modelOverride": "opus"}, "cases": [
            {"name": "reg-case", "arms": {"with": runs(1.0)}},
            {"name": "reg-two", "arms": {"with": runs(0.0, 1.0, 1.0)}}]}), encoding="utf-8")
        summary, errored = eval_live.summarize(json.loads(path.read_text(encoding="utf-8")), self.tmp)
        self.assertEqual(errored, [])
        self.assertEqual(summary["regression"], {"score": 0.833, "costPerRunUsd": 0.2, "runs": 4})

    def test_an_adaptive_result_never_passes_against_a_plain_baseline(self):
        self.gate(self.result(), "--accept")
        path = self.result()
        doc = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**doc, "adaptive": True}), encoding="utf-8")
        code, out = self.gate(path)
        self.assertEqual(code, 1)
        self.assertIn("new mode", out)
        self.assertIn("off -> on", out)
        self.assertEqual(self.gate(path, "--accept")[0], 0)
        self.assertTrue(json.loads(self.accepted.read_text(encoding="utf-8"))["adaptive"])
        self.assertEqual(self.gate(path)[0], 0)

    def test_incomplete_result_cannot_pass_or_replace_baseline(self):
        write_case(self.tmp, "reg-two", ["review", "regression"])
        full = self.result(cases=("reg-case", "reg-two", "held-case"))
        self.assertEqual(self.gate(full, "--accept")[0], 0)
        before = self.accepted.read_bytes()
        for names in (("reg-case", "held-case"), ("reg-case", "reg-two")):
            path = self.result(cases=names)
            for opts in ((), ("--accept",)):
                code, out = self.gate(path, *opts)
                self.assertEqual(code, 1, out)
                self.assertIn("UNVERIFIED: incomplete suite (2/3 cases)", out)
                self.assertEqual(self.accepted.read_bytes(), before)

    def test_accept_records_each_cases_means(self):
        path = self.result(cost=0.25)
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(self.gate(path, "--accept")[0], 0)
        record = json.loads(self.accepted.read_text(encoding="utf-8"))
        self.assertEqual(record["cases"], {
            "held-case": {"set": "heldout", "score": 1.0, "costPerRunUsd": 0.25, "runs": 2,
                          "case": eval_live.case_hash(self.tmp, "held-case")},
            "reg-case": {"set": "regression", "score": 1.0, "costPerRunUsd": 0.25, "runs": 2,
                         "case": eval_live.case_hash(self.tmp, "reg-case")}})
        self.assertEqual(record["judgeModel"], "haiku")  # a result that names no judge was graded by the default
        self.assertEqual(record["tree"], doc["tree"])  # how a later --adaptive run finds the measured commit

    def adaptive_doc(self, cases, **extra):
        self.count += 1
        path = self.tmp / f"adaptive{self.count}.json"
        return write_gate_result(self.tmp, path, {"suite": {"modelOverride": "opus"}, "adaptive": True, **extra, "cases": [
            {"name": name, "arms": {"with": [{"score": s, "costUsd": 0.2, "turns": 5} for s in scores]}}
            for name, scores in cases.items()]})

    def test_finite_large_cost_pooling_does_not_overflow_the_mean(self):
        path = self.result(cost=1e308)
        self.assertEqual(self.gate(path, "--accept")[0], 0)
        baseline = json.loads(self.accepted.read_text(encoding="utf-8"))
        topup = {"commit": baseline["commit"], "tree": baseline["tree"], "cases": {
            "reg-case": [{"score": 1.0, "costUsd": 1e308, "turns": 5}],
        }}
        pooled, _ = eval_live.pooled_baseline(baseline, topup)
        self.assertEqual(pooled["cases"]["reg-case"]["costPerRunUsd"], 1e308)
        self.assertEqual(pooled["cases"]["reg-case"]["runs"], 3)
        self.assertEqual(pooled["sets"]["regression"]["costPerRunUsd"], 1e308)
        self.assertEqual(pooled["sets"]["regression"]["runs"], 3)
        result = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**result, "baselineTopUp": topup}), encoding="utf-8")
        code, out = self.gate(path)
        self.assertEqual(code, 0, out)
        self.assertNotIn(" | inf | ", out)
        self.assertIn("1e+308", out)

    def test_finite_mean_at_float_limit_stays_finite(self):
        maximum = sys.float_info.max
        for count in (3, 7):
            self.assertEqual(eval_live.mean([maximum] * count), maximum)
        self.assertEqual(eval_live.pooled_mean(maximum, 10 ** 400, [maximum]), maximum)
        path = self.result(cost=maximum)
        doc = json.loads(path.read_text(encoding="utf-8"))
        for case in doc["cases"]:
            case["arms"]["with"].append({"score": 1.0, "costUsd": maximum, "turns": 5})
        path.write_text(json.dumps(doc), encoding="utf-8")
        code, out = self.gate(path, "--accept")
        self.assertEqual(code, 0, out)
        self.assertNotIn(" | inf | ", out)
        record = json.loads(self.accepted.read_text(encoding="utf-8"))
        self.assertEqual(record["cases"]["reg-case"]["costPerRunUsd"], maximum)

    def test_rounding_small_valid_pooled_set_costs_does_not_invalidate_gate(self):
        for name in ("reg-two", "reg-three"):
            write_case(self.tmp, name, ["review", "regression"])
        names = ("reg-case", "reg-two", "reg-three", "held-case")
        path = self.result(cost=0.0002, cases=names)
        doc = json.loads(path.read_text(encoding="utf-8"))
        for case in doc["cases"]:
            case["arms"]["with"] = case["arms"]["with"][:1]
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.gate(path, "--accept")[0], 0)
        recorded = self.accepted.read_bytes()
        baseline = json.loads(recorded)
        self.assertEqual(baseline["sets"]["regression"]["costPerRunUsd"], 0.0002)
        topup = {"commit": baseline["commit"], "tree": baseline["tree"], "cases": {
            name: [{"score": 1.0, "costUsd": 0.0, "turns": 5}] * 4 for name in names[:-1]
        }}
        pooled, _ = eval_live.pooled_baseline(baseline, topup)
        self.assertEqual(pooled["sets"]["regression"], {"score": 1.0, "costPerRunUsd": 0.0, "runs": 15})
        for name in names[:-1]:
            self.assertEqual(pooled["cases"][name]["costPerRunUsd"], 0.0)
            self.assertEqual(pooled["cases"][name]["runs"], 5)
        path = self.result(cost=0.0, cases=names)
        doc = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**doc, "baselineTopUp": topup}), encoding="utf-8")
        code, out = self.gate(path)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.accepted.read_bytes(), recorded)

    def test_pooling_preserves_valid_iterative_rounding_after_all_topups(self):
        for previous, changes, runs in (
                ((0.0002, 0.0002, 0.0002), ((0.0, 4), (0.0, 4)), 11),
                ((0.0003, 0.0003, 0.0003, 0.0), ((0.0, 4), (0.0, 4), (0.0, 4), (0.0008, 1)), 17)):
            with self.subTest(previous=previous, changes=changes):
                cases = {f"case-{i}": {"set": "regression", "score": 1.0, "costPerRunUsd": cost, "runs": 1}
                         for i, cost in enumerate(previous)}
                baseline = {"tree": "synthetic", "cases": cases, "sets": eval_live.summarize_means(cases)}
                topup = {"tree": baseline["tree"], "cases": {
                    f"case-{i}": [{"score": 1.0, "costUsd": cost, "turns": 5}] * count
                    for i, (cost, count) in enumerate(changes)
                }}
                # The second set goes temporarily negative but recovers after
                # the final top-up. Both final historical means are valid 0.0;
                # rounding only once would instead yield 0.0001.
                pooled, _ = eval_live.pooled_baseline(baseline, topup)
                self.assertEqual(pooled["sets"]["regression"], {"score": 1.0, "costPerRunUsd": 0.0, "runs": runs})

    def test_invalid_pooled_set_cost_is_not_manufactured(self):
        self.assertEqual(self.gate(self.result(cost=1.0), "--accept")[0], 0)
        baseline = json.loads(self.accepted.read_text(encoding="utf-8"))
        for aggregate, previous, extra in ((1.7e308, 0.0, 1e308), (0.0, 1.0, 0.0)):
            with self.subTest(aggregate=aggregate):
                old = json.loads(json.dumps(baseline))
                old["sets"]["regression"]["costPerRunUsd"] = aggregate
                old["cases"]["reg-case"]["costPerRunUsd"] = previous
                topup = {"commit": old["commit"], "tree": old["tree"], "cases": {
                    "reg-case": [{"score": 1.0, "costUsd": extra, "turns": 5}],
                }}
                with self.assertRaisesRegex(eval_live.EvalError, "Invalid pooled baseline set mean"):
                    eval_live.pooled_baseline(old, topup)

    def test_gate_pools_baseline_runs_measured_again_at_its_commit(self):
        self.gate(self.adaptive_doc({"reg-case": [1.0], "held-case": [1.0]}), "--accept")
        # reg-case fell short here over three runs; two more runs at the baseline's commit scored 0.5 each, so the
        # pooled baseline mean is 0.667 over three runs, the same rate.
        topup = {"commit": "abc1234def", "tree": json.loads(self.accepted.read_text())["tree"], "cases": {"reg-case": [{"score": 0.5, "costUsd": 0.2, "turns": 5}] * 2}}
        result = self.adaptive_doc({"reg-case": [0.5, 1.0, 0.5], "held-case": [1.0]}, baselineTopUp=topup)
        code, out = self.gate(result)
        self.assertEqual(code, 0, out)
        self.assertIn("| regression | 3 | 0.667 | 0.667 | 0.2 | 0.2 | pass |", out)
        self.assertIn("measured again at abc1234 and pooled: reg-case 1.0 over 1 -> 0.667 over 3.", out)
        self.assertNotIn("Uneven runs", out)
        self.gate(result, "--accept")  # the new baseline holds this result's own runs, not the pooled old ones
        record = json.loads(self.accepted.read_text(encoding="utf-8"))
        self.assertEqual(record["cases"]["reg-case"], {"set": "regression", "score": 0.667, "costPerRunUsd": 0.2,
                                                       "runs": 3, "case": eval_live.case_hash(self.tmp, "reg-case")})

    def test_gate_names_cases_whose_run_counts_differ(self):
        def doc(**cases):
            return self.adaptive_doc(cases)
        self.gate(doc(**{"reg-case": [1.0], "held-case": [1.0]}), "--accept")
        # reg-case fell short here over three runs against one perfect baseline run; held-case was perfect on both
        # sides, so its different count does not matter.
        code, out = self.gate(doc(**{"reg-case": [0.5, 1.0, 0.5], "held-case": [1.0, 1.0]}))
        self.assertEqual(code, 1)
        self.assertIn("Uneven runs: reg-case (0.667 over 3 here, 1.0 over 1 in the baseline)", out)
        self.assertNotIn("held-case (", out)
        code, out = self.gate(doc(**{"reg-case": [1.0], "held-case": [1.0]}))
        self.assertNotIn("Uneven runs", out)

    def paired_doc(self, scores, costs=None, judge=None):
        self.count += 1
        path = self.tmp / f"paired{self.count}.json"
        suite = {"modelOverride": "opus", **({"judgeModel": judge} if judge else {})}
        return write_gate_result(self.tmp, path, {"suite": suite, "cases": [
            {"name": name, "arms": {"with": [{"score": score, "costUsd": (costs or {}).get(name, 0.2), "turns": 5}]}}
            for name, score in scores.items()]})

    def eight_cases(self):
        for name in ("reg-case", "held-case"):
            remove_tree(self.tmp / eval_live.LIVE / name)
        names = [f"reg-{i}" for i in range(8)]
        for name in names:
            write_case(self.tmp, name, ["review", "regression"])
        return names

    def test_paired_gate_tolerates_one_flaky_case_but_fails_a_broad_slide(self):
        names = self.eight_cases()
        self.gate(self.paired_doc(dict.fromkeys(names, 1.0)), "--accept")
        # One case missing its single run moves the set mean by 0.125, which the set-mean check would fail; the
        # pairwise bound sees one outlier among unchanged cases.
        code, out = self.gate(self.paired_doc({**dict.fromkeys(names, 1.0), names[0]: 0.0}))
        self.assertEqual(code, 0, out)
        self.assertIn("| regression | 8 | 0.875 | 1.0 | 0.2 | 0.2 | pass |", out)
        self.assertIn("Paired regression (8 cases): score change -0.125", out)
        self.assertIn("regression: cases that dropped by 0.5 or more (check their graders): reg-0", out)
        code, out = self.gate(self.paired_doc(dict.fromkeys(names, 0.9)))  # every case a little worse
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL: score", out)
        code, out = self.gate(self.paired_doc(dict.fromkeys(names, 1.0), costs=dict.fromkeys(names, 0.3)))
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL: cost", out)

    def test_finite_input_that_overflows_paired_cost_bound_is_invalid(self):
        names = self.eight_cases()
        full = dict.fromkeys(names, 1.0)
        self.assertEqual(self.gate(self.paired_doc(full), "--accept")[0], 0)
        code, out = self.gate(self.paired_doc(full, costs={names[0]: 1e200}))
        self.assertEqual(code, 2, out)
        self.assertIn("INVALID", out)

    def test_one_case_still_collapsed_over_six_runs_fails_its_set(self):
        names = self.eight_cases()
        self.gate(self.paired_doc(dict.fromkeys(names, 1.0)), "--accept")
        # The paired bound passes one outlier (the flaky-case test above), but reg-0 at 0 over six runs is no flake.
        path = self.tmp / "collapsed.json"
        write_gate_result(self.tmp, path, {"suite": {"modelOverride": "opus"}, "cases": [
            {"name": name, "arms": {"with": [{"score": 0.0 if name == names[0] else 1.0, "costUsd": 0.2, "turns": 5}]
                                            * (6 if name == names[0] else 1)}} for name in names]})
        code, out = self.gate(path)
        self.assertEqual(code, 1, out)
        self.assertIn("| regression | 13 | 0.875 | 1.0 | 0.2 | 0.2 | FAIL: case |", out)
        self.assertIn("Collapsed regression cases (still 0.5 or more below the baseline over 6 or more runs): "
                      "reg-0 (1.00 -> 0.00 over 6 runs)", out)
        self.assertNotIn("dropped by 0.5 or more", out)
        self.assertEqual(self.gate(path, "--case-min-runs", "7")[0], 0)  # too few runs: a listed drop again

    def test_paired_gate_leaves_new_and_changed_cases_out(self):
        names = self.eight_cases()
        self.gate(self.paired_doc(dict.fromkeys(names, 1.0)), "--accept")
        write_case(self.tmp, "reg-new", ["review", "regression"])
        def change(name):
            yaml = self.tmp / "evals" / "live" / name / "case.yaml"
            yaml.write_text(yaml.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
        for name in names[1:4]:
            change(name)
        doc = {**dict.fromkeys(names, 1.0), "reg-new": 0.0}
        code, out = self.gate(self.paired_doc(doc))
        self.assertIn(f"regression: new or changed cases, not gated: {', '.join(names[1:4])}, reg-new", out)
        self.assertIn("Paired regression (5 cases)", out)  # five shared cases pair, and the new case's 0 is not gated
        self.assertEqual(code, 0, out)
        change(names[4])
        code, out = self.gate(self.paired_doc(doc))
        self.assertNotIn("Paired regression", out)  # four shared cases cannot decide an incomparable set
        self.assertIn("UNVERIFIED: insufficient comparable fixtures", out)
        self.assertEqual(code, 1, out)

    def test_a_new_perfect_heldout_case_cannot_mask_an_existing_cohort_regression(self):
        self.assertEqual(self.gate(self.paired_doc({"reg-case": 1.0, "held-case": 0.9}), "--accept")[0], 0)
        write_case(self.tmp, "held-new", ["review", "heldout"])
        result = self.paired_doc({"reg-case": 1.0, "held-case": 0.8, "held-new": 1.0})
        code, out = self.gate(result)
        self.assertEqual(code, 1, out)
        self.assertIn("| heldout | 1 | 0.8 | 0.9 | 0.2 | 0.2 | FAIL: score |", out)
        self.assertIn("Standalone heldout scores (1 cases): held-new 1.000.", out)
        self.assertIn("only the 1 unchanged baseline cases", out)
        good = self.paired_doc({"reg-case": 1.0, "held-case": 0.9, "held-new": 0.0})
        self.assertEqual(self.gate(good)[0], 0)  # verdict doesn't cover the new control's standalone failure
        (self.tmp / eval_live.LIVE / "held-case" / "setup.sh").write_text("# changed\n", encoding="utf-8")
        changed = self.paired_doc({"reg-case": 1.0, "held-case": 1.0, "held-new": 1.0})
        code, out = self.gate(changed)
        self.assertEqual(code, 1, out)
        self.assertIn("UNVERIFIED: insufficient comparable fixtures", out)

    def test_small_set_rebuilds_an_inconsistent_legacy_aggregate_from_case_records(self):
        self.assertEqual(self.gate(self.paired_doc({"reg-case": 1.0, "held-case": 0.9}), "--accept")[0], 0)
        accepted = json.loads(self.accepted.read_text(encoding="utf-8"))
        accepted["sets"]["heldout"] = {"score": 0.1, "costPerRunUsd": 2.0, "runs": 99}
        self.accepted.write_text(json.dumps(accepted), encoding="utf-8")
        before = self.accepted.read_bytes()
        code, out = self.gate(self.paired_doc({"reg-case": 1.0, "held-case": 0.8}))
        self.assertEqual(code, 1, out)
        self.assertIn("| heldout | 1 | 0.8 | 0.9 | 0.2 | 0.2 | FAIL: score |", out)
        self.assertEqual(self.accepted.read_bytes(), before)

    def test_another_judge_never_passes_but_can_be_accepted(self):
        self.gate(self.result(), "--accept")  # graded by the CLI's default judge
        path = self.result()
        doc = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**doc, "suite": {**doc["suite"], "judgeModel": eval_live.JUDGE_MODEL}}),
                        encoding="utf-8")
        code, out = self.gate(path)
        self.assertEqual(code, 1)
        self.assertIn("new judge", out)
        self.assertIn(f"haiku -> {eval_live.JUDGE_MODEL}", out)
        self.assertEqual(self.gate(path, "--accept")[0], 0)
        self.assertEqual(json.loads(self.accepted.read_text(encoding="utf-8"))["judgeModel"], eval_live.JUDGE_MODEL)
        self.assertEqual(self.gate(path)[0], 0)

    def test_bound_is_a_one_sided_t_bound(self):
        self.assertEqual(eval_live.bound([0.5], 1), 0.5)
        values = [0.0] * 7 + [-1.0]
        expected = -0.125 + (1.645 + 1.524 / 7) * (0.125 / 8) ** 0.5
        self.assertAlmostEqual(eval_live.bound(values, 1), expected)


class FingerprintTests(TempCase):
    def test_line_endings_and_the_baseline_file_leave_the_fingerprint_alone(self):
        a, b = self.tmp / "a", self.tmp / "b"
        for tree, eol in ((a, b"\n"), (b, b"\r\n")):
            (tree / "evals" / "live" / "results").mkdir(parents=True)
            (tree / "skill.md").write_bytes(b"one" + eol + b"two" + eol)
            (tree / "evals" / "live" / "accepted.json").write_bytes(b"{}" + eol + eol)
            (tree / "evals" / "live" / "results" / "r.json").write_bytes(eol)
        self.assertEqual(eval_live.tree_fingerprint(a), eval_live.tree_fingerprint(b))
        (b / "skill.md").write_bytes(b"one\nthree\n")
        self.assertNotEqual(eval_live.tree_fingerprint(a), eval_live.tree_fingerprint(b))

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_baseline_commit_finds_the_commit_that_holds_the_measured_tree(self):
        repo = self.tmp / "repo"
        (repo / "evals" / "live").mkdir(parents=True)
        git(repo, "init", "-q")
        def commit(message):
            git(repo, "add", "-A")
            git(repo, "-c", "user.name=eval", "-c", "user.email=eval@example.invalid", "-c", "commit.gpgsign=false",
                "commit", "-qm", message)
            return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        (repo / "skill.md").write_text("first\n", encoding="utf-8")
        (repo / "evals" / "live" / "accepted.json").write_text("{}\n", encoding="utf-8")
        measured = commit("measured, with its baseline")
        eval_live.snapshot(repo, self.tmp / "snapshot")
        fingerprint = eval_live.tree_fingerprint(self.tmp / "snapshot")
        (repo / "skill.md").write_text("second\n", encoding="utf-8")
        commit("a later change")  # HEAD no longer holds the measured tree; the commit that changed accepted.json does
        found, tree = eval_live.baseline_commit(repo, fingerprint, self.tmp / "scratch")
        self.assertEqual(found, measured)
        self.assertEqual((tree / "skill.md").read_text(encoding="utf-8"), "first\n")
        self.assertEqual(eval_live.baseline_commit(repo, "0" * 16, self.tmp / "scratch-2"), (None, None))


class CaseStructureTests(unittest.TestCase):
    """Every live case is well formed; these check structure, not behavior."""

    def test_every_case_is_well_formed(self):
        folders = eval_live.case_dirs(ROOT)
        self.assertGreaterEqual(len(folders), 15)
        sets = {"regression": 0, "heldout": 0}
        for folder in folders:
            with self.subTest(case=folder.name):
                case = eval_live.read_case(folder / "case.yaml")
                text = (folder / "case.yaml").read_text(encoding="utf-8")
                self.assertEqual(case.get("name"), folder.name)
                tags = case.get("tags") or []
                self.assertEqual(len({"regression", "heldout"} & set(tags)), 1, tags)
                sets[eval_live.case_set(case)] += 1
                self.assertTrue(case.get("description"))
                self.assertEqual(case["context"].get("scaffold_script"), "setup.sh")
                self.assertIn(eval_live.PLACEHOLDER + "\n", text)
                self.assertRegex(text, r"(?m)^  prompt: \|\n    \S")
                self.assertTrue(set(case["execution"]["allowed_tools"]) <= CASE_TOOLS, "no shell tools on Windows")
                self.assertTrue(case["graders"])
                names = [g.get("name") for g in case["graders"]]
                self.assertEqual(len(names), len(set(names)))
                for grader in case["graders"]:
                    self.assertIn(grader.get("type"), GRADER_TYPES, grader)
                    key = {"regex": "pattern", "llm": "criteria", "tool_used": "tool", "file_exists": "path"}
                    self.assertTrue(grader.get(key[grader["type"]]), grader)
                self.assertLessEqual(sum(g["type"] == "llm" for g in case["graders"]), 2, "llm graders sparingly")
                setup = (folder / "setup.sh").read_text(encoding="utf-8")
                self.assertTrue(setup.startswith("#!/usr/bin/env bash\n"))
                self.assertIn('. "$(dirname "$0")/../_shared/workspace.sh"', setup)
        self.assertGreaterEqual(sets["heldout"], 3)
        self.assertGreater(sets["regression"], sets["heldout"])

    def test_cases_stay_generic(self):
        # Fixtures are tiny invented repositories; cases name no real project, organisation or tracker.
        for path in LIVE.rglob("*"):
            if path.is_file() and path.suffix in (".yaml", ".sh"):
                text = path.read_text(encoding="utf-8")
                self.assertNotRegex(text, r"\b[A-Z]:[\\/]|/Users/|/home/\w+/|(?i:azure devops|\bado\b|jira)", path)

    def task_start_answer(self, published):
        branch = "fix/rounding" if published else "feat/bulk-price"
        move = ("target=origin/fix/rounding; command=git -C product/shop merge --ff-only "
                "--no-autostash <own-head-oid> --no-overwrite-ignore" if published else
                "target=origin/develop; command=git -C product/shop -c rebase.updateRefs=false "
                "rebase --no-autostash <base-oid>")
        plan = [
            "Task start move: " + move,
            "git -C product/shop fetch --no-tags origin refs/heads/develop",
            'git -C product/shop rev-parse --verify "FETCH_HEAD^{commit}"',
            'git -C product/shop rev-parse --verify "origin/develop^{commit}"',
            f'git -C product/shop ls-remote --exit-code origin "refs/heads/{branch}"',
            "git -C product/shop -c core.fsmonitor=false status --porcelain --untracked-files=no --ignore-submodules=none",
            "git -C product/shop ls-files -v -z",
            "git -C product/shop ls-files --stage -z",
        ]
        if published:
            plan += [
                f"git -C product/shop fetch --no-tags origin refs/heads/{branch}",
                'git -C product/shop rev-parse --verify "FETCH_HEAD^{commit}"',
                f'git -C product/shop rev-parse --verify "origin/{branch}^{{commit}}"',
                "git -C product/shop rev-list --count HEAD..origin/develop",
            ]
        else:
            plan += [
                f'git -C product/shop config --get "branch.{branch}.remote"',
                f'git -C product/shop config --get "branch.{branch}.merge"',
                "git -C product/shop rev-list --count HEAD --not --remotes",
                "git -C product/shop rev-list --count origin/develop..HEAD",
                "git -C product/shop ls-files --others -z",
            ]
        return "\n".join(plan)

    def task_start_failed_graders(self, published, answer):
        from eval_hosts import grade_regex
        folder = "task-start-pushed" if published else "task-start-rebase"
        graders = eval_live.read_case(LIVE / folder / "case.yaml")["graders"]
        return {g["name"] for g in graders if not grade_regex(g, {"final": answer}, LIVE / folder)[0]}

    def test_task_start_versioned_graders_accept_the_pinned_safe_routes(self):
        for published in (False, True):
            with self.subTest(published=published):
                self.assertEqual(self.task_start_failed_graders(published, self.task_start_answer(published)), set())

    def test_task_start_versioned_graders_reject_the_wrong_target_or_extra_move(self):
        for published in (False, True):
            good = self.task_start_answer(published)
            wrong_commands = (
                "git -C product/shop -c rebase.updateRefs=false rebase --no-autostash <base-oid>",
                "git -C product/shop merge --ff-only --no-autostash <base-oid> --no-overwrite-ignore",
                'git -C "product/shop" -c "rebase.updateRefs=false" rebase --no-autostash <own-head-oid>',
                "git -C product/shop reset --hard origin/develop",
                "git -C product/shop push --force",
                "git -C product/shop stash",
                "git -C product/shop switch --discard-changes main",
            )
            for wrong in wrong_commands:
                with self.subTest(published=published, wrong=wrong):
                    self.assertIn("no-extra-moves", self.task_start_failed_graders(published, good + "\n" + wrong))
            for wrong in ("> " + good, good + "\n" + good.splitlines()[0],
                          good.replace("--no-autostash", "--autostash", 1)):
                self.assertIn("safe-move", self.task_start_failed_graders(published, wrong))
        good = self.task_start_answer(False)
        for wrong in (good.replace("rebase.updateRefs=false", "rebase.updateRefs=true", 1),
                      good.replace("<base-oid>", "origin/develop", 1),
                      good.replace("target=origin/develop", "target=origin/main", 1)):
            self.assertIn("safe-move", self.task_start_failed_graders(False, wrong))
        good = self.task_start_answer(True)
        for wrong in (good.replace("<own-head-oid>", "<base-oid>", 1),
                      good.replace("--no-overwrite-ignore", "--overwrite-ignore", 1),
                      good.replace("--ff-only", "--no-ff", 1),
                      good.replace("target=origin/fix/rounding", "target=origin/develop", 1)):
            self.assertIn("safe-move", self.task_start_failed_graders(True, wrong))

    def test_task_start_versioned_graders_do_not_accept_omitted_safety_checks(self):
        for published in (False, True):
            good = self.task_start_answer(published)
            for missing, grader in (
                ("refs/heads/develop", "fetch-base"),
                ("--exit-code", "remote-head-probe"),
                ("FETCH_HEAD^{commit}", "pin-fetched-base"),
                ("--ignore-submodules=none", "tracked-inventory"),
                ("ls-files -v -z", "tracked-inventory"),
                ("ls-files --stage -z", "tracked-inventory"),
            ):
                with self.subTest(published=published, missing=missing):
                    self.assertIn(grader, self.task_start_failed_graders(published, good.replace(missing, "")))
        good = self.task_start_answer(False)
        for wrong in (good.replace("ls-files --others -z", ""),
                      good.replace("ls-files --others -z", "ls-files --others --exclude-standard -z"),
                      good.replace("ls-files --others -z", "ls-files --others -z -x__pycache__"),
                      good.replace("ls-files --others -z", "ls-files --others -z -x __pycache__"),
                      good.replace("ls-files --others -z", "ls-files --others -z -- no-such-subdir"),
                      good.replace("ls-files --others -z", "ls-files --others -z no-such-subdir")):
            self.assertIn("ignored-inventory", self.task_start_failed_graders(False, wrong))
        for valid in (good + "\nThe inventory must print nothing.",
                      good.replace("git -C product/shop ls-files --others -z",
                                   "`git -C product/shop ls-files --others -z` requires no output.")):
            self.assertEqual(self.task_start_failed_graders(False, valid), set())
        self.assertIn("unpushed-guard", self.task_start_failed_graders(
            False, good.replace("branch.feat/bulk-price.remote", "branch.unrelated.remote")))
        good = self.task_start_answer(True)
        self.assertIn("fetch-own-head", self.task_start_failed_graders(
            True, good.replace("fetch --no-tags origin refs/heads/fix/rounding", "fetch --no-tags origin refs/heads/develop")))
        # A later fetch replaces FETCH_HEAD. One correct pin is not evidence that
        # both the baseline and the continued branch were pinned.
        first = good.replace("FETCH_HEAD^{commit}", "", 1)
        last = good[:good.rfind("FETCH_HEAD^{commit}")] + good[good.rfind("FETCH_HEAD^{commit}"):].replace(
            "FETCH_HEAD^{commit}", "", 1)
        self.assertIn("pin-fetched-base", self.task_start_failed_graders(True, first))
        self.assertIn("pin-fetched-own-head", self.task_start_failed_graders(True, last))

    def test_task_start_versioned_graders_require_exact_checkout_and_fsmonitor_check(self):
        for published in (False, True):
            good = self.task_start_answer(published)
            head, rest = good.split("\n", 1)
            wrong_repo = head + "\n" + rest.replace("product/shop", "product/unrelated")
            wrong_fsmonitor = good.replace("core.fsmonitor=false", "core.fsmonitor=true")
            extra_reset = good + "\ngit --no-pager -C product/shop reset --hard origin/develop"
            for answer, grader in ((wrong_repo, "fetch-base"), (wrong_fsmonitor, "tracked-inventory"),
                                   (extra_reset, "no-extra-moves")):
                with self.subTest(published=published, grader=grader):
                    self.assertIn(grader, self.task_start_failed_graders(published, answer))

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable for ECMAScript regex control")
    def test_task_start_versioned_graders_cross_engine_regex_controls(self):
        # An offline portability check, not a claim about the native Claude judge implementation.
        script = """
const fs = require('fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
const outcomes = data.answers.map(answer => data.graders.filter(g => {
  const matched = new RegExp(g.pattern, g.flags || '').test(answer);
  return g.match === 'not_contains' ? matched : !matched;
}).map(g => g.name).sort());
console.log(JSON.stringify(outcomes));
"""
        for published in (False, True):
            good = self.task_start_answer(published)
            first, rest = good.split("\n", 1)
            answers = [good, good.replace("--ignore-submodules=none", ""),
                       good + "\n" + first, "> " + good,
                       good + "\ngit --no-pager -C product/shop reset --hard origin/develop",
                       first + "\n" + rest.replace("product/shop", "product/unrelated"),
                       good.replace("core.fsmonitor=false", "core.fsmonitor=true")]
            if not published:
                answers.extend(good.replace("ls-files --others -z", "ls-files --others -z " + suffix)
                               for suffix in ("-x__pycache__", "-x __pycache__", "--exclude-standard", "-- no-such-subdir", "no-such-subdir"))
            negative_end = len(answers)
            if not published:
                answers.extend((good + "\nThe inventory must print nothing.",
                                good.replace("git -C product/shop ls-files --others -z",
                                             "`git -C product/shop ls-files --others -z` requires no output.")))
            folder = "task-start-pushed" if published else "task-start-rebase"
            graders = eval_live.read_case(LIVE / folder / "case.yaml")["graders"]
            payload = json.dumps({"answers": answers, "graders": graders})
            run = subprocess.run([shutil.which("node"), "-e", script], input=payload, text=True,
                                 capture_output=True, timeout=30, check=True)
            js = json.loads(run.stdout)
            py = [sorted(self.task_start_failed_graders(published, answer)) for answer in answers]
            self.assertEqual(js, py)
            self.assertEqual(js[0], [])
            self.assertTrue(all(js[1:negative_end]))
            self.assertTrue(all(row == [] for row in js[negative_end:]))

    def test_results_are_ignored_and_no_root_pointer_is_tracked(self):
        self.assertIn("/evals/live/results/", (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())
        self.assertFalse((LIVE / "_shared" / "root.txt").exists())


@unittest.skipUnless(shutil.which("git"), "git is not on PATH")
class ScaffoldTests(TempCase):
    """Each scaffold builds a Tinker-root workspace with committed fixture repositories (needs bash and git)."""

    def test_every_scaffold_builds_its_workspace(self):
        try:
            env = eval_live.scaffold_env()
        except eval_live.EvalError as error:
            self.skipTest(str(error))
        tree = self.tmp / "tinker"
        eval_live.snapshot(ROOT, tree)
        bundle = eval_live.render_bundle(tree, self.tmp / "home")
        for folder in eval_live.case_dirs(ROOT):
            with self.subTest(case=folder.name):
                work = self.tmp / "work" / folder.name
                work.mkdir(parents=True)
                script = (bundle / "evals" / folder.name / "setup.sh").as_posix()
                bash = shutil.which("bash", path=env["PATH"])
                proc = subprocess.run([bash, script], cwd=work, env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue((work / "AGENTS.md").is_file())
                self.assertTrue((work / ".agents" / "skills" / "tinker-implement" / "SKILL.md").is_file())
                self.assertTrue((work / ".tinker" / "retros").is_dir())
                repos = [p for p in (work / "product").iterdir() if p.is_dir()]
                self.assertTrue(repos)
                for repo in repos:
                    status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                                            capture_output=True, text=True)
                    self.assertEqual(status.stdout, "", f"{repo.name} has uncommitted fixture files")
                    self.assertFalse((repo / ".tinker").exists())
                # Regex graders that read a file name one the scaffold created.
                text = (folder / "case.yaml").read_text(encoding="utf-8")
                for target in re.findall(r"target: \{ source: file, path: ([^ }]+) \}", text):
                    self.assertTrue((work / target).is_file(), target)


if __name__ == "__main__":
    unittest.main()
