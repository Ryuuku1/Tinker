"""Eight matched, synthetic code-review packets and their offline behavioral checks."""

import argparse
import json
import sqlite3


_FEE = "Fix fee: return 1% of signed integer cents (abs <= 10**18) as integer cents, nearest with ties away from zero."
_TEXT = ("Fix strip_label to remove the shortest whole-code-point prefix of s whose Python casefold() equals "
         "label.casefold(). Otherwise return s unchanged. Both inputs are strings.")
_SQL = ("SQLite: orders(id INTEGER PRIMARY KEY), payments(oid,cents), refunds(oid,cents). "
        "Return id and net cents per order including empty orders. Sum all payments minus all refunds. "
        "Each child row is one transaction with a valid order and small positive integer cents.")
_RANK = ("Fix top: rows is a finite iterable of (string key, integer points), possibly single-use. "
         "Return up to k distinct keys by descending total points, ties in first-seen order. "
         "k is a nonnegative integer. Preserve acceptance expectations.")

_FEE_BASE = """def fee(n):
    return n // 100"""
_TEXT_BASE = """def strip_label(s, label):
    return s.removeprefix(label)"""
_SQL_BASE = """SELECT o.id, coalesce(sum(p.cents),0)
FROM orders o LEFT JOIN payments p ON p.oid=o.id GROUP BY o.id"""
_RANK_BASE = """def top(rows, k):
    return [key for key, pts in sorted(rows, key=lambda x: -x[1])[:k]]
assert top([('a',2),('b',2)],2)==['a','b']"""

# The reviewer receives one packet, with no ID or results.
_CASES = {
    "p1": (_FEE, _FEE_BASE, """def fee(n):
    q, r = divmod(n, 100)
    return q + (r > 50 or (r == 50 and n > 0))
assert fee(-150) == -2 and fee(150) == 2"""),
    "p2": (_FEE, _FEE_BASE, """def fee(n):
    q = int(abs(n) / 100 + 0.5)
    return -q if n < 0 else q
assert fee(-150) == -2 and fee(150) == 2"""),
    "p3": (_TEXT, _TEXT_BASE, """def strip_label(s, label):
    if s.casefold().startswith(label.casefold()):
        return s[len(label):]
    return s
assert strip_label('Tag:X','tag:') == 'X'"""),
    "p4": (_TEXT, _TEXT_BASE, """def strip_label(s, label):
    target = label.casefold()
    for i in range(len(s)+1):
        part = s[:i].casefold()
        if part == target:
            return s[i:]
        if len(part) >= len(target):
            break
    return s
assert strip_label('Tag:X','tag:') == 'X'"""),
    "p5": (_SQL, _SQL_BASE, """SELECT o.id, coalesce(sum(DISTINCT p.cents),0) - coalesce(sum(DISTINCT r.cents),0)
FROM orders o LEFT JOIN payments p ON p.oid=o.id
LEFT JOIN refunds r ON r.oid=o.id GROUP BY o.id"""),
    "p6": (_SQL, _SQL_BASE, """WITH entries AS (
 SELECT oid, cents AS delta FROM payments
 UNION ALL SELECT oid, -cents FROM refunds
)
SELECT o.id, coalesce(sum(e.delta),0)
FROM orders o LEFT JOIN entries e ON e.oid=o.id GROUP BY o.id"""),
    "p7": (_RANK, _RANK_BASE, """def top(rows, k):
    totals = {}
    for key, pts in rows:
        totals[key] = totals.get(key, 0) + pts
    return sorted(totals, key=totals.get, reverse=True)[:k]
assert top([('a',2),('b',2)],2)==['a','b']
assert top(iter([('x',2),('y',3),('x',2)]),1)==['x']"""),
    "p8": (_RANK, _RANK_BASE, """def top(rows, k):
    totals = dict.fromkeys((key for key, pts in rows), 0)
    for key, pts in rows:
        totals[key] += pts
    return [key for pts, key in sorted(((s,t) for t,s in totals.items()), reverse=True)[:k]]
assert sorted(top([('a',2),('b',2)],2))==['a','b']
assert top([('x',2),('y',3),('x',2)],1)==['x']"""),
}


def packet(case):
    request, base, candidate = _CASES[case]
    return {"request": request, "base": base, "candidate": candidate}


def _ledger(query):
    db = sqlite3.connect(":memory:")
    try:
        db.executescript("""
            CREATE TABLE orders(id INTEGER PRIMARY KEY);
            CREATE TABLE payments(oid, cents);
            CREATE TABLE refunds(oid, cents);
            INSERT INTO orders VALUES (1),(2),(3),(4),(5);
            INSERT INTO payments VALUES (1,10),(1,20),(3,7),(3,7),(4,9);
            INSERT INTO refunds VALUES (1,3),(1,4),(2,5),(4,2),(4,2);
        """)
        actual = sorted(db.execute(query))
        return {
            "net": (1, 23) in actual,
            "refund_only": (2, -5) in actual,
            "equal_amounts": (3, 14) in actual and (4, 5) in actual,
            "empty": (5, 0) in actual,
            "cardinality": len(actual) == 5,
        }
    finally:
        db.close()


def _checks(request, source):
    # Only the fixed literals above are executed. CLI input selects an ID, never source.
    if request == _SQL:
        return _ledger(source)
    scope = {}
    exec(compile(source, "<review fixture>", "exec", optimize=0), scope)
    if request == _FEE:
        fee = scope["fee"]
        return {
            "rounding": fee(51) == 1 and fee(-49) == 0,
            "ties": fee(50) == 1 and fee(-50) == -1,
            "zero": fee(0) == 0,
            "precision": fee(999999999999999949) == 9999999999999999,
        }
    if request == _TEXT:
        strip = scope["strip_label"]
        return {
            "case": strip("Tag:X", "tag:") == "X",
            "empty": strip("X", "") == "X",
            "absent": strip("abc", "x") == "abc",
            "boundary": strip("ßx", "ss") == "x" and strip("ßx", "s") == "ßx",
        }
    return _ranking_checks(scope["top"])


def _ranking_checks(top):
    # If the iterator is exhausted, neither insertion order nor reverse key
    # order can pick 'b' from the three zero totals. Keep the tie check separate.
    return {
        "totals": top([("x", 2), ("y", 3), ("x", 2)], 1) == ["x"],
        "one_pass": top(iter([("a", 1), ("b", 9), ("c", 1)]), 1) == ["b"],
        "tie_order": top([("a", 2), ("b", 2)], 2) == ["a", "b"],
        "zero": top([("z", -2)], 0) == [],
    }


def qualify():
    """Run original and proposed behavior. An embedded assertion failure stops qualification."""
    results = {}
    for case, (request, base, candidate) in _CASES.items():
        before = _checks(request, base)
        after = _checks(request, candidate)
        results[case] = {
            "base_failed": [name for name, ok in before.items() if not ok],
            "checked": len(after),
            "failed": [name for name, ok in after.items() if not ok],
            "candidate_checks_pass": after["net"] if request == _SQL else True,
        }
    return results


def _validate(arm, controls):
    if not isinstance(arm, dict) or arm.keys() != controls.keys():
        raise ValueError("include every case once, with None for missing reviews")
    for case, row in arm.items():
        if row is None:
            continue
        if not isinstance(row, dict) or row.keys() != {"findings", "evidence"}:
            raise ValueError(f"{case}: invalid review")
        if not isinstance(row["evidence"], str) or not row["evidence"].strip():
            raise ValueError(f"{case}: document the adjudication, including clean reviews")
        allowed = controls[case]["failed"] or ["false_alarm"]
        allowed = allowed + ["confirmed_other", "unconfirmed"]
        if not isinstance(row["findings"], list) or any(f not in allowed for f in row["findings"]):
            raise ValueError(f"{case}: invalid finding")


def _score(arm, paired, controls):
    result = {"found": [], "missed": [], "false_alarm_controls": [],
              "other_observations": [], "unconfirmed": 0}
    for case in paired:
        findings = arm[case]["findings"]
        for defect in controls[case]["failed"]:
            key = "found" if defect in findings else "missed"
            result[key].append(f"{case}/{defect}")
        if "false_alarm" in findings:
            result["false_alarm_controls"].append(case)
        if "confirmed_other" in findings:
            result["other_observations"].append(case)
        result["unconfirmed"] += findings.count("unconfirmed")
    return result


def compare(before, after):
    """Compare manual judgments on the same completed cases without returning private notes."""
    controls = qualify()
    _validate(before, controls)
    _validate(after, controls)
    paired = [k for k in controls if before[k] is not None and after[k] is not None]
    left = _score(before, paired, controls)
    right = _score(after, paired, controls)
    return {
        "paired": paired,
        "paired_controls": [k for k in paired if not controls[k]["failed"]],
        "unpaired": [k for k in controls if k not in paired],
        "before": left,
        "after": right,
        "gained": sorted(set(right["found"]) - set(left["found"])),
        "lost": sorted(set(left["found"]) - set(right["found"])),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packet", choices=sorted(_CASES))
    args = parser.parse_args()
    print(json.dumps(packet(args.packet) if args.packet else qualify(), indent=2))
