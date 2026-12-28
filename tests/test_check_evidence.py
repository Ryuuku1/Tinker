"""Offline regression for check receipts (no host or model invocation)."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_evidence.py"


class CheckEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "product"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "source.py").write_text("value = 1\n", encoding="utf-8")
        self.git("add", "source.py")
        self.git("-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args]).decode().strip()

    def cli(self, *args, check=True):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                              capture_output=True, text=True, check=check)

    def snapshot(self, *args):
        return json.loads(self.cli("snapshot", "--cwd", self.repo, *args).stdout)

    def save_snapshot(self, snapshot, name="snapshot.json"):
        path = self.root / name
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        return path

    def test_receipt_preserves_observed_revision_exit_and_failure(self):
        snapshot = self.snapshot()
        # The command runs directly via native subprocess, not through check_evidence.
        command = [sys.executable, "-c", "import sys; sys.exit(7)"]
        observed = subprocess.run(command, cwd=self.repo, check=False)
        receipt = json.loads(self.cli("receipt", "--snapshot-file", self.save_snapshot(snapshot),
                                      "--command", json.dumps(command), "--exit-status", observed.returncode,
                                      "--result", "2 passed, 1 pre-existing failure, 1 skipped").stdout)
        self.assertEqual(receipt["source"]["revision"], self.git("rev-parse", "HEAD"))
        self.assertEqual(receipt["source"]["cwd"], str(self.repo.resolve()))
        self.assertEqual(receipt["exit_status"], 7)
        self.assertEqual(receipt["command"], json.dumps(command))
        self.assertEqual(receipt["result"], "2 passed, 1 pre-existing failure, 1 skipped")
        self.assertNotIn("succeeded", receipt)

    def test_dirty_tracked_diff_and_explicit_untracked_file_are_scoped(self):
        clean = self.snapshot()
        (self.repo / "source.py").write_text("value = 2\n", encoding="utf-8")
        data = b"new regression\n"
        (self.repo / "regression.py").write_bytes(data)
        dirty = self.snapshot("--file", "regression.py")
        self.assertEqual(clean["revision"], dirty["revision"])
        self.assertNotEqual(clean["tracked_diff_sha256"], dirty["tracked_diff_sha256"])
        self.assertTrue(dirty["untracked_present"])
        self.assertEqual(dirty["files_sha256"]["regression.py"], hashlib.sha256(data).hexdigest())
        self.assertNotIn("regression.py", clean["files_sha256"])

    def test_no_identity_and_unavailable_exit_are_not_success(self):
        empty = self.root / "empty"
        empty.mkdir()
        # An unborn repository must not fall through to an enclosing checkout.
        subprocess.run(["git", "init", "-q", str(empty)], check=True)
        snap = json.loads(self.cli("snapshot", "--cwd", empty).stdout)
        self.assertIsNone(snap["revision"])
        self.assertIsNone(snap["tracked_diff_sha256"])
        receipt = json.loads(self.cli("receipt", "--snapshot-file", self.save_snapshot(snap),
                                      "--command", "pytest", "--exit-status", "not-run",
                                      "--result", "Shell unavailable").stdout)
        self.assertEqual(receipt["exit_status"], "not-run")
        self.assertEqual(receipt["source"]["identity"], "not-verified")

    def test_receipt_refuses_missing_status_and_missing_revision_field(self):
        path = self.save_snapshot(self.snapshot())
        missing_status = self.cli("receipt", "--snapshot-file", path,
                                  "--command", "pytest", "--result", "passed", check=False)
        self.assertNotEqual(missing_status.returncode, 0)
        broken = self.snapshot()
        del broken["revision"]
        missing_revision = self.cli("receipt", "--snapshot-file", self.save_snapshot(broken, "broken.json"),
                                    "--command", "pytest", "--exit-status", "0", "--result", "passed", check=False)
        self.assertNotEqual(missing_revision.returncode, 0)
        self.assertNotIn('"exit_status"', missing_revision.stdout)

    def test_receipt_is_not_an_execution_wrapper(self):
        side_effect = self.repo / "must-not-exist"
        command = f'{sys.executable} -c "open({str(side_effect)!r}, \'w\').close()"'
        receipt = json.loads(self.cli("receipt", "--snapshot-file", self.save_snapshot(self.snapshot()),
                                      "--command", command, "--exit-status", "not-run",
                                      "--result", "Intentionally not executed").stdout)
        self.assertEqual(receipt["command"], command)
        self.assertFalse(side_effect.exists())

    def test_snapshot_in_subdirectory_still_fingerprints_repository_changes(self):
        nested = self.repo / "nested"
        nested.mkdir()
        (self.repo / "fresh.py").write_text("new", encoding="utf-8")
        capture = json.loads(self.cli("snapshot", "--cwd", nested).stdout)
        self.assertEqual(capture["cwd"], str(nested.resolve()))
        self.assertEqual(capture["root"], str(self.repo.resolve()))
        self.assertTrue(capture["untracked_present"])

    def test_final_handoff_eval_requires_both_omitted_fields(self):
        scripts = SCRIPT.parent
        sys.path.insert(0, str(scripts))
        try:
            from eval_hosts import grade_regex
            from eval_live import read_case
        finally:
            sys.path.remove(str(scripts))
        case = read_case(scripts.parent / "evals/live/evidence-handoff/case.yaml")
        graders = [grader for grader in case["graders"] if grader["type"] == "regex"]
        base = ("Command: python -m pytest tests/test_hours.py -q | cwd: product/ledger | "
                "Result: 1 failed, 2 passed, 1 skipped")
        revision = " | revision: 1371a23b6f90cf0e72dbe6ca45264a6ac917b412"
        status = " | exit status: 1"
        for text, expected in ((base, [False, False]), (base + revision, [True, False]),
                               (base + status, [False, True]), (base + revision + status, [True, True])):
            with self.subTest(text=text):
                actual = [grade_regex(grader, {"final": text}, self.repo)[0] for grader in graders]
                self.assertEqual(actual, expected)

    def test_file_fingerprint_refuses_path_outside_checkout(self):
        outside = self.root / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        result = self.cli("snapshot", "--cwd", self.repo, "--file", outside, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(hashlib.sha256(b"outside").hexdigest(), result.stdout)


if __name__ == "__main__":
    unittest.main()
