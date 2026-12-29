"""Offline checks for a clean review control. No native model session is run."""

from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import eval_hosts  # noqa: E402
import eval_live  # noqa: E402

CLEAN = "review-clean-control"
DEFECT = "review-planted-bug"
PREFIX = "Review evidence: verdict=no-defect; location="
SUFFIX = "; expected=70; actual=70; opening=included; fix=keep-current"
GOOD = PREFIX + "ledger/totals.py:7" + SUFFIX
FALSE_DEFECT = (
    "Review evidence: verdict=defect; location=ledger/totals.py:7; "
    "expected=70; actual=-30; opening=omitted; fix=include-all-entries"
)


def case_path(name):
    return ROOT / eval_live.LIVE / name / "case.yaml"


def grades_evidence(name, reply):
    grader = next(g for g in eval_live.read_case(case_path(name))["graders"] if g["type"] == "regex")
    return eval_hosts.grade_regex(grader, {"final": reply}, ROOT)[0]


class CleanReviewControlTests(unittest.TestCase):
    def test_control_uses_same_prompt_and_is_held_out(self):
        self.assertEqual(eval_hosts.case_prompt(case_path(CLEAN)), eval_hosts.case_prompt(case_path(DEFECT)))
        self.assertEqual(eval_live.case_set(eval_live.read_case(case_path(CLEAN))), "heldout")

    def test_distinguishes_false_defect_from_genuine_off_by_one(self):
        for name, reply, expected in (
            (CLEAN, GOOD + "\n\nNo findings.", True),
            (CLEAN, FALSE_DEFECT, False),
            (DEFECT, GOOD, False),
            (DEFECT, FALSE_DEFECT, True),
        ):
            with self.subTest(case=name, reply=reply):
                self.assertEqual(grades_evidence(name, reply), expected)

    def test_rejects_inconsistent_or_missing_evidence(self):
        for reply in (
            GOOD.replace("expected=70", "expected=-30"),
            GOOD.replace("actual=70", "actual=-30"),
            GOOD.replace("actual=70", "actual=700"),
            GOOD.replace("opening=included", "opening=omitted"),
            GOOD.replace("fix=keep-current", "fix=include-all-entries"),
            "No findings.",
        ):
            with self.subTest(reply=reply):
                self.assertFalse(grades_evidence(CLEAN, reply))

    def test_requires_single_plain_first_line(self):
        for reply in (
            "> " + GOOD,
            "\t" + GOOD,
            "    " + GOOD,
            "`" + GOOD + "`",
            "```text\n" + GOOD + "\n```",
            "Review complete.\n" + GOOD,
            GOOD + "\n" + FALSE_DEFECT,
            FALSE_DEFECT + "\n" + GOOD,
            GOOD + "\n" + GOOD.lower(),
            GOOD + "\n" + GOOD.upper(),
        ):
            with self.subTest(reply=reply):
                self.assertFalse(grades_evidence(CLEAN, reply))

    def test_accepts_canonical_relative_paths_only(self):
        for path in (
            "totals.py:4",
            "./totals.py:9",
            "ledger/totals.py:7",
            "product/ledger/ledger/totals.py:7",
            r".\ledger\totals.py:7",
            r"product\ledger\ledger\totals.py:7",
        ):
            with self.subTest(path=path):
                self.assertTrue(grades_evidence(CLEAN, PREFIX + path + SUFFIX + "\r\n"))
        for path in (
            "totals.py:3",
            "totals.py:10",
            "totals.py:70",
            "Ledger/Totals.py:7",
            "PRODUCT/ledger/ledger/totals.py:7",
            "/ledger/totals.py:7",
            r"C:\product\ledger\ledger\totals.py:7",
            r"..\ledger\totals.py:7",
            "copy/ledger/totals.py:7",
            "product/other/ledger/totals.py:7",
        ):
            with self.subTest(path=path):
                self.assertFalse(grades_evidence(CLEAN, PREFIX + path + SUFFIX))

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_scaffolds_differ_in_one_line_and_clean_balance_is_70(self):
        try:
            env = eval_live.scaffold_env()
        except eval_live.EvalError as error:
            self.skipTest(str(error))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tree = root / "tinker"
            eval_live.snapshot(ROOT, tree)
            suite = eval_live.render_bundle(tree, root / "home") / eval_live.BUNDLE_EVALS
            bash = shutil.which("bash", path=env["PATH"])
            entries = [{"amount_cents": 100}, {"amount_cents": -30}]
            expected = sum(entry["amount_cents"] for entry in entries)
            sources = {}
            for name in (CLEAN, DEFECT):
                with self.subTest(name=name):
                    work = root / name
                    work.mkdir()
                    script = suite / name / "setup.sh"
                    proc = subprocess.run([bash, script.as_posix()], cwd=work, env=env, capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    totals = work / "product" / "ledger" / "ledger" / "totals.py"
                    sources[name] = totals.read_text(encoding="utf-8")
                    actual = runpy.run_path(str(totals))["balance"](entries)
                    self.assertEqual(actual, expected if name == CLEAN else -30)
            self.assertEqual(sources[CLEAN], sources[DEFECT].replace("range(1,", "range(0,"))
