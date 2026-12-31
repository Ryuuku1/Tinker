"""Recommend, build or inspect clean Git baseline and linked-worktree graphs."""

import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from threading import Thread


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
PROBE_MAX_BYTES = 512 * 1024
PROBE_TIMEOUT = 4
LARGE_SOURCE_COUNT = 200
DISTRIBUTED_SOURCE_COUNT = 60
MODULE_FILE_COUNT = 5
DISTRIBUTED_MODULE_COUNT = 3
MAX_GRAPH_METADATA_BYTES = 16 * 1024
REPOSITORY_ENV = frozenset("""
    GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_CONFIG GIT_CONFIG_COUNT
    GIT_CONFIG_PARAMETERS GIT_DIR GIT_GRAFT_FILE GIT_IMPLICIT_WORK_TREE GIT_INDEX_FILE
    GIT_INTERNAL_SUPER_PREFIX GIT_NAMESPACE GIT_OBJECT_DIRECTORY GIT_PREFIX
    GIT_QUARANTINE_PATH GIT_REPLACE_REF_BASE GIT_SHALLOW_FILE GIT_WORK_TREE
""".split())
SOURCE_EXTENSIONS = frozenset("""
    .c .cc .cpp .cs .cxx .dart .ex .exs .go .h .hpp .java .js .jsx .kt .kts .lua
    .m .mm .php .py .rb .rs .scala .sh .sql .svelte .swift .ts .tsx .vue .zig
""".split())
SOURCE_WRAPPERS = frozenset("app apps lib libs modules packages services src".split())
IGNORED_SOURCE_DIRS = frozenset("""
    build coverage dist docs fixtures generated node_modules out target test tests third_party third-party vendor
""".split())
TOO_LARGE_HTML = ('<!doctype html><meta charset="utf-8"><title>Graph too large</title>\n'
                  "<p>This graph is too large for Graphify's interactive view. "
                  "Query it with <code>graphify_project.py --action query</code>.</p>\n")


class _CommandFailed(RuntimeError):
    """Keep process evidence separate from the human-readable error."""

    def __init__(self, message, returncode, stderr):
        super().__init__(message)
        self.returncode = returncode
        lines = stderr.strip().splitlines()
        self.stderr_last_line = lines[-1] if lines else ""


def _run(args, cwd, *, env=None, fatal_stderr=None):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, errors="replace", check=False)
    if result.returncode:
        detail = f"{result.stdout.strip()}\n{result.stderr.strip()}".strip()[-2000:]
        raise _CommandFailed(
            f"{' '.join(str(item) for item in args[:2])} failed (exit {result.returncode}): {detail}",
            result.returncode, result.stderr)
    if fatal_stderr and any(line.startswith(fatal_stderr[0]) for line in result.stderr.splitlines()):
        raise RuntimeError(fatal_stderr[1])
    return result.stdout.strip()


def _repository_env():
    # Do not let inherited repository, index, config or object-store overrides
    # redirect a graph operation away from its explicit checkout.
    env = {key: value for key, value in os.environ.items() if key.upper() not in REPOSITORY_ENV
           and not key.upper().startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
               GIT_TERMINAL_PROMPT="0")
    return env


def _git(path, *args):
    return _run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(path), *args],
                path, env=_repository_env())


def _probe_git(path, *args, allow_prefix=False):
    """Bound a fixed metadata-only Git call, with neither locks nor Git transport."""
    env = _repository_env()
    command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(path), *args]
    with subprocess.Popen(command, cwd=path, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        # Pipes are not selectable on Windows. The reader stops at a hard byte cap;
        # the caller kills and reaps this Git process on timeout.
        output = []

        def read():
            try:
                output.append(proc.stdout.read(PROBE_MAX_BYTES + 1))
            except OSError:
                return

        reader = Thread(target=read, daemon=True)
        reader.start()
        reader.join(PROBE_TIMEOUT)
        if reader.is_alive():
            proc.kill()
            reader.join()
            raise RuntimeError("Graph recommendation Git probe timed out")
        if not output:
            proc.kill()
            raise RuntimeError("Graph recommendation Git metadata unavailable")
        data = output[0]
        if len(data) > PROBE_MAX_BYTES:
            proc.kill()
            if allow_prefix:
                return data[:data.rfind(b"\0", 0, PROBE_MAX_BYTES) + 1], False
            raise RuntimeError("Graph recommendation Git probe exceeded its metadata budget")
        try:
            if proc.wait(timeout=PROBE_TIMEOUT):
                raise RuntimeError("Graph recommendation Git metadata unavailable")
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError("Graph recommendation Git probe timed out") from None
    return data, True


def _probe_text(path, *args):
    return _probe_git(path, *args)[0].decode("utf-8", errors="replace").strip()


def _same_path(left, right):
    if not isinstance(left, (str, os.PathLike)) or not isinstance(right, (str, os.PathLike)):
        return False
    return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(Path(right).resolve()))


def _repository_root(path, *, git=_git, verify_identity=False):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("Pass an absolute repository path")
    path = path.resolve(strict=True)
    if not path.is_dir():
        raise ValueError(f"Repository is not a directory: {path}")
    root = Path(git(path, "rev-parse", "--show-toplevel")).resolve(strict=True)
    if verify_identity and (not path.is_relative_to(root)
                            or not _same_path(git(path, "rev-parse", "--absolute-git-dir"),
                                              git(root, "rev-parse", "--absolute-git-dir"))):
        raise ValueError("Git root does not match the requested checkout identity")
    return root


def _worktrees(source, *, git=_git):
    entries = []
    for block in git(source, "worktree", "list", "--porcelain").split("\n\n"):
        fields = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            fields[key] = value
        if "worktree" in fields:
            entries.append(fields)
    if not entries or "bare" in entries[0]:
        raise ValueError(f"Graphify needs a non-bare primary checkout for {source}")
    return entries


def resolve_worktree(project, *, worktree_path=None, ticket=None, git=_git, verify_identity=True):
    """Return (primary, selected linked worktree or None) from Git's registration."""
    source = _repository_root(project, git=git, verify_identity=verify_identity)
    entries = _worktrees(source, git=git)
    primary = Path(entries[0]["worktree"]).resolve(strict=True)
    if verify_identity and (not _same_path(primary, _repository_root(primary, git=git, verify_identity=True))
                            or not _same_path(git(source, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                                              git(primary, "rev-parse", "--path-format=absolute", "--git-common-dir"))):
        raise ValueError("Primary worktree Git directory does not belong to the requested checkout")
    registered = [(Path(entry["worktree"]).resolve(strict=True), entry.get("branch", ""))
                  for entry in entries[1:] if "prunable" not in entry and Path(entry["worktree"]).is_dir()]
    def verified_selection(wanted):
        if verify_identity and (not _same_path(wanted, _repository_root(wanted, git=git, verify_identity=True))
                                or not _same_path(git(primary, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                                                  git(wanted, "rev-parse", "--path-format=absolute", "--git-common-dir"))):
            raise ValueError("Worktree Git directory does not belong to the selected primary checkout")
        return primary, wanted

    if worktree_path is not None:
        wanted = _repository_root(worktree_path, git=git, verify_identity=verify_identity)
        matches = [path for path, _ in registered if _same_path(path, wanted)]
        if len(matches) != 1:
            raise ValueError(f"{worktree_path} is not a registered linked worktree of {primary}")
        return verified_selection(matches[0])
    if ticket is not None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", ticket):
            raise ValueError("Ticket must contain only letters, digits, '.', '_' or '-'")
        pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(ticket) + r"(?![A-Za-z0-9])", re.I)
        matches = [path for path, branch in registered if pattern.search(path.name) or pattern.search(branch)]
        if len(matches) == 1:
            return verified_selection(matches[0])
        if not matches:
            raise ValueError(f"No worktree matches ticket '{ticket}' in {primary}; pass --worktree-path")
        raise ValueError(f"{len(matches)} worktrees match ticket '{ticket}' in {primary}; pass --worktree-path")
    if not _same_path(source, primary):
        raise ValueError(f"{source} is a linked worktree; pass --worktree-path or a unique --ticket")
    return primary, None


def _baseline_branch(primary, explicit, *, git=_git):
    """The branch the caller chose, validated against this repository. No repository name selects
    one: invocations that relied on an earlier built-in default now pass --baseline-branch."""
    if not explicit:
        raise ValueError(f"Establishing a baseline for {primary} needs an explicit branch; pass --baseline-branch <branch>")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", explicit):
        raise ValueError(f"Invalid baseline branch: {explicit}")
    try:
        git(primary, "rev-parse", "--verify", "--quiet", f"refs/heads/{explicit}")
    except RuntimeError:
        raise ValueError(f"Baseline branch '{explicit}' does not exist in {primary}") from None
    return explicit


def _state(path):
    branch = subprocess.run(
        ["git", "-C", str(path), "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=path, env=_repository_env(), capture_output=True, text=True, errors="replace", check=False,
    )
    if branch.returncode not in (0, 1):
        raise RuntimeError(f"Cannot read Git branch for {path}: {branch.stderr.strip()}")
    # Git status trusts skip-worktree and assume-unchanged index flags. Such
    # checkouts cannot prove that their live files match the committed tree.
    flags = _git(path, "ls-files", "-v", "-z").split("\0")
    hidden = any(entry and (entry[0] == "S" or entry[0].islower()) for entry in flags)
    return {
        "head": _git(path, "rev-parse", "HEAD"),
        "branch": branch.stdout.strip() if branch.returncode == 0 else None,
        "dirty": hidden or bool(_git(path, "status", "--porcelain=v1", "--untracked-files=all")),
    }


def _clean_baseline(primary, branch):
    state = _state(primary)
    if state["branch"] != branch:
        raise ValueError(f"Primary checkout is on '{state['branch']}', expected baseline branch '{branch}'")
    if state["dirty"]:
        raise ValueError(f"Primary checkout has uncommitted changes: {primary}")
    return state


def _clean_worktree(path):
    state = _state(path)
    if state["dirty"]:
        raise ValueError(f"Worktree has uncommitted changes: {path}; commit and reindex")
    return state


def graph_parent(project, package_root=PACKAGE_ROOT, scope="baselines"):
    """Stable, path-keyed output parent; old flat graph directories stay untouched."""
    if scope not in {"baselines", "worktrees"}:
        raise ValueError(f"Unknown graph scope: {scope}")
    project = Path(project).resolve(strict=True)
    package_root = Path(package_root).resolve(strict=True)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", project.name).strip("-.") or "project"
    digest = hashlib.sha256(os.path.normcase(str(project)).encode("utf-8")).hexdigest()[:16]
    result = package_root / ".tinker" / "graphs" / scope / f"{slug}-{digest}"
    if not result.resolve().is_relative_to(package_root):
        raise ValueError("Graph output escapes the Tinker checkout")
    return result


def _graph_dir(source, package_root, scope):
    return graph_parent(source, package_root, scope) / "graphify-out"


def _read_graph_metadata(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_GRAPH_METADATA_BYTES + 1)
    if len(raw) > MAX_GRAPH_METADATA_BYTES:
        raise ValueError(f"Oversized graph metadata: {path}")
    return json.loads(raw.decode("utf-8"))


def _identity(graph_dir, source, scope, *, create=False):
    graph_dir = Path(graph_dir)
    package_root = graph_dir.parents[4].resolve(strict=True)
    if not graph_dir.resolve().is_relative_to(package_root):
        raise ValueError("Graph output escapes the Tinker checkout")
    identity = graph_dir / "source.json"
    if graph_dir.exists():
        if not identity.is_file():
            raise ValueError(f"Existing graph has no source identity: {graph_dir}")
        try:
            recorded = _read_graph_metadata(identity)
        except (OSError, ValueError, RecursionError) as exc:
            raise ValueError(f"Invalid graph source identity: {identity}") from exc
        if not isinstance(recorded, dict):
            raise ValueError(f"Invalid graph source identity: {identity}")
        if recorded.get("scope") != scope or not _same_path(recorded.get("source"), source):
            raise ValueError(f"Graph output belongs to a different source: {graph_dir}")
    elif create:
        graph_dir.mkdir(parents=True)
        identity.write_text(json.dumps({"source": str(source), "scope": scope}) + "\n", encoding="utf-8")
    return identity.is_file()


def _metadata(graph_dir):
    path = graph_dir / "revision.json"
    if not path.is_file():
        return None
    try:
        data = _read_graph_metadata(path)
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid graph revision metadata: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Invalid graph revision metadata: {path}")
    return data


def _assert_private_files(graph_dir):
    for directory in (graph_dir, *graph_dir.parents):
        if directory.is_symlink() or (hasattr(directory, "is_junction") and directory.is_junction()):
            raise ValueError(f"Graph output contains a linked directory: {directory}")
    for name in ("source.json", "graph.json", "manifest.json", "graph.html", "revision.json"):
        path = graph_dir / name
        if path.is_symlink() or (path.is_file() and path.stat().st_nlink > 1):
            raise ValueError(f"Graph output contains a linked graph file: {path}")


def _reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _valid_files(graph_dir, *, check_json=True):
    _assert_private_files(graph_dir)
    for name in ("graph.json", "manifest.json", "graph.html"):
        path = graph_dir / name
        if not path.is_file() or not path.stat().st_size:
            return False
        if check_json and name.endswith(".json"):
            try:
                with path.open("r", encoding="utf-8") as stream:
                    if not isinstance(json.load(stream, parse_constant=_reject_json_constant), dict):
                        return False
            except (OSError, ValueError, RecursionError):
                return False
    return True


def graphify_version(graphify_bin="graphify"):
    """The installed Graphify release, or None when it cannot be read (None never forces a rebuild)."""
    path = shutil.which(graphify_bin)
    if not path:
        return None
    try:
        result = subprocess.run([path, "--version"], capture_output=True, text=True, errors="replace",
                                timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\d+\.\d+\.\d+\S*", result.stdout) if result.returncode == 0 else None
    return match.group(0) if match else None


def _discard_index(graph_dir):
    """Node ids change between Graphify releases: a new release extracts from scratch, never incrementally."""
    _assert_private_files(graph_dir)
    for name in ("graph.json", "manifest.json", ".graphify_build.json"):
        (graph_dir / name).unlink(missing_ok=True)


def graph_status(project, package_root=PACKAGE_ROOT, *, worktree_path=None, ticket=None, baseline_branch=None,
                 graphify_bin="graphify"):
    """Read-only freshness check. Only verified results expose graph paths for handoff."""
    primary, selected = resolve_worktree(project, worktree_path=worktree_path, ticket=ticket)
    return _graph_status(primary, selected, package_root, baseline_branch=baseline_branch, graphify_bin=graphify_bin)


def _graph_status(primary, selected, package_root, *, baseline_branch=None, graphify_bin=None,
                  state=None, git=_git, check_json=True):
    source = selected or primary
    scope = "worktrees" if selected else "baselines"
    graph_dir = _graph_dir(source, package_root, scope)
    result = {"verified": False, "source": str(source), "scope": scope, "reason": "No graph index found"}
    _assert_private_files(graph_dir)
    if not graph_dir.exists():
        return result
    _identity(graph_dir, source, scope)
    data = _metadata(graph_dir)
    if not data or not _valid_files(graph_dir, check_json=False):
        result["reason"] = "Graph files or revision metadata are missing"
        return result
    state = _state(source) if state is None else state
    if state["dirty"]:
        result["reason"] = "Checkout has uncommitted changes"
        return result
    if not selected:  # without an explicit branch, check against the branch this baseline recorded
        branch = _baseline_branch(primary, baseline_branch, git=git) if baseline_branch else data.get("branch")
        if not isinstance(branch, str) or state["branch"] != branch or data.get("branch") != branch:
            result["reason"] = (f"Baseline branch differs from '{branch}'" if isinstance(branch, str)
                                else "Baseline graph records no branch; pass --baseline-branch")
            return result
    seed = data.get("baseline_head")
    if (not _same_path(data.get("source"), source) or data.get("head") != state["head"]
            or data.get("scope") != scope or not isinstance(seed, str)
            or not re.fullmatch(r"[0-9a-f]{40,64}", seed)
            or (not selected and seed != state["head"])):
        result["reason"] = "Graph source, HEAD or seed baseline revision differs"
        return result
    version = graphify_version(graphify_bin) if graphify_bin else None
    if version and data.get("graphify") != version:
        result["reason"] = f"Graph was built by another Graphify release than {version}"
        return result
    try:
        git(primary, "cat-file", "-e", data["baseline_head"] + "^{commit}")
    except RuntimeError:
        result["reason"] = "Seed baseline commit cannot be verified"
        return result
    if check_json and not _valid_files(graph_dir):
        result["reason"] = "Graph files are missing, unreadable or invalid JSON"
        return result
    result.update({
        "verified": True,
        "head": state["head"],
        "baseline_head": data["baseline_head"],
        "graph_json": str(graph_dir / "graph.json"),
        "manifest_json": str(graph_dir / "manifest.json"),
        "graph_html": str(graph_dir / "graph.html"),
    })
    result.pop("reason")
    return result


def _source_inventory(tree):
    """Count ordinary committed code files, not paths printed to the caller."""
    count, areas = 0, Counter()
    for entry in tree.split(b"\0"):
        meta, sep, name = entry.partition(b"\t")
        if not sep or not meta.startswith((b"100644 blob ", b"100755 blob ")):
            continue  # no symlinks, submodules, directories or malformed records
        parts = name.decode("utf-8", errors="replace").lower().split("/")
        parents, filename = parts[:-1], parts[-1]
        if (any(part.startswith(".") or part in IGNORED_SOURCE_DIRS for part in parents)
                or filename.startswith(".") or filename.endswith((".min.js", ".pb.go", "_pb2.py"))
                or any(tag in filename for tag in (".generated.", ".gen.", ".g."))):
            continue
        if "." not in filename or "." + filename.rsplit(".", 1)[-1] not in SOURCE_EXTENSIONS:
            continue
        count += 1
        if parents:
            area = tuple(parents[:2] if parents[0] in SOURCE_WRAPPERS else parents[:1])
            areas[area] += 1
    return count, sum(size >= MODULE_FILE_COUNT for size in areas.values())


def recommend_graph(project, package_root=PACKAGE_ROOT, *, worktree_path=None, ticket=None,
                    baseline_branch=None, mode="on-demand", task_size="standard", clean_checkouts=False):
    """Advisory only. The caller has already checked clean worktrees at task start."""
    def result(decision, reason, **details):
        return {"recommend": decision == "suggest", "decision": decision, "reason": reason, **details}

    if mode != "on-demand":
        return result("skip", "Proactive suggestions are off" if mode == "off" else "Graph is already opted in")
    if task_size == "small":
        return result("skip", "Small task; use targeted source search")
    if not clean_checkouts or not baseline_branch:
        return result("defer", "Confirm the clean checkout(s) and baseline branch through normal task start")
    primary, selected = resolve_worktree(project, worktree_path=worktree_path, ticket=ticket,
                                         git=_probe_text, verify_identity=True)
    if not _same_path(project, primary):
        raise ValueError("Recommendation needs the explicitly scoped primary checkout")
    source = selected or primary
    branch = _baseline_branch(primary, baseline_branch, git=_probe_text)
    if _probe_text(primary, "rev-parse", "--abbrev-ref", "HEAD") != branch:
        return result("defer", "Primary checkout is not on the baseline branch")
    head = _probe_text(source, "rev-parse", "--verify", "HEAD^{commit}")
    # Reuse the cache's source/revision checks, without calling any Graphify executable
    # or letting this advisory check authorize queries. Ensure/query reverify normally.
    cache = _graph_status(primary, selected, package_root, baseline_branch=branch,
                          state={"head": head, "branch": branch, "dirty": False}, git=_probe_text,
                          check_json=False)
    if cache["verified"]:
        return result("skip", "Graph metadata already matches this committed checkout")
    tree, complete = _probe_git(source, "ls-tree", "-r", "-z", head, allow_prefix=True)
    files, modules = _source_inventory(tree)
    details = {"source_files": files, "source_areas": modules, "inventory_complete": complete,
               "scope": "worktrees" if selected else "baselines"}
    if files >= LARGE_SOURCE_COUNT or (files >= DISTRIBUTED_SOURCE_COUNT and modules >= DISTRIBUTED_MODULE_COUNT):
        return result("suggest", "A reusable local, code-only graph may help with cross-area navigation",
                      **details)
    if not complete:
        return result("defer", "Metadata budget reached without enough evidence for a suggestion", **details)
    return result("skip", "Tracked source inventory does not meet the recommendation threshold", **details)


def _graphify(args, source, graph_dir, graphify_bin):
    env = _repository_env()
    # This helper's approved workflow is local code-only. Do not let a caller's
    # configured backend opt it into semantic extraction, label fallback or query logs.
    env.update(GRAPHIFY_OUT=str(graph_dir), GRAPHIFY_BACKEND="none", GRAPHIFY_QUERY_LOG_DISABLE="1")
    if args and args[0] == "extract":
        # Graphify can warn that writing the manifest failed but still exit zero.
        # An old manifest is not evidence that the extraction completed.
        return _run([graphify_bin, *args], source, env=env, fatal_stderr=(
            "[graphify extract] warning: could not write manifest:",
            "Graphify extraction could not write the manifest; graph is unavailable"))
    return _run([graphify_bin, *args], source, env=env)


@contextmanager
def _head_snapshot(source, head):
    """Scan a detached checkout of HEAD, never the possibly ignored live files."""
    root = Path(tempfile.mkdtemp(prefix="tinker-graphify-")).resolve()
    if root.parent != Path(tempfile.gettempdir()).resolve():
        raise RuntimeError(f"Unexpected Graphify snapshot location: {root}")
    hooks = root / "hooks"
    hooks.mkdir()
    snapshot = root / os.urandom(16).hex()
    env = _repository_env()
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    registered = False
    try:
        _run(["git", "-C", str(source), "-c", f"core.hooksPath={hooks}",
              "worktree", "add", "--detach", str(snapshot), head], source, env=env)
        registered = True
        state = _state(snapshot)
        if state["head"] != head or state["dirty"]:
            raise RuntimeError(f"Graphify snapshot is not a clean checkout of {head}")
        yield snapshot
    finally:
        if registered:
            _run(["git", "-C", str(source), "worktree", "remove", "--force", str(snapshot)],
                 source, env=env)
        hooks.rmdir()
        root.rmdir()


def _extract(source, graph_dir, graphify_bin):
    _assert_private_files(graph_dir)
    (graph_dir / "graph.html").unlink(missing_ok=True)
    _graphify(["extract", str(source), "--code-only", "--out", str(graph_dir.parent)], source, graph_dir, graphify_bin)
    for name in ("graph.json", "manifest.json"):
        path = graph_dir / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise RuntimeError(f"Graphify extraction did not produce {path}")
    try:
        _graphify(["export", "html", "--graph", str(graph_dir / "graph.json")], source, graph_dir, graphify_bin)
    except _CommandFailed as exc:
        # The known Graphify size-limit failure is an uncaught ValueError,
        # exit 1 with the diagnostic on stderr. A signal, another exit code,
        # stdout text or a later stderr error is not evidence of this failure.
        if exc.returncode != 1 or not re.fullmatch(
                r"(?:ValueError: )?Graph has \d+ nodes - too large for HTML viz "
                r"\(limit: \d+\)\. Use --no-viz, raise GRAPHIFY_VIZ_NODE_LIMIT, or reduce input size\.",
                exc.stderr_last_line, re.IGNORECASE):
            raise
        (graph_dir / "graph.html").write_text(TOO_LARGE_HTML, encoding="utf-8")
    if not _valid_files(graph_dir):
        raise RuntimeError(f"Graphify did not produce a complete graph at {graph_dir}")


def _write_revision(graph_dir, source, scope, head, baseline_head, branch=None, graphify=None):
    """Stamp the release only after a complete extraction, so a failed one is rebuilt from scratch."""
    data = {"source": str(source), "scope": scope, "head": head, "baseline_head": baseline_head}
    if branch:
        data["branch"] = branch
    if graphify:
        data["graphify"] = graphify
    (graph_dir / "revision.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _result(source, graph_dir, status, data):
    return {
        "status": status, "source": str(source), "head": data["head"],
        "baseline_head": data["baseline_head"], "graph_json": str(graph_dir / "graph.json"),
        "manifest_json": str(graph_dir / "manifest.json"), "graph_html": str(graph_dir / "graph.html"),
    }


def build_graph(project, package_root=PACKAGE_ROOT, graphify_bin="graphify", *,
                worktree_path=None, ticket=None, baseline_branch=None):
    """Ensure baseline first, then index only the selected worktree's clean HEAD."""
    primary, selected = resolve_worktree(project, worktree_path=worktree_path, ticket=ticket)
    branch = _baseline_branch(primary, baseline_branch)
    baseline_before = _clean_baseline(primary, branch)
    if not shutil.which(graphify_bin):
        raise RuntimeError("Graphify CLI is unavailable; install the official graphifyy package")
    version = graphify_version(graphify_bin)
    base_dir = _graph_dir(primary, package_root, "baselines")
    previous_base = None
    if base_dir.exists():
        _identity(base_dir, primary, "baselines")
        previous_base = _metadata(base_dir)
        if previous_base and (not _same_path(previous_base.get("source"), primary)
                              or previous_base.get("scope") != "baselines"):
            raise ValueError(f"Baseline graph revision belongs to a different source: {base_dir}")
    base_status = graph_status(primary, package_root, baseline_branch=branch, graphify_bin=graphify_bin)
    if not base_status["verified"]:
        _identity(base_dir, primary, "baselines", create=True)
        _assert_private_files(base_dir)
        incomplete = previous_base and "head" in previous_base and previous_base["head"] is None
        if incomplete or (version and (previous_base or {}).get("graphify") != version):
            _discard_index(base_dir)
        _write_revision(base_dir, primary, "baselines", None, baseline_before["head"], branch)
        with _head_snapshot(primary, baseline_before["head"]) as snapshot:
            _extract(snapshot, base_dir, graphify_bin)
        if _clean_baseline(primary, branch)["head"] != baseline_before["head"]:
            raise RuntimeError("Baseline changed during extraction; graph is unavailable")
        _write_revision(base_dir, primary, "baselines", baseline_before["head"], baseline_before["head"], branch,
                        version)
        base_action = "updated"
    else:
        if base_status["head"] != baseline_before["head"]:
            raise RuntimeError("Baseline changed during validation; graph is unavailable for this request")
        base_action = "current"
    # Both paths reread the baseline revision for handoff. Do not copy a seed
    # when that observed evidence no longer agrees with the checked baseline.
    data = _metadata(base_dir)
    if (not data or data.get("head") != baseline_before["head"]
            or data.get("baseline_head") != baseline_before["head"]
            or data.get("scope") != "baselines" or data.get("branch") != branch
            or (version and data.get("graphify") != version)
            or not _same_path(data.get("source"), primary)):
        raise RuntimeError("Baseline graph metadata changed during validation; graph is unavailable for this request")
    base_result = _result(primary, base_dir, base_action, data)
    if selected is None:
        return base_result
    selected_before = _clean_worktree(selected)
    graph_dir = _graph_dir(selected, package_root, "worktrees")
    if graph_dir.exists():
        _identity(graph_dir, selected, "worktrees")
    status = graph_status(primary, package_root, worktree_path=selected, graphify_bin=graphify_bin)
    if status["verified"]:
        return _result(selected, graph_dir, "current", _metadata(graph_dir))
    previous = _metadata(graph_dir) if graph_dir.exists() else None
    if graph_dir.exists() and previous is None and any(
            (graph_dir / name).exists() for name in ("graph.json", "manifest.json", "revision.json")):
        raise ValueError(f"Existing worktree graph lacks valid revision metadata: {graph_dir}")
    if previous and (not _same_path(previous.get("source"), selected)
                     or previous.get("scope") != "worktrees"):
        raise ValueError(f"Graph output belongs to a different source: {graph_dir}")
    incomplete = previous and "head" in previous and previous["head"] is None
    if previous and not incomplete and version and previous.get("graphify") != version:
        _discard_index(graph_dir)  # reseed from the baseline the current release just verified
        previous = None
    seed = previous.get("baseline_head") if previous else baseline_before["head"]
    if previous and (not isinstance(seed, str) or not re.fullmatch(r"[0-9a-f]{40,64}", seed)):
        raise ValueError(f"Invalid seed baseline revision: {graph_dir}")
    if previous:
        try:
            _git(primary, "cat-file", "-e", seed + "^{commit}")
        except RuntimeError as exc:
            raise ValueError(f"Seed baseline revision is not a repository commit: {graph_dir}") from exc
        if incomplete:
            _discard_index(graph_dir)  # the previous extraction never completed, regardless of release detection
            previous = None
        elif not all((graph_dir / name).is_file() for name in ("graph.json", "manifest.json")):
            raise ValueError(f"Existing worktree graph files are incomplete: {graph_dir}")
    _identity(graph_dir, selected, "worktrees", create=True)
    if not previous:
        _assert_private_files(base_dir)
        _assert_private_files(graph_dir)
        for name in ("graph.json", "manifest.json"):
            source_file = base_dir / name
            shutil.copy2(source_file, graph_dir / name)
        seed = baseline_before["head"]
    _assert_private_files(graph_dir)
    _write_revision(graph_dir, selected, "worktrees", None, seed)
    with _head_snapshot(selected, selected_before["head"]) as snapshot:
        _extract(snapshot, graph_dir, graphify_bin)
    if _clean_worktree(selected)["head"] != selected_before["head"]:
        raise RuntimeError("Worktree HEAD changed during extraction; graph is unavailable")
    _write_revision(graph_dir, selected, "worktrees", selected_before["head"], seed, graphify=version)
    return _result(selected, graph_dir, "updated", _metadata(graph_dir))


def query_graph(project, question, package_root=PACKAGE_ROOT, *, worktree_path=None,
                ticket=None, budget=1200, graphify_bin="graphify"):
    if not worktree_path and not ticket:
        raise ValueError("Select a worktree with --worktree-path or --ticket")
    if not 1 <= budget <= 100000:
        raise ValueError("Budget must be between 1 and 100000")
    status = graph_status(project, package_root, worktree_path=worktree_path, ticket=ticket,
                          graphify_bin=graphify_bin)
    if not status["verified"]:
        raise RuntimeError(f"No current, source-verified graph for {status['source']}: {status['reason']}")
    output = _graphify(["query", question, "--graph", status["graph_json"], "--budget", str(budget)],
                       Path(status["source"]), Path(status["graph_json"]).parent, graphify_bin)
    return f"Source: {status['source']} at {status['head']}\n{output}"


def cleanup_graph(project, package_root=PACKAGE_ROOT, *, worktree_path=None, ticket=None):
    if not worktree_path and not ticket:
        raise ValueError("Select a worktree with --worktree-path or --ticket")
    _, selected = resolve_worktree(project, worktree_path=worktree_path, ticket=ticket)
    graph_dir = _graph_dir(selected, package_root, "worktrees")
    if not graph_dir.exists():
        return {"source": str(selected), "removed_cache": False}
    _identity(graph_dir, selected, "worktrees")
    _assert_private_files(graph_dir)
    cache = graph_dir / "cache"
    if (cache.is_symlink() or (hasattr(cache, "is_junction") and cache.is_junction())
            or cache.resolve() != graph_dir.resolve() / "cache"):
        raise ValueError(f"Unsafe Graphify cache path: {cache}")
    removed = cache.is_dir()
    if removed:
        shutil.rmtree(cache)
    return {"source": str(selected), "removed_cache": removed}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path, help="Absolute path to the repository checkout")
    parser.add_argument("--action", choices=("ensure", "status", "query", "cleanup", "recommend"), default="ensure")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--worktree-path", type=Path)
    selection.add_argument("--ticket")
    parser.add_argument("--baseline-branch", help="branch the primary checkout's baseline follows; required to "
                                                  "ensure a graph, optional for status (default: the recorded branch)")
    parser.add_argument("--mode", choices=("on-demand", "auto", "off"), default="on-demand",
                        help="trusted playbook graph mode for the recommend action")
    parser.add_argument("--task-size", choices=("small", "standard", "broad"), default="standard",
                        help="triage size for the recommend action")
    parser.add_argument("--clean-checkouts", action="store_true",
                        help="for recommend: task start already confirmed primary and selected checkout are clean")
    parser.add_argument("--query")
    parser.add_argument("--budget", type=int, default=1200)
    args = parser.parse_args(argv)
    options = {"worktree_path": args.worktree_path, "ticket": args.ticket}
    try:
        if args.action == "ensure":
            result = build_graph(args.project, baseline_branch=args.baseline_branch, **options)
        elif args.action == "recommend":
            result = recommend_graph(args.project, baseline_branch=args.baseline_branch, mode=args.mode,
                                     task_size=args.task_size, clean_checkouts=args.clean_checkouts, **options)
        elif args.action == "status":
            result = graph_status(args.project, baseline_branch=args.baseline_branch, **options)
        elif args.action == "query":
            if not args.query:
                parser.error("--query is required for query action")
            print(query_graph(args.project, args.query, budget=args.budget, **options))
            return 0
        else:
            result = cleanup_graph(args.project, **options)
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    output = json.dumps(result, ensure_ascii=False, indent=2)
    # Legacy encodings can lose Unicode aliases even with strict encoding.
    # Keep JSON path values lossless regardless of the stream's error handler.
    encoding = getattr(sys.stdout, "encoding", None)
    if isinstance(encoding, str) and encoding:
        try:
            lossless = output.encode(encoding).decode(encoding) == output
        except UnicodeError:
            lossless = False
        if not lossless:
            output = json.dumps(result, ensure_ascii=True, indent=2)
    print(output)
    return 0 if result.get("verified", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
