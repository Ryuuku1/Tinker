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
      --adaptive or not) with the same case.yaml: a case whose mean fell --collapse-drop (0.67) or more below the
      baseline's runs again from the same snapshot until it has CASE_MIN_RUNS (6) runs, plugin arm only, recorded as
      collapse.rechecked, so the gate can fail it on its own.
gate  Compares a result with evals/live/accepted.json per set (regression, heldout), averaging per case and pooling
      any baseline runs --adaptive measured again. When a set shares at least --min-paired cases with the baseline
      (same case.yaml), the verdict compares those cases pairwise with a one-sided 95% bound, so one flaky case
      cannot fail it while a broad slide still does; otherwise it compares set means. A shared case still
      --case-drop (0.5) or more below its baseline over --case-min-runs (6) or more runs fails its set by itself
      (FAIL: case), since one case collapsing barely moves a set mean. New or changed cases are listed, not gated.
      Exit 0 pass, 1 fail, 2 invalid. --accept records the result as the new baseline, with
      each case's means and case.yaml hash, the judge and the measured tree's fingerprint.

--host codex|agy runs the same cases through `codex exec` or `agy -p` instead, one at a time, and grades them locally
(scripts/eval_hosts.py says how); its result records the host, and the gate compares it only with that host's own
baseline, evals/live/accepted-<host>.json, never with accepted.json. --adaptive and with-without stay claude-only.

Eval runs cannot sandbox shell tools on Windows, so cases get Read/Grep/Glob, Write/Edit, Skill and Agent only.
Scaffolds are bash: they need bash (Git Bash on Windows) and git on PATH.
"""
import argparse
from datetime import datetime, timezone
import fnmatch
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
LIVE = Path("evals") / "live"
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
    live = Path(root) / LIVE
    return [p.parent for p in sorted(live.glob("*/case.yaml")) if not p.parent.name.startswith("_")]


def case_set(case):
    return "heldout" if "heldout" in (case.get("tags") or []) else "regression"


def count_runs(root, case_glob=None, tags=(), runs=None, ablation="none"):
    """The agent runs a call starts: matching cases x runs per case x arms (with-without doubles it)."""
    arms = 2 if ablation == "with-without" else 1
    total = 0
    for folder in case_dirs(root):
        if case_glob and not fnmatch.fnmatchcase(folder.name, case_glob):
            continue
        case = read_case(folder / "case.yaml")
        if tags and not set(tags) & set(case.get("tags") or []):
            continue
        total += arms * (runs or case.get("runs") or 1)
    return total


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


def usage_refusal(claude, total, percent):
    """None when `total` more agent runs fit the five-hour window, else why they do not."""
    usage = five_hour_usage(claude)
    if usage is None:
        return ("Could not read the five-hour usage (no rate_limit_event from `claude -p`). "
                "Check that claude works, or pass --force to skip the check.")
    used, resets = usage
    needed = total * percent
    if used + needed > 100:
        return (f"Not starting {total} eval runs: at about {percent}% of the five-hour window each they need "
                f"~{round(needed)}%, and {round(used)}% is already used (the window resets at {resets:%H:%M}). "
                "Wait for the reset or narrow the run (--case, --tag, --runs, --ablation none); --force skips this "
                "check.")
    print(f"Five-hour window: {round(used)}% used, this run needs ~{round(needed)}% ({total} runs).")
    return None


def with_runs(case):
    return (case.get("arms") or {}).get("with") or []


def complete(runs):  # an errored run keeps a result invalid whatever follows, so only complete cases run again
    return bool(runs) and all(r.get("turns") and not r.get("error") for r in runs)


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
        subprocess.run(base + ["--ablation", "none", "--json", str(again_path), "--case", case["name"],
                               "--runs", str(RERUNS)], cwd=bundle, env=env)
        try:
            again = json.loads(again_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            print(f"Adaptive: the re-run of {case['name']} wrote no result; its first runs stand.", file=sys.stderr)
            continue
        for other in again.get("cases") or []:
            if other.get("name") == case["name"]:
                case.setdefault("arms", {}).setdefault("with", []).extend(with_runs(other))
        doc["costUsd"] = round(float(doc.get("costUsd") or 0) + float(again.get("costUsd") or 0), 4)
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
    commit, tree = baseline_commit(root, accepted["tree"], run_dir / "baseline")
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
        subprocess.run(eval_command(claude, args) + ["--ablation", "none", "--json", str(path), "--case", name,
                                                     "--runs", str(extra)], cwd=bundle, env=env)
        try:
            more = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            print(f"Adaptive: the baseline run of {name} wrote no result; it keeps its runs.", file=sys.stderr)
            continue
        runs = [r for c in more.get("cases") or [] if c.get("name") == name for r in with_runs(c) if complete([r])]
        if runs:
            topup[name] = runs
        doc["costUsd"] = round(float(doc.get("costUsd") or 0) + float(more.get("costUsd") or 0), 4)
    if topup:
        doc["baselineTopUp"] = {"commit": commit, "cases": topup}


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
        drop = float(was["score"]) - mean([float(r.get("score") or 0) for r in runs])
        if was.get("case", here) == here and drop >= args.collapse_drop:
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
        subprocess.run(base + ["--ablation", "none", "--json", str(path), "--case", name, "--runs", str(extra)],
                       cwd=bundle, env=env)
        try:
            again = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            print(f"The re-run of collapsed {name} wrote no result; its first runs stand.", file=sys.stderr)
            continue
        for other in again.get("cases") or []:
            if other.get("name") == name:
                cases[name].setdefault("arms", {}).setdefault("with", []).extend(with_runs(other))
        doc["costUsd"] = round(float(doc.get("costUsd") or 0) + float(again.get("costUsd") or 0), 4)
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
    Path(dest).mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:  # Pythons without extraction filters; git's own archive holds no links outside the tree
            tar.extractall(dest)


def baseline_commit(root, fingerprint, scratch):
    """(commit, extracted tree) for the commit whose files match the baseline's measured tree: HEAD, else one of the
    last ten commits that changed the baseline file; (None, None) when none does."""
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
    log = subprocess.run(["git", "-C", str(root), "log", "--format=%H", "-n", "10", "--",
                          (LIVE / "accepted.json").as_posix()], capture_output=True, text=True)
    candidates = [c for c in dict.fromkeys([head.stdout.strip(), *log.stdout.split()]) if c]
    for index, commit in enumerate(candidates):
        dest = Path(scratch) / f"candidate-{index}"
        try:
            extract_commit(root, commit, dest)
        except EvalError:
            continue
        if tree_fingerprint(dest) == fingerprint:
            return commit, dest
        shutil.rmtree(dest, ignore_errors=True)
    return None, None


def snapshot(root, dest):
    """Copy the checkout's tracked and untracked-but-not-ignored files into dest."""
    listed = subprocess.run(["git", "-C", str(root), "-c", "core.quotepath=off", "ls-files", "-z", "--cached",
                             "--others", "--exclude-standard"], capture_output=True)
    if listed.returncode != 0:
        raise EvalError(f"Listing the working tree of {root} failed (eval_live.py runs from a git checkout).")
    count = 0
    for rel in listed.stdout.decode("utf-8").split("\0"):
        source = Path(root) / rel
        if not rel or not source.is_file():  # deleted from the working tree, or a submodule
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


def read_accepted(args, root):
    path = accepted_file(args, root)
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    except (OSError, ValueError):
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
            "--trust-plugin", "--no-publish", "--model", args.model, "--judge-model", args.judge_model,
            "--concurrency", str(args.jobs)] + (["--keep-temp"] if args.keep_temp else [])


def run(args, root, temp=None):
    if args.host != "claude":
        import eval_hosts  # noqa: PLC0415 (only another host needs it)
        return eval_hosts.run_host(args, root, temp, sys.modules[__name__])
    if args.effort and args.effort not in EFFORTS:
        raise EvalError(f"--effort on claude is one of {', '.join(EFFORTS)}; leave it out for the model's own.")
    claude = shutil.which("claude")
    if not claude:
        raise EvalError("claude is not on PATH.")
    total = count_runs(root, args.case, args.tag or (), args.runs, args.ablation)
    if total == 0:
        raise EvalError("No case matches --case/--tag.")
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
    snapshot(root, tree)
    fingerprint = tree_fingerprint(tree)
    bundle = render_bundle(tree, run_dir / "home")
    result = run_dir / "result.json"
    base = eval_command(claude, args)
    command = base + ["--json", str(result), "--ablation", args.ablation]
    if args.case:
        command += ["--case", args.case]
    if args.tag:
        command += ["--tag", *args.tag]
    if args.runs:
        command += ["--runs", str(args.runs)]
    print(f"Run folder: {run_dir} ({total} agent runs)", flush=True)
    code = subprocess.run(command, cwd=bundle, env=env).returncode
    if not result.is_file():
        print(f"No result was written ({result}); claude exited with {code}.", file=sys.stderr)
        return code or 1
    doc = json.loads(result.read_text(encoding="utf-8-sig"))
    doc["tree"] = fingerprint  # what --accept records, so a later --adaptive run can find this tree's commit
    doc["suite"] = dict(doc["suite"] if isinstance(doc.get("suite"), dict) else {}, judgeModel=args.judge_model)
    if args.effort:
        doc["suite"]["effort"] = args.effort
    accepted = read_accepted(args, root)
    if args.adaptive:
        rerun_short(args, claude, base, bundle, env, doc, run_dir, short_in_baseline(accepted, args))
        costly = costly_cases(doc, accepted, args)
        rerun_short(args, claude, base, bundle, env, doc, run_dir, costly,
                    why="cost more than the baseline in a set too small to pair")
        baseline_topup(args, root, claude, env, doc, run_dir, accepted, costly)
    recheck_collapsed(args, claude, base, bundle, env, doc, run_dir, accepted, tree)
    result.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
    kept = Path(root) / LIVE / "results" / f"{run_id}.json"
    kept.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(result, kept)
    print(f"Result: {kept.as_posix()}")  # forward slashes: an unquoted backslash path breaks in bash
    return code


# ---------------------------------------------------------------- gate

def mean(values):
    return sum(values) / len(values)


def case_means(result, root):
    """Each case's set, mean score, mean cost per run and run count on the plugin arm, and the cases with errored or
    unstarted runs."""
    means, errored = {}, []
    for case in result.get("cases") or []:
        name = case.get("name")
        yaml = Path(root) / LIVE / str(name) / "case.yaml"
        if not yaml.is_file():
            raise EvalError(f"Case '{name}' in the result has no {LIVE.as_posix()}/{name}/case.yaml.")
        runs = with_runs(case)
        if not runs or any(r.get("error") or not r.get("turns") for r in runs):
            errored.append(name)
        if runs:
            means[name] = {"set": case_set(read_case(yaml)), "score": mean([float(r.get("score") or 0) for r in runs]),
                           "costPerRunUsd": mean([float(r.get("costUsd") or 0) for r in runs]), "runs": len(runs)}
    return means, list(dict.fromkeys(errored))


def case_hash(root, name):
    """A short hash of the case's case.yaml with line endings normalized: a changed prompt, scaffold or grader makes
    the case a new one for the paired gate."""
    data = (Path(root) / LIVE / str(name) / "case.yaml").read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()[:12]


def bound(values, sign):
    """The mean plus sign times a one-sided 95% t bound (Cornish-Fisher approximation of the quantile)."""
    n, centre = len(values), mean(values)
    if n < 2:
        return centre
    variance = sum((v - centre) ** 2 for v in values) / (n - 1)
    return centre + sign * (1.645 + 1.524 / (n - 1)) * (variance / n) ** 0.5


def paired_sets(means, compare, root, min_paired, case_drop=CASE_DROP, case_min_runs=CASE_MIN_RUNS):
    """Per set, the cases measured on both sides with the same case.yaml: their mean score change with its 95% upper
    bound and mean cost change with its 95% lower bound, when there are at least min_paired of them. Also the notes
    on cases left out (new or changed) and on cases that dropped by half a point or more, and per set the shared
    cases still case_drop or more below the baseline over case_min_runs or more runs, which fail it by themselves."""
    before = (compare or {}).get("cases") or {}
    paired, notes, collapsed = {}, [], {}
    for name in SETS:
        mine = sorted(case for case, m in means.items() if m["set"] == name)
        both = [case for case in mine if case in before and before[case].get("set") == name
                and before[case].get("case", case_hash(root, case)) == case_hash(root, case)]
        skipped = [case for case in mine if case not in both]
        if skipped and before:
            notes.append(f"{name}: new or changed cases, not gated: {', '.join(skipped)}")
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
    return paired, notes, collapsed


def summarize(result, root):
    """Per-set score and cost per run of the plugin arm, averaged per case so a case that --adaptive re-ran weighs
    what a case run once does, the set's run count, and the cases with errored runs."""
    means, errored = case_means(result, root)
    if not means and not errored:
        raise EvalError("The result holds no case runs.")
    summary = {}
    for name in SETS:
        items = [m for m in means.values() if m["set"] == name]
        if items:
            summary[name] = {"score": round(mean([m["score"] for m in items]), 3),
                             "costPerRunUsd": round(mean([m["costPerRunUsd"] for m in items]), 4),
                             "runs": sum(m["runs"] for m in items)}
    return summary, errored


def pooled_baseline(accepted, topup):
    """The baseline with the runs --adaptive measured again at its own commit: each such case's means pool its
    accepted runs with the new ones, and its set's means move by that case's change over the set's case count. Also
    the lines that say what was pooled."""
    sets = {name: dict(means) for name, means in (accepted.get("sets") or {}).items()}
    cases = {name: dict(means) for name, means in (accepted.get("cases") or {}).items()}
    lines = []
    for name, runs in sorted(((topup or {}).get("cases") or {}).items()):
        before = cases.get(name)
        if not before or not runs:
            continue
        count = before["runs"] + len(runs)
        score = (before["score"] * before["runs"] + sum(float(r.get("score") or 0) for r in runs)) / count
        cost = (before["costPerRunUsd"] * before["runs"] + sum(float(r.get("costUsd") or 0) for r in runs)) / count
        peers = sum(1 for other in cases.values() if other.get("set") == before["set"])
        if before["set"] in sets and peers:
            totals = sets[before["set"]]
            totals["score"] = round(totals["score"] + (score - before["score"]) / peers, 3)
            totals["costPerRunUsd"] = round(totals["costPerRunUsd"] + (cost - before["costPerRunUsd"]) / peers, 4)
            totals["runs"] += len(runs)
        cases[name] = {**before, "score": round(score, 3), "costPerRunUsd": round(cost, 4), "runs": count}
        lines.append(f"{name} {before['score']} over {before['runs']} -> {round(score, 3)} over {count}")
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


def gate(args, root):
    result_path = Path(args.result)
    if not result_path.is_file():  # Path("") is the current folder: an empty --result reads as a permission error
        print(f"INVALID: --result {args.result!r} is not a result file; pass the path `run` printed after Result:.")
        return 2
    try:
        result = json.loads(result_path.read_text(encoding="utf-8-sig"))
        summary, errored = summarize(result, root)
        means, _ = case_means(result, root)
    except (OSError, ValueError, EvalError) as error:
        print(f"INVALID: {error}")
        return 2
    host = host_of(result)
    accepted_path = accepted_file(args, root, host)
    if host != "claude" and accepted_path.resolve() == (Path(root) / LIVE / "accepted.json").resolve():
        print(f"INVALID: a {host} result is never compared with or accepted into the claude baseline "
              f"{accepted_path}; drop --accepted to use accepted-{host}.json.")
        return 2
    accepted = json.loads(accepted_path.read_text(encoding="utf-8-sig")) if accepted_path.is_file() else None
    if accepted and host_of(accepted) != host:
        print(f"INVALID: the result was measured on {host} and the baseline {accepted_path} on "
              f"{host_of(accepted)}; hosts are never compared, so neither a verdict nor --accept applies.")
        return 2
    suite = result.get("suite") or {}
    model, adaptive = identity(suite.get("modelOverride"), suite.get("effort")), bool(result.get("adaptive"))
    judge = judge_of(result)
    new_model = bool(accepted) and str(accepted.get("model")) != str(model)
    new_judge = bool(accepted) and not new_model and judge_of(accepted) != judge  # another grader scores differently
    new_mode = bool(accepted) and bool(accepted.get("adaptive")) != adaptive  # re-runs lift a flaky case's score
    setup = result.get("userSetup") or {}  # what a codex or agy run loaded beside the snapshot (eval_hosts.USER_SETUP)
    new_setup = bool(accepted) and host != "claude" and (accepted.get("userSetup") or {}) != setup
    fresh = new_model or new_judge or new_mode or new_setup
    passed = not errored and not fresh and bool(summary)
    compare, pooled = (pooled_baseline(accepted, result.get("baselineTopUp")) if accepted and not fresh
                       else (accepted, []))
    paired, notes, collapsed = (paired_sets(means, compare, root, args.min_paired, args.case_drop, args.case_min_runs)
                                if accepted and not fresh else ({}, [], {}))
    print("| Set | Runs | Score | Accepted | Cost/run (USD) | Accepted | Verdict |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    for name, now in summary.items():
        base = ((compare or {}).get("sets") or {}).get(name)
        if errored:
            verdict = "INVALID"
        elif new_model:
            verdict = "new model"
        elif new_judge:
            verdict = "new judge"
        elif new_mode:
            verdict = "new mode"
        elif not base:
            verdict = "no baseline"
        elif name in collapsed:
            verdict = "FAIL: case"
        elif name in paired:
            pair = paired[name]
            if pair["scoreUpper"] < 0 and pair["scoreDelta"] < -args.score_tolerance / 2:
                verdict = "FAIL: score"
            elif pair["costLower"] > 0 and pair["costDelta"] > args.cost_tolerance * pair["baseCost"]:
                verdict = "FAIL: cost"
            else:
                verdict = "pass"
        elif now["score"] < base["score"] - args.score_tolerance:
            verdict = "FAIL: score"
        elif now["costPerRunUsd"] > base["costPerRunUsd"] * (1 + args.cost_tolerance):
            verdict = "FAIL: cost"
        else:
            verdict = "pass"
        passed = passed and verdict == "pass"
        print(f"| {name} | {now['runs']} | {now['score']} | {base['score'] if base else '-'} | {now['costPerRunUsd']} "
              f"| {base['costPerRunUsd'] if base else '-'} | {verdict} |")
    if errored:
        print(f"INVALID: run(s) errored or never started ({', '.join(map(str, errored))}); re-run before gating.")
        if args.accept:
            print("Refusing to accept a result with errored runs.")
        return 2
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
    if not accepted:
        print(f"No baseline at {accepted_path}: review the result, then --accept records the first one.")
    if setup:
        print(f"Not isolated: this {host} run also loaded {len(setup)} plugins, skills or instruction files of the "
              "user's own setup (userSetup in the result); it measures the snapshot with them, not alone.")
    if host != "claude":
        print(f"{host} reports no cost: every cost is 0, so the cost verdict cannot fail; compare the tokens in the "
              "result instead.")
    for name, pair in paired.items():
        print(f"Paired {name} ({pair['n']} cases): score change {pair['scoreDelta']:+.3f} (95% upper bound "
              f"{pair['scoreUpper']:+.3f}), cost change {pair['costDelta']:+.4f} USD/run (95% lower bound "
              f"{pair['costLower']:+.4f}).")
    for name, lines in collapsed.items():
        print(f"Collapsed {name} cases (still {args.case_drop} or more below the baseline over {args.case_min_runs} "
              f"or more runs): {', '.join(lines)}")
    for note in notes:
        print(note)
    if pooled:
        print(f"Baseline runs measured again at {str(result['baselineTopUp'].get('commit'))[:7]} and pooled: "
              + "; ".join(pooled) + ".")
    uneven = [] if fresh else uneven_cases(means, compare)
    if uneven:
        print("Uneven runs: " + "; ".join(uneven) + ". A mean over fewer runs is the weaker estimate; measure that "
              "side to the same count before trusting a verdict these cases decide.")
    if args.accept:
        kept = not fresh
        sets = dict((accepted or {}).get("sets") or {}) if kept else {}
        sets.update(summary)
        cases = dict((accepted or {}).get("cases") or {}) if kept else {}
        cases.update({name: {"set": m["set"], "score": round(m["score"], 3),
                             "costPerRunUsd": round(m["costPerRunUsd"], 4), "runs": m["runs"],
                             "case": case_hash(root, name)}
                      for name, m in means.items()})
        commit = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
        record = {"acceptedAt": result.get("startedAt"), "result": result_path.name,
                  "commit": commit.stdout.strip() if commit.returncode == 0 else "", "tree": result.get("tree"),
                  "model": model, "judgeModel": judge, "adaptive": adaptive, "sets": sets,
                  "cases": dict(sorted(cases.items()))}
        if host != "claude":
            record = {"host": host, "hostVersion": result.get("hostVersion"), "userSetup": setup, **record}
        accepted_path.parent.mkdir(parents=True, exist_ok=True)
        accepted_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"Accepted as the new baseline: {accepted_path}")
        return 0
    return 0 if passed else 1


# ---------------------------------------------------------------- command line

def parser():
    top = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = top.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="snapshot this checkout and run the live cases through claude plugin eval")
    r.add_argument("--case", help="case folder name glob")
    r.add_argument("--tag", nargs="+", action="extend", help="only cases with one of these tags")
    r.add_argument("--runs", type=int, help="runs per case (default: the case's runs:, else 1)")
    r.add_argument("--host", choices=("claude", "codex", "agy"), default="claude",
                   help="the agent host (default claude: claude plugin eval)")
    r.add_argument("--model", help=f"default {CLAUDE_MODEL} on claude, the provider default on codex (no -m), "
                                   "gemini-4-hydrogen-xhigh on agy")
    r.add_argument("--effort", help="reasoning effort (default: the model's own on claude and codex, xhigh on agy); "
                                    f"on claude one of {', '.join(EFFORTS)}, recorded with the model")
    r.add_argument("--timeout", type=int, default=900, help="seconds per run, codex or agy only (default 900)")
    r.add_argument("--judge-model", default=JUDGE_MODEL, help=f"grader model, an exact id (default {JUDGE_MODEL})")
    r.add_argument("-j", "--jobs", type=int, default=4, help="agent runs at once (1-8; claude only)")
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
    r.add_argument("--percent-per-run", type=float,
                   help="share of the five-hour window one agent run is assumed to use (default "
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
