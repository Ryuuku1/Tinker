"""Offline checks for external-worker acceptance evidence and Git command semantics.

These checks do not execute worker CLIs or attest that a model follows the policy.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RAW_DIFF = ("--no-ext-diff", "--no-textconv", "--no-color", "--no-relative", "--ignore-submodules=none")


class PolicyConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.policy = (ROOT / "policies/external-workers.md").read_text(encoding="utf-8")

    def test_all_hosts_share_observed_native_exit_requirement(self):
        flat = " ".join(self.policy.split())
        common = flat.split("## Success and failure", 1)[1].split("## Ownership and git", 1)[0]
        for requirement in ("observed native exit status of `0`", "no timeout",
                            "Nonzero, unknown or unavailable exit status",
                            "Exit zero alone is insufficient", "complete handoff",
                            "`turn.completed` event", "`turn.failed` event"):
            self.assertIn(requirement, common)
        claude, agy = flat.split("## Claude Code", 1)[1].split("## Antigravity", 1)
        for host in (claude, agy):
            self.assertIn("[native exit and evidence checks](#success-and-failure)", host)
        self.assertIn("`is_error=false`", claude)
        self.assertIn("`SUCCESS`", agy)
        self.assertIn('no "soft-denying"', agy)
        self.assertNotIn("Never trust an exit code", flat)
        self.assertIn("Use `run_in_background` only if the host exposes the actual worker process", flat)
        self.assertIn("native foreground execution", flat)
        self.assertIn("Do not assume those Windows commands exist on other platforms", flat)
        self.assertIn("Keep the worker's Outcome partial", agy)
        self.assertIn("common native exit, artifact, process completion, worktree identity and scope", agy)

    def test_implementation_checks_immutable_base_and_scoped_inventory(self):
        flat = " ".join(self.policy.split())
        before = flat.split("## Before accepting", 1)[1].split("## Out of scope", 1)[0]
        for requirement in ('rev-parse --verify "HEAD^{commit}"', "equal the recorded `<base-oid>` exactly",
                            "rev-parse --show-toplevel", "rev-parse --absolute-git-dir",
                            "rev-parse --path-format=absolute --git-common-dir",
                            "diff --cached --quiet",
                            "status --porcelain=v1 -z --untracked-files=all --ignore-submodules=none",
                            "ls-files -v -z", "diff --cached --name-status -z --no-renames",
                            "both endpoints of any rename", "diff --cached --binary", "<base-oid> --"):
            self.assertIn(requirement, before)
        self.assertNotIn("rev-list --count <base>..HEAD", flat)
        self.assertIn('worktree add <worktree> -b <branch> <base-oid>', flat)
        self.assertIn("fresh, unused `<run>` prefix", flat)
        for requirement in ("For every Lead Git invocation", "repository-context overrides removed",
                            "git rev-parse --local-env-vars", "GIT_INDEX_FILE", "GIT_CONFIG_COUNT",
                            "GIT_CONFIG_KEY_*", "GIT_CONFIG_VALUE_*", "GIT_NO_REPLACE_OBJECTS=1",
                            "to resolve to the intended `<worktree>` path",
                            "never record an unexpected root as the baseline"):
            self.assertIn(requirement, flat)
        diff_commands = re.findall(r"`git -C <worktree> diff [^`]+`", before)
        self.assertEqual(len(diff_commands), 4)
        for command in diff_commands:
            for flag in RAW_DIFF:
                self.assertIn(flag, command)
        for command in diff_commands[-2:]:
            self.assertIn("--src-prefix=a/ --dst-prefix=b/", command)
        agy = flat.split("## Antigravity", 1)[1]
        self.assertIn("complete scope checks in [before accepting](#before-accepting)", agy)


@unittest.skipUnless(shutil.which("git"), "git is not on PATH")
class NativeGitControlTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name) / "product"
        self.repo.mkdir()
        self.worktree = Path(directory.name) / "worker"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
                        GIT_TERMINAL_PROMPT="0")
        self.git("init", "-q", cwd=self.repo)
        self.git("config", "core.autocrlf", "false", cwd=self.repo)
        (self.repo / "cfg.py").write_text("mode = 'legacy'\n", encoding="utf-8")
        (self.repo / "old.txt").write_text("rename source\n", encoding="utf-8")
        self.git("add", "cfg.py", "old.txt", cwd=self.repo)
        self.git("commit", "-qm", "ancestor", cwd=self.repo)
        self.ancestor = self.oid(cwd=self.repo)
        (self.repo / "cfg.py").write_text("mode = 'current'\n", encoding="utf-8")
        self.git("add", "cfg.py", cwd=self.repo)
        self.git("commit", "-qm", "dispatch base", cwd=self.repo)
        self.base = self.oid(cwd=self.repo)
        self.git("worktree", "add", "-q", "-b", "worker", str(self.worktree), self.base, cwd=self.repo)

    def git(self, *args, cwd=None, check=True):
        return subprocess.run(["git", "-C", str(cwd or self.worktree), *args],
                              env=self.env, capture_output=True, check=check)

    def oid(self, cwd=None):
        return self.git("rev-parse", "--verify", "HEAD^{commit}", cwd=cwd).stdout.decode().strip()

    def index_status(self):
        return self.git("diff", "--cached", "--quiet", *RAW_DIFF, "HEAD", "--",
                        check=False).returncode

    def test_zero_ahead_is_not_exact_dispatch_head(self):
        root = self.git("rev-parse", "--show-toplevel").stdout.decode().strip()
        self.assertEqual(Path(root).resolve(), self.worktree.resolve())
        worker_git = self.git("rev-parse", "--absolute-git-dir").stdout.strip()
        main_git = self.git("rev-parse", "--absolute-git-dir", cwd=self.repo).stdout.strip()
        self.assertNotEqual(worker_git, main_git)
        worker_common = self.git("rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        main_common = self.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=self.repo).stdout.strip()
        self.assertEqual(worker_common, main_common)
        self.assertEqual(self.oid(), self.base)
        self.assertEqual(self.index_status(), 0)
        self.assertEqual(self.git("rev-list", "--count", f"{self.base}..HEAD").stdout.strip(), b"0")
        # A detached ancestor has no extra commits and a clean index, but is not the dispatch commit.
        self.git("switch", "--detach", self.ancestor)
        self.assertEqual(self.git("rev-list", "--count", f"{self.base}..HEAD").stdout.strip(), b"0")
        self.assertEqual(self.index_status(), 0)
        self.assertEqual(self.oid(), self.ancestor)
        self.assertNotEqual(self.oid(), self.base)

    def test_clean_index_and_complete_path_inventory(self):
        self.assertEqual(self.index_status(), 0)
        (self.worktree / "old.txt").rename(self.worktree / "new name.txt")
        (self.worktree / "nested").mkdir()
        (self.worktree / "nested" / "unexpected.txt").write_text("unexpected\n", encoding="utf-8")
        args = ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none")
        inventory = set(self.git(*args).stdout.split(b"\0"))
        self.assertIn(b" D old.txt", inventory)
        self.assertIn(b"?? new name.txt", inventory)
        self.assertIn(b"?? nested/unexpected.txt", inventory)
        self.assertEqual(self.index_status(), 0)
        self.git("add", "-A")
        # This is now a staged worker change if observed before the Lead's add-A.
        self.assertEqual(self.index_status(), 1)
        fields = self.git("diff", "--cached", "--name-status", "-z", "--no-renames",
                          *RAW_DIFF, self.base, "--").stdout.split(b"\0")
        self.assertEqual(set(zip(fields[0::2], fields[1::2])),
                         {(b"D", b"old.txt"), (b"A", b"new name.txt"), (b"A", b"nested/unexpected.txt")})

    def test_context_override_and_raw_diff_controls(self):
        main_git = self.git("rev-parse", "--absolute-git-dir", cwd=self.repo).stdout.decode().strip()
        redirected = subprocess.run(
            ["git", "-C", str(self.worktree), "rev-parse", "--show-toplevel"],
            env=dict(self.env, GIT_DIR=main_git, GIT_WORK_TREE=str(self.repo)),
            capture_output=True, check=True).stdout.decode().strip()
        self.assertEqual(Path(redirected).resolve(), self.repo.resolve())
        normal = self.git("rev-parse", "--show-toplevel").stdout.decode().strip()
        self.assertEqual(Path(normal).resolve(), self.worktree.resolve())

        # These fixture settings are intentionally non-default. The acceptance
        # diff must not execute either helper or alter the patch's path prefixes.
        helper = "tinker-fixture-helper-does-not-exist"
        for key, value in (("diff.external", helper), ("diff.trustExitCode", "true"),
                           ("diff.fixture.textconv", helper), ("color.diff", "always"),
                           ("diff.noprefix", "true"), ("diff.relative", "true")):
            self.git("config", key, value)
        (self.worktree / ".gitattributes").write_text("cfg.py diff=fixture\n", encoding="utf-8")
        (self.worktree / "cfg.py").write_text("mode = 'changed'\n", encoding="utf-8")
        self.git("add", "cfg.py")
        self.assertEqual(self.index_status(), 1)
        args = ("diff", "--cached", *RAW_DIFF, "--src-prefix=a/", "--dst-prefix=b/", self.base, "--")
        review = self.git(*args).stdout
        exported = self.git("diff", "--cached", "--binary", *RAW_DIFF,
                            "--src-prefix=a/", "--dst-prefix=b/", self.base, "--").stdout
        for data in (review, exported):
            self.assertIn(b"diff --git a/cfg.py b/cfg.py", data)
            self.assertIn(b"+mode = 'changed'", data)
            self.assertNotIn(b"\x1b[", data)

    def test_index_flags_expose_paths_omitted_from_status(self):
        self.git("update-index", "--assume-unchanged", "cfg.py")
        (self.worktree / "cfg.py").write_text("mode = 'changed'\n", encoding="utf-8")
        self.assertEqual(self.git("status", "--porcelain=v1", "-z", "--untracked-files=all",
                                  "--ignore-submodules=none").stdout, b"")
        self.assertIn(b"h cfg.py", self.git("ls-files", "-v", "-z").stdout.split(b"\0"))
        self.git("update-index", "--no-assume-unchanged", "cfg.py")
        self.git("update-index", "--skip-worktree", "old.txt")
        self.assertIn(b"S old.txt", self.git("ls-files", "-v", "-z").stdout.split(b"\0"))


if __name__ == "__main__":
    unittest.main()
