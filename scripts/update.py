"""Update this Tinker checkout and the installations made from it, or only check whether it is behind.

    python scripts/update.py [--check] [--dry-run] [--no-packages]
    python scripts/update.py --schedule [--every-hours N] [--dry-run]
    python scripts/update.py --unschedule [--dry-run]

Fetches origin with every prompt off, so an unattended run fails instead of waiting for a password. Then fast-forwards
the default branch (origin/HEAD, else main or master) only when the checkout is on it, its tracked files are clean and
it has no commits of its own; those requirements also apply to reinstalls with nothing to pull. It refuses hidden index
flags, untracked charter inputs and unverified populated submodules before a fast-forward. The native fast-forward
refuses ignored/untracked collisions. It never stashes, switches, resets or makes a merge commit.
Then it re-runs the freshly pulled installer for each installation made from this checkout (a home ~/.tinker or
~/.tinker-NAME whose config.json names it as root) when the pull moved HEAD or an app there is stale, with the apps,
interpreter and --instance it recorded. It runs the installer, so prefer a trusted, user-controlled terminal.
With installed hooks, the plain update alone may ask for explicit user confirmation in an attended chat;
confirmation does not attest the source or interpreter. If either is unverified, verify both first, then update yourself.

--check only fetches and records how far behind the checkout is: it pulls and installs nothing. --dry-run fetches and
says what it would do. Every run except --dry-run records its result in this checkout's .tinker/update.json, which
status and the session-start note read. --schedule registers a Windows Task Scheduler task that runs --check daily at
09:00 (every N hours with --every-hours), as you and only while you are logged on, catching up after sleep: no agent,
no tokens. --unschedule removes it. Neither touches a task that runs another checkout's script. On macOS and Linux they
print manual crontab setup or removal instructions instead. Setup examples use POSIX sh and Cronie/macOS cron
escaping; an empty or non-printable checkout/interpreter path cannot be rendered automatically. Standard library only.
"""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cleanup as tinker_cleanup  # noqa: E402
import tinker_runtime  # noqa: E402
import reload as tinker_reload  # noqa: E402

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # a windowless scheduled run must not open consoles for git


def record_path(root):
    return Path(root) / ".tinker" / "update.json"


def git_env(root):
    """Nobody may be watching (the scheduled check): never wait on a credential or host-key prompt."""
    env = dict(tinker_reload.git_environment(), GCM_INTERACTIVE="never")
    if not env.get("GIT_SSH_COMMAND") and not env.get("GIT_SSH") and not git(root, "config", "--get", "core.sshCommand",
                                                                             env=env)[0]:
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o ConnectTimeout=20"
    return env


def git(root, *args, env=None, timeout=300):
    """Run git in root; returns (ok, stdout lines, combined text for messages)."""
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", stdin=subprocess.DEVNULL, env=env, timeout=timeout,
                              creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        # A timed-out process can have surviving children. Do not retry a
        # fetch or clear the in-progress marker after uncertain termination.
        raise
    except (OSError, subprocess.SubprocessError) as error:
        return False, [], str(error)
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    return done.returncode == 0, lines, " ".join((done.stdout + done.stderr).split())


def first(root, *args, env=None):
    ok, lines, _ = git(root, *args, env=env)
    return lines[0] if ok and lines else None


def default_branch(root, env=None):
    ref = first(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", env=env)
    if ref and ref.startswith("origin/"):
        return ref[len("origin/"):]
    for name in ("main", "master"):
        if git(root, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{name}", env=env)[0]:
            return name
    return None


def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


def same_path(a, b):
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, ValueError, TypeError):
        return False


def installations(home, root):
    """(instance, home folder, config) for each Tinker home whose own records name this checkout as root.
    Another installation's home (its records in another shape, or another root) is never read further."""
    found = []
    for folder in sorted(Path(home).glob(".tinker*")):
        name = folder.name
        instance = name[len(".tinker-"):] if name.startswith(".tinker-") else "" if name == ".tinker" else None
        if instance is None or not tinker_runtime.valid_instance(instance) or not folder.is_dir():
            continue
        status, records = tinker_runtime.read_state(folder / "apps.json")
        if status != "ok" or tinker_runtime.foreign_records(records):
            continue
        cfg = tinker_runtime.read_json(folder / "config.json")
        if isinstance(cfg, dict) and cfg.get("root") and same_path(cfg["root"], root):
            # apps.json owns membership; config host digests can be stale after
            # an uninstall or absent for an app rendered but not activated.
            apps = [h for h in tinker_runtime.HOSTS if isinstance(records["apps"].get(h), dict)]
            # Keep each selected instance's actual entries for legacy version attribution.
            found.append({"instance": instance, "folder": folder, "config": cfg, "apps": apps,
                          "app_records": {h: records["apps"][h] for h in apps}})
    return found


def stale_apps(found, root):
    """Previously recorded apps whose installed copy is not confirmed current."""
    records = found.get("app_records")
    records = records if isinstance(records, dict) else {}
    return [app for app in found["apps"]
            if tinker_runtime.install_state(found["config"], app, root, records.get(app)) != "current"]


def installer_runs(found, apps, home, root):
    """Installer command lines that refresh these apps of one installation, as it was installed."""
    base = [sys.executable, str(Path(root) / "scripts" / "install_apps.py"), "--home", str(home), "--keep-schedule"]
    python = found["config"].get("python")
    if python and Path(python).is_file():
        base += ["--python", python]
    if found["instance"]:
        base += ["--instance", found["instance"]]
    if set(apps) == set(tinker_runtime.HOSTS):
        return [base + ["--app", "all"]]
    return [base + ["--app", app] for app in apps]


# ---------------------------------------------------------------- result record and lock

def read_record(root):
    record = tinker_runtime.read_json(record_path(root))
    return record if isinstance(record, dict) else {}


def save_record(root, state, scheduled=False):
    """Record this run's result; a scheduled run's time survives later manual runs, so a stopped check shows."""
    previous = read_record(root)
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    record = {"checked": now, "root": str(root), "skills": previous.get("skills"), **state,
              "scheduled_at": now if scheduled else previous.get("scheduled_at")}
    path = record_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".update.{os.getpid()}.tmp")
        temp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, path)
    except OSError as error:
        print(f"  could not record the result in {path}: {error}")


class Lock(tinker_cleanup.Lock):
    """Keep fetch, installation and the status write serialized for this checkout."""
    _guard_name = "update.lock"
    _scope_name = "checkout state directory"
    _operation_name = "update"
    _legacy_owners = "updates"

    def __init__(self, root):
        self.root = Path(root)
        super().__init__(record_path(root).parent)
        self.in_progress = self.path / "in-progress"
        self.checkout_id = None

    def __enter__(self):
        try:
            self.checkout_id = tinker_cleanup.lock_identity(tinker_cleanup.managed_stat(self.root, self.root, "dir"))
            if self.checkout_id is None:
                raise ValueError("the checkout root is not an available real directory with a verifiable identity")
            try:
                os.mkdir(self.temp)
            except FileExistsError:
                pass
        except (OSError, ValueError) as exc:
            self.error = f"lock unavailable at {self.path}: {exc}"
            return self
        return super().__enter__()

    def _verify_scope(self, root_id, guard_id=None):
        if tinker_cleanup.lock_identity(tinker_cleanup.managed_stat(self.root, self.root, "dir")) != self.checkout_id:
            raise ValueError("the checkout root changed or is unavailable")
        super()._verify_scope(root_id, guard_id)

    def _verify_marker(self, identity):
        self._verify_scope(*self._held_scope)
        entry = tinker_cleanup.managed_stat(self.temp, self.in_progress, "file")
        if identity is None or tinker_cleanup.lock_identity(entry) != identity or entry.st_nlink != 1:
            raise ValueError("the update's in-progress marker changed or has no verifiable identity")

    def begin_work(self):
        # This marker outlives the process and its native lock. A killed
        # updater can leave a Git or installer subprocess still running.
        self._verify_scope(*self._held_scope)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.in_progress, flags, 0o600)
        except FileExistsError as exc:
            raise ValueError(f"an earlier update may have been interrupted; verify it and its subprocesses "
                             f"have stopped before removing only {self.in_progress}") from exc
        try:
            identity = tinker_cleanup.lock_identity(os.fstat(fd))
        finally:
            os.close(fd)
        self._verify_marker(identity)
        return identity

    def finish_work(self, identity):
        self._verify_marker(identity)
        self.in_progress.unlink()


# ---------------------------------------------------------------- update and check

def enrolled(folder, root):
    status, record = tinker_runtime.read_state(folder / "skills.json")
    if status == "missing":
        return None
    if status != "ok" or not same_path(record.get("root"), root) or not isinstance(record.get("apps"), list):
        return []
    return [app for app in tinker_runtime.HOSTS if app in record["apps"]]


def enroll(folder, root, apps):
    previous = enrolled(folder, root)
    if previous == []:
        raise ValueError(f"unrecognized skills record in {folder}")
    tinker_runtime.write_json(folder / "skills.json", {"root": str(root), "apps": sorted(set(previous or []) | set(apps))})


def package_runs(root, home, installs, say, facts):
    """Prior installs without an enrollment record require the entire reviewed bundle."""
    if not installs or not same_path(home, Path.home()):
        return []
    lock = tinker_runtime.read_json(root / "skills-lock.json")
    skills = lock.get("skills") if isinstance(lock, dict) else None
    folder = Path(home) / ".agents" / "skills"
    registry = tinker_runtime.read_json(folder.parent / ".skill-lock.json")
    installed = registry.get("skills") if isinstance(registry, dict) else None
    selected = []
    commands = []
    reason = "no registered apps"
    choices = [(item, enrolled(item["folder"], root)) for item in installs]
    legacy = all(apps is None for _, apps in choices)
    if not isinstance(skills, dict) or not skills or not isinstance(installed, dict):
        reason = "skill inventory unavailable"
    elif not (folder / "impeccable" / "SKILL.md").is_file():
        reason = "Impeccable missing"
    else:
        for name, entry in skills.items():
            if not isinstance(entry, dict) or not entry.get("source") or Path(name).name != name or name in (".", ".."):
                reason = "invalid skills lock"
                break
            present = (folder / name / "SKILL.md").is_file()
            if not legacy and name not in installed and not present:
                continue
            if not isinstance(installed.get(name), dict) or installed[name].get("source") != entry["source"]:
                reason = f"{name} missing or source mismatch"
                break
            if not present and legacy:
                reason = f"{name} missing"
                break
        else:
            for item, apps in choices:
                wanted = [app for app in item["apps"] if app not in selected and (legacy or app in (apps or []))]
                if wanted:
                    commands.extend(cmd + ["--skills"] for cmd in installer_runs(item, wanted, home, root))
                    selected.extend(wanted)
    previous = read_record(root).get("skills")
    last = previous.get("last_success") if isinstance(previous, dict) else None
    facts["skills"] = {"status": "pending" if commands else "skipped", "apps": selected, "last_success": last}
    if not commands:
        facts["skills"]["reason"] = reason
        say(f"  skipping skills: {reason}")
    return commands


def update(root, home, check=False, dry_run=False, scheduled=False, say=print, run=subprocess.run, packages=True):
    """Check or update one checkout; returns the exit code."""
    root = Path(root)

    def stop(status, detail, facts=None):
        say(f"  {detail}")
        if not dry_run:
            save_record(root, {"status": status, "detail": detail, **(facts or {})}, scheduled)
        return 1

    say(f"Tinker {'update check' if check else 'update'}{' (dry run)' if dry_run else ''}: {root}")
    env = git_env(root)
    if not tinker_reload.same_file(tinker_reload.native_path(root, "rev-parse", "--show-toplevel"), root):
        return stop("error", f"{root} is not the verified root of a git checkout")
    common = tinker_reload.common_dir(root)
    if not common:
        return stop("error", "could not identify the checkout's Git metadata")
    before_oid = first(root, "rev-parse", "--verify", "HEAD", env=env)
    before = first(root, "rev-parse", "--short", before_oid, env=env) if before_oid else None
    if not before_oid or not tinker_reload.GIT_OID.fullmatch(before_oid) or not before:
        return stop("error", "could not identify the current commit")
    default = default_branch(root, env)
    ok, _, text = git(root, "fetch", "--prune", "--quiet", "origin", env=env)
    if not ok and default:  # colliding remote refs: the default branch alone
        ok, _, text = git(root, "fetch", "--quiet", "origin", default, env=env)
    if not ok:
        # Offline (a run at wake before the network is up): keep the last known count, so waiting updates stay visible.
        known = {"head": before}
        if isinstance(read_record(root).get("behind"), int):
            known["behind"] = read_record(root)["behind"]
        return stop("error", f"fetch failed: {tinker_runtime.one_line(text, 300)}", known)
    default = default_branch(root, env)
    base = f"refs/remotes/origin/{default}" if default else None
    remote = first(root, "rev-parse", "--verify", "--quiet", base, env=env) if base else None
    if not remote or not tinker_reload.GIT_OID.fullmatch(remote):
        return stop("error", "no default branch on origin (origin/HEAD, main or master)", {"head": before})

    branch = first(root, "branch", "--show-current", env=env) or ""
    behind_text = first(root, "rev-list", "--count", f"{before_oid}..{remote}", env=env)
    ahead_text = first(root, "rev-list", "--count", f"{remote}..{before_oid}", env=env)
    if not (behind_text and ahead_text and behind_text.isdecimal() and ahead_text.isdecimal()):
        return stop("error", "could not compare the local and fetched commits", {"head": before})
    behind, ahead = int(behind_text), int(ahead_text)
    facts = {"branch": branch, "default": default, "behind": behind, "head": before}

    if check:
        detail = f"{plural(behind, 'new commit')} on origin/{default}: run python scripts/update.py" if behind \
            else f"up to date with origin/{default}"
        say(f"  {detail}")
        if not dry_run:
            save_record(root, {"status": "behind" if behind else "current", "detail": detail, **facts}, scheduled)
        return 0

    if branch != default:
        on = f"branch {branch}" if branch else "a detached HEAD"
        return stop("blocked", f"not updated: the checkout is on {on}, not {default}; switch to {default} and run it "
                               "again", facts)
    if ahead:
        return stop("blocked", f"not updated: {default} has {plural(ahead, 'local commit')} that origin/{default} "
                               "lacks; push or rebase them first", facts)
    # A reinstall reads from the working tree even when there is nothing to pull.
    if not tinker_reload.visible_index(root):
        return stop("blocked", "not updated: hidden index flags or unavailable index evidence", facts)
    status_ok, dirty, _ = git(root, "--no-optional-locks", "-c", "core.fsmonitor=false", "status",
                              "--porcelain", "--untracked-files=no", "--ignore-submodules=none", env=env)
    if not status_ok:
        return stop("blocked", "not updated: could not verify tracked files", facts)
    if dirty:
        return stop("blocked", f"not updated: {plural(len(dirty), 'tracked file')} with uncommitted changes; "
                               "commit or stash them first", facts)
    # The installer globs charter Markdown rather than reading a Git tree.
    # An ignored draft outside its inputs is fine; one it would copy is not.
    tracked = tinker_reload.git_path_set(root, "ls-files", "--cached", "-z", "--")
    if tracked is None:
        return stop("blocked", "not updated: could not verify installer charter inputs", facts)
    for path in tinker_runtime.charter_files(root):
        name = path.relative_to(root).as_posix()
        if os.fsencode(name) not in tracked:
            return stop("blocked", f"not updated: untracked installer input: {tinker_runtime.one_line(name)}", facts)
    if behind and not tinker_reload.visible_gitlinks(root):
        return stop("blocked", "not updated: populated submodule contains local or unverified files", facts)
    if (not tinker_reload.still_checkout(root, common, default, before_oid)
            or first(root, "rev-parse", "--verify", "--quiet", base, env=env) != remote):
        return stop("blocked", "not updated: checkout or fetched commit changed during review", facts)
    if behind:
        if dry_run:
            say(f"  would fast-forward {default} from {before} to origin/{default} ({plural(behind, 'commit')}) "
                "if Git confirms no file collisions")
        else:
            ok, _, text = git(root, "-c", "submodule.recurse=false", "merge", "--ff-only", "--no-autostash",
                              "--quiet", "--no-overwrite-ignore", remote, env=env)
            if not ok:
                return stop("blocked", f"not updated: fast-forward failed: {tinker_runtime.one_line(text, 300)}", facts)
            after = first(root, "rev-parse", "--short", "HEAD", env=env)
            say(f"  {default} {before} -> {after} ({plural(behind, 'commit')})")
            for subject in git(root, "log", "--format=%s", "--max-count=8", f"{before}..{after}", env=env)[1]:
                say(f"    {subject}")
            if behind > 8:
                say(f"    ... and {behind - 8} more")
    else:
        say(f"  {default} at {before}: nothing to pull")

    facts.update(head=first(root, "rev-parse", "--short", "HEAD", env=env), behind=behind if dry_run else 0)
    moved = behind > 0
    plans = []
    installs = installations(home, root)
    for found in installs:
        apps = found["apps"] if moved else stale_apps(found, root)
        if apps:
            plans.append((found, apps))
    refresh = package_runs(root, home, installs, say, facts) if packages and not scheduled else []
    if not plans and not refresh:
        say("  no installation from this checkout needs a reinstall" if moved
            else "  every installation from this checkout is current")
        if not dry_run:
            save_record(root, {"status": "updated" if moved else "current",
                               "detail": f"up to date with origin/{default}", **facts}, scheduled)
        return 0
    failed = []
    for found, apps in plans:
        label = f"--instance {found['instance']}" if found["instance"] else "the default installation"
        for command in installer_runs(found, apps, home, root):
            if dry_run:
                say(f"  would reinstall {label}: {subprocess.list2cmdline(command)}")
                continue
            say(f"  reinstalling {label} ({', '.join(apps)}) from {facts['head']}")
            # The pulled installer, in its own process: this one still holds the scripts as they were before the pull.
            done = run(command, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            if done.returncode != 0:
                failed.append(f"{label} (installer exit {done.returncode})")
    if failed:
        if refresh:
            facts["skills"].update(status="skipped", reason="app reinstall failed")
        return stop("error", f"reinstall failed: {'; '.join(failed)}", facts)
    for command in refresh:
        say(f"  {'would refresh' if dry_run else 'refreshing'} packages: {subprocess.list2cmdline(command)}")
        if dry_run:
            continue
        try:
            done = run(command, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        except OSError as exc:
            facts["skills"].update(status="failed", reason=str(exc))
            return stop("error", f"package refresh failed for {command[-1]}: {exc}", facts)
        if done.returncode:
            facts["skills"].update(status="failed", reason=f"exit {done.returncode}")
            return stop("error", f"package refresh failed for {command[-1]} (exit {done.returncode})", facts)
    if dry_run:
        return 0
    if refresh:
        facts["skills"].update(status="updated", last_success=datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
    say("  next: start a new chat (restart Codex and Antigravity, and trust the hooks in Codex)")
    detail = f"updated to {facts['head']}" + (" and reinstalled" if plans else "")
    save_record(root, {"status": "updated", "detail": detail + ("; refreshed packages" if refresh else ""), **facts}, scheduled)
    return 0


# ---------------------------------------------------------------- daily check

def task_name(root):
    """One task per checkout; the default installation's name stays free for another Tinker edition."""
    digest = hashlib.sha256(os.path.normcase(str(Path(root).resolve())).encode("utf-8")).hexdigest()[:8]
    return f"TinkerUpdateCheck-{digest}"


def check_command(root, python=None):
    """(program, arguments) the scheduled check runs, windowless: pythonw, else a headless console."""
    python = Path(python or getattr(sys, "_base_executable", None) or sys.executable)
    script = Path(root) / "scripts" / "update.py"
    arguments = f"\"{script}\" --check --scheduled"
    windowless = python.with_name("pythonw.exe")
    if windowless.is_file():
        return str(windowless), arguments
    conhost = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "conhost.exe"
    if conhost.is_file():  # a plain console action flashes a window on every run
        return str(conhost), f"--headless \"{python}\" {arguments}"
    return str(python), arguments


def task_xml(root, every_hours, program, arguments, start=None):
    start = start or datetime.datetime.now().replace(hour=9, minute=0, second=0, microsecond=0)
    when = "daily at 09:00" if every_hours == 24 else f"every {every_hours} h from 09:00"
    repetition = "" if every_hours == 24 else (f"<Repetition><Interval>PT{every_hours}H</Interval><Duration>P1D</Duration>"
                                               "<StopAtDurationEnd>false</StopAtDurationEnd></Repetition>")
    description = (f"Tinker: checks {when} whether {root} is behind origin (git fetch only; no agent, no tokens). "
                   f"Result in {record_path(root)}.")
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{escape(description)}</Description></RegistrationInfo>
  <Triggers>
    <CalendarTrigger>{repetition}<StartBoundary>{start.strftime('%Y-%m-%dT%H:%M:%S')}</StartBoundary><Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
  </Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{escape(program)}</Command><Arguments>{escape(arguments)}</Arguments><WorkingDirectory>{escape(str(root))}</WorkingDirectory></Exec>
  </Actions>
</Task>
""", when


def schtasks(*args):
    try:
        done = subprocess.run(["schtasks", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)
    return done.returncode == 0, done.stdout + done.stderr


def existing_task(name, root):
    """None when there is no such task, else whether its action runs this checkout's update.py."""
    ok, text = schtasks("/Query", "/TN", name, "/XML")
    if not ok:
        return None
    expected_program, expected_arguments = check_command(root)
    try:
        task = ET.fromstring(text.lstrip("\ufeff \r\n\t"))
    except ET.ParseError:
        return False
    groups = task.findall("{*}Actions")
    actions = list(groups[0]) if len(groups) == 1 else []
    if len(actions) != 1 or actions[0].tag.rsplit("}", 1)[-1] != "Exec":
        return False
    action = actions[0]
    # Match the entire generated action, not merely a script path appearing in
    # arbitrary arguments; refuse unfamiliar/changed legacy tasks for manual review.
    fields = ("Command", "Arguments", "WorkingDirectory")
    if len(list(action)) != len(fields) or any(len(action.findall("{*}" + field)) != 1 for field in fields):
        return False
    observed = [action.findtext("{*}" + field) or "" for field in fields]
    expected = [expected_program, expected_arguments, str(root)]
    return all(os.path.normcase(actual) == os.path.normcase(wanted)
               for actual, wanted in zip(observed, expected))


def cron_operand(path):
    """A literal POSIX shell argument embedded in cron's command field."""
    value = str(path)
    if not value or not value.isprintable():
        raise ValueError("checkout or interpreter path is empty or contains a non-printable character")
    # Keep ordinary examples unchanged. Separate literal percent and backslash
    # into quoted fragments: cron strips the percent's escape before the shell,
    # and a closing quote prevents a literal backslash absorbing the next escape.
    # This avoids Cronie/Apple cron's different handling of escaped backslashes.
    if not any(c in value for c in '$`"\\%'):
        return f'"{value}"'
    return "".join(r"'\%'" if part == "%" else "'\\'" if part == "\\" else shlex.quote(part)
                   for part in re.split(r"([%\\])", value))


def cron_line(root, python=None):
    python = python or sys.executable
    return (f"0 9 * * * cd {cron_operand(root)} && {cron_operand(python)} "
            "scripts/update.py --check --scheduled >/dev/null 2>&1")


def schedule(root, every_hours=24, remove=False, dry_run=False, name=None, say=print, platform=None):
    """Register, replace or remove this checkout's daily check; returns the exit code."""
    if (platform or os.name) != "nt":
        if remove:
            script = str(Path(root) / "scripts" / "update.py")
            shown = script if script.isprintable() else repr(script)
            say(f"update check: remove the crontab line that runs {shown} (crontab -e)")
        else:
            try:
                line = cron_line(root)
            except ValueError as error:
                say(f"update check: not scheduled; cannot print a portable crontab line: {error}. "
                    "Configure this checkout manually (crontab -e).")
                return 1
            say(f"update check: not scheduled (Task Scheduler is Windows only); to check daily, add with "
                f"crontab -e (POSIX sh): {line}")
        return 1
    name = name or task_name(root)
    ours = existing_task(name, root)
    if ours is False:
        say(f"update check: task {name} exists and runs another checkout's script; left alone")
        return 1
    if remove:
        if ours is None:
            say(f"update check: could not verify scheduled task {name}; nothing removed")
            return 1
        if dry_run:
            say(f"update check: would remove scheduled task {name}")
            return 0
        ok, text = schtasks("/Delete", "/TN", name, "/F")
        say(f"update check: removed scheduled task {name}" if ok
            else f"update check: could not remove {name}: {tinker_runtime.one_line(text, 200)}")
        return 0 if ok else 1
    program, arguments = check_command(root)
    xml, when = task_xml(root, every_hours, program, arguments)
    verb = "replace" if ours else "register"
    if dry_run:
        say(f"update check: would {verb} scheduled task {name} ({when}): {program} {arguments}")
        return 0
    folder = tempfile.mkdtemp(prefix="tinker-task-")
    path = Path(folder) / "task.xml"
    try:
        path.write_text(xml, encoding="utf-16")
        ok, text = schtasks("/Create", "/TN", name, "/XML", str(path), *(["/F"] if ours else []))
    finally:
        path.unlink(missing_ok=True)
        os.rmdir(folder)
    done = {"register": "registered", "replace": "replaced"}[verb]
    say(f"update check: {done} scheduled task {name} ({when}, git fetch only)" if ok else f"update check: could not {verb} {name}: {tinker_runtime.one_line(text, 200)}")
    return 0 if ok else 1


def hours(value):
    number = int(value)
    if not 1 <= number <= 24:
        raise argparse.ArgumentTypeError("--every-hours takes 1 to 24")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="fetch and record how far behind; pull and install nothing")
    action.add_argument("--schedule", action="store_true", help="register the daily check (Windows Task Scheduler)")
    action.add_argument("--unschedule", action="store_true", help="remove this checkout's scheduled check")
    parser.add_argument("--dry-run", action="store_true", help="fetch, then say what would happen; record nothing")
    parser.add_argument("--no-packages", action="store_true", help="skip the installed Tinker skills bundle")
    parser.add_argument("--every-hours", type=hours, default=24, help="with --schedule: 24 (daily, the default) or 1-23")
    parser.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--home", default=str(Path.home()), help="user home whose installations are refreshed (tests)")
    parser.add_argument("--task-name", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.schedule or args.unschedule:
        return schedule(ROOT, args.every_hours, remove=args.unschedule, dry_run=args.dry_run, name=args.task_name)
    with Lock(ROOT) as lock:
        if lock.error is not None:
            print(f"Tinker update: {lock.error}", file=sys.stderr)
            return 1
        if not lock.held:
            print("Tinker update: another update of this checkout is running; skipped.")
            return 0
        try:
            marker = lock.begin_work()
            with tinker_reload.propagate_git_timeouts():
                code = update(ROOT, args.home, check=args.check, dry_run=args.dry_run, scheduled=args.scheduled,
                              packages=not args.no_packages)
            lock.finish_work(marker)
            return code
        except subprocess.TimeoutExpired as exc:
            print(f"Tinker update: command timed out after {exc.timeout} seconds; verify the update and its "
                  f"subprocesses have stopped before removing only {lock.in_progress}", file=sys.stderr)
        except (OSError, ValueError) as exc:
            print(f"Tinker update: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
