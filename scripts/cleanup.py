"""Delete what Tinker and its sessions left behind once nothing has written to it for a while.

    python scripts/cleanup.py [--dry-run] [--tinker-days 3] [--claude-days 7] [--temp DIR] [--root DIR]

It deletes only:
- Tinker's own temp folders and files (tinker_eval_*, tinker_evaltest_*, tinker-graphify-*, tinker-task-*,
  claude-eval-*) whose newest write is --tinker-days (3) old;
- Claude session scratchpads (<temp>/claude/<project>/<session>) whose newest write is --claude-days (7) old. A script
  cannot ask the app which sessions are live, and a session parked on Friday is already four days idle on Monday;
- graphify's .gfy-replace-bak-* leftovers in the graph caches under <root>/.tinker/graphs, idle a day.
It never walks into or deletes through a link, keeps a locked folder as in use, and runs one at a time (a lock file
in the temp folder). It reports without deleting: build output and tool copies under <root>/.tinker/evidence/<task>/
(the task's own end deletes those), and Docker's reclaimable space with ticket-named containers and volumes, because
the space Docker frees stays inside its disk until Docker is stopped and the disk compacted, which is the user's call.
--dry-run deletes nothing. Exit 1 only when something failed unexpectedly. Standard library only.
"""
import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TINKER_TEMP = re.compile(r"^(tinker_eval_|tinker_evaltest_|tinker-graphify-|tinker-task-|claude-eval-)")
BUILD_OUTPUT = re.compile(r"^(bin|obj|node_modules|\.venv)$|-bin$|^bin-|tools$", re.I)
TICKET_NAME = re.compile(r"(?<!\d)\d{4,}(?!\d)")
ANONYMOUS_VOLUME = re.compile(r"^[0-9a-f]{64}$")
DAY = 86400
REPORT_MIN_BYTES = 10 * 1024 * 1024


def is_link(path):
    """A symlink or, on Windows, any reparse point (a junction is not a symlink to os.path.islink)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def activity(path, cutoff):
    """(newest write, bytes) under path, its own time included, links skipped. Stops at the first write after cutoff:
    then bytes is None, because a recent folder stays whatever its size."""
    newest = os.lstat(path).st_mtime
    if newest >= cutoff:
        return newest, None
    if not os.path.isdir(path) or is_link(path):
        return newest, os.lstat(path).st_size
    total = 0
    for folder, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not is_link(os.path.join(folder, d))]
        for name in dirs + files:
            full = os.path.join(folder, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if st.st_mtime >= cutoff:
                return st.st_mtime, None
            newest = max(newest, st.st_mtime)
            if name in files:
                total += st.st_size
    return newest, total


def folder_bytes(path):
    total = 0
    for folder, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not is_link(os.path.join(folder, d))]
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def remove(path):
    """Delete a file or folder without following links (rmtree unlinks a junction or symlink it meets); read-only
    files, such as git objects, are made writable and retried. False when anything is left: it is in use."""
    def retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    try:
        if os.path.isdir(path) and not is_link(path):
            shutil.rmtree(path, onexc=retry) if sys.version_info >= (3, 12) else shutil.rmtree(path, onerror=retry)
        else:
            try:
                os.remove(path)
            except PermissionError:
                os.chmod(path, stat.S_IWRITE)
                os.remove(path)
    except OSError:
        pass
    return not os.path.lexists(path)


def size(n):
    return "unknown" if n is None else f"{n / 2**30:.1f} GiB" if n >= 2**30 else f"{n / 2**20:.1f} MiB"


def run_bounded(args, seconds=30):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=seconds)
    except (OSError, subprocess.SubprocessError):
        return None
    return [line for line in proc.stdout.splitlines() if line.strip()] if proc.returncode == 0 else None


def docker_lines():
    if not shutil.which("docker"):
        return []
    df = run_bounded(["docker", "system", "df", "--format", "{{.Type}}|{{.Size}}|{{.Reclaimable}}"])
    if df is None:
        return ["- Docker: not running or not answering; nothing measured."]
    parts = [line.split("|") for line in df]
    lines = ["- Docker: " + "; ".join(f"{p[0]} {p[1]} ({p[2]} reclaimable)" for p in parts if len(p) == 3) + "."]
    containers = [c.split("|") for c in run_bounded(["docker", "ps", "-a", "--format", "{{.Names}}|{{.Status}}"]) or []]
    named = [f"container {c[0]} ({c[1]})" for c in containers if len(c) == 2 and TICKET_NAME.search(c[0])]
    named += [f"volume {v}" for v in run_bounded(["docker", "volume", "ls", "--format", "{{.Name}}"]) or []
              if TICKET_NAME.search(v) and not ANONYMOUS_VOLUME.match(v)]
    if named:
        lines.append("- Ticket-named, kept until their task ends: " + ", ".join(named) + ".")
    lines.append("- Space Docker frees stays inside its disk until Docker is stopped and the disk compacted: the user's call.")
    return lines


class Lock:
    """One sweep at a time. A lock file older than an hour is from a sweep that died."""
    def __init__(self, temp):
        self.path = Path(temp) / "tinker-cleanup.lock"
        self.held = False

    def __enter__(self):
        for _ in range(2):
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                self.held = True
                break
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime < 3600:
                        break
                    self.path.unlink()
                except OSError:
                    break
            except OSError:
                break
        return self

    def __exit__(self, *_):
        if self.held:
            try:
                self.path.unlink()
            except OSError:
                pass


def sweep(root, temp, tinker_days, claude_days, dry_run, docker=True, now=None):
    now = time.time() if now is None else now
    result = {"removed": [], "in_use": [], "reported": [], "errors": [], "freed": 0}
    candidates = []
    temp = Path(temp)
    if temp.is_dir():
        for entry in temp.iterdir():
            if TINKER_TEMP.match(entry.name) and not is_link(entry):
                candidates.append(("Tinker temp", entry, now - tinker_days * DAY, temp))
        claude = temp / "claude"
        if claude.is_dir() and not is_link(claude):
            for project in claude.iterdir():
                if project.is_dir() and not is_link(project):
                    for session in project.iterdir():
                        if session.is_dir() and not is_link(session):
                            candidates.append(("Claude scratchpad", session, now - claude_days * DAY, temp))
    graphs = Path(root) / ".tinker" / "graphs"
    if graphs.is_dir():
        # graph folders are <scope>/<slug>-<digest>/...; stay above the AST entries, which number in the thousands
        for folder, dirs, files in os.walk(graphs, followlinks=False):
            depth = len(Path(folder).relative_to(graphs).parts)
            dirs[:] = [] if depth >= 5 else [d for d in dirs if not is_link(os.path.join(folder, d))]
            for name in files:
                if name.startswith(".gfy-replace-bak-"):
                    candidates.append(("Graph leftover", Path(folder) / name, now - DAY, graphs))
    for kind, path, cutoff, base in candidates:
        try:
            newest, used = activity(path, cutoff)
            if used is None:
                continue
            shown = path.relative_to(base).as_posix()
            if dry_run or remove(path):
                result["removed"].append((kind, shown, used, time.strftime("%Y-%m-%d", time.localtime(newest))))
                result["freed"] += used
            else:
                result["in_use"].append(f"{kind} {shown}: locked or partly removed")
        except OSError as exc:
            result["errors"].append(f"{kind} {path}: {exc}")
    evidence = Path(root) / ".tinker" / "evidence"
    if evidence.is_dir():
        try:
            bulky = []
            for folder, dirs, _files in os.walk(evidence, followlinks=False):
                depth = len(Path(folder).relative_to(evidence).parts)
                keep = []
                for d in dirs:
                    full = Path(folder) / d
                    if is_link(full):
                        continue
                    if BUILD_OUTPUT.search(d):
                        bulky.append(full)  # reported whole, so its own bin or obj is not listed again
                    elif depth < 3:
                        keep.append(d)
                dirs[:] = keep
            for path in sorted(bulky):
                used = folder_bytes(path)
                if used >= REPORT_MIN_BYTES:
                    result["reported"].append(f"- evidence/{path.relative_to(evidence).as_posix()}: {size(used)} of build "
                                              "output or tools; the task's own end deletes it.")
        except OSError as exc:
            result["errors"].append(f"evidence: {exc}")
    if docker:
        result["reported"] += docker_lines()
    return result


def render(result, dry_run, tinker_days, claude_days):
    if result is None:
        return ["Skipped: another sweep was running."]
    lines = [f"Idle limits: Tinker temp {tinker_days} days, Claude scratchpads {claude_days} days, graph leftovers 1 day."]
    removed = result["removed"]
    verb = "Would remove" if dry_run else "Removed"
    lines.append(f"{verb}: " + (f"{len(removed)}, {size(result['freed'])}" if removed else "nothing"))
    for kind, shown, used, idle in sorted(removed, key=lambda r: -r[2])[:20]:
        lines.append(f"- {kind} {shown}: {size(used)}, idle since {idle}")
    if len(removed) > 20:
        lines.append(f"- and {len(removed) - 20} smaller ones")
    if result["in_use"]:
        lines += ["In use, kept:"] + [f"- {x}" for x in result["in_use"]]
    if result["reported"]:
        lines += ["Reported, not deleted:"] + result["reported"]
    lines += [f"Error: {e}" for e in result["errors"]]
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="say what would go and delete nothing")
    parser.add_argument("--tinker-days", type=int, default=3, help="idle days before a Tinker temp folder goes (3)")
    parser.add_argument("--claude-days", type=int, default=7, help="idle days before a Claude scratchpad goes (7, at least 2)")
    parser.add_argument("--temp", default=tempfile.gettempdir(), help="the temp folder (default: the system's)")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent), help="the Tinker checkout")
    parser.add_argument("--no-docker", action="store_true", help="skip the Docker report")
    args = parser.parse_args(argv)
    if args.tinker_days < 1 or args.claude_days < 2:
        parser.error("--tinker-days must be at least 1 and --claude-days at least 2")
    print(f"Tinker leftovers sweep{' (dry run)' if args.dry_run else ''}: {args.root}")
    with Lock(args.temp) as lock:
        result = sweep(args.root, args.temp, args.tinker_days, args.claude_days, args.dry_run,
                       docker=not args.no_docker) if lock.held else None
    for line in render(result, args.dry_run, args.tinker_days, args.claude_days):
        print(line)
    return 1 if result and result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
