import contextlib
import io
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cleanup  # noqa: E402

DAY = 86400


def put(path, size=4):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.truncate(size)


def age(path, days):
    """Files first, then folders deepest first, so a folder's own time is not refreshed by its children."""
    when = time.time() - days * DAY
    if path.is_dir() and not cleanup.is_link(path):
        entries = []
        for folder, dirs, files in os.walk(path, followlinks=False):
            dirs[:] = [d for d in dirs if not cleanup.is_link(os.path.join(folder, d))]
            entries += [os.path.join(folder, f) for f in files] + [os.path.join(folder, d) for d in dirs]
        for entry in sorted(entries, key=len, reverse=True):
            os.utime(entry, (when, when))
    os.utime(path, (when, when))


def link(at, target):
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, at, target_is_directory=True)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="tinker_sweeptest_")).resolve()
        self.addCleanup(self.remove_base)
        self.temp = self.base / "temp"
        self.root = self.base / "tinker"
        self.outside = self.base / "outside"

    def remove_base(self):
        for folder, dirs, files in os.walk(self.base, followlinks=False):
            for d in dirs:
                if cleanup.is_link(os.path.join(folder, d)):
                    os.rmdir(os.path.join(folder, d)) if os.name == "nt" else os.unlink(os.path.join(folder, d))
        cleanup.remove(self.base)

    def fixture(self):
        t = self.temp
        put(t / "tinker_eval_old" / "tinker" / "a.txt")
        put(t / "tinker_eval_old" / "repo" / ".git" / "objects" / "ab" / "cd")
        os.chmod(t / "tinker_eval_old" / "repo" / ".git" / "objects" / "ab" / "cd", stat.S_IREAD)
        age(t / "tinker_eval_old", 10)
        put(t / "tinker_eval_new" / "a.txt")
        put(t / "tinker_evaltest_mixed" / "deep" / "old.txt")
        age(t / "tinker_evaltest_mixed", 10)
        put(t / "tinker_evaltest_mixed" / "deep" / "fresh.txt")
        age(t / "tinker_evaltest_mixed" / "deep", 10)  # the fresh file alone keeps it
        os.utime(t / "tinker_evaltest_mixed" / "deep" / "fresh.txt")
        age(t / "tinker_evaltest_mixed", 10)
        os.utime(t / "tinker_evaltest_mixed" / "deep" / "fresh.txt")
        put(t / "someone_else" / "a.txt")
        age(t / "someone_else", 30)
        put(t / "tinker-task-old.log")
        age(t / "tinker-task-old.log", 10)
        put(t / "claude" / "proj" / "sess_old" / "scratchpad" / "a.txt")
        age(t / "claude" / "proj" / "sess_old", 10)
        put(t / "claude" / "proj" / "sess_5d" / "a.txt")
        age(t / "claude" / "proj" / "sess_5d", 5)
        put(t / "claude" / "proj" / "sess_new" / "a.txt")
        put(self.outside / "keep.txt")
        put(t / "tinker_eval_link" / "a.txt")
        link(t / "tinker_eval_link" / "to-outside", self.outside)
        age(t / "tinker_eval_link", 10)
        cache = self.root / ".tinker" / "graphs" / "project" / "app-0123456789ab" / "cache"
        put(cache / ".gfy-replace-bak-1.tmp")
        age(cache / ".gfy-replace-bak-1.tmp", 3)
        put(cache / ".gfy-replace-bak-2.tmp")
        put(cache / "ast" / "v1" / "entry.json")
        age(cache / "ast", 30)
        evidence = self.root / ".tinker" / "evidence" / "task-1"
        put(evidence / "gates" / "red-bin" / "app.dll", 11 * 2**20)
        put(evidence / "gates" / "red-bin" / "obj" / "x.dll", 2**20)
        put(evidence / "gates" / "test.trx", 11 * 2**20)
        self.cache = cache
        self.evidence = evidence
        self.gone = [t / n for n in ("tinker_eval_old", "tinker-task-old.log", "claude/proj/sess_old", "tinker_eval_link")]
        self.stay = [t / n for n in ("tinker_eval_new", "tinker_evaltest_mixed", "someone_else", "claude/proj/sess_5d",
                                     "claude/proj/sess_new")]

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cleanup.main(["--root", str(self.root), "--temp", str(self.temp), "--no-docker", *args])
        return code, out.getvalue()

    def test_dry_run_deletes_nothing_and_names_what_would_go(self):
        self.fixture()
        code, out = self.run_main("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("Would remove: 5,", out)
        for path in self.gone + self.stay + [self.cache / ".gfy-replace-bak-1.tmp"]:
            self.assertTrue(os.path.lexists(path), path)

    def test_deletes_only_idle_tinker_leftovers_and_never_through_a_link(self):
        self.fixture()
        code, out = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertIn("Removed: 5,", out)
        for path in self.gone:
            self.assertFalse(os.path.lexists(path), path)
        for path in self.stay:
            self.assertTrue(path.exists(), path)
        self.assertTrue((self.outside / "keep.txt").exists())
        self.assertFalse((self.cache / ".gfy-replace-bak-1.tmp").exists())
        self.assertTrue((self.cache / ".gfy-replace-bak-2.tmp").exists())
        self.assertTrue((self.cache / "ast" / "v1" / "entry.json").exists())

    def test_reports_evidence_build_output_once_and_keeps_it(self):
        self.fixture()
        _code, out = self.run_main()
        self.assertIn("evidence/task-1/gates/red-bin: 12.0 MiB", out)
        self.assertNotIn("red-bin/obj", out)
        self.assertNotIn("test.trx", out)
        self.assertTrue((self.evidence / "gates" / "red-bin" / "app.dll").exists())

    def test_linked_managed_graph_roots_are_not_walked_in_preview_or_cleanup(self):
        self.temp.mkdir(parents=True)
        # All targets are disposable siblings inside this test's own temporary directory.
        # link() creates directory junctions on Windows rather than requiring symlink privileges.
        for i, suffix in enumerate((Path("."), Path(".tinker"), Path(".tinker/graphs"),
                                    Path(".tinker/graphs/project"))):
            with self.subTest(link_at=str(suffix)):
                root = self.base / f"scope-{i}"
                at = root / suffix
                target = self.base / f"target-{i}"
                relative = (root / ".tinker" / "graphs" / "project" / "app" / ".gfy-replace-bak-1.tmp")
                original = target / relative.relative_to(at)
                put(original)
                age(original, 5)
                at.parent.mkdir(parents=True, exist_ok=True)
                link(at, target)
                for dry in (True, False):
                    result = cleanup.sweep(root, self.temp, 3, 7, dry, docker=False)
                    self.assertEqual(result["removed"], [], result)
                    self.assertTrue(original.is_file())

    def test_linked_evidence_roots_are_not_reported(self):
        self.temp.mkdir(parents=True)
        for i, suffix in enumerate((Path("."), Path(".tinker"), Path(".tinker/evidence"),
                                    Path(".tinker/evidence/task-1"))):
            with self.subTest(link_at=str(suffix)):
                root = self.base / f"evidence-scope-{i}"
                at = root / suffix
                target = self.base / f"evidence-target-{i}"
                full = root / ".tinker" / "evidence" / "task-1" / "bin" / "app.dll"
                original = target / full.relative_to(at)
                put(original, 12 * 2**20)
                at.parent.mkdir(parents=True, exist_ok=True)
                link(at, target)
                result = cleanup.sweep(root, self.temp, 3, 7, False, docker=False)
                self.assertEqual(result["reported"], [], result)
                self.assertTrue(original.is_file())

    def test_linked_temp_root_is_not_walked_or_used_for_lock(self):
        original = self.outside / "tinker-task-old.log"
        put(original)
        age(original, 5)
        link(self.temp, self.outside)
        for dry in (True, False):
            result = cleanup.sweep(self.root, self.temp, 3, 7, dry, docker=False)
            self.assertEqual(result["removed"], [], result)
        with cleanup.Lock(self.temp) as lock:
            self.assertFalse(lock.held)
            self.assertFalse((self.outside / "tinker-cleanup.lock").exists())
        with contextlib.redirect_stderr(io.StringIO()):
            code, out = self.run_main("--dry-run")
        self.assertNotEqual(code, 0, out)
        self.assertTrue(original.is_file())

    def test_linked_claude_ancestors_are_not_walked_in_preview_or_cleanup(self):
        for i, suffix in enumerate((Path("claude"), Path("claude/proj"), Path("claude/proj/session"))):
            with self.subTest(link_at=str(suffix)):
                temp = self.base / f"claude-temp-{i}"
                at = temp / suffix
                target = self.base / f"claude-target-{i}"
                full = temp / "claude" / "proj" / "session"
                original = target / full.relative_to(at) / "scratch.md"
                put(original)
                age(original.parent, 10)
                at.parent.mkdir(parents=True, exist_ok=True)
                link(at, target)
                for dry in (True, False):
                    result = cleanup.sweep(self.root, temp, 3, 7, dry, docker=False)
                    self.assertEqual(result["removed"], [], result)
                    self.assertTrue(original.is_file())

    def test_graph_scope_changed_after_activity_is_not_removed(self):
        self.temp.mkdir(parents=True)
        graph = self.root / ".tinker" / "graphs"
        current = graph / "project" / ".gfy-replace-bak-1.tmp"
        original = self.outside / "project" / current.name
        put(current)
        put(original)
        age(current, 5)
        age(original, 5)
        parked = graph.with_name("parked")
        measure = cleanup.activity

        def changed(path, cutoff, base=None):
            result = measure(path, cutoff, base=base)
            graph.rename(parked)
            link(graph, self.outside)
            return result

        with mock.patch.object(cleanup, "activity", side_effect=changed), \
             mock.patch.object(cleanup, "remove", wraps=cleanup.remove) as remove:
            result = cleanup.sweep(self.root, self.temp, 3, 7, False, docker=False)
        self.assertEqual(result["removed"], [], result)
        remove.assert_not_called()
        self.assertTrue(original.exists())
        self.assertTrue((parked / "project" / current.name).exists())

    def test_idle_file_changed_after_activity_is_kept(self):
        current = self.temp / "tinker-task-recent.log"
        put(current)
        age(current, 5)
        measure = cleanup.activity

        def changed(path, cutoff, base=None):
            result = measure(path, cutoff, base=base)
            put(path, 8)
            os.utime(path, None)
            return result

        with mock.patch.object(cleanup, "activity", side_effect=changed):
            result = cleanup.sweep(self.root, self.temp, 3, 7, False, docker=False)
        self.assertEqual(result["removed"], [], result)
        self.assertEqual(current.stat().st_size, 8)

    @unittest.skipIf(os.name == "nt", "file symlink creation may require privileges on Windows")
    def test_linked_graph_backup_file_is_not_selected(self):
        self.temp.mkdir(parents=True)
        original = self.outside / "keep.txt"
        put(original)
        age(original, 5)
        entry = self.root / ".tinker" / "graphs" / "project" / ".gfy-replace-bak-1.tmp"
        entry.parent.mkdir(parents=True)
        entry.symlink_to(original)
        # Age the link itself when the platform supports it; it must never be selected regardless.
        if os.utime in os.supports_follow_symlinks:
            when = time.time() - 5 * DAY
            os.utime(entry, (when, when), follow_symlinks=False)
        for dry in (True, False):
            result = cleanup.sweep(self.root, self.temp, 3, 7, dry, docker=False)
            self.assertEqual(result["removed"], [], result)
            self.assertTrue(entry.is_symlink())
            self.assertTrue(original.is_file())

    def test_incomplete_activity_scan_is_not_treated_as_idle(self):
        path = self.temp / "tinker_evaltest_incomplete"
        put(path / "old.txt")
        age(path, 5)

        def incomplete(_path, **kwargs):
            kwargs["onerror"](PermissionError("fixture: unreadable subtree"))
            return iter(())

        with mock.patch.object(cleanup.os, "walk", side_effect=incomplete):
            result = cleanup.sweep(self.root, self.temp, 3, 7, False, docker=False)
        self.assertEqual(result["removed"], [], result)
        self.assertTrue((path / "old.txt").is_file())
        self.assertEqual(len(result["errors"]), 1)

    def test_lock_exit_keeps_a_replacement_lock(self):
        self.temp.mkdir(parents=True)
        parked = self.temp / "parked.lock"
        with cleanup.Lock(self.temp) as lock:
            self.assertTrue(lock.held)
            lock.path.rename(parked)
            put(lock.path)
        self.assertTrue(lock.path.is_file())
        self.assertTrue(parked.is_file())

    def test_one_sweep_at_a_time(self):
        self.fixture()
        put(self.temp / "tinker-cleanup.lock")
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("Skipped: another sweep was running.", out)
        self.assertTrue((self.temp / "tinker_eval_old").exists())
        age(self.temp / "tinker-cleanup.lock", 1)  # an hour-old lock is from a sweep that died
        code, out = self.run_main()
        self.assertIn("Removed: 5,", out)
        self.assertFalse((self.temp / "tinker-cleanup.lock").exists())

    def test_refuses_limits_that_would_reach_live_sessions(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cleanup.main(["--claude-days", "1", "--temp", str(self.temp), "--root", str(self.root)])


if __name__ == "__main__":
    unittest.main()
