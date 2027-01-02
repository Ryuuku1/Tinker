"""Optional, offline Graphify / targeted source-navigation study (synthetic code only)."""
import argparse
import json
import os
from pathlib import Path
import platform
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import graphify_project as graph  # noqa: E402

AREAS = ("sales", "pricing", "tax")
DISTRACTORS_PER_AREA = 19
CONTEXT_BYTE_CAP = 4096
SEED = "checkout_total"
SYMBOLS = (SEED, "price_after_discount", "add_tax")
NARROW = ("def checkout_total sales/checkout.py:3",)
BROAD = (*NARROW, "def price_after_discount pricing/quote.py:3", "def add_tax tax/rules.py:1",
         "call checkout_total -> price_after_discount sales/checkout.py:4",
         "call price_after_discount -> add_tax pricing/quote.py:4")
EXPECTED = {"narrow": NARROW, "cross_module": BROAD}
# Complete inventory of definition and extracted-call facts in this fixture.
# Imports and dynamic behavior are outside the parsers' supported grammar.
FIXTURE_FACTS = frozenset(BROAD) | frozenset(
    f"def {area}_step_{i:02} {area}/service_{i:02}.py:1"
    for area in AREAS for i in range(DISTRACTORS_PER_AREA)
)
ARMS = {"narrow": ("graph_seed", "rg_seed"),
        "cross_module": ("graph_seed", "rg_seed", "rg_oracle")}
IDENT = r"[A-Za-z_]\w*"


def schedule(repeats, seed):
    """Fixed-seed shuffle of all scope/arm pairs within each repeat."""
    rng = random.Random(seed)
    jobs = []
    for repeat in range(1, repeats + 1):
        block = [(scope, arm, repeat) for scope, arms in ARMS.items() for arm in arms]
        rng.shuffle(block)
        jobs.extend(block)
    return jobs


def location(path, line):
    path = path.replace("\\", "/")
    return f"{path.removeprefix('./')}:{line}"


def graph_facts(output):
    """Read exact symbol locations and extracted call edges, not keyword occurrence."""
    found = set()
    for line in output.splitlines():
        node = re.fullmatch(rf"NODE ({IDENT})\(\) \[src=(\S+) loc=L(\d+)(?: [^\]]+)?\]", line)
        if node:
            symbol, path, number = node.groups()
            found.add(f"def {symbol} {location(path, number)}")
        edge = re.fullmatch(rf"EDGE ({IDENT})\(\) --calls \[EXTRACTED(?: [^\]]+)?\]--> "
                            rf"({IDENT})\(\) at=(\S+):L(\d+)", line)
        if edge:
            caller, callee, path, number = edge.groups()
            found.add(f"call {caller} -> {callee} {location(path, number)}")
    return found


def source_facts(output):
    """Read one rg definition search with one line of following fixture context."""
    found, callees, current = set(), [], None
    for line in output.splitlines():
        start = re.fullmatch(rf"(.*\.py):(\d+):def ({IDENT})\(.*", line)
        if start:
            path, number, symbol = start.groups()
            current = (path, int(number), symbol)
            found.add(f"def {symbol} {location(path, number)}")
            continue
        call = re.fullmatch(rf"(.*\.py)-(\d+)-\s+return ({IDENT})\(.*", line)
        if call and current:
            path, number, callee = call.groups()
            if path == current[0] and int(number) == current[1] + 1:
                found.add(f"call {current[2]} -> {callee} {location(path, number)}")
                callees.append(callee)
        current = None
    return found, callees


def search_rg(work, exe, scope, oracle=False):
    """Follow discovered return calls two hops; oracle variant knows all three names."""
    terms = list(SYMBOLS) if oracle else [SEED]
    broad = scope == "cross_module"
    seen, chunks, facts = set(), [], set()
    # Hard cap matched to the two-hop fixture, not a general language resolver.
    while terms and len(seen) < (3 if broad else 1):
        term = terms.pop(0)
        if term in seen:
            continue
        seen.add(term)
        args = [exe, "--no-config", "--color", "never", "--no-heading", "--line-number",
                "--with-filename", "--glob", "*.py"]
        if broad:
            args += ["--after-context", "1"]
        args += ["--", rf"^def {re.escape(term)}\(", "."]
        proc = subprocess.run(args, cwd=work, capture_output=True, timeout=30)
        if proc.returncode not in (0, 1):
            raise RuntimeError(f"rg failed (exit {proc.returncode}): {proc.stderr.decode('utf-8', 'replace')}")
        output = proc.stdout.decode("utf-8", "replace")
        chunks.append(output)
        found, callees = source_facts(output)
        facts.update(found)
        if broad and not oracle:
            terms.extend(callees)
    return "".join(chunks), facts, sorted(seen)


def evaluate(scope, facts):
    needed = set(EXPECTED[scope])
    extras = facts - needed
    return {"found": sorted(needed & facts), "missing": sorted(needed - facts),
            "other_facts": sorted(extras), "complete": needed <= facts,
            "correct_extra_facts": sorted(extras & FIXTURE_FACTS),
            "false_fixture_facts": sorted(extras - FIXTURE_FACTS)}


def bounded_context(scope, arm, output, budget_bytes=CONTEXT_BYTE_CAP):
    """Grade the longest prefix of whole lines under a common UTF-8 byte cap."""
    if budget_bytes < 0:
        raise ValueError("context byte cap must be nonnegative")
    lines, retained_bytes = [], 0
    for line in output.splitlines(keepends=True):
        size = len(line.encode("utf-8"))
        if retained_bytes + size > budget_bytes:
            break
        lines.append(line)
        retained_bytes += size
    prefix = "".join(lines)
    facts = graph_facts(prefix) if arm == "graph_seed" else source_facts(prefix)[0]
    return {"retained_bytes": retained_bytes, "truncated": prefix != output,
            **evaluate(scope, facts)}


def summarize(rows):
    groups = {}
    for row in rows:
        groups.setdefault((row["scope"], row["arm"]), []).append(row)
    return [{"scope": scope, "arm": arm, "runs": len(runs),
             "complete_runs": sum(r["complete"] for r in runs),
             "median_ms": round(statistics.median(r["ms"] for r in runs), 3),
             "median_bytes": statistics.median(r["bytes"] for r in runs)}
            for (scope, arm), runs in sorted(groups.items())]


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True, timeout=30).strip()


def fixture(root):
    package, base, linked = (root / name for name in ("tinker", "product", "task-worktree"))
    package.mkdir()
    base.mkdir()
    for area in AREAS:
        directory = base / area
        directory.mkdir()
        (directory / "__init__.py").write_bytes(b"")
        for i in range(DISTRACTORS_PER_AREA):
            (directory / f"service_{i:02}.py").write_bytes(
                f"def {area}_step_{i:02}(value):\n    return value + {i}\n".encode())
    (base / "sales" / "checkout.py").write_bytes(
        b"from pricing.quote import price_after_discount\n\ndef checkout_total(value):\n    return price_after_discount(value)\n")
    (base / "pricing" / "quote.py").write_bytes(
        b"from tax.rules import add_tax\n\ndef price_after_discount(value):\n    return add_tax(value * 0.9)\n")
    (base / "tax" / "rules.py").write_bytes(b"def add_tax(value):\n    return value * 1.23\n")
    git(base, "init", "-q", "-b", "main")
    git(base, "add", ".")
    git(base, "-c", "user.name=Study", "-c", "user.email=study@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-qm", "Synthetic graph navigation fixture")
    git(base, "worktree", "add", "-qb", "study", str(linked), "HEAD")
    return package, base, linked


def isolated_environment(root, binaries):
    """Only trusted executables and a disposable home; no inherited key/project configuration."""
    home, scratch = root / "home", root / "scratch"
    home.mkdir()
    scratch.mkdir()
    config = root / "empty-git-config"
    config.touch()
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")
           if key in os.environ}
    paths = [str(Path(p).parent) for p in (*binaries, sys.executable)]
    paths.extend(os.defpath.split(os.pathsep))
    env.update(PATH=os.pathsep.join(dict.fromkeys(paths)), HOME=str(home), USERPROFILE=str(home),
               APPDATA=str(home), LOCALAPPDATA=str(home), XDG_CONFIG_HOME=str(home), XDG_CACHE_HOME=str(home),
               TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch), PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(config),
               GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1",
               GIT_AUTHOR_DATE="2000-01-01T00:00:00+00:00", GIT_COMMITTER_DATE="2000-01-01T00:00:00+00:00",
               GRAPHIFY_BACKEND="none", GRAPHIFY_QUERY_LOG_DISABLE="1")
    return env


def experiment(root, graphify_bin, rg_bin, repeats, seed):
    release = graph.graphify_version(graphify_bin)
    if not release:
        raise RuntimeError("Graphify did not report a release via --version")
    package, base, linked = fixture(root)
    revision = git(base, "rev-parse", "HEAD")
    start = time.perf_counter()
    recommendation = graph.recommend_graph(base, package, worktree_path=linked, baseline_branch="main",
                                           clean_checkouts=True, task_size="broad")
    recommend_ms = (time.perf_counter() - start) * 1000
    if not recommendation["recommend"] or (package / ".tinker").exists():
        raise RuntimeError(f"Expected a suggestion only, got {recommendation}")
    start = time.perf_counter()
    graph.build_graph(base, package, graphify_bin, worktree_path=linked, baseline_branch="main")
    cold_ms = (time.perf_counter() - start) * 1000
    if not graph.graph_status(base, package, worktree_path=linked, graphify_bin=graphify_bin)["verified"]:
        raise RuntimeError("Graph did not verify at the fixture revision")
    rows = []
    for scope, arm, repeat in schedule(repeats, seed):
        start = time.perf_counter()
        if arm == "graph_seed":
            output = graph.query_graph(base, SEED, package_root=package, worktree_path=linked,
                                       graphify_bin=graphify_bin, budget=1200)
            facts, terms = graph_facts(output), [SEED]
        else:
            output, facts, terms = search_rg(linked, rg_bin, scope, oracle=(arm == "rg_oracle"))
        rows.append({"scope": scope, "arm": arm, "repeat": repeat, "ms": round((time.perf_counter() - start) * 1000, 3),
                     "bytes": len(output.encode("utf-8")), "search_terms": terms, **evaluate(scope, facts),
                     "bounded_context": bounded_context(scope, arm, output)})
    if any(git(path, "status", "--porcelain") or git(path, "rev-parse", "HEAD") != revision
           for path in (base, linked)):
        raise RuntimeError("Experiment changed the source fixture")
    return {"schema": 1, "fixture_revision": revision, "graphify": release,
            "rg": subprocess.check_output([rg_bin, "--version"], text=True, timeout=30).splitlines()[0],
            "git": git(base, "--version"), "platform": platform.system(), "python": platform.python_version(),
            "seed": seed, "repeats": repeats, "graph_query_budget": 1200, "context_byte_cap": CONTEXT_BYTE_CAP,
            "recommendation": recommendation,
            "recommend_ms": round(recommend_ms, 3), "cold_graph_build_ms": round(cold_ms, 3),
            "expected": EXPECTED, "rows": rows, "summary": summarize(rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--graphify-bin", default="graphify", help="already installed Graphify CLI (no automatic install)")
    parser.add_argument("--rg-bin", default="rg", help="already installed ripgrep CLI")
    parser.add_argument("--repeats", type=int, default=3, choices=range(1, 21), metavar="1..20")
    parser.add_argument("--seed", type=int, default=1729, help="reproducible order of the timed trials")
    args = parser.parse_args()
    binaries = []
    for name in ("git", args.graphify_bin, args.rg_bin):
        path = shutil.which(name)
        if not path:
            parser.error(f"Required executable {name!r} is missing; install it first or supply its CLI path.")
        binaries.append(str(Path(path).absolute()))
    # Standalone program, not a library entry point. Clear the child process environment
    # before any Git/Graphify/rg call, and route all temporary work into the disposable root.
    with tempfile.TemporaryDirectory(prefix="tinker-graph-study-") as tmp:
        root = Path(tmp).resolve()
        env = isolated_environment(root, binaries)
        os.environ.clear()
        os.environ.update(env)
        tempfile.tempdir = str(root / "scratch")
        try:
            print(json.dumps(experiment(root, *binaries[1:], args.repeats, args.seed), indent=2))
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
            print(f"Study failed: {error}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
