"""Git-backed checks for on-demand Graphify graphs."""

import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "graphify_project.py"


def helper():
    spec = importlib.util.spec_from_file_location("graphify_project", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(path, *args):
    result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=False)
    if result.returncode:
        raise AssertionError(f"git {' '.join(args)}: {result.stderr}")
    return result.stdout.strip()


def write_fixture_graph_files(graph_dir):
    (graph_dir / "graph.json").write_text(json.dumps({"nodes": [], "links": []}), encoding="utf-8")
    (graph_dir / "manifest.json").write_text("{}", encoding="utf-8")
    (graph_dir / "graph.html").write_text("<html></html>", encoding="utf-8")


def labels(result):
    graph = json.loads(Path(result["graph_json"]).read_text(encoding="utf-8"))
    return {node.get("label") for node in graph["nodes"]}


class GraphifyOutputTests(unittest.TestCase):
    def json_output(self, action, method, result, encoding=None, errors="strict", newline="\n"):
        graph = helper()
        buffer = io.BytesIO()
        # Exact-output assertions use deterministic LF unless a test requests
        # the CRLF translation of a redirected Windows text stream.
        stdout = io.StringIO(newline=newline) if encoding is None else io.TextIOWrapper(
            buffer, encoding=encoding, errors=errors, newline=newline)
        try:
            with mock.patch.object(graph, method, return_value=result) as operation, \
                    mock.patch.object(sys, "stdout", stdout):
                code = graph.main(["/fixture", "--action", action])
            operation.assert_called_once()
            if encoding is None:
                return code, stdout.getvalue()
            stdout.flush()
            return code, buffer.getvalue().decode(encoding)
        finally:
            if encoding is not None:
                stdout.detach()

    def test_graph_json_paths_are_lossless_on_narrow_output_streams(self):
        source = "C:\\Projects\\東京 🚙\\checkout"
        ready = {
            "verified": True, "source": source, "scope": "worktrees",
            "graph_json": source + "\\graph.json",
            "manifest_json": source + "\\manifest.json",
            "graph_html": source + "\\graph.html",
        }
        missing = {"verified": False, "source": source, "scope": "worktrees",
                   "reason": "No graph index found"}
        cleaned = {"source": source, "removed_cache": False}
        for action, method, result, expected_code in (
                ("status", "graph_status", ready, 0),
                ("status", "graph_status", missing, 1),
                ("ensure", "build_graph", ready, 0),
                ("cleanup", "cleanup_graph", cleaned, 0)):
            for encoding in ("cp1252", "ascii"):
                for errors in ("strict", "replace", "ignore", "backslashreplace"):
                    with self.subTest(action=action, encoding=encoding, errors=errors,
                                      verified=result.get("verified")):
                        code, output = self.json_output(action, method, result, encoding, errors)
                        self.assertEqual(code, expected_code)
                        self.assertEqual(json.loads(output), result)

    def test_legacy_codec_aliases_do_not_change_graph_json_paths(self):
        for encoding, folder in (
                ("shift_jis", "予算 ¥ 2026"),
                ("shift_jis", "資料 ‾ note"),
                ("euc_jp", "予算 ¥ 2026"),
                ("cp932", "東京〜資料"),
                ("cp932", "比較 − 2026")):
            with self.subTest(encoding=encoding, folder=folder):
                result = {"verified": True, "source": "C:/Projects/" + folder,
                          "scope": "worktrees"}
                original = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
                self.assertNotEqual(original.encode(encoding).decode(encoding), original)
                code, output = self.json_output("status", "graph_status", result, encoding)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(output), result)
                self.assertEqual(output, json.dumps(result, ensure_ascii=True, indent=2) + "\n")

    def test_lossless_legacy_codec_output_is_not_escaped(self):
        for encoding, folder in (
                ("cp932", "東京～資料"),
                ("cp932", "比較 － 2026"),
                ("shift_jis", "東京〜資料"),
                ("euc_jp", "東京〜資料"),
                ("iso2022_jp", "東京資料")):
            with self.subTest(encoding=encoding, folder=folder):
                result = {"verified": True, "source": "C:/Projects/" + folder,
                          "scope": "worktrees"}
                original = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
                self.assertEqual(original.encode(encoding).decode(encoding), original)
                code, output = self.json_output("status", "graph_status", result, encoding)
                self.assertEqual(code, 0)
                self.assertEqual(output, original)

    def test_supported_unicode_and_ordinary_json_output_remain_unchanged(self):
        result = {"verified": True, "source": "C:\\Projects\\João", "scope": "baselines"}
        for encoding in (None, "utf-8", "cp1252"):
            with self.subTest(encoding=encoding):
                code, output = self.json_output("status", "graph_status", result, encoding)
                self.assertEqual(code, 0)
                self.assertEqual(output, json.dumps(result, ensure_ascii=False, indent=2) + "\n")

        unicode_result = {**result, "source": "C:\\Projects\\東京 🚙"}
        code, output = self.json_output("status", "graph_status", unicode_result, "utf-8")
        self.assertEqual(code, 0)
        self.assertEqual(output, json.dumps(unicode_result, ensure_ascii=False, indent=2) + "\n")

        advisory = {"recommend": False, "decision": "skip", "reason": "Small task"}
        code, output = self.json_output("recommend", "recommend_graph", advisory, "ascii")
        self.assertEqual(code, 0)
        self.assertEqual(output, json.dumps(advisory, ensure_ascii=False, indent=2) + "\n")

    def test_graph_json_output_preserves_crlf_stream_translation(self):
        result = {"verified": True, "source": "C:/Projects/東京 🚙/checkout",
                  "scope": "worktrees"}
        for encoding, ensure_ascii in (("utf-8", False), ("cp1252", True)):
            with self.subTest(encoding=encoding):
                code, output = self.json_output("status", "graph_status", result, encoding,
                                                newline="\r\n")
                expected = (json.dumps(result, ensure_ascii=ensure_ascii, indent=2) + "\n").replace(
                    "\n", "\r\n")
                self.assertEqual(code, 0)
                self.assertEqual(output, expected)
                self.assertEqual(json.loads(output), result)


class GraphifyProjectTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.package = base / "bot"
        self.package.mkdir()
        self.primary = base / "source"
        self.primary.mkdir()
        git(self.primary, "init", "-q", "-b", "main")
        git(self.primary, "config", "user.name", "Graphify Test")
        git(self.primary, "config", "user.email", "graphify@example.invalid")
        (self.primary / "base.py").write_text("class SharedBaseSymbol:\n    pass\n", encoding="utf-8")
        (self.primary / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
        (self.primary / ".graphifyignore").write_text("!ignored.py\n", encoding="utf-8")
        git(self.primary, "add", ".")
        git(self.primary, "commit", "-qm", "base")
        self.alpha = base / "ticket-77-a"
        self.beta = base / "ticket-77-b"
        git(self.primary, "worktree", "add", "-qb", "ticket-77-a", str(self.alpha), "HEAD")
        git(self.primary, "worktree", "add", "-qb", "ticket-77-b", str(self.beta), "HEAD")

    def commit_file(self, checkout, name, content):
        (checkout / name).write_text(content, encoding="utf-8")
        git(checkout, "add", name)
        git(checkout, "commit", "-qm", name)
        return git(checkout, "rev-parse", "HEAD")

    def test_selection_requires_unique_registered_worktree(self):
        graph = helper()
        self.assertTrue(hasattr(graph, "resolve_worktree"), "worktree selection API is missing")
        self.assertEqual(graph.resolve_worktree(self.primary, worktree_path=self.alpha)[1], self.alpha.resolve())
        self.assertEqual(graph.resolve_worktree(self.primary, ticket="ticket-77-a")[1], self.alpha.resolve())
        with self.assertRaisesRegex(ValueError, "registered linked worktree"):
            graph.resolve_worktree(self.primary, worktree_path=self.primary)
        with self.assertRaisesRegex(ValueError, "No worktree matches"):
            graph.resolve_worktree(self.primary, ticket="999")
        with self.assertRaisesRegex(ValueError, "2 worktrees match"):
            graph.resolve_worktree(self.primary, ticket="77")
        with self.assertRaisesRegex(ValueError, "pass --worktree-path"):
            graph.resolve_worktree(self.alpha)
        self.assertFalse((self.package / ".tinker" / "graphs").exists())

    def test_detached_worktree_and_invalid_source_metadata_are_controlled(self):
        graph = helper()
        git(self.alpha, "switch", "--detach", "-q")
        self.assertIsNone(graph._state(self.alpha)["branch"])
        graph_dir = graph.graph_parent(self.alpha, self.package, "worktrees") / "graphify-out"
        graph_dir.mkdir(parents=True)
        (graph_dir / "source.json").write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid graph source identity"):
            graph.graph_status(self.primary, self.package, worktree_path=self.alpha)

    def product_repository(self, name, branches):
        repo = Path(self.temporary.name) / name
        repo.mkdir()
        git(repo, "init", "-q", "-b", branches[0])
        git(repo, "config", "user.name", "Graphify Test")
        git(repo, "config", "user.email", "graphify@example.invalid")
        self.commit_file(repo, "app.py", "class App:\n    pass\n")
        for branch in branches[1:]:
            git(repo, "switch", "-qc", branch)
        return repo

    def test_no_repository_name_selects_a_baseline_branch(self):
        graph = helper()
        for name in ("sample-web", "sample-api", "acme-widgets"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "pass --baseline-branch"):
                graph._baseline_branch(Path(name), None)
        self.assertEqual(graph._baseline_branch(self.primary, "main"), "main")
        with self.assertRaisesRegex(ValueError, "does not exist"):
            graph._baseline_branch(self.primary, "development")
        product = self.product_repository("sample-web", ["development", "release"])
        with self.assertRaisesRegex(ValueError, "pass --baseline-branch"):
            graph.build_graph(product, self.package, graphify_bin="missing-graphify-cli")
        # An explicit branch is honoured whatever the repository is called: selection and the clean
        # baseline check pass, and only the deliberately missing CLI stops the run.
        with self.assertRaisesRegex(RuntimeError, "Graphify CLI is unavailable"):
            graph.build_graph(product, self.package, graphify_bin="missing-graphify-cli", baseline_branch="release")
        self.assertFalse((self.package / ".tinker" / "graphs").exists())

    def test_baseline_status_uses_the_recorded_branch_unless_one_is_given(self):
        graph = helper()
        head = git(self.primary, "rev-parse", "HEAD")
        graph_dir = graph.graph_parent(self.primary, self.package, "baselines") / "graphify-out"
        graph._identity(graph_dir, self.primary.resolve(), "baselines", create=True)
        write_fixture_graph_files(graph_dir)
        graph._write_revision(graph_dir, self.primary.resolve(), "baselines", head, head, "main",
                              graph.graphify_version())
        self.assertTrue(graph.graph_status(self.primary, self.package)["verified"])
        self.assertTrue(graph.graph_status(self.primary, self.package, baseline_branch="main")["verified"])
        git(self.primary, "branch", "other")
        self.assertFalse(graph.graph_status(self.primary, self.package, baseline_branch="other")["verified"])
        git(self.primary, "switch", "-q", "other")
        self.assertFalse(graph.graph_status(self.primary, self.package)["verified"])  # off its recorded branch

    def test_cli_requires_an_explicit_baseline_branch_to_ensure(self):
        graph = helper()
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(graph.main([str(self.primary)]), 1)
        self.assertIn("pass --baseline-branch", stderr.getvalue())

    def test_hardlinked_graph_file_is_rejected_before_extraction(self):
        graph = helper()
        graph_dir = graph.graph_parent(self.alpha, self.package, "worktrees") / "graphify-out"
        graph_dir.mkdir(parents=True)
        outside = self.package / "sentinel.json"
        outside.write_text("preserve me", encoding="utf-8")
        try:
            os.link(outside, graph_dir / "graph.json")
        except OSError as exc:
            self.skipTest(f"hardlinks unavailable: {exc}")
        self.assertTrue(hasattr(graph, "_assert_private_files"), "private graph file guard is missing")
        with self.assertRaisesRegex(ValueError, "linked graph file"):
            graph._assert_private_files(graph_dir)
        self.assertEqual(outside.read_text(encoding="utf-8"), "preserve me")

    def test_invalid_seed_revision_cannot_verify_a_handoff_link(self):
        graph = helper()
        graph_dir = graph.graph_parent(self.alpha, self.package, "worktrees") / "graphify-out"
        graph._identity(graph_dir, self.alpha.resolve(), "worktrees", create=True)
        write_fixture_graph_files(graph_dir)
        (graph_dir / "revision.json").write_text(json.dumps({
            "source": str(self.alpha.resolve()), "scope": "worktrees",
            "head": git(self.alpha, "rev-parse", "HEAD"), "baseline_head": "0" * 40,
        }), encoding="utf-8")
        status = graph.graph_status(self.primary, self.package, worktree_path=self.alpha)
        self.assertFalse(status["verified"])
        self.assertNotIn("graph_html", status)
        with self.assertRaisesRegex(RuntimeError, "No current, source-verified graph"):
            graph.query_graph(self.primary, "SharedBaseSymbol", self.package, worktree_path=self.alpha)

    @unittest.skipUnless(shutil.which("graphify"), "optional Graphify CLI unavailable")
    def test_independent_worktrees_behind_baseline_and_cache_only_cleanup(self):
        graph = helper()
        self.assertTrue(hasattr(graph, "resolve_worktree"), "worktree selection API is missing")
        alpha_head = self.commit_file(self.alpha, "alpha.py", "class AlphaOnlySymbol:\n    pass\n")
        (self.alpha / "ignored.py").write_text("class IgnoredUncommittedSymbol:\n    pass\n", encoding="utf-8")
        self.assertFalse(git(self.alpha, "status", "--porcelain=v1", "--untracked-files=all"))
        self.commit_file(self.beta, "beta.py", "class BetaOnlySymbol:\n    pass\n")
        self.commit_file(self.primary, "newer.py", "class NewerBaselineSymbol:\n    pass\n")
        (self.primary / "ignored.py").write_text("class IgnoredBaselineUncommittedSymbol:\n    pass\n", encoding="utf-8")
        self.assertFalse(git(self.primary, "status", "--porcelain=v1", "--untracked-files=all"))
        baseline = graph.build_graph(self.primary, self.package, baseline_branch="main")
        self.assertNotIn("IgnoredBaselineUncommittedSymbol", labels(baseline))
        with self.assertRaisesRegex(RuntimeError, "No current, source-verified graph"):
            graph.query_graph(self.primary, "SharedBaseSymbol", self.package, worktree_path=self.alpha)
        alpha = graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        beta = graph.build_graph(self.primary, self.package, worktree_path=self.beta, baseline_branch="main")
        self.assertEqual(len(graph._worktrees(self.primary)), 3, "temporary commit checkouts must be removed")
        self.assertNotEqual(alpha["graph_json"], beta["graph_json"])
        self.assertEqual(alpha["head"], alpha_head)
        self.assertEqual(alpha["baseline_head"], baseline["head"])
        alpha_dir = Path(alpha["graph_json"]).parent
        alpha_graph_bytes = Path(alpha["graph_json"]).read_bytes()
        alpha_revision = alpha_dir / "revision.json"
        revision_bytes = alpha_revision.read_bytes()
        alpha_revision.unlink()
        with self.assertRaisesRegex(ValueError, "metadata"):
            graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        self.assertEqual(Path(alpha["graph_json"]).read_bytes(), alpha_graph_bytes)
        alpha_revision.write_bytes(revision_bytes)
        self.assertTrue({"SharedBaseSymbol", "AlphaOnlySymbol"} <= labels(alpha))
        self.assertFalse({"BetaOnlySymbol", "NewerBaselineSymbol", "IgnoredUncommittedSymbol"} & labels(alpha))
        self.assertIn("BetaOnlySymbol", labels(beta))
        self.assertFalse({"AlphaOnlySymbol", "NewerBaselineSymbol"} & labels(beta))
        self.assertFalse((self.primary / "graphify-out").exists())
        self.assertFalse((self.alpha / "graphify-out").exists())
        self.assertFalse(Path(alpha["graph_json"]).samefile(baseline["graph_json"]))
        self.assertFalse(Path(alpha["manifest_json"]).samefile(baseline["manifest_json"]))
        status = graph.graph_status(self.primary, self.package, worktree_path=self.beta)
        self.assertTrue(status["verified"])
        self.assertEqual(status["source"], str(self.beta.resolve()))
        self.assertEqual(status["graph_html"], beta["graph_html"])
        answer = graph.query_graph(self.primary, "BetaOnlySymbol", self.package, worktree_path=self.beta, budget=800)
        self.assertIn("BetaOnlySymbol", answer)
        self.assertIn(str(self.beta.resolve()), answer)
        alpha_file = self.alpha / "alpha.py"
        committed_alpha = alpha_file.read_bytes()
        git(self.alpha, "update-index", "--skip-worktree", "alpha.py")
        alpha_file.write_text("class HiddenTrackedSymbol:\n    pass\n", encoding="utf-8")
        self.assertFalse(git(self.alpha, "status", "--porcelain=v1", "--untracked-files=all"))
        self.assertFalse(graph.graph_status(self.primary, self.package, worktree_path=self.alpha)["verified"])
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        alpha_file.write_bytes(committed_alpha)
        git(self.alpha, "update-index", "--no-skip-worktree", "alpha.py")
        with self.assertRaisesRegex(ValueError, "worktree"):
            graph.query_graph(self.primary, "SharedBaseSymbol", self.package)
        seed = alpha["baseline_head"]
        self.commit_file(self.primary, "latest.py", "class LatestBaselineSymbol:\n    pass\n")
        self.assertTrue(graph.graph_status(self.primary, self.package, worktree_path=self.alpha)["verified"])
        unchanged = graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        self.assertEqual(unchanged["status"], "current")
        self.assertEqual(unchanged["baseline_head"], seed)
        self.assertEqual(unchanged["head"], alpha_head)
        self.commit_file(self.alpha, "more.py", "class AlphaAfterBaselineAdvance:\n    pass\n")
        updated = graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        self.assertEqual(updated["baseline_head"], seed)
        self.assertIn("AlphaAfterBaselineAdvance", labels(updated))
        self.assertFalse({"NewerBaselineSymbol", "LatestBaselineSymbol"} & labels(updated))
        cache = Path(updated["graph_json"]).parent / "cache"
        cache.mkdir(exist_ok=True)
        (cache / "transient").write_text("cache", encoding="utf-8")
        legacy = self.package / ".tinker" / "graphs" / "legacy-project"
        legacy.mkdir()
        (legacy / "graph.json").write_text("legacy", encoding="utf-8")
        self.assertTrue(graph.cleanup_graph(self.primary, self.package, worktree_path=self.alpha)["removed_cache"])
        self.assertFalse(cache.exists())
        for name in ("graph.json", "manifest.json", "graph.html", "revision.json"):
            self.assertTrue((cache.parent / name).is_file(), name)
        self.assertEqual((legacy / "graph.json").read_text(encoding="utf-8"), "legacy")
        self.assertTrue(graph.graph_status(self.primary, self.package, worktree_path=self.alpha)["verified"])

    @unittest.skipUnless(shutil.which("graphify"), "optional Graphify CLI unavailable")
    def test_dirty_baseline_and_worktree_block_graphs_until_commit(self):
        graph = helper()
        self.assertTrue(hasattr(graph, "resolve_worktree"), "worktree selection API is missing")
        baseline = graph.build_graph(self.primary, self.package, baseline_branch="main")
        alpha = graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        baseline_bytes = Path(baseline["graph_json"]).read_bytes()
        alpha_bytes = Path(alpha["graph_json"]).read_bytes()
        base_file = self.primary / "base.py"
        original_base = base_file.read_bytes()
        base_file.write_text("class UnstagedBaseline: pass\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        base_file.write_bytes(original_base)
        (self.primary / "untracked.py").write_text("class UntrackedBaseline: pass\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        git(self.primary, "add", "untracked.py")
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        git(self.primary, "restore", "--staged", "untracked.py")
        (self.primary / "untracked.py").unlink()
        git(self.primary, "switch", "-qc", "wrong-branch")
        with self.assertRaisesRegex(ValueError, "baseline branch"):
            graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        git(self.primary, "switch", "-q", "main")
        self.assertEqual(Path(baseline["graph_json"]).read_bytes(), baseline_bytes)
        self.assertEqual(Path(alpha["graph_json"]).read_bytes(), alpha_bytes)
        alpha_base = self.alpha / "base.py"
        alpha_original = alpha_base.read_bytes()
        alpha_base.write_text("class UnstagedWorktree: pass\n", encoding="utf-8")
        self.assertFalse(graph.graph_status(self.primary, self.package, worktree_path=self.alpha)["verified"])
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        alpha_base.write_bytes(alpha_original)
        (self.alpha / "draft.py").write_text("class DraftOnly: pass\n", encoding="utf-8")
        status = graph.graph_status(self.primary, self.package, worktree_path=self.alpha)
        self.assertFalse(status["verified"])
        self.assertNotIn("graph_html", status)
        with self.assertRaisesRegex(RuntimeError, "No current, source-verified graph"):
            graph.query_graph(self.primary, "SharedBaseSymbol", self.package, worktree_path=self.alpha)
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        git(self.alpha, "add", "draft.py")
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        git(self.alpha, "commit", "-qm", "draft")
        self.assertFalse(graph.graph_status(self.primary, self.package, worktree_path=self.alpha)["verified"])
        refreshed = graph.build_graph(self.primary, self.package, worktree_path=self.alpha, baseline_branch="main")
        self.assertIn("DraftOnly", labels(refreshed))
        self.assertTrue(graph.graph_status(self.primary, self.package, worktree_path=self.alpha)["verified"])

    def test_explicit_status_and_query_refuse_invalid_or_unreadable_graph_json(self):
        graph = helper()
        graph_dir = self.placeholder_graph(graph, self.alpha, "worktrees")
        with mock.patch.object(graph, "graphify_version", return_value="1.0.0"), \
                mock.patch.object(graph, "_graphify") as invoke:
            for name in ("graph.json", "manifest.json"):
                path = graph_dir / name
                original = path.read_bytes()
                for bad in (b'{"nodes":[', b'[]', b'null', b'{"value":NaN}', b'\xff'):
                    with self.subTest(file=name, bad=bad):
                        path.write_bytes(bad)
                        status = graph.graph_status(self.primary, self.package, worktree_path=self.alpha)
                        self.assertFalse(status["verified"])
                        self.assertNotIn("graph_json", status)
                        self.assertNotIn("graph_html", status)
                        with self.assertRaisesRegex(RuntimeError, "No current, source-verified graph"):
                            graph.query_graph(self.primary, "question", self.package, worktree_path=self.alpha)
                path.write_bytes(original)
                original_open = Path.open

                def denied(candidate, *args, **kwargs):
                    if candidate == path:
                        raise PermissionError("fixture cannot be read")
                    return original_open(candidate, *args, **kwargs)

                with mock.patch.object(Path, "open", denied):
                    status = graph.graph_status(self.primary, self.package, worktree_path=self.alpha)
                    self.assertFalse(status["verified"])
                    self.assertNotIn("graph_json", status)
            invoke.assert_not_called()
            self.assertTrue(graph.graph_status(self.primary, self.package, worktree_path=self.alpha)["verified"])

    def test_baseline_seed_must_match_own_head_but_worktree_seed_can_differ(self):
        graph = helper()
        seed = git(self.primary, "rev-parse", "HEAD")
        new_head = self.commit_file(self.primary, "newer.py", "class Newer: pass\n")
        graph_dir = self.placeholder_graph(graph, self.primary, "baselines")
        graph._write_revision(graph_dir, self.primary.resolve(), "baselines", new_head, seed, "main", "1.0.0")
        with mock.patch.object(graph, "graphify_version", return_value="1.0.0"):
            status = graph.graph_status(self.primary, self.package)
            self.assertFalse(status["verified"])
            self.assertNotIn("graph_json", status)
            graph._write_revision(graph_dir, self.primary.resolve(), "baselines", new_head, new_head, "main", "1.0.0")
            self.assertTrue(graph.graph_status(self.primary, self.package)["verified"])
            self.placeholder_graph(graph, self.alpha, "worktrees")
            selected = graph.graph_status(self.primary, self.package, worktree_path=self.alpha)
            self.assertTrue(selected["verified"])
            self.assertEqual((selected["head"], selected["baseline_head"]), (seed, new_head))

    def test_successful_command_with_invalid_extraction_does_not_stamp_ready(self):
        graph = helper()
        graph_dir = self.placeholder_graph(graph, self.primary, "baselines")
        self.commit_file(self.primary, "newer.py", "class Newer: pass\n")

        def run(args, source, out, graphify_bin):
            if args[0] == "extract":
                (out / "graph.json").write_text('{"nodes":[', encoding="utf-8")
            else:
                (out / "graph.html").write_text("<html></html>", encoding="utf-8")

        with mock.patch.object(graph, "graphify_version", return_value="1.0.0"), \
                mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                mock.patch.object(graph, "_graphify", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "complete graph"):
                graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify", baseline_branch="main")
            self.assertIsNone(graph._metadata(graph_dir)["head"])
            self.assertFalse(graph.graph_status(self.primary, self.package)["verified"])

    def test_zero_exit_manifest_warning_cannot_stamp_a_stale_valid_manifest_ready(self):
        graph = helper()
        graph_dir = self.placeholder_graph(graph, self.primary, "baselines")
        original = (graph_dir / "manifest.json").read_bytes()
        new_head = self.commit_file(self.primary, "newer.py", "class Newer: pass\n")
        real_run = graph.subprocess.run
        calls = []
        warning = ["[graphify extract] warning: could not write manifest: sensitive fixture path"]

        def run(args, **kwargs):
            if args[0] != "fake-graphify":
                return real_run(args, **kwargs)
            calls.append(args[1])
            if args[1] == "extract":
                (graph_dir / "graph.json").write_text(json.dumps({"nodes": [], "links": []}), encoding="utf-8")
                if not warning[0].startswith("[graphify extract] warning: could not write manifest:"):
                    (graph_dir / "manifest.json").write_text("{}", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "wrote graph", warning[0])
            (graph_dir / "graph.html").write_text("<html></html>", encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "wrote HTML", "")

        with mock.patch.object(graph, "graphify_version", return_value="1.0.0"), \
                mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                mock.patch.object(graph.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "could not write the manifest") as raised:
                graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify", baseline_branch="main")
            self.assertNotIn("sensitive fixture path", str(raised.exception))
            self.assertEqual(calls, ["extract"])
            self.assertEqual((graph_dir / "manifest.json").read_bytes(), original)
            self.assertIsNone(graph._metadata(graph_dir)["head"])
            self.assertFalse(graph.graph_status(self.primary, self.package)["verified"])
            warning[0] = "warning: optional plugin missing"
            result = graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify", baseline_branch="main")
            self.assertEqual((result["status"], result["head"]), ("updated", new_head))
            self.assertTrue(graph.graph_status(self.primary, self.package)["verified"])

    def test_manifest_warning_handling_does_not_apply_to_other_commands(self):
        graph = helper()
        warning = "[graphify extract] warning: could not write manifest: fixture"
        with mock.patch.object(graph.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok", warning)):
            self.assertEqual(graph._graphify(["query", "question"], self.primary, self.package, "graphify"), "ok")
            self.assertEqual(graph._run(["git", "status"], self.primary), "ok")

    def test_recommendation_checks_only_metadata_and_does_not_authorize_invalid_graph(self):
        graph = helper()
        self.add_sources(self.primary, ("src", 199))
        graph_dir = self.placeholder_graph(graph, self.primary, "baselines")
        (graph_dir / "graph.json").write_text('{"nodes":[', encoding="utf-8")
        original_open = Path.open

        def guarded(candidate, *args, **kwargs):
            if candidate in (graph_dir / "graph.json", graph_dir / "manifest.json"):
                raise AssertionError("advisory read graph content")
            return original_open(candidate, *args, **kwargs)

        with mock.patch.object(Path, "open", guarded), \
                mock.patch.object(graph, "graphify_version", side_effect=AssertionError("Graphify ran")):
            result = self.recommend(graph)
        self.assertEqual(result["decision"], "skip")
        self.assertNotIn("verified", result)
        with mock.patch.object(graph, "graphify_version", return_value="1.0.0"):
            self.assertFalse(graph.graph_status(self.primary, self.package)["verified"])

    def test_tinker_graphify_commands_keep_backend_and_query_logging_off(self):
        graph = helper()
        with mock.patch.dict(os.environ, {"GRAPHIFY_BACKEND": "claude-cli", "GRAPHIFY_QUERY_LOG_DISABLE": "0"}), \
                mock.patch.object(graph, "_run") as run:
            graph._graphify(["query", "where is Foo?"], self.primary, self.package, "graphify")
            self.assertEqual(os.environ["GRAPHIFY_BACKEND"], "claude-cli")
            run.assert_called_once()
            args, kwargs = run.call_args
            self.assertEqual(args, (["graphify", "query", "where is Foo?"], self.primary))
            self.assertEqual(kwargs["env"]["GRAPHIFY_BACKEND"], "none")
            self.assertEqual(kwargs["env"]["GRAPHIFY_QUERY_LOG_DISABLE"], "1")
            self.assertEqual(kwargs["env"]["GRAPHIFY_OUT"], str(self.package))

    def test_graphify_version_reads_the_release_or_nothing(self):
        graph = helper()

        def completed(code):
            return subprocess.CompletedProcess(["graphify", "--version"], code, "graphify 0.9.105\n", "")

        with mock.patch.object(graph.shutil, "which", return_value="graphify"):
            with mock.patch.object(graph.subprocess, "run", return_value=completed(0)):
                self.assertEqual(graph.graphify_version(), "0.9.105")
            with mock.patch.object(graph.subprocess, "run", return_value=completed(2)):
                self.assertIsNone(graph.graphify_version())
            with mock.patch.object(graph.subprocess, "run", side_effect=OSError("denied")):
                self.assertIsNone(graph.graphify_version())
        with mock.patch.object(graph.shutil, "which", return_value=None):
            self.assertIsNone(graph.graphify_version())

    def test_a_graph_too_large_for_the_html_view_still_completes(self):
        graph = helper()
        graph_dir = graph.graph_parent(self.alpha, self.package, "worktrees") / "graphify-out"
        graph_dir.mkdir(parents=True)
        diagnostic = ("Graph has 6000 nodes - too large for HTML viz (limit: 5000). "
                      "Use --no-viz, raise GRAPHIFY_VIZ_NODE_LIMIT, or reduce input size.")
        traceback = "Traceback (most recent call last):\nValueError: " + diagnostic
        completed = [(1, "", traceback)]

        def run(args, **kwargs):
            if args[1] == "extract":
                (graph_dir / "graph.json").write_text(json.dumps({"nodes": [], "links": []}), encoding="utf-8")
                (graph_dir / "manifest.json").write_text("{}", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "wrote graph", "")
            self.assertEqual(args[1], "export")
            return subprocess.CompletedProcess(args, *completed[0])

        with mock.patch.object(graph.subprocess, "run", side_effect=run):
            for stderr in (diagnostic, "ValueError: " + diagnostic, traceback):
                with self.subTest(stderr=stderr):
                    completed[0] = (1, "benign stdout", stderr)
                    graph._extract(self.alpha, graph_dir, "graphify")
                    self.assertIn("too large", (graph_dir / "graph.html").read_text(encoding="utf-8"))
                    self.assertTrue(graph._valid_files(graph_dir))
            for failure in ((1, "", "disk full"),
                            (1, "", "PermissionError opening /fixture/too large for HTML viz/graph.json"),
                            (1, "", traceback + "\nOSError: disk full"),
                            (-9, "", traceback),
                            (2, "", traceback),
                            (1, "ValueError: " + diagnostic, ""),
                            (1, "ValueError: " + diagnostic, "OSError: disk full")):
                with self.subTest(failure=failure):
                    completed[0] = failure
                    with self.assertRaisesRegex(RuntimeError, f"failed \\(exit {failure[0]}\\)"):
                        graph._extract(self.alpha, graph_dir, "graphify")
                    self.assertFalse((graph_dir / "graph.html").exists())

        # A RuntimeError without process evidence must not authorize the fallback.
        with mock.patch.object(graph, "_graphify", side_effect=(None, RuntimeError(traceback))), \
                self.assertRaisesRegex(RuntimeError, "too large"):
            graph._extract(self.alpha, graph_dir, "graphify")
        self.assertFalse((graph_dir / "graph.html").exists())

    def test_a_new_graphify_release_rebuilds_from_scratch_and_reseeds_worktrees(self):
        graph = helper()
        release, extracts = ["1.0.0"], []

        def run(args, source, graph_dir, graphify_bin):
            manifest = graph_dir / "manifest.json"
            if args[0] == "extract":  # record the scope and the index an incremental run would start from
                extracts.append((graph_dir.parts[-3], json.loads(manifest.read_text(encoding="utf-8"))["fixture_release"]
                                 if manifest.is_file() else None))
                (graph_dir / "graph.json").write_text(json.dumps({"nodes": [], "links": []}), encoding="utf-8")
                manifest.write_text(json.dumps({"fixture_release": release[0]}), encoding="utf-8")
            else:
                (graph_dir / "graph.html").write_text("<html></html>", encoding="utf-8")
            return ""

        def build(**options):
            return graph.build_graph(self.primary, self.package, baseline_branch="main", **options)

        with mock.patch.object(graph, "graphify_version", side_effect=lambda *_: release[0]), \
                mock.patch.object(graph, "_graphify", run), \
                mock.patch.object(graph.shutil, "which", return_value="graphify"):
            build(worktree_path=self.alpha)
            self.assertEqual(build(worktree_path=self.alpha)["status"], "current")
            self.assertEqual(extracts, [("baselines", None), ("worktrees", "1.0.0")])
            head = self.commit_file(self.primary, "newer.py", "class Newer:\n    pass\n")
            build()  # same release, new HEAD: incremental from the indexed baseline
            self.assertEqual(extracts[2], ("baselines", "1.0.0"))
            release[0] = "1.1.0"
            alpha = build(worktree_path=self.alpha)
            self.assertEqual(extracts[3:], [("baselines", None), ("worktrees", "1.1.0")])
            revision = json.loads((Path(alpha["graph_json"]).parent / "revision.json").read_text(encoding="utf-8"))
            self.assertEqual((revision["graphify"], revision["baseline_head"]), ("1.1.0", head))
            release[0] = None  # an unreadable release never forces a rebuild
            self.assertTrue(graph.graph_status(self.primary, self.package, worktree_path=self.alpha)["verified"])
            release[0] = "1.2.0"
            status = graph.graph_status(self.primary, self.package, worktree_path=self.alpha)
            self.assertFalse(status["verified"])
            self.assertIn("Graphify release", status["reason"])


    def test_explicit_incomplete_baseline_recovers_when_release_is_unreadable(self):
        graph = helper()
        folder = self.placeholder_graph(graph, self.primary, "baselines")
        head = git(self.primary, "rev-parse", "HEAD")
        graph._write_revision(folder, self.primary.resolve(), "baselines", None, head, "main")
        (folder / ".graphify_build.json").write_text("interrupted fixture", encoding="utf-8")

        def extract(snapshot, out, executable):
            self.assertEqual(out, folder)
            self.assertTrue(all(not (out / name).exists()
                                for name in ("graph.json", "manifest.json", ".graphify_build.json")))
            write_fixture_graph_files(out)

        with mock.patch.object(graph, "graphify_version", return_value=None), \
                mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                mock.patch.object(graph, "_extract", side_effect=extract) as invoke:
            result = graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify", baseline_branch="main")
            self.assertEqual((result["status"], result["head"]), ("updated", head))
            self.assertTrue(graph.graph_status(self.primary, self.package, graphify_bin="fake-graphify")["verified"])
            current = graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify", baseline_branch="main")
            self.assertEqual(current["status"], "current")
            invoke.assert_called_once()

    def test_explicit_incomplete_worktree_reseeds_even_with_unknown_version_and_missing_manifest(self):
        graph = helper()
        old_seed = git(self.alpha, "rev-parse", "HEAD")
        new_seed = self.commit_file(self.primary, "baseline-only.py", "class BaselineOnly: pass\n")
        baseline = self.placeholder_graph(graph, self.primary, "baselines")
        folder = self.placeholder_graph(graph, self.alpha, "worktrees")
        (baseline / "manifest.json").write_text('{"seed": "baseline"}', encoding="utf-8")

        def extract(snapshot, out, executable):
            self.assertEqual(out, folder)
            for name in ("graph.json", "manifest.json"):
                self.assertEqual((out / name).read_bytes(), (baseline / name).read_bytes())
            self.assertFalse((out / ".graphify_build.json").exists())
            write_fixture_graph_files(out)

        with mock.patch.object(graph, "graphify_version", return_value=None), \
                mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                mock.patch.object(graph, "_extract", side_effect=extract) as invoke:
            for missing_manifest in (False, True):
                with self.subTest(missing_manifest=missing_manifest):
                    (folder / "graph.json").write_text('{"partial": true}', encoding="utf-8")
                    (folder / "manifest.json").write_text('{"partial": true}', encoding="utf-8")
                    if missing_manifest:
                        (folder / "manifest.json").unlink()
                    (folder / ".graphify_build.json").write_text("interrupted fixture", encoding="utf-8")
                    graph._write_revision(folder, self.alpha.resolve(), "worktrees", None, old_seed)
                    result = graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify",
                                               worktree_path=self.alpha, baseline_branch="main")
                    self.assertEqual((result["status"], result["head"], result["baseline_head"]),
                                     ("updated", old_seed, new_seed))
                    status = graph.graph_status(self.primary, self.package, worktree_path=self.alpha,
                                                graphify_bin="fake-graphify")
                    self.assertTrue(status["verified"])
                    self.assertEqual(status["baseline_head"], new_seed)
            self.assertEqual(invoke.call_count, 2)

    def test_complete_stale_worktree_still_uses_prior_index_with_unreadable_release(self):
        graph = helper()
        old_seed = git(self.primary, "rev-parse", "HEAD")
        folder = self.placeholder_graph(graph, self.alpha, "worktrees")
        (folder / "manifest.json").write_text('{"seed": "previous complete"}', encoding="utf-8")
        self.commit_file(self.primary, "baseline-only.py", "class BaselineOnly: pass\n")
        self.placeholder_graph(graph, self.primary, "baselines")
        selected_head = self.commit_file(self.alpha, "work-only.py", "class WorkOnly: pass\n")

        def extract(snapshot, out, executable):
            self.assertEqual(out, folder)
            self.assertEqual((out / "manifest.json").read_text(encoding="utf-8"), '{"seed": "previous complete"}')
            write_fixture_graph_files(out)

        with mock.patch.object(graph, "graphify_version", return_value=None), \
                mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                mock.patch.object(graph, "_extract", side_effect=extract) as invoke:
            result = graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify",
                                       worktree_path=self.alpha, baseline_branch="main")
            self.assertEqual((result["head"], result["baseline_head"]), (selected_head, old_seed))
            invoke.assert_called_once()

    def test_incomplete_worktree_preserves_seed_and_ownership_guards_before_recovery(self):
        graph = helper()
        head = git(self.primary, "rev-parse", "HEAD")
        self.placeholder_graph(graph, self.primary, "baselines")
        folder = self.placeholder_graph(graph, self.alpha, "worktrees")
        for version in (None, "1.0.0"):
            for seed in ("invalid-seed", "f" * len(head)):
                with self.subTest(version=version, seed=seed):
                    graph._write_revision(folder, self.alpha.resolve(), "worktrees", None, seed)
                    before = {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}
                    with mock.patch.object(graph, "graphify_version", return_value=version), \
                            mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                            mock.patch.object(graph, "_extract") as invoke:
                        with self.assertRaisesRegex(ValueError, "[Ii]nvalid seed baseline revision|Seed baseline revision"):
                            graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify",
                                              worktree_path=self.alpha, baseline_branch="main")
                        invoke.assert_not_called()
                    self.assertEqual({path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}, before)
        for foreign in (True, False):
            with self.subTest(foreign=foreign):
                if foreign:
                    graph._write_revision(folder, self.beta.resolve(), "worktrees", None, head)
                else:
                    (folder / "revision.json").unlink()
                before = {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}
                with mock.patch.object(graph, "graphify_version", return_value=None), \
                        mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                        mock.patch.object(graph, "_extract") as invoke:
                    with self.assertRaisesRegex(ValueError, "different source|lacks valid revision"):
                        graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify",
                                          worktree_path=self.alpha, baseline_branch="main")
                    invoke.assert_not_called()
                self.assertEqual({path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}, before)

    def test_observed_baseline_head_change_refuses_before_copying_a_new_worktree_seed(self):
        graph = helper()
        earlier = git(self.primary, "rev-parse", "HEAD")
        self.commit_file(self.primary, "baseline-only.py", "class BaselineOnly: pass\n")
        baseline = self.placeholder_graph(graph, self.primary, "baselines")
        selected = graph.graph_parent(self.alpha, self.package, "worktrees") / "graphify-out"
        original, observations = graph._clean_baseline, []

        def observe_earlier(path, branch):
            state = original(path, branch)
            observations.append(state["head"])
            if len(observations) == 1:
                return dict(state, head=earlier)
            return state

        before = {path.name: path.read_bytes() for path in baseline.iterdir() if path.is_file()}
        with mock.patch.object(graph, "_clean_baseline", side_effect=observe_earlier), \
                mock.patch.object(graph, "graphify_version", return_value=None), \
                mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                mock.patch.object(graph, "_extract") as invoke:
            with self.assertRaisesRegex(RuntimeError, "Baseline changed during validation"):
                graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify",
                                  worktree_path=self.alpha, baseline_branch="main")
            invoke.assert_not_called()
        self.assertFalse(selected.exists())
        self.assertEqual({path.name: path.read_bytes() for path in baseline.iterdir() if path.is_file()}, before)

    def test_observed_baseline_metadata_reread_change_refuses_before_copying_seed(self):
        graph = helper()
        baseline = self.placeholder_graph(graph, self.primary, "baselines")
        selected = graph.graph_parent(self.alpha, self.package, "worktrees") / "graphify-out"
        original = graph._metadata

        for rebuilt in (False, True):
            with self.subTest(rebuilt=rebuilt):
                if rebuilt:
                    self.commit_file(self.primary, "baseline-only.py", "class BaselineOnly: pass\n")
                expected = git(self.primary, "rev-parse", "HEAD")
                observations = []

                def reread(path):
                    data = original(path)
                    if path == baseline:
                        observations.append(data["head"])
                        if len(observations) == 3:
                            other = "f" * len(data["head"])
                            return dict(data, head=other, baseline_head=other)
                    return data

                def extract(snapshot, out, executable):
                    self.assertEqual(out, baseline)
                    write_fixture_graph_files(out)

                before = {path.name: path.read_bytes() for path in baseline.iterdir() if path.is_file()}
                with mock.patch.object(graph, "_metadata", side_effect=reread), \
                        mock.patch.object(graph, "graphify_version", return_value=None), \
                        mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                        mock.patch.object(graph, "_extract", side_effect=extract) as invoke:
                    with self.assertRaisesRegex(RuntimeError, "Baseline graph metadata changed during validation"):
                        graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify",
                                          worktree_path=self.alpha, baseline_branch="main")
                    self.assertEqual(invoke.call_count, int(rebuilt))
                self.assertFalse(selected.exists())
                if not rebuilt:
                    self.assertEqual({path.name: path.read_bytes() for path in baseline.iterdir() if path.is_file()}, before)
                else:
                    self.assertEqual((original(baseline)["head"], original(baseline)["baseline_head"]),
                                     (expected, expected))

    def test_observed_baseline_release_reread_change_refuses_only_if_version_known(self):
        graph = helper()
        baseline = self.placeholder_graph(graph, self.primary, "baselines")
        selected = graph.graph_parent(self.alpha, self.package, "worktrees") / "graphify-out"
        original, head = graph._metadata, git(self.primary, "rev-parse", "HEAD")
        before = {path.name: path.read_bytes() for path in baseline.iterdir() if path.is_file()}

        for version in ("1.0.0", None):
            with self.subTest(version=version):
                observations = []

                def reread(path):
                    data = original(path)
                    if path == baseline:
                        observations.append(data.get("graphify"))
                        if len(observations) == 3:
                            return dict(data, graphify="0.9.0")
                    return data

                def extract(snapshot, out, executable):
                    self.assertEqual(out, selected)
                    write_fixture_graph_files(out)

                with mock.patch.object(graph, "_metadata", side_effect=reread), \
                        mock.patch.object(graph, "graphify_version", return_value=version), \
                        mock.patch.object(graph.shutil, "which", return_value="fake-graphify"), \
                        mock.patch.object(graph, "_extract", side_effect=extract) as invoke:
                    if version:
                        with self.assertRaisesRegex(RuntimeError, "Baseline graph metadata changed during validation"):
                            graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify",
                                              worktree_path=self.alpha, baseline_branch="main")
                        invoke.assert_not_called()
                        self.assertFalse(selected.exists())
                    else:
                        result = graph.build_graph(self.primary, self.package, graphify_bin="fake-graphify",
                                                   worktree_path=self.alpha, baseline_branch="main")
                        self.assertEqual((result["status"], result["baseline_head"]), ("updated", head))
                        invoke.assert_called_once()
                        self.assertNotIn("graphify", original(selected))
                self.assertEqual({path.name: path.read_bytes() for path in baseline.iterdir() if path.is_file()}, before)

    def add_sources(self, checkout, *areas):
        for area, count in areas:
            folder = checkout / area
            folder.mkdir(parents=True, exist_ok=True)
            for i in range(count):
                (folder / f"part {i:03}.py").write_text(f"value = {i}\n", encoding="utf-8")
        git(checkout, "add", ".")
        git(checkout, "commit", "-qm", "source inventory fixture")

    def recommend(self, graph, **options):
        request = {"baseline_branch": "main", "clean_checkouts": True, **options}
        return graph.recommend_graph(self.primary, self.package, **request)

    def placeholder_graph(self, graph, source, scope):
        head = git(source, "rev-parse", "HEAD")
        seed = git(self.primary, "rev-parse", "HEAD")
        graph_dir = graph.graph_parent(source, self.package, scope) / "graphify-out"
        graph._identity(graph_dir, source.resolve(), scope, create=True)
        write_fixture_graph_files(graph_dir)
        graph._write_revision(graph_dir, source.resolve(), scope, head, seed,
                              "main" if scope == "baselines" else None, "1.0.0")
        return graph_dir

    def test_recommendation_suppresses_small_off_auto_and_unknown_cleanliness_without_io(self):
        graph = helper()
        with mock.patch.object(graph, "resolve_worktree", side_effect=AssertionError("unexpected Git probe")):
            for opts, decision in (
                ({"task_size": "small"}, "skip"), ({"mode": "off"}, "skip"),
                ({"mode": "auto"}, "skip"), ({"clean_checkouts": False}, "defer"),
                ({"baseline_branch": None}, "defer"),
            ):
                with self.subTest(opts=opts):
                    result = self.recommend(graph, **opts)
                    self.assertEqual((result["recommend"], result["decision"]), (False, decision))
        self.assertFalse((self.package / ".tinker").exists())

    def test_recommendation_large_threshold_without_graphify_or_repo_writes(self):
        graph = helper()
        self.add_sources(self.primary, ("src", 198))
        self.assertEqual(self.recommend(graph)["source_files"], 199)
        self.assertFalse(self.recommend(graph)["recommend"])
        head = self.commit_file(self.primary, "final.py", "value = 1\n")
        status = git(self.primary, "status", "--porcelain")
        registration = git(self.primary, "worktree", "list", "--porcelain")
        with mock.patch.object(graph, "graphify_version", side_effect=AssertionError("Graphify ran")), \
                mock.patch.object(graph, "_graphify", side_effect=AssertionError("Graphify ran")), \
                mock.patch.object(graph, "_state", side_effect=AssertionError("Git status reran")):
            result = self.recommend(graph)
        self.assertEqual((result["recommend"], result["source_files"], result["inventory_complete"]), (True, 200, True))
        self.assertNotIn("graph_json", result)
        self.assertNotIn("verified", result)
        self.assertEqual(git(self.primary, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.primary, "status", "--porcelain"), status)
        self.assertEqual(git(self.primary, "worktree", "list", "--porcelain"), registration)
        self.assertFalse((self.package / ".tinker").exists())
        self.assertFalse((self.primary / "graphify-out").exists())

    def test_recommendation_distributed_threshold_ignores_vendor_tests_and_untracked(self):
        graph = helper()
        self.add_sources(self.primary, ("packages/ui", 19), ("packages/api", 20), ("packages/data", 19),
                         ("vendor/dep", 45), ("packages/api/tests", 20), ("packages/api/dist", 15))
        (self.primary / "untracked.py").write_text("ignore me\n", encoding="utf-8")
        (self.primary / "ignored.py").write_text("ignore me too\n", encoding="utf-8")
        # Caller must defer on a dirty checkout. It never silently claims clean.
        self.assertEqual(self.recommend(graph, clean_checkouts=False)["decision"], "defer")
        (self.primary / "untracked.py").unlink()
        result = self.recommend(graph)
        self.assertEqual((result["recommend"], result["source_files"], result["source_areas"]), (False, 59, 3))
        self.commit_file(self.primary, "packages/ui/last.py", "")
        result = self.recommend(graph)
        self.assertEqual((result["recommend"], result["source_files"], result["source_areas"]), (True, 60, 3))

    def test_inventory_excludes_link_modes_generated_and_non_code_without_splitting_names(self):
        graph = helper()
        tree = b"".join(mode + b" blob " + b"0" * 40 + b"\t" + path + b"\0" for mode, path in (
            (b"100644", b"src/api/odd\nname.py"), (b"100755", b"src/api/space name.PY"),
            (b"100644", b"src/api/odd\tname.py"), (b"120000", b"src/api/outside.py"),
            (b"100644", b"src/api/ui.generated.ts"), (b"100644", b"src/api/asset.min.js"),
            (b"100644", b"src/api/README.md"), (b"100644", b"src/api/.secrets/fixture.py"),
        ))
        self.assertEqual(graph._source_inventory(tree), (3, 0))

    def test_prefix_budget_uses_proven_lower_bound_and_defers_if_inconclusive(self):
        graph = helper()
        self.add_sources(self.primary, ("src", 450))
        with mock.patch.object(graph, "PROBE_MAX_BYTES", 24000):
            result = self.recommend(graph)
        self.assertTrue(result["recommend"])
        self.assertFalse(result["inventory_complete"])
        self.assertGreaterEqual(result["source_files"], 200)
        self.assertLess(result["source_files"], 451)
        with mock.patch.object(graph, "PROBE_MAX_BYTES", 2000):
            result = self.recommend(graph)
        self.assertEqual((result["recommend"], result["decision"], result["inventory_complete"]),
                         (False, "defer", False))

    def test_recommendation_suppresses_current_and_off_base_but_offers_stale_cache(self):
        graph = helper()
        self.add_sources(self.primary, ("src", 199))
        self.placeholder_graph(graph, self.primary, "baselines")
        with mock.patch.object(graph, "graphify_version", side_effect=AssertionError("Graphify ran")):
            result = self.recommend(graph)
        self.assertFalse(result["recommend"])
        self.assertIn("already matches", result["reason"])
        self.commit_file(self.primary, "later.py", "")
        self.assertTrue(self.recommend(graph)["recommend"])
        git(self.primary, "switch", "-qc", "feature")
        self.assertEqual(self.recommend(graph)["decision"], "defer")

    def test_recommendation_uses_exact_worktree_inventory_and_cache(self):
        graph = helper()
        self.add_sources(self.alpha, ("src", 199))
        self.placeholder_graph(graph, self.primary, "baselines")
        self.assertFalse(self.recommend(graph)["recommend"])
        result = self.recommend(graph, worktree_path=self.alpha)
        self.assertEqual((result["recommend"], result["scope"], result["source_files"]), (True, "worktrees", 200))
        self.assertFalse(self.recommend(graph, worktree_path=self.beta)["recommend"])
        self.placeholder_graph(graph, self.alpha, "worktrees")
        self.assertFalse(self.recommend(graph, worktree_path=self.alpha)["recommend"])
        with self.assertRaisesRegex(ValueError, "registered linked worktree"):
            self.recommend(graph, worktree_path=self.product_repository("foreign", ["main"]))

    def test_recommendation_does_not_read_linked_or_unbounded_graph_metadata(self):
        graph = helper()
        graph_dir = self.placeholder_graph(graph, self.primary, "baselines")
        identity = graph_dir / "source.json"
        identity.write_bytes(b" " * (graph.MAX_GRAPH_METADATA_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "Invalid graph source identity"):
            self.recommend(graph)
        identity.unlink()
        sentinel = self.package / "sentinel.json"
        sentinel.write_text("outside graph metadata", encoding="utf-8")
        try:
            os.link(sentinel, identity)
        except OSError as exc:
            self.skipTest(f"hardlinks unavailable: {exc}")
        with mock.patch.object(graph, "_read_graph_metadata", side_effect=AssertionError("linked metadata was read")):
            with self.assertRaisesRegex(ValueError, "linked graph file"):
                self.recommend(graph)

    def test_recommendation_ignores_inherited_repo_overrides_and_keeps_scope(self):
        graph = helper()
        foreign = self.product_repository("foreign with spaces", ["main"])
        self.add_sources(foreign, ("src", 199))
        with mock.patch.dict(os.environ, {"GIT_DIR": str(foreign / ".git"), "GIT_WORK_TREE": str(foreign),
                                          "GIT_INDEX_FILE": str(foreign / ".git" / "index")}):
            result = self.recommend(graph)
        self.assertEqual((result["recommend"], result["source_files"]), (False, 1))

    def test_recommendation_rejects_git_worktree_redirection_to_parent_checkout(self):
        graph = helper()
        nested = self.primary / "nested"
        nested.mkdir()
        git(nested, "init", "-q", "-b", "main")
        git(nested, "config", "core.worktree", str(self.primary))
        with self.assertRaisesRegex(ValueError, "does not match the requested checkout identity"):
            graph.recommend_graph(nested, self.package, baseline_branch="main", clean_checkouts=True)

    def test_explicit_graph_commands_ignore_inherited_repo_overrides(self):
        graph = helper()
        foreign = self.product_repository("foreign with spaces", ["main"])
        foreign_alpha = Path(self.temporary.name) / "foreign-ticket-77-a"
        git(foreign, "worktree", "add", "-qb", "ticket-77-a", str(foreign_alpha), "HEAD")
        # Distinct graph cache with a sentinel; cleanup by ticket must remove only
        # the cache of the explicitly selected repository's linked checkout.
        for source in (self.alpha, foreign_alpha):
            directory = graph.graph_parent(source, self.package, "worktrees") / "graphify-out"
            graph._identity(directory, source.resolve(), "worktrees", create=True)
            (directory / "cache").mkdir()
            (directory / "cache" / "keep").write_text("cache", encoding="utf-8")
        foreign_cache = graph.graph_parent(foreign_alpha, self.package, "worktrees") / "graphify-out" / "cache"
        local_cache = graph.graph_parent(self.alpha, self.package, "worktrees") / "graphify-out" / "cache"
        inherited = {"GIT_DIR": str(foreign / ".git"), "GIT_WORK_TREE": str(foreign),
                     "GIT_INDEX_FILE": str(foreign / ".git" / "index"),
                     "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.worktree", "GIT_CONFIG_VALUE_0": str(foreign)}
        self.local_head = self.commit_file(self.alpha, "a.py", "a = 1\n")
        with mock.patch.dict(os.environ, inherited):
            self.assertEqual(graph.graph_status(self.primary, self.package)["source"], str(self.primary.resolve()))
            self.assertEqual(graph._state(self.alpha)["head"], self.local_head)
            self.assertEqual(graph.cleanup_graph(self.primary, self.package, ticket="ticket-77-a")["source"],
                             str(self.alpha.resolve()))
        self.assertTrue(foreign_cache.is_dir())
        self.assertFalse(local_cache.exists())

    def test_explicit_graph_rejects_git_worktree_redirection_to_parent_checkout(self):
        graph = helper()
        nested = self.primary / "nested"
        nested.mkdir()
        git(nested, "init", "-q", "-b", "main")
        git(nested, "config", "core.worktree", str(self.primary))
        with self.assertRaisesRegex(ValueError, "does not match the requested checkout identity"):
            graph.graph_status(nested, self.package)

    def test_recommendation_cli_is_advisory_in_json_and_does_not_build(self):
        repo = self.product_repository("product with spaces", ["release"])
        self.add_sources(repo, ("src", 199))
        cmd = [sys.executable, str(SCRIPT), str(repo), "--action", "recommend",
               "--baseline-branch", "release", "--clean-checkouts", "--task-size", "broad"]
        run = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertTrue(result["recommend"])
        self.assertEqual(result["source_files"], 200)
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertFalse((repo / "graphify-out").exists())


if __name__ == "__main__":
    unittest.main()
