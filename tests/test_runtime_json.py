"""Ordinary local JSON shapes exercise the reader contract with a tiny test budget."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "tinker_runtime.py"


def load_module():
    spec = importlib.util.spec_from_file_location("runtime_json_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RuntimeJsonValidationTests(unittest.TestCase):
    def setUp(self):
        self.runtime = load_module()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "record.json"

    def write(self, value):
        self.path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def test_json_punctuation_inside_strings_does_not_count_as_nesting(self):
        value = {"rows": [{"text": 'Aspas " e barras \\ [ ] { } — revisão'}]}
        self.write(value)
        with mock.patch.object(self.runtime, "_MAX_RUNTIME_JSON_DEPTH", 3):
            self.assertEqual(self.runtime.read_json(self.path), value)
            self.assertEqual(self.runtime.read_state(self.path), ("ok", value))

    def test_configured_boundary_is_consistent_across_both_readers(self):
        ordinary = {"rows": [{"details": {"label": "Example"}}]}
        self.write(ordinary)
        with mock.patch.object(self.runtime, "_MAX_RUNTIME_JSON_DEPTH", 4):
            self.assertEqual(self.runtime.read_json(self.path), ordinary)
            self.assertEqual(self.runtime.read_state(self.path), ("ok", ordinary))
        with mock.patch.object(self.runtime, "_MAX_RUNTIME_JSON_DEPTH", 3):
            # The same small, ordinary shape now exceeds our test-only limit.
            with mock.patch.object(self.runtime.json, "loads", wraps=json.loads) as decoder:
                self.assertIsNone(self.runtime.read_json(self.path))
                self.assertEqual(self.runtime.read_state(self.path), ("unreadable", None))
                decoder.assert_not_called()

    def test_missing_invalid_and_non_object_results_keep_their_contract(self):
        self.assertIsNone(self.runtime.read_json(self.path))
        self.assertEqual(self.runtime.read_state(self.path), ("missing", None))
        self.path.write_text("{", encoding="utf-8")
        self.assertIsNone(self.runtime.read_json(self.path))
        self.assertEqual(self.runtime.read_state(self.path), ("unreadable", None))
        for value in (["Example"], "Example", 42, False, None):
            with self.subTest(value=value):
                self.write(value)
                self.assertEqual(self.runtime.read_json(self.path), value)
                self.assertEqual(self.runtime.read_state(self.path), ("unreadable", None))

    def test_decoder_recursion_error_retains_the_existing_failure_result(self):
        self.write({"label": "Example"})
        with mock.patch.object(self.runtime.json, "loads", side_effect=RecursionError):
            self.assertIsNone(self.runtime.read_json(self.path))
            self.assertEqual(self.runtime.read_state(self.path), ("unreadable", None))

