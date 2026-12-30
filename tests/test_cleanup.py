import contextlib
import errno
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
        self.assertFalse((self.temp / "tinker-cleanup.lock").exists())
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

    @unittest.skipIf(os.name == "nt", "an open Windows lease may prevent renaming the guard")
    def test_lock_exit_keeps_a_replacement_lock(self):
        self.temp.mkdir(parents=True)
        parked = self.temp / "parked.lock"
        with cleanup.Lock(self.temp) as lock:
            self.assertTrue(lock.held)
            lock.path.rename(parked)
            put(lock.path)
        self.assertTrue(lock.path.is_file())
        self.assertTrue(parked.is_dir())

    def test_legacy_create_and_stale_unlink_cannot_replace_directory_guard(self):
        self.temp.mkdir(parents=True)
        guard = self.temp / "tinker-cleanup.lock"

        def old_operations_cannot_reclaim():
            os.utime(guard, (time.time() - 7200,) * 2)
            with self.assertRaises(OSError):
                os.close(os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            with self.assertRaises(OSError):
                guard.unlink()
            self.assertEqual((guard.stat().st_dev, guard.stat().st_ino), identity)

        with cleanup.Lock(self.temp) as lock:
            self.assertTrue(lock.held)
            identity = (guard.stat().st_dev, guard.stat().st_ino)
            old_operations_cannot_reclaim()
        old_operations_cannot_reclaim()

    def test_existing_legacy_regular_marker_is_never_reclaimed(self):
        self.fixture()
        marker = self.temp / "tinker-cleanup.lock"
        marker.write_bytes(b"legacy marker")
        for days in (0, 1):
            if days:
                age(marker, days)
            identity = (marker.stat().st_ino, marker.stat().st_mtime_ns)
            for args in ((), ("--dry-run",)):
                with self.subTest(days=days, args=args), contextlib.redirect_stderr(io.StringIO()) as err:
                    code, out = self.run_main(*args)
                    self.assertEqual(code, 1, out)
                    self.assertIn("legacy cleanup marker", err.getvalue())
                    self.assertIn("older sweeps", err.getvalue())
                    self.assertEqual(marker.read_bytes(), b"legacy marker")
                    self.assertEqual((marker.stat().st_ino, marker.stat().st_mtime_ns), identity)
                    self.assertTrue((self.temp / "tinker_eval_old").exists())

    def test_guard_does_not_follow_links_or_junctions(self):
        self.fixture()
        marker = self.temp / "tinker-cleanup.lock"
        link(marker, self.outside)
        before = sorted(p.name for p in self.outside.iterdir())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code, out = self.run_main()
        self.assertEqual(code, 1, out)
        self.assertIn("not a real", err.getvalue())
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), before)
        self.assertTrue((self.temp / "tinker_eval_old").exists())

    def test_unsupported_lock_is_an_error_not_contention(self):
        if os.name == "nt":
            import msvcrt as native
            function = "locking"
        else:
            import fcntl as native
            function = "flock"
        self.fixture()
        with mock.patch.object(native, function, side_effect=OSError(errno.ENOTSUP, "fixture unavailable")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code, out = self.run_main()
        self.assertEqual(code, 1, out)
        self.assertIn("lock unavailable", err.getvalue())
        self.assertNotIn("another sweep", out)
        self.assertTrue((self.temp / "tinker_eval_old").exists())

    @unittest.skipIf(os.name == "nt", "Windows guard/lease has a different native handle")
    def test_guard_replacement_during_lock_is_refused(self):
        import fcntl
        self.fixture()
        guard = self.temp / "tinker-cleanup.lock"
        parked = self.temp / "fixture-parked"
        flock = fcntl.flock

        def replace(fd, flags):
            result = flock(fd, flags)
            guard.rename(parked)
            guard.mkdir()
            return result

        with mock.patch.object(fcntl, "flock", side_effect=replace), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code, out = self.run_main()
        self.assertEqual(code, 1, out)
        self.assertIn("changed", err.getvalue())
        self.assertTrue(guard.is_dir() and parked.is_dir())
        self.assertTrue((self.temp / "tinker_eval_old").exists())

    @unittest.skipUnless(os.name == "nt", "only Windows uses a child lease")
    def test_windows_missing_child_preview_never_initializes_lease(self):
        self.fixture()
        guard = self.temp / "tinker-cleanup.lock"
        guard.mkdir()
        code, out = self.run_main("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("Would remove: 5,", out)
        self.assertEqual(list(guard.iterdir()), [])
        self.assertTrue((self.temp / "tinker_eval_old").exists())

    @unittest.skipUnless(os.name == "nt", "only Windows uses a child lease")
    def test_windows_regular_child_never_truncated_and_hardlink_refused(self):
        self.fixture()
        guard = self.temp / "tinker-cleanup.lock"
        guard.mkdir()
        lease = guard / "lease-v2"
        lease.write_bytes(b"preserve lease")
        code, out = self.run_main("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(lease.read_bytes(), b"preserve lease")
        alias = self.outside / "lease-alias"
        try:
            os.link(lease, alias)
        except OSError as exc:
            self.skipTest(f"hard links unavailable: {exc}")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code, out = self.run_main()
        self.assertEqual(code, 1, out)
        self.assertIn("single-link regular", err.getvalue())
        self.assertEqual(alias.read_bytes(), b"preserve lease")
        self.assertTrue((self.temp / "tinker_eval_old").exists())

    def start_cleanup_holder(self, ready):
        child = (
            "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from cleanup import Lock\n"
            "with Lock(sys.argv[2]) as lock:\n"
            "    Path(sys.argv[3]).write_text(str(lock.held),encoding='utf-8')\n"
            "    sys.stdin.read(1)\n"
        )
        proc = subprocess.Popen([sys.executable, "-B", "-c", child, str(ROOT / "scripts"), str(self.temp),
                                 str(ready)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        def reap():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)
        self.addCleanup(reap)
        deadline = time.monotonic() + 10
        while not ready.exists() or not ready.stat().st_size:
            if proc.poll() is not None:
                self.fail(f"cleanup holder exited before readiness: {proc.communicate(timeout=1)}")
            if time.monotonic() >= deadline:
                self.fail("cleanup holder did not signal readiness")
            time.sleep(0.01)
        self.assertEqual(ready.read_text(encoding="utf-8"), "True")
        return proc

    def test_native_lock_contention_and_crash_recovery_keep_same_guard(self):
        self.fixture()
        guard = self.temp / "tinker-cleanup.lock"
        for use_kill in (False, True):
            with self.subTest(kill=use_kill):
                proc = self.start_cleanup_holder(self.base / f"holder-ready-{use_kill}")
                self.assertTrue(guard.is_dir())
                g = guard.stat()
                os.utime(guard, (time.time() - 7200,) * 2)
                for args in ((), ("--dry-run",)):
                    started = time.monotonic()
                    code, out = self.run_main(*args)
                    self.assertEqual(code, 0, out)
                    self.assertIn("Skipped: another sweep was running.", out)
                    self.assertLess(time.monotonic() - started, 5)
                    self.assertTrue((self.temp / "tinker_eval_old").exists())
                if use_kill:
                    proc.kill()
                    proc.wait(timeout=10)
                else:
                    proc.communicate(input="x", timeout=10)
                    self.assertEqual(proc.returncode, 0)
                # Windows can finish closing a terminated process's handle
                # asynchronously. Only the test waits, and only on native contention.
                deadline = time.monotonic() + 10
                while True:
                    with cleanup.Lock(self.temp) as lock:
                        self.assertIsNone(lock.error)
                        if lock.held:
                            self.assertFalse(os.get_inheritable(lock.fd))
                            st = guard.stat()
                            self.assertEqual((st.st_dev, st.st_ino), (g.st_dev, g.st_ino))
                            expected_children = ["lease-v2"] if os.name == "nt" else []
                            self.assertEqual(sorted(p.name for p in guard.iterdir()), expected_children)
                            break
                    if time.monotonic() >= deadline:
                        self.fail("the native cleanup lease remained held after exit")
                    time.sleep(0.02)
        code, out = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertIn("Removed: 5,", out)
        self.assertTrue(guard.is_dir())


    def test_refuses_limits_that_would_reach_live_sessions(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cleanup.main(["--claude-days", "1", "--temp", str(self.temp), "--root", str(self.root)])


if __name__ == "__main__":
    unittest.main()
