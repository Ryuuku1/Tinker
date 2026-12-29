import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import tinker


class TerminalTests(unittest.TestCase):
    def test_watch_is_local_and_removable(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "home", return_value=Path(tmp)), \
                mock.patch.object(tinker.runtime, "_instance", ""):
            args = ["watch", "review", "--instance", "personal"]
            self.assertEqual(tinker.main([*args, "--app", "codex", "--hours", "48"]), 0)
            self.assertIn("review: no recorded run", tinker.runtime.status_text())
            self.assertEqual(tinker.main([*args, "--remove"]), 0)
            self.assertNotIn("review: no recorded run", tinker.runtime.status_text())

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
