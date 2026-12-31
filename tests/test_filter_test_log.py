import subprocess
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import filter_test_log  # noqa: E402
from tinker_runtime import PrivateLogStore, trim_stream  # noqa: E402

UNITTEST_LOG = """test_a (tests.test_x.T.test_a) ... ok
test_b (tests.test_x.T.test_b) ... FAIL
======================================================================
FAIL: test_b (tests.test_x.T.test_b)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "tests/test_x.py", line 9, in test_b
    self.assertEqual(1, 2)
AssertionError: 1 != 2

----------------------------------------------------------------------
Ran 2 tests in 0.001s

FAILED (failures=1)
"""

DOTNET_LOG = "\n".join(
    ["Build started 10/19/2026", "src/A.cs(3,1): warning CS0168: unused variable"]
    + [f"  Passed Ns.Tests.Case{i} [1 ms]" for i in range(500)]
    + ["  Failed Ns.Tests.Broken [3 ms]", "  Error Message:", "   Expected: 2", "   Actual: 1",
       "  Stack Trace:", "     at Ns.Tests.Broken() in T.cs:line 12", "",
       "Failed!  - Failed:     1, Passed:   500, Skipped:     0, Total:   501"])


class FilterTestLogTests(unittest.TestCase):
    def test_unittest_failure_block_and_totals_survive(self):
        out = filter_test_log.summarize(UNITTEST_LOG.splitlines())
        self.assertIn("FAIL: test_b", out)
        self.assertIn("AssertionError: 1 != 2", out)
        self.assertIn("Ran 2 tests", out)
        self.assertIn("FAILED (failures=1)", out)
        self.assertNotIn("... ok", out)

    def test_passes_and_warnings_are_dropped_and_the_trim_is_stated(self):
        out = filter_test_log.summarize(DOTNET_LOG.splitlines())
        self.assertNotIn("Case42", out)
        self.assertNotIn("warning CS0168", out)
        self.assertIn("Failed Ns.Tests.Broken", out)
        self.assertIn("at Ns.Tests.Broken()", out)
        self.assertIn("Total:   501", out)
        self.assertRegex(out, r"\[filter: \d+ failure marker\(s\); .*dropped \d+ of \d+ lines")

    def test_skip_empty_and_zero_selection_summaries_survive_other_suites(self):
        summaries = [
            "============================== 3 skipped in 0.02s ==============================",
            "3 deselected in 0.03s",
            "3 xfailed, 2 xpassed, 1 warning in 0.04s",
            "============================ no tests ran in 0.00s ============================",
            "no tests ran, 1 warning in 0.00s",
            "NO TESTS RAN",
            "No tests found, exiting with code 1",
            "No tests found, exiting with code 0",
            "No test files found, exiting with code 0",
            "No test is available in /project/test.dll. Make sure that test discoverer & executors are registered.",
            "No test matches the given testcase filter `ParticularTest` in /project/test.dll",
            "Ran 0 tests in 0.000s",
            "test result: ok. 0 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.00s",
            "?   example.net/project/pkg [no test files]",
            "ok  example.net/project 0.004s [no tests to run]",
            "Tests Passed: 0, Failed: 0, Skipped: 0, Inconclusive: 0, NotRun: 3",
        ]
        for summary in summaries:
            with self.subTest(summary=summary):
                out = filter_test_log.summarize([summary, "Ran 2 tests in 0.001s", "OK"])
                self.assertIn(summary, out.splitlines())

    def test_node_and_tap_zero_test_counts_survive_a_later_summary(self):
        for prefix in ("ℹ", "#"):
            with self.subTest(prefix=prefix):
                totals = [f"{prefix} {field} 0" for field in
                          ("tests", "suites", "pass", "fail", "cancelled", "skipped", "todo")]
                out = filter_test_log.summarize([*totals, "Ran 2 tests in 0.001s", "OK"])
                for total in totals:
                    self.assertIn(total, out.splitlines())

    def test_failed_node_and_tap_cases_retain_details_and_skip_counts(self):
        for failure, passing, skipped, total in (
                ("✖ test that expected setup to be skipped (5ms)", "✔ passing test (3ms)",
                 "﹣ skipped test (1ms) # SKIP", "ℹ skipped 1"),
                ("not ok 3 - test that expected setup to be skipped", "ok 1 - passing test",
                 "ok 2 - skipped test # SKIP", "# skipped 1")):
            with self.subTest(failure=failure):
                detail = "    runner-specific stack detail"
                out = filter_test_log.summarize([passing, skipped, failure, detail, total])
                for line in (failure, detail, total):
                    self.assertIn(line, out.splitlines())
                for line in (passing, skipped):
                    self.assertNotIn(line, out.splitlines())

    def test_skip_only_pytest_cli_keeps_summary_and_does_not_claim_success(self):
        line = "============================== 3 skipped in 0.02s =============================="
        result = subprocess.run([sys.executable, str(ROOT / "scripts/filter_test_log.py")], input=line,
                                capture_output=True, text=True, check=True)
        self.assertIn(line, result.stdout.splitlines())
        self.assertNotIn("No test or compiler failures detected", result.stdout)

    def test_actionable_failure_wins_over_noise_and_keeps_context(self):
        lines = ["Test Run Aborted.", "ERROR suite stopped because setup was skipped",
                 "RuntimeError: expected a passed status, even when setup gets skipped",
                 "  at Runner.Run() in Runner.cs:line 12", "Passed Test.Unrelated [1 ms]",
                 "src/A.cs(3,1): warning CS0168: unused variable"]
        out = filter_test_log.summarize(lines)
        for line in lines[:4]:
            self.assertIn(line, out.splitlines())
        for line in lines[4:]:
            self.assertNotIn(line, out.splitlines())
        self.assertNotIn("no failure markers found", out)

    def test_failed_parameterized_pytest_case_is_not_discarded_as_skip(self):
        failed = "tests/test_no.py::test_status[one SKIPPED case] FAILED [100%]"
        out = filter_test_log.summarize([failed, "1 failed in 0.10s"])
        self.assertIn(failed, out.splitlines())

    def test_pytest_status_lines_are_noise_without_an_aggregate(self):
        lines = ["tests/test_no.py::test_c SKIPPED (needs GUI) [ 50%]",
                 "tests/test_no.py::test_d PASSED [100%]", "Passed Test.Failed [1 ms]"]
        out = filter_test_log.summarize(lines)
        for line in lines:
            self.assertNotIn(line, out)
        self.assertIn("test execution is unverified", out)

    def test_trimmed_stream_preserves_colored_summary_not_in_tail_and_full_log(self):
        summary = "\x1b[33m============================ no tests ran in 0.00s ============================\x1b[0m"
        raw = "\n".join([summary] + [f"Passed Suite.Case{i}" for i in range(230)] + ["Ran 230 tests in 2s", "OK"])
        store = PrivateLogStore()
        self.addCleanup(store.discard)
        out = trim_stream(raw, "stdout", store)
        self.assertIn(summary, out.splitlines())
        self.assertEqual(len(store.files), 1)
        self.assertEqual(raw, store.files[0].read_text(encoding="utf-8"))

    def test_go_build_diagnostics_keep_the_error_before_the_package_failure(self):
        failed = "FAIL\texample.test/calc [build failed]"
        for header, diagnostic in (
                ("# example.test/calc", "./calc.go:12:8: undefined: total"),
                ("# example.test/calc [example.test/calc.test]", "calc_test.go:9:4: declared and not used: total"),
                ("# example.test/calc", "calc.go:5:4: error compiling the declaration"),
                ("# example.test/calc", "\x1b[31mC:\\example dir\\calc.go:3:11: undefined: total\x1b[0m")):
            with self.subTest(header=header, diagnostic=diagnostic):
                details = "    another detail about this diagnostic"
                lines = [header, diagnostic, details, failed, "Ran 2 tests in 0.001s", "OK"]
                out = filter_test_log.summarize(lines)
                for line in (diagnostic, details, failed, lines[-2], lines[-1]):
                    self.assertIn(line, out.splitlines())
                self.assertIn("[filter: 1 failure marker(s);", out)
                self.assertIn(diagnostic, filter_test_log.summarize(lines, max_lines=1).splitlines())

    def test_go_locations_outside_the_matching_build_block_do_not_become_failure_markers(self):
        log = "calc_test.go:12:8: ordinary location in a message"
        unpositioned = "    calc_test.go:13: a normal test log"
        unrelated = "other.go:5:4: ordinary location from another package"
        ran = "Ran 2 tests in 0.001s"
        failure = "FAIL\texample.test/other [build failed]"
        for lines in (
                ["# example.test/calc", log, unpositioned, ran, "OK"],
                ["# example.test/calc", log, ran, "OK", failure],
                ["# example.test/other", "ordinary output", unrelated, failure, ran],
                ["# example.test/other", "other.go:1:2: undefined: value", "# example.test/calc", log, failure, ran],
                [log, ran, "OK"]):
            with self.subTest(lines=lines):
                out = filter_test_log.summarize(lines)
                for evidence in (log, unpositioned, unrelated):
                    self.assertNotIn(evidence, out.splitlines())
                self.assertIn(ran, out.splitlines())
                count = 1 if failure in lines else 0
                self.assertIn(f"[filter: {count} failure marker(s);", out)

    def test_go_vet_repeated_bracket_header_keeps_the_matched_package_diagnostic(self):
        diagnostic = "calc_test.go:9:21: fmt.Printf has a missing argument"
        failed = "FAIL\texample.test/calc [build failed]"
        ran = "Ran 2 tests in 0.001s"
        for outer in ("# example.test/calc", "# example.test/calc [example.test/calc.test]"):
            with self.subTest(outer=outer):
                lines = [outer, "# [example.test/calc]", diagnostic, failed, ran, "OK"]
                out = filter_test_log.summarize(lines)
                for line in (diagnostic, failed, ran, "OK"):
                    self.assertIn(line, out.splitlines())
                self.assertIn("[filter: 1 failure marker(s);", out)
                self.assertIn(diagnostic, filter_test_log.summarize(lines, max_lines=1).splitlines())

    def test_go_vet_bracket_header_requires_the_same_immediately_preceding_outer_package(self):
        diagnostic = "calc_test.go:9:21: ordinary location in a message"
        ran = "Ran 2 tests in 0.001s"
        failed = "FAIL\texample.test/calc [build failed]"
        outer = "# example.test/calc"
        bracket = "# [example.test/calc]"
        for headers in ([bracket], ["# example.test/other", bracket], [outer, "# [example.test/other]"],
                        [outer, "# [example.test/calc"], [outer, "  # [example.test/calc] extra"],
                        [outer, "# [example.test/calc]]"], [outer, "# [ example.test/calc ]"],
                        [outer, "    other detail", bracket], [outer, bracket, bracket]):
            with self.subTest(headers=headers):
                out = filter_test_log.summarize([*headers, diagnostic, failed, ran, "OK"])
                self.assertNotIn(diagnostic, out.splitlines())
                self.assertIn("[filter: 1 failure marker(s);", out)
                self.assertIn(ran, out.splitlines())
        no_failure = filter_test_log.summarize([outer, bracket, diagnostic, ran, "OK"])
        self.assertNotIn(diagnostic, no_failure.splitlines())
        self.assertIn("[filter: 0 failure marker(s);", no_failure)

    def test_summary_lines_are_kept_past_the_cap(self):
        lines = [f"FAIL: test_{i}" for i in range(80)] + ["Ran 80 tests in 1s", "FAILED (failures=80)"]
        out = filter_test_log.summarize(lines, max_lines=10)
        self.assertIn("FAIL: test_9", out)
        self.assertNotIn("FAIL: test_10\n", out)
        self.assertIn("FAILED (failures=80)", out)
        self.assertIn("past the cap of 10", out)

    def test_no_markers_falls_back_to_the_tail(self):
        out = filter_test_log.summarize(["something odd happened", "exit code 3"])
        self.assertIn("no failure markers found", out)
        self.assertIn("exit code 3", out)

    def test_cli_reads_stdin(self):
        result = subprocess.run([sys.executable, str(ROOT / "scripts/filter_test_log.py")], input=UNITTEST_LOG,
                                capture_output=True, text=True, check=True)
        self.assertIn("FAILED (failures=1)", result.stdout)


if __name__ == "__main__":
    unittest.main()
