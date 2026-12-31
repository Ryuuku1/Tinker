import contextlib
import errno
import inspect
import io
import json
import os
import shlex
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
import tinker_runtime  # noqa: E402
import update  # noqa: E402


def legacy_directory_access_denied(error, path, platform):
    """Recognize the Windows CRT's refusal to open this real directory."""
    if (platform != "nt" or not isinstance(error, PermissionError)
            or error.errno != errno.EACCES or error.filename is None or Path(error.filename) != path):
        return False
    entry = path.lstat()
    return stat.S_ISDIR(entry.st_mode) and not bool(getattr(entry, "st_file_attributes", 0) & 0x400)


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


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        origin = base / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        self.root = base / "tinker"
        self.other = base / "other"
        for clone in (self.root, self.other):
            subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True, capture_output=True)
            identify(clone)
        run(self.root, "checkout", "-q", "-B", "main")
        commit_file(self.root, "a.txt", "one\n", "initial")
        run(self.root, "push", "-q", "-u", "origin", "main")
        run(self.root, "remote", "set-head", "origin", "main")
        run(self.other, "pull", "-q", "origin", "main")
        run(self.other, "checkout", "-q", "main")
        self.home = base / "home"
        self.home.mkdir()
        self.runs = []

    def upstream(self, count=1):
        for index in range(count):
            commit_file(self.other, f"new{index}.txt", "x\n", f"upstream change {index}")
        run(self.other, "push", "-q", "origin", "main")

    def install(self, instance="", root=None, apps=("claude",), digest="old", shape="ours"):
        folder = self.home / (f".tinker-{instance}" if instance else ".tinker")
        folder.mkdir()
        records = {"apps": {a: {} for a in apps}, "files": {}} if shape == "ours" else {"Claude": {"source": "x"}}
        (folder / "apps.json").write_text(json.dumps(records), encoding="utf-8")
        config = {"root": str(root or self.root), "python": sys.executable,
                  "hosts": {a: {"charter_sha256": digest, "version": "1"} for a in apps}}
        (folder / "config.json").write_text(json.dumps(config), encoding="utf-8")
        return folder

    def update(self, **kwargs):
        lines = []

        def fake_run(command, **_):
            self.runs.append(command)
            return subprocess.CompletedProcess(command, 0)
        code = update.update(self.root, self.home, say=lines.append, run=fake_run, **kwargs)
        return code, "\n".join(lines)

    def record(self):
        return json.loads((self.root / ".tinker" / "update.json").read_text(encoding="utf-8"))

    def head(self):
        return run(self.root, "rev-parse", "HEAD")

    def test_check_records_how_far_behind_and_pulls_nothing(self):
        self.upstream(2)
        before = self.head()
        code, out = self.update(check=True, scheduled=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.head(), before)
        record = self.record()
        self.assertEqual((record["status"], record["behind"], record["default"]), ("behind", 2, "main"))
        self.assertIn("2 new commits on origin/main", out)
        self.assertEqual(record["scheduled_at"], record["checked"])
        self.assertEqual(self.runs, [])

    def test_fast_forward_never_autostashes_an_edit_after_the_clean_check(self):
        self.install()
        path = self.root / "a.txt"
        original = path.read_bytes()
        before = self.head()
        stashes = run(self.root, "stash", "list")
        run(self.root, "config", "merge.autostash", "true")
        commit_file(self.other, "a.txt", "upstream change\n", "upstream changes same file")
        run(self.other, "push", "-q", "origin", "main")
        late_edit = b"late local conflicting edit\n"
        real_git = update.git
        attempts = []

        def write_before_merge(cwd, *args, **kwargs):
            if "merge" in args and "--ff-only" in args:
                attempts.append(args)
                # Deterministic drift after every earlier clean check, not a timing race.
                path.write_bytes(late_edit)
            return real_git(cwd, *args, **kwargs)

        with mock.patch.object(update, "git", side_effect=write_before_merge):
            code, out = self.update()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.head(), before, out)
        self.assertEqual(path.read_bytes(), late_edit)
        self.assertEqual(run(self.root, "stash", "list"), stashes)
        self.assertEqual(code, 1, out)
        self.assertIn("fast-forward failed", out)
        self.assertEqual(self.record()["status"], "blocked")
        self.assertEqual(self.runs, [])
        self.assertIn("--no-autostash", attempts[0])

        # Clean control: the same configured repository can still fast-forward.
        path.write_bytes(original)
        code, out = self.update()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), run(self.root, "rev-parse", "origin/main"))
        self.assertEqual(path.read_text(encoding="utf-8"), "upstream change\n")
        self.assertEqual(run(self.root, "stash", "list"), stashes)
        self.assertEqual(self.record()["status"], "updated")
        self.assertTrue(self.runs, "the current installation is reinstalled after the clean update")

    def test_a_manual_run_keeps_the_scheduled_time(self):
        self.update(check=True, scheduled=True)
        scheduled = self.record()["scheduled_at"]
        self.update(check=True)
        self.assertEqual(self.record()["scheduled_at"], scheduled)

    def test_update_fast_forwards_and_reinstalls_each_installation_from_this_checkout(self):
        self.install()
        self.install("personal", apps=("claude", "codex", "antigravity"))
        self.install("work", root=self.other)  # another checkout's installation
        self.install("org", shape="theirs")  # another edition's records
        self.upstream()
        code, out = self.update()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), run(self.root, "rev-parse", "origin/main"))
        self.assertIn("upstream change 0", out)
        installs = [(c[c.index("--app") + 1], c[c.index("--instance") + 1] if "--instance" in c else "") for c in self.runs]
        self.assertEqual(sorted(installs), [("all", "personal"), ("claude", "")])
        self.assertTrue(all(c[1].endswith("install_apps.py") and "--python" in c and str(self.home) in c for c in self.runs))
        record = self.record()
        self.assertEqual((record["status"], record["behind"]), ("updated", 0))

    def test_nothing_pulled_reinstalls_only_a_stale_app(self):
        current = tinker_runtime.charter_digest(self.root)
        folder = self.install(apps=("claude", "codex"), digest=current)
        config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        config["hosts"]["codex"]["charter_sha256"] = "old"
        (folder / "config.json").write_text(json.dumps(config), encoding="utf-8")
        code, out = self.update()
        self.assertEqual(code, 0, out)
        self.assertEqual([c[c.index("--app") + 1] for c in self.runs], ["codex"])

    def test_legacy_no_pull_retries_only_recorded_unverified_apps_from_each_installation(self):
        digest = tinker_runtime.charter_digest(self.root)
        version = "0.3.2"
        matching = {"version": version, "registered": True}
        older = {"version": "0.3.1", "registered": True}
        inactive = {"version": version, "registered": False}
        legacy = {"root": str(self.root), "version": version, "charter_sha256": digest, "python": sys.executable}
        snapshots = {}
        for instance, apps in (
            ("", {"claude": matching, "codex": older, "antigravity": inactive}),
            ("personal", {"claude": older, "antigravity": matching}),
        ):
            folder = self.install(instance=instance, apps=tuple(apps), digest=digest)
            (folder / "config.json").write_text(json.dumps(legacy), encoding="utf-8")
            (folder / "apps.json").write_text(json.dumps({"apps": apps, "files": {}}), encoding="utf-8")
            for path in (folder / "config.json", folder / "apps.json"):
                snapshots[path] = path.read_bytes()
        orphan = self.install(instance="orphan", digest=digest)
        (orphan / "config.json").write_text(json.dumps(legacy), encoding="utf-8")
        (orphan / "apps.json").unlink()
        self.install(instance="foreign", shape="theirs", digest=digest)
        self.install(instance="modern", apps=("claude", "codex"), digest=digest)
        # --home may not be the runtime's home, nor its currently selected instance.
        with mock.patch.object(tinker_runtime, "state_dir", side_effect=AssertionError("use the selected installation's records")):
            installations = {found["instance"]: found for found in update.installations(self.home, self.root)}
            self.assertEqual(set(installations), {"", "personal", "modern"})
            self.assertEqual(update.stale_apps(installations[""], self.root), ["codex", "antigravity"])
            self.assertEqual(update.stale_apps(installations["personal"], self.root), ["claude"])
            self.assertEqual(update.stale_apps(installations["modern"], self.root), [])
            for records in ({}, None, "malformed"):
                found = dict(installations[""], app_records=records)
                self.assertEqual(update.stale_apps(found, self.root), ["claude", "codex", "antigravity"])
            self.assertEqual(update.stale_apps(dict(installations["modern"], app_records=None), self.root), [])
            code, out = self.update(dry_run=True, packages=False)
        self.assertEqual(code, 0, out)
        planned = [line.strip() for line in out.splitlines() if "would reinstall " in line]
        self.assertEqual(len(planned), 3, out)
        self.assertEqual({line.rsplit("--app ", 1)[-1] for line in planned if "default installation:" in line},
                         {"codex", "antigravity"}, out)
        self.assertTrue(any("would reinstall --instance personal:" in line and line.endswith("--app claude")
                            for line in planned), out)
        self.assertEqual(self.runs, [])
        self.assertFalse((orphan / "apps.json").exists())
        self.assertEqual({path: path.read_bytes() for path in snapshots}, snapshots)

    def test_mixed_activated_and_rendered_apps_are_retried(self):
        folder = self.install(apps=("claude", "codex"), digest=tinker_runtime.charter_digest(self.root))
        config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        del config["hosts"]["codex"]
        (folder / "config.json").write_text(json.dumps(config), encoding="utf-8")
        code, out = self.update()
        self.assertEqual(code, 0, out)
        self.assertEqual([c[c.index("--app") + 1] for c in self.runs], ["codex"])

    def test_uninstalled_host_is_not_recreated_from_stale_config(self):
        folder = self.install(apps=("claude", "codex"), digest="old")
        records = json.loads((folder / "apps.json").read_text(encoding="utf-8"))
        del records["apps"]["codex"]
        (folder / "apps.json").write_text(json.dumps(records), encoding="utf-8")
        self.upstream()
        code, out = self.update()
        self.assertEqual(code, 0, out)
        self.assertEqual([c[c.index("--app") + 1] for c in self.runs], ["claude"])

    def test_current_installations_are_left_alone(self):
        self.install(digest=tinker_runtime.charter_digest(self.root))
        code, out = self.update()
        self.assertEqual((code, self.runs), (0, []))
        self.assertIn("current", out)
        self.assertEqual(self.record()["status"], "current")

    def skill_bundle(self, source="reviewed/skills"):
        skills = self.home / ".agents" / "skills"
        for name in ("sharp-edges", "impeccable"):
            (skills / name).mkdir(parents=True)
            (skills / name / "SKILL.md").touch()

        def lock(path, repo):
            path.write_text(json.dumps({"skills": {"sharp-edges": {"source": repo}}}), encoding="utf-8")
        lock(self.root / "skills-lock.json", "reviewed/skills")
        lock(skills.parent / ".skill-lock.json", source)

    def test_packages_refresh_once_even_when_current(self):
        self.skill_bundle()
        digest = tinker_runtime.charter_digest(self.root)
        self.install(digest=digest)
        self.install("personal", digest=digest)
        self.install("other", root=self.other, apps=("codex",))
        with mock.patch.object(Path, "home", return_value=self.home):
            self.assertEqual(self.update(check=True)[0], 0)
            self.assertEqual(self.update(packages=False)[0], 0)
            code, out = self.update(dry_run=True)
            self.assertEqual((code, self.runs), (0, []))
            self.assertIn("--skills", out)
            code, out = self.update()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.runs), 1)
        self.assertTrue(self.runs[0][1].endswith("install_apps.py"))
        self.assertEqual(self.runs[0][-3:], ["--app", "claude", "--skills"])

    def test_package_from_another_source_is_left_alone(self):
        self.skill_bundle(source="different/skills")
        self.install(digest=tinker_runtime.charter_digest(self.root))
        with mock.patch.object(Path, "home", return_value=self.home):
            code, out = self.update()
        self.assertEqual((code, self.runs), (0, []))
        self.assertIn("skipping skills", out)

    def test_reinstall_preserves_schedule_without_setting_a_new_interval(self):
        self.install()
        self.assertEqual(self.update()[0], 0)
        self.assertIn("--keep-schedule", self.runs[0])
        self.assertNotIn("--update-check-hours", self.runs[0])

    def test_enrollment_survives_new_skill_and_limits_hosts(self):
        self.skill_bundle()
        folder = self.install(apps=("claude", "codex"), digest=tinker_runtime.charter_digest(self.root))
        (folder / "skills.json").write_text(json.dumps({"root": str(self.root), "apps": ["codex"]}))
        lock = self.root / "skills-lock.json"
        data = json.loads(lock.read_text())
        data["skills"]["new"] = {"source": "reviewed/new"}
        lock.write_text(json.dumps(data))
        with mock.patch.object(Path, "home", return_value=self.home):
            self.assertEqual(self.update()[0], 0)
            self.assertEqual([cmd[-3:] for cmd in self.runs], [["--app", "codex", "--skills"]])
            self.update(check=True)
        self.assertEqual(self.record()["skills"]["status"], "updated")
        self.assertIn("codex", self.record()["skills"]["apps"])

    def test_package_failure_is_recorded(self):
        self.skill_bundle()
        self.install(digest=tinker_runtime.charter_digest(self.root))
        with mock.patch.object(Path, "home", return_value=self.home):
            code = update.update(self.root, self.home, say=lambda _: None,
                                 run=lambda cmd, **_: subprocess.CompletedProcess(cmd, 3))
        self.assertEqual(code, 1)
        self.assertIn("--skills", self.record()["detail"])
        self.assertEqual(self.record()["skills"]["status"], "failed")

    def test_a_failed_reinstall_is_an_error(self):
        self.install()
        self.upstream()
        code = update.update(self.root, self.home, say=lambda _: None,
                             run=lambda command, **_: subprocess.CompletedProcess(command, 3))
        self.assertEqual(code, 1)
        self.assertEqual(self.record()["status"], "error")
        self.assertIn("installer exit 3", self.record()["detail"])

    def test_dry_run_changes_and_records_nothing(self):
        self.install()
        self.upstream()
        before = self.head()
        code, out = self.update(dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.head(), before)
        self.assertIn("would fast-forward main", out)
        self.assertIn("would reinstall the default installation", out)
        self.assertEqual(self.runs, [])
        self.assertFalse((self.root / ".tinker" / "update.json").exists())

    def test_blocked_on_another_branch_with_local_commits_or_dirty_files(self):
        self.upstream()
        run(self.root, "checkout", "-q", "-b", "feature")
        code, out = self.update()
        self.assertEqual(code, 1)
        self.assertIn("on branch feature, not main", out)
        run(self.root, "checkout", "-q", "main")
        Path(self.root, "a.txt").write_text("changed\n", encoding="utf-8")
        code, out = self.update()
        self.assertIn("1 tracked file with uncommitted changes", out)
        run(self.root, "checkout", "-q", "--", "a.txt")
        commit_file(self.root, "mine.txt", "x\n", "local work")
        before = self.head()
        code, out = self.update()
        self.assertEqual(code, 1)
        self.assertIn("1 local commit", out)
        self.assertEqual(self.head(), before)
        self.assertEqual(self.record()["status"], "blocked")
        self.assertEqual(self.runs, [])

    def test_current_dirty_charter_cannot_be_previewed_or_installed(self):
        charter = self.root / "AGENTS.md"
        commit_file(self.root, charter.name, "# Committed charter\n", "Add charter")
        run(self.root, "push", "-q", "origin", "main")
        self.install(digest=tinker_runtime.charter_digest(self.root))
        charter.write_text("# Uncommitted draft\n", encoding="utf-8")
        before = self.head()
        self.assertEqual(self.update(check=True, packages=False)[0], 0)
        checked = self.record()
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                code, out = self.update(dry_run=dry_run, packages=False)
                self.assertEqual((code, self.runs), (1, []), out)
                self.assertIn("1 tracked file with uncommitted changes", out)
                self.assertNotIn("reinstalling", out)
                self.assertNotIn("would reinstall", out)
                self.assertEqual(self.record() if dry_run else self.record()["status"],
                                 checked if dry_run else "blocked")
                self.assertEqual(self.head(), before)
                self.assertEqual(charter.read_text(encoding="utf-8"), "# Uncommitted draft\n")

    def test_ahead_only_default_branch_is_not_installed_as_current(self):
        self.install(digest=tinker_runtime.charter_digest(self.root))
        commit_file(self.root, "AGENTS.md", "# Local charter\n", "Local charter")
        before = self.head()
        code, out = self.update(packages=False)
        self.assertEqual((code, self.runs), (1, []), out)
        self.assertIn("1 local commit that origin/main lacks", out)
        self.assertEqual(self.head(), before)
        self.assertEqual(self.record()["status"], "blocked")

    def test_current_hidden_charter_work_is_not_installed(self):
        charter = self.root / "AGENTS.md"
        commit_file(self.root, charter.name, "# Committed charter\n", "Add charter")
        run(self.root, "push", "-q", "origin", "main")
        self.install(digest=tinker_runtime.charter_digest(self.root))
        charter.write_text("# Hidden local draft\n", encoding="utf-8")
        for flag, reset in (("--assume-unchanged", "--no-assume-unchanged"),
                            ("--skip-worktree", "--no-skip-worktree")):
            with self.subTest(flag=flag):
                run(self.root, "update-index", flag, charter.name)
                try:
                    code, out = self.update(packages=False)
                    self.assertEqual((code, self.runs), (1, []), out)
                    self.assertIn("hidden index flags", out)
                finally:
                    run(self.root, "update-index", reset, charter.name)

    def test_current_local_markdown_is_not_rendered_into_installed_charter(self):
        commit_file(self.root, ".gitignore", "policies/local.md\n", "Ignore a local draft")
        run(self.root, "push", "-q", "origin", "main")
        self.install(digest=tinker_runtime.charter_digest(self.root))
        (self.root / "policies").mkdir()
        for name in ("local.md", "untracked.md"):
            with self.subTest(name=name):
                draft = self.root / "policies" / name
                draft.write_text("# Uncommitted draft\n", encoding="utf-8")
                try:
                    code, out = self.update(packages=False)
                    self.assertEqual((code, self.runs), (1, []), out)
                    self.assertIn(f"untracked installer input: policies/{name}", out)
                    self.assertEqual(self.record()["status"], "blocked")
                    self.assertEqual(draft.read_text(encoding="utf-8"), "# Uncommitted draft\n")
                finally:
                    draft.unlink()

    def test_current_stale_install_allows_ignored_local_state(self):
        commit_file(self.root, ".gitignore", ".tinker/\n*.local\n", "Ignore local artifacts")
        run(self.root, "push", "-q", "origin", "main")
        draft = self.root / "draft.local"
        draft.write_text("local draft\n", encoding="utf-8")
        self.install()
        code, out = self.update(packages=False)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(draft.read_text(encoding="utf-8"), "local draft\n")
        self.assertEqual(self.record()["status"], "updated")

    def test_missing_git_reports_failure_without_raising(self):
        empty = self.root.parent / "empty-path"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            code, out = self.update(dry_run=True, packages=False)
        self.assertEqual(code, 1, out)
        self.assertIn("not the verified root", out)

    def test_inherited_git_location_does_not_update_another_checkout(self):
        decoy = self.root.parent / "decoy"
        run(self.root.parent, "clone", "-q", "--no-hardlinks", str(self.root.parent / "origin.git"), str(decoy))
        before = self.head()
        self.upstream()
        expected = run(self.other, "rev-parse", "HEAD")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy),
                                         "GIT_INDEX_FILE": str(decoy / ".git" / "index")}):
            code, out = self.update(packages=False)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), expected)
        self.assertEqual(run(decoy, "rev-parse", "HEAD"), before)

    def test_update_never_overwrites_ignored_local_artifact(self):
        commit_file(self.other, ".gitignore", "*.local\n", "ignore drafts")
        run(self.other, "push", "-q", "origin", "main")
        self.assertEqual(self.update(packages=False)[0], 0)
        draft = self.root / "draft.local"
        draft.write_text("local draft\n", encoding="utf-8")
        (self.other / "draft.local").write_text("upstream data\n", encoding="utf-8")
        run(self.other, "add", "-f", "draft.local")
        run(self.other, "commit", "-qm", "introduce tracked draft")
        run(self.other, "push", "-q", "origin", "main")
        before = self.head()
        code, out = self.update(packages=False)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.head(), before)
        self.assertEqual(draft.read_text(encoding="utf-8"), "local draft\n")
        self.assertEqual(self.record()["status"], "blocked")

    def test_update_allows_noncolliding_ignored_artifacts(self):
        commit_file(self.other, ".gitignore", "*.local\n", "ignore drafts")
        run(self.other, "push", "-q", "origin", "main")
        self.assertEqual(self.update(packages=False)[0], 0)
        draft = self.root / "draft.local"
        draft.write_text("local draft\n", encoding="utf-8")
        self.upstream()
        code, out = self.update(packages=False)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), run(self.other, "rev-parse", "HEAD"))
        self.assertEqual(draft.read_text(encoding="utf-8"), "local draft\n")

    def assert_hidden_index_blocks_update(self, flag):
        self.upstream()
        before = self.head()
        run(self.root, "update-index", flag, "a.txt")
        (self.root / "a.txt").write_text("hidden local edit\n", encoding="utf-8")
        code, out = self.update(packages=False)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.head(), before)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "hidden local edit\n")

    def test_assume_unchanged_blocks_update(self):
        self.assert_hidden_index_blocks_update("--assume-unchanged")

    def test_skip_worktree_blocks_update(self):
        self.assert_hidden_index_blocks_update("--skip-worktree")

    def test_update_does_not_replace_submodule_with_ignored_artifacts(self):
        module = self.root.parent / "submodule source"
        subprocess.run(["git", "init", "-q", "-b", "main", str(module)], check=True)
        identify(module)
        commit_file(module, ".gitignore", "*.local\n", "ignore drafts")
        commit_file(module, "module.txt", "example\n", "module content")
        run(self.root, "-c", "protocol.file.allow=always", "submodule", "add", str(module), "module")
        run(self.root, "commit", "-qm", "add module")
        run(self.root, "push", "-q", "origin", "main")
        run(self.other, "pull", "-q", "--ff-only")
        run(self.other, "rm", "-q", "-f", "module")
        if (self.other / "module").is_dir():
            (self.other / "module").rmdir()
        commit_file(self.other, "module", "replacement\n", "replace module")
        run(self.other, "push", "-q", "origin", "main")
        artifact = self.root / "module" / "draft.local"
        artifact.write_text("submodule notes\n", encoding="utf-8")
        before = self.head()
        code, out = self.update(packages=False)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.head(), before)
        self.assertEqual(artifact.read_text(encoding="utf-8"), "submodule notes\n")
        self.assertEqual(self.runs, [])

    def test_a_failed_fetch_keeps_the_last_known_count(self):
        self.upstream(3)
        self.update(check=True)
        run(self.root, "remote", "set-url", "origin", str(Path(self.tmp.name) / "missing.git"))
        code, out = self.update(check=True)
        self.assertEqual(code, 1)
        record = self.record()
        self.assertEqual((record["status"], record["behind"]), ("error", 3))
        self.assertIn("fetch failed", out)

    def test_another_running_update_is_skipped(self):
        with update.Lock(self.root) as held:
            self.assertTrue(held.held)
            with update.Lock(self.root) as second:
                self.assertFalse(second.held)
        with update.Lock(self.root) as again:
            self.assertTrue(again.held)

    def test_main_dry_run_fetches_without_leaving_an_update_record_or_marker(self):
        self.upstream()
        before = self.head()
        with mock.patch.object(update, "ROOT", self.root), contextlib.redirect_stdout(io.StringIO()) as out:
            code = update.main(["--dry-run", "--no-packages", "--home", str(self.home)])
        self.assertEqual(code, 0)
        self.assertIn("would fast-forward", out.getvalue())
        self.assertEqual(self.head(), before)
        self.assertEqual(run(self.root, "rev-parse", "origin/main"), run(self.other, "rev-parse", "HEAD"))
        self.assertFalse(update.record_path(self.root).exists())
        guard = self.root / ".tinker" / "update.lock"
        self.assertTrue(guard.is_dir())
        self.assertFalse((guard / "in-progress").exists())

    def test_git_timeout_preserves_marker_and_does_not_retry_the_fetch(self):
        original_run = subprocess.run
        fetches = []

        def timeout_fetch(args, *extra, **kwargs):
            if "fetch" in args:
                fetches.append(args)
                raise subprocess.TimeoutExpired(args, 300)
            return original_run(args, *extra, **kwargs)

        err = io.StringIO()
        with mock.patch.object(update, "ROOT", self.root), mock.patch.object(subprocess, "run", timeout_fetch), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = update.main(["--check"])
        self.assertEqual(code, 1)
        self.assertEqual(len(fetches), 1)
        self.assertIn("timed out", err.getvalue())
        self.assertTrue((self.root / ".tinker" / "update.lock" / "in-progress").is_file())
        self.assertFalse(update.record_path(self.root).exists())

    def test_reload_helper_timeout_preserves_marker_without_changing_standalone_reload(self):
        original_run = subprocess.run
        timed_out = []

        def timeout_native_path(args, *extra, **kwargs):
            if list(args[-2:]) == ["rev-parse", "--show-toplevel"]:
                timed_out.append(args)
                raise subprocess.TimeoutExpired(args, 300)
            return original_run(args, *extra, **kwargs)

        err = io.StringIO()
        with mock.patch.object(update, "ROOT", self.root), mock.patch.object(subprocess, "run", timeout_native_path), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = update.main(["--check"])
            standalone = update.tinker_reload.git_process(self.root, "rev-parse", "--show-toplevel")
        self.assertEqual(len(timed_out), 2)
        self.assertEqual(code, 1)
        self.assertIn("timed out", err.getvalue())
        self.assertTrue((self.root / ".tinker" / "update.lock" / "in-progress").is_file())
        self.assertFalse(update.record_path(self.root).exists())
        self.assertEqual(standalone.returncode, 1)
        self.assertIn(b"timed out", standalone.stderr)


class UpdateLockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "checkout"
        self.root.mkdir()
        self.state = self.root / ".tinker"
        self.guard = self.state / "update.lock"

    def holder(self):
        ready = self.base / "ready"
        child = (
            "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from update import Lock\n"
            "with Lock(sys.argv[2]) as lock:\n"
            "    Path(sys.argv[3]).write_text(str(lock.held),encoding='utf-8')\n"
            "    sys.stdin.read(1)\n"
        )
        proc = subprocess.Popen([sys.executable, "-B", "-c", child, str(ROOT / "scripts"), str(self.root),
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
                self.fail(f"update holder exited before readiness: {proc.communicate(timeout=1)}")
            if time.monotonic() >= deadline:
                self.fail("update holder did not signal readiness")
            time.sleep(0.01)
        self.assertEqual(ready.read_text(encoding="utf-8"), "True")
        return proc

    def test_old_timestamp_never_lets_competing_updaters_enter(self):
        proc = self.holder()
        os.utime(self.guard, (time.time() - 901,) * 2)
        with update.Lock(self.root) as second, update.Lock(self.root) as third:
            self.assertIsNone(proc.poll())
            self.assertFalse(second.held, "an older timestamp must not release a live holder")
            self.assertFalse(third.held)
            self.assertIsNone(second.error)
            self.assertIsNone(third.error)
        proc.communicate(input="x", timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(self.guard.is_dir())
        with update.Lock(self.root) as after:
            self.assertTrue(after.held, after.error)

    def test_killing_holder_releases_native_lock_not_guard(self):
        proc = self.holder()
        before = self.guard.stat()
        proc.kill()
        proc.wait(timeout=10)
        # On Windows the OS can finish closing the dead process's handle asynchronously.
        deadline = time.monotonic() + 10
        while True:
            with update.Lock(self.root) as after:
                self.assertIsNone(after.error)
                if after.held:
                    self.assertFalse(os.get_inheritable(after.fd))
                    current = self.guard.stat()
                    self.assertEqual((current.st_dev, current.st_ino), (before.st_dev, before.st_ino))
                    children = ["lease-v2"] if os.name == "nt" else []
                    self.assertEqual(sorted(p.name for p in self.guard.iterdir()), children)
                    break
            if time.monotonic() >= deadline:
                self.fail("the update lease remained held after process exit")
            time.sleep(0.02)

    def test_legacy_marker_of_any_age_is_preserved_and_update_is_refused(self):
        self.state.mkdir()
        for age in (0, 3600):
            with self.subTest(age=age):
                self.guard.write_bytes(b"legacy marker")
                os.utime(self.guard, (time.time() - age,) * 2)
                with update.Lock(self.root) as lock:
                    self.assertFalse(lock.held)
                    self.assertIn("legacy update marker", lock.error)
                self.assertEqual(self.guard.read_bytes(), b"legacy marker")

    def test_old_exclusive_marker_protocol_cannot_acquire_new_guard(self):
        # Frozen behavior of update.py's old O_EXCL + stale unlink protocol.
        old = (
            "import errno,os,stat,sys,time; from pathlib import Path\n"
            + inspect.getsource(legacy_directory_access_denied) + "\n"
            "path = Path(sys.argv[1]); held = False\n"
            "for _ in range(2):\n"
            "    try:\n"
            "        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))\n"
            "        held = True; break\n"
            "    except FileExistsError:\n"
            "        try:\n"
            "            if time.time() - path.stat().st_mtime < 900: break\n"
            "            path.unlink()\n"
            "        except OSError: break\n"
            "    except PermissionError as exc:\n"
            # The old updater could raise instead of printing Skipped on
            # Windows. Observe the denial without accepting unrelated errors.
            "        if not legacy_directory_access_denied(exc, path, os.name): raise\n"
            "        break\n"
            "print(held)\n"
        )

        def identity(path):
            st = path.lstat()
            return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size, st.st_mtime_ns)

        def snapshot():
            return identity(self.guard), [(p.name, identity(p)) for p in sorted(self.guard.iterdir())]

        def assert_legacy_denied():
            before = snapshot()
            result = subprocess.run([sys.executable, "-B", "-c", old, str(self.guard)],
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "False")
            self.assertEqual(snapshot(), before)

        with update.Lock(self.root) as lock:
            self.assertTrue(lock.held, lock.error)
            assert_legacy_denied()
            os.utime(self.guard, (time.time() - 3600,) * 2)
            assert_legacy_denied()
        assert_legacy_denied()
        self.assertTrue(self.guard.is_dir())

    def test_legacy_directory_denial_is_specific_to_windows_eacces_on_that_directory(self):
        self.guard.mkdir(parents=True)
        expected = PermissionError(errno.EACCES, "fixture", str(self.guard))
        self.assertTrue(legacy_directory_access_denied(expected, self.guard, "nt"))
        for error, platform in (
                (expected, "posix"),
                (PermissionError(errno.EPERM, "fixture", str(self.guard)), "nt"),
                (OSError(errno.EIO, "fixture", str(self.guard)), "nt"),
                (PermissionError(errno.EACCES, "fixture", str(self.state)), "nt"),
                (PermissionError(errno.EACCES, "fixture"), "nt")):
            with self.subTest(error=error, platform=platform):
                self.assertFalse(legacy_directory_access_denied(error, self.guard, platform))
        self.guard.rmdir()
        self.guard.write_bytes(b"fixture")
        self.assertFalse(legacy_directory_access_denied(expected, self.guard, "nt"))

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(update, "ROOT", self.root), mock.patch.object(update, "update") as execute, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = update.main(list(args))
        execute.assert_not_called()
        return code, out.getvalue(), err.getvalue()

    def test_main_skips_check_and_preview_on_native_contention(self):
        self.holder()
        for args in ((), ("--check", "--scheduled"), ("--dry-run",)):
            with self.subTest(args=args):
                code, out, err = self.main(*args)
                self.assertEqual(code, 0)
                self.assertIn("another update of this checkout is running", out)
                self.assertEqual(err, "")
                self.assertFalse((self.state / "update.json").exists())

    def test_main_reports_unavailable_lock_instead_of_skipping(self):
        if os.name == "nt":
            import msvcrt as native
            function = "locking"
        else:
            import fcntl as native
            function = "flock"
        with mock.patch.object(native, function, side_effect=OSError(errno.ENOTSUP, "fixture unavailable")):
            code, out, err = self.main("--check")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("lock unavailable", err)
        self.assertFalse((self.state / "update.json").exists())

    def test_main_does_not_follow_state_links_or_junctions(self):
        unrelated = self.base / "unrelated"
        unrelated.mkdir()
        if os.name == "nt":
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(self.state), str(unrelated)],
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.state.symlink_to(unrelated, target_is_directory=True)
        for arg in ("--check", "--dry-run"):
            with self.subTest(arg=arg):
                code, out, err = self.main(arg)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("real directory", err)
                self.assertEqual(list(unrelated.iterdir()), [])

    def test_main_normal_nonzero_result_removes_marker(self):
        marker = self.guard / "in-progress"

        def normal_failure(*args, **kwargs):
            self.assertTrue(marker.is_file())
            return 1

        with mock.patch.object(update, "ROOT", self.root), mock.patch.object(update, "update", normal_failure):
            self.assertEqual(update.main(["--check"]), 1)
        self.assertTrue(self.guard.is_dir())
        self.assertFalse(marker.exists())

    def test_main_interruption_refuses_new_work_while_orphan_is_live(self):
        ready, release, done = (self.base / name for name in ("started", "release", "done"))
        grandchild = (
            "from pathlib import Path; import sys,time\n"
            "ready,release,done = map(Path,sys.argv[1:]); ready.touch()\n"
            "deadline = time.monotonic() + 20\n"
            "while not release.exists() and time.monotonic() < deadline: time.sleep(0.01)\n"
            "done.touch()\n"
        )
        child = (
            "import subprocess,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); import update\n"
            "update.ROOT = Path(sys.argv[2])\n"
            "def work(*args, **kwargs):\n"
            f"    return subprocess.run([sys.executable,'-B','-c',{grandchild!r},*sys.argv[3:]]).returncode\n"
            "update.update = work; sys.exit(update.main(['--dry-run']))\n"
        )
        # Use no pipes inherited by the grandchild, so reaping the parent does
        # not wait for the still-running worker to close them.
        proc = subprocess.Popen([sys.executable, "-B", "-c", child, str(ROOT / "scripts"), str(self.root),
                                 str(ready), str(release), str(done)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while not ready.exists():
                self.assertIsNone(proc.poll(), "updater exited before starting its child")
                self.assertLess(time.monotonic(), deadline, "updater child did not signal readiness")
                time.sleep(0.01)
            marker = self.guard / "in-progress"
            self.assertTrue(marker.is_file())
            proc.kill()
            proc.wait(timeout=10)
            # Windows may take a short time to complete asynchronous handle cleanup.
            deadline = time.monotonic() + 5
            while True:
                code, out, err = self.main("--check")
                if code == 1:
                    break
                self.assertIn("another update", out)
                self.assertLess(time.monotonic(), deadline, "native lease not released after exit")
                time.sleep(0.02)
            self.assertEqual(out, "")
            self.assertIn("earlier update may have been interrupted", err)
            self.assertTrue(marker.is_file())
            self.assertFalse(done.exists(), "orphan must remain alive during the refused update")
        finally:
            release.touch()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            if ready.exists():
                deadline = time.monotonic() + 5
                while not done.exists():
                    self.assertLess(time.monotonic(), deadline, "updater child did not stop after release")
                    time.sleep(0.01)


class ScheduleTests(unittest.TestCase):
    root = Path(tempfile.gettempdir()) / "tinker-checkout"

    def test_outside_windows_it_prints_the_crontab_line(self):
        lines = []
        # Supply actual POSIX-shaped paths even when running this simulation on Windows.
        with mock.patch.object(update.sys, "executable", "/usr/bin/python3"):
            code = update.schedule("/fixture/Tinker checkout", say=lines.append, platform="posix")
        self.assertEqual(code, 1)
        self.assertIn("crontab -e", lines[0])
        self.assertTrue(lines[0].endswith('0 9 * * * cd "/fixture/Tinker checkout" && "/usr/bin/python3" '
                                         'scripts/update.py --check --scheduled >/dev/null 2>&1'))

    def test_cron_line_keeps_shell_specials_and_percent_in_literal_arguments(self):
        for root, python in ((r"/fixture/cost\% $TINKER_LITERAL " + chr(96) + "tick \"quote\" and 'apostrophe'",
                              r'/fixture/python%\\ $TINKER_LITERAL "quote"'),
                             ("/fixture/trailing" + "\\", "/fixture/percent%backslash" + "\\"),
                             (r"/fixture/doubled\\%backslash", r"/fixture/leading\%python"),
                             ("/fixture/just$TINKER_LITERAL", "/fixture/python" + chr(96))):
            with self.subTest(root=root, python=python):
                line = update.cron_line(root, python)
                self.assertEqual(line.count(r"\%"), root.count("%") + python.count("%"))
                # The renderer separates literal backslashes into quoted fragments:
                # only generated percent escapes are consumed by cron.
                command = line.split(" ", 5)[5].replace(r"\%", "%")
                self.assertEqual(shlex.split(command)[:4], ["cd", root, "&&", python])
                if os.name != "nt":
                    # Parse only the two literal operands; do not cd, run Python or install a job.
                    root_arg, rest = command.removeprefix("cd ").split(" && ", 1)
                    python_arg = rest.split(" scripts/update.py --check --scheduled", 1)[0]
                    script = 'set -- ' + root_arg + ' ' + python_arg + '; printf "%s\\000" "$@"'
                    result = subprocess.run(["/bin/sh", "-c", script], capture_output=True,
                                            env=dict(os.environ, TINKER_LITERAL="expanded"))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, root.encode() + b"\0" + python.encode() + b"\0")

    def test_cron_line_refuses_nonprintable_paths_without_printing_a_recipe(self):
        for root, python in (("", "/usr/bin/python3"),
                             ("/fixture/new\nline", "/usr/bin/python3"),
                             ("/fixture/escape\x1bname", "/usr/bin/python3"),
                             ("/fixture/tinker", "/fixture/python\tbad"),
                             ("/fixture/tinker", "/fixture/python\udcff")):
            with self.subTest(root=root, python=python):
                with self.assertRaisesRegex(ValueError, "empty or contains a non-printable"):
                    update.cron_line(root, python)
                lines = []
                with mock.patch.object(update.sys, "executable", python):
                    code = update.schedule(root, say=lines.append, platform="posix")
                self.assertEqual(code, 1)
                self.assertIn("cannot print a portable crontab line", lines[0])
                self.assertNotIn("0 9 * * *", lines[0])
        lines = []
        with mock.patch.object(update.sys, "executable", ""):
            self.assertEqual(update.schedule("/fixture/tinker", say=lines.append, platform="posix"), 1)
        self.assertIn("cannot print a portable crontab line", lines[0])
        self.assertNotIn("0 9 * * *", lines[0])
        lines = []
        self.assertEqual(update.schedule("/fixture/new\nline", remove=True, say=lines.append, platform="posix"), 1)
        self.assertNotIn("\n", lines[0])
        self.assertIn(r"\n", lines[0])

    def test_daily_and_hourly_tasks_catch_up_after_sleep(self):
        daily, when = update.task_xml(self.root, 24, "pythonw.exe", '"x" --check --scheduled')
        self.assertEqual(when, "daily at 09:00")
        self.assertIn("<StartWhenAvailable>true</StartWhenAvailable>", daily)
        self.assertIn("<DaysInterval>1</DaysInterval>", daily)
        self.assertNotIn("<Repetition>", daily)
        self.assertIn("<ExecutionTimeLimit>PT10M</ExecutionTimeLimit>", daily)
        hourly, when = update.task_xml(self.root, 2, "pythonw.exe", "x")
        self.assertIn("<Interval>PT2H</Interval>", hourly)
        self.assertEqual(when, "every 2 h from 09:00")

    def test_the_check_runs_this_checkouts_script_without_a_window(self):
        program, arguments = update.check_command(self.root)
        self.assertIn(str(self.root / "scripts" / "update.py"), arguments)
        self.assertIn("--check --scheduled", arguments)
        if os.name == "nt":
            self.assertRegex(Path(program).name.lower(), r"^(pythonw|conhost)\.exe$")

    def test_task_names_differ_per_checkout(self):
        self.assertNotEqual(update.task_name(self.root), update.task_name(self.root.parent))
        self.assertTrue(update.task_name(self.root).startswith("TinkerUpdateCheck-"))

    def query(self, arguments=None, *, root=None, program=None, working=None):
        root = root or self.root
        expected_program, expected_arguments = update.check_command(root)
        xml, _ = update.task_xml(root if working is None else working, 24,
                                 expected_program if program is None else program,
                                 expected_arguments if arguments is None else arguments)
        return mock.patch.object(update, "schtasks", side_effect=lambda *a: (True, xml) if a[0] == "/Query" else (True, ""))

    def test_a_task_running_another_checkouts_script_is_left_alone(self):
        lines = []
        with self.query("-File C:\\elsewhere\\scripts\\tinker-update.ps1 -Check") as calls:
            self.assertEqual(update.schedule(self.root, say=lines.append, name="T", platform="nt"), 1)
            self.assertEqual(update.schedule(self.root, remove=True, say=lines.append, name="T", platform="nt"), 1)
        self.assertEqual([c.args[0] for c in calls.call_args_list], ["/Query", "/Query"])
        self.assertIn("another checkout's script", lines[0])

    def test_similar_script_path_does_not_authorize_task_removal(self):
        wrong = f'"{self.root / "scripts" / "update.py.old"}" --check --scheduled'
        with self.query(wrong) as calls:
            self.assertEqual(update.schedule(self.root, remove=True, say=lambda _: None, name="T", platform="nt"), 1)
        self.assertEqual([c.args[0] for c in calls.call_args_list], ["/Query"])

    def test_matching_arguments_do_not_authorize_another_program_or_directory(self):
        for fields in ({"program": str(self.root / "editor.exe")}, {"working": self.root.parent}):
            with self.subTest(fields=fields), self.query(**fields) as calls:
                self.assertEqual(update.schedule(self.root, remove=True, say=lambda _: None, name="T", platform="nt"), 1)
                self.assertEqual([c.args[0] for c in calls.call_args_list], ["/Query"])

    def test_failed_query_does_not_claim_task_removed_or_absent(self):
        lines = []
        with mock.patch.object(update, "schtasks", return_value=(False, "denied")) as calls:
            self.assertEqual(update.schedule(self.root, remove=True, say=lines.append, name="T", platform="nt"), 1)
        self.assertIn("could not verify", lines[0])
        self.assertEqual([c.args[0] for c in calls.call_args_list], ["/Query"])

    def test_failed_query_never_force_replaces_task(self):
        with mock.patch.object(update, "schtasks", side_effect=lambda *a: (False, "denied") if a[0] == "/Query" else (True, "")) as calls:
            self.assertEqual(update.schedule(self.root, say=lambda _: None, name="T", platform="nt"), 0)
        self.assertEqual(calls.call_args_list[-1].args[0], "/Create")
        self.assertNotIn("/F", calls.call_args_list[-1].args)

    def test_its_own_task_is_replaced_or_removed(self):
        lines = []
        with self.query() as calls:
            self.assertEqual(update.schedule(self.root, say=lines.append, name="T", platform="nt", dry_run=True), 0)
            self.assertEqual(update.schedule(self.root, remove=True, say=lines.append, name="T", platform="nt"), 0)
        self.assertIn("would replace scheduled task T", lines[0])
        self.assertEqual(calls.call_args_list[-1].args, ("/Delete", "/TN", "T", "/F"))

    def test_the_words_the_gate_lets_through_never_change_the_schedule(self):
        with self.query(root=update.ROOT) as calls, mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            for words in (["--schedule", "--check"], ["--unschedule", "--check"], ["--sched", "--dry-run"]):
                with self.assertRaises(SystemExit, msg=words):
                    update.main(words)
            for words in (["--schedule", "--dry-run"], ["--unsch", "--dry-run"]):
                self.assertEqual(update.main(words + ["--task-name", "T"]), 0 if os.name == "nt" else 1, words)
        self.assertNotIn("/Create", [c.args[0] for c in calls.call_args_list])
        self.assertNotIn("/Delete", [c.args[0] for c in calls.call_args_list])


if __name__ == "__main__":
    unittest.main()
