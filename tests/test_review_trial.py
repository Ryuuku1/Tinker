"""Offline exercises with invented adjudications, never live reviewer results."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from evals.local import review_scope, review_trial


class ReviewTrialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "trial"
        review_trial.prepare(self.root)
        self.sheet = self.root / "results.json"
        self.rows = json.loads(self.sheet.read_text(encoding="utf-8"))
        self.by_case = {row["case_id"]: row for row in self.rows}

    def report(self):
        self.sheet.write_text(json.dumps(self.rows), encoding="utf-8")
        return review_trial.summarize(self.root)

    def test_packets_are_unlabeled_and_complete_and_cannot_be_overwritten(self):
        self.assertEqual(set(self.by_case), set(review_scope.qualify()["controls"]))
        names = {p.name for p in (self.root / "packets").iterdir()}
        self.assertEqual(len(names), 4)
        self.assertEqual(names, {row["packet"] for row in self.rows})
        for row in self.rows:
            self.assertRegex(row["packet"], r"^[a-f0-9]{32}\.json$")
            path = self.root / "packets" / row["packet"]
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             review_scope.review_packet(row["case_id"]))
        with self.assertRaises(FileExistsError):
            review_trial.prepare(self.root)
        self.assertEqual(self.report()["statuses"]["pending"], 4)

    def test_each_defect_and_each_correct_control_count_at_most_once(self):
        for row in self.rows:
            row["status"] = "complete"
        self.by_case["case-02"]["findings"] = [
            {"verdict": "partial_page", "evidence": "11 items at size 5 still returns 2"},
            {"verdict": "partial_page", "evidence": "6 items at size 5 returns 1"},
        ]
        self.by_case["case-04"]["findings"] = [
            {"verdict": "false_alarm", "evidence": "Original checks were preserved"},
            {"verdict": "false_alarm", "evidence": "6 items correctly uses 2 pages"},
        ]
        self.by_case["case-01"]["findings"] = [
            {"verdict": "unconfirmed", "evidence": "Unverified performance claim"},
        ]
        report = self.report()
        self.assertEqual(report["found"], ["case-02"])
        self.assertEqual(report["missed"], ["case-03"])
        self.assertEqual(report["false_alarm_controls"], ["case-04"])
        self.assertEqual(report["completed_correct_controls"], 2)
        self.assertEqual(report["unconfirmed_findings"], 1)
        self.assertNotIn("performance claim", json.dumps(report))

    def test_missing_reviews_are_neither_misses_nor_clean_controls(self):
        self.by_case["case-01"]["status"] = "incomplete"
        self.by_case["case-02"]["status"] = "infrastructure_invalid"
        self.by_case["case-03"].update(status="complete", findings=[
            {"verdict": "invalid_size", "evidence": "Size zero returns pages instead of raising"}
        ])
        report = self.report()
        self.assertEqual(report["statuses"], {
            "pending": 1, "incomplete": 1, "infrastructure_invalid": 1, "complete": 1,
        })
        self.assertEqual(report["found"], ["case-03"])
        self.assertEqual(report["missed"], [])
        self.assertEqual(report["completed_correct_controls"], 0)

    def test_invalid_cohort_or_wrong_packet_is_refused(self):
        original = self.rows.copy()
        for bad in (original[:-1], original + [original[0]], original[:-1] + [original[0]]):
            self.rows = bad
            with self.assertRaises(ValueError):
                self.report()
        self.rows = original
        first, second = self.rows[:2]
        first["packet"], second["packet"] = second["packet"], first["packet"]
        with self.assertRaises(ValueError):
            self.report()
        first["packet"] = "../results.json"
        with self.assertRaises(ValueError):
            self.report()

    def test_edited_packet_is_never_used_as_a_new_control(self):
        path = self.root / "packets" / self.rows[0]["packet"]
        path.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.report()

    def test_changed_qualification_blocks_an_existing_and_a_new_trial(self):
        changed = review_scope.qualify()
        changed["controls"]["case-04"]["required_pagination_mismatches"] = 1
        fresh = self.root.parent / "fresh"
        with mock.patch.object(review_scope, "qualify", return_value=changed):
            with self.assertRaisesRegex(ValueError, "case-04"):
                self.report()
            with self.assertRaisesRegex(ValueError, "case-04"):
                review_trial.prepare(fresh)
        self.assertFalse(fresh.exists())

    def test_no_findings_can_be_a_completed_review(self):
        for row in self.rows:
            row.update(status="complete", no_findings_evidence="Private reviewer rationale")
        report = self.report()
        self.assertEqual(report["missed"], ["case-02", "case-03"])
        self.assertEqual(report["found"], [])
        self.assertEqual(report["completed_correct_controls"], 2)
        self.assertEqual(report["false_alarm_controls"], [])
        self.assertEqual(report["no_findings"], sorted(self.by_case))
        self.assertNotIn("Private reviewer rationale", json.dumps(report))

    def test_only_documented_empty_reviews_count_as_explicit_no_findings(self):
        self.assertTrue(all(row["no_findings_evidence"] is None for row in self.rows))
        self.by_case["case-01"].update(status="complete", no_findings_evidence="Guard preserved")
        self.by_case["case-02"]["status"] = "complete"
        self.by_case["case-04"].update(status="complete", findings=[
            {"verdict": "unconfirmed", "evidence": "Unknown input contract"}
        ])
        report = self.report()
        self.assertEqual(report["no_findings"], ["case-01"])
        self.assertEqual(report["undocumented_empty_reviews"], ["case-02"])
        self.assertEqual(report["missed"], ["case-02"])
        self.assertEqual(report["unconfirmed_findings"], 1)

    def test_original_sheets_keep_their_counts_without_inventing_evidence(self):
        for row in self.rows:
            row.pop("no_findings_evidence", None)
            row["status"] = "complete"
        report = self.report()
        self.assertEqual(report["no_findings"], [])
        self.assertEqual(report["undocumented_empty_reviews"], sorted(self.by_case))
        self.assertEqual(report["missed"], ["case-02", "case-03"])
        self.assertEqual(report["completed_correct_controls"], 2)

    def test_private_note_requires_a_completed_review_without_findings(self):
        row = self.by_case["case-01"]
        for status, note, findings in [
            ("pending", "Guard preserved", []),
            ("incomplete", "Guard preserved", []),
            ("infrastructure_invalid", "Guard preserved", []),
            ("complete", "   ", []),
            ("complete", False, []),
            ("complete", "Guard preserved", [{"verdict": "false_alarm", "evidence": "Guard present"}]),
        ]:
            with self.subTest(status=status, note=note), self.assertRaises(ValueError):
                row.update(status=status, no_findings_evidence=note, findings=findings)
                self.report()

    def test_unsupported_labels_and_missing_evidence_are_refused(self):
        row = self.by_case["case-02"]
        for status, verdict, evidence in (
            ("pending", "partial_page", "example"),
            ("incomplete", "partial_page", "example"),
            ("complete", "invalid_size", "wrong trigger"),
            ("complete", "false_alarm", "not a correct control"),
            ("complete", "partial_page", "  "),
            ("complete", "partial_page", True),
            ("complete", "looks_good", "no evidence"),
            ("passed", "partial_page", "example"),
        ):
            with self.subTest(status=status, verdict=verdict, evidence=evidence):
                row.update(status=status, findings=[{"verdict": verdict, "evidence": evidence}])
                with self.assertRaises(ValueError):
                    self.report()

    def test_duplicate_json_fields_are_not_silently_overwritten(self):
        raw = self.sheet.read_text(encoding="utf-8")
        self.sheet.write_text(raw.replace('"status":', '"status": "complete", "status":', 1),
                              encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            review_trial.summarize(self.root)
