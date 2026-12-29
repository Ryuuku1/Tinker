"""Keep checkouts current and remove only work that is proven merged.

    python scripts/reload.py [--dry-run] [--keep BRANCH ...] [PATH ...]

For each repository (the one containing the current directory when no PATH is given): fetch --prune origin,
remove eligible linked worktrees, fast-forward the default branch and use Git's non-forced branch deletion.
Only tips proven ancestors of origin/<default> are eligible. Exact replay and verified GitHub merge evidence
are reported, not used to force-delete branches. Stashes, untracked files, dirty, locked or in-use worktrees
and remote branches are never touched and nothing is pushed. --dry-run prints what would happen and changes
nothing but the fetch. Exit 1 only when a git command it needed failed. Standard library only.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

GIT_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
PATH_OPTIONS = ("--name-only", "-z", "--no-renames", "--no-relative", "--ignore-submodules=none",
                "--no-ext-diff", "--no-textconv")
ANCESTOR_PROOF = "tip is an ancestor of the default branch"


def git_process(cwd, *args):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, stdin=subprocess.DEVNULL, env=env)


def git(cwd, *args):
    """Run git in cwd; returns (ok, stdout lines, combined text for messages)."""
    done = git_process(cwd, *args)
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
                              timeout=60)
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


def list_worktrees(root):
    """Porcelain worktree entries as dicts (path, branch, locked); the first one is the main checkout."""
    entries, current = [], None
    for line in git(root, "worktree", "list", "--porcelain")[1] + [""]:
        if line.startswith("worktree "):
            current = {"path": line[len("worktree "):], "branch": None, "locked": False}
            entries.append(current)
        elif current is not None and line.startswith("branch refs/heads/"):
            current["branch"] = line[len("branch refs/heads/"):]
        elif current is not None and line.startswith("locked"):
            current["locked"] = True
    return entries


def inside(path, folder):
    path, folder = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(folder))
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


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
    ok, lines, text = git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not ok or not lines:
        say(f"{target}: not a git repository, skipped")
        return False
    root = Path(lines[0]).resolve().parent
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

    worktrees = list_worktrees(root)
    main = worktrees[0] if worktrees else {"path": str(root), "branch": None, "locked": False}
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
        else:
            tip = branch_tip(root, name)
            proof = proven_merged(root, name, base, tip=tip) if tip else None
            ok, status, text = git(wt["path"], "status", "--porcelain")
            if not proof:
                say(f"kept {label}: not proven merged")
            elif proof != ANCESTOR_PROOF:
                say(f"kept {label}: no ancestor proof ({proof})")
            elif not ok or status:
                say(f"kept {label}: merged, but it has uncommitted or untracked files")
            elif not checkout_at(wt["path"], name, tip):
                say(f"kept {label}: checkout or tip changed during review")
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
    if main_branch and main_branch != default and main_branch not in keep:
        tip = branch_tip(root, main_branch)
        proof = proven_merged(root, main_branch, base, tip=tip) if tip else None
        ok, status, _ = git(root, "status", "--porcelain")
        if proof != ANCESTOR_PROOF:
            reason = f"no ancestor proof ({proof})" if proof else "not proven merged"
            say(f"main checkout stays on {main_branch}: {reason}")
        elif not ok or status:
            say(f"main checkout stays on {main_branch}: merged, but it has uncommitted or untracked files")
        elif default in checked_out:
            say(f"main checkout stays on {main_branch}: {default} is checked out in a retained worktree")
        elif not checkout_at(root, main_branch, tip):
            say(f"main checkout stays on {main_branch}: checkout or tip changed during review")
        else:
            if dry_run:
                say(f"would switch the main checkout from {main_branch} to {default} ({proof})")
                main_branch = default
                planned_switch = True
            else:
                ok, _, text = git(root, "switch", "--quiet", default)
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
        clean, status, _ = git(root, "status", "--porcelain")
        if not local or not remote:
            say(f"{default} not fast-forwarded: the local or fetched branch tip could not be read")
        elif local == remote:
            say(f"{default} is up to date")
            planned_default = planned_switch
        elif not clean or status:
            say(f"{default} not fast-forwarded: the main checkout has uncommitted or untracked files")
        elif not git(root, "merge-base", "--is-ancestor", local, remote)[0]:
            say(f"{default} not fast-forwarded: the local branch is not an ancestor of origin/{default}")
        elif dry_run:
            say(f"would fast-forward {default} to origin/{default}")
            planned_default = True
        elif not checkout_at(root, default, local):
            say(f"{default} not fast-forwarded: the main checkout or tip changed during review")
        else:
            ok, _, text = git(root, "merge", "--ff-only", "--quiet", base)
            if ok:
                say(f"fast-forwarded {default} to origin/{default}")
            else:
                say(f"could not fast-forward {default}: {text}")
                ok_all = False
    elif local and remote and default not in checked_out:
        if local == remote:
            say(f"{default} is up to date")
        elif not git(root, "merge-base", "--is-ancestor", local, remote)[0]:
            say(f"{default} not moved: the local branch is not an ancestor of origin/{default}")
        elif dry_run:
            say(f"would move {default} to origin/{default}")
        else:
            ok, _, text = git(root, "update-ref", "-m", "reload: fast-forward", f"refs/heads/{default}", remote, local)
            if ok:
                say(f"moved {default} to origin/{default}")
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", metavar="PATH", help="repositories (a worktree counts); default: the current one")
    parser.add_argument("--dry-run", action="store_true", help="preview local changes; fetching origin still runs")
    parser.add_argument("--keep", action="append", default=[], metavar="BRANCH", help="branch never removed; repeatable")
    args = parser.parse_args(argv)
    keep, failed, seen = set(args.keep), False, set()
    for target in args.paths or ["."]:
        ok, lines, _ = git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
        key = os.path.normcase(os.path.realpath(lines[0])) if ok and lines else None
        if key in seen:
            continue
        seen.add(key)
        if not reload_repository(target, keep, args.dry_run, print):
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
