import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import tinker


# Instrument only the disposable subprocess, keeping the real CLI and OS lock.
# Seeing either a real kernel contention or B's post-read marker removes the
# scheduling guess from the race reproducer.
WATCH_CHILD = r"""
import errno
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, sys.argv[1])
import tinker

mode, folder = sys.argv[2], Path(sys.argv[3])
read_state = tinker.runtime.read_state

def observed_read_state(file):
    result = read_state(file)
    if Path(file).name == "routines.json":
        (folder / (mode + "-read")).touch()
        if mode == "paused":
            deadline = time.monotonic() + 15
            while not (folder / "release").exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError("test controller did not release paused read")
                time.sleep(0.01)
    return result

tinker.runtime.read_state = observed_read_state
if mode == "contender":
    # Observe a failed nonblocking kernel call without faking its result.
    if os.name == "nt":
        import msvcrt
        module, name = msvcrt, "locking"
    else:
        import fcntl
        module, name = fcntl, "flock"
    native = getattr(module, name)

    def observed_lock(*args):
        try:
            return native(*args)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)):
                (folder / "contended").touch()
            raise

    setattr(module, name, observed_lock)
sys.exit(tinker.main(sys.argv[4:]))
"""


LOCK_HOLDER = r"""
# A separate process uses the native primitives directly. Intentionally killed
# without unlocking, to exercise recovery independently of the CLI helper.
import os
from pathlib import Path
import sys
import time

fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
if os.name == "nt":
    import msvcrt
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
Path(sys.argv[2]).touch()
while True:
    time.sleep(0.1)
"""


class TerminalTests(unittest.TestCase):
    def test_watch_is_local_and_removable(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "home", return_value=Path(tmp)), \
                mock.patch.object(tinker.runtime, "_instance", ""):
            args = ["watch", "review", "--instance", "personal"]
            self.assertEqual(tinker.main([*args, "--app", "codex", "--hours", "48"]), 0)
            self.assertIn("review: no recorded run", tinker.runtime.status_text())
            self.assertEqual(tinker.main([*args, "--remove"]), 0)
            self.assertNotIn("review: no recorded run", tinker.runtime.status_text())


    @staticmethod
    def _watch_env(home):
        return dict(os.environ, HOME=str(home), USERPROFILE=str(home))

    @staticmethod
    def _watch_args(name, *extra, instance="personal"):
        return ["watch", name, "--instance", instance, *extra]

    def _run_watch(self, home, name, *extra, instance="personal"):
        args = self._watch_args(name, *extra, instance=instance)
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "tinker.py"), *args],
                              env=self._watch_env(home), cwd=home, capture_output=True, text=True, timeout=15)

    def _start_watch(self, home, mode, name, *extra):
        args = self._watch_args(name, *extra)
        proc = subprocess.Popen([sys.executable, "-B", "-c", WATCH_CHILD, str(ROOT / "scripts"),
                                 mode, str(home), *args], env=self._watch_env(home), cwd=home,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return proc

    @staticmethod
    def _reap(proc):
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def _wait_marker(self, folder, proc, *markers):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            for marker in markers:
                if (folder / marker).exists():
                    return marker
            if proc.poll() is not None:
                out, err = proc.communicate()
                self.fail(f"child exited before {markers}: {proc.returncode}, {out}, {err}")
            time.sleep(0.01)
        self.fail(f"child never signaled {markers}")

    def _assert_success(self, result):
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))

    def test_watch_concurrent_updates_do_not_lose_successful_changes(self):
        for remove in (False, True):
            with self.subTest(remove=remove), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                add = ("--app", "codex", "--hours", "48")
                self._assert_success(self._run_watch(home, "existing", *add))
                state = home / ".tinker-personal" / "routines.json"
                paused = contender = None
                try:
                    paused = self._start_watch(home, "paused", "first", *add)
                    self._wait_marker(home, paused, "paused-read")
                    extras = ("--remove",) if remove else add
                    contender = self._start_watch(home, "contender",
                                                  "existing" if remove else "second", *extras)
                    observed = self._wait_marker(home, contender, "contended", "contender-read")
                    if observed == "contender-read":
                        # Unlocked implementations reach B's read while A's stale
                        # snapshot is held; B writes first, conclusively reproducing
                        # the original lost update.
                        out, err = contender.communicate(timeout=10)
                        self.assertEqual(contender.returncode, 0, (out, err))
                    (home / "release").touch()
                    for proc in (paused, contender):
                        out, err = proc.communicate(timeout=10)
                        self.assertEqual(proc.returncode, 0, (out, err))
                    expected = {"first"} if remove else {"existing", "first", "second"}
                    self.assertEqual(set(json.loads(state.read_text())), expected)
                    self.assertTrue(state.with_name("routines.json.lock").is_file())
                finally:
                    (home / "release").touch()
                    self._reap(paused)
                    self._reap(contender)

    def test_watch_busy_then_recovers_after_lock_holder_is_killed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            add = ("--app", "codex", "--hours", "48")
            self._assert_success(self._run_watch(home, "existing", *add))
            state = home / ".tinker-personal" / "routines.json"
            sidecar = state.with_name("routines.json.lock")
            original = state.read_bytes()
            holder = subprocess.Popen([sys.executable, "-B", "-c", LOCK_HOLDER,
                                       str(sidecar), str(home / "held")],
                                      cwd=home, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self._wait_marker(home, holder, "held")
                identity = (sidecar.stat().st_dev, sidecar.stat().st_ino)
                # Independent installation must not be blocked by this lock.
                self._assert_success(self._run_watch(home, "other", *add, instance="other"))
                start = time.monotonic()
                result = self._run_watch(home, "blocked", *add)
                self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))
                self.assertIn("busy", result.stderr)
                self.assertLess(time.monotonic() - start, 14)
                self.assertEqual(state.read_bytes(), original)
            finally:
                self._reap(holder)
            # Windows may release byte locks after a terminated process is reaped,
            # hence the ordinary bounded retry in watch_lock also covers recovery.
            self._assert_success(self._run_watch(home, "recovered", *add))
            self.assertEqual(set(json.loads(state.read_text())), {"existing", "recovered"})
            info = sidecar.stat()
            self.assertEqual((info.st_dev, info.st_ino), identity)

    def test_watch_error_releases_lock_without_overwriting_corrupt_state(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "home", return_value=Path(tmp)), \
                mock.patch.object(tinker.runtime, "_instance", ""):
            home = Path(tmp)
            add = ("--app", "codex", "--hours", "48")
            args = ["watch", "existing", "--instance", "personal", *add]
            state = home / ".tinker-personal" / "routines.json"
            state.parent.mkdir()
            state.write_bytes(b"not valid JSON")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(tinker.main(args), 1)
            self.assertEqual(state.read_bytes(), b"not valid JSON")
            state.write_text("{}")
            with mock.patch.object(tinker.runtime, "write_json", side_effect=OSError("test failure")), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(tinker.main(args), 1)
            self.assertEqual(state.read_text(), "{}")
            self._assert_success(self._run_watch(home, "recovered", *add))
            self.assertEqual(set(json.loads(state.read_text())), {"recovered"})

    def test_watch_rejects_nonregular_lock_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = home / ".tinker-personal" / "routines.json"
            state.parent.mkdir()
            state.write_text("{}")
            state.with_name("routines.json.lock").mkdir()
            result = self._run_watch(home, "blocked", "--app", "codex", "--hours", "48")
            self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))
            self.assertEqual(state.read_text(), "{}")

    def test_teach_scopes_example_to_file(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tinker, "ROOT", Path(tmp)):
            path = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            for name in ("first", "second"):
                (path / name).write_text(name + "\n")
            subprocess.run(["git", "-C", tmp, "add", "."], check=True)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(tinker.main(["teach", str(path / "second")]), 0)
                self.assertIn("+second", out.getvalue())
                self.assertNotIn("+first", out.getvalue())

    def test_teach_scopes_example_to_deleted_file(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tinker, "ROOT", Path(tmp)):
            path = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            (path / "first").write_text("first\n")
            nested = path / "nested"
            nested.mkdir()
            target = nested / "second"
            target.write_text("second\n")
            subprocess.run(["git", "-C", tmp, "add", "."], check=True)
            subprocess.run(["git", "-C", tmp, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", "initial"], check=True)
            (path / "first").write_text("first change\n")
            target.unlink()
            nested.rmdir()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(tinker.main(["teach", str(target)]), 0)
                self.assertIn("-second", out.getvalue())
                self.assertNotIn("first change", out.getvalue())

    def test_dispatch_preserves_exit_and_arguments(self):
        for args, module, expected in [
                (["update", "check"], tinker.update, ["--check"]),
                (["update", "--dry-run"], tinker.update, ["--dry-run"]),
                (["usage", "14", "--json"], tinker.usage_report, ["--days", "14", "--json"]),
                (["reload", "--instance", "personal", "two words"], tinker.reload,
                 ["--instance", "personal", "two words"])]:
            with mock.patch.object(module, "main", return_value=7) as run:
                self.assertEqual(tinker.main(args), 7)
                run.assert_called_once_with(expected)

    def test_teach_only_saves_progress_by_request(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tinker, "ROOT", Path(tmp)):
            path = Path(tmp) / "repo"
            path.mkdir()
            subprocess.run(["git", "init", "-q", str(path)], check=True)
            (path / "example.py").write_text("print(1)\n")
            subprocess.run(["git", "-C", str(path), "add", "example.py"], check=True)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(tinker.main(["teach", str(path)]), 0)
                self.assertIn("+print(1)", out.getvalue())
                self.assertEqual(out.getvalue().count("?"), 3)
                self.assertFalse((Path(tmp) / ".tinker").exists())
                self.assertEqual(tinker.main(["teach", str(path), "--save"]), 0)
            saved = list((Path(tmp) / ".tinker").rglob("*.json"))
            self.assertEqual(len(saved), 1)
            self.assertNotIn("print(1)", saved[0].read_text())



class StatusAnimationTests(unittest.TestCase):
    class Terminal(io.StringIO):
        def __init__(self, tty=True, broken=False, fd=2):
            super().__init__()
            self.tty, self.broken, self.fd = tty, broken, fd

        def isatty(self):
            return self.tty

        def fileno(self):
            return self.fd

        def write(self, text):
            if self.broken:
                raise BrokenPipeError("display closed")
            return super().write(text)

    def invoke(self, animate=True, *, out_tty=True, err_tty=True, env=None, width=120,
               interrupt=False, broken=False, records=None, stdout_width=120, size_error=None):
        out, err = self.Terminal(out_tty, fd=1), self.Terminal(err_tty, broken)

        def terminal_size(fd):
            if fd == out.fileno():
                return os.terminal_size((stdout_width, 24))
            self.assertEqual(fd, err.fileno())
            if size_error is not None:
                raise size_error
            return os.terminal_size((width, 24))
        if records is None:
            records = [
                {"app": "claude", "state": "working", "updated": 1700000000, "cwd": "PRIVATE_CWD"},
                {"app": "codex", "state": "blocked", "updated": 1700000001, "session": "PRIVATE_SESSION"},
                {"app": "antigravity", "state": "waiting", "updated": 1700000002},
                {"app": "claude", "state": "ended", "updated": 1700000003},
                {"app": "codex", "updated": 1700000004},
            ]
        presence = (records, 0)
        report = "Tinker status exactly\nLatest outcomes and checkpoints"
        args = ["status", "--instance", ""] + (["--animate"] if animate else [])
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            stack.enter_context(mock.patch.dict(os.environ, env or {}, clear=True))
            stack.enter_context(mock.patch.object(tinker.runtime, "set_instance"))
            stack.enter_context(mock.patch.object(tinker.runtime, "foreign_home", return_value=False))
            stack.enter_context(mock.patch.object(tinker.runtime, "package_root", return_value=tinker.ROOT))
            stack.enter_context(mock.patch.object(tinker.update, "same_path", return_value=True))
            snapshot = stack.enter_context(mock.patch.object(tinker.runtime, "status_presence", return_value=presence))
            status = stack.enter_context(mock.patch.object(tinker.runtime, "status_text", return_value=report))
            sleep = stack.enter_context(mock.patch.object(tinker.time, "sleep", side_effect=KeyboardInterrupt if interrupt else None))
            stack.enter_context(mock.patch.object(tinker.os, "get_terminal_size", side_effect=terminal_size))
            code = tinker.main(args)
        return code, out.getvalue(), err.getvalue(), report, snapshot, status, sleep, presence

    def test_default_and_nonterminal_status_keep_exact_report_without_motion(self):
        for options in ({"animate": False}, {"out_tty": False}, {"err_tty": False},
                        {"env": {"TERM": "dumb"}}, {"env": {"CI": "1"}},
                        {"env": {"NO_COLOR": ""}}, {"env": {"TINKER_NO_ANIMATION": "1"}}):
            with self.subTest(options=options):
                code, out, err, report, snapshot, status, sleep, _ = self.invoke(**options)
                self.assertEqual((code, out, err), (0, report + "\n", ""))
                snapshot.assert_not_called()
                status.assert_called_once_with()
                sleep.assert_not_called()

    def test_human_animation_uses_one_snapshot_only_and_keeps_stdout(self):
        code, out, err, report, snapshot, status, sleep, presence = self.invoke()
        self.assertEqual((code, out), (0, report + "\n"))
        snapshot.assert_called_once_with()
        status.assert_called_once_with(presence=presence)
        label = "Last recorded (not live): work=1 wait=1 block=1 end=1 ?=1"
        self.assertEqual(err.count(label), len(tinker.STATUS_FRAMES))
        self.assertIn(tinker.time.strftime("%m-%d %H:%M", tinker.time.localtime(1700000004)), err)
        self.assertNotIn("PRIVATE_", err)
        self.assertNotIn("\x1b", err)
        self.assertNotIn("%", err)
        self.assertEqual(sleep.call_args_list, [mock.call(tinker.STATUS_FRAME_SECONDS)] * (len(tinker.STATUS_FRAMES) - 1))
        self.assertLessEqual(sleep.call_count * tinker.STATUS_FRAME_SECONDS, 1)
        self.assertEqual(len([s for s in err.split("\r") if label in s]), len(tinker.STATUS_FRAMES))
        self.assertTrue(err.endswith("\r" + " " * max(map(len, err.split("\r"))) + "\r"))

    def test_no_recent_records_or_narrow_or_broken_terminal_are_honest(self):
        code, out, err, report, _, _, _, _ = self.invoke(records=[])
        self.assertEqual((code, out), (0, report + "\n"))
        self.assertIn("Last recorded (not live): no recent chat records", err)
        self.assertNotIn("work=", err)
        for options in ({"width": 40}, {"broken": True}):
            with self.subTest(options=options):
                code, out, err, report, _, _, sleep, _ = self.invoke(**options)
                self.assertEqual((code, out, err), (0, report + "\n", ""))
                sleep.assert_not_called()

    def test_width_comes_from_stderr_not_stdout_or_environment(self):
        for options in ({"width": 40, "stdout_width": 140, "env": {"COLUMNS": "140"}},
                        {"width": 0}, {"size_error": OSError("no terminal size")},
                        {"size_error": ValueError("unavailable descriptor")}):
            with self.subTest(options=options):
                code, out, err, report, _, _, sleep, _ = self.invoke(**options)
                self.assertEqual((code, out, err), (0, report + "\n", ""))
                sleep.assert_not_called()
        code, out, err, report, _, _, sleep, _ = self.invoke(
            width=140, stdout_width=30, env={"COLUMNS": "30"})
        self.assertEqual((code, out), (0, report + "\n"))
        self.assertIn("Last recorded (not live)", err)
        self.assertEqual(sleep.call_count, len(tinker.STATUS_FRAMES) - 1)

    def test_interrupt_clears_the_line_and_does_not_claim_completion(self):
        code, out, err, _, _, _, sleep, _ = self.invoke(interrupt=True)
        self.assertEqual((code, out), (130, ""))
        self.assertIn("Last recorded (not live)", err)
        self.assertTrue(err.endswith("\r" + " " * max(map(len, err.split("\r"))) + "\r"))
        self.assertNotIn("\x1b", err)
        sleep.assert_called_once_with(tinker.STATUS_FRAME_SECONDS)

    def test_status_presence_validates_records_without_writing_state(self):
        runtime, now = tinker.runtime, 200000
        with mock.patch.object(runtime, "state_dir", return_value=Path("fixture-home")):
            table = {}

            def record(host, session, state, age):
                path = runtime.session_path(host, session)
                data = {"app": host, "session": session, "created": 1, "updated": now - age}
                if state is not None:
                    data["state"] = state
                table[path] = ("ok", data)
                return path, data

            record("claude", "recent-work", "working", 30)
            record("codex", "recent-wait", "waiting", 60)
            record("antigravity", "recent-end", "ended", 300)
            record("codex", "not-reported", None, 120)
            record("claude", "stale-work", "working", runtime.PRESENCE_TTL + 1)
            record("codex", "old-ended", "ended", 3601)
            record("claude", "future", "working", -1)
            record("codex", "malformed", "not-a-state", 10)
            path, data = record("antigravity", "misnamed", "blocked", 10)
            table.pop(path)
            table[path.with_name("wrong.json")] = ("ok", data)
            table[path.with_name("unreadable.json")] = ("unreadable", None)
            table[path.with_name("gone.json")] = ("missing", None)
            with mock.patch.object(Path, "is_dir", return_value=True), mock.patch.object(Path, "glob", return_value=list(table)), \
                    mock.patch.object(runtime, "read_state", side_effect=table.__getitem__), \
                    mock.patch.object(runtime.time, "time", return_value=now), mock.patch.object(runtime, "write_json") as write:
                sessions, malformed = runtime.status_presence()
            self.assertEqual({r["session"] for r in sessions}, {"recent-work", "recent-wait", "recent-end", "not-reported"})
            self.assertEqual(malformed, 4)
            write.assert_not_called()


class StatusOutputEncodingTests(unittest.TestCase):
    NOTICE = ("Note: This output encoding cannot represent the status report exactly; "
              "non-ASCII characters and literal backslashes are escaped below.\n")
    REPORT = r"Tinker root: C:\Projects\東京 🚙\u1234" + "\nInstalled: fixture"
    ESCAPED = (r"Tinker root: C:\\Projects\\\u6771\u4eac \U0001f699\\u1234"
               + "\nInstalled: fixture")

    def invoke(self, report, *, encoding, errors="strict", newline="\n",
               animate=False, animate_allowed=False):
        buffer = io.BytesIO()
        out = io.TextIOWrapper(buffer, encoding=encoding, errors=errors, newline=newline)
        err = io.StringIO()
        args = ["status", "--instance", ""] + (["--animate"] if animate else [])
        presence = ([], 0)
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(contextlib.redirect_stdout(out))
                stack.enter_context(contextlib.redirect_stderr(err))
                stack.enter_context(mock.patch.dict(os.environ, {}, clear=True))
                stack.enter_context(mock.patch.object(tinker.runtime, "set_instance"))
                stack.enter_context(mock.patch.object(tinker.runtime, "foreign_home", return_value=False))
                stack.enter_context(mock.patch.object(tinker.runtime, "package_root", return_value=tinker.ROOT))
                stack.enter_context(mock.patch.object(tinker.update, "same_path", return_value=True))
                status = stack.enter_context(mock.patch.object(tinker.runtime, "status_text", return_value=report))
                snapshot = stack.enter_context(mock.patch.object(tinker.runtime, "status_presence", return_value=presence))
                motion = stack.enter_context(mock.patch.object(tinker, "animate_status"))
                if animate_allowed:
                    stack.enter_context(mock.patch.object(tinker, "status_animation_allowed", return_value=True))
                code = tinker.main(args)
            if animate_allowed:
                snapshot.assert_called_once_with()
                status.assert_called_once_with(presence=presence)
                motion.assert_called_once_with(presence[0])
            else:
                snapshot.assert_not_called()
                status.assert_called_once_with()
                motion.assert_not_called()
            out.flush()
            return code, buffer.getvalue().decode(encoding), err.getvalue()
        finally:
            out.detach()

    def test_redirected_status_escapes_instead_of_failing_or_losing_paths(self):
        for animate in (False, True):
            for encoding in ("cp1252", "ascii"):
                for errors in ("strict", "replace", "ignore", "backslashreplace"):
                    with self.subTest(animate=animate, encoding=encoding, errors=errors):
                        self.assertEqual(self.invoke(self.REPORT, animate=animate,
                                                     encoding=encoding, errors=errors),
                                         (0, self.NOTICE + self.ESCAPED + "\n", ""))

    def test_strictly_encodable_but_non_roundtripping_paths_are_escaped(self):
        for encoding, folder, escaped in (
                ("shift_jis", "予算 ¥ 2026", r"\u4e88\u7b97 \xa5 2026"),
                ("shift_jis", "資料 ‾ note", r"\u8cc7\u6599 \u203e note"),
                ("euc_jp", "予算 ¥ 2026", r"\u4e88\u7b97 \xa5 2026"),
                ("cp932", "東京〜資料", r"\u6771\u4eac\u301c\u8cc7\u6599"),
                ("cp932", "比較 − 2026", r"\u6bd4\u8f03 \u2212 2026")):
            with self.subTest(encoding=encoding, folder=folder):
                report = "Tinker root: C:/Projects/" + folder
                self.assertNotEqual(report.encode(encoding).decode(encoding), report)
                self.assertEqual(self.invoke(report, encoding=encoding),
                                 (0, self.NOTICE + "Tinker root: C:/Projects/" + escaped + "\n", ""))

    def test_representable_reports_keep_their_exact_text_and_crlf_translation(self):
        for encoding, report in (
                ("utf-8", self.REPORT),
                ("cp1252", r"Tinker root: C:\Projetos\João"),
                ("cp932", "Tinker root: C:/Projects/東京～資料"),
                ("iso2022_jp", "Tinker root: C:/Projects/東京資料")):
            for newline in ("\n", "\r\n"):
                with self.subTest(encoding=encoding, newline=newline):
                    self.assertEqual(self.invoke(report, encoding=encoding, newline=newline),
                                     (0, (report + "\n").replace("\n", newline), ""))

        expected = (self.NOTICE + self.ESCAPED + "\n").replace("\n", "\r\n")
        self.assertEqual(self.invoke(self.REPORT, encoding="cp1252", newline="\r\n"),
                         (0, expected, ""))

    def test_animated_status_uses_same_escape_output_after_one_snapshot(self):
        self.assertEqual(self.invoke(self.REPORT, encoding="cp1252", animate=True, animate_allowed=True),
                         (0, self.NOTICE + self.ESCAPED + "\n", ""))


class StatusInstallerRecordTests(unittest.TestCase):
    def invoke(self, config, manifest, animate):
        """Actual CLI, status formatter and JSON readers with only synthetic bytes."""
        runtime = tinker.runtime
        home = Path("fixture-home")
        raw_config = json.dumps(dict(config, root=str(tinker.ROOT))).encode("utf-8")
        files = {home / "config.json": raw_config}
        if manifest is not None:
            files[home / "apps.json"] = manifest

        def read_bytes(path):
            if path not in files:
                raise FileNotFoundError(path)
            return files[path]

        def read_text(path, encoding="utf-8", **_):
            return read_bytes(path).decode(encoding)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            stack.enter_context(mock.patch.object(runtime, "_instance", ""))
            stack.enter_context(mock.patch.object(runtime, "state_dir", return_value=home))
            stack.enter_context(mock.patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes))
            stack.enter_context(mock.patch.object(Path, "read_text", autospec=True, side_effect=read_text))
            stack.enter_context(mock.patch.object(Path, "is_dir", return_value=False))
            stack.enter_context(mock.patch.object(runtime, "charter_digest", return_value="fixture-digest"))
            stack.enter_context(mock.patch.object(runtime, "update_lines", return_value=[]))
            stack.enter_context(mock.patch.object(runtime, "maintenance_lines", return_value=[]))
            stack.enter_context(mock.patch.object(runtime, "pending_requests", return_value=[]))
            stack.enter_context(mock.patch.object(tinker.update, "same_path", return_value=True))
            stack.enter_context(mock.patch.object(tinker, "status_animation_allowed", return_value=True))
            animation = stack.enter_context(mock.patch.object(tinker, "animate_status"))
            write = stack.enter_context(mock.patch.object(runtime, "write_json"))
            args = ["status", "--instance", ""] + (["--animate"] if animate else [])
            code = tinker.main(args)
            write.assert_not_called()
            if animate and code == 0:
                animation.assert_called_once_with([])
            else:
                animation.assert_not_called()
        return code, out.getvalue(), err.getvalue()

    def test_unavailable_manifest_does_not_claim_not_installed_or_break_status(self):
        config = {"version": "fixture-v1", "hosts": {"claude": {"charter_sha256": "fixture-digest"}}}
        for raw, reason in ((None, "missing"), (b"{", "unreadable"), (b"[]", "unreadable"),
                            (b'["fixture"]', "unreadable"), (b'"fixture"', "unreadable"),
                            (b"1", "unreadable"), (b"true", "unreadable"), (b"null", "unreadable")):
            with self.subTest(raw=raw):
                plain = self.invoke(config, raw, False)
                animated = self.invoke(config, raw, True)
                self.assertEqual(plain, animated)
                code, out, err = plain
                self.assertEqual((code, err), (0, ""))
                self.assertIn(f"- apps.json {reason}; app installation status unknown", out)
                self.assertNotIn(": not installed", out)
                self.assertNotIn("claude: current", out)
                self.assertIn("Chats (0):", out)
        # A foreign-format manifest remains a controlled refusal at the CLI boundary.
        for animate in (False, True):
            code, out, err = self.invoke(config, b'{"foreign":{}}', animate)
            self.assertEqual((code, out), (1, ""))
            self.assertIn("belongs to another checkout", err)

    def test_owned_manifest_distinguishes_absent_invalid_and_healthy_hosts(self):
        config = {"version": "fixture-v1", "hosts": {"claude": {"charter_sha256": "fixture-digest"},
                                                    "codex": {"charter_sha256": "older-digest"}}}
        records = {"claude": {"version": "fixture-v1", "registered": True, "registration": "enabled"},
                   "codex": {"version": "fixture-v1", "registered": True, "registration": "enabled"}}
        cases = (
            (config, {}, ("- claude: not installed", "- codex: not installed", "- antigravity: not installed")),
            (config, records, ("- claude: current; registration enabled", "- codex: stale:", "- antigravity: not installed")),
            (config, dict(records, antigravity=[]),
             ("- claude: current; registration enabled", "- codex: stale:", "- antigravity: unknown; invalid installer record")),
            ({"version": "fixture-v1", "charter_sha256": "fixture-digest"},
             dict(records, codex=dict(records["codex"], version="older")),
             ("- claude: current; registration enabled",
              "- codex: not activated by the installer for the current checkout", "- antigravity: not installed")),
        )
        for cfg, apps, expected in cases:
            with self.subTest(apps=apps, config=cfg):
                manifest = json.dumps({"apps": apps, "files": {}}).encode("utf-8")
                plain, animated = self.invoke(cfg, manifest, False), self.invoke(cfg, manifest, True)
                self.assertEqual(plain, animated)
                code, out, err = plain
                self.assertEqual((code, err), (0, ""))
                for line in expected:
                    self.assertIn(line, out)

        # A manifest can change between the CLI's earlier ownership read and display.
        # The formatter itself must not claim any foreign record's status.
        with mock.patch.object(tinker.runtime, "state_dir", return_value=Path("fixture-home")), \
                mock.patch.object(tinker.runtime, "read_state", return_value=("ok", {"apps": records})), \
                mock.patch.object(tinker.runtime, "read_json", return_value={"apps": records}):
            self.assertEqual(tinker.runtime.install_lines(config, tinker.ROOT),
                             ["Apps (the installer's records, not a live check):",
                              "- apps.json unrecognized format; app installation status unknown"])


class TeachViewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.repo, self.root, home = base / "repo", base / "tinker", base / "home"
        for path in (self.repo, self.root, home):
            path.mkdir()
        root = mock.patch.object(tinker, "ROOT", self.root)
        env = mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home),
                                          "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(home / ".gitconfig")})
        root.start()
        self.addCleanup(root.stop)
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout

    def write(self, name, content):
        target = self.repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def commit(self):
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "initial")

    def teach(self, target=None, save=False):
        words = ["teach", str(target or self.repo), "--instance", ""]
        if save:
            words.append("--save")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(tinker.main(words), 0)
        return out.getvalue()

    def saved_file(self):
        saved = list((self.root / ".tinker" / "teach").rglob("*.json"))
        self.assertEqual(len(saved), 1)
        return json.loads(saved[0].read_text(encoding="utf-8"))["file"]

    def test_teach_staged_and_unstaged_cancellation(self):
        target = self.write("example.py", "answer = 1\n")
        self.commit()
        self.write(target.name, "answer = 2\n")
        self.git("add", target.name)
        self.write(target.name, "answer = 1\n")
        self.assertEqual(self.git("status", "--short").strip(), "MM example.py")
        self.assertEqual(self.git("diff", "HEAD", "--", target.name), "")
        out = self.teach(target, save=True)
        self.assertIn("-answer = 1", out)
        self.assertIn("+answer = 2", out)
        self.assertIn("staged", out)
        self.assertEqual(self.saved_file(), target.name)

    def test_teach_existing_net_working_tree_preferred(self):
        target = self.write("example.py", "answer = 1\n")
        self.commit()
        self.write(target.name, "answer = 2\n")
        self.git("add", target.name)
        self.write(target.name, "answer = 3\n")
        out = self.teach(target)
        self.assertIn("HEAD to working tree", out)
        self.assertIn("-answer = 1", out)
        self.assertIn("+answer = 3", out)
        self.assertNotIn("+answer = 2", out)

    def test_teach_unborn_index_has_no_text_hunk_but_working_tree_has_one(self):
        target = self.write("example.py", "")
        self.git("add", target.name)
        self.write(target.name, "answer = 1\n")
        out = self.teach(target)
        self.assertIn("unstaged", out)
        self.assertIn("+answer = 1", out)

    def test_teach_deleted_file_in_b_directory_keeps_its_prefix(self):
        target = self.write("b/example.py", "answer = 1\n")
        self.commit()
        target.unlink()
        out = self.teach(target, save=True)
        self.assertIn("Reading a change in b/example.py", out)
        self.assertIn("-answer = 1", out)
        self.assertEqual(self.saved_file(), "b/example.py")

    def test_teach_exact_saved_filename_with_spaces_unicode_and_diff_config(self):
        names = ("b/plain spaced.txt", "a/café com espaço.txt", "#two  spaces.txt")
        for name in names:
            self.write(name, "before\n")
        self.commit()
        # The path in a lesson belongs to the repository, not a local display preference.
        for key, value in (("core.quotePath", "false"), ("diff.noprefix", "true"),
                           ("diff.srcPrefix", "old/"), ("diff.dstPrefix", "new/")):
            self.git("config", key, value)
        for name in names:
            with self.subTest(name=name):
                target = self.write(name, "after\n")
                out = self.teach(target, save=True)
                self.assertIn("Reading a change in " + name, out)
                self.assertIn("+after", out)
                self.assertEqual(self.saved_file(), name)

    @unittest.skipIf(os.name == "nt", "quotes, literal tabs and backslashes are not normal Windows filenames")
    def test_teach_exact_c_quoted_filename(self):
        name = 'b/quoted" tab\tback\\slash\n.txt'
        target = self.write(name, "before\n")
        self.commit()
        self.write(name, "after\n")
        out = self.teach(target, save=True)
        self.assertIn("+after", out)
        self.assertIn(repr(name), out)
        self.assertEqual(self.saved_file(), name)
