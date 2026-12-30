"""Capture scoped source identity and format observed check receipts, never run a check.

Keep the check itself a direct native tool call: a command recorded here is data,
not shell input. The caller must capture the native result and exit status.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


# Git's repository-local environment (see `git rev-parse --local-env-vars`)
# can override the worktree, object store, index and diff context even with -C.
# Keep discovery limits and no-replace settings, not repository redirections.
GIT_CONTEXT_OVERRIDES = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE", "GIT_COMMON_DIR",
}


def git(cwd, *args):
    """Only invoked with fixed, read-only Git operations below."""
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in GIT_CONTEXT_OVERRIDES
           and not key.upper().startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    try:
        proc = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                               "-C", str(cwd), *args], capture_output=True, check=False,
                              timeout=30, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def git_path(output):
    return Path(output.decode("utf-8").rstrip("\r\n")).resolve(strict=True) if output else None


def head_revision(root):
    raw = git(root, "rev-parse", "--verify", "HEAD")
    revision = raw.decode("ascii").strip() if raw else None
    if not digest_or_none(revision, (40, 64)):
        raise ValueError("Git HEAD did not return a full object ID")
    return revision


def snapshot(cwd, files):
    cwd = Path(cwd).resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError("the check directory is not a directory")
    top = git(cwd, "rev-parse", "--show-toplevel")
    root = git_path(top) or cwd
    if not cwd.is_relative_to(root):
        raise ValueError("the discovered Git root does not contain the check directory")
    if root != cwd:
        # A local core.worktree may point into an enclosing checkout; do not
        # rediscover that checkout's different Git directory when anchoring at root.
        selected_git = git_path(git(cwd, "rev-parse", "--absolute-git-dir"))
        root_git = git_path(git(root, "rev-parse", "--absolute-git-dir"))
        if not selected_git or selected_git != root_git:
            raise ValueError("the discovered Git root resolves to a different Git repository")
    revision = head_revision(root) if top else None
    # Git diff trusts these flags; a hash of that diff could hide real edits.
    flags = git(root, "ls-files", "-v", "-z") if revision else None
    diff_available = flags is not None and not any(entry[:1] == b"S" or entry[:1].islower()
                                                   for entry in flags.split(b"\0"))
    diff = git(root, "diff", "--binary", "--no-ext-diff", "--no-textconv",
               "--ignore-submodules=none", revision, "--") if diff_available else None
    others = git(root, "ls-files", "-z", "--others", "--exclude-standard") if top else None
    fingerprints = {}
    for value in files:
        path = (cwd / value).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("a fingerprint path must be a regular file inside the check repository")
        fingerprints[path.relative_to(root).as_posix()] = file_hash(path)
    if top and head_revision(root) != revision:
        raise ValueError("Git HEAD changed or became unavailable during source capture; retry before the check")
    return {
        "cwd": str(cwd),
        "root": str(root),
        "revision": revision,
        "tracked_diff_sha256": hashlib.sha256(diff).hexdigest() if diff is not None else None,
        "untracked_present": bool(others) if others is not None else None,
        "files_sha256": fingerprints,
        "identity": ("tracked-diff-and-selected-files" if diff is not None
                     else "selected-files-only" if fingerprints else "not-verified"),
    }


def digest_or_none(value, sizes):
    return value is None or isinstance(value, str) and len(value) in sizes and bool(re.fullmatch(r"[0-9a-f]+", value))


def validate_snapshot(data):
    """Apply the same checks to inline native output and saved snapshot files."""
    required = {"cwd", "root", "revision", "tracked_diff_sha256", "untracked_present", "files_sha256", "identity"}
    if not isinstance(data, dict) or not required <= data.keys():
        raise ValueError("snapshot is missing source identity fields")
    if (not all(isinstance(data[k], str) and data[k] for k in ("cwd", "root"))
            or not digest_or_none(data["revision"], (40, 64))
            or not digest_or_none(data["tracked_diff_sha256"], (64,))
            or data["untracked_present"] is not None and not isinstance(data["untracked_present"], bool)
            or not isinstance(data["files_sha256"], dict)
            or not all(isinstance(k, str) and isinstance(v, str) and digest_or_none(v, (64,))
                       for k, v in data["files_sha256"].items())):
        raise ValueError("snapshot contains malformed source identity fields")
    if data["tracked_diff_sha256"] is not None and data["revision"] is None:
        raise ValueError("a tracked diff fingerprint requires a base revision")
    identity = ("tracked-diff-and-selected-files" if data["tracked_diff_sha256"] is not None
                else "selected-files-only" if data["files_sha256"] else "not-verified")
    if data["identity"] != identity:
        raise ValueError("snapshot identity does not match its observed fingerprints")
    return {key: data[key] for key in sorted(required)}


def read_snapshot(path):
    return validate_snapshot(json.loads(Path(path).read_text(encoding="utf-8-sig")))


def exit_status(value):
    if value in ("not-run", "unknown"):
        return value
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use the observed integer status, not-run, or unknown") from None


def receipt(source, command, status, result):
    if not command.strip() or not result.strip():
        raise ValueError("command and observed result must not be empty")
    return {"source": source, "command": command, "exit_status": status, "result": result}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    capture = commands.add_parser("snapshot", help="read source identity before running a check")
    capture.add_argument("--cwd", required=True)
    capture.add_argument("--file", action="append", default=[], help="fingerprint an explicit relevant file (including untracked)")
    report = commands.add_parser("receipt", help="format the directly observed check; never executes its command")
    source = report.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot-file", help="saved snapshot from before the native check")
    source.add_argument("--snapshot-json", help="same prior snapshot JSON copied from native stdout (no file needed)")
    report.add_argument("--command", required=True, help="actual check command (redact secrets)")
    report.add_argument("--exit-status", type=exit_status, required=True)
    report.add_argument("--result", required=True, help="observed test counts/result or reason unavailable")
    args = parser.parse_args(argv)
    try:
        if args.action == "snapshot":
            value = snapshot(args.cwd, args.file)
        else:
            source = (read_snapshot(args.snapshot_file) if args.snapshot_file is not None
                      else validate_snapshot(json.loads(args.snapshot_json)))
            value = receipt(source, args.command, args.exit_status, args.result)
    except (OSError, UnicodeError, ValueError) as error:
        parser.exit(2, f"check evidence unavailable: {error}\n")
    print(json.dumps(value, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
