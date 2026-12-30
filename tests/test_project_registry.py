"""Registry writers must not replace another successful writer's snapshot."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
# Observe actual reads and native contention in the two disposable CLI processes.
# The pause does not fake any bytes or lock results. A legacy unlocked process
# demonstrably reads the same snapshot and writes it first.
PROJECT_CHILD = r"""
import errno
from pathlib import Path
import os
import sys
import time

sys.path.insert(0, sys.argv[1])
import tinker

root, control, mode, instance = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5]
tinker.ROOT = tinker.reload.ROOT = root
read_state = tinker.runtime.read_state

def observed_read(file):
    result = read_state(file)
    if mode != "normal" and Path(file).parent.name == "projects":
        (control / (mode + "-read")).touch()
        if mode == "paused":
            deadline = time.monotonic() + 15
            while not (control / "release").exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError("test controller did not release paused read")
                time.sleep(0.01)
    return result

tinker.runtime.read_state = observed_read
if mode == "contender":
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
                (control / "contended").touch()
            raise

    setattr(module, name, observed_lock)
sys.exit(tinker.main(["project", "--instance", instance, *sys.argv[6:]]))
"""


class ProjectRegistryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.control = self.root / "control"
        self.package = self.root / "package"
        for path in (self.home, self.control, self.package):
            path.mkdir()
        self.product = self.root / "product"
        subprocess.run(["git", "init", "-q", str(self.product)], check=True)
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))

    def command(self, *args, mode="normal", instance="personal"):
        return [sys.executable, "-B", "-c", PROJECT_CHILD, str(ROOT / "scripts"), str(self.package),
                str(self.control), mode, instance, *map(str, args)]

    def run_project(self, *args, instance="personal"):
        return subprocess.run(self.command(*args, instance=instance), cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=15)

    def start_project(self, mode, *args):
        return subprocess.Popen(self.command(*args, mode=mode), cwd=self.root, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def wait_marker(self, proc, *markers):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            for marker in markers:
                if (self.control / marker).exists():
                    return marker
            if proc.poll() is not None:
                out, err = proc.communicate()
                self.fail(f"child exited before {markers}: {proc.returncode}, {out}, {err}")
            time.sleep(0.01)
        self.fail(f"child never signaled {markers}")

    @staticmethod
    def reap(proc):
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def state(self, instance="personal"):
        return self.package / ".tinker" / "projects" / (f".tinker-{instance}.json" if instance else ".tinker.json")

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))

    def race(self, first, second, *, second_expected=0):
        paused = contender = None
        try:
            paused = self.start_project("paused", *first)
            self.wait_marker(paused, "paused-read")
            contender = self.start_project("contender", *second)
            observed = self.wait_marker(contender, "contended", "contender-read")
            if observed == "contender-read":
                # In the old unlocked code, let the contender commit before the
                # paused process writes its stale snapshot.
                self.assertEqual(contender.communicate(timeout=10)[1], "")
                self.assertEqual(contender.returncode, 0)
            (self.control / "release").touch()
            for proc, code in ((paused, 0), (contender, second_expected)):
                out, err = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, code, (out, err))
        finally:
            (self.control / "release").touch()
            self.reap(paused)
            self.reap(contender)

    def test_concurrent_adds_keep_both_successful_aliases(self):
        self.race(("add", "first", self.product), ("add", "second", self.product))
        self.assertEqual(json.loads(self.state().read_text()),
                         {"first": str(self.product), "second": str(self.product)})
        self.assertTrue(self.state().with_name(self.state().name + ".lock").is_file())

    def test_group_creation_and_member_removal_are_serialized(self):
        self.assert_success(self.run_project("add", "app", self.product))
        self.race(("group", "pair", "app"), ("remove", "app"), second_expected=1)
        self.assertEqual(json.loads(self.state().read_text()),
                         {"app": str(self.product), "pair": ["app"]})

    def test_list_does_not_create_state_or_lock(self):
        result = self.run_project("list")
        self.assert_success(result)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.package / ".tinker").exists())
        self.assert_success(self.run_project("add", "app", self.product, instance="other"))
        result = self.run_project("list")
        self.assert_success(result)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.state().exists())
        self.assertFalse(self.state().with_name(self.state().name + ".lock").exists())
        self.assert_success(self.run_project("add", "app", self.product))
        self.assert_success(self.run_project("group", "pair", "app", "app"))
        result = self.run_project("list")
        self.assert_success(result)
        self.assertEqual(result.stdout.splitlines(), [f"@app: {self.product}", "@pair: app"])

    def test_crashed_writer_releases_lock_without_blocking_readers_or_other_instances(self):
        self.assert_success(self.run_project("add", "existing", self.product))
        state = self.state()
        original = state.read_bytes()
        sidecar = state.with_name(state.name + ".lock")
        before = sidecar.stat()
        paused = None
        try:
            paused = self.start_project("paused", "add", "abandoned", self.product)
            self.wait_marker(paused, "paused-read")
            result = self.run_project("list")
            self.assert_success(result)
            self.assertEqual(result.stdout.splitlines(), [f"@existing: {self.product}"])
            self.assert_success(self.run_project("add", "other", self.product, instance="other"))
            self.assertEqual(state.read_bytes(), original)
        finally:
            self.reap(paused)  # intentionally killed with the native lock held
        self.assert_success(self.run_project("add", "recovered", self.product))
        self.assertEqual(set(json.loads(state.read_text())), {"existing", "recovered"})
        after = sidecar.stat()
        self.assertEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))

    def test_invalid_registry_keeps_bytes_and_releases_writer_lock(self):
        state = self.state()
        state.parent.mkdir(parents=True)
        state.write_bytes(b"malformed")
        failed = self.run_project("add", "app", self.product)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("invalid project registry", failed.stderr)
        self.assertEqual(state.read_bytes(), b"malformed")
        state.write_text("{}")
        self.assert_success(self.run_project("add", "app", self.product))
        self.assertEqual(json.loads(state.read_text()), {"app": str(self.product)})

    def test_nonregular_sidecar_refuses_mutation(self):
        state = self.state()
        state.parent.mkdir(parents=True)
        state.write_text("{}")
        state.with_name(state.name + ".lock").mkdir()
        failed = self.run_project("add", "app", self.product)
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(state.read_text(), "{}")


if __name__ == "__main__":
    unittest.main()
