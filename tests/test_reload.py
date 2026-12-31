import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import reload  # noqa: E402


def run(cwd, *args):
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def identify(repo):
    run(repo, "config", "user.name", "Test User")
    run(repo, "config", "user.email", "test@example.com")
    run(repo, "config", "commit.gpgsign", "false")


def commit_file(repo, name, text, message):
    Path(repo, name).write_text(text, encoding="utf-8", newline="")
    run(repo, "add", name)
    run(repo, "commit", "-q", "-m", message)


@contextlib.contextmanager
def working_directory(path):
    before = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(before)


class ProjectRegistryPathsTests(unittest.TestCase):
    """Repository aliases remain useful when a linked checkout is retired."""

    def setUp(self):
        # Paths and registry snapshots are synthetic; no Git call or write is needed.
        self.main = Path.cwd() / "fixture-main"
        self.linked = Path.cwd() / "fixture-linked"
        self.common = self.main / ".git"
        self.file = Path.cwd() / "fixture-registry.json"
        self.selection = (self.main, self.common, [])

    def test_new_names_remember_the_verified_main_checkout(self):
        for selected, top in ((self.main, self.main), (self.main / "nested", self.main),
                              (self.linked, self.linked), (self.linked / "nested", self.linked)):
            with self.subTest(selected=selected):
                data = {}
                with mock.patch.object(reload, "registry_file", return_value=self.file), \
                        mock.patch.object(reload, "state_lock", return_value=contextlib.nullcontext()), \
                        mock.patch.object(reload, "registry", return_value=(self.file, data)), \
                        mock.patch.object(reload, "main_worktree", return_value=self.selection) as resolve, \
                        mock.patch.object(reload, "native_path", return_value=top), \
                        mock.patch.object(reload.runtime, "inside", return_value=True), \
                        mock.patch.object(reload.runtime, "write_json") as save:
                    self.assertEqual(reload.project(["add", "app", str(selected)], "personal"), 0)
                    self.assertEqual(data, {"app": str(self.main)})
                    save.assert_called_once_with(self.file, {"app": str(self.main)})
                    resolve.assert_called_once_with(str(selected))

                    # The linked checkout is no longer available but the main
                    # checkout remains verified. A new named project still resolves.
                    resolve.reset_mock()
                    resolve.side_effect = lambda path: self.selection if path == str(self.main) else None
                    self.assertEqual(list(reload.targets(["@app"], "personal")), [str(self.main)])
                    resolve.assert_called_once_with(str(self.main))

    def test_unverified_main_is_not_registered(self):
        data = {"existing": str(self.main)}
        with mock.patch.object(reload, "registry_file", return_value=self.file), \
                mock.patch.object(reload, "state_lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(reload, "registry", return_value=(self.file, data)), \
                mock.patch.object(reload, "main_worktree", return_value=None), \
                mock.patch.object(reload, "native_path", return_value=self.linked), \
                mock.patch.object(reload.runtime, "inside", return_value=True), \
                mock.patch.object(reload.runtime, "write_json") as save:
            with self.assertRaisesRegex(ValueError, "could not verify the main Git worktree"):
                reload.project(["add", "app", str(self.linked)], "personal")
            self.assertEqual(data, {"existing": str(self.main)})
            save.assert_not_called()

    def test_existing_names_and_direct_targets_are_not_rewritten(self):
        data = {"old": str(self.linked), "pair": ["old"]}
        out = io.StringIO()
        with mock.patch.object(reload, "registry", return_value=(self.file, data)), \
                mock.patch.object(reload, "main_worktree", return_value=self.selection) as resolve, \
                mock.patch.object(reload, "state_lock") as lock, \
                mock.patch.object(reload.runtime, "write_json") as save, contextlib.redirect_stdout(out):
            self.assertEqual(reload.project(["list"], "personal"), 0)
            self.assertEqual(out.getvalue().splitlines(), [f"@old: {self.linked}", "@pair: old"])
            resolve.assert_not_called()
            lock.assert_not_called()
            self.assertEqual(list(reload.targets(["@pair", str(self.main)], "personal")), [str(self.linked)])
            self.assertEqual(list(reload.targets([str(self.linked)], "personal")), [str(self.linked)])
            self.assertEqual(data, {"old": str(self.linked), "pair": ["old"]})
            save.assert_not_called()


class ReloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.origin = base / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.work = base / "work"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.work)], check=True, capture_output=True)
        identify(self.work)
        run(self.work, "checkout", "-q", "-B", "main")
        commit_file(self.work, "a.txt", "one\n", "initial")
        run(self.work, "push", "-q", "-u", "origin", "main")
        run(self.work, "remote", "set-head", "origin", "main")
        self.other = base / "other"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.other)], check=True, capture_output=True)
        identify(self.other)
        self.base = base

    def reload(self, *argv, cwd=None):
        out = io.StringIO()
        with working_directory(cwd or self.work), contextlib.redirect_stdout(out):
            code = reload.main(list(argv))
        return code, out.getvalue()

    def branch_exists(self, name):
        return bool(subprocess.run(["git", "-C", str(self.work), "show-ref", "--verify", "--quiet",
                                    f"refs/heads/{name}"]).returncode == 0)

    def merged_branch_with_worktree(self, name="feat-a", start="main"):
        """A branch with a commit, a linked worktree on it, and origin's main advanced to that commit."""
        folder = self.base / f"wt-{name}"
        run(self.work, "worktree", "add", "-q", "-b", name, str(folder), start)
        commit_file(folder, f"{name}.txt", "x\n", f"work on {name}")
        run(self.work, "push", "-q", "origin", f"{name}:main")
        return folder

    def test_ancestor_merged_branch_and_worktree_are_removed_and_main_fast_forwards(self):
        folder = self.merged_branch_with_worktree()
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertFalse(folder.exists(), out)
        self.assertFalse(self.branch_exists("feat-a"), out)
        self.assertIn("ancestor", out)
        self.assertEqual(run(self.work, "rev-parse", "main"), run(self.work, "rev-parse", "origin/main"))
        self.assertTrue((self.work / "feat-a.txt").exists())

    def test_fast_forward_never_autostashes_an_edit_after_the_clean_check(self):
        path = self.work / "a.txt"
        original = path.read_bytes()
        before = run(self.work, "rev-parse", "HEAD")
        stashes = run(self.work, "stash", "list")
        run(self.work, "config", "merge.autostash", "true")
        commit_file(self.other, "a.txt", "upstream change\n", "upstream changes same file")
        run(self.other, "push", "-q", "origin", "main")
        late_edit = b"late local conflicting edit\n"
        real_git = reload.git
        attempts = []

        def write_before_merge(cwd, *args, **kwargs):
            if "merge" in args and "--ff-only" in args:
                attempts.append(args)
                # Deterministic drift after every earlier clean check, not a timing race.
                path.write_bytes(late_edit)
            return real_git(cwd, *args, **kwargs)

        with mock.patch.object(reload, "git", side_effect=write_before_merge):
            code, out = self.reload()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(run(self.work, "rev-parse", "HEAD"), before, out)
        self.assertEqual(path.read_bytes(), late_edit)
        self.assertEqual(run(self.work, "stash", "list"), stashes)
        self.assertEqual(code, 1, out)
        self.assertIn("could not fast-forward", out)
        self.assertIn("--no-autostash", attempts[0])

        # Clean control: the same configured repository can still fast-forward.
        path.write_bytes(original)
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertEqual(run(self.work, "rev-parse", "HEAD"), run(self.work, "rev-parse", "origin/main"))
        self.assertEqual(path.read_text(encoding="utf-8"), "upstream change\n")
        self.assertEqual(run(self.work, "stash", "list"), stashes)

    def test_squash_merged_branch_is_detected_through_cherry_but_retained_without_ancestry(self):
        run(self.work, "branch", "feat-sq")
        folder = self.base / "wt-sq"
        run(self.work, "worktree", "add", "-q", str(folder), "feat-sq")
        commit_file(folder, "s.txt", "squash\n", "feature")
        run(self.work, "worktree", "remove", str(folder))
        commit_file(self.other, "s.txt", "squash\n", "feature (squashed)")
        commit_file(self.other, "t.txt", "later\n", "unrelated follow-up")
        run(self.other, "push", "-q", "origin", "main")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertTrue(self.branch_exists("feat-sq"), out)
        self.assertIn("git cherry", out)
        self.assertIn("kept branch feat-sq", out)

    def test_branch_advanced_after_ancestry_proof_is_not_deleted(self):
        run(self.work, "checkout", "-q", "-b", "completed")
        commit_file(self.work, "completed.txt", "already upstream\n", "completed work")
        original_tip = run(self.work, "rev-parse", "HEAD")
        run(self.work, "push", "-q", "origin", "completed:main")
        run(self.work, "checkout", "-q", "-b", "keep-updating")
        commit_file(self.work, "new.txt", "not yet merged\n", "fresh work")
        newer_tip = run(self.work, "rev-parse", "HEAD")
        run(self.work, "checkout", "-q", "main")
        ref = "refs/heads/completed"
        real_git = reload.git
        attempted_deletes = []

        def advance_during_proof(cwd, *args):
            if args[:2] in {("branch", "-d"), ("branch", "-D")}:
                # Do not let the pre-fix test actually delete a branch.
                attempted_deletes.append(args)
                return False, [], "synthetic native refusal"
            result = real_git(cwd, *args)
            if args[:2] == ("reflog", "show") and args[-1] == ref:
                advanced = real_git(cwd, "update-ref", ref, newer_tip, original_tip)
                self.assertTrue(advanced[0], advanced[2])
            return result

        with mock.patch.object(reload, "git", side_effect=advance_during_proof):
            code, out = self.reload()
        self.assertFalse(attempted_deletes, attempted_deletes)
        self.assertEqual(code, 0, out)
        self.assertIn("tip changed", out)
        self.assertEqual(run(self.work, "rev-parse", ref), newer_tip)

    def test_native_deletion_only_uses_the_fetched_default_for_ancestry(self):
        run(self.work, "checkout", "-q", "-b", "completed")
        commit_file(self.work, "completed.txt", "already upstream\n", "completed work")
        run(self.work, "push", "-q", "origin", "completed:main")
        run(self.work, "branch", "nondefault")
        run(self.work, "branch", "--set-upstream-to=nondefault", "completed")
        run(self.work, "checkout", "-q", "main")
        for args in (("--dry-run",), ()):
            with self.subTest(args=args):
                code, out = self.reload(*args)
                self.assertEqual(code, 0, out)
                self.assertNotIn("would delete branch completed", out)
                self.assertIn("kept branch completed: Git would check a different branch", out)
                self.assertTrue(self.branch_exists("completed"))

    def test_checkout_created_after_final_check_is_protected_by_native_git(self):
        run(self.work, "checkout", "-q", "-b", "completed")
        commit_file(self.work, "completed.txt", "already upstream\n", "completed work")
        run(self.work, "push", "-q", "origin", "completed:main")
        run(self.work, "checkout", "-q", "main")
        new_checkout = self.base / "new checkout"
        real_git = reload.git
        attempted_deletes = []

        def checkout_concurrently(cwd, *args):
            if args[:2] in {("branch", "-d"), ("branch", "-D")}:
                attempted_deletes.append(args)
                self.assertEqual(args, ("branch", "-d", "--", "completed"))
                run(self.work, "worktree", "add", "-q", str(new_checkout), "completed")
            return real_git(cwd, *args)

        with mock.patch.object(reload, "git", side_effect=checkout_concurrently):
            code, out = self.reload()
        self.assertEqual(attempted_deletes, [("branch", "-d", "--", "completed")])
        self.assertEqual(code, 1, out)
        self.assertIn("Git refused non-forced deletion", out)
        self.assertTrue(self.branch_exists("completed"))
        self.assertEqual((new_checkout / "completed.txt").read_text(encoding="utf-8"), "already upstream\n")

    def test_patch_equivalence_does_not_prove_a_branch_with_unique_merge_work(self):
        run(self.work, "checkout", "-q", "-b", "side")
        commit_file(self.work, "side.txt", "side\n", "side change")
        side = run(self.work, "rev-parse", "HEAD")
        folder = self.base / "wt-merge"
        run(self.work, "worktree", "add", "-q", "-b", "integration", str(folder), "main")
        commit_file(folder, "feature.txt", "feature\n", "feature change")
        feature = run(folder, "rev-parse", "HEAD")
        run(folder, "merge", "--no-ff", "--no-commit", "side")
        commit_file(folder, "integration.txt", "merge-specific work\n", "integrate side and feature")
        tip = run(folder, "rev-parse", "HEAD")

        run(self.work, "checkout", "-q", "main")
        # Replay both individual changes in a different order, without the work done during the merge.
        run(self.work, "cherry-pick", feature, side)
        run(self.work, "push", "-q", "origin", "main")
        base = "refs/remotes/origin/main"
        cherry = run(self.work, "cherry", base, tip).splitlines()
        self.assertTrue(cherry)
        self.assertTrue(all(line.startswith("- ") for line in cherry), cherry)
        self.assertIn("integration.txt", run(self.work, "ls-tree", "--name-only", tip))
        self.assertNotIn("integration.txt", run(self.work, "ls-tree", "--name-only", base))

        self.assertIsNone(reload.proven_merged(self.work, "integration", base, lambda *_: None))
        self.assertIn("pull request", reload.proven_merged(self.work, "integration", base, lambda *_: {tip}))
        self.assertIn("ancestor", reload.proven_merged(self.work, "integration", tip, lambda *_: None))
        code, out = self.reload("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("kept worktree", out)
        self.assertIn("not proven merged", out)
        self.assertNotIn("would remove worktree", out)
        self.assertNotIn("would delete branch integration", out)
        self.assertEqual(run(folder, "rev-parse", "HEAD"), tip)
        self.assertEqual((folder / "integration.txt").read_text(encoding="utf-8"), "merge-specific work\n")

    def test_patch_equivalence_requires_exact_content_not_just_whitespace_insensitive_match(self):
        run(self.work, "checkout", "-q", "-b", "indent")
        commit_file(self.work, "summary.py", "for i in [1, 2]:\n    print(i)\n    print('summary')\n", "per-item summary")
        run(self.work, "checkout", "-q", "main")
        commit_file(self.work, "summary.py", "for i in [1, 2]:\n    print(i)\nprint('summary')\n", "one overall summary")
        self.assertTrue(run(self.work, "cherry", "main", "indent").startswith("- "))
        self.assertIsNone(reload.proven_merged(self.work, "indent", "main", lambda *_: None))

    def test_patch_equivalence_requires_both_rename_endpoints_to_match(self):
        run(self.work, "checkout", "-q", "-b", "renamed")
        run(self.work, "mv", "a.txt", "a renamed.txt")
        run(self.work, "commit", "-q", "-m", "rename a.txt")
        run(self.work, "checkout", "-q", "main")
        run(self.work, "cherry-pick", "-x", "renamed")
        self.assertIn("git cherry", reload.proven_merged(self.work, "renamed", "main", lambda *_: None))
        commit_file(self.work, "a.txt", "one\n", "reintroduce original file")
        self.assertTrue(run(self.work, "cherry", "main", "renamed").startswith("- "))
        self.assertIsNone(reload.proven_merged(self.work, "renamed", "main", lambda *_: None))

    def test_patch_equivalence_requires_deleted_paths_to_stay_absent(self):
        run(self.work, "checkout", "-q", "-b", "removed")
        run(self.work, "rm", "a.txt")
        run(self.work, "commit", "-q", "-m", "remove a.txt")
        run(self.work, "checkout", "-q", "main")
        run(self.work, "cherry-pick", "-x", "removed")
        self.assertIn("git cherry", reload.proven_merged(self.work, "removed", "main", lambda *_: None))
        commit_file(self.work, "a.txt", "one\n", "restore removed file")
        self.assertTrue(run(self.work, "cherry", "main", "removed").startswith("- "))
        self.assertIsNone(reload.proven_merged(self.work, "removed", "main", lambda *_: None))

    def test_patch_equivalence_requires_file_mode_to_match(self):
        # Stage a mode explicitly so this exercises the Git tree on Windows as well.
        run(self.work, "config", "core.filemode", "false")
        run(self.work, "checkout", "-q", "-b", "executable")
        run(self.work, "update-index", "--chmod=+x", "a.txt")
        run(self.work, "commit", "-q", "-m", "make a.txt executable")
        run(self.work, "checkout", "-q", "main")
        run(self.work, "cherry-pick", "-x", "executable")
        self.assertIn("git cherry", reload.proven_merged(self.work, "executable", "main", lambda *_: None))
        run(self.work, "update-index", "--chmod=-x", "a.txt")
        run(self.work, "commit", "-q", "-m", "restore a.txt mode")
        self.assertTrue(run(self.work, "cherry", "main", "executable").startswith("- "))
        self.assertIsNone(reload.proven_merged(self.work, "executable", "main", lambda *_: None))

    def test_unmerged_branch_and_its_worktree_are_kept(self):
        folder = self.base / "wt-wip"
        run(self.work, "worktree", "add", "-q", "-b", "wip", str(folder))
        commit_file(folder, "wip.txt", "unfinished\n", "wip")
        run(self.work, "branch", "also-wip", "wip")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertTrue(folder.exists())
        self.assertTrue(self.branch_exists("wip"))
        self.assertTrue(self.branch_exists("also-wip"))
        self.assertIn("not proven merged", out)

    def test_a_branch_with_no_commits_of_its_own_is_not_treated_as_merged(self):
        folder = self.base / "wt-fresh"
        run(self.work, "worktree", "add", "-q", "-b", "fresh", str(folder))
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertTrue(folder.exists())
        self.assertTrue(self.branch_exists("fresh"))

    def test_dirty_worktree_is_kept(self):
        folder = self.merged_branch_with_worktree()
        (folder / "a.txt").write_text("edited\n", encoding="utf-8")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertTrue(folder.exists())
        self.assertTrue(self.branch_exists("feat-a"))
        self.assertIn("uncommitted", out)

    def test_worktree_with_an_untracked_file_is_kept(self):
        folder = self.merged_branch_with_worktree()
        (folder / "scratch.txt").write_text("notes\n", encoding="utf-8")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertTrue(folder.exists())
        self.assertTrue((folder / "scratch.txt").exists())
        self.assertIn("untracked", out)

    def test_ignored_worktree_artifacts_are_kept_even_with_untracked_display_disabled(self):
        folder = self.merged_branch_with_worktree()
        run(folder, "config", "status.showUntrackedFiles", "no")
        run(folder, "config", "core.excludesFile", str(self.base / "global ignore"))
        (self.base / "global ignore").write_text("*.local\n", encoding="utf-8")
        artifact = folder / "secret.local"
        artifact.write_text("local notes\n", encoding="utf-8")
        self.assertEqual(run(folder, "status", "--porcelain"), "")
        for args in (("--dry-run",), ()):
            code, out = self.reload(*args)
            self.assertEqual(code, 0, out)
            self.assertIn("ignored or hidden-index files", out)
            self.assertNotIn("would remove worktree", out)
            self.assertEqual(artifact.read_text(encoding="utf-8"), "local notes\n")
            self.assertTrue(self.branch_exists("feat-a"))

    def test_assume_unchanged_worktree_files_are_not_discarded(self):
        folder = self.merged_branch_with_worktree()
        run(folder, "update-index", "--assume-unchanged", "a.txt")
        (folder / "a.txt").write_text("hidden edit\n", encoding="utf-8")
        self.assertEqual(run(folder, "status", "--porcelain"), "")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertIn("hidden-index", out)
        self.assertEqual((folder / "a.txt").read_text(encoding="utf-8"), "hidden edit\n")
        self.assertTrue(self.branch_exists("feat-a"))

    def test_skip_worktree_files_are_not_discarded(self):
        folder = self.merged_branch_with_worktree()
        run(folder, "update-index", "--skip-worktree", "a.txt")
        (folder / "a.txt").write_text("hidden edit\n", encoding="utf-8")
        self.assertEqual(run(folder, "status", "--porcelain"), "")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertIn("hidden-index", out)
        self.assertEqual((folder / "a.txt").read_text(encoding="utf-8"), "hidden edit\n")
        self.assertTrue(self.branch_exists("feat-a"))

    def test_ignored_main_file_is_not_overwritten_by_fast_forward(self):
        run(self.work, "config", "core.excludesFile", str(self.base / "global ignore"))
        (self.base / "global ignore").write_text("*.local\n", encoding="utf-8")
        local = self.work / "secret.local"
        local.write_text("my local secret\n", encoding="utf-8")
        old = run(self.work, "rev-parse", "HEAD")
        commit_file(self.other, "secret.local", "new tracked content\n", "advance origin")
        run(self.other, "push", "-q", "origin", "main")
        for args in (("--dry-run",), ()):
            code, out = self.reload(*args)
            self.assertEqual(code, 0, out)
            self.assertIn("ignored or hidden-index files", out)
            self.assertNotIn("would fast-forward main", out)
            self.assertEqual(local.read_text(encoding="utf-8"), "my local secret\n")
            self.assertEqual(run(self.work, "rev-parse", "HEAD"), old)

    def test_ignored_main_file_is_not_overwritten_by_switch_to_default(self):
        run(self.work, "checkout", "-q", "-b", "completed")
        commit_file(self.work, "done.txt", "done\n", "completed work")
        run(self.work, "push", "-q", "origin", "completed:main")
        run(self.work, "checkout", "-q", "main")
        run(self.work, "merge", "--ff-only", "-q", "completed")
        commit_file(self.work, "secret.local", "default tracked content\n", "advance default")
        run(self.work, "push", "-q", "origin", "main")
        run(self.work, "checkout", "-q", "completed")
        run(self.work, "config", "core.excludesFile", str(self.base / "global ignore"))
        (self.base / "global ignore").write_text("*.local\n", encoding="utf-8")
        local = self.work / "secret.local"
        local.write_text("my local secret\n", encoding="utf-8")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertIn("main checkout stays on completed: uncommitted, untracked, ignored", out)
        self.assertEqual(local.read_text(encoding="utf-8"), "my local secret\n")
        self.assertEqual(run(self.work, "rev-parse", "--abbrev-ref", "HEAD"), "completed")

    def test_hidden_index_on_main_prevents_fast_forward(self):
        old = run(self.work, "rev-parse", "HEAD")
        commit_file(self.other, "a.txt", "upstream edit\n", "advance origin")
        run(self.other, "push", "-q", "origin", "main")
        for flag, unset in (("--assume-unchanged", "--no-assume-unchanged"),
                            ("--skip-worktree", "--no-skip-worktree")):
            with self.subTest(flag=flag):
                run(self.work, "update-index", flag, "a.txt")
                (self.work / "a.txt").write_text("hidden local edit\n", encoding="utf-8")
                code, out = self.reload()
                self.assertEqual(code, 0, out)
                self.assertIn("hidden-index", out)
                self.assertEqual(run(self.work, "rev-parse", "HEAD"), old)
                self.assertEqual((self.work / "a.txt").read_text(encoding="utf-8"), "hidden local edit\n")
                run(self.work, "update-index", unset, "a.txt")
                (self.work / "a.txt").write_text("one\n", encoding="utf-8")

    def test_submodule_ignored_artifacts_block_main_mutation(self):
        module_source = self.base / "submodule source"
        subprocess.run(["git", "init", "-q", "-b", "main", str(module_source)], check=True)
        identify(module_source)
        commit_file(module_source, ".gitignore", "*.local\n", "ignore local notes")
        commit_file(module_source, "module.txt", "module\n", "module content")
        run(self.work, "-c", "protocol.file.allow=always", "submodule", "add", str(module_source), "module")
        run(self.work, "commit", "-q", "-m", "add module")
        run(self.work, "push", "-q", "origin", "main")
        run(self.other, "pull", "-q", "--ff-only")
        # A non-recursing fast-forward with --no-overwrite-ignore can still
        # replace an entire gitlink with a file, silently losing its artifacts.
        run(self.other, "rm", "-q", "-f", "module")
        commit_file(self.other, "module", "replacement\n", "replace gitlink")
        run(self.other, "push", "-q", "origin", "main")
        old = run(self.work, "rev-parse", "HEAD")
        artifact = self.work / "module" / "secret.local"
        artifact.write_text("submodule notes\n", encoding="utf-8")
        self.assertEqual(run(self.work, "status", "--porcelain=v1", "--ignored", "--ignore-submodules=none"), "")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertIn("ignored or hidden-index files", out)
        self.assertEqual(run(self.work, "rev-parse", "HEAD"), old)
        self.assertEqual(artifact.read_text(encoding="utf-8"), "submodule notes\n")

    def test_worktree_in_use_by_the_current_directory_is_kept(self):
        folder = self.merged_branch_with_worktree()
        code, out = self.reload(cwd=folder)
        self.assertEqual(code, 0, out)
        self.assertTrue(folder.exists())
        self.assertIn("current directory", out)

    def test_open_task_keeps_only_its_worktree(self):
        busy = self.merged_branch_with_worktree()
        free = self.merged_branch_with_worktree("feat-b", "feat-a")
        tasks = self.base / ".tinker" / "tasks"
        tasks.mkdir(parents=True)
        task = "30113530-9635-4cee-bd90-a438799ea93a"
        (tasks / f"{task}.md").write_text(
            f"---\ntask_id: {task}\nstatus: active\nrepository: {self.work}\nworktree: {busy}\n---\n")
        with mock.patch.object(reload, "ROOT", self.base, create=True):
            code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertTrue(busy.exists(), out)
        self.assertIn("open task", out)
        self.assertFalse(free.exists(), out)
        self.assertTrue(self.branch_exists("feat-a"))

    def test_task_opened_during_linked_worktree_review_prevents_removal(self):
        folder = self.merged_branch_with_worktree()
        checks = []

        def newly_busy(path):
            if reload.runtime.same_path(path, folder):
                checks.append(path)
                return len(checks) > 1
            return False

        with mock.patch.object(reload, "busy", side_effect=newly_busy):
            code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertGreaterEqual(len(checks), 2)
        self.assertIn("open task", out)
        self.assertTrue(folder.exists(), out)
        self.assertTrue(self.branch_exists("feat-a"), out)

    def test_task_opened_during_main_checkout_review_prevents_switch(self):
        run(self.work, "checkout", "-q", "-b", "completed")
        commit_file(self.work, "completed.txt", "already upstream\n", "completed work")
        run(self.work, "push", "-q", "origin", "completed:main")
        tip = run(self.work, "rev-parse", "HEAD")
        checks = []

        def newly_busy(path):
            self.assertTrue(reload.runtime.same_path(path, self.work))
            checks.append(path)
            return len(checks) > 1

        with mock.patch.object(reload, "busy", side_effect=newly_busy):
            code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertGreaterEqual(len(checks), 2)
        self.assertIn("main checkout stays on completed: open task", out)
        self.assertEqual(run(self.work, "rev-parse", "--abbrev-ref", "HEAD"), "completed")
        self.assertEqual(run(self.work, "rev-parse", "HEAD"), tip)
        self.assertTrue(self.branch_exists("completed"), out)

    def test_task_opened_during_default_fast_forward_review_is_protected_even_in_preview(self):
        commit_file(self.other, "b.txt", "new\n", "advance origin")
        run(self.other, "push", "-q", "origin", "main")
        tip = run(self.work, "rev-parse", "HEAD")

        for args in (("--dry-run",), ()):
            with self.subTest(args=args):
                checks = []

                def newly_busy(path):
                    self.assertTrue(reload.runtime.same_path(path, self.work))
                    checks.append(path)
                    return len(checks) > 1

                with mock.patch.object(reload, "busy", side_effect=newly_busy):
                    code, out = self.reload(*args)
                self.assertEqual(code, 0, out)
                self.assertGreaterEqual(len(checks), 2)
                self.assertIn("main not fast-forwarded: open task", out)
                self.assertNotIn("would fast-forward main", out)
                self.assertEqual(run(self.work, "rev-parse", "HEAD"), tip)

    def test_group_preflight_and_instance_isolation(self):
        with mock.patch.object(reload, "ROOT", self.base, create=True):
            reload.project(["add", "app", str(self.work)], "personal")
            reload.project(["group", "pair", "app"], "personal")
            folder = self.merged_branch_with_worktree()
            code, out = self.reload("--instance", "personal", "@pair", "@unknown")
            self.assertNotEqual(code, 0)
            self.assertIn("unknown", out)
            self.assertTrue(folder.exists())
            self.assertNotEqual(self.reload("@pair")[0], 0)
            self.assertEqual(self.reload("--instance", "personal", "@pair", "@app")[0], 0)
            self.assertFalse(folder.exists())

    def test_keep_protects_branch_and_worktree(self):
        folder = self.merged_branch_with_worktree()
        other = self.merged_branch_with_worktree("feat-b", "feat-a")
        run(self.work, "worktree", "remove", str(other))
        code, out = self.reload("--keep", "feat-a", "--keep", "feat-b")
        self.assertEqual(code, 0, out)
        self.assertTrue(folder.exists())
        self.assertTrue(self.branch_exists("feat-a"))
        self.assertTrue(self.branch_exists("feat-b"))
        self.assertIn("listed in --keep", out)
        code, out = self.reload("--keep", "feat-b")
        self.assertFalse(folder.exists(), out)
        self.assertFalse(self.branch_exists("feat-a"))
        self.assertTrue(self.branch_exists("feat-b"))

    def test_dry_run_changes_nothing(self):
        folder = self.merged_branch_with_worktree()
        before = [run(self.work, "branch", "--list"), run(self.work, "worktree", "list"), run(self.work, "rev-parse", "main")]
        code, out = self.reload("--dry-run")
        after = [run(self.work, "branch", "--list"), run(self.work, "worktree", "list"), run(self.work, "rev-parse", "main")]
        self.assertEqual(code, 0, out)
        self.assertEqual(before, after)
        self.assertTrue(folder.exists())
        self.assertIn("would remove worktree", out)
        self.assertIn("would delete branch feat-a", out)
        self.assertIn("would fast-forward main", out)

    def test_dry_run_does_not_plan_deletions_requiring_an_impossible_fast_forward(self):
        run(self.work, "checkout", "-q", "-b", "completed")
        commit_file(self.work, "completed.txt", "already upstream\n", "completed work")
        run(self.work, "push", "-q", "origin", "completed:main")
        run(self.work, "checkout", "-q", "main")
        commit_file(self.work, "local.txt", "not on origin\n", "unpublished local main work")
        code, out = self.reload("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("main not fast-forwarded: the local branch is not an ancestor", out)
        self.assertNotIn("would fast-forward main", out)
        self.assertNotIn("would delete branch completed", out)
        self.assertTrue(self.branch_exists("completed"))

    def test_dry_run_does_not_plan_a_switch_to_a_retained_default_worktree(self):
        run(self.work, "checkout", "-q", "-b", "completed")
        commit_file(self.work, "completed.txt", "already upstream\n", "completed work")
        run(self.work, "push", "-q", "origin", "completed:main")
        default_checkout = self.base / "locked default"
        run(self.work, "worktree", "add", "-q", str(default_checkout), "main")
        run(self.work, "worktree", "lock", str(default_checkout))
        code, out = self.reload("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("main checkout stays on completed: main is checked out in a retained worktree", out)
        self.assertNotIn("would switch", out)
        self.assertNotIn("would fast-forward main", out)
        self.assertNotIn("would delete branch completed", out)
        self.assertTrue(default_checkout.exists())
        self.assertTrue(self.branch_exists("completed"))

    def test_default_branch_is_fast_forwarded(self):
        commit_file(self.other, "b.txt", "new\n", "advance origin")
        run(self.other, "push", "-q", "origin", "main")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertEqual(run(self.work, "rev-parse", "main"), run(self.other, "rev-parse", "main"))
        self.assertIn("fast-forwarded main", out)

    def test_default_branch_not_checked_out_is_moved_with_nonforced_local_fetch(self):
        run(self.work, "checkout", "-q", "-b", "wip")
        commit_file(self.work, "wip.txt", "unfinished\n", "wip")
        commit_file(self.other, "b.txt", "new\n", "advance origin")
        run(self.other, "push", "-q", "origin", "main")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertEqual(run(self.work, "rev-parse", "main"), run(self.other, "rev-parse", "main"))
        self.assertEqual(run(self.work, "rev-parse", "--abbrev-ref", "HEAD"), "wip")
        self.assertIn("moved main", out)

    def test_native_fetch_refuses_new_worktree_at_mutation_boundary(self):
        old = run(self.work, "rev-parse", "main")
        run(self.work, "checkout", "-q", "-b", "wip")
        commit_file(self.work, "wip.txt", "unfinished\n", "wip")
        commit_file(self.other, "b.txt", "new\n", "advance origin")
        run(self.other, "push", "-q", "origin", "main")
        new_checkout = self.base / "new default checkout"
        real_git = reload.git
        attempts = []

        def checkout_concurrently(cwd, *args, **kwargs):
            if kwargs.get("local_only"):
                attempts.append(args)
                run(self.work, "worktree", "add", "-q", str(new_checkout), "main")
            return real_git(cwd, *args, **kwargs)

        with mock.patch.object(reload, "git", side_effect=checkout_concurrently):
            code, out = self.reload()
        self.assertEqual(len(attempts), 1, out)
        self.assertEqual(code, 1, out)
        self.assertIn("could not move main", out)
        self.assertEqual(run(new_checkout, "rev-parse", "HEAD"), old)
        self.assertEqual(run(new_checkout, "status", "--porcelain"), "")
        self.assertFalse((new_checkout / "b.txt").exists())
        self.assertEqual(run(self.work, "rev-parse", "--abbrev-ref", "HEAD"), "wip")

    def test_local_fetch_pins_verified_commit_and_leaves_existing_fetch_head(self):
        run(self.work, "checkout", "-q", "-b", "wip")
        commit_file(self.work, "wip.txt", "unfinished\n", "wip")
        newer = run(self.work, "rev-parse", "HEAD")
        commit_file(self.other, "b.txt", "new\n", "advance origin")
        observed = run(self.other, "rev-parse", "HEAD")
        run(self.other, "push", "-q", "origin", "main")
        real_git = reload.git
        original_fetch_head = []

        def change_tracking_ref(cwd, *args, **kwargs):
            if kwargs.get("local_only"):
                original_fetch_head.append((self.work / ".git" / "FETCH_HEAD").read_bytes())
                self.assertEqual(args[-1], f"{observed}:refs/heads/main")
                run(self.work, "update-ref", "refs/remotes/origin/main", newer)
            return real_git(cwd, *args, **kwargs)

        with mock.patch.object(reload, "git", side_effect=change_tracking_ref):
            code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(original_fetch_head), 1)
        self.assertEqual((self.work / ".git" / "FETCH_HEAD").read_bytes(), original_fetch_head[0])
        self.assertEqual(run(self.work, "rev-parse", "main"), observed)
        self.assertEqual(run(self.work, "rev-parse", "origin/main"), newer)
        self.assertIn("origin/main changed during the operation", out)

    def test_git_environment_cannot_redirect_reload_to_another_clone(self):
        redirected = self.base / "redirected"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(redirected)], check=True)
        old = run(redirected, "rev-parse", "HEAD")
        commit_file(self.other, "b.txt", "new\n", "advance origin")
        expected = run(self.other, "rev-parse", "HEAD")
        run(self.other, "push", "-q", "origin", "main")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(redirected / ".git"), "GIT_WORK_TREE": str(redirected)}):
            code, out = self.reload(str(self.work))
        self.assertEqual(code, 0, out)
        self.assertEqual(run(self.work, "rev-parse", "HEAD"), expected)
        self.assertEqual(run(redirected, "rev-parse", "HEAD"), old)
        self.assertFalse((redirected / "b.txt").exists())

    def test_separate_git_dir_nested_in_other_repo_updates_explicit_worktree_only(self):
        checkout = self.base / "separate checkout"
        metadata = self.work / "nested git metadata"
        subprocess.run(["git", "clone", "-q", "--separate-git-dir", str(metadata), str(self.origin),
                        str(checkout)], check=True)
        old = run(self.work, "rev-parse", "HEAD")
        commit_file(self.other, "b.txt", "new\n", "advance origin")
        expected = run(self.other, "rev-parse", "HEAD")
        run(self.other, "push", "-q", "origin", "main")
        code, out = self.reload(str(checkout))
        self.assertEqual(code, 0, out)
        self.assertEqual(run(checkout, "rev-parse", "HEAD"), expected)
        self.assertEqual((checkout / "b.txt").read_text(encoding="utf-8"), "new\n")
        self.assertEqual(run(self.work, "rev-parse", "HEAD"), old)
        self.assertFalse((self.work / "b.txt").exists())

    def test_bare_repository_target_is_rejected(self):
        code, out = self.reload(str(self.origin))
        self.assertEqual(code, 1, out)
        self.assertIn("could not verify the main Git worktree", out)

    def test_main_checkout_on_a_merged_branch_switches_to_default_and_deletes_it(self):
        run(self.work, "checkout", "-q", "-b", "done")
        commit_file(self.work, "done.txt", "x\n", "done")
        run(self.work, "push", "-q", "origin", "done:main")
        code, out = self.reload()
        self.assertEqual(code, 0, out)
        self.assertEqual(run(self.work, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertFalse(self.branch_exists("done"), out)

    def test_proven_merged_accepts_a_matching_pull_request_head_and_rejects_others(self):
        run(self.work, "checkout", "-q", "-b", "pr")
        commit_file(self.work, "pr.txt", "x\n", "pr work")
        tip = run(self.work, "rev-parse", "pr")
        base = "refs/remotes/origin/main"
        self.assertIn("pull request", reload.proven_merged(self.work, "pr", base, lambda *args: {tip}))
        self.assertIsNone(reload.proven_merged(self.work, "pr", base, lambda *args: {"0" * 40}))
        self.assertIsNone(reload.proven_merged(self.work, "pr", base, lambda *args: None))

    def test_gh_requires_a_merge_to_the_default_branch_of_the_origin(self):
        tip = "a" * 40
        merge = {"oid": "b" * 40}
        base = "refs/remotes/origin/release/main"
        origin = "git@github.com:Owner/Project.git"
        responses = [
            ({"baseRefName": "staging", "state": "MERGED", "headRefOid": tip, "mergeCommit": merge}, True, set()),
            ({"baseRefName": "release/main", "state": "OPEN", "headRefOid": tip, "mergeCommit": merge}, True, set()),
            ({"baseRefName": "release/main", "state": "MERGED", "headRefOid": tip, "mergeCommit": None}, True, set()),
            ({"baseRefName": "release/main", "state": "MERGED", "headRefOid": tip, "mergeCommit": merge}, False, set()),
            ({"baseRefName": "release/main", "state": "MERGED", "headRefOid": tip, "mergeCommit": merge}, True, {tip}),
        ]
        with mock.patch.object(reload, "first", return_value=origin), mock.patch.object(reload.shutil, "which", return_value="gh"):
            for response, reachable, expected in responses:
                with self.subTest(response=response, reachable=reachable), mock.patch.object(reload.subprocess, "run") as gh, \
                        mock.patch.object(reload, "git", return_value=(reachable, [], "")) as git:
                    gh.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps([response]))
                    heads = reload.merged_pull_request_heads(self.work, "feature", base)
                    self.assertEqual(heads, expected)
                    args = gh.call_args.args[0]
                    self.assertEqual(args[args.index("--repo") + 1], "github.com/Owner/Project")
                    self.assertEqual(args[args.index("--base") + 1], "release/main")
                    if response == responses[-1][0]:
                        git.assert_called_once_with(self.work, "merge-base", "--is-ancestor", merge["oid"], base)
                    else:
                        git.assert_not_called()

    def test_gh_never_uses_an_origin_on_a_lookalike_host(self):
        for origin in ("https://notgithub.com/Owner/Project.git", "https://github.com@wrong.example/Owner/Project"):
            with self.subTest(origin=origin), mock.patch.object(reload, "first", return_value=origin), \
                    mock.patch.object(reload.shutil, "which", return_value="gh"), mock.patch.object(reload.subprocess, "run") as gh:
                self.assertIsNone(reload.merged_pull_request_heads(self.work, "feature", "refs/remotes/origin/main"))
                gh.assert_not_called()

    def test_gh_is_not_asked_when_origin_is_not_github(self):
        self.assertIsNone(reload.merged_pull_request_heads(self.work, "anything", "refs/remotes/origin/main"))


if __name__ == "__main__":
    unittest.main()
