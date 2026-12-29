"""Local Tinker commands. No model or chat is started."""
import argparse
from contextlib import contextmanager
import datetime
import errno
import os
from pathlib import Path
import re
import stat
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import reload
import tinker_runtime as runtime
import update
import usage_report


@contextmanager
def watch_lock(file, timeout=5.0):
    """Serialize cooperating watch writers for this installation on a local filesystem."""
    path = file.with_name(file.name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    # This stable sidecar is never replaced or removed, even after a crash. Never
    # lock routines.json itself: atomic replacement changes that file's identity.
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            raise ValueError("routine lock is not a regular file")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
                 | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("routine lock is not a regular file")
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
                    raise TimeoutError("routines.json is busy; retry the watch command") from exc
                time.sleep(min(remaining, 0.05))
        try:
            yield
        finally:
            unlock()
    finally:
        os.close(fd)


def instance_for(root):
    found = update.installations(Path.home(), root)
    if len(found) > 1:
        raise ValueError("multiple installations: select --instance NAME (use an empty string for the default)")
    return found[0]["instance"] if found else ""


def teach(args, instance):
    target = Path(args.path).resolve()
    # Repository discovery expects an existing directory. An explicitly selected
    # file (or a deleted file/directory) is still a valid Git diff pathspec.
    start = target if target.is_dir() else next((parent for parent in target.parents if parent.is_dir()), target)
    location = runtime.git_location(start)
    if not location:
        raise ValueError("teach needs a Git checkout")
    path = location[0]
    base = ["HEAD"] if reload.first(path, "rev-parse", "--verify", "HEAD") else ["--cached"]
    ok, diff, _ = reload.git(path, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
                             "--no-color", "-U2", *base, "--", target.relative_to(path).as_posix())
    if not ok:
        raise ValueError("could not read the diff")
    start = next((i for i, line in enumerate(diff) if line.startswith("@@ ")), None)
    if start is None:
        print("No text changes here. Select a folder with tracked edits or stage a new file.")
        return 0
    file = diff[start-1][4:]
    if file == "/dev/null":
        file = diff[start-2][4:]
    file = file.removeprefix("a/").removeprefix("b/")
    print(f"Reading a change in {runtime.one_line(file, 160)}")
    print("The minus lines show the previous behavior. Plus lines show the replacement. "
          "The two ranges after @@ locate the example before and after the edit.")
    for line in diff[start:start+16]:
        if line.startswith("diff --git "):
            break
        print(re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", line[:180]))
    print("1. Which input or action reaches this change?")
    print("2. For that example, what result differs from the previous version?")
    print("3. Which nearby case should stay unchanged, and how would you test it?")
    if args.save:
        record = {"reviewed": datetime.date.today().isoformat(), "file": file,
                  "revision": reload.first(path, "rev-parse", "--short", "HEAD")}
        runtime.write_json(ROOT / ".tinker" / "teach" / runtime.instance_names(instance)["home"]
                           / (runtime.repo_key(path) + ".json"), record)
        print("Saved the last lesson reference locally.")
    return 0


def main(argv=None):
    if not (sys.argv[1:] if argv is None else argv):
        argv = ["--help"]
    parser = argparse.ArgumentParser(prog="tinker", description=__doc__)
    parser.add_argument("command", choices=("update", "reload", "usage", "status", "project", "teach", "watch"))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    cmd, words = options.command, options.args
    if cmd == "update":
        return update.main(["--check"] if words == ["check"] else words)
    if cmd == "usage":
        if words and words[0].isdigit():
            words = ["--days", *words]
        return usage_report.main(words)
    try:
        if cmd == "reload":
            if any(w.startswith("@") for w in words) and not any(w.split("=")[0] == "--instance" for w in words):
                words = ["--instance", instance_for(ROOT), *words]
            return reload.main(words)
        sub = argparse.ArgumentParser(prog=f"tinker {cmd}", allow_abbrev=False)
        sub.add_argument("--instance")
        if cmd == "teach":
            sub.add_argument("path", nargs="?", default=".")
            sub.add_argument("--save", action="store_true", help="remember the last lesson without its diff")
        if cmd == "project":
            sub.add_argument("values", nargs="*", help="list | add NAME PATH | group NAME PROJECT... | remove NAME")
        if cmd == "watch":
            sub.add_argument("name")
            sub.add_argument("--app", choices=runtime.HOSTS)
            sub.add_argument("--hours", type=int)
            sub.add_argument("--path", default=".")
            sub.add_argument("--remove", action="store_true")
        args = sub.parse_args(words)
        instance = args.instance if args.instance is not None else instance_for(ROOT)
        if not runtime.valid_instance(instance):
            raise ValueError("invalid instance")
        if cmd == "project":
            return reload.project(args.values or ["list"], instance)
        if cmd == "teach":
            return teach(args, instance)
        runtime.set_instance(instance)
        if runtime.foreign_home() or not update.same_path(runtime.package_root(), ROOT):
            raise ValueError("this installation belongs to another checkout, select --instance NAME")
        if cmd == "status":
            print(runtime.status_text())
            return 0
        file = runtime.state_dir() / "routines.json"
        if not args.remove:
            if not args.app or not args.hours or args.hours < 1 or not Path(args.path).is_dir():
                raise ValueError("provide --app, positive --hours and an existing directory")
            watch = {"app": args.app, "hours": args.hours, "cwd": str(Path(args.path).resolve())}
        with watch_lock(file):
            status, watches = runtime.read_state(file)
            if status == "unreadable":
                raise ValueError("cannot read routines.json")
            watches = watches or {}
            if args.remove:
                if args.name not in watches:
                    raise ValueError("unknown routine")
                del watches[args.name]
            else:
                watches[args.name] = watch
            runtime.write_json(file, watches)
        return 0
    except (ValueError, OSError) as exc:
        print(f"tinker: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
