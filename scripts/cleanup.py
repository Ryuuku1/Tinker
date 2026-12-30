"""Delete what Tinker and its sessions left behind once nothing has written to it for a while.

    python scripts/cleanup.py [--dry-run] [--tinker-days 3] [--claude-days 7] [--temp DIR] [--root DIR]

It deletes only:
- Tinker's own temp folders and files (tinker_eval_*, tinker_evaltest_*, tinker-graphify-*, tinker-task-*,
  claude-eval-*) whose newest write is --tinker-days (3) old;
- Claude session scratchpads (<temp>/claude/<project>/<session>) whose newest write is --claude-days (7) old. A script
  cannot ask the app which sessions are live, and a session parked on Friday is already four days idle on Monday;
It skips links and Windows reparse points from each selected root down to managed entries and
keeps locked folders and any candidate containing the selected or executing Tinker checkout as in use.
Path and activity checks are not atomic with concurrent filesystem changes.
Destructive sweeps serialize on a stable local temp guard and native lock. It reports without deleting: graphify's
.gfy-replace-bak-* rollback backups under <root>/.tinker/graphs (age cannot establish a completed swap), build output
and tool copies under <root>/.tinker/evidence/<task>/
(the task's own end deletes those), and Docker's reclaimable space with ticket-named containers and volumes, because
the space Docker frees stays inside its disk until Docker is stopped and the disk compacted, which is the user's call.
--dry-run deletes nothing. Exit 1 only when something failed unexpectedly. Standard library only.
"""
import argparse
import errno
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
    """Delete a file or folder without following links (rmtree unlinks a junction or symlink it meets).
    Retry a read-only file only with a verified single link: chmod would also affect any other hard link.
    False when anything is left: it is in use."""
    def checked(target):
        st = managed_stat(base, target) if base is not None else os.lstat(target)
        if st is None or linked(st) or lock_identity(st) is None:
            raise PermissionError("not retrying through a linked or unverifiable path")
        if stat.S_ISREG(st.st_mode):
            if getattr(st, "st_nlink", None) != 1:
                raise PermissionError("not changing a file's shared or unknown link attributes")
        elif not stat.S_ISDIR(st.st_mode):
            raise PermissionError("not retrying a special entry")
        return st

    def writable(target, expected=None):
        st = checked(target)
        if expected is not None and (observed(st) != observed(expected) or
                                     getattr(st, "st_nlink", None) != getattr(expected, "st_nlink", None)):
            raise PermissionError("not retrying a changed entry")
        if observed(st) != observed(checked(target)):
            raise PermissionError("not changing a drifting entry")
        mode = stat.S_IMODE(st.st_mode) | stat.S_IWRITE
        if os.chmod in os.supports_follow_symlinks:
            os.chmod(target, mode, follow_symlinks=False)
        else:
            os.chmod(target, mode)
        after = checked(target)
        if lock_identity(st) != lock_identity(after) or stat.S_IFMT(st.st_mode) != stat.S_IFMT(after.st_mode):
            raise PermissionError("not retrying after an identity change")

    def retry(func, target, _exc):
        writable(target)
        func(target)

    before = managed_stat(base, path) if base is not None else None
    if base is not None and before is None:
        return False
    try:
        if os.path.isdir(path) and not is_link(path):
            shutil.rmtree(path, onexc=retry) if sys.version_info >= (3, 12) else shutil.rmtree(path, onerror=retry)
        else:
            before = os.lstat(path) if before is None else before
            try:
                os.remove(path)
            except PermissionError:
                writable(path, expected=before)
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


def lock_identity(st):
    """The stable identity of an opened or named entry, or no usable attestation."""
    return (st.st_dev, st.st_ino) if st is not None and st.st_ino else None


class Lock:
    """Native, nonblocking exclusion for cooperating sweeps on the same local temp root."""
    _guard_name = "tinker-cleanup.lock"
    _scope_name = "temp root"
    _operation_name = "cleanup"
    _legacy_owners = "sweeps"

    def __init__(self, temp, dry_run=False):
        self.temp = Path(temp)
        self.path = self.temp / self._guard_name
        self.dry_run = dry_run
        self.fd = None
        self._windows_locked = False
        self.held = False
        self.advisory = False
        self.error = None
        self._held_scope = None

    def _verify_scope(self, root_id, guard_id=None):
        if lock_identity(managed_stat(self.temp, self.temp, "dir")) != root_id or (
                guard_id is not None and lock_identity(managed_stat(self.temp, self.path, "dir")) != guard_id):
            raise ValueError(f"the {self._scope_name} or {self._operation_name} guard changed or is unavailable")

    def _verify_fd(self, root_id, guard_id, target, expected):
        self._verify_scope(root_id, guard_id)
        info = os.fstat(self.fd)
        if os.name == "nt":
            named = managed_stat(self.temp, target, "file")
            if linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (
                    named is None or named.st_nlink != 1):
                raise ValueError("the Windows lease is not a single-link regular file")
        else:
            named = managed_stat(self.temp, target, "dir")
            if linked(info) or not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"the opened {self._operation_name} guard is not a real directory")
        actual = lock_identity(info)
        if actual is None or actual != lock_identity(named) or (expected is not None and actual != expected):
            raise ValueError(f"the {self._operation_name} lock changed or has no verifiable identity")

    def _open_windows_lease(self, root_id, guard_id, target, nofollow):
        flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | nofollow
        try:
            prior = os.lstat(target)
        except FileNotFoundError:
            self._verify_scope(root_id, guard_id)
            if self.dry_run:
                self.advisory = True
                return None
            try:
                # A nonexclusive create could follow a newly substituted
                # dangling link on a platform without O_NOFOLLOW.
                self.fd = os.open(target, flags | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                prior = os.lstat(target)
            else:
                return None
        if linked(prior) or not stat.S_ISREG(prior.st_mode) or prior.st_nlink != 1 or lock_identity(prior) is None:
            raise ValueError("the Windows lease is not a single-link regular file with a verifiable identity")
        self._verify_scope(root_id, guard_id)
        self.fd = os.open(target, flags)
        return lock_identity(prior)

    def __enter__(self):
        try:
            root_id = lock_identity(managed_stat(self.temp, self.temp, "dir"))
            if root_id is None:
                raise ValueError(f"the {self._scope_name} is not an available real directory with a verifiable identity")
            try:
                entry = os.lstat(self.path)
            except FileNotFoundError:
                if self.dry_run:
                    self._verify_scope(root_id)
                    self.advisory = True
                    return self
                # Make the legacy lock path a directory atomically. An older
                # O_EXCL opener cannot acquire it, and its unlink cannot reap it.
                try:
                    os.mkdir(self.path, 0o700 if os.name == "nt" else 0o755)
                except FileExistsError:
                    pass
                entry = os.lstat(self.path)
            if not linked(entry) and stat.S_ISREG(entry.st_mode):
                raise ValueError(f"a legacy {self._operation_name} marker exists; stop all older "
                                 f"{self._legacy_owners} and upgrade them. "
                                 "Only an operator who verifies it is abandoned should remove the old marker")
            guard_id = lock_identity(entry)
            if linked(entry) or not stat.S_ISDIR(entry.st_mode) or guard_id is None:
                raise ValueError(f"the {self._operation_name} guard is not a real directory with a verifiable identity")
            self._verify_scope(root_id, guard_id)
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            if os.name == "nt":
                import msvcrt

                target = self.path / "lease-v2"
                expected = self._open_windows_lease(root_id, guard_id, target, nofollow)
                if self.advisory:
                    return self
                self._verify_fd(root_id, guard_id, target, expected)
                # The CRT supports locking beyond EOF; never seed, truncate or
                # retry on another lease file. Opened descriptors are not inherited.
                os.lseek(self.fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                    self._windows_locked = True
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    self._verify_fd(root_id, guard_id, target, expected)
                    return self
            else:
                import fcntl

                target, expected = self.path, guard_id
                self.fd = os.open(target, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow)
                self._verify_fd(root_id, guard_id, target, expected)
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    self._verify_fd(root_id, guard_id, target, expected)
                    return self
            self._verify_fd(root_id, guard_id, target, expected)
            self._held_scope = (root_id, guard_id)
            self.held = True
        except (OSError, ValueError, ImportError) as exc:
            self.error = f"lock unavailable at {self.path}: {exc}"
        finally:
            if not self.held:
                self._close()
        return self

    def _close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            try:
                if self._windows_locked:
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                # Closing still releases the native lease.
                pass
            finally:
                self._windows_locked = False
                os.close(fd)

    def __exit__(self, *_):
        # The kernel also releases on process exit. Never unlink the guard or
        # lease: a second inode would create an independent exclusion domain.
        self._close()
        self._held_scope = None
        self.held = False



def contains_checkout(candidate_paths, checkout_paths):
    return any(checkout.is_relative_to(candidate) for candidate in candidate_paths for checkout in checkout_paths)


def checkout_containment(root, path, expected):
    """Reason to keep an idle candidate, or None when checkout containment could be excluded.
    Resolve paths for comparisons only, never for deletion. The selected root may not exist."""
    def aliases(value, missing_ok=False):
        raw = Path(value)
        lexical = Path(os.path.abspath(raw))
        try:
            physical = raw.resolve(strict=True)
        except FileNotFoundError:
            if not missing_ok:
                raise
            physical = raw.resolve(strict=False)
        return lexical, physical

    def ancestor_ids(physical):
        # On case-insensitive filesystems, resolved names can still have differing spellings.
        # Compare actual identities too. A missing root tail is fine; an uncertain ancestor is not.
        found = set()
        for ancestor in (physical, *physical.parents):
            try:
                st = os.stat(ancestor)
            except FileNotFoundError:
                if found:
                    raise
                continue
            identity = lock_identity(st)
            if identity is None or not stat.S_ISDIR(st.st_mode):
                raise ValueError("checkout ancestor has no verifiable directory identity")
            found.add(identity)
        if not found:
            raise ValueError("no verifiable checkout ancestor")
        return found

    try:
        candidate = aliases(path)
        selected = aliases(root, missing_ok=True)
        scripts = aliases(__file__, missing_ok=True)
        executing = tuple(p.parent.parent for p in scripts)
        if contains_checkout(candidate, (*selected, *executing)):
            return "contains the selected or executing Tinker checkout"
        st = os.lstat(candidate[1])
        identity = lock_identity(st)
        if linked(st) or identity is None or identity != lock_identity(expected):
            raise ValueError("candidate identity could not be verified")
        if identity in (ancestor_ids(selected[1]) | ancestor_ids(executing[1])):
            return "contains the selected or executing Tinker checkout"
    except (OSError, RuntimeError, ValueError):
        return "checkout containment could not be verified"
    return None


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
                if name.startswith(".gfy-replace-bak-"):
                    backup = managed_stat(root, candidate, "file")
                    if backup is not None:
                        # Graphify renames the old destination into this random name before its swap. Even an old
                        # backup can be the only recovery copy if a swap and its rollback failed.
                        shown = candidate.relative_to(graphs).as_posix()
                        result["reported"].append(f"- Graph rollback backup {shown}: {size(backup.st_size)}; "
                                                  "kept because swap completion is unverified.")
    for kind, path, cutoff, base, boundary, expected in candidates:
        try:
            before = managed_stat(boundary, path, expected)
            if before is None:
                continue
            newest, used = activity(path, cutoff, base=boundary)
            if used is None:
                continue
            shown = path.relative_to(base).as_posix()
            keep = checkout_containment(root, path, before)
            if keep:
                result["in_use"].append(f"{kind} {shown}: {keep}")
                continue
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
    lines = [f"Idle limits: Tinker temp {tinker_days} days, Claude scratchpads {claude_days} days; graph rollback backups report-only."]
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
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent), help="the Tinker checkout (kept)")
    parser.add_argument("--no-docker", action="store_true", help="skip the Docker report")
    args = parser.parse_args(argv)
    if args.tinker_days < 1 or args.claude_days < 2:
        parser.error("--tinker-days must be at least 1 and --claude-days at least 2")
    if managed_stat(args.temp, args.temp, "dir") is None:
        print(f"Refused cleanup: temp root is not an available real directory: {args.temp}", file=sys.stderr)
        return 1
    print(f"Tinker leftovers sweep{' (dry run)' if args.dry_run else ''}: {args.root}")
    with Lock(args.temp, dry_run=args.dry_run) as lock:
        if lock.error:
            print(f"Refused cleanup: {lock.error}", file=sys.stderr)
            return 1
        if lock.advisory:
            print("Preview only: no native lock is installed; results may change if another sweep runs.")
        result = sweep(args.root, args.temp, args.tinker_days, args.claude_days, args.dry_run,
                       docker=not args.no_docker) if lock.held or lock.advisory else None
    for line in render(result, args.dry_run, args.tinker_days, args.claude_days):
        print(line)
    return 1 if result and result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
