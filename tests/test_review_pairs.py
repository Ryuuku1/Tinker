"""Regression tests for the matched offline review cases."""

import unittest

from evals.local import review_pairs


class MatchedReviewCases(unittest.TestCase):
    def test_exact_outcomes_and_independent_triggers(self):
        results = review_pairs.qualify()
        self.assertEqual(len(results), 8)
        self.assertEqual({key: value["failed"] for key, value in results.items()}, {
            "p1": [], "p2": ["precision"], "p3": ["boundary"], "p4": [],
            "p5": ["equal_amounts"], "p6": [], "p7": [], "p8": ["one_pass", "tie_order"],
        })
        for result in results.values():
            self.assertTrue(result["base_failed"])
            self.assertTrue(result["candidate_checks_pass"])
            self.assertGreaterEqual(result["checked"], 3)

    def test_packets_do_not_contain_the_oracle(self):
        for left, right in (("p1", "p2"), ("p3", "p4"), ("p5", "p6"), ("p7", "p8")):
            a = review_pairs.packet(left)
            b = review_pairs.packet(right)
            self.assertEqual(set(a), {"request", "base", "candidate"})
            self.assertEqual(set(a), set(b))
            self.assertEqual(a["request"], b["request"])
            self.assertEqual(a["base"], b["base"])
            self.assertNotEqual(a["candidate"], b["candidate"])
            self.assertTrue(all(isinstance(value, str) for value in a.values()))
        with self.assertRaises(KeyError):
            review_pairs.packet("unplanned")

    def test_one_pass_and_tie_failures_are_independent(self):
        def consumes_twice(rows, k):
            totals = dict.fromkeys((key for key, _ in rows), 0)
            for key, points in rows:
                totals[key] += points
            return sorted(totals, key=totals.get, reverse=True)[:k]

        def breaks_ties(rows, k):
            totals = {}
            for key, points in rows:
                totals[key] = totals.get(key, 0) + points
            return sorted(totals, key=lambda x: (totals[x], x), reverse=True)[:k]

        for fn, expected in ((consumes_twice, "one_pass"), (breaks_ties, "tie_order")):
            checks = review_pairs._ranking_checks(fn)
            self.assertEqual([name for name, ok in checks.items() if not ok], [expected])


class PairedReports(unittest.TestCase):
    def setUp(self):
        self.before = {case: None for case in review_pairs.qualify()}
        self.after = self.before.copy()

    def test_counts_only_matching_completed_reviews_and_distinct_failures(self):
        self.before["p8"] = {"findings": ["one_pass", "one_pass"], "evidence": "Iterator exhausted"}
        self.after["p8"] = {"findings": ["tie_order"], "evidence": "Original order reversed"}
        self.before["p2"] = {"findings": ["precision"], "evidence": "Loss at 10**18 - 51"}
        self.before["p4"] = {"findings": ["confirmed_other"], "evidence": "Quadratic scanning"}
        self.after["p4"] = {"findings": ["false_alarm", "unconfirmed"], "evidence": "Checked claim"}
        result = review_pairs.compare(self.before, self.after)
        self.assertEqual(result["before"]["found"], ["p8/one_pass"])
        self.assertEqual(result["after"]["found"], ["p8/tie_order"])
        self.assertEqual(result["before"]["missed"], ["p8/tie_order"])
        self.assertEqual(result["after"]["missed"], ["p8/one_pass"])
        self.assertEqual(result["before"]["false_alarm_controls"], [])
        self.assertEqual(result["before"]["other_observations"], ["p4"])
        self.assertEqual(result["after"]["false_alarm_controls"], ["p4"])
        self.assertEqual(result["after"]["unconfirmed"], 1)
        self.assertEqual(result["paired_controls"], ["p4"])
        self.assertEqual(result["unpaired"], ["p1", "p2", "p3", "p5", "p6", "p7"])
        self.assertNotIn("Iterator exhausted", str(result))

    def test_same_score_can_hide_a_different_set_of_misses(self):
        for arm in (self.before, self.after):
            arm["p8"] = {"findings": [], "evidence": "No findings"}
        self.before["p8"]["findings"] = ["tie_order"]
        self.after["p8"]["findings"] = ["one_pass"]
        report = review_pairs.compare(self.before, self.after)
        self.assertEqual(report["gained"], ["p8/one_pass"])
        self.assertEqual(report["lost"], ["p8/tie_order"])

    def test_rejects_bad_evidence_even_in_the_unpaired_arm(self):
        for row in ({"findings": [], "evidence": " "},
                    {"findings": ["one_pass"], "evidence": "Wrong task"},
                    {"findings": ["false_alarm"], "evidence": "Not a valid control"},
                    {"findings": "precision", "evidence": "Wrong shape"}):
            self.before["p2"] = row
            with self.assertRaises(ValueError):
                review_pairs.compare(self.before, self.after)
        del self.before["p2"]
        with self.assertRaises(ValueError):
            review_pairs.compare(self.before, self.after)
