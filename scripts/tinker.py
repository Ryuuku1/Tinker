"""Local Tinker commands. No model or chat is started."""
import argparse
import ast
import datetime
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import reload
import tinker_runtime as runtime
import update
import usage_report


def watch_lock(file, timeout=5.0):
    return reload.state_lock(file, "watch", timeout)


def instance_for(root):
    found = update.installations(Path.home(), root)
    if len(found) > 1:
        raise ValueError("multiple installations: select --instance NAME (use an empty string for the default)")
    return found[0]["instance"] if found else ""


def lesson_path(header, prefix):
    """Decode a native Git ---/+++ path; the caller sets literal a/ and b/ prefixes and core.quotePath=true."""
    if not header.startswith(("--- ", "+++ ")):
        raise ValueError("could not identify the text change's Git file")
    name = header[4:].removesuffix("\t")  # Git adds a tab delimiter for names containing spaces
    if name == "/dev/null":
        return None
    if name.startswith('"'):
        try:
            # Git C-quotes path bytes, with octal escapes for non-ASCII. Recover
            # those bytes before decoding the filesystem name, not the escape text.
            name = os.fsdecode(ast.literal_eval("b" + name))
        except (ValueError, SyntaxError, TypeError) as error:
            raise ValueError("could not decode the text change's Git file") from error
    if not name.startswith(prefix) or len(name) == len(prefix):
        raise ValueError("could not identify the text change's Git file")
    return name[len(prefix):]  # remove exactly one display prefix, never a real a/ or b/ directory


def teach(args, instance):
    target = Path(args.path).resolve()
    # Repository discovery expects an existing directory. An explicitly selected
    # file (or a deleted file/directory) is still a valid Git diff pathspec.
    start = target if target.is_dir() else next((parent for parent in target.parents if parent.is_dir()), target)
    location = runtime.git_location(start)
    if not location:
        raise ValueError("teach needs a Git checkout")
    path = location[0]
    views = [(["HEAD"], "HEAD to working tree")] if reload.first(path, "rev-parse", "--verify", "HEAD") else []
    # The existing net view can hide opposite staged and unstaged edits. An
    # unborn checkout can also have an empty staged file with unstaged content.
    views += [(["--cached"], "staged change"), ([], "unstaged change")]
    for base, view in views:
        ok, diff, _ = reload.git(path, "--no-optional-locks", "-c", "core.quotePath=true", "--literal-pathspecs", "diff",
                                 "--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/",
                                 "-U2", *base, "--", target.relative_to(path).as_posix())
        if not ok:
            raise ValueError("could not read the diff")
        start = next((i for i, line in enumerate(diff) if line.startswith("@@ ")), None)
        if start is not None:
            break
    else:
        print("No text changes here. Select a folder with tracked edits or stage a new file.")
        return 0
    if start < 2 or not diff[start-1].startswith("+++ ") or not diff[start-2].startswith("--- "):
        raise ValueError("could not identify the text change's Git file")
    file = lesson_path(diff[start-1], "b/") or lesson_path(diff[start-2], "a/")
    if file is None:
        raise ValueError("could not identify the text change's Git file")
    # Keep ordinary spaces and path punctuation intact. Escape control characters
    # (including a newline in a POSIX filename) rather than printing terminal controls.
    shown = file if file.isprintable() and file == file.strip() else repr(file)
    shown = shown if len(shown) <= 160 else shown[:157] + "..."
    print(f"Reading a change in {shown} ({view})")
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
