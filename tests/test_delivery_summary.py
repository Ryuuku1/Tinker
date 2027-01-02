"""Synthetic arithmetic and validation checks for the optional delivery study."""
import copy
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals" / "local"))
import delivery_summary as study  # noqa: E402


def receipt(name, tokens, **overrides):
    return {"receipt_id": name, "scope": "exclusive", "input": tokens,
            "cache_read": 0, "cache_write": 0, "output": 0, **overrides}


def task(name, outcome, receipts, **overrides):
    return {"task_id": name, "outcome": outcome, "elapsed_minutes": 5,
            "active_minutes": 2, "inventory_complete": True,
            "receipts": receipts, **overrides}


def arm(*tasks, **identity_overrides):
    return {"identity": {"provider": "synthetic", "model": "same",
                         "tokenizer": "same", **identity_overrides}, "tasks": list(tasks)}


class DeliverySummaryTests(unittest.TestCase):
    def setUp(self):
        self.planned = ["one"]
        self.a = arm(task("one", "accepted", [receipt("a1", 10)]))
        self.b = arm(task("one", "accepted", [receipt("b1", 12)]))

    def result(self):
        return study.summarize_pairs(self.planned, self.a, self.b)

    def test_all_assigned_work_counts_not_only_accepted_attempts(self):
        ids = ["one", "two", "three", "four"]
        a = arm(*[task(name, outcome, [receipt("a" + name, total)])
                  for name, outcome, total in zip(ids,
                     ["accepted", "accepted", "accepted", "rejected"], [100, 100, 100, 90])])
        b = arm(*[task(name, outcome, [receipt("b" + name, total)])
                  for name, outcome, total in zip(ids,
                     ["accepted", "accepted", "rejected", "timeout"], [60, 60, 200, 200])])
        result = study.summarize_pairs(ids, a, b)
        left, right = result["baseline"], result["candidate"]
        self.assertEqual(left["tokens_per_accepted"], {"tokens": 390, "accepted": 3})
        self.assertEqual(right["tokens_per_accepted"], {"tokens": 520, "accepted": 2})
        self.assertEqual(right["outcomes"]["timeout"], 1)
        self.assertEqual(result["acceptance_pairs"],
                         {"both": 2, "baseline_only": 1, "candidate_only": 0, "neither": 1})
        self.assertEqual(left["assigned"], 4)
        self.assertEqual(left["elapsed_minutes"]["total"], 20)
        self.assertEqual(left["active_minutes"]["total"], 8)

    def test_retry_review_and_components_are_accounted_once(self):
        self.a["tasks"][0]["receipts"] = [receipt("attempt-1", 10, output=2),
                                          receipt("retry-1", 7, cache_read=11),
                                          receipt("review-1", 3, cache_write=4, output=5)]
        left = self.result()["baseline"]
        self.assertEqual(left["total_tokens"], 42)
        self.assertEqual(left["listed_receipts"], 3)
        self.assertEqual([left["token_components"][key]["total"] for key in study.TOKEN_FIELDS],
                         [20, 11, 4, 7])

    def test_zero_accepted_undefined_ratio_not_zero_spend(self):
        self.a["tasks"][0]["outcome"] = "timeout"
        left = self.result()["baseline"]
        self.assertIsNone(left["tokens_per_accepted"])
        self.assertEqual(left["total_tokens"], 10)

    def test_known_and_unknown_receipts_and_inventory_are_distinct(self):
        self.a["tasks"][0]["receipts"].append(receipt("unknown", None, output=None))
        left = self.result()["baseline"]
        component = left["token_components"]["input"]
        self.assertEqual(component, {"known_subtotal": 10, "known_records": 1,
                                    "unknown_records": 1, "total": None})
        self.assertIsNone(left["total_tokens"])
        self.assertIsNone(left["tokens_per_accepted"])
        self.assertEqual(left["token_components"]["cache_read"]["total"], 0)
        self.a["tasks"][0]["inventory_complete"] = False
        left = self.result()["baseline"]
        self.assertEqual(left["inventory_complete_tasks"], 0)
        self.assertIsNone(left["token_components"]["cache_read"]["total"])

    def test_empty_incomplete_inventory_vs_attested_no_calls(self):
        self.a["tasks"][0].update(inventory_complete=False, receipts=[])
        left = self.result()["baseline"]
        self.assertIsNone(left["total_tokens"])
        self.assertIsNone(left["token_components"]["input"]["known_subtotal"])
        self.a["tasks"][0]["inventory_complete"] = True
        left = self.result()["baseline"]
        self.assertEqual(left["tokens_per_accepted"], {"tokens": 0, "accepted": 1})

    def test_unresolved_and_infrastructure_cost_and_time_are_retained(self):
        self.planned.append("two")
        self.a["tasks"].append(task("two", "unresolved", [receipt("a2", 7)],
                                    elapsed_minutes=None, active_minutes=1))
        self.b["tasks"].append(task("two", "infrastructure_invalid", [receipt("b2", 3)],
                                    elapsed_minutes=2, active_minutes=None))
        result = self.result()
        self.assertEqual(result["baseline"]["total_tokens"], 17)
        self.assertEqual(result["candidate"]["total_tokens"], 15)
        self.assertEqual(result["baseline"]["outcomes"]["unresolved"], 1)
        self.assertEqual(result["candidate"]["outcomes"]["infrastructure_invalid"], 1)
        self.assertIsNone(result["baseline"]["elapsed_minutes"]["total"])
        self.assertEqual(result["baseline"]["elapsed_minutes"]["known_subtotal"], 5)
        self.assertEqual(result["baseline"]["active_minutes"]["total"], 3)
        self.assertIsNone(result["candidate"]["active_minutes"]["total"])
        self.assertEqual(result["acceptance_pairs"]["neither"], 1)

    def test_identity_mismatch_cannot_be_compared(self):
        for field in ("provider", "model", "tokenizer"):
            with self.subTest(field=field):
                self.b["identity"][field] = "different"
                with self.assertRaises(ValueError):
                    self.result()
                self.b["identity"][field] = self.a["identity"][field]

    def test_cohort_must_be_predeclared_unique_and_complete(self):
        for planned in ([], ("one",), ["one", "one"], ["one", "two"], ["other"], [None]):
            with self.subTest(planned=planned), self.assertRaises(ValueError):
                study.summarize_pairs(planned, self.a, self.b)
        self.a["tasks"].append(copy.deepcopy(self.a["tasks"][0]))
        with self.assertRaises(ValueError):
            self.result()

    def test_duplicate_receipt_ids_within_or_between_arms(self):
        self.a["tasks"][0]["receipts"].append(receipt("a1", 20))
        with self.assertRaises(ValueError):
            self.result()
        self.a["tasks"][0]["receipts"].pop()
        self.b["tasks"][0]["receipts"][0]["receipt_id"] = "a1"
        with self.assertRaises(ValueError):
            self.result()

    def test_bad_receipts_including_rollups_rejected(self):
        row = self.a["tasks"][0]["receipts"][0]
        for field in study.TOKEN_FIELDS:
            for bad in (-1, True, 0.0, float("nan"), float("inf"), "0"):
                with self.subTest(field=field, bad=bad):
                    old = row[field]
                    row[field] = bad
                    with self.assertRaises(ValueError):
                        self.result()
                    row[field] = old
        for bad in ("inclusive", None, False):
            row["scope"] = bad
            with self.assertRaises(ValueError):
                self.result()
        row["scope"] = "exclusive"
        row["inclusive_total"] = 10
        with self.assertRaises(ValueError):
            self.result()

    def test_strict_missing_or_malformed_fields(self):
        row = self.a["tasks"][0]
        for bad in (None, 1, "unknown"):
            row["inventory_complete"] = bad
            with self.assertRaises(ValueError):
                self.result()
        row["inventory_complete"] = True
        for bad in (None, [], "pass"):
            row["outcome"] = bad
            with self.assertRaises(ValueError):
                self.result()
        row["outcome"] = "accepted"
        row["receipts"][0].pop("cache_write")
        with self.assertRaises(ValueError):
            self.result()

    def test_minutes_are_finite_nonnegative_and_single_operator_bounded(self):
        row = self.a["tasks"][0]
        for bad in (-1, False, float("nan"), float("inf"), 10 ** 400, "1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                row["elapsed_minutes"] = bad
                self.result()
        row["elapsed_minutes"] = 1
        with self.assertRaises(ValueError):
            self.result()
        row["elapsed_minutes"] = 1e308
        self.planned.append("two")
        self.a["tasks"].append(task("two", "accepted", [receipt("a2", 1)], elapsed_minutes=1e308))
        self.b["tasks"].append(task("two", "accepted", [receipt("b2", 1)]))
        with self.assertRaises(ValueError):
            self.result()

    def test_exact_ratio_handles_arbitrary_integer_and_input_is_not_mutated(self):
        self.a["tasks"][0]["receipts"][0]["input"] = 10 ** 400
        original = copy.deepcopy((self.planned, self.a, self.b))
        left = self.result()["baseline"]
        self.assertEqual(left["tokens_per_accepted"], {"tokens": 10 ** 400, "accepted": 1})
        self.assertEqual((self.planned, self.a, self.b), original)


if __name__ == "__main__":
    unittest.main()
