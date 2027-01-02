"""Offline unit controls for the optional local graph study; no Graphify invocation."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals" / "local"))
import graph_search as study  # noqa: E402


class GraphSearchStudyTests(unittest.TestCase):
    def test_schedule_is_seeded_and_has_one_of_each_arm_per_repeat(self):
        plan = study.schedule(3, 1729)
        self.assertEqual(plan, study.schedule(3, 1729))
        self.assertNotEqual(plan, study.schedule(3, 20))
        pairs = [(scope, arm) for scope, arms in study.ARMS.items() for arm in arms]
        for repeat in range(1, 4):
            self.assertCountEqual([(scope, arm) for scope, arm, n in plan if n == repeat], pairs)

    def test_summary_separates_arms_and_does_not_count_an_incomplete_run(self):
        def row(arm, ms, size, complete):
            return {"scope": "cross_module", "arm": arm, "ms": ms, "bytes": size, "complete": complete}
        result = study.summarize([
            row("graph_seed", 3, 100, True), row("rg_seed", 1, 20, False),
            row("graph_seed", 7, 120, False), row("rg_oracle", 2, 30, True),
        ])
        self.assertEqual(result, [
            {"scope": "cross_module", "arm": "graph_seed", "runs": 2, "complete_runs": 1,
             "median_ms": 5, "median_bytes": 110},
            {"scope": "cross_module", "arm": "rg_oracle", "runs": 1, "complete_runs": 1,
             "median_ms": 2, "median_bytes": 30},
            {"scope": "cross_module", "arm": "rg_seed", "runs": 1, "complete_runs": 0,
             "median_ms": 1, "median_bytes": 20},
        ])

    def test_graph_score_requires_definition_locations_and_directed_extracted_edges(self):
        output = ("NODE checkout_total() [src=sales/checkout.py loc=L3 community=0]\n"
                  "NODE price_after_discount() [src=pricing/quote.py loc=L3 community=0]\n"
                  "NODE add_tax() [src=tax/rules.py loc=L1 community=0]\n"
                  "EDGE checkout_total() --calls [EXTRACTED context=call]--> price_after_discount() at=sales/checkout.py:L4\n"
                  "EDGE price_after_discount() --calls [EXTRACTED context=call]--> add_tax() at=pricing/quote.py:L4\n")
        self.assertTrue(study.evaluate("cross_module", study.graph_facts(output))["complete"])
        for bad in (
            "checkout_total price_after_discount add_tax",  # present as words, not evidence
            output.replace("loc=L3", "loc=L9"),
            output.replace("src=tax/rules.py", "src=unrelated/rules.py"),
            output.replace("--calls [EXTRACTED", "--imports [EXTRACTED"),
            output.replace("--calls [EXTRACTED", "--calls [INFERRED"),
            output.replace("--calls [EXTRACTED", "--calls [EXTRACTED_INFERRED"),
            output.replace("--calls [EXTRACTED", "--calls [EXTRACTEDNESS"),
            output.replace("EDGE price_after_discount() --calls", "EDGE add_tax() --calls"),
        ):
            with self.subTest(bad=bad):
                self.assertFalse(study.evaluate("cross_module", study.graph_facts(bad))["complete"])
        self.assertTrue(study.evaluate("narrow", study.graph_facts(output))["complete"])

    def test_fact_labels_keep_completeness_and_distinguish_extras(self):
        required = set(study.NARROW)
        other_correct = {"def add_tax tax/rules.py:1", "def pricing_step_18 pricing/service_18.py:1"}
        false = {"def checkout_total sales/checkout.py:99",
                 "call checkout_total -> add_tax sales/checkout.py:4"}
        self.assertEqual(len(study.FIXTURE_FACTS), 62)
        self.assertEqual(study.evaluate("narrow", required | other_correct | false), {
            "found": sorted(required), "missing": [], "other_facts": sorted(other_correct | false),
            "complete": True, "correct_extra_facts": sorted(other_correct),
            "false_fixture_facts": sorted(false),
        })
        empty = study.evaluate("cross_module", set())
        self.assertEqual(empty["missing"], sorted(study.BROAD))
        self.assertFalse(empty["complete"])
        self.assertEqual(empty["correct_extra_facts"], [])
        self.assertEqual(empty["false_fixture_facts"], [])

    def test_common_budget_is_utf8_whole_line_prefix_not_a_selection(self):
        first = "NODE checkout_total() [src=sales/checkout.py loc=L3]\n"
        blocked = "é" * 100 + "\n"
        last = "NODE add_tax() [src=tax/rules.py loc=L1]\n"
        output = first + blocked + last
        # The last record would fit if the middle line were skipped. Do not select
        # facts opportunistically, and do not count Unicode characters as bytes.
        cap = len((first + last).encode("utf-8"))
        result = study.bounded_context("narrow", "graph_seed", output, cap)
        self.assertEqual(result["retained_bytes"], len(first.encode("utf-8")))
        self.assertTrue(result["truncated"])
        self.assertEqual(result["found"], list(study.NARROW))
        self.assertEqual(result["correct_extra_facts"], [])
        exact = study.bounded_context("narrow", "graph_seed", output, len(output.encode("utf-8")))
        self.assertEqual(exact["retained_bytes"], len(output.encode("utf-8")))
        self.assertFalse(exact["truncated"])
        self.assertEqual(exact["correct_extra_facts"], ["def add_tax tax/rules.py:1"])
        unicode_line = "é\n"
        self.assertEqual(study.bounded_context("narrow", "graph_seed", unicode_line, 2)["retained_bytes"], 0)
        self.assertEqual(study.bounded_context("narrow", "graph_seed", unicode_line, 3)["retained_bytes"], 3)
        empty = study.bounded_context("narrow", "graph_seed", output, 0)
        self.assertTrue(empty["truncated"])
        self.assertEqual(empty["found"], [])
        with self.assertRaises(ValueError):
            study.bounded_context("narrow", "graph_seed", output, -1)

    def test_common_budget_grades_the_actual_arm_prefix(self):
        first = "./sales/checkout.py:3:def checkout_total(value):\n"
        output = first + "./sales/checkout.py-4-    return price_after_discount(value)\n"
        short = study.bounded_context("cross_module", "rg_seed", output, len(first.encode("utf-8")))
        self.assertEqual(short["found"], list(study.NARROW))
        self.assertTrue(short["truncated"])
        broad = study.bounded_context("cross_module", "rg_oracle", output)
        self.assertEqual(broad["found"], sorted([*study.NARROW, study.BROAD[3]]))
        self.assertFalse(broad["complete"])
        self.assertFalse(broad["truncated"])
        self.assertEqual(broad["false_fixture_facts"], [])

    def test_source_discovery_follows_actual_calls_not_the_oracle(self):
        samples = {
            study.SEED: "./sales/checkout.py:3:def checkout_total(value):\n"
                        "./sales/checkout.py-4-    return custom_route(value)\n",
            "custom_route": "./pricing/route.py:7:def custom_route(value):\n"
                            "./pricing/route.py-8-    return custom_tax(value)\n",
            "custom_tax": "./tax/value.py:2:def custom_tax(value):\n"
                          "./tax/value.py-3-    return value * 1.23\n",
        }
        seen = []

        def run(args, **kw):
            expression = args[-2]
            identifier = expression.removeprefix("^def ").removesuffix(r"\(")
            seen.append(identifier)
            return subprocess.CompletedProcess(args, 0, samples[identifier].encode(), b"")

        with mock.patch.object(study.subprocess, "run", side_effect=run):
            output, facts, terms = study.search_rg(Path("."), "rg", "cross_module")
        self.assertEqual(seen, [study.SEED, "custom_route", "custom_tax"])
        self.assertEqual(facts, {
            "def checkout_total sales/checkout.py:3", "def custom_route pricing/route.py:7",
            "def custom_tax tax/value.py:2", "call checkout_total -> custom_route sales/checkout.py:4",
            "call custom_route -> custom_tax pricing/route.py:8",
        })
        self.assertEqual(terms, sorted(seen))
        self.assertFalse(study.evaluate("cross_module", facts)["complete"])
        self.assertEqual(output, "".join(samples[x] for x in seen))

    def test_source_context_must_belong_to_definition(self):
        facts, names = study.source_facts(
            r".\sales\checkout.py:3:def checkout_total(value):" + "\n"
            r".\other\checkout.py-4-    return add_tax(value)" + "\n")
        self.assertEqual(facts, {"def checkout_total sales/checkout.py:3"})
        self.assertEqual(names, [])

    def test_isolated_environment_does_not_carry_configuration_or_key(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
            "FAKE_API_KEY": "not-a-secret-sentinel", "HOME": "user-home", "GIT_DIR": "unrelated",
            "GRAPHIFY_BACKEND": "remote", "RIPGREP_CONFIG_PATH": "other",
        }):
            root = Path(tmp)
            env = study.isolated_environment(root, [sys.executable])
            self.assertNotIn("FAKE_API_KEY", env)
            self.assertNotIn("GIT_DIR", env)
            self.assertNotIn("RIPGREP_CONFIG_PATH", env)
            self.assertEqual(env["HOME"], str(root / "home"))
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(env["GRAPHIFY_BACKEND"], "none")
            self.assertEqual(env["GRAPHIFY_QUERY_LOG_DISABLE"], "1")

    def test_cli_refuses_missing_graphify_before_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, str(ROOT / "evals" / "local" / "graph_search.py"),
                                     "--graphify-bin", str(Path(tmp) / "missing-graphify")],
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("is missing", result.stderr)
