"""Read-only drift advisory: compare a verified candidate with a frozen accepted cohort.

This is not the live gate, does not update accepted records, and performs no model calls.
Only committed, exact measured snapshots are comparable. Historical yaml-only identities
are upgraded in memory only after their measured tree and YAML hash have been verified.
"""
import argparse
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile

import eval_live as lv

OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
LIVE = "evals/live/"
MAX_BYTES = 64 * 1024 * 1024
MAX_FILES = 10000
SCORE_TOLERANCE = Decimal("0.02")
COST_TOLERANCE = Decimal("0.10")
CASE_DROP = Decimal("0.5")
CASE_MIN_RUNS = 6


class Unverified(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Unverified(reason)


def full_oid(value):
    require(isinstance(value, str) and OID.fullmatch(value), "a full immutable commit OID is required")
    return value


def git_env():
    # A local content-addressed lookup must not follow inherited repo/objects,
    # injected config, replacement refs or missing-object network fetches.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="file",
               GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ATTR_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0")
    return env


def git(root, *args):
    command = ["git", "--no-replace-objects", "-C", str(root), "-c", "core.autocrlf=false",
               "-c", f"core.attributesFile={os.devnull}", *args]
    proc = subprocess.run(command, env=git_env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    require(proc.returncode == 0, f"local Git {args[0]} failed")
    return proc.stdout


def canonical_name(name):
    require(isinstance(name, str) and name and "\\" not in name and ":" not in name
            and not any(ord(c) < 32 or ord(c) == 127 for c in name)
            and all(part not in ("", ".", "..") for part in name.split("/")),
            "unsafe archived path")
    return name


def archive_files(root, commit):
    """Read an immutable commit in memory, proving every archived blob against ls-tree.

    No extraction, no ref lookup fallback, no worktree attributes, no guessed commit.
    Export-ignore/subst or local attributes changing the archive fail closed.
    """
    full_oid(commit)
    root = Path(root).resolve()
    top = Path(git(root, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
    require(top == root, "Git resolved a different checkout")
    require(git(root, "rev-parse", "--verify", commit + "^{commit}").decode("ascii").strip() == commit,
            "anchor is not the exact local commit")
    rows = git(root, "ls-tree", "-r", "-l", "-z", commit).split(b"\0")
    blobs, total = {}, 0
    for row in rows:
        if not row:
            continue
        meta, raw_name = row.split(b"\t", 1)
        mode, kind, oid, size = meta.decode("ascii").split()
        name = canonical_name(raw_name.decode("utf-8"))
        require(mode in ("100644", "100755") and kind == "blob" and OID.fullmatch(oid),
                "archive contains nonordinary Git entries")
        require(name not in blobs and len(blobs) < MAX_FILES, "duplicate or too many archived files")
        length = int(size)
        require(length >= 0, "invalid archived size")
        total += length
        require(total <= MAX_BYTES, "archive byte budget exceeded")
        blobs[name] = (oid, length)
    raw = git(root, "archive", "--format=tar", commit)
    require(len(raw) <= MAX_BYTES + 32 * 1024 * 1024, "archive container budget exceeded")
    expected_dirs = {"/".join(path.split("/")[:i]) for path in blobs for i in range(1, len(path.split("/")))}
    files, seen = {}, set()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for member in tar:
            name = canonical_name(member.name.rstrip("/") if member.isdir() else member.name)
            require(name not in seen and len(seen) < MAX_FILES * 2, "duplicate or too many archive entries")
            seen.add(name)
            if member.isdir():
                require(name in expected_dirs, "unexpected archive directory")
                continue
            require(member.isreg() and name in blobs and member.size == blobs[name][1],
                    "archive tree/object mismatch")
            oid, size = blobs[name]
            with tar.extractfile(member) as handle:
                body = handle.read(size + 1)
            algorithm = "sha1" if len(oid) == 40 else "sha256"
            actual = hashlib.new(algorithm, b"blob " + str(size).encode("ascii") + b"\0" + body).hexdigest()
            require(len(body) == size and actual == oid, "archive bytes do not match the Git blob")
            files[name] = body
    require(files.keys() == blobs.keys(), "archive omitted files")
    return files


def normalized(data):
    return data.replace(b"\r\n", b"\n")


def tree_fingerprint(files):
    digest = hashlib.sha256()
    for path in sorted(files):
        if (re.fullmatch(r"evals/live/accepted(-\w+)?\.json", path) or path.startswith(LIVE + "results/")
                or "__pycache__" in path.split("/")):
            continue
        digest.update(path.encode("utf-8") + b"\0" + normalized(files[path]) + b"\0")
    return digest.hexdigest()[:16]


def inventory(files):
    result = {}
    for path in sorted(files):
        match = re.fullmatch(r"evals/live/([^/]+)/case\.yaml", path)
        if not match or match[1].startswith("_"):
            continue
        name = match[1]
        # Follow eval_live.read_case's top-level tags grammar; case_hash processes
        # each case's own directory before _shared, not global lexical order.
        tags = []
        for line in normalized(files[path]).decode("utf-8").splitlines():
            match_tags = re.match(r"tags:\s+(.*)$", line)
            if match_tags and match_tags.group(1):
                tags = lv._scalar(match_tags.group(1))
        group = lv.case_set({"tags": tags})
        digest = hashlib.sha256()
        for directory in (LIVE + name + "/", LIVE + "_shared/"):
            for rel in sorted(path for path in files if path.startswith(directory)):
                short = rel[len(LIVE):]
                if "__pycache__" in short.split("/") or short == "_shared/root.txt":
                    continue
                data = normalized(files[rel])
                digest.update(short.encode("utf-8") + b"\0" + str(len(data)).encode("ascii") + b"\0" + data)
        result[name] = {"set": group, "case": lv.CASE_ID_PREFIX + digest.hexdigest()[:16]}
    return result


def decode_record(raw):
    def unique(pairs):
        record = {}
        for key, value in pairs:
            require(key not in record, "duplicate JSON record key")
            record[key] = value
        return record

    def reject_constant(_value):
        raise Unverified("nonfinite JSON value")

    record = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique, parse_constant=reject_constant)
    require(isinstance(record, dict), "expected a JSON record")
    return record


def read_record(path, *, receipt=False):
    path = Path(path)
    info = path.lstat()
    def ordinary(value):
        return (stat.S_ISREG(value.st_mode) and value.st_size <= MAX_BYTES and value.st_nlink == 1
                and not (getattr(value, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))
    def signature(value):
        return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
    require(ordinary(info), "not a bounded ordinary result/baseline file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        require(ordinary(opened) and signature(info) == signature(opened), "result/baseline identity changed")
        raw = handle.read(MAX_BYTES + 1)
        after = os.fstat(handle.fileno())
        require(ordinary(after) and signature(opened) == signature(after), "result/baseline changed during read")
    require(len(raw) == info.st_size and len(raw) <= MAX_BYTES, "JSON byte budget or length mismatch")
    record = decode_record(raw)
    return (record, hashlib.sha256(raw).hexdigest()) if receipt else record


def identity(record, *, result=False):
    host = record.get("host", "claude")
    require(host in ("claude", "codex", "agy"), "unknown or unavailable evaluation host")
    if result:
        suite = record.get("suite")
        require(isinstance(suite, dict), "candidate suite identity missing")
        model, effort, judge = suite.get("modelOverride"), suite.get("effort"), suite.get("judgeModel")
        require("judgeModel" not in record or record["judgeModel"] == judge, "conflicting candidate judge identity")
        require(isinstance(model, str) and model and "@" not in model and (effort is None or isinstance(effort, str) and effort and "@" not in effort),
                "candidate model/effort identity missing")
        model = lv.identity(model, effort)
    else:
        model, judge = record.get("model"), record.get("judgeModel")
    adaptive = record.get("adaptive", False)
    setup = record.get("userSetup", {} if host == "claude" else None)
    version = record.get("hostVersion") if host != "claude" else None
    require(isinstance(model, str) and model and model.split("@", 1)[0] != "provider-default" and isinstance(judge, str) and judge
            and type(adaptive) is bool and isinstance(setup, dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in setup.items())
            and (host == "claude" or lv.known_host_version(version)),
            "model, judge, adaptive, setup or host version identity missing")
    return host, model, judge, adaptive, setup, version


def verified_record(record, files):
    lv.validate_baseline(record)
    require(record.get("tree") == tree_fingerprint(files), "baseline measured tree does not match archive")
    current = inventory(files)
    cases = record.get("cases")
    require(isinstance(cases, dict) and cases and cases.keys() == current.keys(),
            "baseline does not contain every measured case record")
    verified = {}
    for name, old in cases.items():
        fixture = current.get(name)
        require(fixture is not None and old.get("set") == fixture["set"], f"baseline fixture/set unavailable: {name}")
        recorded = old.get("case")
        if isinstance(recorded, str) and re.fullmatch(r"[0-9a-f]{12}", recorded):
            yaml = normalized(files[LIVE + name + "/case.yaml"])
            require(hashlib.sha256(yaml).hexdigest()[:12] == recorded, f"legacy fixture mismatch: {name}")
        else:
            require(recorded == fixture["case"], f"fixture mismatch: {name}")
        verified[name] = {**old, **fixture}
    return verified


def protected_cohort(measured, anchor_inventory):
    """Freeze exclusions at the explicit immutable anchor, never at the candidate."""
    cohort, excluded = {}, {}
    for name, row in measured.items():
        fixture = anchor_inventory.get(name)
        if fixture is None:
            excluded[name] = "not present at immutable anchor"
        elif row["case"] != fixture["case"] or row["set"] != fixture["set"]:
            excluded[name] = "fixture changed before immutable anchor"
        else:
            cohort[name] = row
    require(bool(cohort), "no measured fixtures comparable at immutable anchor")
    return cohort, excluded, sorted(anchor_inventory.keys() - measured.keys())


def measured_commit(record, supplied):
    legacy = record.get("commit")
    full = full_oid(supplied if supplied is not None else legacy)
    require(isinstance(legacy, str) and re.fullmatch(r"[0-9a-f]{7,64}", legacy) and full.startswith(legacy),
            "supplied measured commit differs from recorded identity")
    return full


def candidate_means(result, files):
    require(result.get("tree") == tree_fingerprint(files), "candidate measured tree does not match its commit")
    known = inventory(files)
    require(result.get("caseInventory") == known, "candidate measured case inventory differs")
    require(result.get("partial", False) is False and type(result.get("suiteExitStatus")) is int
            and result["suiteExitStatus"] == 0, "candidate suite is partial, failed or missing its process status")
    require(lv.valid_number(result.get("judgeCostUsd", 0)), "invalid candidate judge cost")
    attempts = result.get("auxiliaryAttempts", [])
    require(isinstance(attempts, list) and all(isinstance(a, dict) and a.get("usable") is True
            and type(a.get("exitStatus")) is int and a["exitStatus"] == 0 for a in attempts),
            "candidate has failed auxiliary evidence")
    cases = result.get("cases")
    require(isinstance(cases, list) and cases, "candidate has no measured cases")
    native = lv.host_of(result) != "claude"
    require(not native or result.get("baselineTopUp") is None, "native results cannot include baseline top-ups")
    means = {}
    for case in cases:
        name = case.get("name") if isinstance(case, dict) else None
        require(isinstance(name, str) and name in known and name not in means, "unknown or duplicate candidate case")
        arms = case.get("arms")
        runs = arms.get("with") if isinstance(arms, dict) else None
        require(isinstance(runs, list) and runs, f"no plugin-arm runs: {name}")
        require(all(lv.run_error(run, native=native) is None and (not native
                    or run.get("workspaceVerified") is True and type(run.get("workspaceEvidenceVersion")) is int
                    and run["workspaceEvidenceVersion"] == 1) for run in runs),
                f"invalid candidate run: {name}")
        means[name] = {**known[name], "runs": len(runs),
                       "score": sum(Decimal(str(r["score"])) for r in runs) / len(runs),
                       "costPerRunUsd": sum(Decimal(str(r["costUsd"])) for r in runs) / len(runs)}
    require(means.keys() == known.keys(), "candidate misses measured cases")
    return means


def average(records, names, key):
    return sum(Decimal(str(records[name][key])) for name in names) / len(names)


def compare(label, current, base, protected, native):
    rows = []
    for group in lv.SETS:
        names = sorted(name for name, row in protected.items() if row["set"] == group)
        if not names:
            continue
        score = average(current, names, "score") - average(base, names, "score")
        old_cost = average(base, names, "costPerRunUsd")
        cost = average(current, names, "costPerRunUsd") - old_cost
        collapsed = [name for name in names if current[name]["runs"] >= CASE_MIN_RUNS and
                     Decimal(str(current[name]["score"])) - Decimal(str(base[name]["score"])) <= -CASE_DROP]
        alerts = (["score"] if score < -SCORE_TOLERANCE else [])
        if not native and cost > old_cost * COST_TOLERANCE:
            alerts.append("cost")
        if collapsed:
            alerts.append("case collapse")
        rows.append({"comparison": label, "set": group, "cases": len(names), "scoreDelta": float(score),
                     "costDeltaUsd": None if native else float(cost), "collapsed": collapsed, "alerts": alerts,
                     "unequalRunCounts": [name for name in names if current[name]["runs"] != base[name]["runs"]]})
    return rows


def advisory(anchor, rolling, candidate, anchor_id, rolling_id, candidate_id):
    require(bool(anchor), "anchor contains no protected rows")
    require(anchor_id == rolling_id == candidate_id, "host/model/effort/judge/adaptive/setup identities differ")
    for name, original in anchor.items():
        for label, records in (("rolling", rolling), ("candidate", candidate)):
            row = records.get(name)
            require(row is not None and row["case"] == original["case"] and row["set"] == original["set"],
                    f"{label} missing or changed protected fixture: {name}")
    native = anchor_id[0] != "claude"
    rows = (compare("rolling vs anchor", rolling, anchor, anchor, native)
            + compare("candidate vs rolling", candidate, rolling, anchor, native)
            + compare("candidate vs anchor", candidate, anchor, anchor, native))
    return {"status": "DRIFT" if any(row["alerts"] for row in rows) else "NO_ALERT",
            "protectedCases": len(anchor), "ignoredRollingCases": sorted(rolling.keys() - anchor.keys()),
            "ignoredCandidateCases": sorted(candidate.keys() - anchor.keys()), "comparisons": rows,
            "method": "raw protected-cohort means; fixed descriptive tolerances, no top-ups; advisory, not live gate"}


def audit(args, root):
    root = Path(root).resolve()
    cache = {}

    def archive(commit):
        if commit not in cache:
            cache[commit] = archive_files(root, commit)
        return cache[commit]

    result, result_sha = read_record(args.result, receipt=True)
    candidate_id = identity(result, result=True)
    host = candidate_id[0]
    accepted_rel = LIVE + ("accepted.json" if host == "claude" else f"accepted-{host}.json")
    anchor_oid = full_oid(args.anchor_commit)
    anchor_files = archive(anchor_oid)
    require(accepted_rel in anchor_files, "anchor has no accepted record for this host")
    anchor_raw = decode_record(anchor_files[accepted_rel])
    rolling_path = lv.snapshot_source(root, Path(accepted_rel))
    require(rolling_path is not None, "rolling accepted record missing")
    rolling_raw, rolling_sha = read_record(rolling_path, receipt=True)
    anchor_id, rolling_id = identity(anchor_raw), identity(rolling_raw)
    require(anchor_id == rolling_id == candidate_id, "host/model/effort/judge/adaptive/setup identities differ")
    anchor_measured = measured_commit(anchor_raw, args.anchor_measured_commit)
    rolling_measured = measured_commit(rolling_raw, args.rolling_measured_commit)
    measured_anchor = verified_record(anchor_raw, archive(anchor_measured))
    anchor, anchor_exclusions, anchor_new = protected_cohort(measured_anchor, inventory(anchor_files))
    rolling = verified_record(rolling_raw, archive(rolling_measured))
    candidate = candidate_means(result, archive(full_oid(result.get("sourceCommit"))))
    report = advisory(anchor, rolling, candidate, anchor_id, rolling_id, candidate_id)
    return {**report, "anchorCommit": anchor_oid, "candidateCommit": result["sourceCommit"],
            "anchorAcceptedSha256": hashlib.sha256(anchor_files[accepted_rel]).hexdigest(),
            "anchorMeasuredCommit": anchor_measured, "rollingMeasuredCommit": rolling_measured,
            "resultSha256": result_sha, "rollingAcceptedSha256": rolling_sha,
            "protectedSets": {group: sum(row["set"] == group for row in anchor.values()) for group in lv.SETS},
            "anchorExcludedMeasuredCases": anchor_exclusions, "anchorUnmeasuredCases": anchor_new}


def main(argv=None, root=lv.ROOT):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--anchor-commit", required=True, help="full immutable commit containing accepted record")
    parser.add_argument("--anchor-measured-commit", help="full measured commit for a legacy abbreviated anchor record")
    parser.add_argument("--rolling-measured-commit", help="full measured commit for a legacy abbreviated rolling record")
    parser.add_argument("--result", required=True, help="candidate run JSON; committed measured tree required")
    args = parser.parse_args(argv)
    try:
        report = audit(args, root)
    except (Unverified, lv.EvalError, OSError, ValueError, TypeError, KeyError, AttributeError,
            OverflowError, RecursionError, tarfile.TarError, subprocess.SubprocessError) as error:
        report = {"status": "UNVERIFIED", "reason": str(error)}
    print(json.dumps(report, indent=2, allow_nan=False))
    return {"NO_ALERT": 0, "DRIFT": 1, "UNVERIFIED": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
