"""Read-only synthetic tests for immutable protected-cohort drift advice."""
from argparse import Namespace
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import eval_drift as d


A = "1" * 40
M = "2" * 40
C = "3" * 40
ID = ("claude", "model", "judge", True, {}, None)


def tree(name="protected", *, extra=False, changed=False):
    data = {"AGENTS.md": b"charter\n", "evals/live/_shared/setup.sh": b"shared\n",
            f"evals/live/{name}/case.yaml": b"name: example\ntags: [regression]\n",
            f"evals/live/{name}/setup.sh": b"changed\n" if changed else b"setup\n"}
    if extra:
        data["evals/live/new/case.yaml"] = b"name: new\ntags: [regression]\n"
    return data


def baseline(files, *, score=1.0, legacy=False, setup=None):
    rows = {}
    for name, fixture in d.inventory(files).items():
        row = dict(fixture, score=score, costPerRunUsd=.01, runs=6)
        if legacy:
            row["case"] = hashlib.sha256(files[f"evals/live/{name}/case.yaml"]).hexdigest()[:12]
        rows[name] = row
    return {"model": "model", "judgeModel": "judge", "adaptive": True,
            "userSetup": setup or {}, "commit": M[:7] if legacy else M,
            "tree": d.tree_fingerprint(files), "cases": rows, "sets": {}}


def result(files, *, score=1.0, new_score=1.0):
    inv = d.inventory(files)
    return {"sourceCommit": C, "tree": d.tree_fingerprint(files), "caseInventory": inv,
            "suite": {"modelOverride": "model", "judgeModel": "judge"}, "adaptive": True,
            "suiteExitStatus": 0, "cases": [{"name": name, "arms": {"with": [
                {"score": new_score if name == "new" else score, "costUsd": .01, "turns": 1, "error": None}
            ]}} for name in inv]}


def tariff_archive(files, *, extra_link=False):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, body in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(body)
            tar.addfile(entry, io.BytesIO(body))
        if extra_link:
            entry = tarfile.TarInfo("synthetic-link")
            entry.type = tarfile.SYMTYPE
            entry.linkname = "benign-file"
            tar.addfile(entry)
    return out.getvalue()


def ls_tree(files):
    rows = []
    for name, data in files.items():
        oid = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        rows.append(f"100644 blob {oid} {len(data)}\t{name}".encode())
    return b"\0".join(rows) + b"\0"


class DriftTests(unittest.TestCase):
    def test_inventory_matches_real_gate_case_hash_with_shared_and_crlf(self):
        files = tree(extra=True)
        files["evals/live/protected/case.yaml"] = b"name: example\r\ntags: [heldout]\r\n"
        files["evals/live/_shared/root.txt"] = b"generated"
        files["evals/live/protected/__pycache__/ignore.pyc"] = b"x"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, body in files.items():
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)
            self.assertEqual(d.inventory(files), d.lv.case_inventory(root))
            self.assertEqual(d.tree_fingerprint(files), d.lv.tree_fingerprint(root))

    def test_new_cases_cannot_mask_protected_regression_or_roll_forward_drift(self):
        protected_tree = tree()
        candidate_tree = tree(extra=True)
        a = d.verified_record(baseline(protected_tree), protected_tree)
        b = d.verified_record(baseline(protected_tree, score=.98), protected_tree)
        c = d.candidate_means(result(candidate_tree, score=.96), candidate_tree)
        report = d.advisory(a, b, c, ID, ID, ID)
        self.assertEqual(report["status"], "DRIFT")
        self.assertEqual(report["protectedCases"], 1)
        self.assertEqual(report["ignoredCandidateCases"], ["new"])
        self.assertEqual([x["alerts"] for x in report["comparisons"]], [[], [], ["score"]])
        self.assertAlmostEqual(report["comparisons"][2]["scoreDelta"], -.04)

    def test_protected_cohort_is_frozen_at_anchor_not_candidate(self):
        old = tree(extra=True)
        measured = d.verified_record(baseline(old), old)
        anchor_tree = tree(extra=True)
        anchor_tree["evals/live/new/case.yaml"] = b"name: altered\ntags: [regression]\n"
        anchor_tree["evals/live/added/case.yaml"] = b"name: added\ntags: [regression]\n"
        cohort, excluded, added = d.protected_cohort(measured, d.inventory(anchor_tree))
        self.assertEqual(list(cohort), ["protected"])
        self.assertEqual(excluded, {"new": "fixture changed before immutable anchor"})
        self.assertEqual(added, ["added"])
        # A later candidate cannot remove the still-protected case or hide its regression.
        with self.assertRaises(d.Unverified):
            d.advisory(cohort, measured, {}, ID, ID, ID)
        report = d.advisory(cohort, measured, d.candidate_means(result(anchor_tree, score=.91), anchor_tree), ID, ID, ID)
        self.assertEqual(report["status"], "DRIFT")

    def test_missing_or_changed_protected_identity_is_unverified(self):
        old = tree()
        a = d.verified_record(baseline(old), old)
        for files in (tree(name="other"), tree(changed=True)):
            with self.subTest(files=list(files)):
                c = d.candidate_means(result(files), files)
                with self.assertRaises(d.Unverified):
                    d.advisory(a, a, c, ID, ID, ID)
        with self.assertRaises(d.Unverified):
            d.advisory(a, {}, a, ID, ID, ID)

    def test_legacy_record_only_upgrades_against_exact_measured_archive(self):
        files = tree()
        raw = baseline(files, legacy=True)
        original = json.dumps(raw, sort_keys=True)
        verified = d.verified_record(raw, files)
        self.assertTrue(verified["protected"]["case"].startswith("fixture-v2:"))
        self.assertEqual(json.dumps(raw, sort_keys=True), original)
        self.assertEqual(d.measured_commit(raw, M), M)
        with self.assertRaises(d.Unverified):
            d.measured_commit(raw, A)
        with self.assertRaises(d.Unverified):
            d.measured_commit(raw, None)
        with self.assertRaises(d.Unverified):
            d.verified_record(raw, tree(changed=True))
        raw["tree"] = d.tree_fingerprint(tree(changed=True))
        # A legacy yaml-only ID is insufficient without matching archived fixture identities on both sides.
        changed = d.verified_record(raw, tree(changed=True))
        with self.assertRaises(d.Unverified):
            d.advisory(verified, verified, changed, ID, ID, ID)

    def test_identity_mismatch_fails_even_with_identical_scores(self):
        files = tree()
        a = d.verified_record(baseline(files), files)
        c = d.candidate_means(result(files), files)
        for field in ({"userSetup": {"skill": "different"}}, {"adaptive": False},
                      {"judgeModel": "other"}, {"model": "model@high"}):
            with self.subTest(field=field):
                changed = d.identity({**baseline(files), **field})
                with self.assertRaises(d.Unverified):
                    d.advisory(a, a, c, ID, changed, ID)

    def test_missing_measured_records_or_invalid_judge_cost_are_unverified(self):
        files = tree(extra=True)
        old = baseline(files)
        old["cases"].pop("new")
        with self.assertRaises(d.Unverified):
            d.verified_record(old, files)
        current = result(files)
        current["cases"] = [row for row in current["cases"] if row["name"] != "new"]
        with self.assertRaises(d.Unverified):
            d.candidate_means(current, files)
        current = result(files)
        for value in (-1, float("inf"), True, "unknown"):
            with self.subTest(value=value), self.assertRaises(d.Unverified):
                d.candidate_means({**current, "judgeCostUsd": value}, files)

    def test_conflicting_judge_or_unknown_native_version_is_unverified(self):
        current = result(tree())
        with self.assertRaises(d.Unverified):
            d.identity({**current, "judgeModel": "other"}, result=True)
        self.assertEqual(d.identity({**current, "judgeModel": "judge"}, result=True), ID)
        with self.assertRaises(d.Unverified):
            d.identity({**current, "host": "codex", "userSetup": {}, "hostVersion": "unknown"}, result=True)

    def test_read_record_refuses_unsafe_leaf_and_duplicate_json(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "record.json"
            path.write_bytes(b'{"x":1}')
            self.assertEqual(d.read_record(path), {"x": 1})
            path.write_bytes(b'{"x":1,"x":2}')
            with self.assertRaises(d.Unverified):
                d.read_record(path)
            link = path.with_name("link.json")
            try:
                link.symlink_to(path)
            except OSError:
                return
            with self.assertRaises(d.Unverified):
                d.read_record(link)

    def test_candidate_archive_inventory_and_process_evidence(self):
        files = tree()
        base = result(files)
        for field in ({"tree": "different"}, {"caseInventory": {}}, {"suiteExitStatus": 1},
                      {"partial": True}, {"auxiliaryAttempts": [{"usable": False, "exitStatus": 7}]}):
            with self.subTest(field=field), self.assertRaises(d.Unverified):
                d.candidate_means({**base, **field}, files)
        base["cases"][0]["arms"]["with"][0]["error"] = "failed"
        with self.assertRaises(d.Unverified):
            d.candidate_means(base, files)

    def test_native_candidate_cannot_claim_unsupported_baseline_topups(self):
        files = tree()
        candidate = {**result(files), "host": "agy"}
        run = candidate["cases"][0]["arms"]["with"][0]
        run.update(exitStatus=0, timedOut=False, workspaceVerified=True, workspaceEvidenceVersion=1)
        self.assertIn("protected", d.candidate_means(candidate, files))
        self.assertIn("protected", d.candidate_means({**candidate, "baselineTopUp": None}, files))
        with self.assertRaisesRegex(d.Unverified, "native results cannot include baseline top-ups"):
            d.candidate_means({**candidate, "baselineTopUp": {}}, files)

    def test_audit_reads_both_raw_baselines_without_mutating_them_or_pooling_topups(self):
        previous, current = tree(), tree(extra=True)
        accepted = baseline(previous, legacy=True)
        raw_before = json.dumps(accepted, sort_keys=True).encode()
        anchor = {**previous, "evals/live/accepted.json": raw_before}
        run = result(current, score=.95)
        run["baselineTopUp"] = {"cases": {"protected": [{"score": 0.1}]}}
        args = Namespace(result="candidate.json", anchor_commit=A, anchor_measured_commit=M, rolling_measured_commit=M)
        archives = {A: anchor, M: previous, C: current}
        with mock.patch.object(d, "archive_files", side_effect=lambda root, oid: archives[oid]) as fetch, \
                mock.patch.object(d.lv, "snapshot_source", return_value=Path("rolling.json")), \
                mock.patch.object(d, "read_record", side_effect=[(run, "result-sha"), (accepted, "rolling-sha")]):
            report = d.audit(args, ROOT)
        self.assertEqual(report["status"], "DRIFT")
        self.assertEqual((report["resultSha256"], report["rollingAcceptedSha256"]), ("result-sha", "rolling-sha"))
        self.assertEqual((report["anchorMeasuredCommit"], report["rollingMeasuredCommit"]), (M, M))
        self.assertEqual(report["protectedSets"], {"regression": 1, "heldout": 0})
        self.assertEqual(report["comparisons"][0]["scoreDelta"], 0)
        self.assertEqual(report["comparisons"][1]["scoreDelta"], -.05)
        self.assertEqual(json.dumps(accepted, sort_keys=True).encode(), raw_before)
        self.assertEqual(anchor["evals/live/accepted.json"], raw_before)
        self.assertEqual([call.args[1] for call in fetch.call_args_list], [A, M, C])

    def test_exact_commit_archive_verifies_blob_content_and_rejects_nonordinary_entries(self):
        files = {"benign-file": b"same!"}
        listing = ls_tree(files)
        for archive, passes in ((tariff_archive(files), True),
                                (tariff_archive({"benign-file": b"other"}), False),
                                (tariff_archive({}), False),
                                (tariff_archive(files, extra_link=True), False)):
            def git(root, *args):
                if args[:2] == ("rev-parse", "--show-toplevel"):
                    return str(ROOT).encode() + b"\n"
                if args[:2] == ("rev-parse", "--verify"):
                    self.assertEqual(args[2], A + "^{commit}")
                    return A.encode() + b"\n"
                if args[0] == "ls-tree":
                    self.assertEqual(args[-1], A)
                    return listing
                self.assertEqual(args, ("archive", "--format=tar", A))
                return archive
            with self.subTest(passes=passes), mock.patch.object(d, "git", side_effect=git):
                if passes:
                    self.assertEqual(d.archive_files(ROOT, A), files)
                else:
                    with self.assertRaises(d.Unverified):
                        d.archive_files(ROOT, A)

    def test_git_environment_and_full_commit_only(self):
        with mock.patch.dict(os.environ, {"GIT_DIR": "elsewhere", "GIT_WORK_TREE": "elsewhere",
                                         "GIT_CONFIG_COUNT": "2", "GIT_REPLACE_REF_BASE": "elsewhere",
                                         "GIT_OBJECT_DIRECTORY": "elsewhere", "GIT_NO_REPLACE_OBJECTS": "0"}):
            env = d.git_env()
        self.assertNotIn("GIT_DIR", env)
        self.assertNotIn("GIT_WORK_TREE", env)
        self.assertNotIn("GIT_CONFIG_COUNT", env)
        self.assertNotIn("GIT_REPLACE_REF_BASE", env)
        self.assertNotIn("GIT_OBJECT_DIRECTORY", env)
        self.assertEqual(env["GIT_NO_REPLACE_OBJECTS"], "1")
        self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")
        for value in ("main", "abcdeff", "HEAD", "0" * 39):
            with self.subTest(value=value), self.assertRaises(d.Unverified):
                d.full_oid(value)


if __name__ == "__main__":
    unittest.main()
