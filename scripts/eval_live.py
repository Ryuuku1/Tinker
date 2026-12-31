"""Live behavioral evals: run the cases in evals/live through `claude plugin eval` (or Codex or agy), then gate.

run   Snapshots this checkout once (tracked and untracked files, never ignored ones such as .tinker/) into its own
      <temp>/tinker_eval_<runId>/tinker, renders the Claude plugin bundle from that copy into .../home/.tinker/plugin
      (no hooks), copies evals/live there as the bundle's eval suite and runs `claude plugin eval` on it. Each case
      scaffold builds its workspace as a Tinker root from the snapshot, so an edit made during a run never reaches a
      case and runs can go in parallel. The run folder stays behind as the record of what was measured; the JSON
      result is copied to evals/live/results/<runId>.json. Defaults: --model claude-haiku-5-5 at its own effort, -j 4,
      one run per case unless the case says `runs:`, --ablation none. --effort sets CLAUDE_CODE_EFFORT_LEVEL for
      every claude run of the call, re-runs and baseline runs included (`claude plugin eval` has no effort flag), and
      is recorded as suite.effort; the gate takes model and effort together as the model it compares.
      --adaptive then runs each case that fell short, in this run or in the
      accepted baseline, twice more and merges those runs into the result; a case that fell short here but has fewer
      baseline runs runs again at the baseline's own commit (found by its tree fingerprint), so both sides end with
      the same count and one unlucky run on either side does not decide a gate. A set too small for a paired verdict
      (fewer than 5 baseline cases, such as heldout) whose cost per run here passes the baseline's by more than 10%
      gets the same treatment for each of its cases, so one costly draw does not decide it. A call that starts more
      than 20 agent runs first reads the account's five-hour usage (one Haiku turn) and refuses when the runs likely
      won't fit, at --percent-per-run of the window each; --force skips the check.
      Graders are judged by one pinned model (--judge-model, default an exact Haiku id), recorded in the result, so
      an alias moving to a new release never shifts the scores the gate compares.
      Every run then checks each case against the accepted baseline measured the same way (model and effort, judge,
      --adaptive or not) with the same fixture: a case whose mean fell --collapse-drop (0.67) or more below the
      baseline's runs again from the same snapshot until it has CASE_MIN_RUNS (6) runs, plugin arm only, recorded as
      collapse.rechecked, so the gate can fail it on its own.
gate  Compares a result with evals/live/accepted.json per set (regression, heldout), averaging per case and pooling
      any baseline runs --adaptive measured again. When a set shares at least --min-paired cases with the baseline
      (same case specification and scaffold), the verdict compares those cases pairwise with a one-sided 95% bound.
      Below that threshold it compares the complete unchanged baseline cohort or reports UNVERIFIED. A shared case still
      --case-drop (0.5) or more below its baseline over --case-min-runs (6) or more runs fails its set by itself
      (FAIL: case), since one case collapsing barely moves a set mean. New or changed cases are listed, not gated.
      Exit 0 pass, 1 fail or unverified, 2 invalid. --accept requires a complete, current snapshot and records
      each case's means and fixture hash, the judge and the measured tree's fingerprint.

--host codex|agy runs the same cases through `codex exec` or `agy -p` instead, one at a time, and grades them locally
(scripts/eval_hosts.py says how); its result records the host, and the gate compares it only with that host's own
baseline, evals/live/accepted-<host>.json, never with accepted.json. --adaptive and with-without stay claude-only.

Eval runs cannot sandbox shell tools on Windows, so cases get Read/Grep/Glob, Write/Edit, Skill and Agent only.
Scaffolds are bash: they need bash (Git Bash on Windows) and git on PATH.
"""
import argparse
from datetime import datetime, timezone
import fnmatch
from fractions import Fraction
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
LIVE = Path("evals") / "live"
CASE_ID_PREFIX = "fixture-v2:"
BUNDLE_EVALS = "evals"  # the bundle's eval dir (a single segment, claude plugin eval's default)
SETS = ("regression", "heldout")
PLACEHOLDER = "  append_system_prompt: TINKER_AGENTS_MD"
ROOT_NOTE = ("This session's working directory is the Tinker root: the charter below is its AGENTS.md, and "
             "the charter's relative links and .tinker/ paths resolve against it.")
USAGE_CHECK_ABOVE = 20
RERUNS = 2  # --adaptive: more runs for a case that fell short, so a single miss weighs a third of its score
JUDGE_MODEL = "claude-haiku-5-5"  # an exact id: the CLI's `haiku` alias moves with each release
UNRECORDED_JUDGE = "haiku"  # what a result or baseline without a judgeModel was judged by (the CLI default)
CLAUDE_MODEL = "claude-haiku-5-5"  # the gate's model: a full gate cost about USD 1.3 on it, about USD 40 on Opus
# Five-hour window share of one agent run: Opus measured 0.2-0.57% (2026-10); Haiku's is that scaled by the ~44x
# cost ratio and rounded up, not yet measured.
PERCENT_PER_RUN = {"haiku": 0.05, "other": 0.4}
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # CLAUDE_CODE_EFFORT_LEVEL's levels
# Shared cases a set needs for the paired verdict. 5, not 8, since the gate runs on Haiku: its noisier runs failed a
# 7-case set on means twice (-0.068, -0.080) where pairing found no drop.
MIN_PAIRED = 5
COST_TOLERANCE = 0.10  # the gate's default: a set's cost per run may rise this much over the baseline's
# One case going from 1.0 to 0 moves a set of N cases by only 1/N, inside a paired bound or a set-mean tolerance. So a
# case COLLAPSE_DROP below its baseline runs again until it has CASE_MIN_RUNS runs, and one still CASE_DROP below
# over that many runs fails its set. In the organization's edition two Haiku runs of one tree moved no case by 0.67,
# so the re-runs are rare.
COLLAPSE_DROP = 0.67
CASE_DROP = 0.5
CASE_MIN_RUNS = 6
# Bundle files only another host reads, and the hooks (an eval measures the charter, not this machine's runtime).
NOT_IN_BUNDLE = ("hooks/", "plugin.json", ".agents/plugins/")
RENDER = r"""
import json, sys
from pathlib import Path
tree, home = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(tree / "scripts"))
import install_apps
base, files = install_apps.bundle_files(tree, home, sys.executable, "0.0.0-eval")
sys.stdout.write(json.dumps({"base": str(base), "files": files}))
"""


class EvalError(Exception):
    pass


# ---------------------------------------------------------------- case.yaml (the small subset the cases use)

def _scalar(value):
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        return [_scalar(v) for v in value[1:-1].split(",") if v.strip()]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return int(value) if re.fullmatch(r"\d+", value) else value


def read_case(path):
    """Top-level scalars and inline lists, the execution/context keys, and each grader's own keys."""
    case, section = {"graders": []}, None
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        match = re.match(r"\s*(-\s+)?([A-Za-z_]+):(?:\s+(.*))?$", line)
        if indent == 0:
            if match:
                section = match.group(2)
                if match.group(3):
                    case[section] = _scalar(match.group(3))
                elif section == "runs":
                    case[section] = None
        elif not match:
            continue
        elif section == "graders":
            if match.group(1) and indent == 2:
                case["graders"].append({match.group(2): _scalar(match.group(3) or "")})
            elif indent == 4 and case["graders"]:
                case["graders"][-1].setdefault(match.group(2), _scalar(match.group(3) or ""))
        elif section in ("execution", "context") and indent == 2 and not match.group(1):
            case.setdefault(section, {})[match.group(2)] = _scalar(match.group(3) or "")
    return case


def case_dirs(root):
    root = Path(root)
    live = root / LIVE
    return [p.parent for p in sorted(live.glob("*/case.yaml")) if not p.parent.name.startswith("_")
            and snapshot_source(root, p.relative_to(root)) is not None]


def case_set(case):
    return "heldout" if "heldout" in (case.get("tags") or []) else "regression"


def case_run_count(case, override=None):
    """Distinguish a missing count from an invalid declared or explicit count."""
    count = case.get("runs", 1) if override is None else override
    if type(count) is not int or count < 1:
        label = f"runs for case {case.get('name', '<unnamed>')!r}" if override is None else "--runs"
        raise EvalError(f"{label} must be a positive integer.")
    return count


def selected_case_counts(root, case_glob=None, tags=(), runs=None):
    """The selected case names and requested attempts per arm."""
    if runs is not None:
        case_run_count({}, runs)
    counts = {}
    for folder in case_dirs(root):
        if case_glob and not fnmatch.fnmatchcase(folder.name, case_glob):
            continue
        case = read_case(folder / "case.yaml")
        if tags and not set(tags) & set(case.get("tags") or []):
            continue
        counts[folder.name] = case_run_count(case, runs)
    return counts


def count_runs(root, case_glob=None, tags=(), runs=None, ablation="none"):
    """The agent runs a call starts: matching cases x runs per case x arms (with-without doubles it)."""
    arms = 2 if ablation == "with-without" else 1
    return arms * sum(selected_case_counts(root, case_glob, tags, runs).values())


# ---------------------------------------------------------------- run

def five_hour_usage(claude):
    """(percent used, reset time) from one Haiku turn's rate_limit_event, or None when it cannot be read."""
    command = [claude, "-p", "ok", "--model", "haiku", "--output-format", "stream-json", "--verbose", "--max-turns", "1"]
    try:  # outside any checkout, so no project settings or MCP servers join the probe
        proc = subprocess.run(command, cwd=tempfile.gettempdir(), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
            continue
        window = ((event.get("rate_limit_info") or {}).get("unifiedWindows") or {}).get("five_hour") or {}
        try:
            return 100 * float(window["utilization"]), datetime.fromtimestamp(int(window["resetsAt"]))
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
    return None


def usage_estimate(total, percent):
    """Validate the numeric estimate without a host invocation or an arbitrary percentage cap."""
    if not valid_number(percent) or percent <= 0:
        raise EvalError("--percent-per-run must be a finite positive number.")
    try:
        needed = total * percent
        representable = math.isfinite(needed)
    except OverflowError:
        representable = False
    if not representable:
        raise EvalError("Not starting eval runs: the estimated five-hour window demand is too large to represent. "
                        "Narrow the run or adjust --percent-per-run.")
    return needed


def usage_refusal(claude, total, percent):
    """None when the heuristic estimate fits the five-hour window, else why it does not."""
    try:
        needed = usage_estimate(total, percent)
    except EvalError as error:
        return str(error)
    usage = five_hour_usage(claude)
    if usage is None:
        return ("Could not read the five-hour usage (no rate_limit_event from `claude -p`). "
                "Check that claude works, or pass --force to skip the check.")
    used, resets = usage
    # Compare remaining capacity directly so a tiny positive demand is not rounded away at 100%.
    if needed > 100 - used:
        return (f"Not starting {total} eval runs: at about {percent}% of the five-hour window each they need "
                f"~{round(needed)}%, and {round(used)}% is already used (the window resets at {resets:%H:%M}). "
                "Wait for the reset or narrow the run (--case, --tag, --runs, --ablation none); --force skips this "
                "check.")
    print(f"Five-hour window: {round(used)}% used, this run needs ~{round(needed)}% ({total} runs).")
    return None


def with_runs(case):
    return (case.get("arms") or {}).get("with") or []


def valid_number(value, low=0, high=math.inf):
    try:
        return type(value) in (int, float) and math.isfinite(value) and low <= value <= high
    except OverflowError:
        return False


def run_error(run, native=False):
    if not isinstance(run, dict):
        return "run is not an object"
    if run.get("error") or type(run.get("turns")) is not int or run["turns"] <= 0:
        return "run errored or never started"
    if (native or "exitStatus" in run) and (type(run.get("exitStatus")) is not int or run["exitStatus"] != 0):
        return "missing or nonzero process exit status"
    if (native or "timedOut" in run) and run.get("timedOut") is not False:
        return "missing, malformed or timed-out process status"
    if native and (run.get("workspaceVerified") is not True or type(run.get("workspaceEvidenceVersion")) is not int
                   or run["workspaceEvidenceVersion"] != 1):
        return "missing or unverified native workspace evidence"
    if not valid_number(run.get("score"), high=1):
        return "score must be a finite number from 0 to 1"
    if not valid_number(run.get("costUsd")):
        return "costUsd must be a finite nonnegative number"
    if run.get("skippedPaidGraders", False) is not False:
        return "paid judge graders were skipped or their status is invalid"
    if "judgeCostUsd" in run and not valid_number(run["judgeCostUsd"]):
        return "judgeCostUsd must be a finite nonnegative number"
    return None


def complete(runs):  # an errored run keeps a result invalid whatever follows, so only complete cases run again
    return bool(runs) and all(run_error(r) is None for r in runs)


def below_one(runs):
    return sum(float(r.get("score") or 0) for r in runs) < len(runs)


def costly_cases(doc, accepted, args):
    """--adaptive: the cases of each set too small for a paired verdict (fewer than MIN_PAIRED baseline cases) whose
    mean cost per run here passes the baseline's by more than COST_TOLERANCE, when this run covers every baseline
    case of the set; there one costly draw would otherwise decide the gate."""
    if not measured_alike(accepted, args):
        return set()
    here = {case.get("name"): with_runs(case) for case in doc.get("cases") or []}
    costly = set()
    for name, totals in (accepted.get("sets") or {}).items():
        members = [case for case, means in (accepted.get("cases") or {}).items() if means.get("set") == name]
        if not members or len(members) >= MIN_PAIRED or not all(complete(here.get(case)) for case in members):
            continue
        cost = mean([mean([float(r.get("costUsd") or 0) for r in here[case]]) for case in members])
        if cost > float(totals.get("costPerRunUsd") or 0) * (1 + COST_TOLERANCE):
            costly.update(members)
    return costly


def auxiliary_runs(doc, command, cwd, env, path, case, expected):
    """Keep each launched rerun's actual exit status, adding readable reported cost only to a valid total."""
    status = subprocess.run(command, cwd=cwd, env=env).returncode
    attempt = {"result": path.name, "case": case, "exitStatus": status, "usable": False}
    doc.setdefault("auxiliaryAttempts", []).append(attempt)
    runs, detail = [], ""
    try:
        report = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_report_object)
        if not isinstance(report, dict) or not valid_number(report.get("costUsd", 0)):
            raise ValueError("bad rerun report")
        total = float(doc.get("costUsd") or 0) + report.get("costUsd", 0)
        if not valid_number(total):
            raise ValueError("rerun cost total must be finite and nonnegative")
        doc["costUsd"] = round(total, 4)
        cases = report.get("cases")
        if (report.get("partial", False) is False and isinstance(cases, list) and len(cases) == 1
                and isinstance(cases[0], dict) and cases[0].get("name") == case):
            arms = cases[0].get("arms")
            if isinstance(arms, dict) and arms.get("without") in (None, []):
                runs = arms.get("with")
    except (OSError, ValueError, TypeError, RecursionError, OverflowError) as error:
        detail = f" ({error})"
    if status or not isinstance(runs, list) or len(runs) != expected or not complete(runs):
        print(f"Invalid rerun: {case} ({path.name}, CLI exit {status}); evidence not merged{detail}.", file=sys.stderr)
        return []
    attempt["usable"] = True
    return runs


def auxiliary_failed(doc):
    return any(not attempt["usable"] for attempt in doc.get("auxiliaryAttempts", []))


def rerun_short(args, claude, base, bundle, env, doc, run_dir, short_before=(),
                why="fell short, here or in the baseline"):
    """--adaptive: run each case that fell short here or is named in short_before RERUNS more times, unless it
    already has more than RERUNS runs, and merge those runs into the result document."""
    def fell_short(case):
        runs = with_runs(case)
        return complete(runs) and len(runs) <= RERUNS and (below_one(runs) or case.get("name") in short_before)
    short = [case for case in doc.get("cases") or [] if fell_short(case)]
    doc["adaptive"] = True
    doc.setdefault("mergedFrom", [])
    if short:
        print(f"Adaptive: {len(short)} case(s) {why}; each runs {RERUNS} more times: "
              f"{', '.join(c['name'] for c in short)}", flush=True)
    refusal = (None if args.force or RERUNS * len(short) <= USAGE_CHECK_ABOVE
               else usage_refusal(claude, RERUNS * len(short), args.percent_per_run))
    if refusal:
        print(f"{refusal} The first runs stand.", file=sys.stderr)
        short = []
    for case in short:
        again_path = run_dir / f"rerun-{case['name']}.json"
        command = base + ["--ablation", "none", "--json", str(again_path), "--case", case["name"],
                          "--runs", str(RERUNS)]
        runs = auxiliary_runs(doc, command, bundle, env, again_path, case["name"], RERUNS)
        if not runs:
            break
        case["arms"]["with"].extend(runs)
        doc["mergedFrom"].append(again_path.name)


def baseline_topup(args, root, claude, env, doc, run_dir, accepted, costly=()):
    """--adaptive: run each case that fell short here, or was re-run for cost (costly), but has fewer runs in the
    baseline again at the baseline's own measured tree until the counts match, and record those runs as baselineTopUp
    for the gate to pool. A baseline case perfect in its one adaptive run otherwise weighs against three runs here."""
    if not measured_alike(accepted, args) or not accepted.get("tree"):
        return
    needs = {}
    for case in doc.get("cases") or []:
        runs, before = with_runs(case), (accepted.get("cases") or {}).get(case.get("name"))
        if (before and complete(runs) and (below_one(runs) or case.get("name") in costly)
                and before["runs"] < len(runs)):
            needs[case["name"]] = len(runs) - before["runs"]
    if not needs:
        return
    commit, tree = baseline_commit(root, accepted["tree"], run_dir / "baseline", accepted.get("commit"))
    if not commit:
        print(f"Adaptive: no recent commit holds the baseline's measured tree ({accepted['tree']}), so "
              f"{', '.join(needs)} keep their baseline runs; the gate lists them as uneven.", file=sys.stderr)
        return
    total = sum(needs.values())
    refusal = None if args.force or total <= USAGE_CHECK_ABOVE else usage_refusal(claude, total, args.percent_per_run)
    if refusal:
        print(f"{refusal} The baseline keeps its runs.", file=sys.stderr)
        return
    print(f"Adaptive: at the baseline's commit {commit[:7]}, {len(needs)} case(s) run until both sides have the "
          f"same count: {', '.join(f'{name} +{extra}' for name, extra in needs.items())}", flush=True)
    bundle = render_bundle(tree, run_dir / "baseline" / "home")
    topup = {}
    for name, extra in needs.items():
        path = run_dir / f"baseline-{name}.json"
        command = eval_command(claude, args) + ["--ablation", "none", "--json", str(path), "--case", name,
                                               "--runs", str(extra)]
        runs = auxiliary_runs(doc, command, bundle, env, path, name, extra)
        if not runs:
            break
        topup[name] = runs
    if topup:
        doc["baselineTopUp"] = {"commit": commit, "tree": accepted["tree"], "cases": topup}


def recheck_collapsed(args, claude, base, bundle, env, doc, run_dir, accepted, tree):
    """Run each case whose mean here fell --collapse-drop or more below the baseline's (pooled with any runs --adaptive
    measured again at its commit), with the same case.yaml, again until it has CASE_MIN_RUNS runs, plugin arm only,
    and merge those runs into the result. Only against a baseline measured the way this run measures: model and
    effort, judge, and --adaptive or not."""
    if (args.collapse_drop <= 0 or not accepted or str(accepted.get("model")) != identity(args.model, args.effort)
            or judge_of(accepted) != str(args.judge_model) or bool(accepted.get("adaptive")) != bool(args.adaptive)):
        return
    before = pooled_baseline(accepted, doc.get("baselineTopUp"))[0].get("cases") or {}
    needs = {}
    for case in doc.get("cases") or []:
        name, runs = case.get("name"), with_runs(case)
        was = before.get(name)
        if (not was or not complete(runs) or len(runs) >= CASE_MIN_RUNS
                or not (tree / LIVE / str(name) / "case.yaml").is_file()):
            continue
        here = case_hash(tree, name)
        drop = float(was["score"]) - mean([r["score"] for r in runs])
        if was.get("case") == here and drop >= args.collapse_drop:
            needs[name] = CASE_MIN_RUNS - len(runs)
    doc["collapse"] = {"drop": args.collapse_drop, "minRuns": CASE_MIN_RUNS, "rechecked": []}
    if not needs:
        return
    total = sum(needs.values())
    refusal = None if args.force or total <= USAGE_CHECK_ABOVE else usage_refusal(claude, total, args.percent_per_run)
    if refusal:
        print(f"{refusal} The collapsed cases keep their runs.", file=sys.stderr)
        return
    print(f"Collapsed against the baseline, so each runs until it has {CASE_MIN_RUNS} runs: "
          f"{', '.join(f'{name} +{extra}' for name, extra in needs.items())}", flush=True)
    cases = {case.get("name"): case for case in doc.get("cases") or []}
    for name, extra in needs.items():
        path = run_dir / f"collapse-{name}.json"
        command = base + ["--ablation", "none", "--json", str(path), "--case", name, "--runs", str(extra)]
        runs = auxiliary_runs(doc, command, bundle, env, path, name, extra)
        if not runs:
            break
        cases[name]["arms"]["with"].extend(runs)
        doc["collapse"]["rechecked"].append(name)


def tree_fingerprint(tree):
    """A short SHA-256 of the files under tree, paths and contents with CRLF read as LF, leaving out the baseline
    files, results and Python's bytecode caches (rendering a bundle writes them into the tree), so a committed tree
    can be matched with the snapshot a result was measured on."""
    tree, skip = Path(tree), re.escape(LIVE.as_posix()) + r"/accepted(-\w+)?\.json"
    digest = hashlib.sha256()
    for rel in sorted(p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()):
        if (re.fullmatch(skip, rel) or rel.startswith((LIVE / "results").as_posix() + "/")
                or "__pycache__" in rel.split("/")):
            continue
        digest.update(rel.encode("utf-8") + b"\0" + (tree / rel).read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()[:16]


def extract_commit(root, commit, dest):
    """The files of commit as git stores them (LF), written under dest."""
    archive = subprocess.run(["git", "-C", str(root), "-c", "core.autocrlf=false", "archive", "--format=tar", commit],
                             capture_output=True)
    if archive.returncode != 0:
        raise EvalError(f"git archive {commit} failed: {archive.stderr.decode('utf-8', 'replace').strip()}")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        members = tar.getmembers()
        for member in members:
            path = Path(member.name)
            if path.anchor or ".." in path.parts or not (member.isdir() or member.isreg()):
                raise EvalError(f"Archived snapshot requires ordinary files and directories: {member.name}")
        Path(dest).mkdir(parents=True, exist_ok=True)
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, members=members, filter="data")
        else:  # the checks above also apply to Python 3.11 builds without extraction filters
            tar.extractall(dest, members=members)


def baseline_commit(root, fingerprint, scratch, recorded_commit=None):
    """(commit, extracted tree) for the commit whose files match the baseline's measured tree: HEAD, else one of the
    last ten commits that changed the baseline file; (None, None) when none does."""
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
    log = subprocess.run(["git", "-C", str(root), "log", "--format=%H", "-n", "10", "--",
                          (LIVE / "accepted.json").as_posix()], capture_output=True, text=True)
    candidates = [c for c in dict.fromkeys([head.stdout.strip(), recorded_commit, *log.stdout.split()])
                  if isinstance(c, str) and re.fullmatch(r"[0-9a-f]{7,64}", c)]
    for index, commit in enumerate(candidates):
        dest = Path(scratch) / f"candidate-{index}"
        try:
            extract_commit(root, commit, dest)
        except EvalError:
            continue
        if tree_fingerprint(dest) == fingerprint:
            identity = subprocess.run(["git", "-C", str(root), "rev-parse", commit], capture_output=True, text=True)
            return identity.stdout.strip() or commit, dest
        shutil.rmtree(dest, ignore_errors=True)
    return None, None


def snapshot_source(root, relative):
    path = Path(relative)
    if path.anchor or ".." in path.parts:
        raise EvalError(f"Path outside the checkout: {relative}")
    if not path.parts:
        return None
    source = Path(root)
    for component in path.parts:
        source /= component
        try:
            info = source.lstat()  # do not follow the leaf or a replaced parent directory
        except (FileNotFoundError, NotADirectoryError):
            return None
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise EvalError(f"Snapshot refuses symbolic links and junctions: {relative}")
    return source if stat.S_ISREG(info.st_mode) else None


def snapshot(root, dest):
    """Copy ordinary tracked and untracked-but-not-ignored files; links are not snapshot inputs."""
    listed = subprocess.run(["git", "-C", str(root), "-c", "core.quotepath=off", "ls-files", "-z", "--cached",
                             "--others", "--exclude-standard"], capture_output=True)
    if listed.returncode != 0:
        raise EvalError(f"Listing the working tree of {root} failed (eval_live.py runs from a git checkout).")
    count = 0
    for rel in listed.stdout.decode("utf-8").split("\0"):
        source = snapshot_source(root, rel)
        if source is None:  # deleted from the working tree, or a submodule directory
            continue
        target = Path(dest) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        count += 1
    return count


def fill_case(text, charter):
    block = "\n".join(f"    {line}" if line else "" for line in [ROOT_NOTE, "", *charter.splitlines()])
    text = text.replace(PLACEHOLDER, "  append_system_prompt: |\n" + block)
    if not re.search(r"(?m)^runs:", text):  # one run per case unless the case asks for more
        text = re.sub(r"(?m)^(name:.*)$", r"\1\nruns: 1", text, count=1)
    return text


def render_bundle(tree, home):
    """The Claude plugin bundle the installer would render from tree, minus hooks, plus the live eval suite."""
    proc = subprocess.run([sys.executable, "-I", "-c", RENDER, str(tree), str(home)], capture_output=True,
                          text=True, encoding="utf-8")
    if proc.returncode != 0:
        raise EvalError(f"Rendering the bundle failed:\n{proc.stderr.strip()}")
    rendered = json.loads(proc.stdout)
    bundle = Path(rendered["base"])
    for rel, content in rendered["files"].items():
        if rel.startswith(NOT_IN_BUNDLE):
            continue
        if rel == ".claude-plugin/plugin.json":
            manifest = json.loads(content)
            manifest.pop("hooks", None)
            content = json.dumps(manifest, indent=2) + "\n"
        path = bundle / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
    charter = (tree / "AGENTS.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    source, evals = tree / LIVE, bundle / BUNDLE_EVALS
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if not path.is_file() or rel.parts[0] == "results" or re.fullmatch(r"accepted(-\w+)?\.json", rel.as_posix()):
            continue
        target = evals / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.name == "case.yaml":
            target.write_text(fill_case(path.read_text(encoding="utf-8"), charter), encoding="utf-8", newline="\n")
        else:
            target.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
    # The scaffolds' Tinker root: the snapshot, never the live checkout.
    (evals / "_shared" / "root.txt").write_text(tree.as_posix() + "\n", encoding="utf-8", newline="\n")
    return bundle


def scaffold_env():
    """PATH with Git Bash first on Windows: from Windows, `bash` is often WSL's, which cannot run the scaffolds."""
    env = os.environ.copy()
    git = shutil.which("git")
    if os.name == "nt" and git:
        git_bin = Path(git).resolve().parent.parent / "bin"
        if (git_bin / "bash.exe").is_file():
            env["PATH"] = str(git_bin) + os.pathsep + env.get("PATH", "")
    missing = [tool for tool in ("bash", "git") if not shutil.which(tool, path=env.get("PATH"))]
    if missing:
        raise EvalError(f"The case scaffolds need {' and '.join(missing)} on PATH.")
    return env


def accepted_file(args, root, host="claude"):
    """--accepted, else the host's own baseline: accepted.json for claude, accepted-<host>.json for another host."""
    name = "accepted.json" if host == "claude" else f"accepted-{host}.json"
    return Path(args.accepted) if args.accepted else Path(root) / LIVE / name


def host_of(record):
    """The host a result or baseline was measured on; one without a host is a claude one."""
    return str(record.get("host") or "claude")


def known_host_version(value):
    """Apply the native runner's version format to saved version identities."""
    from eval_hosts import known_host_version as recognized  # noqa: PLC0415 (native only)

    return recognized(value)


def read_accepted(args, root):
    path = accepted_file(args, root)
    try:
        if not path.is_file():
            return {}
        record = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_report_object)
        validate_baseline(record)
        return record
    except (OSError, ValueError, RecursionError, EvalError):
        return {}


def judge_of(record):
    """The grader model a result (its suite) or a baseline was judged by."""
    suite = record.get("suite") if isinstance(record.get("suite"), dict) else {}
    return str(record.get("judgeModel") or suite.get("judgeModel") or UNRECORDED_JUDGE)


def identity(model, effort=None):
    """The model as the gate compares it: with its effort when one was set (`claude-haiku-5-5@low`), since effort
    changes behaviour as much as the model does. A host's "provider-default" effort is no set effort."""
    return f"{model}@{effort}" if effort and effort != "provider-default" else str(model)


def measured_alike(accepted, args):
    """Whether the baseline was measured the way this run measures: same model, effort and judge, --adaptive. Only
    then do its short cases and costs steer this run's re-runs: a case Opus aces is no stable case on Haiku."""
    return (bool(accepted) and str(accepted.get("model")) == identity(args.model, args.effort)
            and bool(accepted.get("adaptive"))
            and judge_of(accepted) == str(args.judge_model))


def short_in_baseline(accepted, args):
    """The cases the accepted baseline recorded below 1.0, when it was measured the way this run measures."""
    if not measured_alike(accepted, args):
        return set()
    return {name for name, means in (accepted.get("cases") or {}).items() if float(means.get("score", 1)) < 1}


def eval_command(claude, args):
    return [claude, "plugin", "eval", ".", "--eval-dir", BUNDLE_EVALS, "--scaffold", "--allow-tools", "Write", "Edit",
            # Claude's default threshold 1 makes valid imperfect scores exit nonzero. The Tinker gate owns
            # comparison; threshold 0 preserves measurements while infrastructure errors still fail closed.
            "--trust-plugin", "--no-publish", "--threshold", "0", "--model", args.model, "--judge-model", args.judge_model,
            "--concurrency", str(args.jobs)] + (["--keep-temp"] if args.keep_temp else [])


def unique_report_object(pairs):
    """Reject duplicate keys rather than silently discarding evidence in a fresh host report."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def initial_result_error(doc, expected, ablation):
    """Require the selected initial attempts, separately from their behavioral validity.

    Imperfect scores and explicitly errored attempts are still preserved for the
    existing gate and adaptive-run rules; do not mistake missing/extra attempts
    for the requested sample merely because the host exited successfully.
    """
    cases = doc.get("cases")
    if not isinstance(cases, list) or not cases:
        return "missing or empty case list"
    seen = set()
    required = (("with", "plugin"),)
    if ablation == "with-without":
        required += (("without", "no-plugin"),)
    for case in cases:
        name = case.get("name") if isinstance(case, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or name in seen:
            return "invalid or duplicate case name"
        if name not in expected:
            return f"{name}: case not selected for the initial run"
        seen.add(name)
        arms = case.get("arms")
        for arm, label in required:
            runs = arms.get(arm) if isinstance(arms, dict) else None
            if not isinstance(runs, list) or not runs or any(not isinstance(run, dict) or not run for run in runs):
                return f"{name}: missing or malformed {label}-arm attempts"
            if len(runs) != expected[name]:
                return f"{name}: expected {expected[name]} initial {label}-arm attempts, got {len(runs)}"
        if ablation == "none" and arms.get("without") not in (None, []):
            return f"{name}: unexpected no-plugin-arm attempts"
    if missing := sorted(expected.keys() - seen):
        return "missing selected initial cases: " + ", ".join(missing)
    return None


def run(args, root, temp=None):
    if args.host != "claude":
        import eval_hosts  # noqa: PLC0415 (only another host needs it)
        return eval_hosts.run_host(args, root, temp, sys.modules[__name__])
    if args.effort and args.effort not in EFFORTS:
        raise EvalError(f"--effort on claude is one of {', '.join(EFFORTS)}; leave it out for the model's own.")
    claude = shutil.which("claude")
    if not claude:
        raise EvalError("claude is not on PATH.")
    planned = selected_case_counts(root, args.case, args.tag or (), args.runs)
    total = sum(planned.values()) * (2 if args.ablation == "with-without" else 1)
    if total == 0:
        raise EvalError("No case matches --case/--tag.")
    usage_estimate(total, args.percent_per_run)  # invalid numeric input is not a usage-check override
    if not args.force and total > USAGE_CHECK_ABOVE:
        refusal = usage_refusal(claude, total, args.percent_per_run)
        if refusal:
            raise EvalError(refusal)
    env = scaffold_env()
    env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)  # every claude child of this call, re-runs and top-ups too, reads it
    if args.effort:
        env["CLAUDE_CODE_EFFORT_LEVEL"] = args.effort

    run_id = f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
    run_dir = Path(temp or tempfile.gettempdir()) / f"tinker_eval_{run_id}"
    tree = run_dir / "tinker"
    source_commit = checkout_commit(root)
    snapshot(root, tree)
    expected = selected_case_counts(tree, args.case, args.tag or (), args.runs)
    if expected != planned:
        raise EvalError("Case selection or run count changed while snapshotting; re-run.")
    measurement = measured_snapshot(tree, source_commit)
    bundle = render_bundle(tree, run_dir / "home")
    result = run_dir / "result.json"
    base = eval_command(claude, args)
    command = base + ["--json", str(result), "--ablation", args.ablation]
    if args.case:
        command += ["--case", args.case]
    if args.tag:
        command += ["--tag", *args.tag]
    if args.runs is not None:
        command += ["--runs", str(args.runs)]
    print(f"Run folder: {run_dir} ({total} agent runs)", flush=True)
    code = subprocess.run(command, cwd=bundle, env=env).returncode
    if not result.is_file():
        print(f"No result was written ({result}); claude exited with {code}.", file=sys.stderr)
        return code or 1
    try:
        doc = json.loads(result.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_report_object)
    except (OSError, ValueError, RecursionError) as error:
        print(f"Unreadable initial result ({result}); raw file retained: {error}", file=sys.stderr)
        return code or 1
    if not isinstance(doc, dict):
        print(f"Invalid initial result ({result}): expected a JSON object; raw file retained.", file=sys.stderr)
        return code or 1
    issue = initial_result_error(doc, expected, args.ablation)
    if issue:
        code = code or 1
        doc["resultError"] = issue
        print(f"Invalid initial result: {issue}", file=sys.stderr)
    doc.update(measurement, suiteExitStatus=code, auxiliaryAttempts=[],
               initialRunPlan={"cases": expected, "ablation": args.ablation})
    partial = doc.get("partial", False) is not False
    doc["suite"] = dict(doc["suite"] if isinstance(doc.get("suite"), dict) else {}, judgeModel=args.judge_model)
    if args.effort:
        doc["suite"]["effort"] = args.effort
    if code == 0 and not partial:
        accepted = verified_baseline(read_accepted(args, root), root, run_dir / "legacy-baseline")
        if args.adaptive:
            rerun_short(args, claude, base, bundle, env, doc, run_dir, short_in_baseline(accepted, args))
            if not auxiliary_failed(doc):
                costly = costly_cases(doc, accepted, args)
                rerun_short(args, claude, base, bundle, env, doc, run_dir, costly,
                            why="cost more than the baseline in a set too small to pair")
                if not auxiliary_failed(doc):
                    baseline_topup(args, root, claude, env, doc, run_dir, accepted, costly)
        if not auxiliary_failed(doc):
            recheck_collapsed(args, claude, base, bundle, env, doc, run_dir, accepted, tree)
    code = code or int(auxiliary_failed(doc))
    doc["suiteExitStatus"] = code
    result.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
    kept = Path(root) / LIVE / "results" / f"{run_id}.json"
    kept.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(result, kept)
    print(f"Result: {kept.as_posix()}")  # forward slashes: an unquoted backslash path breaks in bash
    return code or int(partial)


# ---------------------------------------------------------------- gate

def mean(values):
    try:
        return math.fsum(v / len(values) for v in values)
    except OverflowError:
        # Even the scaled sum can overflow by rounding at the finite limit.
        # Keep the ordinary path unchanged and recover the exact finite mean.
        return float(sum(Fraction(v) for v in values) / len(values))


def case_means(result, root):
    """Means on the plugin arm, and invalid case runs that must never produce a verdict."""
    means, errored, seen = {}, [], set()
    known = {folder.name: folder / "case.yaml" for folder in case_dirs(root)}
    cases = result.get("cases")
    if not isinstance(cases, list):
        raise EvalError("The result does not contain a case list.")
    native = host_of(result) != "claude"
    for case in cases:
        name = case.get("name") if isinstance(case, dict) else None
        if not isinstance(name, str) or name not in known:
            raise EvalError(f"Unknown case in the result: {name!r}.")
        if name in seen:
            raise EvalError(f"Duplicate case in the result: {name}.")
        seen.add(name)
        arms = case.get("arms")
        runs = arms.get("with") if isinstance(arms, dict) else None
        if not isinstance(runs, list) or not runs:
            errored.append(f"{name}: no plugin-arm runs")
            continue
        issues = [(index, run_error(run, native=native)) for index, run in enumerate(runs, 1)]
        errors = [f"{name} #{index}: {issue}" for index, issue in issues if issue]
        if errors:
            errored.extend(errors)
            continue
        means[name] = {"set": case_set(read_case(known[name])), "score": mean([r["score"] for r in runs]),
                       "costPerRunUsd": mean([r["costUsd"] for r in runs]), "runs": len(runs)}
    return means, errored


def case_hash(root, name):
    """Versioned identity of the case data and shared scaffold files, normalized like the rendered bundle."""
    live = Path(root) / LIVE
    digest = hashlib.sha256()
    for directory in (live / name, live / "_shared"):
        files = sorted((p for p in directory.rglob("*") if p.is_file()), key=lambda p: p.relative_to(live).as_posix())
        for path in files:
            rel = path.relative_to(live)
            if "__pycache__" in rel.parts or rel.as_posix() == "_shared/root.txt":  # generated scratch file
                continue
            data = path.read_bytes().replace(b"\r\n", b"\n")
            digest.update(rel.as_posix().encode("utf-8") + b"\0" + str(len(data)).encode("ascii") + b"\0" + data)
    return CASE_ID_PREFIX + digest.hexdigest()[:16]


def case_inventory(root):
    return {folder.name: {"case": case_hash(root, folder.name), "set": case_set(read_case(folder / "case.yaml"))}
            for folder in case_dirs(root)}


def checkout_commit(root):
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
    return head.stdout.strip() if head.returncode == 0 else None


def measured_snapshot(tree, source_commit):
    """Identify the snapshot before any model sees it, not by inspecting the checkout when the gate runs."""
    return {"tree": tree_fingerprint(tree), "sourceCommit": source_commit, "caseInventory": case_inventory(tree)}


def verified_baseline(accepted, root, scratch):
    """Recover v1 case identities only from an archive known to equal the historical measured tree."""
    candidates = {name: case for name, case in accepted.get("cases", {}).items()
                  if re.fullmatch(r"[0-9a-f]{12}", case.get("case") or "")}
    if not candidates or not accepted.get("tree"):
        return accepted
    _, tree = baseline_commit(root, accepted["tree"], scratch, accepted.get("commit"))
    if not tree:
        return accepted
    cases = dict(accepted["cases"])
    for name, case in candidates.items():
        yaml = tree / LIVE / name / "case.yaml"
        if not yaml.is_file():
            continue
        data = yaml.read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(data).hexdigest()[:12] == case["case"]:
            cases[name] = {**case, "case": case_hash(tree, name)}
    return {**accepted, "cases": cases}


def bound(values, sign):
    """The mean plus sign times a one-sided 95% t bound (Cornish-Fisher approximation of the quantile)."""
    n, centre = len(values), mean(values)
    if n < 2:
        return centre
    variance = sum((v - centre) ** 2 for v in values) / (n - 1)
    return centre + sign * (1.645 + 1.524 / (n - 1)) * (variance / n) ** 0.5


def paired_sets(means, compare, inventory, min_paired, case_drop=CASE_DROP, case_min_runs=CASE_MIN_RUNS):
    """Per set, cases measured on both sides with the same fixture: their mean score change with its 95% upper
    bound and mean cost change with its 95% lower bound, when there are at least min_paired of them. Also the notes
    on cases left out (new or changed) and on cases that dropped by half a point or more, and per set the shared
    cases still case_drop or more below the baseline over case_min_runs or more runs, which fail it by themselves."""
    before = (compare or {}).get("cases") or {}
    paired, notes, collapsed, comparable = {}, [], {}, {}
    for name in SETS:
        mine = sorted(case for case, m in means.items() if m["set"] == name)
        both = [case for case in mine if case in before and before[case].get("set") == name
                and before[case].get("case") == inventory[case]["case"]]
        comparable[name] = set(both)
        skipped = [case for case in mine if case not in both]
        if skipped and before:
            notes.append(f"{name}: new or changed cases, not gated: {', '.join(skipped)}")
            notes.append(f"Standalone {name} scores ({len(skipped)} cases): " + ", ".join(
                f"{case} {means[case]['score']:.3f}" for case in skipped) + ".")
        failed = [c for c in both if means[c]["runs"] >= case_min_runs
                  and means[c]["score"] - before[c]["score"] <= -case_drop]
        if failed:
            collapsed[name] = [f"{c} ({before[c]['score']:.2f} -> {means[c]['score']:.2f} over {means[c]['runs']} runs)"
                               for c in failed]
        if len(both) < min_paired:
            continue
        score = [means[c]["score"] - before[c]["score"] for c in both]
        cost = [means[c]["costPerRunUsd"] - before[c]["costPerRunUsd"] for c in both]
        paired[name] = {"n": len(both), "scoreDelta": mean(score), "scoreUpper": bound(score, 1),
                        "costDelta": mean(cost), "costLower": bound(cost, -1),
                        "baseCost": mean([before[c]["costPerRunUsd"] for c in both])}
        drops = [c for c, d in zip(both, score) if d <= -0.5 and c not in failed]
        if drops:
            notes.append(f"{name}: cases that dropped by 0.5 or more (check their graders): {', '.join(drops)}")
    return paired, notes, collapsed, comparable


def summarize(result, root):
    """Per-set score and cost per run of the plugin arm, averaged per case so a case that --adaptive re-ran weighs
    what a case run once does, the set's run count, and the cases with errored runs."""
    means, errored = case_means(result, root)
    if not means and not errored:
        raise EvalError("The result holds no case runs.")
    return summarize_means(means), errored


def summarize_means(means):
    summary = {}
    for name in SETS:
        items = [m for m in means.values() if m["set"] == name]
        if items:
            summary[name] = {"score": round(mean([m["score"] for m in items]), 3),
                             "costPerRunUsd": round(mean([m["costPerRunUsd"] for m in items]), 4),
                             "runs": sum(m["runs"] for m in items)}
    return summary


def pooled_mean(previous, previous_count, values):
    """Preserve ordinary arithmetic, but never let a finite weighted mean
    become infinite merely because its intermediate sum overflows."""
    count = previous_count + len(values)
    try:
        combined = (previous * previous_count + sum(values)) / count
    except OverflowError:
        combined = math.inf
    if valid_number(combined):
        return combined
    try:
        # Positive finite observations can have a finite mean even when their
        # sum is beyond the float range. Pool their exact represented numbers.
        combined = float((Fraction(previous) * previous_count
                          + sum(Fraction(value) for value in values)) / count)
    except (OverflowError, ValueError) as error:
        raise EvalError("Nonfinite pooled baseline mean.") from error
    if not valid_number(combined):
        raise EvalError("Nonfinite pooled baseline mean.")
    return combined


def pooled_baseline(accepted, topup):
    """The baseline with the runs --adaptive measured again at its own commit: each such case's means pool its
    accepted runs with the new ones, and its set's means move by that case's change over the set's case count. Also
    the lines that say what was pooled."""
    sets = {name: dict(means) for name, means in (accepted.get("sets") or {}).items()}
    cases = {name: dict(means) for name, means in (accepted.get("cases") or {}).items()}
    lines = []
    cost_changes = {}
    if topup is None:
        return accepted, []
    if (not isinstance(topup, dict) or not accepted.get("tree") or topup.get("tree") != accepted["tree"]
            or not isinstance(topup.get("cases"), dict)):
        raise EvalError("Baseline top-ups do not identify the accepted measured tree.")
    for name, runs in sorted(topup["cases"].items()):
        before = cases.get(name)
        if not before or not isinstance(runs, list) or not complete(runs):
            raise EvalError(f"Invalid baseline top-up runs for {name}.")
        count = before["runs"] + len(runs)
        score = pooled_mean(before["score"], before["runs"], [float(r["score"]) for r in runs])
        cost = pooled_mean(before["costPerRunUsd"], before["runs"], [float(r["costUsd"]) for r in runs])
        peers = sum(1 for other in cases.values() if other.get("set") == before["set"])
        if before["set"] in sets and peers:
            totals = sets[before["set"]]
            totals["score"] = round(totals["score"] + (score - before["score"]) / peers, 3)
            totals["costPerRunUsd"] = round(totals["costPerRunUsd"] + (cost - before["costPerRunUsd"]) / peers, 4)
            if not math.isfinite(totals["score"]):
                raise EvalError("Invalid pooled baseline set mean.")
            cost_changes.setdefault(before["set"], []).append((before["costPerRunUsd"], cost, peers))
            totals["runs"] += len(runs)
        cases[name] = {**before, "score": round(score, 3), "costPerRunUsd": round(cost, 4), "runs": count}
        lines.append(f"{name} {before['score']} over {before['runs']} -> {round(score, 3)} over {count}")
    for group, changes in cost_changes.items():
        totals = sets[group]
        if valid_number(totals["costPerRunUsd"]):
            continue
        # Repeated rounding can make valid small decreases negative. Preserve
        # the historical calculation when valid; otherwise start from the
        # original recorded aggregate, apply all unrounded changes, then round
        # once. Do not estimate missing precision or clamp an invalid total.
        try:
            adjusted = Fraction(accepted["sets"][group]["costPerRunUsd"]) + sum(
                (Fraction(cost) - Fraction(previous)) / peers for previous, cost, peers in changes)
            adjusted = round(float(adjusted), 4)
        except (OverflowError, ValueError) as error:
            raise EvalError("Invalid pooled baseline set mean.") from error
        if not valid_number(adjusted):
            raise EvalError("Invalid pooled baseline set mean.")
        totals["costPerRunUsd"] = adjusted
    return {**accepted, "sets": sets, "cases": cases}, lines


def uneven_cases(means, accepted):
    """Cases that fell short on one side and ran a different number of times on each, so their means compare runs
    of unequal weight; a baseline case perfect in its one adaptive run is the usual one."""
    lines = []
    for name, now in sorted(means.items()):
        before = ((accepted or {}).get("cases") or {}).get(name)
        if before and (now["score"] < 1 or before["score"] < 1) and now["runs"] != before["runs"]:
            lines.append(f"{name} ({round(now['score'], 3)} over {now['runs']} here, {before['score']} over "
                         f"{before['runs']} in the baseline)")
    return lines


def native_short_drops(means, compare, comparable, case_drop, case_min_runs):
    """Severe, comparable native drops that still need the existing case-collapse sample count."""
    before = compare.get("cases") or {}
    threshold = max(COLLAPSE_DROP, case_drop)
    pending = {}
    for group, cohort in comparable.items():
        for name in sorted(cohort):
            now, baseline = means[name], before[name]
            drop = baseline["score"] - now["score"]
            if now["runs"] < case_min_runs and (drop >= threshold or
                    math.isclose(drop, threshold, rel_tol=0, abs_tol=1e-12)):
                pending.setdefault(group, []).append(
                    f"{name} ({baseline['score']:.2f} -> {now['score']:.2f} over {now['runs']} runs)")
    return pending


def gate(args, root):
    result_path = Path(args.result)
    if not result_path.is_file():  # Path("") is the current folder
        print(f"INVALID: --result {args.result!r} is not a result file; pass the path `run` printed after Result:.")
        return 2
    try:
        result = json.loads(result_path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_report_object)
        if not isinstance(result, dict):
            raise EvalError("The result must be a JSON object.")
        if result.get("partial", False) is not False:
            raise EvalError("The evaluation suite result is partial or its partial status is invalid.")
        if "suiteExitStatus" in result and (type(result["suiteExitStatus"]) is not int or result["suiteExitStatus"]):
            raise EvalError("The evaluation suite process did not exit successfully.")
        attempts = result.get("auxiliaryAttempts", [])
        if not isinstance(attempts, list) or any(not isinstance(attempt, dict) or attempt.get("usable") is not True
                or type(attempt.get("exitStatus")) is not int or attempt["exitStatus"] != 0 for attempt in attempts):
            raise EvalError("The evaluation suite includes failed rerun evidence.")
        host = host_of(result)
        if host not in ("claude", "codex", "agy"):
            raise EvalError(f"Unknown evaluation host: {host!r}.")
        if host != "claude" and result.get("baselineTopUp") is not None:
            raise EvalError("native results cannot include baseline top-ups")
        accepted_path = accepted_file(args, root, host)
        if host != "claude" and accepted_path.resolve() == (Path(root) / LIVE / "accepted.json").resolve():
            raise EvalError(f"a {host} result is never compared with or accepted into the claude baseline "
                            f"{accepted_path}; drop --accepted to use accepted-{host}.json.")
        accepted = None
        if accepted_path.is_file():
            accepted = json.loads(accepted_path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_report_object)
            validate_baseline(accepted)
        if accepted and host_of(accepted) != host:
            raise EvalError(f"the result was measured on {host} and the baseline {accepted_path} on "
                            f"{host_of(accepted)}; hosts are never compared, so neither a verdict nor --accept applies.")
        suite = result.get("suite") or {}
        setup = result.get("userSetup") or {}
        if not isinstance(suite, dict) or not isinstance(setup, dict):
            raise EvalError("The result has invalid suite or user setup metadata.")
        measured = result.get("caseInventory")
        source_commit = result.get("sourceCommit")
        if source_commit is not None and (not isinstance(source_commit, str)
                                          or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source_commit)):
            raise EvalError("Malformed source commit in result.")
        if not valid_number(result.get("judgeCostUsd", 0)):
            raise EvalError("judgeCostUsd must be a finite nonnegative number.")
        if not all(valid_number(value) for value in (args.score_tolerance, args.cost_tolerance, args.case_drop)) or min(
                args.min_paired, args.case_min_runs) < 1:
            raise EvalError("Gate tolerances must be finite and nonnegative; gate counts must be positive.")
        with tempfile.TemporaryDirectory(prefix="tinker_gate_") as scratch:
            tree = Path(scratch) / "current"
            snapshot(root, tree)
            means, errored = case_means(result, tree)
            if errored:
                raise EvalError("Invalid run(s): " + "; ".join(errored))
            if not means:
                raise EvalError("The result holds no case runs.")
            if (not isinstance(measured, dict) or not result.get("tree") or "suiteExitStatus" not in result
                    or "sourceCommit" not in result):
                print("UNVERIFIED: this legacy result has no run-time fixture inventory, tree or suite process status. "
                      "Run the current harness before gating or accepting.")
                return 1
            if measured != case_inventory(tree) or result["tree"] != tree_fingerprint(tree):
                print("UNVERIFIED: this result measured another checkout snapshot. Re-run before gating or accepting.")
                return 1
            extra = sorted(means.keys() - measured.keys())
            if extra:
                raise EvalError("Cases absent from the measured snapshot: " + ", ".join(extra))
            missing = sorted(measured.keys() - means.keys())
            if missing:
                print(f"UNVERIFIED: incomplete suite ({len(means)}/{len(measured)} cases); missing {', '.join(missing)}. "
                      "A focused run cannot pass or replace a full baseline.")
                return 1
            if accepted:
                accepted = verified_baseline(accepted, root, Path(scratch) / "baseline")
        summary = summarize_means(means)
        model, adaptive = identity(suite.get("modelOverride"), suite.get("effort")), bool(result.get("adaptive"))
        judge = judge_of(result)
        new_model = bool(accepted) and str(accepted.get("model")) != str(model)
        new_judge = bool(accepted) and not new_model and judge_of(accepted) != judge
        new_mode = bool(accepted) and bool(accepted.get("adaptive")) != adaptive
        native = host != "claude"
        version = result.get("hostVersion")
        base_version = (accepted or {}).get("hostVersion")
        if native and not known_host_version(version):
            print("UNVERIFIED: native host version unavailable. Re-run with a CLI whose --version succeeds.")
            return 1
        new_setup = bool(accepted) and native and (accepted.get("userSetup") or {}) != setup
        new_version = bool(accepted) and native and base_version != version
        fresh = new_model or new_judge or new_mode or new_setup or new_version
        passed = not fresh and bool(summary)
        compare, pooled = (pooled_baseline(accepted, result.get("baselineTopUp")) if accepted and not fresh
                           else (accepted, []))
        paired, notes, collapsed, comparable = (
            paired_sets(means, compare, measured, args.min_paired, args.case_drop, args.case_min_runs)
            if accepted and not fresh else ({}, [], {}, {}))
        pending = (native_short_drops(means, compare, comparable, args.case_drop, args.case_min_runs)
                   if native and accepted and not fresh else {})
    except (OSError, ValueError, OverflowError, RecursionError, EvalError) as error:
        print(f"INVALID: {error}")
        return 2

    print("| Set | Runs | Score | Accepted | Cost/run (USD) | Accepted | Verdict |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    base_sets = (compare or {}).get("sets") or {}
    for name in sorted(set(summary) | set(base_sets)):
        now, base = summary.get(name), base_sets.get(name)
        if new_model:
            verdict = "new model"
        elif new_judge:
            verdict = "new judge"
        elif new_mode:
            verdict = "new mode"
        elif new_setup:
            verdict = "new user setup"
        elif new_version:
            verdict = "new host version"
        elif not now:
            verdict = "UNVERIFIED: set absent from current suite"
        elif not base:
            verdict = "no baseline"
        elif name in collapsed:
            verdict = "FAIL: case"
        elif name in paired:
            cohort = sorted(comparable[name])
            now = summarize_means({c: means[c] for c in cohort})[name]
            base = summarize_means({c: compare["cases"][c] for c in cohort})[name]
            pair = paired[name]
            if pair["scoreUpper"] < 0 and pair["scoreDelta"] < -args.score_tolerance / 2:
                verdict = "FAIL: score"
            elif host == "claude" and pair["costLower"] > 0 and pair["costDelta"] > args.cost_tolerance * pair["baseCost"]:
                verdict = "FAIL: cost"
            else:
                verdict = "pass"
        else:
            cohort = {c for c, m in (compare.get("cases") or {}).items() if m["set"] == name}
            if not cohort or comparable[name] != cohort:
                verdict = "UNVERIFIED: insufficient comparable fixtures"
            else:
                now = summarize_means({c: means[c] for c in sorted(cohort)})[name]
                base = summarize_means({c: compare["cases"][c] for c in sorted(cohort)})[name]
                if len(cohort) < sum(m["set"] == name for m in means.values()):
                    notes.append(f"Small-set {name} verdict: only the {len(cohort)} unchanged baseline cases.")
                if now["score"] < base["score"] - args.score_tolerance:
                    verdict = "FAIL: score"
                elif host == "claude" and now["costPerRunUsd"] > base["costPerRunUsd"] * (1 + args.cost_tolerance):
                    verdict = "FAIL: cost"
                else:
                    verdict = "pass"
        if verdict == "pass" and name in pending:
            verdict = "UNVERIFIED: under-sampled drop"
        passed = passed and verdict == "pass"
        print(f"| {name} | {now['runs'] if now else '-'} | {now['score'] if now else '-'} | "
              f"{base['score'] if base else '-'} | {now['costPerRunUsd'] if now else '-'} "
              f"| {base['costPerRunUsd'] if base else '-'} | {verdict} |")
    if new_model:
        print(f"Model changed ({accepted.get('model')} -> {model}): this result cannot pass the gate; "
              "--accept makes it the new baseline.")
    if new_judge:
        print(f"Judge changed ({judge_of(accepted)} -> {judge}): this result cannot pass the gate; "
              "--accept makes it the new baseline.")
    if new_mode:
        print(f"Adaptive mode changed ({'on' if accepted.get('adaptive') else 'off'} -> {'on' if adaptive else 'off'}): "
              "this result cannot pass the gate; --accept makes it the new baseline.")
    if new_setup:
        changed = sorted(k for k in set(setup) | set(accepted.get("userSetup") or {})
                         if setup.get(k) != (accepted.get("userSetup") or {}).get(k))
        print(f"The user's own {host} setup changed since the baseline ({', '.join(changed)}): this result cannot "
              "pass the gate; --accept makes it the new baseline.")
    if new_version:
        why = (f"host version changed ({base_version} -> {version})" if known_host_version(base_version)
               else "host version unavailable in the baseline")
        print(f"Native {why}: this result cannot pass the gate; --accept makes it the new baseline.")
    if not accepted:
        print(f"No baseline at {accepted_path}: review the result, then --accept records the first one.")
    if setup:
        print(f"Not isolated: this {host} run also loaded {len(setup)} plugins, skills or instruction files of the "
              "user's own setup (userSetup in the result); it measures the snapshot with them, not alone.")
    if host != "claude":
        print(f"{host} reports no cost for agent runs; cost is not gated. "
              f"Reported judge cost: {result.get('judgeCostUsd', 0):.4f} USD, separate from agent usage.")
    for name, pair in paired.items():
        message = (f"Paired {name} ({pair['n']} cases): score change {pair['scoreDelta']:+.3f} (95% upper bound "
                   f"{pair['scoreUpper']:+.3f})")
        if host == "claude":
            message += (f", cost change {pair['costDelta']:+.4f} USD/run (95% lower bound "
                        f"{pair['costLower']:+.4f})")
        print(message + ".")
    for name, lines in collapsed.items():
        print(f"Collapsed {name} cases (still {args.case_drop} or more below the baseline over {args.case_min_runs} "
              f"or more runs): {', '.join(lines)}.")
    for note in notes:
        print(note)
    if pooled:
        print(f"Baseline runs measured again at {str(result['baselineTopUp'].get('commit'))[:7]} and pooled: "
              + "; ".join(pooled) + ".")
    uneven = [] if fresh else uneven_cases(means, compare)
    if uneven:
        print("Uneven runs: " + "; ".join(uneven) + ". A mean over fewer runs is the weaker estimate; measure that "
              "side to the same count before trusting a verdict these cases decide.")
    if pending:
        for name, lines in pending.items():
            print(f"UNVERIFIED: under-sampled drop in {name}: {', '.join(lines)}.")
        print(f"Re-run the complete native suite with --host {host} --runs {args.case_min_runs} "
              "at the same model, effort and judge before trusting the gate or accepting a baseline.")
        return 1
    if args.accept:
        cases = {name: {"set": m["set"], "score": round(m["score"], 3), "costPerRunUsd": round(m["costPerRunUsd"], 4),
                        "runs": m["runs"], "case": measured[name]["case"]} for name, m in means.items()}
        record = {"acceptedAt": result.get("startedAt"), "result": result_path.name,
                  "commit": source_commit, "tree": result["tree"], "model": model, "judgeModel": judge,
                  "adaptive": adaptive, "sets": summary, "cases": dict(sorted(cases.items()))}
        if host != "claude":
            record = {"host": host, "hostVersion": result.get("hostVersion"), "userSetup": setup, **record}
        accepted_path.parent.mkdir(parents=True, exist_ok=True)
        accepted_path.write_text(json.dumps(record, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n")
        print(f"Accepted as the new baseline: {accepted_path}")
        return 0
    return 0 if passed else 1


def validate_baseline(accepted):
    if not isinstance(accepted, dict):
        raise EvalError("The accepted baseline must be a JSON object.")
    if not isinstance(accepted.get("userSetup", {}), dict):
        raise EvalError("The accepted baseline has invalid user setup metadata.")
    for field in ("sets", "cases"):
        records = accepted.get(field, {})
        if not isinstance(records, dict):
            raise EvalError(f"The accepted baseline has invalid {field}.")
        for name, record in records.items():
            if (not isinstance(record, dict) or not valid_number(record.get("score"), high=1)
                    or not valid_number(record.get("costPerRunUsd")) or type(record.get("runs")) is not int
                    or record["runs"] < 1 or (field == "sets" and name not in SETS)
                    or (field == "cases" and (record.get("set") not in SETS
                                             or not re.fullmatch(r"[a-zA-Z0-9_-]+", name)
                                             or ("case" in record and not isinstance(record["case"], str))))):
                raise EvalError(f"Invalid {field} record in accepted baseline: {name}.")


# ---------------------------------------------------------------- command line

def positive_int(value):
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return count


def positive_float(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def parser():
    top = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = top.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="snapshot this checkout and run the live cases through claude plugin eval")
    r.add_argument("--case", help="case folder name glob")
    r.add_argument("--tag", nargs="+", action="extend", help="only cases with one of these tags")
    r.add_argument("--runs", type=positive_int, help="runs per case (default: the case's runs:, else 1)")
    r.add_argument("--host", choices=("claude", "codex", "agy"), default="claude",
                   help="the agent host (default claude: claude plugin eval)")
    r.add_argument("--model", help=f"default {CLAUDE_MODEL} on claude, the provider default on codex (no -m), "
                                   "gemini-4-hydrogen-xhigh on agy")
    r.add_argument("--effort", help="reasoning effort (default: the model's own on claude and codex, xhigh on agy); "
                                    f"on claude one of {', '.join(EFFORTS)}, recorded with the model")
    r.add_argument("--timeout", type=positive_int, default=900, help="seconds per run, codex or agy only (default 900)")
    r.add_argument("--judge-model", default=JUDGE_MODEL, help=f"grader model, an exact id (default {JUDGE_MODEL})")
    r.add_argument("-j", "--jobs", type=int, choices=range(1, 9), default=4, help="agent runs at once (1-8; claude only)")
    r.add_argument("--ablation", choices=("none", "with-without"), default="none")
    r.add_argument("--adaptive", action="store_true",
                   help=f"run each case that falls short here or in the baseline {RERUNS} more times and merge those "
                        "runs into the result")
    r.add_argument("--accepted", help=f"baseline whose short cases --adaptive re-runs (default {LIVE.as_posix()}/"
                                      "accepted.json)")
    r.add_argument("--collapse-drop", type=float, default=COLLAPSE_DROP,
                   help=f"a case this far below the baseline runs again until it has {CASE_MIN_RUNS} runs (default "
                        f"{COLLAPSE_DROP}; 0 turns it off)")
    r.add_argument("--force", action="store_true", help="skip the five-hour usage check")
    r.add_argument("--keep-temp", action="store_true",
                   help="keep each run's scaffold and trace (tracePath in the result) for debugging")
    r.add_argument("--percent-per-run", type=positive_float,
                   help="finite positive estimated share of the five-hour window per run (default "
                        f"{PERCENT_PER_RUN['haiku']} on a Haiku model, else {PERCENT_PER_RUN['other']})")
    g = sub.add_parser("gate", help="compare a result with the accepted baseline")
    g.add_argument("--result", required=True)
    g.add_argument("--accept", action="store_true", help="record this result as the new baseline")
    g.add_argument("--accepted", help=f"baseline file (default {LIVE.as_posix()}/accepted.json, "
                                      "accepted-<host>.json for a codex or agy result)")
    g.add_argument("--score-tolerance", type=float, default=0.02)
    g.add_argument("--cost-tolerance", type=float, default=COST_TOLERANCE)
    g.add_argument("--min-paired", type=int, default=MIN_PAIRED,
                   help=f"shared cases a set needs for the paired per-case verdict (default {MIN_PAIRED})")
    g.add_argument("--case-drop", type=float, default=CASE_DROP,
                   help="a shared case this far below its baseline over --case-min-runs runs fails its set (default "
                        f"{CASE_DROP})")
    g.add_argument("--case-min-runs", type=int, default=CASE_MIN_RUNS,
                   help=f"runs a case needs before --case-drop fails its set (default {CASE_MIN_RUNS})")
    return top


def main(argv=None, root=ROOT, temp=None):
    args = parser().parse_args(argv)
    if args.command == "run" and not args.model and args.host != "codex":
        args.model = CLAUDE_MODEL if args.host == "claude" else "gemini-4-hydrogen-xhigh"
    if args.command == "run" and args.percent_per_run is None:
        args.percent_per_run = PERCENT_PER_RUN["haiku" if "haiku" in str(args.model).lower() else "other"]
    if args.command == "run" and args.host == "agy" and not args.effort:
        args.effort = "xhigh"
    try:
        return run(args, root, temp) if args.command == "run" else gate(args, root)
    except EvalError as error:
        print(error, file=sys.stderr)
        return 2 if args.command == "gate" else 1


if __name__ == "__main__":
    sys.exit(main())
