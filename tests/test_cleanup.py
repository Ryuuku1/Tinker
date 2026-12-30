import contextlib
import errno
import io
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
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
        self.assertIn("Would remove: 4,", out)
        self.assertIn("Graph rollback backup", out)
        self.assertIn("swap completion is unverified", out)
        self.assertFalse((self.temp / "tinker-cleanup.lock").exists())
        for path in self.gone + self.stay + [self.cache / ".gfy-replace-bak-1.tmp"]:
            self.assertTrue(os.path.lexists(path), path)

    def test_deletes_only_idle_tinker_leftovers_and_never_through_a_link(self):
        self.fixture()
        code, out = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertIn("Removed: 4,", out)
        for path in self.gone:
            self.assertFalse(os.path.lexists(path), path)
        for path in self.stay:
            self.assertTrue(path.exists(), path)
        self.assertTrue((self.outside / "keep.txt").exists())
        self.assertIn("Graph rollback backup", out)
        self.assertIn("swap completion is unverified", out)
        self.assertTrue((self.cache / ".gfy-replace-bak-1.tmp").exists())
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
                    self.assertEqual(result["reported"], [], result)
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

    def test_claude_scope_changed_after_activity_is_not_removed(self):
        self.temp.mkdir(parents=True)
        claude = self.temp / "claude"
        current = claude / "project" / "session" / "scratch.md"
        original = self.outside / "project" / "session" / current.name
        put(current)
        put(original)
        age(current.parent, 10)
        age(original.parent, 10)
        parked = claude.with_name("parked")
        measure = cleanup.activity

        def changed(path, cutoff, base=None):
            result = measure(path, cutoff, base=base)
            claude.rename(parked)
            link(claude, self.outside)
            return result

        with mock.patch.object(cleanup, "activity", side_effect=changed), \
             mock.patch.object(cleanup, "remove", wraps=cleanup.remove) as remove:
            result = cleanup.sweep(self.root, self.temp, 3, 7, False, docker=False)
        self.assertEqual(result["removed"], [], result)
        remove.assert_not_called()
        self.assertTrue(original.exists())
        self.assertTrue((parked / "project" / "session" / current.name).exists())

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
            self.assertEqual(result["reported"], [], result)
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
        self.assertIn("Would remove: 4,", out)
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
        self.assertIn("Removed: 4,", out)
        self.assertTrue(guard.is_dir())


    def test_refuses_limits_that_would_reach_live_sessions(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cleanup.main(["--claude-days", "1", "--temp", str(self.temp), "--root", str(self.root)])


class MockedCleanupTests(unittest.TestCase):
    # All paths and mutations in these regressions are synthetic. No deletion touches the filesystem.
    @staticmethod
    def info(ino=1, mode=stat.S_IFREG | stat.S_IREAD, nlink=1, mtime=1, size=4):
        return SimpleNamespace(st_dev=1, st_ino=ino, st_mode=mode, st_nlink=nlink, st_size=size,
                               st_mtime=mtime, st_mtime_ns=mtime * 10**9, st_ctime_ns=mtime * 10**9)

    def test_graph_rollback_backups_are_report_only_in_preview_and_apply(self):
        root, temp = Path("synthetic-root"), Path("synthetic-temp")
        graphs = root / ".tinker" / "graphs"
        folder = graphs / "scope" / "project" / "cache"
        recent = ".gfy-replace-bak-recent.tmp"
        old = ".gfy-replace-bak-old.tmp"
        now = 10 * DAY
        directory = self.info(mode=stat.S_IFDIR | stat.S_IREAD, mtime=now - 1)
        entries = {graphs: directory, folder: directory,
                   # A newly renamed backup can have a content modification time days earlier.
                   folder / recent: self.info(ino=2, mtime=now - 3 * DAY),
                   folder / old: self.info(ino=3, mtime=now - 5 * DAY)}
        entries[folder / recent].st_ctime_ns = (now - 1) * 10**9
        with mock.patch.object(cleanup, "managed_stat", side_effect=lambda base, path, kind=None:
                              entries.get(Path(path))), \
             mock.patch.object(cleanup.os, "walk", return_value=[(str(folder), [], [recent, old])]), \
             mock.patch.object(cleanup, "remove", return_value=True) as remove:
            for dry in (True, False):
                with self.subTest(dry=dry):
                    result = cleanup.sweep(root, temp, 3, 7, dry, docker=False, now=now)
                    self.assertEqual(result["removed"], [])
                    self.assertEqual(result["freed"], 0)
                    self.assertEqual(len(result["reported"]), 2)
                    output = "\n".join(cleanup.render(result, dry, 3, 7))
                    self.assertIn("graph rollback backups report-only", output)
                    for name in (recent, old):
                        self.assertIn(name, output)
                    self.assertIn("swap completion is unverified", output)
                    self.assertIn("Would remove: nothing" if dry else "Removed: nothing", output)
            remove.assert_not_called()

    def test_chmod_retry_validates_link_count_identity_and_drift(self):
        parent = Path("synthetic-temp")
        path = parent / "tinker-task-old.log"
        folder = self.info(mode=stat.S_IFDIR | stat.S_IREAD)
        good = self.info(ino=2)
        drifted = self.info(ino=3)
        missing_count = self.info(ino=2)
        del missing_count.st_nlink
        cases = {
            "multiple": [self.info(ino=2, nlink=2)],
            "unknown zero": [self.info(ino=2, nlink=0)],
            "unknown missing": [missing_count],
            "unknown identity": [self.info(ino=0)],
            "drift after remove failure": [good, drifted],
            "drift before chmod": [good, good, drifted],
            "became shared before chmod": [good, good, self.info(ino=2, nlink=2)],
            "became linked before chmod": [good, good, self.info(ino=2, mode=stat.S_IFLNK)],
        }
        for scenario, snapshots in cases.items():
            with self.subTest(case=scenario):
                reads = iter(snapshots)
                last = snapshots[-1]

                def current(base, target, kind=None):
                    return folder if target == parent else next(reads, last)

                with mock.patch.object(cleanup, "managed_stat", side_effect=current), \
                     mock.patch.object(cleanup.os.path, "isdir", return_value=False), \
                     mock.patch.object(cleanup.os.path, "lexists", return_value=True), \
                     mock.patch.object(cleanup.os, "remove", side_effect=[PermissionError(), None]) as remove, \
                     mock.patch.object(cleanup.os, "chmod") as chmod:
                    self.assertFalse(cleanup.remove(path, base=parent))
                    remove.assert_called_once_with(path)
                    chmod.assert_not_called()

    def test_chmod_retry_and_ordinary_unlink_controls(self):
        parent = Path("synthetic-temp")
        path = parent / "tinker-task-old.log"
        folder = self.info(mode=stat.S_IFDIR | stat.S_IREAD)
        for scenario, nlink, failures in (("single link retry", 1, [PermissionError(), None]),
                                           ("ordinary hardlink unlink", 2, [None])):
            with self.subTest(case=scenario):
                entry = self.info(ino=2, nlink=nlink)
                with mock.patch.object(cleanup, "managed_stat", side_effect=lambda base, target, kind=None:
                                       folder if target == parent else entry), \
                     mock.patch.object(cleanup.os.path, "isdir", return_value=False), \
                     mock.patch.object(cleanup.os.path, "lexists", return_value=False), \
                     mock.patch.object(cleanup.os, "remove", side_effect=failures) as remove, \
                     mock.patch.object(cleanup.os, "chmod") as chmod:
                    self.assertTrue(cleanup.remove(path, base=parent))
                    self.assertEqual(remove.call_count, len(failures))
                    self.assertEqual(chmod.call_count, int(nlink == 1))

    def test_chmod_recheck_does_not_retry_a_replaced_file(self):
        parent = Path("synthetic-temp")
        path = parent / "tinker-task-old.log"
        folder = self.info(mode=stat.S_IFDIR | stat.S_IREAD)
        before, after = self.info(ino=2), self.info(ino=3)
        reads = iter([before, before, before, after])
        with mock.patch.object(cleanup, "managed_stat", side_effect=lambda base, target, kind=None:
                               folder if target == parent else next(reads, after)), \
             mock.patch.object(cleanup.os.path, "isdir", return_value=False), \
             mock.patch.object(cleanup.os.path, "lexists", return_value=True), \
             mock.patch.object(cleanup.os, "remove", side_effect=[PermissionError(), None]) as remove, \
             mock.patch.object(cleanup.os, "chmod") as chmod:
            self.assertFalse(cleanup.remove(path, base=parent))
            chmod.assert_called_once()
            remove.assert_called_once_with(path)

    def test_rmtree_chmod_retry_has_same_single_link_guard(self):
        parent = Path("synthetic-temp")
        path = parent / "tinker_eval_old"
        child = path / "readonly"
        folder = self.info(mode=stat.S_IFDIR | stat.S_IREAD)
        for nlink in (1, 2, 0):
            with self.subTest(nlink=nlink):
                entry = self.info(ino=2, nlink=nlink)
                retry_unlink = mock.Mock()

                def rmtree(target, **kw):
                    callback = kw.get("onexc") or kw["onerror"]
                    callback(retry_unlink, child, PermissionError())

                with mock.patch.object(cleanup, "managed_stat", side_effect=lambda base, target, kind=None:
                                       entry if target == child else folder), \
                     mock.patch.object(cleanup.os.path, "isdir", return_value=True), \
                     mock.patch.object(cleanup, "is_link", return_value=False), \
                     mock.patch.object(cleanup.os.path, "lexists", return_value=nlink != 1), \
                     mock.patch.object(cleanup.shutil, "rmtree", side_effect=rmtree), \
                     mock.patch.object(cleanup.os, "chmod") as chmod:
                    self.assertEqual(cleanup.remove(path, base=parent), nlink == 1)
                    self.assertEqual(retry_unlink.call_count, int(nlink == 1))
                    self.assertEqual(chmod.call_count, int(nlink == 1))


    def test_checkout_containment_keeps_only_overlapping_or_unverifiable_candidates(self):
        base = Path("C:/tinker-synthetic") if os.name == "nt" else Path("/tinker-synthetic")
        temp = base / "temp"
        candidate = temp / "tinker_eval_parked"
        checkout = base / "checkout"
        script = checkout / "scripts" / "cleanup.py"
        physical_candidate = base / "physical-temp" / candidate.name
        root_link = base / "root-link"
        candidate_link = physical_candidate / "root-link"
        physical_root = base / "other-alias" / "tinker"
        relative_root = Path("synthetic-relative")
        missing = base / "missing" / "checkout"
        old = 1
        now = 10 * DAY
        expected = self.info(ino=2, mode=stat.S_IFDIR | stat.S_IREAD, mtime=old)
        cases = (
            ("selected equal", candidate, script, {}, (), (), None, False, True),
            ("selected descendant", candidate / "tinker", script, {}, (), (), None, False, True),
            ("executing descendant", checkout, candidate / "tinker/scripts/cleanup.py", {}, (), (), None, False, True),
            ("disjoint", checkout, script, {}, (), (), None, False, False),
            ("checkout contains temp", base, script, {}, (), (), None, False, False),
            ("relative resolved root", relative_root, script, {relative_root: candidate / "tinker"},
             (), (), None, False, True),
            ("selected root symlink", root_link, script, {root_link: candidate / "tinker"},
             (), (), None, False, True),
            ("selected lexical root link", candidate / "root-link", script, {candidate / "root-link": checkout},
             (), (), None, False, True),
            ("aliased candidate contains root link", candidate_link, script,
             {candidate: physical_candidate, candidate_link: checkout}, (), (), None, False, True),
            ("executing script symlink", checkout, script, {script: candidate / "tinker/scripts/cleanup.py"},
             (), (), None, False, True),
            ("ancestor identity alias", physical_root, script, {}, (), (), physical_root.parent, False, True),
            ("missing disjoint checkout", missing, script, {}, (), (missing, missing.parent), None, False, False),
            ("missing contained checkout", candidate / "missing", script, {}, (), (candidate / "missing",),
             None, False, True),
            ("unresolvable checkout", checkout, script, {}, (checkout,), (), None, False, True),
            ("symlink loop", root_link, script, {}, (root_link,), (), None, False, True),
            ("unresolvable candidate", checkout, script, {}, (candidate,), (), None, False, True),
            ("unresolvable executing script", checkout, script, {}, (script,), (), None, False, True),
            ("candidate identity drift", checkout, script, {}, (), (), None, True, True),
            ("unknown ancestor identity", checkout, script, {}, (), (), None, False, True),
        )
        for label, root, executing, aliases, errors, absent, identity_alias, drift, keep in cases:
            with self.subTest(case=label):
                selected = aliases.get(root, root)
                executable = aliases.get(executing, executing)
                physical = aliases.get(candidate, candidate)
                directories = set()
                for path in (selected, executable.parent.parent, physical, temp):
                    directories.update((path, *path.parents))
                identities = {p: self.info(ino=i + 10, mode=stat.S_IFDIR | stat.S_IREAD)
                              for i, p in enumerate(sorted(directories))}
                identities[physical] = self.info(ino=3 if drift else 2, mode=expected.st_mode)
                if identity_alias is not None:
                    identities[identity_alias] = expected
                if label == "unknown ancestor identity":
                    identities[checkout] = self.info(ino=0, mode=stat.S_IFDIR | stat.S_IREAD)

                def resolve(path, strict=False):
                    if path in errors:
                        if label == "symlink loop":
                            raise RuntimeError("fixture symlink loop")
                        raise PermissionError("fixture cannot resolve")
                    if path in absent and strict:
                        raise FileNotFoundError(str(path))
                    return aliases.get(path, path)

                def stat_path(path):
                    path = Path(path)
                    if path in absent or path not in identities:
                        raise FileNotFoundError(str(path))
                    return identities[path]

                def managed(boundary, path, kind=None):
                    return identities[temp] if path == temp else expected if path == candidate else None

                with mock.patch.object(cleanup, "__file__", str(executing)), \
                     mock.patch.object(Path, "resolve", resolve), \
                     mock.patch.object(Path, "iterdir", return_value=[candidate]), \
                     mock.patch.object(cleanup, "managed_stat", side_effect=managed), \
                     mock.patch.object(cleanup, "activity", return_value=(old, expected.st_size)), \
                     mock.patch.object(cleanup.os, "stat", side_effect=stat_path), \
                     mock.patch.object(cleanup.os, "lstat", side_effect=stat_path), \
                     mock.patch.object(cleanup, "remove", return_value=True) as remove:
                    preview = cleanup.sweep(root, temp, 3, 7, True, docker=False, now=now)
                    remove.assert_not_called()
                    applied = cleanup.sweep(root, temp, 3, 7, False, docker=False, now=now)
                    self.assertEqual(preview, applied)
                    if keep:
                        self.assertEqual(applied["removed"], [])
                        self.assertEqual(applied["freed"], 0)
                        self.assertEqual(len(applied["in_use"]), 1)
                        self.assertIn("checkout", applied["in_use"][0])
                        remove.assert_not_called()
                    else:
                        self.assertEqual(len(applied["removed"]), 1)
                        self.assertEqual(applied["freed"], expected.st_size)
                        self.assertEqual(applied["in_use"], [])
                        remove.assert_called_once_with(candidate, base=temp)

    def test_default_cli_keeps_its_own_stale_evaluation_checkout(self):
        temp = (Path("C:/tinker-synthetic") if os.name == "nt" else Path("/tinker-synthetic")) / "temp"
        candidate = temp / "tinker_eval_parked"
        root = candidate / "tinker"
        script = root / "scripts" / "cleanup.py"
        now = 10 * DAY
        expected = self.info(ino=2, mode=stat.S_IFDIR | stat.S_IREAD, mtime=1)
        lock = mock.MagicMock()
        lock.__enter__.return_value = SimpleNamespace(held=True, advisory=False, error=None)

        def managed(boundary, path, kind=None):
            path = Path(path)
            return expected if path in {temp, candidate} else None

        with mock.patch.object(cleanup, "__file__", str(script)), \
             mock.patch.object(Path, "resolve", lambda path, strict=False: path), \
             mock.patch.object(Path, "iterdir", return_value=[candidate]), \
             mock.patch.object(cleanup.tempfile, "gettempdir", return_value=str(temp)), \
             mock.patch.object(cleanup.time, "time", return_value=now), \
             mock.patch.object(cleanup, "Lock", return_value=lock), \
             mock.patch.object(cleanup, "managed_stat", side_effect=managed), \
             mock.patch.object(cleanup, "activity", return_value=(1, expected.st_size)), \
             mock.patch.object(cleanup.os, "stat", side_effect=FileNotFoundError("synthetic paths only")), \
             mock.patch.object(cleanup.os, "lstat", side_effect=FileNotFoundError("synthetic paths only")), \
             mock.patch.object(cleanup, "remove", return_value=True) as remove:
            for args in (["--dry-run", "--no-docker"], ["--no-docker"]):
                with self.subTest(args=args):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        code = cleanup.main(args)
                    self.assertEqual(code, 0)
                    self.assertIn(str(root), output.getvalue())
                    self.assertIn("contains the selected or executing Tinker checkout", output.getvalue())
                    self.assertIn("remove: nothing" if "--dry-run" in args else "Removed: nothing",
                                  output.getvalue())
            remove.assert_not_called()

    def test_windows_path_containment_is_case_aware_and_directional(self):
        candidate = PureWindowsPath("C:/Temp/TINKER_EVAL_PARKED")
        root = PureWindowsPath("c:/temp/tinker_eval_parked/tinker")
        self.assertTrue(cleanup.contains_checkout((candidate,), (root,)))
        self.assertTrue(cleanup.contains_checkout((candidate,), (PureWindowsPath(str(candidate).lower()),)))
        self.assertFalse(cleanup.contains_checkout((root,), (candidate,)))
        self.assertFalse(cleanup.contains_checkout((candidate,), (PureWindowsPath("D:/Temp/TINKER_EVAL_PARKED"),)))


if __name__ == "__main__":
    unittest.main()
