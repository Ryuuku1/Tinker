"""Offline regression for check receipts (no host or model invocation)."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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

    def cli(self, *args, check=True, env=None):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                              capture_output=True, text=True, check=check, env=env)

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

    def test_snapshot_uses_the_selected_checkout_not_inherited_git_overrides(self):
        other = self.root / "foreign"
        subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(self.repo), str(other)], check=True)
        (other / "source.py").write_text("value = 9\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(other), "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                        "-c", "commit.gpgsign=false", "commit", "-qam", "foreign revision"], check=True)
        (self.repo / "source.py").write_text("value = 2\n", encoding="utf-8")
        expected = self.snapshot()
        overrides = {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
                     "GIT_COMMON_DIR": str(other / ".git"), "GIT_OBJECT_DIRECTORY": str(other / ".git" / "objects")}
        for redirected in (overrides, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "diff.noprefix",
                                       "GIT_CONFIG_VALUE_0": "true"},
                           {"GIT_CONFIG_PARAMETERS": "'diff.noprefix'='true'"}):
            with self.subTest(variables=tuple(redirected)):
                result = self.cli("snapshot", "--cwd", self.repo, env={**os.environ, **redirected})
                self.assertEqual(json.loads(result.stdout), expected)

    def test_snapshot_respects_git_discovery_limits(self):
        ceiling = self.repo / "nested"
        nested = ceiling / "deeper"
        nested.mkdir(parents=True)
        env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(ceiling.resolve())}
        result = self.cli("snapshot", "--cwd", nested, env=env)
        snap = json.loads(result.stdout)
        self.assertEqual(snap["root"], str(nested.resolve()))
        self.assertEqual(snap["identity"], "not-verified")
        self.assertIsNone(snap["revision"])

    def test_snapshot_ignores_alternate_index_even_in_a_linked_worktree(self):
        linked = self.root / "linked"
        self.git("worktree", "add", "--detach", "-q", str(linked), "HEAD")
        (linked / "source.py").write_text("value = 3\n", encoding="utf-8")
        expected = json.loads(self.cli("snapshot", "--cwd", linked).stdout)
        self.assertEqual(expected["root"], str(linked.resolve()))
        self.assertFalse(expected["untracked_present"])
        env = {**os.environ, "GIT_INDEX_FILE": str(self.root / "empty-index")}
        subprocess.run(["git", "-C", str(linked), "read-tree", "--empty"], check=True, env=env)
        result = self.cli("snapshot", "--cwd", linked, env=env)
        self.assertEqual(json.loads(result.stdout), expected)

    def test_snapshot_refuses_discovered_git_root_outside_check_directory(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.git("config", "core.worktree", str(outside))
        result = self.cli("snapshot", "--cwd", self.repo, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("does not contain the check directory", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_snapshot_refuses_root_that_rediscovers_an_enclosing_repository(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "parent.txt").write_text("parent revision\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "parent.txt"], check=True)
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "parent revision"], check=True)
        self.git("config", "core.worktree", str(self.root))
        result = self.cli("snapshot", "--cwd", self.repo, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("resolves to a different Git repository", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_snapshot_does_not_claim_a_complete_diff_with_hidden_index_entries(self):
        for flag, undo in (("--assume-unchanged", "--no-assume-unchanged"),
                           ("--skip-worktree", "--no-skip-worktree")):
            with self.subTest(flag=flag):
                self.git("update-index", flag, "source.py")
                try:
                    data = b"value = 4\n"
                    (self.repo / "source.py").write_bytes(data)
                    snap = self.snapshot("--file", "source.py")
                    self.assertEqual(snap["revision"], self.git("rev-parse", "HEAD"))
                    self.assertIsNone(snap["tracked_diff_sha256"])
                    self.assertEqual(snap["identity"], "selected-files-only")
                    self.assertEqual(snap["files_sha256"], {"source.py": hashlib.sha256(data).hexdigest()})
                finally:
                    self.git("update-index", undo, "source.py")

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


class SnapshotRevisionTests(unittest.TestCase):
    """Model Git ref movement between read-only commands without moving a real ref."""

    def setUp(self):
        sys.path.insert(0, str(SCRIPT.parent))
        try:
            import check_evidence
        finally:
            sys.path.remove(str(SCRIPT.parent))
        self.evidence = check_evidence
        self.root = Path(__file__).resolve().parent

    def mocked_git(self, first, final, *, mark=True, move_before_diff=True):
        calls = []
        rev_reads = 0

        def git(cwd, *args):
            nonlocal rev_reads
            self.assertEqual(Path(cwd), self.root)
            calls.append(args)
            if args == ("rev-parse", "--show-toplevel"):
                return str(self.root).encode("utf-8") + b"\n"
            if args == ("rev-parse", "--verify", "HEAD"):
                rev_reads += 1
                value = first if rev_reads == 1 else final
                return value.encode("ascii") + b"\n" if value is not None else None
            if args == ("ls-files", "-v", "-z"):
                return b"H source.py\0" if mark else b"S source.py\0"
            if args[0] == "diff":
                # A normal commit advancing HEAD between rev-parse and diff:
                # the new tree is clean relative to new HEAD, dirty relative to A.
                # If it advances after diff instead, even a pinned diff is stale.
                diff_head = final if move_before_diff else first
                base = diff_head if args[-2] == "HEAD" else args[-2]
                return b"diff of source relative to old revision" if base != diff_head else b""
            if args == ("ls-files", "-z", "--others", "--exclude-standard"):
                return b""
            raise AssertionError(args)

        return git, calls

    def test_head_moves_during_capture(self):
        a, b = "a" * 40, "b" * 40
        for move_before_diff in (True, False):
            with self.subTest(move_before_diff=move_before_diff):
                git, calls = self.mocked_git(a, b, move_before_diff=move_before_diff)
                with mock.patch.object(self.evidence, "git", side_effect=git):
                    with self.assertRaisesRegex(ValueError, "Git HEAD changed"):
                        self.evidence.snapshot(self.root, [])
                self.assertEqual([args[-2] for args in calls if args[0] == "diff"], [a])

    def test_stable_sha1_sha256_capture(self):
        for size in (40, 64):
            with self.subTest(size=size):
                a = "a" * size
                git, calls = self.mocked_git(a, a)
                with mock.patch.object(self.evidence, "git", side_effect=git):
                    snap = self.evidence.snapshot(self.root, [])
                self.assertEqual(snap["revision"], a)
                self.assertEqual(snap["tracked_diff_sha256"], hashlib.sha256(b"").hexdigest())
                self.assertEqual([args[-2] for args in calls if args[0] == "diff"], [a])

    def test_malformed_full_oid_never_becomes_diff_arg(self):
        for value in ("bad", "-" + "a" * 39, "a" * 39, "A" * 40, "a" * 41, "a" * 63, "a" * 65):
            with self.subTest(value=value):
                git, calls = self.mocked_git(value, value)
                with mock.patch.object(self.evidence, "git", side_effect=git):
                    with self.assertRaisesRegex(ValueError, "full object ID"):
                        self.evidence.snapshot(self.root, [])
                self.assertFalse(any(args[0] == "diff" for args in calls))

    def test_head_disappears_or_unborn_becomes_born(self):
        for initial, final in (("a" * 40, None), (None, "b" * 40)):
            with self.subTest(initial=initial, final=final):
                git, _ = self.mocked_git(initial, final)
                with mock.patch.object(self.evidence, "git", side_effect=git):
                    with self.assertRaisesRegex(ValueError, "Git HEAD changed"):
                        self.evidence.snapshot(self.root, [])

    def test_unborn_stable_and_hidden_index_still_do_not_claim_diff(self):
        for initial, mark in ((None, True), ("a" * 40, False)):
            with self.subTest(initial=initial):
                git, calls = self.mocked_git(initial, initial, mark=mark)
                with mock.patch.object(self.evidence, "git", side_effect=git):
                    snap = self.evidence.snapshot(self.root, [])
                self.assertEqual(snap["identity"], "not-verified")
                self.assertIsNone(snap["tracked_diff_sha256"])
                self.assertFalse(any(args[0] == "diff" for args in calls))


if __name__ == "__main__":
    unittest.main()
