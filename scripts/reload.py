"""Keep checkouts current and remove only work that is proven merged.

    python scripts/reload.py [--dry-run] [--keep BRANCH ...] [PATH ...]

For each repository (the one containing the current directory when no PATH is given): fetch --prune origin,
remove eligible linked worktrees, fast-forward the default branch and use Git's non-forced branch deletion.
Only tips proven ancestors of origin/<default> are eligible. Exact replay and verified GitHub merge evidence
are reported, not used to force-delete branches. Dirty, ignored, untracked, hidden-index, locked or
in-use worktrees are retained; main checkout mutations also require a fully visible, clean tree.
An unoccupied default moves only via non-forced local fetch of the verified commit. Stashes and remote
branches are untouched and nothing is pushed. --dry-run changes nothing but the initial fetch.
Exit 1 on invalid targets or required Git command failures. Standard library only.
"""
import argparse
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import errno
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import tinker_runtime as runtime

ROOT = Path(__file__).resolve().parents[1]
GIT_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
PATH_OPTIONS = ("--name-only", "-z", "--no-renames", "--no-relative", "--ignore-submodules=none",
                "--no-ext-diff", "--no-textconv")
ANCESTOR_PROOF = "tip is an ancestor of the default branch"
# As in check_evidence and Graphify, repository-local environment variables must
# not silently replace the explicit -C target, its index or its object store.
REPOSITORY_ENV = frozenset("""
    GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_CONFIG GIT_CONFIG_COUNT
    GIT_CONFIG_PARAMETERS GIT_DIR GIT_GRAFT_FILE GIT_IMPLICIT_WORK_TREE GIT_INDEX_FILE
    GIT_INTERNAL_SUPER_PREFIX GIT_NAMESPACE GIT_OBJECT_DIRECTORY GIT_PREFIX
    GIT_QUARANTINE_PATH GIT_REPLACE_REF_BASE GIT_SHALLOW_FILE GIT_WORK_TREE
""".split())
_PROPAGATE_GIT_TIMEOUTS = ContextVar("reload_propagate_git_timeouts", default=False)


@contextmanager
def propagate_git_timeouts():
    """Let the updater preserve its in-progress marker on an uncertain child exit."""
    token = _PROPAGATE_GIT_TIMEOUTS.set(True)
    try:
        yield
    finally:
        _PROPAGATE_GIT_TIMEOUTS.reset(token)


def git_environment(*, local_only=False):
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in REPOSITORY_ENV
           and not key.upper().startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    if local_only:
        # Even a configured URL rewrite must not turn a same-repo fetch into
        # an outbound transport. Only the exact already-known object is used.
        env["GIT_ALLOW_PROTOCOL"] = "file"
    return env


def git_process(cwd, *args, local_only=False):
    command = ["git", "-C", str(cwd), *args]
    try:
        return subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL,
                              env=git_environment(local_only=local_only), timeout=300,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.TimeoutExpired) and _PROPAGATE_GIT_TIMEOUTS.get():
            raise
        return subprocess.CompletedProcess(command, 1, b"", str(error).encode("utf-8", errors="replace"))


def git(cwd, *args, local_only=False):
    """Run git in cwd; returns (ok, stdout lines, combined text for messages)."""
    done = git_process(cwd, *args, local_only=local_only)
    stdout = done.stdout.decode("utf-8", errors="replace")
    stderr = done.stderr.decode("utf-8", errors="replace")
    lines = [line for line in stdout.splitlines() if line.strip()]
    return done.returncode == 0, lines, " ".join((stdout + stderr).split())


def first(cwd, *args):
    ok, lines, _ = git(cwd, *args)
    return lines[0] if ok and lines else None


def github_repository(url):
    """The explicitly addressed GitHub repository for an HTTPS, SSH or scp-style Git remote."""
    scp = re.fullmatch(r"(?:[^@/:]+@)?github\.com:(.+)", url, flags=re.I)
    if scp:
        path = scp[1]
    else:
        try:
            parsed = urlsplit(url)
            if parsed.hostname not in {"github.com", "ssh.github.com"} or parsed.query or parsed.fragment:
                return None
            if parsed.scheme not in {"https", "http", "ssh", "git"}:
                return None
            path = parsed.path.removeprefix("/")
        except ValueError:
            return None
    slug = path.rstrip("/").removesuffix(".git")
    return f"github.com/{slug}" if re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", slug) else None


def merged_pull_request_heads(root, branch, base):
    """Head commits whose merged PR is verifiably in origin's fetched default branch."""
    prefix = "refs/remotes/origin/"
    repo = github_repository(first(root, "remote", "get-url", "origin") or "")
    if not base.startswith(prefix) or not repo or not shutil.which("gh"):
        return None
    default = base[len(prefix):]
    try:
        done = subprocess.run(["gh", "pr", "list", "--repo", repo, "--state", "merged", "--head", branch,
                               "--base", default, "--json", "baseRefName,headRefOid,state,mergeCommit"], cwd=str(root),
                              capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                              timeout=60, env=git_environment())
        if done.returncode != 0:
            return None
        entries = json.loads(done.stdout or "[]")
        if not isinstance(entries, list):
            return None
        heads = set()
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("state") != "MERGED" or entry.get("baseRefName") != default:
                continue
            head = entry.get("headRefOid")
            merge = entry.get("mergeCommit")
            oid = merge.get("oid") if isinstance(merge, dict) else None
            if isinstance(head, str) and GIT_OID.fullmatch(head) and isinstance(oid, str) and GIT_OID.fullmatch(oid):
                if git(root, "merge-base", "--is-ancestor", oid, base)[0]:
                    heads.add(head)
        return heads
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def git_path_set(root, *args):
    """Use raw, NUL-delimited names to preserve all valid Git path bytes."""
    done = git_process(root, *args)
    if done.returncode or (done.stdout and not done.stdout.endswith(b"\0")):
        return None
    return set(done.stdout.split(b"\0")) - {b""}


def touched_paths_match(root, base, tip):
    # git cherry is whitespace-insensitive. Compare exact Git tree entries, not working files or patch IDs.
    touched = git_path_set(root, "log", "--format=", "--no-show-signature", *PATH_OPTIONS, f"{base}..{tip}", "--")
    if not touched:
        return False
    different = git_path_set(root, "diff-tree", "-r", *PATH_OPTIONS, tip, base, "--")
    return different is not None and touched.isdisjoint(different)


def branch_tip(root, branch):
    return first(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")


def proven_merged(root, branch, base, pr_heads=merged_pull_request_heads, *, tip=None):
    """The proof that the branch's work is in base, or None. Never guesses: any doubt means not proven."""
    tip = tip or branch_tip(root, branch)
    if not tip:
        return None
    if git(root, "merge-base", "--is-ancestor", tip, base)[0]:
        # A branch whose reflog shows only its creation is new work with no commits yet, not a merged branch.
        ok, entries, _ = git(root, "reflog", "show", "--format=%H", f"refs/heads/{branch}")
        return ANCESTOR_PROOF if ok and len(entries) > 1 else None
    ok, cherry, _ = git(root, "cherry", base, tip)
    if ok and cherry and all(line.startswith("- ") for line in cherry):
        # Cherry ignores merge commits, which can hold conflict resolutions or other unique work.
        ok, merges, _ = git(root, "rev-list", "--merges", "--max-count=1", f"{base}..{tip}")
        if ok and not merges and touched_paths_match(root, base, tip):
            return "patches and current touched paths match the default branch (git cherry and exact tree comparison)"
    heads = pr_heads(root, branch, base)
    if heads and tip in heads:
        return "its merged pull request has this tip as head and its merge commit is in the default branch (gh)"
    return None


def default_branch(root):
    ref = first(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if ref and ref.startswith("origin/"):
        return ref[len("origin/"):]
    for name in ("main", "master"):
        if git(root, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{name}")[0]:
            return name
    return None


def native_path(cwd, *args):
    """Read an absolute Git path without splitting or replacing filename bytes."""
    done = git_process(cwd, *args)
    if done.returncode or not done.stdout.endswith(b"\n") or b"\0" in done.stdout:
        return None
    try:
        path = Path(os.fsdecode(done.stdout[:-1]))
        return path.resolve(strict=True) if path.is_absolute() else None
    except (OSError, ValueError, RuntimeError):
        return None


def common_dir(cwd):
    return native_path(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")


def same_file(left, right):
    try:
        return os.path.samefile(left, right)
    except (OSError, TypeError, ValueError):
        return False


def list_worktrees(root):
    """Read an unambiguous worktree inventory, or None if Git cannot prove it."""
    done = git_process(root, "worktree", "list", "--porcelain", "-z")
    if done.returncode or not done.stdout.endswith(b"\0\0"):
        return None
    entries = []
    for group in done.stdout[:-2].split(b"\0\0"):
        records = group.split(b"\0")
        if not records or not records[0].startswith(b"worktree "):
            return None
        path = os.fsdecode(records[0][len(b"worktree "):])
        if not os.path.isabs(path):
            return None
        entry = {"path": path, "branch": None, "locked": False, "bare": False}
        for record in records[1:]:
            if record.startswith(b"branch refs/heads/"):
                entry["branch"] = os.fsdecode(record[len(b"branch refs/heads/"):])
            elif record == b"locked" or record.startswith(b"locked "):
                entry["locked"] = True
            elif record == b"bare":
                entry["bare"] = True
        entries.append(entry)
    return entries or None


def main_worktree(target):
    """Resolve the actual main checkout; a Git metadata directory is not a worktree."""
    common = common_dir(target)
    selected_git = native_path(target, "rev-parse", "--absolute-git-dir")
    selected_root = native_path(target, "rev-parse", "--show-toplevel")
    entries = list_worktrees(target)
    if (not common or not selected_git or not selected_root or not entries or entries[0]["bare"]
            or not runtime.inside(target, selected_root)):
        return None
    listed = entries[0]["path"]
    if same_file(selected_git, common):
        # --separate-git-dir can make Git's porcelain list its metadata dir
        # instead of the main path. The explicitly selected main worktree
        # knows its own toplevel; require one of these two exact identities.
        if not (same_file(listed, selected_root) or same_file(listed, common)):
            return None
        root = selected_root
    else:
        root = Path(listed)
    if (not same_file(native_path(root, "rev-parse", "--show-toplevel"), root)
            or not same_file(common_dir(root), common)
            or not same_file(native_path(root, "rev-parse", "--absolute-git-dir"), common)):
        return None
    entries[0]["path"] = str(root)
    return root, common, entries


def visible_clean_tree(path, visited=None):
    """Refuse any content Git status or hidden index flags cannot safely exclude."""
    try:
        root = Path(path).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return False
    visited = set() if visited is None else visited
    if root in visited:
        return False
    visited.add(root)
    if not visible_index(root):
        return False
    # Include ignored artifacts and explicitly override status/submodule config.
    # A default branch mutation is deliberately conservative too, so --dry-run
    # does not promise a switch or merge that might overwrite an ignored file.
    status = git_process(root, "--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "-z",
                         "--untracked-files=all", "--ignored=matching", "--ignore-submodules=none")
    if status.returncode or status.stdout:
        return False
    return visible_gitlinks(root, visited)


def visible_index(root):
    """Git must report every tracked entry; hidden assume/skip flags block mutation."""
    flags = git_process(root, "ls-files", "-v", "-z", "--")
    return (not flags.returncode and (not flags.stdout or flags.stdout.endswith(b"\0"))
            and all(len(entry) >= 3 and entry[1:2] == b" " and entry[:1] != b"S" and not entry[:1].islower()
                    for entry in flags.stdout.split(b"\0")[:-1]))


def visible_gitlinks(root, visited=None):
    """Require clean populated submodules; their ignored/hidden files evade parent status."""
    root = Path(root)
    visited = {root} if visited is None else visited
    # Superproject status still hides ignored files and hidden index flags inside
    # submodules. For populated gitlinks, require their own clean-tree evidence.
    staged = git_process(root, "ls-files", "--stage", "-z", "--")
    if staged.returncode or (staged.stdout and not staged.stdout.endswith(b"\0")):
        return False
    for entry in staged.stdout.split(b"\0")[:-1]:
        fields, separator, raw_path = entry.partition(b"\t")
        if not separator or not raw_path:
            return False
        if not fields.startswith(b"160000 "):
            continue
        module = root / os.fsdecode(raw_path)
        try:
            if module.is_symlink() or getattr(module, "is_junction", lambda: False)():
                return False
            if not module.exists():
                continue
            resolved = module.resolve(strict=True)
            if not resolved.is_relative_to(root) or resolved == root or not resolved.is_dir():
                return False
            if not any(resolved.iterdir()):
                continue  # An empty, uninitialized gitlink has no local content.
        except (OSError, RuntimeError, ValueError):
            return False
        if (not same_file(native_path(resolved, "rev-parse", "--show-toplevel"), resolved)
                or not visible_clean_tree(resolved, visited)):
            return False
    return True


def still_checkout(path, common, branch, tip):
    return (same_file(common_dir(path), common)
            and same_file(native_path(path, "rev-parse", "--show-toplevel"), path)
            and checkout_at(path, branch, tip))


def move_unoccupied_default(root, default, remote):
    """Git itself refuses occupied destinations and non-fast-forwards."""
    if not GIT_OID.fullmatch(remote):
        return False, [], "invalid fetched commit"
    return git(root, "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
               "fetch", "--quiet", "--no-force", "--no-tags", "--no-prune", "--no-prune-tags",
               "--no-recurse-submodules", "--no-write-fetch-head", "--no-auto-maintenance",
               "--no-write-commit-graph", "--refmap=", "--", ".", f"{remote}:refs/heads/{default}",
               local_only=True)


def inside(path, folder):
    path, folder = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(folder))
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def busy(path):
    tasks = ROOT / ".tinker" / "tasks"
    for file in tasks.glob("*.md"):
        job = runtime.front_matter(file)
        work = job.get("worktree") or job.get("repository")
        if work and job.get("status") in runtime.CHECKPOINT_STATES and runtime.same_path(path, work):
            return True
    return False


def checkout_at(path, branch, tip):
    return (first(path, "symbolic-ref", "--quiet", "HEAD") == f"refs/heads/{branch}"
            and first(path, "rev-parse", "--verify", "--quiet", "HEAD") == tip)


def native_delete_checks_default(root, branch, default, base, planned_default=False):
    """Git's -d checks the branch upstream if set, otherwise it checks HEAD."""
    ref = f"refs/heads/{branch}"
    record = first(root, "for-each-ref", "--count=1", "--format=%(refname)%09%(upstream)", ref)
    if not record:
        return False
    name, separator, upstream = record.partition("\t")
    if not separator or name != ref:
        return False
    if upstream:
        return upstream == base
    remote = first(root, "rev-parse", "--verify", "--quiet", base)
    return bool(remote and (planned_default or checkout_at(root, default, remote)))


def reload_repository(target, keep, dry_run, say):
    """Reload one repository; returns True when every git command it needed succeeded."""
    ok_all = True
    selected = main_worktree(target)
    if not selected:
        say(f"{target}: could not verify the main Git worktree, skipped")
        return False
    root, common, worktrees = selected
    say(f"== {root}")
    ok, _, text = git(root, "fetch", "--prune", "--quiet", "origin")
    if not ok:
        say(f"fetch failed: {text}")
        return False
    default = default_branch(root)
    if not default:
        say("no main or master on origin: skipped")
        return True
    base = f"refs/remotes/origin/{default}"
    cwd = os.getcwd()

    # Refresh the inventory after fetching, and refuse a changed repository.
    selected = main_worktree(root)
    if not selected or not same_file(selected[1], common):
        say("could not reverify the worktree inventory after fetching, skipped")
        return False
    worktrees = selected[2]
    main = worktrees[0]
    main_branch = main["branch"]
    removed = set()
    for wt in worktrees[1:]:
        name = wt["branch"] or "(detached)"
        label = f"worktree {wt['path']} [{name}]"
        if not wt["branch"]:
            say(f"kept {label}: detached HEAD")
        elif wt["branch"] in keep:
            say(f"kept {label}: listed in --keep")
        elif wt["locked"]:
            say(f"kept {label}: locked")
        elif not os.path.isdir(wt["path"]):
            say(f"kept {label}: folder is missing")
        elif inside(cwd, wt["path"]):
            say(f"kept {label}: the current directory is inside it")
        elif busy(wt["path"]):
            say(f"kept {label}: open task")
        else:
            tip = branch_tip(root, name)
            proof = proven_merged(root, name, base, tip=tip) if tip else None
            if not proof:
                say(f"kept {label}: not proven merged")
            elif proof != ANCESTOR_PROOF:
                say(f"kept {label}: no ancestor proof ({proof})")
            elif not still_checkout(wt["path"], common, name, tip):
                say(f"kept {label}: checkout or tip changed during review")
            elif busy(wt["path"]):
                say(f"kept {label}: open task")
            elif not visible_clean_tree(wt["path"]):
                say(f"kept {label}: uncommitted, untracked, ignored or hidden-index files (or status unavailable)")
            elif not checkout_at(wt["path"], name, tip) or not git(root, "merge-base", "--is-ancestor", tip, base)[0]:
                say(f"kept {label}: checkout or fetched ancestry changed during review")
            elif busy(wt["path"]):
                say(f"kept {label}: open task")
            elif dry_run:
                say(f"would remove {label} ({proof})")
                removed.add(wt["branch"])
            else:
                ok, _, text = git(root, "worktree", "remove", wt["path"])
                if ok:
                    say(f"removed {label} ({proof})")
                    removed.add(wt["branch"])
                else:
                    say(f"could not remove {label}: {text}")
                    ok_all = False

    # The main checkout leaves a merged branch for the default branch, so the branch can then be deleted.
    checked_out = {wt["branch"] for wt in worktrees[1:] if wt["branch"] and wt["branch"] not in removed}
    planned_default = False
    planned_switch = False
    if main_branch and main_branch != default and main_branch not in keep and busy(root):
        say(f"main checkout stays on {main_branch}: open task")
    elif main_branch and main_branch != default and main_branch not in keep:
        tip = branch_tip(root, main_branch)
        proof = proven_merged(root, main_branch, base, tip=tip) if tip else None
        if proof != ANCESTOR_PROOF:
            reason = f"no ancestor proof ({proof})" if proof else "not proven merged"
            say(f"main checkout stays on {main_branch}: {reason}")
        elif not visible_clean_tree(root):
            say(f"main checkout stays on {main_branch}: uncommitted, untracked, ignored or hidden-index files (or status unavailable)")
        elif default in checked_out:
            say(f"main checkout stays on {main_branch}: {default} is checked out in a retained worktree")
        elif not still_checkout(root, common, main_branch, tip) or not git(root, "merge-base", "--is-ancestor", tip, base)[0]:
            say(f"main checkout stays on {main_branch}: checkout, tip or fetched ancestry changed during review")
        elif busy(root):
            say(f"main checkout stays on {main_branch}: open task")
        else:
            if dry_run:
                say(f"would switch the main checkout from {main_branch} to {default} ({proof})")
                main_branch = default
                planned_switch = True
            else:
                ok, _, text = git(root, "switch", "--quiet", "--no-guess", "--no-overwrite-ignore", "--no-recurse-submodules", default)
                if ok:
                    say(f"switched the main checkout from {main_branch} to {default} ({proof})")
                    main_branch = default
                else:
                    say(f"could not switch the main checkout to {default}: {text}")
                    ok_all = False

    if main_branch:
        checked_out.add(main_branch)
    local = first(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{default}")
    remote = first(root, "rev-parse", "--verify", "--quiet", base)
    if main_branch == default:
        if not local or not remote:
            say(f"{default} not fast-forwarded: the local or fetched branch tip could not be read")
        elif local == remote:
            say(f"{default} is up to date")
            planned_default = planned_switch
        elif busy(root):
            say(f"{default} not fast-forwarded: open task")
        elif not visible_clean_tree(root):
            say(f"{default} not fast-forwarded: uncommitted, untracked, ignored or hidden-index files (or status unavailable)")
        elif not git(root, "merge-base", "--is-ancestor", local, remote)[0]:
            say(f"{default} not fast-forwarded: the local branch is not an ancestor of origin/{default}")
        elif not planned_switch and not still_checkout(root, common, default, local):
            say(f"{default} not fast-forwarded: the main checkout or tip changed during review")
        elif first(root, "rev-parse", "--verify", "--quiet", base) != remote:
            say(f"{default} not fast-forwarded: fetched branch tip changed during review")
        elif busy(root):
            say(f"{default} not fast-forwarded: open task")
        elif dry_run:
            say(f"would fast-forward {default} to origin/{default}")
            planned_default = True
        else:
            ok, _, text = git(root, "-c", "submodule.recurse=false", "merge", "--ff-only", "--no-autostash",
                              "--quiet", "--no-overwrite-ignore", remote)
            if ok:
                say(f"fast-forwarded {default} to fetched origin/{default} commit {remote}")
                if first(root, "rev-parse", "--verify", "--quiet", base) != remote:
                    say(f"origin/{default} changed during the operation; reload again to catch up")
            else:
                say(f"could not fast-forward {default}: {text}")
                ok_all = False
    elif local and remote and default not in checked_out:
        if local == remote:
            say(f"{default} is up to date")
        elif not git(root, "merge-base", "--is-ancestor", local, remote)[0]:
            say(f"{default} not moved: the local branch is not an ancestor of origin/{default}")
        elif (branch_tip(root, default) != local
              or first(root, "rev-parse", "--verify", "--quiet", base) != remote):
            say(f"{default} not moved: local or fetched branch tip changed during review")
        elif dry_run:
            say(f"would move {default} to origin/{default} if Git confirms it is unoccupied")
        else:
            ok, _, text = move_unoccupied_default(root, default, remote)
            if ok:
                say(f"moved {default} to fetched origin/{default} commit {remote}")
                if first(root, "rev-parse", "--verify", "--quiet", base) != remote:
                    say(f"origin/{default} changed during the operation; reload again to catch up")
            else:
                say(f"could not move {default}: {text}")
                ok_all = False
    elif local and remote and local != remote:
        say(f"{default} not moved: it is checked out in a worktree")

    # Native -d checks current ancestry and checkout occupancy. A plumbing CAS deletion checks the OID
    # but would bypass checkout occupancy. Never fall back to -D; the script-level tip recheck is not atomic.
    for branch in git(root, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads")[1]:
        if branch == default or branch in keep or branch in checked_out:
            continue
        tip = branch_tip(root, branch)
        proof = proven_merged(root, branch, base, tip=tip) if tip else None
        if not proof:
            say(f"kept branch {branch}: not proven merged")
        elif proof != ANCESTOR_PROOF:
            say(f"kept branch {branch}: no ancestor proof ({proof})")
        elif not native_delete_checks_default(root, branch, default, base, planned_default):
            say(f"kept branch {branch}: Git would check a different branch than the fetched default")
        elif branch_tip(root, branch) != tip:
            say(f"kept branch {branch}: tip changed during review")
        elif not git(root, "merge-base", "--is-ancestor", tip, base)[0]:
            say(f"kept branch {branch}: fetched ancestry changed during review")
        elif dry_run:
            say(f"would delete branch {branch} if Git confirms ({proof})")
        else:
            ok, _, text = git(root, "branch", "-d", "--", branch)
            if ok:
                say(f"deleted branch {branch} ({proof})")
            else:
                say(f"kept branch {branch}: Git refused non-forced deletion: {text}")
                ok_all = False
    return ok_all


@contextmanager
def state_lock(file, command, timeout=5.0):
    """Serialize cooperating JSON state writers on a local filesystem."""
    path = file.with_name(file.name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    # This stable sidecar is never replaced or removed, even after a crash. Never
    # lock the JSON file itself: atomic replacement changes that file's identity.
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            raise ValueError(f"{file.name} lock is not a regular file")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
                 | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{file.name} lock is not a regular file")
        if os.name == "nt":
            import msvcrt

            def lock():
                os.lseek(fd, 0, os.SEEK_SET)
                # The CRT supports locking beyond EOF, so no sentinel byte is needed.
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

            def unlock():
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def lock():
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def unlock():
                fcntl.flock(fd, fcntl.LOCK_UN)

        deadline = time.monotonic() + timeout
        while True:
            try:
                lock()
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{file.name} is busy; retry the {command} command") from exc
                time.sleep(min(remaining, 0.05))
        try:
            yield
        finally:
            unlock()
    finally:
        os.close(fd)


def registry_file(instance):
    if not runtime.valid_instance(instance):
        raise ValueError("invalid instance")
    return ROOT / ".tinker" / "projects" / (runtime.instance_names(instance)["home"] + ".json")


def registry(instance):
    file = registry_file(instance)
    status, data = runtime.read_state(file)
    if status == "missing":
        return file, {}
    if status != "ok" or any(not (isinstance(value, str) and os.path.isabs(value)
                                   or isinstance(value, list) and value and all(
                                       isinstance(key, str) and isinstance(data.get(key), str) for key in value))
                              for value in data.values()):
        raise ValueError(f"invalid project registry: {file}")
    return file, data


def project(argv, instance):
    parser = argparse.ArgumentParser(prog="tinker project")
    parser.add_argument("action", choices=("list", "add", "remove", "group"))
    parser.add_argument("values", nargs="*")
    args = parser.parse_args(argv)
    # Readers see an atomically replaced snapshot without creating lock
    # bookkeeping. Writers serialize the whole read/validate/modify/write.
    lock = nullcontext() if args.action == "list" else state_lock(registry_file(instance), "project")
    with lock:
        file, data = registry(instance)
        if args.action == "list" and not args.values:
            for key, value in sorted(data.items()):
                print(f"@{key}: {value if isinstance(value, str) else ', '.join(value)}")
            return 0
        if not args.values or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", args.values[0]):
            raise ValueError("provide a project or group name")
        name, *values = args.values
        if args.action == "remove" and not values and name in data:
            if any(isinstance(v, list) and name in v for v in data.values()):
                raise ValueError("remove the group first")
            del data[name]
        elif name in data:
            raise ValueError(f"already registered: {name}")
        elif args.action == "add" and len(values) == 1:
            # Names identify repositories, not disposable linked worktrees. Use
            # the same verified main checkout that reload will operate on.
            selected = main_worktree(values[0])
            if not selected:
                raise ValueError(f"could not verify the main Git worktree: {values[0]}")
            data[name] = str(selected[0])
        elif args.action == "group" and values and all(isinstance(data.get(key), str) for key in values):
            data[name] = list(dict.fromkeys(values))
        else:
            raise ValueError("expected add NAME PATH, group NAME PROJECT..., list or remove NAME")
        runtime.write_json(file, data)
        return 0


def targets(paths, instance):
    data = registry(instance)[1] if any(p.startswith("@") for p in paths) else {}
    result = {}
    for path in paths:
        if path.startswith("@"):
            key = path[1:]
            if key not in data:
                raise ValueError(f"unknown project or group: {path}")
            entry = data[key]
            items = [data[k] for k in entry] if isinstance(entry, list) else [entry]
        else:
            items = [path]
        for item in items:
            selected = main_worktree(item)
            if not selected:
                raise ValueError(f"{item}: could not verify the main Git worktree")
            common = selected[1]
            result.setdefault(os.path.normcase(os.path.realpath(common)), item)
    return result.values()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", metavar="PATH", help="repositories (a worktree counts); default: the current one")
    parser.add_argument("--dry-run", action="store_true", help="preview local changes; fetching origin still runs")
    parser.add_argument("--keep", action="append", default=[], metavar="BRANCH", help="branch never removed; repeatable")
    parser.add_argument("--instance", default="", help="local project registry")
    args = parser.parse_args(argv)
    keep, failed = set(args.keep), False
    try:
        selected = targets(args.paths or ["."], args.instance)
    except ValueError as exc:
        print(exc)
        return 1
    for target in selected:
        if not reload_repository(target, keep, args.dry_run, print):
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
