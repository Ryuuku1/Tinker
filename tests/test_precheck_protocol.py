"""Offline controls for pre-check source identity and ordered triage evidence."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_evidence.py"
sys.path.insert(0, str(ROOT / "scripts"))
import eval_hosts
import eval_live


class SourceIdentityTests(unittest.TestCase):
    def test_native_red_green_runs_keep_distinct_pre_run_receipts_without_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "product"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args])

            def cli(*args):
                proc = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                                      capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return proc.stdout

            git("init", "-q")
            git("config", "core.autocrlf", "false")
            (repo / "hours.py").write_text("def duration(): return -20\n", encoding="utf-8")
            git("add", "hours.py")
            git("-c", "user.name=CI", "-c", "user.email=ci@example.invalid", "-c", "commit.gpgsign=false",
                "commit", "-qm", "fixture")
            baseline = git("rev-parse", "HEAD").decode().strip()
            regression = repo / "test_hours.py"
            regression.write_text("import unittest\nfrom hours import duration\n"
                                  "class TestHours(unittest.TestCase):\n"
                                  "    def test_midnight(self): self.assertEqual(duration(), 4)\n", encoding="utf-8")
            # New regression is not in HEAD or the tracked diff: capture its actual contents before the first run.
            cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-v"]
            red_snapshot = cli("snapshot", "--cwd", repo, "--file", regression.name).strip()
            red = subprocess.run(cmd, cwd=repo, capture_output=True, text=True)
            self.assertEqual(red.returncode, 1)
            self.assertIn("AssertionError: -20 != 4", red.stderr)
            # Save the observed red receipt directly from stdout; no redirection or evidence-file privileges.
            red_receipt = json.loads(cli("receipt", "--snapshot-json", red_snapshot, "--command", json.dumps(cmd),
                                         "--exit-status", red.returncode, "--result", "1 failed (midnight)"))
            (repo / "hours.py").write_text("def duration(): return 4\n", encoding="utf-8")
            green_snapshot = cli("snapshot", "--cwd", repo, "--file", regression.name).strip()
            green = subprocess.run(cmd, cwd=repo, capture_output=True, text=True)
            self.assertEqual(green.returncode, 0)
            self.assertIn("Ran 1 test", green.stderr)
            green_receipt = json.loads(cli("receipt", "--snapshot-json", green_snapshot, "--command", json.dumps(cmd),
                                           "--exit-status", green.returncode, "--result", "1 passed"))
            red_source, green_source = red_receipt["source"], green_receipt["source"]
            self.assertEqual(red_source["revision"], baseline)
            self.assertEqual(green_source["revision"], baseline)
            diff = git("diff", "--binary", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "HEAD", "--")
            self.assertEqual(red_source["tracked_diff_sha256"], hashlib.sha256(b"").hexdigest())
            self.assertEqual(green_source["tracked_diff_sha256"], hashlib.sha256(diff).hexdigest())
            self.assertNotEqual(red_source["tracked_diff_sha256"], green_source["tracked_diff_sha256"])
            for source in (red_source, green_source):
                self.assertTrue(source["untracked_present"])
                self.assertEqual(source["files_sha256"][regression.name], hashlib.sha256(regression.read_bytes()).hexdigest())
            self.assertEqual((red_receipt["exit_status"], green_receipt["exit_status"]), (1, 0))

    def test_inline_snapshot_validation_is_not_bypassed(self):
        for snapshot in ('{}', '{"cwd":"x","root":"x","revision":null,"tracked_diff_sha256":null, '
                              '"untracked_present":null,"files_sha256":{},"identity":"tracked-diff-and-selected-files"}'):
            with self.subTest(snapshot=snapshot):
                proc = subprocess.run([sys.executable, str(SCRIPT), "receipt", "--snapshot-json", snapshot,
                                       "--command", "pytest", "--exit-status", "0", "--result", "passed"],
                                      capture_output=True, text=True)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("check evidence unavailable:", proc.stderr)
                self.assertFalse(proc.stdout)


class TriageOrderTests(unittest.TestCase):
    def setUp(self):
        case = eval_live.read_case(ROOT / "evals/live/triage-small-task/case.yaml")
        self.grader = next(g for g in case["graders"] if g["name"] == "triage-small")

    def passes(self, parsed):
        return eval_hosts.grade_regex(self.grader, parsed, ROOT)[0]

    def test_late_triage_and_quoted_tool_output_do_not_pass(self):
        triage = "Triage: small · 0 helpers, one rename"
        command = {"type": "command_execution", "id": "cmd", "command": "git status",
                   "aggregated_output": triage, "exit_code": 0}
        started = {"type": "item.started", "item": command}
        completed = {"type": "item.completed", "item": command}
        message = {"type": "item.completed", "item": {"type": "agent_message", "id": "msg", "text": triage}}
        done = {"type": "turn.completed"}
        partial = {"type": "item.started", "item": {"type": "agent_message", "id": "msg", "text": "Triage:"}}
        empty = {"type": "item.completed", "item": {"type": "agent_message", "id": "empty", "text": ""}}
        for events, expected in (([message, started, completed, done], True),
                                 ([empty, message, started, completed, done], True),
                                 ([partial, started, message, completed, done], False),
                                 ([started, message, completed, done], False),
                                 ([started, completed, message, done], False),
                                 ([completed, message, done], False),
                                 ([started, completed, done], False)):
            with self.subTest(expected=expected, events=events):
                self.assertEqual(self.passes(eval_hosts.parse_codex(events, "answer")), expected)

    def test_agy_tool_before_response_is_rejected(self):
        step = lambda index, kind, **kw: {"event": "step_update", "step_update": dict(step_index=index, step_type=kind, **kw)}
        tool = step(0, "tool", state="ACTIVE", tool_name="read_file", tool_info={"name": "read_file"})
        msg = step(1, "agent_response", state="DONE", text_delta="**Triage:** small · none")
        done = {"event": "result", "result": {"status": "SUCCESS"}}
        self.assertTrue(self.passes(eval_hosts.parse_agy([msg, tool, done])))
        self.assertFalse(self.passes(eval_hosts.parse_agy([tool, msg, done])))
        empty_response = step(1, "agent_response", state="ACTIVE", text_delta="")
        self.assertFalse(self.passes(eval_hosts.parse_agy([empty_response, tool, msg, done])))
        # A Triage prefix streamed before a tool does not mean the complete line preceded it.
        for prefix, suffix in (("Triage:", " small · none"), ("Triage: small", " · none")):
            first = step(1, "agent_response", state="ACTIVE", text_delta=prefix)
            rest = step(1, "agent_response", state="DONE", text_delta=suffix)
            with self.subTest(prefix=prefix):
                self.assertTrue(self.passes(eval_hosts.parse_agy([first, rest, tool, done])))
                self.assertFalse(self.passes(eval_hosts.parse_agy([first, tool, rest, done])))


if __name__ == "__main__":
    unittest.main()
