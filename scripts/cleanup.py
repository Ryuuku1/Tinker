"""Delete what Tinker and its sessions left behind once nothing has written to it for a while.

    python scripts/cleanup.py [--dry-run] [--tinker-days 3] [--claude-days 7] [--temp DIR] [--root DIR]

It deletes only:
- Tinker's own temp folders and files (tinker_eval_*, tinker_evaltest_*, tinker-graphify-*, tinker-task-*,
  claude-eval-*) whose newest write is --tinker-days (3) old;
- Claude session scratchpads (<temp>/claude/<project>/<session>) whose newest write is --claude-days (7) old. A script
  cannot ask the app which sessions are live, and a session parked on Friday is already four days idle on Monday;
- graphify's .gfy-replace-bak-* leftovers in the graph caches under <root>/.tinker/graphs, idle a day.
It skips links and Windows reparse points from each selected root down to managed entries and
keeps locked folders as in use. Path and activity checks are not atomic with concurrent filesystem changes.
It runs one at a time (a lock file in the temp folder). It reports without deleting: build output
and tool copies under <root>/.tinker/evidence/<task>/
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


def linked(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def is_link(path):
    """A symlink or, on Windows, any reparse point (a junction is not a symlink to os.path.islink)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return linked(st)


def managed_stat(base, path, kind=None):
    """Inspect a regular file or directory through real directories only, beginning at the selected base.

    lstat of the leaf alone cannot detect a linked ancestor. Do not resolve() these paths, which would
    hide links. The caller chooses the base (system ancestors above that base are outside this check).
    An absent, unreadable, special or linked component is not a managed entry.
    """
    base, path = Path(base), Path(path)
    try:
        parts = path.relative_to(base).parts
    except ValueError:
        return None
    if ".." in parts or (not parts and kind == "file"):
        return None
    current = base
    for i, part in enumerate((None, *parts)):
        if part is not None:
            current /= part
        try:
            st = os.lstat(current)
        except OSError:
            return None
        if linked(st):
            return None
        if i < len(parts) or i == 0 or kind == "dir":
            if not stat.S_ISDIR(st.st_mode):
                return None
        elif kind == "file":
            if not stat.S_ISREG(st.st_mode):
                return None
        elif not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            return None
    return st


def observed(st):
    return (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def activity(path, cutoff, base=None):
    """(newest write, bytes) under path, its own time included, links skipped. Stops at the first write after cutoff:
    then bytes is None, because a recent folder stays whatever its size."""
    base = Path(path).parent if base is None else base
    st = managed_stat(base, path)
    if st is None:
        return 0, None
    newest = st.st_mtime
    if newest >= cutoff:
        return newest, None
    if not stat.S_ISDIR(st.st_mode):
        return newest, st.st_size
    total = 0
    def unreadable(exc):
        raise exc  # a partial activity scan cannot prove that the entire directory is idle

    for folder, dirs, files in os.walk(path, followlinks=False, onerror=unreadable):
        if managed_stat(base, folder, "dir") is None:
            return newest, None
        dirs[:] = [d for d in dirs if not is_link(os.path.join(folder, d))]
        for name in dirs + files:
            full = os.path.join(folder, name)
            try:
                st = os.lstat(full)
            except OSError:
                return newest, None
            if st.st_mtime >= cutoff:
                return st.st_mtime, None
            newest = max(newest, st.st_mtime)
            if name in files:
                total += st.st_size
    return newest, total


def folder_bytes(path, base=None):
    base = path if base is None else base
    total = 0
    if managed_stat(base, path, "dir") is None:
        return 0
    for folder, dirs, files in os.walk(path, followlinks=False):
        if managed_stat(base, folder, "dir") is None:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not is_link(os.path.join(folder, d))]
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def remove(path, base=None):
    """Delete a file or folder without following links (rmtree unlinks a junction or symlink it meets); read-only
    files, such as git objects, are made writable and retried. False when anything is left: it is in use."""
    def writable(target):
        st = managed_stat(base, target) if base is not None else os.lstat(target)
        if st is None or linked(st):
            raise PermissionError("not retrying through a linked or unavailable path")
        mode = stat.S_IMODE(st.st_mode) | stat.S_IWRITE
        if os.chmod in os.supports_follow_symlinks:
            os.chmod(target, mode, follow_symlinks=False)
        else:
            os.chmod(target, mode)

    def retry(func, target, _exc):
        writable(target)
        func(target)

    if base is not None and managed_stat(base, path) is None:
        return False
    try:
        if os.path.isdir(path) and not is_link(path):
            shutil.rmtree(path, onexc=retry) if sys.version_info >= (3, 12) else shutil.rmtree(path, onerror=retry)
        else:
            try:
                os.remove(path)
            except PermissionError:
                writable(path)
                os.remove(path)
    except OSError:
        pass
    if base is not None and managed_stat(base, Path(path).parent, "dir") is None:
        return False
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
        self.identity = None

    def __enter__(self):
        for _ in range(2):
            if managed_stat(self.path.parent, self.path.parent, "dir") is None:
                break
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    st = os.fstat(fd)
                    self.identity = (st.st_dev, st.st_ino)
                finally:
                    os.close(fd)
                self.held = True
                break
            except FileExistsError:
                try:
                    st = managed_stat(self.path.parent, self.path, "file")
                    if st is None or time.time() - st.st_mtime < 3600:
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
                st = managed_stat(self.path.parent, self.path, "file")
                if st is not None and (st.st_dev, st.st_ino) == self.identity:
                    self.path.unlink()
            except OSError:
                pass


def sweep(root, temp, tinker_days, claude_days, dry_run, docker=True, now=None):
    now = time.time() if now is None else now
    result = {"removed": [], "in_use": [], "reported": [], "errors": [], "freed": 0}
    candidates = []
    root, temp = Path(root), Path(temp)
    if managed_stat(temp, temp, "dir") is not None:
        for entry in temp.iterdir():
            if TINKER_TEMP.match(entry.name) and managed_stat(temp, entry) is not None:
                candidates.append(("Tinker temp", entry, now - tinker_days * DAY, temp, temp, None))
        claude = temp / "claude"
        if managed_stat(temp, claude, "dir") is not None:
            for project in claude.iterdir():
                if managed_stat(temp, project, "dir") is not None:
                    for session in project.iterdir():
                        if managed_stat(temp, session, "dir") is not None:
                            candidates.append(("Claude scratchpad", session, now - claude_days * DAY, temp, temp, "dir"))
    graphs = root / ".tinker" / "graphs"
    if managed_stat(root, graphs, "dir") is not None:
        # graph folders are <scope>/<slug>-<digest>/...; stay above the AST entries, which number in the thousands
        for folder, dirs, files in os.walk(graphs, followlinks=False):
            if managed_stat(root, folder, "dir") is None:
                dirs[:] = []
                continue
            depth = len(Path(folder).relative_to(graphs).parts)
            dirs[:] = [] if depth >= 5 else [d for d in dirs if not is_link(os.path.join(folder, d))]
            for name in files:
                candidate = Path(folder) / name
                if name.startswith(".gfy-replace-bak-") and managed_stat(root, candidate, "file") is not None:
                    candidates.append(("Graph leftover", candidate, now - DAY, graphs, root, "file"))
    for kind, path, cutoff, base, boundary, expected in candidates:
        try:
            before = managed_stat(boundary, path, expected)
            if before is None:
                continue
            newest, used = activity(path, cutoff, base=boundary)
            if used is None:
                continue
            shown = path.relative_to(base).as_posix()
            after = managed_stat(boundary, path, expected)
            if after is None or observed(before) != observed(after) or after.st_mtime >= cutoff:
                result["in_use"].append(f"{kind} {shown}: path or activity changed")
                continue
            if dry_run or remove(path, base=boundary):
                result["removed"].append((kind, shown, used, time.strftime("%Y-%m-%d", time.localtime(newest))))
                result["freed"] += used
            else:
                result["in_use"].append(f"{kind} {shown}: locked or partly removed")
        except OSError as exc:
            result["errors"].append(f"{kind} {path}: {exc}")
    evidence = root / ".tinker" / "evidence"
    if managed_stat(root, evidence, "dir") is not None:
        try:
            bulky = []
            for folder, dirs, _files in os.walk(evidence, followlinks=False):
                if managed_stat(root, folder, "dir") is None:
                    dirs[:] = []
                    continue
                depth = len(Path(folder).relative_to(evidence).parts)
                keep = []
                for d in dirs:
                    full = Path(folder) / d
                    if managed_stat(root, full, "dir") is None:
                        continue
                    if BUILD_OUTPUT.search(d):
                        bulky.append(full)  # reported whole, so its own bin or obj is not listed again
                    elif depth < 3:
                        keep.append(d)
                dirs[:] = keep
            for path in sorted(bulky):
                used = folder_bytes(path, base=root)
                if used >= REPORT_MIN_BYTES and managed_stat(root, path, "dir") is not None:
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
    if managed_stat(args.temp, args.temp, "dir") is None:
        print(f"Refused cleanup: temp root is not an available real directory: {args.temp}", file=sys.stderr)
        return 1
    print(f"Tinker leftovers sweep{' (dry run)' if args.dry_run else ''}: {args.root}")
    with Lock(args.temp) as lock:
        result = sweep(args.root, args.temp, args.tinker_days, args.claude_days, args.dry_run,
                       docker=not args.no_docker) if lock.held else None
    for line in render(result, args.dry_run, args.tinker_days, args.claude_days):
        print(line)
    return 1 if result and result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
