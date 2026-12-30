"""Offline evidence for canonical task-start Git commands, not model compliance."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class TaskStartPolicyTests(unittest.TestCase):
    def test_move_guards_are_in_canonical_policy(self):
        policy = (ROOT / "policies/workspace.md").read_text(encoding="utf-8")
        start = " ".join(policy.split("## Task start\n", 1)[1].split("## Graphify", 1)[0].split())
        for required in (
            'ls-remote --exit-code origin "refs/heads/<branch>"',
            "exit 2 means absent, any other error means unknown",
            'config --get "branch.<branch>.remote"',
            'config --get "branch.<branch>.merge"',
            "merge --ff-only --no-autostash <own-head-oid> --no-overwrite-ignore",
            "-c rebase.updateRefs=false rebase --no-autostash <base-oid>",
            "git ls-files --stage -z", "if a submodule is populated",
            "ls-files --others -z", "Do not exclude ignored files",
            "the exact origin branch is still absent immediately before rebasing",
        ):
            with self.subTest(required=required):
                self.assertIn(required, start)


@unittest.skipUnless(shutil.which("git"), "git is not on PATH")
class NativeTaskStartTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.origin = self.root / "origin"
        self.local = self.root / "local"
        self.peer = self.root / "peer"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
                        GIT_TERMINAL_PROMPT="0")
        self.git(self.root, "init", "-q", "--bare", "--initial-branch=main", str(self.origin))
        self.git(self.root, "clone", "-q", str(self.origin), str(self.local))
        (self.local / ".gitignore").write_bytes(b"scratch.txt\n")
        (self.local / "base.txt").write_bytes(b"base\n")
        self.git(self.local, "add", ".gitignore", "base.txt")
        self.git(self.local, "commit", "-qm", "base")
        self.git(self.local, "push", "-q", "-u", "origin", "main")
        self.git(self.root, "clone", "-q", str(self.origin), str(self.peer))
        self.git(self.local, "switch", "-qc", "feature")

    def git(self, cwd, *args, check=True):
        return subprocess.run(["git", "-C", str(cwd), *args], env=self.env,
                              capture_output=True, check=check)

    def fetch(self, branch="main"):
        self.git(self.local, "fetch", "--no-tags", "origin", f"refs/heads/{branch}")
        return self.oid("FETCH_HEAD")

    def oid(self, ref="HEAD"):
        return self.git(self.local, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.decode().strip()

    def advance_base(self):
        self.git(self.peer, "commit", "--allow-empty", "-qm", "advance base")
        self.git(self.peer, "push", "-q", "origin", "main")
        return self.fetch()

    def test_current_remote_branch_is_visible_even_without_a_tracking_ref(self):
        self.git(self.local, "commit", "--allow-empty", "-qm", "feature")
        tip = self.oid()
        self.git(self.peer, "fetch", "-q", str(self.local), "feature")
        self.git(self.peer, "push", "-q", "origin", "FETCH_HEAD:refs/heads/feature")
        self.advance_base()
        self.assertNotEqual(self.git(self.local, "show-ref", "--verify", "refs/remotes/origin/feature",
                                     check=False).returncode, 0)
        self.assertEqual(self.git(self.local, "rev-list", "--count", "HEAD", "--not", "--remotes").stdout,
                         self.git(self.local, "rev-list", "--count", "origin/main..HEAD").stdout)
        remote = self.git(self.local, "ls-remote", "--exit-code", "origin", "refs/heads/feature")
        self.assertEqual(remote.stdout.strip(), tip.encode() + b"\trefs/heads/feature")
        self.assertEqual(self.oid(), tip)  # exact upstream match makes automatic rebase ineligible

    def test_remote_probe_distinguishes_absence_from_failure(self):
        self.assertEqual(self.git(self.local, "ls-remote", "--exit-code", "origin", "refs/heads/feature",
                                  check=False).returncode, 2)
        self.git(self.local, "remote", "set-url", "origin", str(self.root / "missing"))
        refused = self.git(self.local, "ls-remote", "--exit-code", "origin", "refs/heads/feature",
                           check=False)
        self.assertNotIn(refused.returncode, (0, 2))

    def test_deleted_remote_branch_still_has_upstream_configuration(self):
        for key in ("remote", "merge"):
            self.assertEqual(self.git(self.local, "config", "--get", f"branch.feature.{key}",
                                      check=False).returncode, 1)
        self.git(self.local, "push", "-q", "-u", "origin", "feature")
        self.git(self.peer, "push", "-q", "origin", ":refs/heads/feature")
        self.assertEqual(self.git(self.local, "ls-remote", "--exit-code", "origin", "refs/heads/feature",
                                  check=False).returncode, 2)
        self.assertEqual(self.git(self.local, "config", "--get", "branch.feature.remote").stdout.strip(), b"origin")
        self.assertEqual(self.git(self.local, "config", "--get", "branch.feature.merge").stdout.strip(),
                         b"refs/heads/feature")

    def test_fast_forward_refuses_to_replace_an_ignored_file(self):
        self.git(self.local, "commit", "--allow-empty", "-qm", "feature")
        self.git(self.local, "push", "-q", "-u", "origin", "feature")
        self.git(self.peer, "fetch", "-q", "origin", "feature")
        self.git(self.peer, "switch", "-qc", "feature", "origin/feature")
        (self.peer / "scratch.txt").write_bytes(b"published bytes\n")
        self.git(self.peer, "add", "-f", "scratch.txt")
        self.git(self.peer, "commit", "-qm", "track formerly ignored file")
        self.git(self.peer, "push", "-q", "origin", "feature")
        fetched = self.fetch("feature")
        self.assertEqual(self.oid("origin/feature"), fetched)
        previous = self.oid()
        ignored = self.local / "scratch.txt"
        ignored.write_bytes(b"local bytes\n")
        self.git(self.local, "config", "merge.autostash", "true")
        command = ("merge", "--ff-only", "--no-autostash", fetched, "--no-overwrite-ignore")
        refused = self.git(self.local, *command, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"scratch.txt", refused.stderr)
        self.assertEqual(ignored.read_bytes(), b"local bytes\n")
        self.assertEqual(self.oid(), previous)
        ignored.unlink()  # removes only this test's file in its disposable fixture
        self.git(self.local, *command)
        self.assertEqual(ignored.read_bytes(), b"published bytes\n")
        self.assertEqual(self.oid(), fetched)

    def test_rebase_does_not_move_an_unrelated_local_branch(self):
        (self.local / "feature.txt").write_bytes(b"feature\n")
        self.git(self.local, "add", "feature.txt")
        self.git(self.local, "commit", "-qm", "feature")
        self.git(self.local, "branch", "other-task")
        prior = self.oid("other-task")
        self.git(self.local, "config", "rebase.updateRefs", "true")
        base = self.advance_base()
        self.git(self.local, "-c", "rebase.updateRefs=false", "rebase", "--no-autostash", base)
        self.assertEqual(self.oid("other-task"), prior)
        self.assertNotEqual(self.oid(), prior)

    def test_rebase_without_autostash_refuses_drifted_dirty_files(self):
        self.git(self.local, "commit", "--allow-empty", "-qm", "feature")
        prior = self.oid()
        base = self.advance_base()
        self.git(self.local, "config", "rebase.autoStash", "true")
        user_file = self.local / "base.txt"
        user_file.write_bytes(b"user change\n")
        result = self.git(self.local, "-c", "rebase.updateRefs=false", "rebase", "--no-autostash",
                          base, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.oid(), prior)
        self.assertEqual(user_file.read_bytes(), b"user change\n")
        self.assertEqual(self.git(self.local, "stash", "list").stdout, b"")

    def test_fetched_base_identity_can_drift_before_move(self):
        self.git(self.local, "commit", "--allow-empty", "-qm", "feature")
        prior = self.oid()
        base = self.advance_base()
        latest = self.advance_base()
        self.assertEqual(self.oid("origin/main"), latest)
        self.assertNotEqual(base, latest)
        self.assertEqual(self.oid(), prior)  # stop on mismatch; don't move against a stale observation

    def test_populated_gitlink_can_hide_ignored_user_material(self):
        sub_origin = self.root / "sub-origin"
        self.git(self.root, "init", "-q", "--initial-branch=main", str(sub_origin))
        (sub_origin / ".gitignore").write_bytes(b"local.txt\n")
        self.git(sub_origin, "add", ".gitignore")
        self.git(sub_origin, "commit", "-qm", "submodule base")
        self.git(self.local, "-c", "protocol.file.allow=always", "submodule", "add", str(sub_origin), "sub")
        self.git(self.local, "commit", "-qm", "add populated gitlink")
        local = self.local / "sub" / "local.txt"
        local.write_bytes(b"ignored local material\n")
        self.assertEqual(self.git(self.local, "status", "--porcelain", "--untracked-files=no",
                                  "--ignore-submodules=none").stdout, b"")
        self.assertEqual(self.git(self.local, "ls-files", "--others", "-z").stdout, b"")
        self.assertIn(b"160000 ", self.git(self.local, "ls-files", "--stage", "-z").stdout)
        self.assertEqual(self.git(self.local / "sub", "ls-files", "--others", "-z").stdout, b"local.txt\0")
        self.assertEqual(local.read_bytes(), b"ignored local material\n")

    def test_rebase_inventory_detects_ignored_material_tracked_only_in_replayed_history(self):
        ignored = self.local / "scratch.txt"
        ignored.write_bytes(b"former tracked content\n")
        self.git(self.local, "add", "-f", "scratch.txt")
        self.git(self.local, "commit", "-qm", "add file")
        self.git(self.local, "rm", "-q", "scratch.txt")
        self.git(self.local, "commit", "-qm", "remove file")
        self.advance_base()
        ignored.write_bytes(b"local bytes\n")
        self.assertEqual(self.git(self.local, "status", "--porcelain", "--untracked-files=no",
                                  "--ignore-submodules=none").stdout, b"")
        self.assertEqual(self.git(self.local, "ls-tree", "HEAD", "--", "scratch.txt").stdout, b"")
        self.assertEqual(self.git(self.local, "ls-tree", "origin/main", "--", "scratch.txt").stdout, b"")
        self.assertEqual(self.git(self.local, "ls-files", "--others", "-z").stdout, b"scratch.txt\0")
        self.assertEqual(ignored.read_bytes(), b"local bytes\n")


if __name__ == "__main__":
    unittest.main()
