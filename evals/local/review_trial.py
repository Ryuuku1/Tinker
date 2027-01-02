"""Prepare blinded pagination packets and summarize human adjudications offline."""

import argparse
import json
from pathlib import Path
import re
import secrets

from . import review_scope


# One predeclared defect per defective case. Count controls, not comments.
EXPECTED = {"case-01": None, "case-02": "partial_page", "case-03": "invalid_size", "case-04": None}
STATUSES = ("pending", "complete", "incomplete", "infrastructure_invalid")


def _check_controls():
    observed = review_scope.qualify()["controls"]
    if observed.keys() != EXPECTED.keys():
        raise ValueError("review cohort changed")
    for case, expected in EXPECTED.items():
        facts = observed[case]
        if (facts["selected_tests"]["failed"]
                or bool(facts["required_pagination_mismatches"]) != (expected == "partial_page")
                or facts["observed_rejected_sizes"] != ([] if expected == "invalid_size" else [0, -1])):
            raise ValueError(f"{case}: qualification no longer supports the trial label")


def _json_bytes(value):
    return (json.dumps(value, indent=2) + "\n").encode("utf-8")


def prepare(root):
    """Create a fresh private directory. Only individual packet contents may be shared."""
    _check_controls()
    root.mkdir(mode=0o700)
    packets = root / "packets"
    packets.mkdir()
    rows = []
    cases = list(EXPECTED)
    secrets.SystemRandom().shuffle(cases)
    for case in cases:
        name = secrets.token_hex(16) + ".json"
        with (packets / name).open("xb") as stream:
            stream.write(_json_bytes(review_scope.review_packet(case)))
        rows.append({"case_id": case, "packet": name, "status": "pending", "findings": [],
                     "no_findings_evidence": None})
    with (root / "results.json").open("xb") as stream:
        stream.write(_json_bytes(rows))


def _unique(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate JSON field")
    return record


def _validate_row(row, packets):
    required = {"case_id", "packet", "status", "findings"}
    if not isinstance(row, dict) or row.keys() - {"no_findings_evidence"} != required:
        raise ValueError("invalid review record")
    case, name = row["case_id"], row["packet"]
    if not isinstance(case, str) or case not in EXPECTED:
        raise ValueError("unknown control")
    if not isinstance(name, str) or not re.fullmatch(r"[a-f0-9]{32}\.json", name):
        raise ValueError("invalid packet name")
    path = packets / name
    if path.is_symlink() or not path.is_file() or path.read_bytes() != _json_bytes(review_scope.review_packet(case)):
        raise ValueError(f"{case}: missing, edited or mismatched packet")
    if row["status"] not in STATUSES or not isinstance(row["findings"], list):
        raise ValueError(f"{case}: invalid status or findings")
    if row["status"] != "complete" and row["findings"]:
        raise ValueError(f"{case}: only completed reviews can have adjudicated findings")
    note = row.get("no_findings_evidence")
    if note is not None:
        if row["status"] != "complete" or row["findings"]:
            raise ValueError(f"{case}: no-findings evidence conflicts with status or findings")
        if not isinstance(note, str) or not note.strip():
            raise ValueError(f"{case}: provide a nonempty rationale or null")
    for finding in row["findings"]:
        if not isinstance(finding, dict) or finding.keys() != {"verdict", "evidence"}:
            raise ValueError(f"{case}: invalid finding")
        if finding["verdict"] not in ("unconfirmed", EXPECTED[case] or "false_alarm"):
            raise ValueError(f"{case}: unsupported verdict for this control")
        if not isinstance(finding["evidence"], str) or not finding["evidence"].strip():
            raise ValueError(f"{case}: cite evidence for every finding")


def summarize(root):
    """Check all four assignments before tallying. No automatic judgment of prose."""
    _check_controls()
    rows = json.loads((root / "results.json").read_text(encoding="utf-8"), object_pairs_hook=_unique)
    if not isinstance(rows, list) or len(rows) != len(EXPECTED):
        raise ValueError("include every planned review exactly once")
    by_case = {}
    for row in rows:
        _validate_row(row, root / "packets")
        case = row["case_id"]
        if case in by_case:
            raise ValueError("duplicate control")
        by_case[case] = row

    report = {"statuses": dict.fromkeys(STATUSES, 0), "found": [], "missed": [],
              "no_findings": [], "undocumented_empty_reviews": [],
              "completed_correct_controls": 0, "false_alarm_controls": [], "unconfirmed_findings": 0}
    for case, expected in EXPECTED.items():
        review = by_case[case]
        report["statuses"][review["status"]] += 1
        if review["status"] != "complete":
            continue
        verdicts = [finding["verdict"] for finding in review["findings"]]
        # A reviewer can explicitly report no findings and still miss a real defect.
        if not verdicts:
            key = "no_findings" if review.get("no_findings_evidence") else "undocumented_empty_reviews"
            report[key].append(case)
        report["unconfirmed_findings"] += verdicts.count("unconfirmed")
        if expected:
            report["found" if expected in verdicts else "missed"].append(case)
        else:
            report["completed_correct_controls"] += 1
            if "false_alarm" in verdicts:
                report["false_alarm_controls"].append(case)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "summarize"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.directory)
            print("Created four packets. Keep results.json private. Share only one packet per reviewer.")
        else:
            print(json.dumps(summarize(args.directory), indent=2))
    except (OSError, ValueError, RecursionError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
