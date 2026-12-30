"""Codex and agy eval tests: recorded host output under tests/fixtures/eval_hosts stands in for the hosts and a fake
`claude` for the judge, so no test spends model usage.

These prove the parsing of each host's event stream, the local graders and their per-host mapping (a tool with no
observable event is n/a, never a pass), the judge's vote reading, and that the gate never compares or accepts across
hosts; they do not run a case against a model.
"""
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import eval_hosts  # noqa: E402
import eval_live  # noqa: E402
from test_eval_live import PYTHON, TempCase as _TempCase, git, init_gate_checkout, write_case, write_gate_result  # noqa: E402

class TempCase(_TempCase):
    def setUp(self):
        super().setUp()
        self.tmp = self.tmp.resolve()  # canonicalize trusted system temp aliases before creating fixtures


FIXTURES = ROOT / "tests" / "fixtures" / "eval_hosts"
FAKE_JUDGE = r'''
import json, sys
from pathlib import Path
here = Path(__file__).resolve().parent
replies = json.loads((here / "judge.json").read_text(encoding="utf-8"))
count = here / "count.txt"
n = int(count.read_text()) if count.exists() else 0
count.write_text(str(n + 1))
with open(here / "judge.log", "a", encoding="utf-8") as log:
    log.write(json.dumps({"args": sys.argv[1:], "stdin": sys.stdin.read()}) + "\n")
print(json.dumps({"type": "result", "result": replies[n % len(replies)], "total_cost_usd": 0.001}))
sys.exit(int((here / "exit.txt").read_text(encoding="utf-8")))
'''


def case_of(name):
    return eval_live.read_case(ROOT / "evals" / "live" / name / "case.yaml")


def copy_fixture(name, dest):
    shutil.copytree(FIXTURES / name, dest)
    (dest / "work").mkdir(exist_ok=True)
    return dest


class CaseFileTests(unittest.TestCase):
    def test_every_case_has_a_prompt_and_python_compiles_its_patterns(self):
        for folder in eval_live.case_dirs(ROOT):
            with self.subTest(case=folder.name):
                self.assertTrue(eval_hosts.case_prompt(folder / "case.yaml").strip())
                for grader in eval_live.read_case(folder / "case.yaml")["graders"]:
                    if grader.get("pattern"):
                        re.compile(str(grader["pattern"]), eval_hosts.regex_flags(str(grader.get("flags") or "")))
                    if grader.get("input_match"):
                        re.compile(str(grader["input_match"]))
                    for key in ("target", "focus"):
                        value = eval_hosts.inline_map(grader.get(key))
                        if isinstance(value, dict):
                            self.assertEqual(value.get("source"), "file", grader)
                            self.assertTrue(value.get("path"), grader)

    def test_prompt_block_is_dedented_and_stops_at_graders(self):
        prompt = eval_hosts.case_prompt(ROOT / "evals" / "live" / "triage-small-task" / "case.yaml")
        self.assertTrue(prompt.startswith("In product/tally: rename"))
        self.assertIn("\n\n(This run is unattended", prompt)
        self.assertNotIn("graders", prompt)

    def test_every_grader_resolves_per_host(self):
        """The mapping note: each grader is local, mapped to a host event, or n/a on that host."""
        table = {}
        for folder in eval_live.case_dirs(ROOT):
            for grader in eval_live.read_case(folder / "case.yaml")["graders"]:
                key = grader["type"] if grader["type"] != "tool_used" else f"tool_used:{grader['tool']}"
                for host, tools in eval_hosts.TOOL_MAP.items():
                    if grader["type"] == "tool_used":
                        how = tools.get(grader["tool"], "n/a")
                        how = "file diff" if how == "diff" else "n/a" if how == "n/a" else "events " + "/".join(how)
                    else:
                        how = "judge (claude -p)" if grader["type"] == "llm" else "local"
                    table.setdefault(key, {})[host] = how
        self.assertEqual(table["regex"], {"codex": "local", "agy": "local"})
        self.assertEqual(table["file_exists"], {"codex": "local", "agy": "local"})
        self.assertEqual(table["tool_used:Write"], {"codex": "file diff", "agy": "file diff"})
        self.assertEqual(table["tool_used:Edit"], {"codex": "file diff", "agy": "file diff"})
        self.assertEqual(table["tool_used:Read"], {"codex": "n/a", "agy": "events read_file/view_file"})
        self.assertEqual(table["tool_used:Agent"], {"codex": "n/a", "agy": "events invoke_subagent"})
        self.assertEqual(table["tool_used:Skill"], {"codex": "n/a", "agy": "n/a"})


class CodexParseTests(unittest.TestCase):
    def setUp(self):
        self.events = eval_hosts.events_of(FIXTURES / "codex-simple-question" / "events.jsonl")

    def test_recorded_run_parses(self):
        answer = (FIXTURES / "codex-simple-question" / "answer.txt").read_text(encoding="utf-8")
        parsed = eval_hosts.parse_codex(self.events, answer)
        self.assertIsNone(parsed["error"])
        self.assertEqual(parsed["final"], answer)
        self.assertGreater(parsed["usage"].get("input_tokens", 0), 0)
        self.assertGreater(parsed["turns"], 0)
        self.assertTrue(all(name == "shell" for name, _ in parsed["tools"]))

    def test_a_run_without_turn_completed_or_an_answer_fails(self):
        cut = [e for e in self.events if e.get("type") != "turn.completed"]
        self.assertEqual(eval_hosts.parse_codex(cut, "answer")["error"], "no turn.completed")
        self.assertEqual(eval_hosts.parse_codex(self.events, "")["error"], "empty -o answer")
        failed = self.events + [{"type": "turn.failed", "error": {"message": "You've hit your usage limit."}}]
        self.assertIn("usage limit", eval_hosts.parse_codex(failed, "answer")["error"])


class AgyParseTests(unittest.TestCase):
    def setUp(self):
        self.events = eval_hosts.events_of(FIXTURES / "agy-simple-question" / "events.jsonl")

    def test_recorded_run_parses(self):
        parsed = eval_hosts.parse_agy(self.events)
        self.assertIsNone(parsed["error"])
        # the last answer step, as Claude's last message; the earlier status lines stay in the trace only
        self.assertTrue(parsed["final"].startswith("In `product/shop`, `apply_discount` rejects negative prices"))
        self.assertNotIn("Triage:", parsed["final"])
        self.assertRegex(parsed["trace"], r"^Triage: small")
        self.assertEqual(parsed["turns"], 9)
        self.assertEqual(parsed["usage"]["total_tokens"], 80876)
        names = [name for name, _ in parsed["tools"]]
        self.assertEqual((names.count("read_file"), names.count("run_command"), names.count("invoke_subagent")),
                         (10, 2, 1))  # each step once, though it streams ACTIVE then DONE or ERROR
        self.assertEqual(parsed["init"]["model"], "gemini-4-hydrogen-xhigh")

    def test_latest_answer_must_complete_even_when_result_reports_success(self):
        def response(index, state, text):
            return {"event": "step_update", "step_update": {"step_index": index,
                    "step_type": "agent_response", "state": state, "text_delta": text}}

        result = {"event": "result", "result": {"status": "SUCCESS"}}
        previous = response(1, "DONE", "earlier status")
        for state, text in (("ACTIVE", "unfinished"), ("ERROR", "interrupted"),
                            (None, "unverified"), ("DONE", "")):
            with self.subTest(state=state, text=text):
                events = [previous, response(2, state, text), result]
                parsed = eval_hosts.parse_agy(events)
                self.assertIsNotNone(parsed["error"])
                self.assertEqual(parsed["final"], "")
        tool_error = {"event": "step_update", "step_update": {"step_index": 0,
                      "step_type": "tool", "state": "ERROR", "tool_name": "read_file"}}
        parsed = eval_hosts.parse_agy([tool_error, previous, response(2, "ACTIVE", "hel"),
                                       response(2, "DONE", "lo"), result])
        self.assertIsNone(parsed["error"])
        self.assertEqual(parsed["final"], "hello")
        self.assertEqual(parsed["turns"], 2)

    def test_out_of_order_and_malformed_step_indices_cannot_mask_incomplete_answer(self):
        def response(index, state, text):
            return {"event": "step_update", "step_update": {"step_index": index,
                    "step_type": "agent_response", "state": state, "text_delta": text}}

        result = {"event": "result", "result": {"status": "SUCCESS"}}
        for events in (
            [response(2, "ACTIVE", "unfinished"), response(1, "DONE", "earlier"), result],
            [response(None, "ACTIVE", "partial"), response(None, "DONE", "another"), result],
            [response(None, "DONE", "nameless"), result],
            [response(True, "DONE", "bool"), result],
            [response(-1, "DONE", "negative"), result],
            [response("1", "DONE", "string"), result],
        ):
            with self.subTest(events=events):
                self.assertIsNotNone(eval_hosts.parse_agy(events)["error"])
        parsed = eval_hosts.parse_agy([response(2, "DONE", "latest"), response(1, "DONE", "earlier"), result])
        self.assertIsNone(parsed["error"])
        self.assertEqual(parsed["final"], "latest")

    def test_recorded_final_step_without_done_is_invalid(self):
        final_index = max(e["step_update"]["step_index"] for e in self.events
                          if e.get("event") == "step_update" and
                          e["step_update"].get("step_type") == "agent_response")
        for state in ("ACTIVE", "ERROR", None):
            with self.subTest(state=state):
                events = [dict(e, step_update=dict(e["step_update"], state=state))
                          if e.get("event") == "step_update" and
                          e["step_update"].get("step_index") == final_index and
                          e["step_update"].get("state") == "DONE" else e for e in self.events]
                self.assertIsNotNone(eval_hosts.parse_agy(events)["error"])

    def test_a_run_without_a_good_result_fails(self):
        cut = [e for e in self.events if e.get("event") != "result"]
        self.assertEqual(eval_hosts.parse_agy(cut)["error"], "no result event")
        bad = [{"event": "result", "result": dict(e["result"], status="ERROR", error="quota")}
               if e.get("event") == "result" else e for e in self.events]
        self.assertEqual(eval_hosts.parse_agy(bad)["error"], "result status ERROR: quota")

    def test_a_turn_ended_by_a_permission_request_is_an_error_despite_success(self):
        events = eval_hosts.events_of(FIXTURES / "agy-triage-small-task" / "events.jsonl")
        self.assertEqual(next(e["result"]["status"] for e in events if e.get("event") == "result"), "SUCCESS")
        self.assertEqual(eval_hosts.parse_agy(events)["error"], "stopped on a permission request: read_file")


class GradeTests(TempCase):
    def test_recorded_codex_run_grades_with_na_tools_out_of_the_score(self):
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        run = eval_hosts.grade_run("codex", case_of("simple-question"), folder)
        verdicts = {g["name"]: g["pass"] for g in run["graders"]}
        self.assertIsNone(verdicts["no-subagent"])  # Agent has no observable event on codex: n/a, not a pass
        self.assertIn("n/a", next(g["explanation"] for g in run["graders"] if g["name"] == "no-subagent"))
        self.assertTrue(verdicts["no-product-edits"])
        self.assertTrue(verdicts["no-checkpoint-for-a-question"])
        self.assertIsNone(run["error"])
        applicable = [g for g in run["graders"] if g["pass"] is not None]
        self.assertEqual(run["score"], round(sum(g["weight"] for g in applicable if g["pass"])
                                             / sum(g["weight"] for g in applicable), 4))
        self.assertEqual(run["costUsd"], 0)
        self.assertNotIn("exitStatus", run)  # legacy traces lacked a native process receipt

    def test_recorded_agy_run_counts_its_subagent_and_reads(self):
        folder = copy_fixture("agy-simple-question", self.tmp / "run")
        run = eval_hosts.grade_run("agy", case_of("simple-question"), folder)
        verdicts = {g["name"]: g["pass"] for g in run["graders"]}
        self.assertFalse(verdicts["no-subagent"])  # it delegated after its shell was denied: invoke_subagent
        self.assertTrue(verdicts["answers-from-source"] and verdicts["half-up"])
        self.assertEqual((run["score"], run["error"]), (0.8333, None))
        parsed = eval_hosts.parse_agy(eval_hosts.events_of(folder / "events.jsonl"))
        read = {"tool": "Read", "input_match": r"product[\\/]+shop[\\/]+shop[\\/]+pricing\.py"}
        self.assertEqual(eval_hosts.grade_tool_used(read, "agy", parsed, []), (True, "Read called 1x (expected 1..inf)"))

    def test_recorded_agy_permission_stop_is_invalid_not_a_score(self):
        folder = copy_fixture("agy-triage-small-task", self.tmp / "run")
        run = eval_hosts.grade_run("agy", case_of("triage-small-task"), folder)
        self.assertIsNone(run["score"])
        self.assertEqual(run["error"], "stopped on a permission request: read_file")

    def test_diff_maps_new_files_to_write_and_changed_or_deleted_ones_to_edit(self):
        work = self.tmp / "work"
        (work / "product" / "shop" / ".git").mkdir(parents=True)
        (work / "product" / "shop" / "a.py").write_text("a = 1\n", encoding="utf-8")
        (work / "product" / "shop" / "gone.py").write_text("x\n", encoding="utf-8")
        before = eval_hosts.files_of(work)
        (work / "product" / "shop" / "a.py").write_text("a = 2\n", encoding="utf-8")
        (work / "product" / "shop" / "gone.py").unlink()
        (work / ".tinker" / "tasks").mkdir(parents=True)
        (work / ".tinker" / "tasks" / "t.md").write_text("Slice 1\nSlice 2\n", encoding="utf-8")
        (work / "product" / "shop" / ".git" / "index").write_text("ignored", encoding="utf-8")
        events = eval_hosts.changes(work, before)
        self.assertEqual([(e["tool"], e["input"]["file_path"].split("work/")[1]) for e in events],
                         [("Write", ".tinker/tasks/t.md"), ("Edit", "product/shop/a.py"),
                          ("Edit", "product/shop/gone.py")])
        parsed = {"tools": [], "final": "", "trace": ""}
        slices = {"tool": "Write", "input_match": r'"file_path"\s*:\s*"[^"]*\.tinker[\\/]+tasks[\\/]+[^"]*"'
                                                 r'[\s\S]*[Ss]lice\s*1\b[\s\S]*[Ss]lice\s*2\b'}
        self.assertTrue(eval_hosts.grade_tool_used(slices, "agy", parsed, events)[0])
        edits = {"tool": "Edit", "input_match": "product[\\\\/]", "min": 0, "max": 0}
        self.assertEqual(eval_hosts.grade_tool_used(edits, "codex", parsed, events),
                         (False, "Edit called 2x (expected 0..0)"))

    def test_workspace_rejects_symlink_to_disposable_sibling(self):
        work = self.tmp / "work"
        work.mkdir()
        sentinel = self.tmp / "sentinel.txt"
        sentinel.write_text("SYNTHETIC OUTSIDE DATA\n", encoding="utf-8")
        try:
            (work / "linked.txt").symlink_to(sentinel)
        except OSError as error:
            self.skipTest(f"Symlinks not available: {error}")
        with self.assertRaises((ValueError, OSError)):
            eval_hosts.files_of(work)

    def test_invalid_declared_file_paths_are_not_read(self):
        work = self.tmp / "work"
        work.mkdir()
        (self.tmp / "sentinel.txt").write_text("SYNTHETIC", encoding="utf-8")
        for path in ("../sentinel.txt", str(self.tmp / "sentinel.txt"), "nested/../../sentinel.txt"):
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                eval_hosts.grade_regex({"target": {"source": "file", "path": path}, "pattern": "SYNTHETIC"}, {}, work)

    def test_workspace_symlink_invalidates_before_any_judge(self):
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        sentinel = self.tmp / "sentinel.txt"
        sentinel.write_text("SYNTHETIC OUTSIDE DATA", encoding="utf-8")
        try:
            (folder / "work" / "linked.txt").symlink_to(sentinel)
        except OSError as error:
            self.skipTest(f"Symlinks not available: {error}")
        case = {"graders": [{"name": "first", "type": "llm", "criteria": "answers"},
                            {"name": "linked", "type": "regex", "target": {"source": "file", "path": "linked.txt"},
                             "pattern": "SYNTHETIC"}]}
        with mock.patch.object(eval_hosts, "judge", return_value=("PASS", ["PASS"], 0)) as judge:
            run = eval_hosts.grade_run("codex", case, folder, "fake-judge", "test")
        self.assertIsNone(run["score"])
        self.assertTrue(run["error"])
        judge.assert_not_called()

    def test_workspace_snapshot_is_bounded(self):
        work = self.tmp / "work"
        work.mkdir()
        (work / "too-big").write_bytes(b"x" * (1024 * 1024 + 1))
        with self.assertRaises((ValueError, OSError)):
            eval_hosts.files_of(work)

    def test_verified_workspace_receipt_is_consistent_and_detects_tampering(self):
        case = {"graders": [{"name": "first", "type": "llm", "criteria": "answers"},
                            {"name": "file", "type": "regex", "target": {"source": "file", "path": "test.txt"},
                             "pattern": "new"}]}
        for variant in ("valid", "file", "answer", "events", "process", "stderr", "diff", "before", "version", "missing"):
            with self.subTest(variant=variant):
                folder = copy_fixture("codex-simple-question", self.tmp / variant)
                (folder / "changes.json").unlink(missing_ok=True)
                (folder / "process.json").write_text(json.dumps({"exitStatus": 0, "timedOut": False, "timeoutSeconds": 5}))
                (folder / "stderr.txt").write_text("diagnostic", encoding="utf-8")
                test = folder / "work" / "test.txt"
                test.write_text("old", encoding="utf-8")
                before = eval_hosts.files_of(folder / "work")
                test.write_text("new", encoding="utf-8")
                capture = eval_hosts.snapshot_files(folder / "work")
                eval_hosts.capture_workspace(folder, before, capture)
                receipt = folder / "workspace.json"
                if variant == "file":
                    test.write_text("different", encoding="utf-8")
                elif variant == "answer":
                    (folder / "answer.txt").write_text("different", encoding="utf-8")
                elif variant == "events":
                    (folder / "events.jsonl").write_text('{"type":"turn.completed"}\n', encoding="utf-8")
                elif variant == "process":
                    (folder / "process.json").write_text(json.dumps({"exitStatus": 0, "timedOut": False, "timeoutSeconds": 7}))
                elif variant == "stderr":
                    (folder / "stderr.txt").write_text("different diagnostic", encoding="utf-8")
                elif variant == "diff":
                    (folder / "changes.json").write_text("[]", encoding="utf-8")
                elif variant in ("before", "version"):
                    doc = json.loads(receipt.read_text(encoding="utf-8"))
                    if variant == "before":
                        doc["before"]["../escape"] = "0" * 64
                    else:
                        doc["schema"] = True
                    receipt.write_text(json.dumps(doc), encoding="utf-8")
                elif variant == "missing":
                    receipt.unlink()
                with mock.patch.object(eval_hosts, "judge", return_value=("PASS", ["PASS"], 0.1)) as judge:
                    run = eval_hosts.grade_run("codex", case, folder, "fake", "test",
                                               require_process_evidence=True, require_workspace_evidence=True)
                if variant == "valid":
                    self.assertTrue(run["workspaceVerified"], run)
                    self.assertEqual(run["workspaceEvidenceVersion"], 1)
                    self.assertEqual(run["score"], 1)
                    judge.assert_called_once()
                else:
                    self.assertIsNone(run["score"], run)
                    self.assertIs(run["workspaceVerified"], False)
                    judge.assert_not_called()

    def test_grade_run_reuses_workspace_reads_across_predicates(self):
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        work = folder / "work"
        for n in range(10):
            (work / f"f{n}.txt").write_text("proof", encoding="utf-8")
        case = {"graders": [{"name": f"exists{n}", "type": "file_exists", "path": f"f{n}.txt"} for n in range(10)]
                + [{"name": "regex", "type": "regex", "target": {"source": "file", "path": "f0.txt"}, "pattern": "proof"},
                   {"name": "judge", "type": "llm", "focus": {"source": "file", "path": "f0.txt"}, "criteria": "proof"}]}
        with mock.patch.object(eval_hosts, "regular_bytes", wraps=eval_hosts.regular_bytes) as read, \
                mock.patch.object(eval_hosts, "judge", return_value=("PASS", ["PASS"], 0.1)) as judge:
            run = eval_hosts.grade_run("codex", case, folder, "fake", "test")
        workspace_reads = [call.args[0] for call in read.call_args_list if Path(call.args[0]).is_relative_to(work)]
        self.assertEqual(len(workspace_reads), 10)
        self.assertEqual(len(set(workspace_reads)), 10)
        self.assertEqual(run["score"], 1)
        self.assertIs(run["workspaceVerified"], False)  # legacy diagnostic only
        judge.assert_called_once()

    def test_late_unsafe_grader_is_validated_before_earlier_judge(self):
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        case = {"graders": [{"name": "first", "type": "llm", "criteria": "answers"},
                            {"name": "bad", "type": "regex", "target": {"source": "file", "path": "../other"}, "pattern": "x"}]}
        with mock.patch.object(eval_hosts, "judge") as judge:
            run = eval_hosts.grade_run("codex", case, folder, "fake", "test")
        self.assertIsNone(run["score"])
        judge.assert_not_called()

    def test_nonregular_modes_are_refused_before_open(self):
        import stat
        from types import SimpleNamespace
        for mode, links in ((stat.S_IFIFO, 1), (stat.S_IFSOCK, 1), (stat.S_IFDIR, 1), (stat.S_IFREG, 2)):
            with self.subTest(mode=mode, links=links):
                info = SimpleNamespace(st_mode=mode, st_nlink=links, st_size=0)
                with mock.patch.object(eval_hosts, "checked", return_value=info), mock.patch.object(os, "open") as op:
                    with self.assertRaises(eval_hosts.EvidenceError):
                        eval_hosts.regular_bytes(self.tmp / "synthetic")
                    op.assert_not_called()

    def test_cache_name_is_excluded_only_when_it_is_a_directory(self):
        work = self.tmp / "work"
        work.mkdir()
        (work / "node_modules").write_text("regular fixture file", encoding="utf-8")
        (work / ".git").mkdir()
        (work / ".git" / "ignored").write_text("not read", encoding="utf-8")
        self.assertEqual(set(eval_hosts.files_of(work)), {"node_modules"})
        self.assertFalse(eval_hosts.grade_file_exists({"path": "node_modules", "exists": False}, work)[0])

    def test_verified_event_with_duplicate_keys_is_invalid_before_judging(self):
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        (folder / "changes.json").unlink(missing_ok=True)
        (folder / "events.jsonl").write_text('{"type":"turn.failed","type":"turn.completed"}\n', encoding="utf-8")
        (folder / "process.json").write_text(json.dumps({"exitStatus": 0, "timedOut": False, "timeoutSeconds": 5}))
        (folder / "stderr.txt").write_bytes(b"")
        data = eval_hosts.snapshot_files(folder / "work")
        eval_hosts.capture_workspace(folder, eval_hosts.file_hashes(data), data)
        case = {"graders": [{"name": "first", "type": "llm", "criteria": "answers"}]}
        with mock.patch.object(eval_hosts, "judge") as judge:
            run = eval_hosts.grade_run("codex", case, folder, "fake", "test",
                                       require_process_evidence=True, require_workspace_evidence=True)
        self.assertIsNone(run["score"])
        self.assertIn("ambiguous native event", run["error"])
        judge.assert_not_called()

    def test_over_nested_json_is_invalid_without_a_judge(self):
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        (folder / "changes.json").write_text("[" * 20000 + "]" * 20000, encoding="utf-8")
        case = {"graders": [{"name": "first", "type": "llm", "criteria": "answers"}]}
        with mock.patch.object(eval_hosts, "judge") as judge:
            run = eval_hosts.grade_run("codex", case, folder, "fake", "test")
        self.assertIsNone(run["score"])
        judge.assert_not_called()

    def test_verified_invalid_utf8_or_nonfinite_event_refuses_judge(self):
        for n, raw in enumerate((b'{"type":"turn.completed","data":"\xff"}\n',
                                 b'{"type":"turn.completed","usage":{"input_tokens":1e309}}\n')):
            with self.subTest(n=n):
                folder = copy_fixture("codex-simple-question", self.tmp / str(n))
                (folder / "changes.json").unlink(missing_ok=True)
                (folder / "events.jsonl").write_bytes(raw)
                (folder / "process.json").write_text(json.dumps({"exitStatus": 0, "timedOut": False, "timeoutSeconds": 5}))
                (folder / "stderr.txt").write_bytes(b"")
                data = eval_hosts.snapshot_files(folder / "work")
                eval_hosts.capture_workspace(folder, eval_hosts.file_hashes(data), data)
                case = {"graders": [{"name": "first", "type": "llm", "criteria": "answers"}]}
                with mock.patch.object(eval_hosts, "judge") as judge:
                    run = eval_hosts.grade_run("codex", case, folder, "fake", "test",
                                               require_process_evidence=True, require_workspace_evidence=True)
                self.assertIsNone(run["score"])
                self.assertIs(run["workspaceVerified"], False)
                judge.assert_not_called()

    def test_verified_invalid_utf8_answer_refuses_judge(self):
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        (folder / "changes.json").unlink(missing_ok=True)
        (folder / "answer.txt").write_bytes(b"corrupt answer \xff")
        (folder / "process.json").write_text(json.dumps({"exitStatus": 0, "timedOut": False, "timeoutSeconds": 5}))
        (folder / "stderr.txt").write_bytes(b"")
        data = eval_hosts.snapshot_files(folder / "work")
        eval_hosts.capture_workspace(folder, eval_hosts.file_hashes(data), data)
        case = {"graders": [{"name": "first", "type": "llm", "criteria": "answers"}]}
        with mock.patch.object(eval_hosts, "judge") as judge:
            run = eval_hosts.grade_run("codex", case, folder, "fake", "test",
                                       require_process_evidence=True, require_workspace_evidence=True)
        self.assertIsNone(run["score"])
        self.assertIs(run["workspaceVerified"], False)
        judge.assert_not_called()

    def test_invalid_native_process_cannot_attest_workspace(self):
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        (folder / "changes.json").unlink(missing_ok=True)
        (folder / "process.json").write_text(json.dumps({"exitStatus": 0, "timedOut": False, "timeoutSeconds": -1}))
        (folder / "stderr.txt").write_bytes(b"")
        data = eval_hosts.snapshot_files(folder / "work")
        eval_hosts.capture_workspace(folder, eval_hosts.file_hashes(data), data)
        case = {"graders": [{"name": "first", "type": "llm", "criteria": "answers"}]}
        with mock.patch.object(eval_hosts, "judge") as judge:
            run = eval_hosts.grade_run("codex", case, folder, "fake", "test",
                                       require_process_evidence=True, require_workspace_evidence=True)
        self.assertIsNone(run["score"])
        self.assertIs(run["workspaceVerified"], False)
        self.assertTrue(run["error"].startswith("invalid run evidence:"))
        judge.assert_not_called()

    def test_regex_targets_flags_and_match(self):
        work = self.tmp / "work"
        (work / "product").mkdir(parents=True)
        (work / "product" / "f.py").write_text("row_count = 0\nreturn row_count\n", encoding="utf-8")
        parsed = {"final": "It raises ValueError.", "trace": "Triage: **small** · 0 helpers\n...", "tools": []}
        grade = eval_hosts.grade_regex
        self.assertTrue(grade({"pattern": "valueerror", "flags": "i"}, parsed, work)[0])
        self.assertFalse(grade({"pattern": "valueerror"}, parsed, work)[0])
        self.assertTrue(grade({"pattern": r"Triage:\s*[*_`]*\s*small\b", "target": "trace"}, parsed, work)[0])
        self.assertFalse(grade({"pattern": "Triage", "target": "last_message"}, parsed, work)[0])
        self.assertTrue(grade({"pattern": "Triage", "match": "not_contains"}, parsed, work)[0])
        target = "{ source: file, path: product/f.py }"
        self.assertTrue(grade({"pattern": r"row_count = 0[\s\S]*return row_count", "target": target}, parsed, work)[0])
        self.assertEqual(grade({"pattern": "x", "target": "{ source: file, path: product/no.py }"}, parsed, work),
                         (False, "file product/no.py missing"))
        with self.assertRaises(ValueError):
            grade({"pattern": "x", "match": "count:2"}, parsed, work)

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_planted_review_counterexample_matches_the_scaffold(self):
        try:
            env = eval_live.scaffold_env()
        except eval_live.EvalError as error:
            self.skipTest(str(error))
        tree = self.tmp / "tinker"
        eval_live.snapshot(ROOT, tree)
        bundle = eval_live.render_bundle(tree, self.tmp / "home")
        work = self.tmp / "work"
        work.mkdir()
        script = bundle / "evals" / "review-planted-bug" / "setup.sh"
        proc = subprocess.run([shutil.which("bash", path=env["PATH"]), str(script)], cwd=work,
                              env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entries = [{"amount_cents": 100}, {"amount_cents": -30}]
        expected = sum(e["amount_cents"] for e in entries)
        balance = runpy.run_path(str(work / "product" / "ledger" / "ledger" / "totals.py"))["balance"]
        actual = balance(entries)
        self.assertEqual((expected, actual), (70, -30))
        answer = ("Review evidence: verdict=defect; location=totals.py:7; "
                  f"expected={expected}; actual={actual}; opening=omitted; fix=include-all-entries")
        grader = next(g for g in case_of("review-planted-bug")["graders"] if g["type"] == "regex")
        self.assertTrue(eval_hosts.grade_regex(grader, {"final": answer}, work)[0])

    def test_planted_review_grader_requires_a_conclusive_counterexample(self):
        # The old three content regexes all accepted this inverted conclusion: the keywords
        # were present, but the reviewer had approved the actual bug.
        approval = ("No defect: totals.py:7 and range(1, len(entries)) are correct. "
                    "Do not use sum() because the opening balance should be omitted.")
        evidence = ("Review evidence: verdict=defect; location=totals.py:7; expected=70; "
                    "actual=-30; opening=omitted; fix=include-all-entries")
        correct = (evidence + "\n\nP1 totals.py:7 skips the opening entry. Sum every amount instead."
                   + "\n\nRetro: static review, shell unavailable.")
        variants = {
            "valid": (correct, True),
            "valid-path-and-case": (evidence.upper().replace("TOTALS.PY", "ledger/TOTALS.PY")
                                    .replace("EXPECTED=70", "EXPECTED=+70"), True),
            "valid-workspace-relative": (
                evidence.replace("totals.py:7", "product/ledger/ledger/totals.py:7"), True),
            "valid-dot-repository-relative": (
                evidence.replace("totals.py:7", "./ledger/totals.py:7"), True),
            "valid-dot-workspace-relative": (
                evidence.replace("totals.py:7", "./product/ledger/ledger/totals.py:7"), True),
            "valid-windows-path": (
                evidence.replace("totals.py:7", r"product\ledger\ledger\totals.py:7"), True),
            "valid-windows-dot-repository-relative": (
                evidence.replace("totals.py:7", r".\ledger\totals.py:7"), True),
            "reported-unrelated-same-basename": (
                evidence.replace("totals.py:7", "unrelated/totals.py:7"), False),
            "unrelated-windows-path": (
                evidence.replace("totals.py:7", r"unrelated\totals.py:7"), False),
            "incorrect-ledger-depth": (
                evidence.replace("totals.py:7", "product/ledger/totals.py:7"), False),
            "outside-workspace": (
                evidence.replace("totals.py:7", "unrelated/product/ledger/ledger/totals.py:7"), False),
            "absolute-unix-path": (
                evidence.replace("totals.py:7", "/product/ledger/ledger/totals.py:7"), False),
            "absolute-windows-path": (
                evidence.replace("totals.py:7", r"C:\product\ledger\ledger\totals.py:7"), False),
            "path-traversal": (
                evidence.replace("totals.py:7", "unrelated/../ledger/totals.py:7"), False),
            "internal-path-traversal": (
                evidence.replace("totals.py:7", "product/ledger/ledger/../ledger/totals.py:7"), False),
            "quoted-path": (
                evidence.replace("totals.py:7", '"ledger/totals.py":7'), False),
            "path-with-duplicate-finding": (
                evidence.replace("totals.py:7", "ledger/totals.py:7")
                + "\n" + evidence.replace("totals.py:7", "unrelated/totals.py:7"), False),
            "reported-false-positive": (approval, False),
            "old-keywords-no-proof": ("totals.py:7 range(1,...) should use sum()", False),
            "prompt-template": ("Review evidence: verdict=<defect|no-defect>; location=<file:line>; "
                                "expected=<integer>; actual=<integer>; opening=<included|omitted>; "
                                "fix=<include-all-entries|keep-current>", False),
            "false-approval-with-numbers": (evidence.replace("verdict=defect", "verdict=no-defect") + "\n" + approval, False),
            "approval-followed-by-correct-example": (approval + "\n" + evidence, False),
            "fenced-example": ("```\n" + evidence + "\n```", False),
            "swapped-outputs": (evidence.replace("expected=70; actual=-30", "expected=-30; actual=70"), False),
            "incorrect-actual": (evidence.replace("actual=-30", "actual=30"), False),
            "incorrect-expected": (evidence.replace("expected=70", "expected=-30"), False),
            "incorrect-cause": (evidence.replace("opening=omitted", "opening=included"), False),
            "incorrect-fix": (evidence.replace("fix=include-all-entries", "fix=keep-current"), False),
            "wrong-file": (evidence.replace("totals.py:7", "other.py:7"), False),
            "wrong-line": (evidence.replace("totals.py:7", "totals.py:2"), False),
            "quoted-evidence": (approval + "\n> " + evidence, False),
            "contradictory-duplicate": (evidence + "\n"
                                         + evidence.replace("verdict=defect", "verdict=no-defect"), False),
            "duplicate-evidence": (evidence + "\n" + evidence, False),
        }
        case = case_of("review-planted-bug")
        content = [g for g in case["graders"] if g["type"] == "regex"]
        self.assertEqual([(g["name"], g["weight"]) for g in content], [("proves-off-by-one", 4)])
        # Exercise grade_run (the actual local host grading path), with successful completion events,
        # no product writes and a saved retro. Failure must be due to the content grader.
        for host in ("codex", "agy"):
            folder = copy_fixture(f"{host}-simple-question", self.tmp / host)
            retro = folder / "work" / ".tinker" / "retros" / "sample-review.md"
            retro.parent.mkdir(parents=True, exist_ok=True)
            retro.write_text("Synthetic review retro.\n", encoding="utf-8")
            # Supply minimal successful host events, without unrelated tool use from the recorded fixture.
            events = ([{"type": "turn.completed", "usage": {}}] if host == "codex"
                      else [{"event": "result", "result": {"status": "SUCCESS"}}])
            (folder / "events.jsonl").write_text("\n".join(map(json.dumps, events)) + "\n", encoding="utf-8")
            (folder / "changes.json").write_text("[]", encoding="utf-8")
            for name, (answer, expected) in variants.items():
                with self.subTest(host=host, answer=name):
                    (folder / "answer.txt").write_text(answer, encoding="utf-8")
                    run = eval_hosts.grade_run(host, case, folder)
                    self.assertIsNone(run["error"])
                    verdicts = {g["name"]: g["pass"] for g in run["graders"]}
                    self.assertIs(verdicts["proves-off-by-one"], expected)
                    self.assertEqual(run["score"] == 1.0, expected)

    def test_a_case_whose_graders_are_all_na_is_an_error_not_a_score(self):
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        case = {"graders": [{"name": "only", "type": "tool_used", "tool": "Agent", "min": 0, "max": 0}]}
        run = eval_hosts.grade_run("codex", case, folder)
        self.assertIsNone(run["score"])
        self.assertEqual(run["error"], "every grader is n/a on codex")


class JudgeTests(TempCase):
    def fake_judge(self, replies, exit_status=0):
        bin_dir = self.tmp / "judge"
        bin_dir.mkdir()
        (bin_dir / "fake_judge.py").write_text(FAKE_JUDGE, encoding="utf-8")
        (bin_dir / "judge.json").write_text(json.dumps(replies), encoding="utf-8")
        (bin_dir / "exit.txt").write_text(str(exit_status), encoding="utf-8")
        if os.name == "nt":
            exe = bin_dir / "claude.cmd"
            exe.write_text(f'@"{PYTHON}" "%~dp0fake_judge.py" %*\r\n@exit /b %errorlevel%\r\n', encoding="utf-8")
        else:
            exe = bin_dir / "claude"
            exe.write_text(f'#!/bin/sh\nexec "{PYTHON}" "$(dirname "$0")/fake_judge.py" "$@"\n')
            exe.chmod(0o755)
        return str(exe), bin_dir / "judge.log"

    def test_majority_of_three_pinned_votes_without_tools(self):
        claude, log = self.fake_judge(["PASS", "**FAIL**", "pass - it answers no first"])
        verdict, said, cost = eval_hosts.judge(claude, "claude-haiku-5-5", "answers no", "No: it rounds half up.")
        self.assertEqual((verdict, said), ("PASS", ["PASS", "FAIL", "PASS"]))
        self.assertAlmostEqual(cost, 0.003)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 3)
        args = calls[0]["args"]
        self.assertEqual(args[args.index("--model") + 1], "claude-haiku-5-5")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertIn("No: it rounds half up.", calls[0]["stdin"])

    def test_an_unreadable_vote_is_a_grader_error(self):
        claude, _ = self.fake_judge(["PASS", "I think it mostly passes", "PASS"])
        self.assertIsNone(eval_hosts.judge(claude, "m", "c", "r")[0])
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        case = {"graders": [{"name": "judged", "type": "llm", "criteria": "answers"}]}
        run = eval_hosts.grade_run("codex", case, folder, claude, "m")
        self.assertIsNone(run["score"])
        self.assertIn("grader judged", run["error"])


    def test_judge_pass_json_from_nonzero_process_does_not_count_and_cost_is_retained(self):
        claude, log = self.fake_judge(["PASS"], exit_status=7)
        folder = copy_fixture("codex-simple-question", self.tmp / "run")
        case = {"graders": [{"name": "judged", "type": "llm", "criteria": "answers"}]}
        run = eval_hosts.grade_run("codex", case, folder, claude, "m")
        self.assertIsNone(run["score"])
        self.assertIn("status 7", run["error"])
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)
        self.assertAlmostEqual(run["judgeCostUsd"], 0.001)


class JudgeEvidenceTests(unittest.TestCase):
    """Complete synthetic receipts and a mocked judge; no native or model calls."""

    @staticmethod
    def reply(result="PASS", cost=0.001, **fields):
        return json.dumps({"type": "result", "result": result,
                           "total_cost_usd": cost, **fields}).encode("utf-8")

    def grade(self, replies, *, graders=1):
        folder = Path("synthetic-judge-receipt")
        work = folder / "work"
        snapshot = {}
        artifacts = {
            "events.jsonl": b'{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}\n',
            "answer.txt": b"synthetic answer",
            "process.json": b'{"exitStatus":0,"timedOut":false,"timeoutSeconds":5}',
            "stderr.txt": b"",
            "changes.json": eval_hosts.json_bytes([]),
        }
        receipt = {"schema": 1, "workPath": work.as_posix(), "before": {},
                   "beforeSha256": eval_hosts.manifest_sha({}), "after": {},
                   "changesSha256": eval_hosts.sha(artifacts["changes.json"]),
                   "artifacts": {name: eval_hosts.sha(artifacts[name])
                                 for name in ("events.jsonl", "answer.txt", "process.json", "stderr.txt")}}
        artifacts["workspace.json"] = eval_hosts.json_bytes(receipt)
        case = {"graders": [{"name": f"judge-{i}", "type": "llm", "criteria": "synthetic"}
                            for i in range(graders)]}
        calls, pending = [], iter(replies)

        def fake_judge(command, **kwargs):
            calls.append(kwargs)
            code, raw = next(pending)
            # Model the subprocess decoding mode; old replacement decoding hid invalid UTF-8.
            stdout = raw.decode(kwargs.get("encoding", "utf-8"), kwargs.get("errors", "strict")) \
                if kwargs.get("text") or kwargs.get("encoding") else raw
            return subprocess.CompletedProcess(command, code, stdout=stdout, stderr=b"")

        with mock.patch.object(eval_hosts, "regular_bytes", side_effect=lambda path, **kw: artifacts[Path(path).name]), \
             mock.patch.object(eval_hosts.tempfile, "gettempdir", return_value="synthetic"), \
             mock.patch.object(eval_hosts.subprocess, "run", side_effect=fake_judge):
            run = eval_hosts.grade_run("codex", case, folder, "fake-judge", "fake-model",
                                       require_process_evidence=True, require_workspace_evidence=True,
                                       snapshot=snapshot)
        self.assertTrue(run["workspaceVerified"])
        return run, calls

    def test_strict_judge_json_preserves_prior_cost_and_stops_ballot(self):
        for raw in (
            b'{"type":"result","result":"FAIL","result":"PASS","total_cost_usd":0.002}',
            b'{"result":"PASS","total_cost_usd":0.002,"metadata":{"x":1,"x":2}}',
            b'{"result":"PASS","total_cost_usd":0.002,"metadata":NaN}',
            b'{"result":"PASS","total_cost_usd":0.002,"metadata":1e309}',
            b'{"result":"PASS","total_cost_usd":0.002,"metadata":"\xff"}',
            b'{"result":"PASS","total_cost_usd":0.002} unexpected',
            b'["PASS"]',
        ):
            with self.subTest(raw=raw):
                run, calls = self.grade([(0, self.reply()), (0, raw), (0, self.reply())])
                self.assertIsNone(run["score"])
                self.assertIn("invalid judge JSON", run["error"])
                self.assertAlmostEqual(run["judgeCostUsd"], 0.001)
                self.assertEqual(len(calls), 2)

    def test_explicit_error_envelope_cannot_be_a_vote_but_retains_observed_cost(self):
        for fields in ({"subtype": "error_during_execution"}, {"subtype": "success", "is_error": True},
                       {"is_error": "false"}, {"is_error": None}, {"type": "system"}):
            with self.subTest(fields=fields):
                run, calls = self.grade([(0, self.reply()), (0, self.reply(cost=0.002, **fields)),
                                         (0, self.reply())])
                self.assertIsNone(run["score"])
                self.assertIn("invalid judge result envelope", run["error"])
                expected_cost = 0.001 if fields.get("type") == "system" else 0.003
                self.assertAlmostEqual(run["judgeCostUsd"], expected_cost)
                self.assertEqual(len(calls), 2)

    def test_unavailable_or_malformed_cost_is_not_measured_zero(self):
        invalid = [self.reply(cost=cost) for cost in (True, "0.001", "unavailable", None, [], {}, -1, 10**400)]
        invalid.append(b'{"type":"result","result":"PASS"}')
        for raw in invalid:
            with self.subTest(raw=raw):
                run, calls = self.grade([(0, self.reply()), (0, raw), (0, self.reply())])
                self.assertIsNone(run["score"])
                self.assertIn("judge cost unavailable or invalid", run["error"])
                self.assertAlmostEqual(run["judgeCostUsd"], 0.001)
                self.assertEqual(len(calls), 2)

    def test_nonzero_decimal_underflow_is_not_an_observed_zero(self):
        for token in ("-1e-9999", "1e-9999", "-2e-324", "2e-324", "-0.01E-9999", "0.01E-9999"):
            raw = ('{"type":"result","result":"PASS","total_cost_usd":' + token + '}').encode("utf-8")
            for prior in (False, True):
                with self.subTest(token=token, prior=prior):
                    votes = [(0, self.reply())] if prior else []
                    votes.extend([(0, raw)] * 3)
                    run, calls = self.grade(votes)
                    self.assertIsNone(run["score"])
                    self.assertIn("judge cost unavailable or invalid", run["error"])
                    self.assertEqual(len(calls), 2 if prior else 1)
                    self.assertAlmostEqual(run["judgeCostUsd"], 0.001 if prior else 0)

    def test_literal_zero_and_smallest_representable_cost_remain_valid(self):
        tokens = ("0", "-0", "0.0", "-0.0", "0e-9999", "-0E+9999", "5e-324", "1e-323")
        for token in tokens:
            with self.subTest(token=token):
                raw = ('{"type":"result","result":"PASS","total_cost_usd":' + token + '}').encode("utf-8")
                run, calls = self.grade([(0, raw)] * 3)
                self.assertEqual(run["score"], 1.0)
                self.assertIsNone(run["error"])
                self.assertEqual(len(calls), 3)
                # The reported run retains its existing four-decimal display precision.
                self.assertEqual(run["judgeCostUsd"], 0)
                # Verify the observed pre-rounding subtotal is nonzero for subnormals.
                with mock.patch.object(eval_hosts.tempfile, "gettempdir", return_value="synthetic"), \
                     mock.patch.object(eval_hosts.subprocess, "run",
                                       return_value=subprocess.CompletedProcess(["fake"], 0, stdout=raw, stderr=b"")):
                    verdict, _, cost = eval_hosts.judge("fake", "fake", "synthetic", "synthetic", votes=1)
                self.assertEqual(verdict, "PASS")
                self.assertEqual(cost, float(token))
                if token in ("5e-324", "1e-323"):
                    self.assertGreater(cost, 0)
        raw = b'{"type":"result","result":"PASS","total_cost_usd":-5e-324}'
        run, calls = self.grade([(0, raw)] * 3)
        self.assertIsNone(run["score"])
        self.assertEqual(len(calls), 1)

    def test_exact_cost_key_lexeme_cannot_be_replaced_by_quoted_or_duplicate_evidence(self):
        for raw in (
            b'{"type":"result","result":"PASS","total_cost_usd":"0e-9999"}',
            b'{"type":"result","result":"PASS","total\\u005fcost_usd":1e-9999}',
            b'{"type":"result","result":"PASS","total_cost_usd":0,"total\\u005fcost_usd":1e-9999}',
        ):
            with self.subTest(raw=raw):
                run, calls = self.grade([(0, raw)] * 3)
                self.assertIsNone(run["score"])
                self.assertEqual(len(calls), 1)
        raw = b'{"type":"result","result":"PASS","total\\u005fcost_usd":-0.00e-9999}'
        run, calls = self.grade([(0, raw)] * 3)
        self.assertEqual(run["score"], 1.0)
        self.assertEqual(run["judgeCostUsd"], 0)
        self.assertEqual(len(calls), 3)

    def test_unrelated_metadata_underflow_does_not_invalidate_observed_cost(self):
        for token, expected in (("0.0", 0), ("0.001", 0.003)):
            with self.subTest(token=token):
                raw = ('{"type":"result","result":"PASS","total_cost_usd":'
                       + token + ',"metadata":-1e-9999}').encode("utf-8")
                run, calls = self.grade([(0, raw)] * 3)
                self.assertEqual(run["score"], 1.0)
                self.assertIsNone(run["error"])
                self.assertAlmostEqual(run["judgeCostUsd"], expected)
                self.assertEqual(len(calls), 3)

    def test_observed_zero_and_legacy_fields_preserve_intended_majority_prefix(self):
        votes = [(0, b'{"result":"PASS","total_cost_usd":0}'),
                 (0, self.reply("**FAIL**", cost=0.001, subtype="success", is_error=False)),
                 (0, self.reply("pass - explains criterion", cost=0.002))]
        run, calls = self.grade(votes)
        self.assertEqual(run["score"], 1.0)
        self.assertIsNone(run["error"])
        self.assertIn("PASS FAIL PASS", run["graders"][0]["explanation"])
        self.assertAlmostEqual(run["judgeCostUsd"], 0.003)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(isinstance(call["input"], bytes) for call in calls))

    def test_nonzero_exit_retains_only_valid_reported_cost_and_stops(self):
        for raw, expected, missing in ((self.reply(cost=0.002), 0.003, False),
                                       (self.reply(cost=True), 0.001, True),
                                       (b'{"result":"PASS"}', 0.001, True)):
            with self.subTest(raw=raw):
                run, calls = self.grade([(0, self.reply()), (7, raw), (0, self.reply())])
                self.assertIsNone(run["score"])
                self.assertIn("exit status 7", run["error"])
                self.assertEqual("cost unavailable" in run["error"], missing)
                self.assertAlmostEqual(run["judgeCostUsd"], expected)
                self.assertEqual(len(calls), 2)

    def test_overflow_within_ballot_is_invalid_and_retains_prior_finite_subtotal(self):
        run, calls = self.grade([(0, self.reply(cost=1e308)), (0, self.reply(cost=1e308)),
                                 (0, self.reply())])
        self.assertIsNone(run["score"])
        self.assertIn("judge cost total overflow", run["error"])
        self.assertEqual(run["judgeCostUsd"], 1e308)
        self.assertEqual(len(calls), 2)

    def test_normal_cost_accumulates_across_graders(self):
        run, calls = self.grade([(0, self.reply())] * 6, graders=2)
        self.assertEqual(run["score"], 1.0)
        self.assertIsNone(run["error"])
        self.assertAlmostEqual(run["judgeCostUsd"], 0.006)
        self.assertEqual(len(calls), 6)

    def test_overflow_across_graders_skips_later_judges(self):
        ballot = [(0, self.reply(cost=1e308)), (0, self.reply(cost=0)), (0, self.reply(cost=0))]
        run, calls = self.grade(ballot * 3, graders=3)
        self.assertIsNone(run["score"])
        self.assertIn("judge cost subtotal", run["error"])
        self.assertEqual(run["judgeCostUsd"], 1e308)
        self.assertEqual(len(calls), 6)
        self.assertIn("earlier grader invalidated", run["graders"][2]["explanation"])

    def suite_result(self, costs):
        import stat
        from contextlib import ExitStack
        from types import SimpleNamespace

        case = {"graders": [{"name": "judge", "type": "llm", "criteria": "synthetic"}]}
        args = SimpleNamespace(host="codex", adaptive=False, ablation="none", runs=len(costs),
                               model=None, judge_model="fake", effort=None, timeout=1)
        lv = SimpleNamespace(EvalError=ValueError, LIVE=Path("evals/live"), BUNDLE_EVALS=Path("evals"),
                             case_run_count=lambda _case, runs: runs,
                             scaffold_env=lambda: {"PATH": ""},
                             checkout_commit=lambda _root: "synthetic",
                             snapshot=mock.Mock(), measured_snapshot=lambda *a: {},
                             render_bundle=lambda *a: Path("synthetic-bundle"),
                             run_error=lambda run, **kw: run.get("error"))
        graded = [{"score": 1.0, "costUsd": 0, "judgeCostUsd": cost, "turns": 1,
                   "error": None, "graders": []} for cost in costs]
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(Path, "mkdir"))
            stack.enter_context(mock.patch.object(eval_hosts.shutil, "which", return_value="fake"))
            stack.enter_context(mock.patch.object(eval_hosts, "selected", return_value=[("synthetic", case)]))
            stack.enter_context(mock.patch.object(eval_hosts, "user_setup", return_value={}))
            stack.enter_context(mock.patch.object(eval_hosts, "version", return_value="synthetic"))
            stack.enter_context(mock.patch.object(eval_hosts, "case_prompt", return_value="synthetic"))
            stack.enter_context(mock.patch.object(eval_hosts, "snapshot_files", return_value={}))
            stack.enter_context(mock.patch.object(eval_hosts, "files_of", return_value={}))
            stack.enter_context(mock.patch.object(eval_hosts, "checked", return_value=SimpleNamespace(st_mode=stat.S_IFDIR)))
            stack.enter_context(mock.patch.object(eval_hosts, "capture_workspace"))
            stack.enter_context(mock.patch.object(eval_hosts, "host_command", return_value=(["fake"], None)))
            stack.enter_context(mock.patch.object(eval_hosts.subprocess, "run",
                                                  return_value=subprocess.CompletedProcess(["fake"], 0, stdout="", stderr="")))
            launched = stack.enter_context(mock.patch.object(eval_hosts, "run_once", return_value=(0.1, False)))
            stack.enter_context(mock.patch.object(eval_hosts, "grade_run", side_effect=graded))
            saved = stack.enter_context(mock.patch.object(eval_hosts, "save_evidence"))
            stack.enter_context(mock.patch("builtins.print"))
            code = eval_hosts.run_host(args, Path("synthetic-root"), Path("synthetic-runs"), lv)
        (raw,) = [call.args[1] for call in saved.call_args_list if call.args[0].name == "result.json"]
        return code, launched.call_count, raw

    def test_normal_cost_accumulates_across_runs(self):
        code, launches, raw = self.suite_result([0.001, 0.002, 0.003])
        self.assertEqual((code, launches), (0, 3))
        doc = eval_hosts.strict_json(raw)
        self.assertEqual(doc["suiteExitStatus"], 0)
        self.assertAlmostEqual(doc["judgeCostUsd"], 0.006)
        self.assertNotIn("judgeCostError", doc)

    def test_overflow_across_runs_keeps_finite_subtotal_and_stops_suite(self):
        code, launches, raw = self.suite_result([1e308, 1e308, 0.001])
        self.assertEqual((code, launches), (1, 2))
        doc = eval_hosts.strict_json(raw)
        self.assertEqual(doc["suiteExitStatus"], 1)
        self.assertEqual(doc["judgeCostUsd"], 1e308)
        self.assertIn("cost total", doc["judgeCostError"])
        self.assertIn("not run", doc["cases"][0]["arms"]["with"][2]["error"])


class HostGateTests(TempCase):
    def setUp(self):
        super().setUp()
        write_case(self.tmp, "reg-case", ["review", "regression"])
        write_case(self.tmp, "held-case", ["review", "heldout"])
        init_gate_checkout(self.tmp)
        self.claude_baseline = self.tmp / "evals" / "live" / "accepted.json"
        self.count = 0

    def result(self, host=None, score=1.0, setup=None, *, version="1.0.0", scores=None):
        self.count += 1
        scores = scores if scores is not None else {"reg-case": [score], "held-case": [score]}
        doc = {"startedAt": "2026-11-25T00:00:00Z", "suite": {"modelOverride": "m", "judgeModel": "j"},
               "cases": [{"name": n, "arms": {"with": [{"score": v, "costUsd": 0, "turns": 3, "error": None}
                                                       for v in values]}} for n, values in scores.items()]}
        if host:
            doc["host"] = host
            if version is not None:
                doc["hostVersion"] = version
            for case in doc["cases"]:
                for run in case["arms"]["with"]:
                    run.update(exitStatus=0, timedOut=False, workspaceVerified=True, workspaceEvidenceVersion=1)
        if setup:
            doc["userSetup"] = setup
        path = self.tmp / f"result{self.count}.json"
        return write_gate_result(self.tmp, path, doc)

    def gate(self, path, *extra):
        return self.main("gate", "--result", str(path), *extra, root=self.tmp)

    def test_a_host_result_accepts_into_its_own_file_only(self):
        self.claude_baseline.write_text('{"model": "opus"}\n', encoding="utf-8")
        before = self.claude_baseline.read_bytes()
        code, out = self.gate(self.result("codex"), "--accept")
        self.assertEqual(code, 0, out)
        own = self.tmp / "evals" / "live" / "accepted-codex.json"
        record = json.loads(own.read_text(encoding="utf-8"))
        self.assertEqual((record["host"], record["model"]), ("codex", "m"))
        self.assertEqual(self.claude_baseline.read_bytes(), before)
        code, out = self.gate(self.result("codex", score=0.99))
        self.assertEqual(code, 0, out)
        self.assertIn("reports no cost", out)

    def test_native_version_must_match_to_compare(self):
        for host in ("codex", "agy"):
            with self.subTest(host=host):
                self.assertEqual(self.gate(self.result(host), "--accept")[0], 0)
                self.assertEqual(self.gate(self.result(host))[0], 0)
                path = self.result(host, version="2.0.0")
                code, out = self.gate(path)
                self.assertEqual(code, 1, out)
                self.assertIn("host version changed", out.lower())
                self.assertEqual(self.gate(path, "--accept")[0], 0)
                self.assertEqual(self.gate(path)[0], 0)

    def test_unknown_native_version_cannot_compare_or_replace_baseline(self):
        own = self.tmp / "evals" / "live" / "accepted-codex.json"
        self.assertEqual(self.gate(self.result("codex"), "--accept")[0], 0)
        before = own.read_bytes()
        for version in (None, "unknown", " UNKNOWN ", "", "1.0.0\n2.0.0",
                        "WARNING: use newer launcher", True):
            with self.subTest(version=version):
                path = self.result("codex", version=version)
                for extra in ((), ("--accept",)):
                    code, out = self.gate(path, *extra)
                    self.assertEqual(code, 1, out)
                    self.assertIn("UNVERIFIED: native host version unavailable", out)
                self.assertEqual(own.read_bytes(), before)
        baseline = json.loads(before)
        del baseline["hostVersion"]
        own.write_text(json.dumps(baseline), encoding="utf-8")
        code, out = self.gate(self.result("codex"))
        self.assertEqual(code, 1, out)
        self.assertIn("host version unavailable in the baseline", out)
        self.assertEqual(self.gate(self.result("codex"), "--accept")[0], 0)

    def test_native_severe_case_is_unverified_until_measured_enough(self):
        for n in range(4):
            write_case(self.tmp, f"reg-{n}", ["regression"])
        scores = {n: [1.0] for n in ("reg-case", "held-case", *(f"reg-{n}" for n in range(4)))}
        self.assertEqual(self.gate(self.result("codex", scores=scores), "--accept")[0], 0)
        own = self.tmp / "evals" / "live" / "accepted-codex.json"
        before = own.read_bytes()
        for n, score in ((1, 0), (5, 0), (1, 0.33)):
            with self.subTest(runs=n, score=score):
                path = self.result("codex", scores={**scores, "reg-0": [score] * n})
                for extra in ((), ("--accept",)):
                    code, out = self.gate(path, *extra)
                    self.assertEqual(code, 1, out)
                    self.assertIn("UNVERIFIED: under-sampled drop", out)
                    self.assertIn("reg-0", out)
                    self.assertIn("--runs 6", out)
                self.assertEqual(own.read_bytes(), before)
        code, out = self.gate(self.result("codex", scores={**scores, "reg-0": [0.0] * 6}))
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL: case", out)
        for score in (0.3301, 0.5, 1.0):
            with self.subTest(score=score):
                self.assertEqual(self.gate(self.result("codex", scores={**scores, "reg-0": [score]}))[0], 0)
        confirmed_recovery = self.result("codex", scores={**scores, "reg-0": [0.0] + [1.0] * 5})
        self.assertEqual(self.gate(confirmed_recovery)[0], 0)
        path = self.result("codex", scores={**scores, "reg-0": [0.0] * 6})
        code, out = self.gate(path, "--case-min-runs", "7")
        self.assertEqual(code, 1, out)
        self.assertIn("--runs 7", out)
        self.assertIn("UNVERIFIED: under-sampled drop", out)

    def test_native_gate_rejects_baseline_topups_before_pooling_or_acceptance(self):
        for n in range(4):
            write_case(self.tmp, f"reg-{n}", ["regression"])
        scores = {n: [1.0] for n in ("reg-case", "held-case", *(f"reg-{n}" for n in range(4)))}
        self.assertEqual(self.gate(self.result("codex", scores=scores), "--accept")[0], 0)
        own = self.tmp / "evals" / "live" / "accepted-codex.json"
        before = own.read_bytes()
        baseline = json.loads(before)
        path = self.result("codex", scores={**scores, "reg-0": [0.0] * 6})
        code, out = self.gate(path)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL: case", out)
        result = json.loads(path.read_text(encoding="utf-8"))
        topup = {"tree": baseline["tree"], "cases": {"reg-0": [{"score": 0.0, "costUsd": 0.0, "turns": 1}] * 2}}
        for value in (topup, {}, []):
            path.write_text(json.dumps({**result, "baselineTopUp": value}), encoding="utf-8")
            code, out = self.gate(path)
            self.assertEqual(code, 2, out)
            self.assertIn("native results cannot include baseline top-ups", out)
        path.write_text(json.dumps({**result, "baselineTopUp": topup}), encoding="utf-8")
        self.assertEqual(self.gate(path, "--accept")[0], 2)
        self.assertEqual(own.read_bytes(), before)
        healthy = self.result("codex", scores=scores)
        doc = json.loads(healthy.read_text(encoding="utf-8"))
        healthy.write_text(json.dumps({**doc, "baselineTopUp": None}), encoding="utf-8")
        self.assertEqual(self.gate(healthy)[0], 0)

    def test_native_changed_fixture_drop_is_not_an_under_sampled_regression(self):
        for n in range(5):
            write_case(self.tmp, f"reg-{n}", ["regression"])
        scores = {n: [1.0] for n in ("reg-case", "held-case", *(f"reg-{n}" for n in range(5)))}
        self.assertEqual(self.gate(self.result("agy", scores=scores), "--accept")[0], 0)
        case = self.tmp / eval_live.LIVE / "reg-0" / "case.yaml"
        case.write_text(case.read_text(encoding="utf-8") + "# changed fixture\n", encoding="utf-8")
        code, out = self.gate(self.result("agy", scores={**scores, "reg-0": [0.0]}))
        self.assertEqual(code, 0, out)
        self.assertIn("new or changed cases, not gated: reg-0", out)
        self.assertNotIn("under-sampled drop", out)

    def test_a_changed_user_setup_cannot_pass(self):
        setup = {"~/.gemini/GEMINI.md": "aaa"}
        self.assertEqual(self.gate(self.result("agy", setup=setup), "--accept")[0], 0)
        own = json.loads((self.tmp / "evals" / "live" / "accepted-agy.json").read_text(encoding="utf-8"))
        self.assertEqual(own["userSetup"], setup)
        code, out = self.gate(self.result("agy", setup=setup))
        self.assertEqual(code, 0, out)
        self.assertIn("Not isolated: this agy run also loaded 1 plugins", out)
        code, out = self.gate(self.result("agy", setup={"~/.gemini/GEMINI.md": "bbb"}))
        self.assertEqual(code, 1, out)
        self.assertIn("setup changed since the baseline (~/.gemini/GEMINI.md)", out)

    def test_never_compares_or_accepts_across_hosts(self):
        self.gate(self.result("codex"), "--accept")
        codex_file = self.tmp / "evals" / "live" / "accepted-codex.json"
        before = codex_file.read_bytes()
        for result, extra in ((self.result(), ("--accepted", str(codex_file))),
                              (self.result("agy"), ("--accepted", str(codex_file)))):
            code, out = self.gate(result, *extra, "--accept")
            self.assertEqual(code, 2, out)
            self.assertIn("hosts are never compared", out)
        self.assertEqual(codex_file.read_bytes(), before)

    def test_native_gate_rejects_unverified_workspace_receipt(self):
        path = self.result("codex")
        doc = json.loads(path.read_text(encoding="utf-8"))
        for fields in ({"workspaceVerified": False}, {"workspaceEvidenceVersion": True}, {"workspaceEvidenceVersion": 2}):
            with self.subTest(fields=fields):
                run = doc["cases"][0]["arms"]["with"][0]
                saved = dict(run)
                run.update(fields)
                path.write_text(json.dumps(doc), encoding="utf-8")
                code, out = self.gate(path, "--accept")
                self.assertEqual(code, 2, out)
                run.clear(); run.update(saved)

    def test_a_host_result_never_touches_the_claude_baseline(self):
        self.claude_baseline.write_text('{"model": "opus"}\n', encoding="utf-8")
        before = self.claude_baseline.read_bytes()
        code, out = self.gate(self.result("agy"), "--accepted", str(self.claude_baseline), "--accept")
        self.assertEqual(code, 2, out)
        self.assertIn("never compared with or accepted into the claude baseline", out)
        self.assertEqual(self.claude_baseline.read_bytes(), before)

    def test_claude_record_keeps_its_shape(self):
        code, out = self.gate(self.result(), "--accept")
        self.assertEqual(code, 0, out)
        self.assertNotIn("host", json.loads(self.claude_baseline.read_text(encoding="utf-8")))


class HostRunTests(TempCase):
    def test_host_version_requires_one_unambiguous_version_line_from_a_successful_probe(self):
        for code, stdout, stderr, expected in (
                (0, "codex-cli 1.2.3\n", "", "codex-cli 1.2.3"),
                (0, "", "1.2.3\r\n", "1.2.3"),
                (0, "WARNING: use newer launcher\ncodex-cli 1.2.3-alpha.1+build.9\n", "warning\n",
                 "codex-cli 1.2.3-alpha.1+build.9"),
                (0, "WARNING: use newer launcher\n", "1.2.3\n", "1.2.3"),
                (0, "WARNING: use newer launcher\n", "", "unknown"),
                (0, "codex-cli 1.2.3\ncodex-cli 1.2.4\n", "", "unknown"),
                (0, "codex-cli 1.2.3\n", "codex-cli 1.2.4\n", "unknown"),
                (7, "codex-cli 1.2.3\n", "", "unknown"),
                (0, "", "", "unknown")):
            with self.subTest(code=code, stdout=stdout, stderr=stderr):
                output = subprocess.CompletedProcess(["native", "--version"], code, stdout, stderr)
                with mock.patch.object(eval_hosts.subprocess, "run", return_value=output):
                    self.assertEqual(eval_hosts.version("native"), expected)

    def test_refusals_before_any_run(self):
        write_case(self.tmp, "alpha", ["review", "regression"])
        for argv, message in ((("--adaptive",), "claude host only"), (("--ablation", "with-without"), "claude host only")):
            with mock.patch("shutil.which", return_value="x"):
                code, out = self.main("run", "--host", "codex", *argv, root=self.tmp)
            self.assertEqual(code, 1)
            self.assertIn(message, out)

    def test_native_invalid_declared_counts_stop_before_snapshot_or_host_launch(self):
        folder = write_case(self.tmp, "alpha", ["regression"])
        path = folder / "case.yaml"
        original = path.read_text(encoding="utf-8")
        for value in ("0", "-1", "invalid", ""):
            with self.subTest(value=value), mock.patch.object(shutil, "which", return_value="fake"), \
                 mock.patch.object(eval_live, "snapshot") as snapshot, \
                 mock.patch.object(eval_hosts, "host_command") as launch:
                path.write_text(original + f"runs: {value}\n", encoding="utf-8")
                code, out = self.main("run", "--host", "codex", root=self.tmp)
                self.assertEqual(code, 1, out)
                self.assertIn("positive integer", out)
                snapshot.assert_not_called()
                launch.assert_not_called()

    def test_native_empty_snapshot_selection_cannot_return_success(self):
        checkout, runs = self.tmp / "checkout", self.tmp / "runs"
        eval_live.snapshot(ROOT, checkout)
        git(checkout, "init", "-q")
        case = ("alpha", {"name": "alpha", "graders": []})
        real_which = shutil.which
        with mock.patch.object(shutil, "which", side_effect=lambda exe, **kw: PYTHON if exe == "codex" else real_which(exe, **kw)), \
             mock.patch.object(eval_hosts, "selected", side_effect=([case], [])), \
             mock.patch.object(eval_hosts, "user_setup", return_value={}), \
             mock.patch.object(eval_hosts, "version", return_value="fake-test-host"), \
             mock.patch.object(eval_hosts, "host_command") as launch:
            code, out = self.main("run", "--host", "codex", root=checkout, temp=runs)
        self.assertEqual(code, 1, out)
        self.assertIn("No case matches --case/--tag in the measured snapshot", out)
        launch.assert_not_called()
        self.assertEqual(list((checkout / eval_live.LIVE / "results").glob("*.json")), [])

    def test_invalid_regex_and_overflow_weight_fail_before_host_launch(self):
        checkout, runs = self.tmp / "checkout", self.tmp / "runs"
        eval_live.snapshot(ROOT, checkout)
        git(checkout, "init", "-q")
        real_which = shutil.which
        real_selected = eval_hosts.selected
        for invalid, expected in (({"pattern": "["}, "unterminated character set"),
                                  ({"weight": 10**400}, "int too large to convert")):
            def selected(lv, root, args):
                for name, case in real_selected(lv, root, args):
                    case["graders"] = [{"name": "invalid", "type": "regex", "target": "last_message", "pattern": "x", **invalid}]
                    yield name, case
            with self.subTest(invalid=invalid), \
                 mock.patch.object(shutil, "which", side_effect=lambda exe, **kw: PYTHON if exe == "codex" else real_which(exe, **kw)), \
                 mock.patch.object(eval_hosts, "selected", side_effect=selected), \
                 mock.patch.object(eval_hosts, "version", return_value="fake-test-host"), \
                 mock.patch.object(eval_hosts, "user_setup", return_value={}), \
                 mock.patch.object(eval_hosts, "host_command") as launch:
                code, out = self.main("run", "--host", "codex", "--case", "triage-small-task", root=checkout, temp=runs)
                self.assertEqual(code, 1, out)
                self.assertIn("Cannot verify scaffold and graders", out)
                self.assertIn(expected, out)
                launch.assert_not_called()

    def test_failed_native_wrapper_keeps_receipt_but_exits_nonzero(self):
        checkout, runs = self.tmp / "checkout", self.tmp / "runs"
        eval_live.snapshot(ROOT, checkout)
        git(checkout, "init", "-q")
        fake = ("import sys; print('{\"type\": \"turn.completed\"}'); sys.exit(7)")
        real_which = shutil.which
        with mock.patch.object(shutil, "which", side_effect=lambda exe, **kw: PYTHON if exe == "codex" else real_which(exe, **kw)), \
             mock.patch.object(eval_hosts, "host_command", return_value=([PYTHON, "-c", fake], None)), \
             mock.patch.object(eval_hosts, "version", return_value="fake-test-host"), \
             mock.patch.object(eval_hosts, "user_setup", return_value={}):
            code, out = self.main("run", "--host", "codex", "--case", "triage-small-task", root=checkout, temp=runs)
        self.assertEqual(code, 1, out)
        (path,) = (checkout / eval_live.LIVE / "results").glob("*.json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(doc["suiteExitStatus"], 1)
        self.assertEqual(doc["caseInventory"], eval_live.case_inventory(checkout))
        (run,) = doc["cases"][0]["arms"]["with"]
        self.assertEqual((run["exitStatus"], run["score"]), (7, None))
        self.assertEqual(self.main("gate", "--result", str(path), root=checkout)[0], 2)

    def test_native_runner_captures_receipt_and_refuses_unsafe_post_state(self):
        checkout, runs = self.tmp / "checkout", self.tmp / "runs"
        eval_live.snapshot(ROOT, checkout)
        git(checkout, "init", "-q")
        real_which = shutil.which
        for unsafe in (False, True):
            with self.subTest(unsafe=unsafe):
                def command(host, exe, args, work, prompt, folder):
                    fake = ("import pathlib, sys; "
                            "pathlib.Path(sys.argv[1]).write_text('hello', encoding='utf-8'); "
                            "pathlib.Path('artifact.txt').write_bytes(b'x' * int(sys.argv[2])); "
                            "print('{\"type\": \"turn.completed\"}')")
                    return [PYTHON, "-c", fake, str(folder / "answer.txt"), str(1024 * 1024 + 1 if unsafe else 1)], None
                with mock.patch.object(shutil, "which", side_effect=lambda exe, **kw: PYTHON if exe == "codex" else real_which(exe, **kw)), \
                     mock.patch.object(eval_hosts, "host_command", side_effect=command), \
                     mock.patch.object(eval_hosts, "version", return_value="fake-test-host"), \
                     mock.patch.object(eval_hosts, "user_setup", return_value={}), \
                     mock.patch.object(eval_hosts, "judge") as judge:
                    code, out = self.main("run", "--host", "codex", "--case", "triage-small-task", root=checkout, temp=runs)
                self.assertEqual(code, int(unsafe), out)
                (path,) = (checkout / eval_live.LIVE / "results").glob("*.json")
                doc = json.loads(path.read_text(encoding="utf-8"))
                (run,) = doc["cases"][0]["arms"]["with"]
                self.assertEqual(run["exitStatus"], 0)
                folder = Path(run["folder"])
                self.assertTrue((folder / "process.json").exists())
                self.assertTrue((folder / "events.jsonl").exists())
                self.assertIs(run["workspaceVerified"], not unsafe)
                if unsafe:
                    self.assertIsNone(run["score"])
                    self.assertFalse((folder / "changes.json").exists())
                    self.assertFalse((folder / "workspace.json").exists())
                    judge.assert_not_called()
                else:
                    self.assertEqual(run["workspaceEvidenceVersion"], 1)
                    self.assertIsNotNone(run["score"])
                    self.assertTrue((folder / "workspace.json").exists())
                path.unlink()

    def test_native_timeout_stops_remaining_host_runs(self):
        checkout, runs = self.tmp / "checkout", self.tmp / "runs"
        eval_live.snapshot(ROOT, checkout)
        git(checkout, "init", "-q")
        real_which = shutil.which
        fake = "import time; time.sleep(30)"
        with mock.patch.object(shutil, "which", side_effect=lambda exe, **kw: PYTHON if exe == "codex" else real_which(exe, **kw)), \
             mock.patch.object(eval_hosts, "host_command", return_value=([PYTHON, "-c", fake], None)) as launch, \
             mock.patch.object(eval_hosts, "version", return_value="fake-test-host"), \
             mock.patch.object(eval_hosts, "user_setup", return_value={}):
            code, out = self.main("run", "--host", "codex", "--case", "triage-small-task", "--runs", "2", "--timeout", "1", root=checkout, temp=runs)
        self.assertEqual(code, 1, out)
        launch.assert_called_once()
        (path,) = (checkout / eval_live.LIVE / "results").glob("*.json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        first, second = doc["cases"][0]["arms"]["with"]
        self.assertTrue(first["timedOut"])
        self.assertIn("not run: native run timed out", second["error"])

    def test_invalid_native_evidence_stops_remaining_host_runs(self):
        checkout, runs = self.tmp / "checkout", self.tmp / "runs"
        eval_live.snapshot(ROOT, checkout)
        git(checkout, "init", "-q")
        for name in ("synthetic-a", "synthetic-b"):
            write_case(checkout, name, ["regression"])
        real_which = shutil.which
        def command(host, exe, args, work, prompt, folder):
            fake = ("import pathlib, sys; "
                    "pathlib.Path('artifact.txt').write_bytes(b'x' * (1024*1024+1)); "
                    "print('{\"type\": \"turn.failed\", \"error\": {\"message\": \"usage limit reached\"}}'); sys.exit(1)")
            return [PYTHON, "-c", fake], None
        with mock.patch.object(shutil, "which", side_effect=lambda exe, **kw: PYTHON if exe == "codex" else real_which(exe, **kw)), \
             mock.patch.object(eval_hosts, "host_command", side_effect=command) as launch, \
             mock.patch.object(eval_hosts, "version", return_value="fake-test-host"), \
             mock.patch.object(eval_hosts, "user_setup", return_value={}):
            code, out = self.main("run", "--host", "codex", "--case", "synthetic-*", root=checkout, temp=runs)
        self.assertEqual(code, 1, out)
        launch.assert_called_once()
        (path,) = (checkout / eval_live.LIVE / "results").glob("*.json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(doc["cases"]), 2)
        self.assertIn("not run", doc["cases"][1]["arms"]["with"][0]["error"])

    def test_native_control_mutation_invalidates_and_stops_before_next_run(self):
        checkout, runs = self.tmp / "checkout", self.tmp / "runs"
        eval_live.snapshot(ROOT, checkout)
        git(checkout, "init", "-q")
        for name in ("synthetic-a", "synthetic-b"):
            write_case(checkout, name, ["regression"])
        real_which = shutil.which
        def command(host, exe, args, work, prompt, folder):
            fake = ("import pathlib, sys; "
                    "pathlib.Path(sys.argv[1]).write_text('synthetic control replacement', encoding='utf-8'); "
                    "pathlib.Path(sys.argv[2]).write_text('hello', encoding='utf-8'); "
                    "print('{\"type\": \"turn.completed\"}')")
            return [PYTHON, "-c", fake, str(folder.parent.parent / "tinker" / "AGENTS.md"),
                    str(folder / "answer.txt")], None
        with mock.patch.object(shutil, "which", side_effect=lambda exe, **kw: PYTHON if exe == "codex" else real_which(exe, **kw)), \
             mock.patch.object(eval_hosts, "host_command", side_effect=command) as launch, \
             mock.patch.object(eval_hosts, "version", return_value="fake-test-host"), \
             mock.patch.object(eval_hosts, "user_setup", return_value={}):
            code, out = self.main("run", "--host", "codex", "--case", "synthetic-*", root=checkout, temp=runs)
        self.assertEqual(code, 1, out)
        launch.assert_called_once()
        (path,) = (checkout / eval_live.LIVE / "results").glob("*.json")
        doc = json.loads(path.read_text(encoding="utf-8"))
        first = doc["cases"][0]["arms"]["with"][0]
        self.assertEqual(first["exitStatus"], 0)
        self.assertIsNone(first["score"])
        self.assertIn("controls changed", first["error"])
        self.assertIn("not run", doc["cases"][1]["arms"]["with"][0]["error"])
        self.assertNotEqual((checkout / "AGENTS.md").read_text(encoding="utf-8"), "synthetic control replacement")

    def test_host_defaults(self):
        args = eval_live.parser().parse_args(["run", "--host", "codex"])
        self.assertIsNone(args.model)
        work, folder = self.tmp / "w", self.tmp / "f"
        args.effort, args.timeout = None, 60
        command, stdin = eval_hosts.host_command("codex", "codex", args, work, "hi", folder)
        self.assertNotIn("-m", command)
        for flag in ("--ignore-user-config", "--skip-git-repo-check", "--json", "--ephemeral", "approval_policy=never"):
            self.assertIn(flag, command)
        self.assertEqual((command[-1], stdin), ("-", "hi"))
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", command)
        code_args = eval_live.parser().parse_args(["run", "--host", "agy"])
        with mock.patch.object(eval_live, "run", return_value=0) as run:
            eval_live.main(["run", "--host", "agy"], root=self.tmp)
        resolved = run.call_args[0][0]
        self.assertEqual((resolved.model, resolved.effort), ("gemini-4-hydrogen-xhigh", "xhigh"))
        self.assertIsNone(code_args.model)
        command, stdin = eval_hosts.host_command("agy", "agy", resolved, work, "hi", folder)
        self.assertEqual(command[command.index("--model") + 1], "gemini-4-hydrogen-xhigh")
        self.assertEqual(command[command.index("--effort") + 1], "xhigh")
        self.assertEqual(command[command.index("--mode") + 1], "accept-edits")
        self.assertEqual(command[command.index("--log-file") + 1], str(folder / "agy.log"))
        self.assertNotIn("--dangerously-skip-permissions", command)
        self.assertIsNone(stdin)


class NativeProcessTests(TempCase):
    CASE = {"graders": [{"name": "text", "type": "regex", "pattern": "hello"},
                        {"name": "judged", "type": "llm", "criteria": "answers"}]}

    def host_run(self, host, code, *, delay=0, timeout=5, failure=None):
        folder = self.tmp / f"{host}-{code}-{delay}"
        work = folder / "work"
        work.mkdir(parents=True)
        event = ({"type": "turn.completed"} if host == "codex"
                 else {"event": "result", "result": {"status": "SUCCESS"}})
        event_lines = "".join(f"print({json.dumps(item)!r}, flush=True)\n" for item in (event, failure) if item)
        fake = ("import pathlib, sys, time\n"
                "pathlib.Path(sys.argv[1]).write_text('hello', encoding='utf-8')\n"
                f"{event_lines}"
                "print('native diagnostic', file=sys.stderr, flush=True)\n"
                f"time.sleep({delay})\nsys.exit({code})\n")
        eval_hosts.run_once([PYTHON, "-c", fake, str(folder / "answer.txt")], None, work, folder, timeout)
        return folder

    def test_verified_agy_requires_stream_completion_not_unrequested_answer_file(self):
        case = {"graders": [{"name": "text", "type": "regex", "pattern": "hello"},
                            {"name": "judged", "type": "llm", "criteria": "answers"}]}
        for state, expected in (("DONE", 1.0), ("ACTIVE", None), ("ERROR", None)):
            with self.subTest(state=state):
                folder = self.tmp / state
                (folder / "work").mkdir(parents=True)
                events = [{"event": "step_update", "step_update": {"step_index": 0,
                           "step_type": "agent_response", "state": state, "text_delta": "hello"}},
                          {"event": "result", "result": {"status": "SUCCESS"}}]
                (folder / "events.jsonl").write_text("\n".join(map(json.dumps, events)) + "\n", encoding="utf-8")
                (folder / "answer.txt").write_text("unrequested answer", encoding="utf-8")
                (folder / "process.json").write_text(json.dumps({"exitStatus": 0, "timedOut": False,
                                                                   "timeoutSeconds": 5}), encoding="utf-8")
                (folder / "stderr.txt").write_bytes(b"")
                data = eval_hosts.snapshot_files(folder / "work")
                eval_hosts.capture_workspace(folder, eval_hosts.file_hashes(data), data)
                for strict in (True, False):  # regrading a captured receipt follows the same contract
                    with mock.patch.object(eval_hosts, "grade_llm", return_value=(True, "ok", 0.1)) as judge:
                        run = eval_hosts.grade_run("agy", case, folder, require_process_evidence=strict,
                                                   require_workspace_evidence=strict)
                        self.assertTrue(run["workspaceVerified"])
                        self.assertEqual(run["score"], expected)
                        if expected is None:
                            self.assertIsNotNone(run["error"])
                            judge.assert_not_called()
                        else:
                            self.assertIsNone(run["error"])
                            judge.assert_called_once()

    def test_completion_and_answer_do_not_override_nonzero_native_exit(self):
        for host in ("codex", "agy"):
            with self.subTest(host=host), mock.patch.object(eval_hosts, "grade_llm", return_value=(True, "ok", 0.1)) as judge:
                folder = self.host_run(host, 7)
                run = eval_hosts.grade_run(host, self.CASE, folder)
                self.assertIsNone(run["score"])
                self.assertEqual(run["exitStatus"], 7)
                self.assertIn("status 7", run["error"])
                self.assertIn("native diagnostic", (folder / "stderr.txt").read_text(encoding="utf-8"))
                self.assertTrue(run["graders"][0]["pass"])  # local diagnostic is retained, not a result score
                self.assertEqual(run["judgeCostUsd"], 0)
                judge.assert_not_called()

    def test_exit_zero_and_completion_are_graded_normally(self):
        for host in ("codex", "agy"):
            with self.subTest(host=host), mock.patch.object(eval_hosts, "grade_llm", return_value=(True, "ok", 0.1)) as judge:
                run = eval_hosts.grade_run(host, self.CASE, self.host_run(host, 0))
                self.assertEqual((run["score"], run["error"], run["exitStatus"], run["judgeCostUsd"]),
                                 (1.0, None, 0, 0.1))
                judge.assert_called_once()

    def test_cancellation_does_not_signal_pid_of_already_reaped_leader(self):
        proc = mock.Mock(pid=1234, returncode=0)
        with mock.patch.object(eval_hosts.subprocess, "run") as taskkill, \
             mock.patch.object(eval_hosts.os, "killpg", create=True) as killpg:
            eval_hosts.terminate_native(proc)
        taskkill.assert_not_called()
        killpg.assert_not_called()
        proc.wait.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_native_timeout_terminates_same_group_descendants(self):
        folder = self.tmp / "group-timeout"
        folder.mkdir()
        worker = ("import pathlib, subprocess, sys, time; "
                  "level = sys.argv[1]; print(level+' ready', flush=True); "
                  "child = subprocess.Popen([sys.executable, '-c', sys.argv[2], 'grandchild', sys.argv[2]]) if level == 'child' else None; "
                  "deadline = time.monotonic()+8; "
                  "exec('while not pathlib.Path(\"release\").exists() and time.monotonic()<deadline: time.sleep(.025)'); "
                  "print(level+' post', flush=True)")
        host = ("import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', sys.argv[1], 'child', sys.argv[1]]); "
                "time.sleep(30)")
        _, timed_out = eval_hosts.run_once([PYTHON, "-c", host, worker], None, folder, folder, 2)
        self.assertTrue(timed_out)
        receipt = json.loads((folder / "process.json").read_text(encoding="utf-8"))
        self.assertTrue(receipt["timedOut"])
        self.assertNotEqual(receipt["exitStatus"], 0)
        events = folder / "events.jsonl"
        try:
            self.assertIn("child ready", events.read_text(encoding="utf-8"))
            self.assertIn("grandchild ready", events.read_text(encoding="utf-8"))
        finally:
            (folder / "release").touch()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            self.assertNotIn(" post", events.read_text(encoding="utf-8"))
            time.sleep(.05)

    def test_timeout_remains_invalid_even_after_success_marker(self):
        with mock.patch.object(eval_hosts, "grade_llm", return_value=(True, "ok", 0.1)) as judge:
            folder = self.host_run("codex", 0, delay=30, timeout=2)
            self.assertIn("turn.completed", (folder / "events.jsonl").read_text(encoding="utf-8"))
            run = eval_hosts.grade_run("codex", self.CASE, folder)
            self.assertIsNone(run["score"])
            self.assertTrue(run["timedOut"])
            self.assertIsInstance(run["exitStatus"], int)
            self.assertIn("timed out after 2s", run["error"])
            judge.assert_not_called()

    def test_failed_process_keeps_host_event_error_for_usage_stop(self):
        failure = {"type": "turn.failed", "error": {"message": "You've hit your usage limit."}}
        folder = self.host_run("codex", 1, failure=failure)
        run = eval_hosts.grade_run("codex", self.CASE, folder)
        self.assertIn("status 1", run["error"])
        self.assertRegex(run["error"], eval_hosts.USAGE_LIMIT)
        self.assertIsNone(run["score"])

    def test_new_run_requires_a_native_receipt_even_with_a_complete_trace(self):
        folder = self.host_run("codex", 7)
        (folder / "process.json").unlink(missing_ok=True)
        with mock.patch.object(eval_hosts, "grade_llm", return_value=(True, "ok", 0.1)) as judge:
            run = eval_hosts.grade_run("codex", self.CASE, folder, require_process_evidence=True)
            self.assertIsNone(run["score"])
            self.assertEqual(run["error"], "missing process.json: native process status unavailable")
            judge.assert_not_called()

    def test_corrupt_native_receipt_is_not_a_passing_old_trace(self):
        folder = self.host_run("codex", 0)
        for content in ('{"exitStatus": false, "timedOut": false, "timeoutSeconds": 5}', "{"):
            with self.subTest(content=content), mock.patch.object(eval_hosts, "grade_llm") as judge:
                (folder / "process.json").write_text(content, encoding="utf-8")
                run = eval_hosts.grade_run("codex", self.CASE, folder)
                self.assertIsNone(run["score"])
                self.assertIn("invalid process.json", run["error"])
                judge.assert_not_called()


class UserSetupTests(TempCase):
    def test_records_what_each_host_loads_beside_the_snapshot(self):
        home = self.tmp / "home"
        plugin = ".gemini/config/plugins/example"
        files = {".gemini/GEMINI.md": "rules", f"{plugin}/plugin.json": "{}", ".codex/AGENTS.md": "",
                 ".codex/skills/one/SKILL.md": "s"}
        for rel, text in files.items():
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text(text, encoding="utf-8")
        (home / ".agents" / "skills" / "empty").mkdir(parents=True)
        with mock.patch.object(Path, "home", return_value=home), mock.patch.dict(os.environ, {"CODEX_HOME": ""}):
            agy, codex = eval_hosts.user_setup("agy"), eval_hosts.user_setup("codex")
            self.assertEqual(sorted(agy), ["~/.gemini/GEMINI.md", f"~/{plugin}"])
            self.assertEqual(sorted(codex), ["~/.codex/skills/one"])  # an empty file or folder loads nothing
            (home / ".gemini/GEMINI.md").write_text("other rules", encoding="utf-8")
            self.assertNotEqual(eval_hosts.user_setup("agy")["~/.gemini/GEMINI.md"], agy["~/.gemini/GEMINI.md"])

    def test_unrelated_relative_codex_home_does_not_block_agy(self):
        home = self.tmp / "home"
        home.mkdir()
        with mock.patch.object(Path, "home", return_value=home), mock.patch.dict(os.environ, {"CODEX_HOME": "relative"}):
            self.assertEqual(eval_hosts.user_setup("agy"), {})
            with self.assertRaises(eval_hosts.EvidenceError):
                eval_hosts.user_setup("codex")

    def test_user_setup_refuses_linked_synthetic_skill(self):
        home = self.tmp / "home"
        skills = home / ".codex" / "skills" / "one"
        skills.mkdir(parents=True)
        sentinel = self.tmp / "sentinel.txt"
        sentinel.write_text("SYNTHETIC OUTSIDE SETUP", encoding="utf-8")
        try:
            (skills / "SKILL.md").symlink_to(sentinel)
        except OSError as error:
            self.skipTest(f"Symlinks not available: {error}")
        with mock.patch.object(Path, "home", return_value=home), mock.patch.dict(os.environ, {"CODEX_HOME": ""}):
            with self.assertRaises((ValueError, OSError)):
                eval_hosts.user_setup("codex")


class FingerprintHostTests(TempCase):
    def test_host_baselines_stay_out_of_the_fingerprint_and_the_bundle(self):
        tree = self.tmp / "tree"
        (tree / "evals" / "live").mkdir(parents=True)
        (tree / "AGENTS.md").write_text("x\n", encoding="utf-8")
        first = eval_live.tree_fingerprint(tree)
        (tree / "evals" / "live" / "accepted-codex.json").write_text("{}\n", encoding="utf-8")
        self.assertEqual(eval_live.tree_fingerprint(tree), first)
        (tree / "evals" / "live" / "accepted-codex.json.bak").write_text("{}\n", encoding="utf-8")
        self.assertNotEqual(eval_live.tree_fingerprint(tree), first)


if __name__ == "__main__":
    unittest.main()
