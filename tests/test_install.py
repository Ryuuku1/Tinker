"""Installer and generator tests against a temporary home; no real app configuration is touched.

Host CLIs are fakes that record their calls and update the temporary home's settings the way
the real CLIs do; they prove the installer's bookkeeping, not live host registration.
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import install_apps  # noqa: E402

PYTHON = getattr(sys, "_base_executable", sys.executable)
# Antigravity refuses paths that need quoting (Python under "Program Files", a home with spaces).
APPS = ("claude", "codex") + (("antigravity",) if install_apps.SAFE_PATH.match(PYTHON) and
                              install_apps.SAFE_PATH.match(str(Path(tempfile.gettempdir()).resolve())) else ())
FAKE_CLI = r'''
import json, os, sys
from pathlib import Path
name, args = sys.argv[1], sys.argv[2:]
here = Path(__file__).resolve().parent
line = " ".join([name, *args])
if name == "npx":
    line += " DO_NOT_TRACK=" + os.environ.get("DO_NOT_TRACK", "")
with open(here / "calls.log", "a", encoding="utf-8") as log:
    log.write(line + "\n")
failing = (here / "fail.txt").read_text(encoding="utf-8").splitlines() if (here / "fail.txt").exists() else []
if any(prefix and line.startswith(prefix) for prefix in failing):
    sys.exit(1)
if name == "npx" and args[2:3] == ["add"] and "--json" in args:
    lock = json.loads((here / "skills-lock.json").read_text(encoding="utf-8"))["skills"]
    source, skill = args[3], args[args.index("--skill") + 1]
    display_names = {"claude-code": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
    agents = [display_names[alias] for alias in args[args.index("--agent") + 1:]]
    print(json.dumps([
        {"name": key, "status": "installed", "source": entry["source"], "ref": entry["ref"],
         "hash": entry["computedHash"], "scope": "global", "agents": agents}
        for key, entry in lock.items()
        if entry["source"] + "#" + entry["ref"] == source and skill in ("*", key)
    ]))
home = Path((here / "home.txt").read_text(encoding="utf-8").strip())  # only ever the test's disposable home
if name == "claude" and args[:1] == ["plugin"] and args[1:2] in (["install"], ["uninstall"], ["enable"], ["disable"]):
    path = home / ".claude" / "settings.json"
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    plugins = settings.setdefault("enabledPlugins", {})
    if args[1] == "uninstall":
        plugins.pop(args[2], None)
    else:  # an install turns the plugin on, also one turned off earlier
        plugins[args[2]] = args[1] != "disable"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings), encoding="utf-8")
if name == "codex" and args[:2] in (["plugin", "add"], ["plugin", "remove"]):
    path = home / ".codex" / "config.toml"
    block = '[plugins."%s"]\nenabled = true\n' % args[2]
    text = (path.read_text(encoding="utf-8") if path.exists() else "").replace(block, "")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + block if args[1] == "add" else text, encoding="utf-8")
'''


class InstallCase(unittest.TestCase):
    def setUp(self):
        # Host config overrides on the developer's machine are not part of these disposable fixtures.
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CODEX_HOME", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.lines = []

    def installer(self, **kw):
        return install_apps.Installer(self.home, kw.pop("python", PYTHON), out=self.lines.append, **kw)

    def install(self, apps=APPS, **kw):
        return self.installer(**kw).install(list(apps))

    def steps(self, action):
        return [line for line in self.lines if re.search(rf"\s{re.escape(action)}\s", line)]

    def fake_cli(self, exit_code=0, fail=()):
        """Fake `claude`, `codex` and `npx` on PATH; commands starting with a `fail` prefix exit 1."""
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "fake_cli.py").write_text(FAKE_CLI, encoding="utf-8")
        (bin_dir / "home.txt").write_text(str(self.home), encoding="utf-8")
        shutil.copy2(ROOT / "skills-lock.json", bin_dir / "skills-lock.json")
        (bin_dir / "fail.txt").write_text("\n".join(fail or (["claude", "codex"] if exit_code else [])), encoding="utf-8")
        for name in ("claude", "codex", "npx"):
            if os.name == "nt":
                (bin_dir / f"{name}.cmd").write_text(f'@"{PYTHON}" "%~dp0fake_cli.py" {name} %*\r\n'
                                                     "@exit /b %errorlevel%\r\n", encoding="utf-8")
            else:
                script = bin_dir / name
                script.write_text(f'#!/bin/sh\nexec "{PYTHON}" "$(dirname "$0")/fake_cli.py" {name} "$@"\n')
                script.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")})
        patcher.start()
        self.addCleanup(patcher.stop)
        return bin_dir / "calls.log"

    def record(self):
        return json.loads((self.home / ".tinker" / "apps.json").read_text(encoding="utf-8"))

    def copy_package(self):
        """A disposable checkout to install from, so a test can change the charter."""
        root = self.tmp / "checkout"
        for name in ("AGENTS.md", "policies", "roles", "templates", "profiles", ".agents/skills", "scripts"):
            source, target = ROOT / name, root / name
            if source.is_dir():
                shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        return root


class RecoveryGuidanceTests(unittest.TestCase):
    def test_scoped_recovery_describes_options_not_shell_commands(self):
        for home in (PurePosixPath("/home/Example User"), PureWindowsPath(r"C:\Users\Example User")):
            for instance in ("", "personal", "abcdefghijklmnopqrst"):
                installer = object.__new__(install_apps.Installer)
                installer.home, installer.instance = home, instance
                installer.names = install_apps.tinker_runtime.instance_names(instance)
                installer.plugin_id = installer.names["plugin_id"]
                installer.state = home / installer.names["home"]
                installer.beside = {"claude": ["tinker@tinker-local"]}
                suffix = f" --instance {instance}" if instance else ""
                with self.subTest(home=home, instance=instance):
                    for app in ("claude", "codex", "antigravity"):
                        message = (installer.antigravity_recovery("disabled") if app == "antigravity"
                                   else installer.recovery(app))
                        self.assertIn(f"(--app {app}{suffix}; same --home/--python)", message)
                        self.assertIn("from this checkout in your terminal", message)
                        self.assertNotIn(str(home), message)
                        self.assertNotIn("plugin marketplace add", message)
                        self.assertLessEqual(len(message), 200)  # status's existing display bound
                        retry = install_apps.tinker_runtime.install_retry_guidance(app, instance, uninstall=True)
                        self.assertIn(f"(--uninstall --app {app}{suffix}; same --home/--python)", retry)
                        if app == "codex":
                            self.assertIn("restart a compatible host and review /hooks before trusting", message)
                        elif app == "claude" and instance:
                            self.assertIn("Keep this plugin disabled while another Tinker is enabled.", message)
                        elif app == "antigravity":
                            self.assertIn(f"enable {installer.names['folder']} in Antigravity", message)
                    for registration, expected in (("unknown", "verify Antigravity's plugin settings"),
                                                   ("enabled", "confirm activation")):
                        message = installer.antigravity_recovery(registration)
                        self.assertIn(expected, message)
                        self.assertIn(f"--app antigravity{suffix}", message)
                        self.assertLessEqual(len(message), 200)

    def test_missing_host_cli_is_reported_as_not_run(self):
        installer = object.__new__(install_apps.Installer)
        installer.dry = installer.skip_cli = installer.failed = False
        installer.steps = []
        args = ["plugin", "marketplace", "add", "/home/Example User/.tinker/plugin"]
        with mock.patch.object(install_apps.shutil, "which", return_value=None), \
                mock.patch.object(install_apps.subprocess, "run") as run:
            self.assertFalse(installer.cli("claude", "claude", args))
        run.assert_not_called()
        self.assertEqual(installer.steps[0][:2], ("claude", "Skipped"))
        self.assertIn("not on PATH; command not run:", installer.steps[0][2])
        self.assertNotIn("run later:", installer.steps[0][2])

    def test_partial_uninstall_retry_keeps_app_and_instance(self):
        installer = object.__new__(install_apps.Installer)
        installer.unreadable = installer.dry = installer.failed = False
        installer.instance = "personal"
        installer.names = install_apps.tinker_runtime.instance_names(installer.instance)
        installer.plugin_id = installer.names["plugin_id"]
        installer.state = PurePosixPath("/fixture-home/.tinker-personal")
        installer.apps = {"claude": {"registration": "enabled"}, "codex": {"registration": "enabled"}}
        installer.steps = []
        installer.config_root_matches = mock.Mock(return_value=True)
        installer.recorded_scope_matches = mock.Mock(return_value=True)
        installer.migrate = mock.Mock()
        installer.cli = mock.Mock(return_value=False)
        installer.registration = mock.Mock(return_value="enabled")
        installer.plugins = mock.Mock(return_value={installer.plugin_id: True})
        installer.finish = mock.Mock(return_value=1)
        self.assertEqual(installer.uninstall(["codex"]), 1)
        self.assertEqual(set(installer.apps), {"claude", "codex"})
        installer.cli.assert_called_once_with("codex", "codex", ["plugin", "remove", installer.plugin_id],
                                              may_fail=True)
        self.assertTrue(installer.failed)
        self.assertEqual(installer.steps[0][:2], ("codex", "Kept"))
        self.assertIn("--uninstall --app codex --instance personal", installer.steps[0][2])

    def test_status_projects_scoped_recovery_from_legacy_and_current_records(self):
        runtime = install_apps.tinker_runtime
        for instance in ("", "personal", "abcdefghijklmnopqrst"):
            suffix = f" --instance {instance}" if instance else ""
            for registration in ("disabled", "unknown", "enabled"):
                for observed in ("missing", "malformed", "different", "matching"):
                    known_rendered = observed == "matching"
                    for legacy in (False, True):
                        rendered = {"version": "fixture-version", "digest": "fixture-digest", "dir": "/fixture/plugin"}
                        agy = {"registration": registration, "rendered": rendered,
                               "recovery": "re-run the installer with --app antigravity"}
                        if observed == "malformed":
                            agy["rendered"] = agy["on_disk"] = {}
                        elif observed == "different":
                            agy["on_disk"] = dict(rendered, digest="previous-digest")
                        elif known_rendered:
                            agy["on_disk"] = dict(rendered)
                        if not legacy:
                            retry = (f"retry the installer from this checkout in your terminal "
                                     f"(--app antigravity{suffix}; same --home/--python)")
                            if known_rendered and registration == "disabled":
                                retry = f"enable {runtime.instance_names(instance)['folder']} in Antigravity, then {retry}"
                            elif known_rendered and registration == "unknown":
                                retry = f"verify Antigravity's plugin settings, then {retry}"
                            elif known_rendered:
                                retry += " to confirm activation"
                            agy["recovery"] = retry
                        record = {"files": {}, "apps": {
                            "claude": {"registration": "unknown", "recovery": "old shell-dependent recovery text"},
                            "antigravity": agy,
                            "codex": {"registration": "enabled", "recovery": None},
                        }}
                        before = json.loads(json.dumps(record))
                        with self.subTest(instance=instance, registration=registration,
                                          observed=observed, legacy=legacy), \
                                mock.patch.object(runtime, "_instance", instance), \
                                mock.patch.object(runtime, "state_dir", return_value=Path("fixture-home")), \
                                mock.patch.object(runtime, "read_state", return_value=("ok", record)), \
                                mock.patch.object(runtime, "install_state", return_value="stale"), \
                                mock.patch.object(runtime, "write_json") as write:
                            lines = runtime.install_lines({"version": "fixture-version"}, Path("fixture-root"))
                            write.assert_not_called()
                        self.assertEqual(record, before)  # legacy text is not rewritten
                        claude, codex, agy_line = lines[1:]
                        self.assertIn(f"--app claude{suffix}; same --home/--python", claude)
                        self.assertNotIn("old shell-dependent recovery text", claude)
                        self.assertNotIn("to finish:", codex)
                        self.assertIn(f"registration {registration}; to finish:", agy_line)
                        self.assertIn(f"--app antigravity{suffix}; same --home/--python", agy_line)
                        if known_rendered and registration == "disabled":
                            self.assertIn(f"enable {runtime.instance_names(instance)['folder']} in Antigravity", agy_line)
                        elif known_rendered and registration == "unknown":
                            self.assertIn("verify Antigravity's plugin settings", agy_line)
                        else:
                            self.assertNotIn("enable tinker", agy_line)


    def test_status_legacy_codex_pending_keeps_full_trust_guidance(self):
        runtime = install_apps.tinker_runtime
        instance = "abcdefghijklmnopqrst"
        record = {"files": {}, "apps": {"codex": {"registration": "disabled", "recovery": "old recovery text"}}}
        with mock.patch.object(runtime, "_instance", instance), \
                mock.patch.object(runtime, "state_dir", return_value=Path("fixture-home")), \
                mock.patch.object(runtime, "read_state", return_value=("ok", record)), \
                mock.patch.object(runtime, "install_state", return_value="unknown"):
            result = runtime.install_lines({"version": "fixture-version"}, Path("fixture-root"))
        line = result[2]
        self.assertIn(f"--app codex --instance {instance}; same --home/--python", line)
        self.assertTrue(line.endswith("restart a compatible host and review /hooks before trusting."))
        self.assertNotIn("old recovery text", line)


class GeneratorTests(unittest.TestCase):
    def test_charter_leaves_out_third_party_skills_installed_beside_tinkers(self):
        with tempfile.TemporaryDirectory() as tmp:
            for rel in ("AGENTS.md", ".agents/skills/tinker-x/SKILL.md", ".agents/skills/animate/SKILL.md"):
                (Path(tmp) / rel).parent.mkdir(parents=True, exist_ok=True)
                (Path(tmp) / rel).write_text("x\n", encoding="utf-8")
            files = {p.relative_to(tmp).as_posix() for p in install_apps.tinker_runtime.charter_files(Path(tmp))}
        self.assertEqual(files, {"AGENTS.md", ".agents/skills/tinker-x/SKILL.md"})

    def test_project_descriptors_have_no_drift(self):
        rendered = install_apps.project_descriptors(ROOT)
        self.assertEqual(len(rendered), 3 * len(install_apps.roles(ROOT)))
        for rel, content in rendered.items():
            with self.subTest(file=rel):
                current = (ROOT / rel).read_bytes().decode("utf-8").replace("\r\n", "\n")
                self.assertEqual(current, content, "regenerate with: python scripts/install_apps.py --write-descriptors")

    def test_claude_engineer_has_both_shells_and_readers_have_neither(self):
        rendered = install_apps.project_descriptors(ROOT)
        _, bundled = install_apps.bundle_files(ROOT, ROOT / "synthetic-home", PYTHON, "0.0.0")
        expected = {"engineer": "Read, Grep, Glob, Edit, Write, Bash, PowerShell",
                    "explorer": "Read, Grep, Glob", "reviewer": "Read, Grep, Glob",
                    "researcher": "Read, Grep, Glob"}
        self.assertEqual(set(expected), set(install_apps.roles(ROOT)))
        for role, tools in expected.items():
            for kind, descriptor in (("project", rendered[f".claude/agents/tinker-{role}.md"]),
                                     ("installed", bundled[f"agents/{role}.md"])):
                with self.subTest(role=role, kind=kind):
                    self.assertIn(f"tools: {tools}\n", descriptor)

    def test_rendered_charter_links_resolve_inside_the_copy(self):
        for lead in ("AGENTS.md", "rules/AGENTS.md"):
            tree = install_apps.charter_tree(ROOT, lead_path=lead)
            self.assertIn(lead, tree)
            self.assertIn("skills/tinker/SKILL.md", tree)
            for rel, text in tree.items():
                for target in re.findall(r"\]\(([^\s)]+)\)", text):
                    if target.startswith(("https://", "http://", "#")):
                        continue
                    link = target.split("#")[0]
                    with self.subTest(lead=lead, file=rel, target=target):
                        if re.match(r"^[A-Za-z]:/|^/", link):
                            self.assertTrue(Path(link).exists())
                        else:
                            self.assertIn(posixpath.normpath(posixpath.join(posixpath.dirname(rel), link)), tree)

    def test_graphify_commands_point_at_the_checkout(self):
        skill = install_apps.charter_tree(ROOT)["skills/tinker-graphify/SKILL.md"]
        self.assertNotRegex(skill, r"(?m)^\s*python scripts/graphify_project\.py(?:\s|$)")
        helper = install_apps.charter_commands("python scripts/graphify_project.py", ROOT).splitlines()[0]
        self.assertIn(helper, skill)


    def test_graphify_recommendation_uses_the_canonical_checkout_helper(self):
        workspace = install_apps.charter_tree(ROOT)["policies/workspace.md"]
        helper = install_apps.charter_commands("python scripts/graphify_project.py", ROOT).splitlines()[0]
        self.assertIn(f"{helper} <absolute-primary-path> --action recommend", workspace)
        self.assertIn("--clean-checkouts --task-size <standard|broad>", workspace)

    def test_check_evidence_commands_point_at_the_checkout(self):
        for lead in ("AGENTS.md", "rules/AGENTS.md"):
            policy = install_apps.charter_tree(ROOT, lead_path=lead)["policies/evidence.md"]
            self.assertNotIn("`python scripts/check_evidence.py ", policy)
            helper = install_apps.charter_commands("python scripts/check_evidence.py", ROOT).splitlines()[0]
            for action in ("snapshot", "receipt"):
                self.assertIn(f"{helper} {action}", policy)

    @unittest.skipUnless(shutil.which("sh"), "POSIX shell needed to check literal example argv")
    def test_posix_charter_commands_keep_literal_paths_without_running_helpers(self):
        for root, interpreter in (
            ("/synthetic/Tinker ordinary space", "/synthetic/python interpreter"),
            ("/synthetic/Tinker $TINKER_LITERAL_CHECK", "/synthetic/python $TINKER_LITERAL_CHECK"),
            ("/synthetic/Tinker '$TINKER_LITERAL_CHECK'!", "/synthetic/python3"),
            ('/synthetic/Tinker "literal quote"', '/synthetic/python "quoted"'),
            (r"/synthetic/Tinker\$TINKER_LITERAL_CHECK", r"/synthetic/python\q27"),
            ("/synthetic/python scripts/graphify_project.py", "/synthetic/python scripts/copy/python"),
            ("/synthetic/literal ~/.tinker", "/synthetic/python'!literal"),
        ):
            for helper in ("graphify_project.py", "check_evidence.py"):
                with self.subTest(root=root, interpreter=interpreter, helper=helper):
                    rendered = install_apps.charter_commands(
                        f"python scripts/{helper} <argument>", PurePosixPath(root),
                        python=interpreter, instance="personal", windows=False)
                    prefix = rendered.split(" <argument>", 1)[0]
                    # Parse the rendered prefix as data, replacing execution
                    # with a shell builtin to print its argv. No helper runs.
                    parsed = subprocess.run([shutil.which("sh"), "-c", 'set -- ' + prefix + '; printf "%s\\n" "$@"'],
                                            env=dict(os.environ, TINKER_LITERAL_CHECK="wrong"),
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(parsed.returncode, 0, parsed.stderr)
                    self.assertEqual(parsed.stdout.splitlines(),
                                     [interpreter, f"{root}/scripts/{helper}"])
        ordinary = install_apps.charter_commands("python scripts/graphify_project.py <arg>",
                                                  PurePosixPath("/synthetic/Tinker space"),
                                                  python="/usr/bin/python3", windows=False)
        self.assertEqual(ordinary, '/usr/bin/python3 "/synthetic/Tinker space/scripts/graphify_project.py" <arg>')
        control = install_apps.charter_commands("python scripts/check_evidence.py snapshot",
                                                  PurePosixPath("/synthetic/Tinker\nline"),
                                                  python="/synthetic/python\tcontrol", windows=False)
        self.assertEqual(control.splitlines()[0],
                         "<literal-tinker-python> <literal-tinker-script:check_evidence.py> snapshot")
        self.assertIn("~/.tinker/config.json", control)
        self.assertEqual(install_apps.charter_commands('python "<root>/scripts/tinker_runtime.py" status',
                                                       PurePosixPath("/synthetic"), python="/usr/bin/python3", windows=False),
                         '/usr/bin/python3 "<root>/scripts/tinker_runtime.py" status')

    def test_shared_windows_command_examples_do_not_guess_special_shell_quoting(self):
        template = "python scripts/check_evidence.py snapshot"
        safe = PureWindowsPath("C:/Program Files/Tinker's checkout")
        self.assertEqual(install_apps.charter_commands(template, safe, python="C:/Python/python.exe", windows=True),
                         'python "C:/Program Files/Tinker\'s checkout/scripts/check_evidence.py" snapshot')
        for component in ("Tinker $ROOT", "Tinker %ROOT%", "Tinker !ROOT!", "Tinker `literal",
                          "Tinker \u201cliteral\u201d"):
            with self.subTest(component=component):
                root = PureWindowsPath("C:/synthetic") / component
                rendered = install_apps.charter_commands(template, root, python="C:/Python/python.exe",
                                                          instance="personal", windows=True)
                self.assertEqual(rendered.splitlines()[0],
                                 "python <literal-tinker-script:check_evidence.py> snapshot")
                self.assertNotIn(root.as_posix(), rendered)
                self.assertIn("~/.tinker-personal/config.json", rendered)
                self.assertIn("not commands to run unchanged", rendered)

    def test_actual_charter_renderer_handles_inline_markdown_and_named_instance_paths(self):
        root = (Path("C:/synthetic") if os.name == "nt" else Path("/synthetic")) / "Tinker `literal"
        sources = {
            root / ".agents/skills/tinker-graphify/SKILL.md": "python scripts/graphify_project.py <arg>\n",
            root / "policies/evidence.md": "`python scripts/check_evidence.py snapshot`\n",
            root / "policies/workspace.md": "python scripts/graphify_project.py <arg> --action recommend\n",
            root / ".agents/skills/tinker-investigate/SKILL.md": "`python scripts/filter_test_log.py`\n",
            root / "policies/engineering-skills.md": "`python scripts/install_apps.py --skills`\n",
            root / "policies/frontend-design.md": "`python scripts/install_apps.py --skills`\n",
            root / "templates/routines.md": 'Run `python "<root>/scripts/tinker_runtime.py"` in front.\n',
            root / ".agents/skills/tinker/SKILL.md": 'Run `python "<root>/scripts/tinker_runtime.py"` `status`.\n'
                                                    "Read `~/.tinker/config.json`.\n",
        }
        def read(path, *args, **kwargs):
            return sources[path]
        with mock.patch.object(install_apps.tinker_runtime, "charter_files", return_value=list(sources)), \
             mock.patch.object(Path, "read_text", read):
            for instance in ("", "personal"):
                with self.subTest(instance=instance):
                    tree = install_apps.charter_tree(root, instance=instance,
                                                      python="/synthetic/python`literal")
                    home = "~/.tinker" + ("-" + instance if instance else "") + "/config.json"
                    for rel, helper in (("skills/tinker-graphify/SKILL.md", "graphify_project.py"),
                                        ("policies/evidence.md", "check_evidence.py"),
                                        ("policies/workspace.md", "graphify_project.py")):
                        body = tree[rel]
                        self.assertIn(f"<literal-tinker-script:{helper}>", body.splitlines()[0])
                        self.assertNotIn(root.as_posix(), body)
                        self.assertIn(home, body)
                        self.assertIn("current shell's quoting rules", body)
                        if os.name != "nt":
                            self.assertIn("<literal-tinker-python>", body.splitlines()[0])
                    front = tree["skills/tinker/SKILL.md"]
                    exe = "python" if os.name == "nt" else "<literal-tinker-python>"
                    suffix = " --instance personal" if instance else ""
                    self.assertIn(f'`{exe} "<root>/scripts/tinker_runtime.py"{suffix}`', front)
                    self.assertIn(home, front)
                    if os.name != "nt":
                        self.assertIn("report blocked", front)
                        for rel in ("skills/tinker-investigate/SKILL.md", "policies/engineering-skills.md",
                                    "policies/frontend-design.md", "templates/routines.md"):
                            body = tree[rel]
                            self.assertIn("<literal-tinker-python>", body.splitlines()[0])
                            self.assertIn(home, body)
                            self.assertIn("report blocked", body)

    def test_charter_renderer_does_not_rewrite_inserted_link_or_checkout_path_text(self):
        root = (Path("C:/synthetic") if os.name == "nt" else Path("/synthetic")) / "literal ~/.tinker" / "python scripts"
        source = root / "AGENTS.md"
        text = "[guide](docs/providers.md)\npython scripts/check_evidence.py snapshot\n"
        with mock.patch.object(install_apps.tinker_runtime, "charter_files", return_value=[source]), \
             mock.patch.object(Path, "read_text", return_value=text), \
             mock.patch.object(Path, "resolve", lambda path: path):
            tree = install_apps.charter_tree(root, instance="personal", python="/usr/bin/python3")
        body = tree["AGENTS.md"]
        self.assertIn(f"]({(root / 'docs/providers.md').as_posix()})", body)
        self.assertIn(f'"{(root / "scripts/check_evidence.py").as_posix()}"', body)
        self.assertNotIn("literal ~/.tinker-personal", body)


class RenderTests(InstallCase):
    def test_install_renders_every_app(self):
        self.assertEqual(self.install(skip_cli=True), 0, "\n".join(self.lines))
        pending = self.steps("Pending")  # skipped registration is visible, never reported as done
        self.assertEqual(sorted(line.split()[0] for line in pending), ["claude", "codex"], "\n".join(self.lines))
        state = self.home / ".tinker"
        self.assertEqual((state / "runtime" / "tinker_runtime.py").read_bytes(), (ROOT / "scripts" / "tinker_runtime.py").read_bytes())
        bundle = state / "plugin"
        for rel in (install_apps.MARKER_FILE, "AGENTS.md", "skills/tinker/SKILL.md", "agents/reviewer.md",
                    ".claude-plugin/plugin.json", ".claude-plugin/marketplace.json", "plugin.json",
                    ".agents/plugins/marketplace.json", "hooks/claude.json", "hooks/codex.json"):
            self.assertTrue((bundle / rel).is_file(), rel)
        manifest = json.loads((bundle / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        codex_manifest = json.loads((bundle / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], codex_manifest["version"])
        self.assertEqual(codex_manifest["extensions"]["com.openai"]["hooks"], "./hooks/codex.json")
        reviewer = (bundle / "agents" / "reviewer.md").read_text(encoding="utf-8")
        self.assertIn("tools: Read, Grep, Glob\n", reviewer)
        self.assertNotRegex(reviewer, r"(?m)^(memory|hooks|mcpServers|permissionMode):")
        self.assertIn(bundle.as_posix(), reviewer)
        explorer = (bundle / "agents" / "explorer.md").read_text(encoding="utf-8")
        self.assertIn("model: haiku\neffort: low\n", explorer)  # the light tier's cost hint, Claude only
        self.assertNotIn("AGENTS.md", explorer)  # and a charter-only brief,
        self.assertIn("omitClaudeMd: true\n", explorer)  # without the CLAUDE.md that would import the Lead charter
        self.assertIn("model: opus\n", reviewer)  # a helper never inherits a Fable chat's model
        agents = sorted((self.home / ".codex" / "agents").glob("tinker-*.toml"))
        self.assertEqual(len(agents), 4)
        import tomllib
        for path in agents:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            reader = data["sandbox_mode"] == "read-only"
            self.assertEqual(data.get("features"), {"shell_tool": False} if reader else None, path.name)
            self.assertEqual(data["agents"], {"enabled": False})
        if "antigravity" in APPS:
            plugin = self.home / ".gemini" / "config" / "plugins" / "tinker"
            self.assertTrue((plugin / "rules" / "AGENTS.md").is_file())
            self.assertFalse((plugin / "AGENTS.md").exists())
            self.assertEqual(len(list((plugin / "agents").glob("tinker-*.md"))), 4)
        config = json.loads((state / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["root"], str(ROOT))
        record = json.loads((state / "apps.json").read_text(encoding="utf-8"))
        self.assertEqual(set(record["apps"]), set(APPS))
        for path, digest in record["files"].items():
            self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(), digest, path)

    @unittest.skipUnless(shutil.which("pwsh") and shutil.which("cmd") if os.name == "nt" else shutil.which("sh"),
                         "needs the shells the apps run hooks through")
    def test_rendered_hook_commands_pass_their_shell_self_test(self):
        self.install(skip_cli=True)
        checked = self.steps("Checked")
        self.assertEqual(len(checked), len(APPS), "\n".join(self.lines))

    def test_rendered_skills_run_scripts_on_the_hook_interpreter_off_windows(self):
        brew = "/opt/homebrew/opt/python@3.12/bin/python3.12"  # where Homebrew keeps it on macOS
        self.assertTrue(install_apps.SAFE_PATH.match(brew), "Antigravity must accept Homebrew's interpreter")
        tree = install_apps.charter_tree(ROOT, python=brew)
        skill = tree["skills/tinker/SKILL.md"]
        if os.name == "nt":
            self.assertIn("`python scripts/reload.py", skill)
        else:
            self.assertIn(f"`{brew} scripts/reload.py", skill)
            self.assertIn(f'`{brew} "', skill)
            for text in tree.values():
                self.assertNotRegex(text, r"(?<![\w.-])python (?=scripts/|\")")

    def test_older_python_is_refused_with_a_way_out(self):
        # The python3 that comes with macOS is often 3.9; the installer stops before anything runs on it.
        code = ("import runpy, sys; sys.version_info = (3, 9, 6, 'final', 0); "
                f"runpy.run_path({str(ROOT / 'scripts' / 'install_apps.py')!r}, run_name='__main__')")
        result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Python 3.11 or newer", result.stderr)
        self.assertIn("python.org, Homebrew or uv", result.stderr)

    def test_hook_command_forms(self):
        runtime = self.home / ".tinker" / "runtime" / "tinker_runtime.py"
        claude = install_apps.claude_hooks(PYTHON, runtime)["hooks"]
        pre = claude["PreToolUse"][0]
        for name in ("Bash", "PowerShell", "Write", "NotebookEdit", "mcp__scheduled-tasks__update_scheduled_task",
                     "mcp__plugin_acme_scheduled-tasks__create_scheduled_task"):
            self.assertTrue(re.search(pre["matcher"], name), name)
        for name in ("TodoWrite", "BashOutput", "mcp__x__Edit", "Read", "mcp__plugin_acme_other__create_scheduled_task",
                     "mcp__scheduled-tasks__list_scheduled_tasks"):
            self.assertFalse(re.search(pre["matcher"], name), name)
        gated = install_apps.antigravity_hooks("/usr/bin/python3", runtime)["tinker"]["PreToolUse"][0]["matcher"]
        for name in ("run_command", "write_to_file", "write_file", "edit_file", "schedule"):
            self.assertTrue(re.search(gated, name), name)
        self.assertFalse(re.search(gated, "list_schedules"))
        self.assertEqual(pre["hooks"][0]["args"][:2], ["-I", "-S"])
        self.assertEqual(claude["SessionStart"][0]["matcher"], "startup|resume|clear|compact|fork")
        post = claude["PostToolUse"][0]
        self.assertEqual(post["matcher"], "Bash|PowerShell")
        self.assertEqual(post["hooks"][0]["args"][-3:], ["post-tool", "--host", "claude"])
        codex = install_apps.codex_hooks(PYTHON, runtime)["hooks"]
        self.assertNotIn("PostToolUse", codex)
        windows = codex["PreToolUse"][0]["hooks"][0]["commandWindows"]
        self.assertTrue(windows.startswith('& "') and windows.endswith("; exit $LASTEXITCODE"))
        self.assertLessEqual(codex["SessionEnd"][0]["hooks"][0]["timeout"], 3)
        antigravity = install_apps.antigravity_hooks("/usr/bin/python3", runtime)["tinker"]
        for handler in (antigravity["PreToolUse"][0]["hooks"][0], antigravity["PreInvocation"][0], antigravity["Stop"][0]):
            self.assertNotIn('"', handler["command"])
        with self.assertRaises(ValueError):
            install_apps.antigravity_hooks("C:/Program Files/Python/python.exe", runtime)
        with self.assertRaises(ValueError):
            install_apps.antigravity_hooks("/usr/bin/python3", Path("C:/Users/John Smith/.tinker/runtime/tinker_runtime.py"))

    def test_native_hook_status_messages_are_presentation_only(self):
        # No actual host invocation. Both default and named instances retain the
        # exact event set, matcher, timeout, commands and arguments.
        python = "/synthetic/python3"
        runtime = Path("/synthetic/tinker_runtime.py")
        shared = (
            ("UserPromptSubmit", "prompt-submit", 10, None, "Tinker: Preparing task"),
            ("Stop", "stop", 10, None, "Tinker: Recording turn status"),
        )
        for instance in ("", "personal"):
            for host, builder, spec in (
                ("claude", install_apps.claude_hooks, shared + (
                    ("SessionStart", "session-start", 10, "startup|resume|clear|compact|fork",
                     "Tinker: Calibrating workspace"),
                    ("PreToolUse", "pre-tool", 10, install_apps.CLAUDE_MATCHER, "Tinker: Checking tool policy"),
                    ("PostToolUse", "post-tool", 30, "Bash|PowerShell", "Tinker: Inspecting tool output"),
                    ("SessionEnd", "session-end", 5, None, "Tinker: Closing workshop"),
                )),
                ("codex", install_apps.codex_hooks, shared + (
                    ("SessionStart", "session-start", 10, "startup|resume|clear|compact",
                     "Tinker: Calibrating workspace"),
                    ("PreToolUse", "pre-tool", 10, install_apps.CODEX_MATCHER, "Tinker: Checking tool policy"),
                    ("SessionEnd", "session-end", 3, None, "Tinker: Closing workshop"),
                )),
            ):
                with self.subTest(host=host, instance=instance):
                    expected = {}
                    for native, event, timeout, matcher, message in spec:
                        command = install_apps.hook_commands(python, runtime, event, host, instance)
                        self.assertNotIn("statusMessage", command)
                        entry = {"hooks": [dict(command, timeout=timeout, statusMessage=message)]}
                        if matcher:
                            entry["matcher"] = matcher
                        expected[native] = [entry]
                    self.assertEqual(builder(python, runtime, instance), {"hooks": expected})
            with self.subTest(host="antigravity", instance=instance):
                def handler(event):
                    return dict(install_apps.hook_commands(python, runtime, event, "antigravity", instance),
                                timeout=10)
                folder = "tinker" + (f"-{instance}" if instance else "")
                self.assertEqual(install_apps.antigravity_hooks(python, runtime, instance),
                                 {folder: {"enabled": True,
                                           "PreToolUse": [{"matcher": install_apps.ANTIGRAVITY_MATCHER,
                                                           "hooks": [handler("pre-tool")]}],
                                           "PreInvocation": [handler("session-start")],
                                           "Stop": [handler("stop")]}})

    def test_reinstall_keeps_hook_commands_stable(self):
        with mock.patch.object(install_apps.time, "strftime", return_value="20260101000000"):
            self.install(skip_cli=True)
        first = (self.home / ".tinker" / "plugin" / "hooks" / "codex.json").read_bytes()
        with mock.patch.object(install_apps.time, "strftime", return_value="20260102000000"):
            self.install(skip_cli=True)
        bundle = self.home / ".tinker" / "plugin"
        self.assertEqual((bundle / "hooks" / "codex.json").read_bytes(), first)
        self.assertEqual(json.loads((bundle / "plugin.json").read_text(encoding="utf-8"))["version"], "0.3.20260102000000")

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.install(dry_run=True), 0)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertTrue(self.steps("Would render"))
        self.assertTrue(self.steps("Would run"))


class OwnershipTests(InstallCase):
    def test_user_files_and_folders_are_never_overwritten(self):
        mine = self.home / ".codex" / "agents" / "tinker-reviewer.toml"
        mine.parent.mkdir(parents=True)
        mine.write_text("# the user's own agent\n", encoding="utf-8")
        foreign = self.home / ".gemini" / "config" / "plugins" / "tinker"
        foreign.mkdir(parents=True)
        (foreign / "notes.md").write_text("user notes\n", encoding="utf-8")
        self.assertEqual(self.install(skip_cli=True), 1)
        self.assertEqual(mine.read_text(encoding="utf-8"), "# the user's own agent\n")
        self.assertEqual((foreign / "notes.md").read_text(encoding="utf-8"), "user notes\n")
        self.assertTrue(self.steps("Kept") and self.steps("Refused"))
        record = json.loads((self.home / ".tinker" / "apps.json").read_text(encoding="utf-8"))
        self.assertNotIn(str(mine), record["apps"]["codex"]["agents"])
        self.assertNotIn("antigravity", record["apps"])

    def test_apps_with_another_tinker_enabled_are_refused(self):
        # Another installation may use this very plugin id and folder; only these records make them ours.
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"tinker@tinker-local": True}}))
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "config.toml").write_text('[plugins."tinker@tinker-local"]\nenabled = true\n')
        (self.home / ".gemini" / "config" / "plugins" / "tinker").mkdir(parents=True)
        self.assertEqual(self.install(skip_cli=True), 1)
        self.assertEqual(len(self.steps("Refused")), 3)
        self.assertFalse((self.home / ".tinker" / "runtime").exists())
        self.lines.clear()
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"tinker@tinker-local": False}}))
        (self.home / ".codex" / "config.toml").write_text('[plugins."tinker@tinker-local"]\nenabled = false\n')
        (self.home / ".gemini" / "config" / "config.json").write_text(json.dumps({"plugins": {"tinker": {"enabled": False}}}))
        self.assertEqual(self.install(skip_cli=True), 0, "\n".join(self.lines))
        self.lines.clear()
        (self.home / ".claude" / "settings.json").write_text(json.dumps(
            {"enabledPlugins": {install_apps.PLUGIN_ID: True, "tinker@elsewhere": True}}))
        self.assertEqual(self.installer(skip_cli=True).install(["claude"]), 1)
        self.assertTrue(any("another Tinker" in line for line in self.steps("Refused")), "\n".join(self.lines))

    def test_uninstall_keeps_apps_that_still_list_the_plugin(self):
        self.install(skip_cli=True)
        (self.home / ".claude").mkdir(exist_ok=True)
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {install_apps.PLUGIN_ID: True}}))
        (self.home / ".codex" / "config.toml").write_text(f'[plugins."{install_apps.PLUGIN_ID}"]\nenabled = true\n')
        self.lines.clear()
        self.installer(skip_cli=True).uninstall(list(APPS))
        state = self.home / ".tinker"
        self.assertTrue((state / "runtime" / "tinker_runtime.py").is_file())
        self.assertTrue((state / "plugin").is_dir())
        self.assertFalse((self.home / ".gemini" / "config" / "plugins" / "tinker").exists())
        record = json.loads((state / "apps.json").read_text(encoding="utf-8"))
        self.assertEqual(set(record["apps"]), {"claude", "codex"})

    def test_uninstall_finishes_when_the_apps_no_longer_list_the_plugin(self):
        self.install(skip_cli=True)
        self.lines.clear()
        self.assertEqual(self.installer(skip_cli=True).uninstall(list(APPS)), 0, "\n".join(self.lines))
        state = self.home / ".tinker"
        self.assertFalse((state / "plugin").exists())
        self.assertTrue((state / "runtime" / "tinker_runtime.py").is_file())  # open chats may still run it
        record = self.record()  # kept as the runtime's ownership evidence, so a reinstall recognises it
        self.assertEqual(record["apps"], {})
        self.assertEqual(set(record["files"]), {str(state / "runtime" / "tinker_runtime.py")})
        self.lines.clear()
        self.assertEqual(self.install(skip_cli=True), 0, "\n".join(self.lines))

    def test_failed_claude_registration_is_reported(self):
        self.fake_cli(exit_code=1)
        self.assertEqual(self.install(apps=("claude",)), 1)
        self.assertTrue(any("not registered" in line for line in self.steps("Failed")), "\n".join(self.lines))
        self.assertFalse(self.steps("Next"))

    def test_cli_success_without_registration_is_not_activation(self):
        log = self.fake_cli()
        (log.parent / "fake_cli.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
        self.assertEqual(self.install(apps=("codex",)), 1, "\n".join(self.lines))
        record = self.record()["apps"]["codex"]
        self.assertEqual(record["registration"], "disabled")
        self.assertIsNone(record.get("activated"))
        self.assertTrue(record["recovery"])
        self.assertFalse(self.steps("Next"))
        self.assertTrue((self.home / ".tinker" / "plugin").is_dir())

    def test_uninstall_cli_success_without_removal_preserves_files(self):
        log = self.fake_cli()
        self.assertEqual(self.install(apps=("codex",)), 0, "\n".join(self.lines))
        (log.parent / "fake_cli.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
        self.lines.clear()
        self.assertEqual(self.installer().uninstall(["codex"]), 1, "\n".join(self.lines))
        self.assertIn("codex", self.record()["apps"])
        self.assertTrue((self.home / ".tinker" / "plugin").is_dir())
        self.assertTrue((self.home / ".codex" / "agents" / "tinker-engineer.toml").is_file())

    def test_config_root_override_does_not_run_host_or_write_files(self):
        log = self.fake_cli()
        other = self.tmp / "other-config"
        other.mkdir()
        for app, variable in (("codex", "CODEX_HOME"), ("claude", "CLAUDE_CONFIG_DIR")):
            with self.subTest(app=app), mock.patch.dict(os.environ, {variable: str(other)}):
                self.assertEqual(self.install(apps=(app,)), 1, "\n".join(self.lines))
                self.assertFalse(log.exists())
                self.assertFalse((self.home / ".tinker").exists())
                self.assertEqual(list(other.iterdir()), [])

    def test_config_root_override_refuses_uninstall_without_changing_records(self):
        log = self.fake_cli()
        self.assertEqual(self.install(apps=("codex",)), 0, "\n".join(self.lines))
        records = self.home / ".tinker" / "apps.json"
        before = records.read_bytes()
        log.write_text("")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.tmp / "other-config")}):
            self.assertEqual(self.installer().uninstall(["codex"]), 1)
        self.assertEqual(records.read_bytes(), before)
        self.assertEqual(log.read_text(), "")
        self.assertTrue((self.home / ".tinker" / "plugin").is_dir())

    def test_matching_config_root_is_allowed(self):
        self.fake_cli()
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}):
            self.assertEqual(self.install(apps=("codex",)), 0, "\n".join(self.lines))
            self.assertEqual(self.record()["apps"]["codex"]["registration"], "enabled")

    def test_install_and_uninstall_through_the_app_clis(self):
        log = self.fake_cli()
        self.assertEqual(self.install(), 0, "\n".join(self.lines))
        calls = log.read_text().splitlines()
        self.assertIn(f"claude plugin install {install_apps.PLUGIN_ID} --scope user", [c.strip() for c in calls])
        self.assertIn(f"codex plugin add {install_apps.PLUGIN_ID}", [c.strip() for c in calls])
        edited = self.home / ".codex" / "agents" / "tinker-engineer.toml"
        edited.write_text(edited.read_text(encoding="utf-8") + "# user edit\n", encoding="utf-8")
        self.lines.clear()
        self.installer().uninstall(list(APPS))
        state = self.home / ".tinker"
        self.assertTrue((state / "runtime" / "tinker_runtime.py").exists())
        self.assertTrue(any("restart open" in line for line in self.steps("Kept")))
        self.assertFalse((state / "plugin").exists())
        self.assertEqual(self.record()["apps"], {})
        self.assertFalse((state / "config.json").exists())
        self.assertTrue(edited.is_file())
        self.assertEqual(list((self.home / ".codex" / "agents").glob("tinker-*.toml")), [edited])
        self.assertIn(f"claude plugin uninstall {install_apps.PLUGIN_ID} --scope user",
                      [c.strip() for c in log.read_text().splitlines()])

    def test_reinstall_leaves_disabled_six_hour_and_daily_checks_untouched(self):
        for existing in (0, 6, 24):
            task = [existing]
            def replace(root, hours, remove, dry_run):
                task[0] = 0 if remove else hours
            with mock.patch.object(install_apps.Installer, "install", return_value=0), \
                    mock.patch.object(install_apps.tinker_update, "installations", return_value=[{}]), \
                    mock.patch.object(install_apps.tinker_update, "schedule", side_effect=replace):
                self.assertEqual(install_apps.main(["--keep-schedule", "--home", str(self.home)]), 0)
                self.assertEqual(task, [existing])

    def test_skill_install_records_only_successful_hosts_in_named_instance(self):
        state = self.home / ".tinker-personal"
        state.mkdir()
        (state / "apps.json").write_text(json.dumps({"files": {}, "apps": {"codex": {}, "claude": {}}}))
        installer = self.installer(instance="personal")
        with mock.patch.object(installer, "cli"):
            self.assertEqual(installer.skills(["codex"]), 0)
        self.assertEqual(json.loads((state / "skills.json").read_text())["apps"], ["codex"])
        self.assertFalse((self.home / ".tinker").exists())

    def test_skipped_skills_do_not_report_success_or_enroll(self):
        state = self.home / ".tinker-personal"
        state.mkdir()
        (state / "apps.json").write_text(json.dumps({"files": {}, "apps": {"codex": {}}}))
        with mock.patch.object(install_apps.shutil, "which", return_value=None):
            self.assertNotEqual(self.installer(instance="personal").skills(["codex"]), 0)
        self.assertFalse((state / "skills.json").exists())
        self.assertNotEqual(self.installer(instance="personal", skip_cli=True).skills(["codex"]), 0)
        self.assertFalse((state / "skills.json").exists())
        self.assertEqual(self.installer(instance="personal", dry_run=True).skills(["codex"]), 0)
        self.assertFalse((state / "skills.json").exists())

    def test_skills_install_at_user_level_through_npx_without_telemetry(self):
        log = self.fake_cli()
        self.assertEqual(self.installer().skills(["claude", "codex"]), 0, "\n".join(self.lines))
        skills = f"npx --yes {install_apps.SKILLS_CLI} add {{}} --global --skill {{}} --yes --json --agent claude-code codex DO_NOT_TRACK=1"
        self.assertEqual([c.strip() for c in log.read_text().splitlines()], [
            *(skills.format(source, skill) for source, skill in install_apps.SKILL_SOURCES),
            f"npx --yes {install_apps.IMPECCABLE_CLI} install --global --no-hooks --yes --providers=claude,codex DO_NOT_TRACK=1"])
        self.assertFalse((self.home / ".tinker").exists())
        with contextlib.redirect_stdout(io.StringIO()) as out:  # the old flag still works
            self.assertEqual(install_apps.main(["--design-skills", "--dry-run", "--home", str(self.home)]), 0)
        self.assertIn("sharp-edges", out.getvalue())

    def test_skill_sources_are_pinned_commits_that_match_the_reviewed_lock(self):
        lock = json.loads((ROOT / "skills-lock.json").read_text(encoding="utf-8"))["skills"]
        locked = {f"{entry['source']}#{entry['ref']}" for entry in lock.values()}
        for source, skill in install_apps.SKILL_SOURCES:
            self.assertRegex(source, r"^[\w.-]+/[\w.-]+#[0-9a-f]{40}$")  # request a full commit; CLI reports checked separately
            self.assertIn(source, locked)
            if skill != "*":
                self.assertEqual(f"{lock[skill]['source']}#{lock[skill]['ref']}", source)
        self.assertEqual(locked, {source for source, _ in install_apps.SKILL_SOURCES})
        # the engineering policy's pinned skills install for every app, not only by hand for Claude
        named = {skill for _, skill in install_apps.SKILL_SOURCES}
        self.assertLessEqual({"security-and-hardening", "deprecation-and-migration", "sharp-edges"}, named)
        self.assertRegex(install_apps.SKILLS_CLI, r"^skills@\d+\.\d+\.\d+$")
        self.assertRegex(install_apps.IMPECCABLE_CLI, r"^impeccable@\d+\.\d+\.\d+$")  # their files are the CLIs', never recorded as Tinker's


class SkillReportTests(InstallCase):
    def run_report(self, change=None, source_index=0, apps=("claude", "codex")):
        self.lines.clear()
        lock = json.loads((ROOT / "skills-lock.json").read_text(encoding="utf-8"))["skills"]
        installer = self.installer()
        installer.apps = {app: {} for app in apps}
        changed_source = install_apps.SKILL_SOURCES[source_index][0]
        changed_skill = install_apps.SKILL_SOURCES[source_index][1]
        requested = []

        def run(args, **kwargs):
            requested.append(args)
            if args[3] != "add":
                self.assertIn(install_apps.IMPECCABLE_CLI, args)
                return subprocess.CompletedProcess(args, 0, "CLI returned normally", "")
            source, selector = args[4], args[args.index("--skill") + 1]
            # v1.7.6 add.ts uses targetDisplayName, not the CLI alias.
            display_names = {"claude-code": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
            agents = [display_names[alias] for alias in args[args.index("--agent") + 1:]]
            rows = [
                {"name": name, "status": "installed", "scope": "global", "source": item["source"],
                 "ref": item["ref"], "hash": item["computedHash"], "agents": agents}
                for name, item in lock.items()
                if f"{item['source']}#{item['ref']}" == source and selector in ("*", name)
            ]
            if change and (source, selector) == (changed_source, changed_skill):
                code, stdout = change(rows)
            else:
                code, stdout = 0, json.dumps(rows)
            return subprocess.CompletedProcess(args, code, stdout, "")

        with mock.patch.object(install_apps.shutil, "which", return_value="fixture-npx"), \
             mock.patch.object(install_apps.subprocess, "run", side_effect=run), \
             mock.patch.object(install_apps.tinker_update, "enroll") as enroll:
            code = installer.skills(list(apps))
        return code, enroll.call_args_list, requested, "\n".join(self.lines)

    def test_incomplete_or_invalid_skill_reports_do_not_record_success(self):
        def replace_field(key, value):
            return lambda rows: (0, json.dumps([{**rows[0], key: value}, *rows[1:]]))

        def missing_hash(rows):
            del rows[0]["hash"]
            return 0, json.dumps(rows)

        cases = {
            "non-JSON": (0, lambda rows: (0, "Done!")),
            "invalid shape": (0, lambda rows: (0, json.dumps(rows[0]))),
            "empty report": (0, lambda rows: (0, "[]")),
            "missing wildcard result": (0, lambda rows: (0, json.dumps(rows[1:]))),
            "missing named result": (2, lambda rows: (0, "[]")),
            "duplicate result": (0, lambda rows: (0, json.dumps([*rows, rows[0]]))),
            "unexpected skill": (0, lambda rows: (0, json.dumps([*rows, {**rows[0], "name": "unreviewed"}]))),
            "failed skill": (0, replace_field("status", "failed")),
            "skipped skill": (0, replace_field("status", "skipped")),
            "skipped agent": (0, replace_field("agents", ["Codex"])),
            "duplicate agent": (0, replace_field("agents", ["Codex", "Codex"])),
            "unexpected agent": (0, replace_field("agents", ["Codex", "Antigravity"])),
            "CLI aliases instead of display names": (0, replace_field("agents", ["claude-code", "codex"])),
            "mixed CLI alias and display name": (0, replace_field("agents", ["Claude Code", "codex"])),
            "wrong source": (0, replace_field("source", "fixture/other")),
            "wrong ref": (0, replace_field("ref", "b" * 40)),
            "wrong scope": (0, replace_field("scope", "project")),
            "missing hash field": (0, missing_hash),
            "malformed hash": (0, replace_field("hash", "not-a-hash")),
            "duplicate key": (0, lambda rows: (0, json.dumps(rows).replace(
                '"status": "installed"', '"status": "failed", "status": "installed"', 1))),
            "nonzero exit": (0, lambda rows: (1, json.dumps(rows))),
        }
        for scenario, (source_index, change) in cases.items():
            with self.subTest(case=scenario):
                code, enrollment, _, output = self.run_report(change, source_index)
                self.assertNotEqual(code, 0, output)
                self.assertEqual(enrollment, [])
                self.assertIn("may already have written skill files", output)
                self.assertNotIn("Start a new chat", output)

    def test_reviewed_results_match_as_reports_not_independent_verification(self):
        code, enrollment, requested, output = self.run_report()
        self.assertEqual(code, 0, output)
        self.assertEqual(len(enrollment), 1)
        self.assertEqual(enrollment[0].args[-1], ["claude", "codex"])
        self.assertEqual(len(requested), len(install_apps.SKILL_SOURCES) + 1)
        for args in requested[:-1]:
            self.assertIn("--json", args)
        self.assertNotIn("--json", requested[-1])
        self.assertIn("Reported source hashes match the reviewed lock", output)
        self.assertIn("not an independent checkout or installed-file verification", output)
        self.assertIn("Impeccable checked by exit status only", output)

    def test_each_host_combination_uses_cli_aliases_and_accepts_reported_display_names(self):
        cases = (
            (("claude",), ["claude-code"]),
            (("codex",), ["codex"]),
            (("antigravity",), ["antigravity"]),
            (("claude", "codex"), ["claude-code", "codex"]),
            (("claude", "antigravity"), ["claude-code", "antigravity"]),
            (("codex", "antigravity"), ["codex", "antigravity"]),
            (("claude", "codex", "antigravity"), ["claude-code", "codex", "antigravity"]),
        )
        for apps, aliases in cases:
            with self.subTest(apps=apps):
                code, enrollment, requested, output = self.run_report(apps=apps)
                self.assertEqual(code, 0, output)
                self.assertEqual(len(enrollment), 1)
                self.assertEqual(enrollment[0].args[-1], list(apps))
                for args in requested[:-1]:
                    self.assertEqual(args[args.index("--agent") + 1:], aliases)
                self.assertIn("Reported source hashes match the reviewed lock", output)

    def test_correct_lf_checkout_or_unavailable_hash_reports_unverified_without_blocking_refresh_opt_in(self):
        def different_hashes(rows):
            for row in rows:
                if row["name"] == "ask-emil":
                    # Exact pinned LF folder hash; the reviewed lock has the CRLF hash.
                    row["hash"] = "31d6232d5d8f77dd59ac033bce933cdc165e5ebb977eca3efd69eb262ec7f37b"
                elif row["name"] == "animation-vocabulary":
                    row["hash"] = None  # upstream can report null when hashing fails
            return 0, json.dumps(rows)

        code, enrollment, _, output = self.run_report(different_hashes)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(enrollment), 1)
        self.assertIn("Content hash unverified for animation-vocabulary, ask-emil", output)
        self.assertIn("Lock hashes can differ with Git line endings", output)
        self.assertIn("enrollment only selects apps for future refresh", output)
        self.assertNotIn("Reported source hashes match the reviewed lock", output)
        self.assertIn("Review the installed skills before use", output)

    def test_bad_reviewed_lock_refused_before_any_skill_command(self):
        valid = json.loads((ROOT / "skills-lock.json").read_text(encoding="utf-8"))
        extra = {**valid, "skills": {**valid["skills"], "unexpected": valid["skills"]["ui-ux-pro-max"]}}
        for name, content in (("missing", None), ("bad JSON", "{"), ("uncovered lock entry", json.dumps(extra))):
            with self.subTest(case=name):
                self.lines.clear()
                installer = self.installer()
                real_read = Path.read_text

                def read(path, *args, **kwargs):
                    if path == ROOT / "skills-lock.json":
                        if content is None:
                            raise FileNotFoundError("fixture")
                        return content
                    return real_read(path, *args, **kwargs)

                with mock.patch.object(Path, "read_text", read), \
                     mock.patch.object(install_apps.shutil, "which", return_value="fixture-npx"), \
                     mock.patch.object(install_apps.subprocess, "run",
                                       return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                    self.assertNotEqual(installer.skills(["codex"]), 0)
                    run.assert_not_called()
                self.assertIn("Reviewed skills-lock.json is missing, invalid or differs", "\n".join(self.lines))


class ActivationTests(InstallCase):
    """Manifest-and-hash ownership, staged activation, partial registration and per-app revisions."""

    def bundle(self):
        return self.home / ".tinker" / "plugin"

    def tree(self, folder):
        return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    def failing_replace(self, error, nth=2):
        """Activation that raises `error` on its nth replacement inside the bundle."""
        real, seen = install_apps.replace, []

        def replace(source, target):
            if Path(target).is_relative_to(self.bundle()):
                seen.append(target)
                if len(seen) == nth:
                    raise error
            return real(source, target)
        return mock.patch.object(install_apps, "replace", replace)

    def versioned(self, stamp):
        return mock.patch.object(install_apps.time, "strftime", return_value=stamp)

    def assert_manifest_matches_disk(self):
        record = self.record()
        self.assertFalse(record.get("pending"))
        for path, digest in record["files"].items():
            self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(), digest, path)

    def test_foreign_runtime_and_config_are_never_replaced(self):
        for rel in ("runtime/tinker_runtime.py", "config.json"):
            with self.subTest(file=rel):
                shutil.rmtree(self.home / ".tinker", ignore_errors=True)
                target = self.home / ".tinker" / rel
                target.parent.mkdir(parents=True)
                target.write_text("the user's own file\n", encoding="utf-8")
                self.lines.clear()
                self.assertEqual(self.install(skip_cli=True), 1)
                self.assertEqual(target.read_text(encoding="utf-8"), "the user's own file\n")
                self.assertTrue(any(str(target) in line for line in self.steps("Refused")), "\n".join(self.lines))
                self.assertFalse(self.bundle().exists())

    def test_another_installations_home_is_never_rewritten(self):
        # Another Tinker installation can share this home (same product name): its records are not ours.
        state = self.home / ".tinker"
        theirs = {state / "apps.json": json.dumps({"Claude": {"plugin": "tinker", "version": "1.0"}}),
                  state / "config.json": json.dumps({"root": "C:/elsewhere", "team": "core"}),
                  state / "plugin" / ".claude-plugin" / "plugin.json": json.dumps({"name": "tinker"})}
        for path, text in theirs.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        for run in ("install", "uninstall"):
            with self.subTest(run=run):
                self.lines.clear()
                installer = self.installer(skip_cli=True)
                self.assertEqual(getattr(installer, run)(list(APPS)), 1)
                refused = [line for line in self.steps("Refused") if "apps.json" in line]
                self.assertTrue(refused, "\n".join(self.lines))
                self.assertIn("another Tinker installation", refused[0])
                self.assertIn("project mode", refused[0])
                self.assertEqual({p: p.read_text(encoding="utf-8") for p in theirs}, theirs)
                self.assertFalse((state / "runtime").exists())

    def test_dry_run_reports_conflicts_and_writes_nothing(self):
        target = self.home / ".tinker" / "runtime" / "tinker_runtime.py"
        target.parent.mkdir(parents=True)
        target.write_text("mine\n", encoding="utf-8")
        self.assertEqual(self.install(dry_run=True), 1)
        self.assertTrue(any(str(target) in line for line in self.steps("Refused")), "\n".join(self.lines))
        self.assertEqual([p for p in self.home.rglob("*") if p.is_file()], [target])

    def test_modified_owned_files_survive_update_and_uninstall(self):
        self.install(skip_cli=True)
        edited = self.bundle() / "AGENTS.md"
        edited.write_text(edited.read_text(encoding="utf-8") + "\nlocal note\n", encoding="utf-8")
        before = edited.read_bytes()
        self.lines.clear()
        self.assertEqual(self.install(skip_cli=True), 1)
        self.assertEqual(edited.read_bytes(), before)
        self.assertTrue(any("AGENTS.md" in line for line in self.steps("Refused")), "\n".join(self.lines))
        self.lines.clear()
        self.installer(skip_cli=True).uninstall(list(APPS))
        self.assertEqual(edited.read_bytes(), before)

    def test_extra_files_in_rendered_folders_survive_update_and_uninstall(self):
        self.install(skip_cli=True)
        folders = [self.bundle()]
        if "antigravity" in APPS:
            folders.append(self.home / ".gemini" / "config" / "plugins" / "tinker")
        for folder in folders:
            (folder / "skills" / "my-notes.md").write_bytes(b"mine\n")
        self.lines.clear()
        self.assertEqual(self.install(skip_cli=True), 0, "\n".join(self.lines))
        self.lines.clear()
        self.assertEqual(self.installer(skip_cli=True).uninstall(list(APPS)), 0, "\n".join(self.lines))
        for folder in folders:  # everything Tinker wrote is gone; the user's file and its folder stay
            self.assertEqual(self.tree(folder), {"skills/my-notes.md": b"mine\n"})

    def test_a_failed_activation_restores_the_previous_files(self):
        with self.versioned("20260101000000"):
            self.install(skip_cli=True)
        before = self.tree(self.bundle())
        self.lines.clear()
        with self.versioned("20260102000000"), self.failing_replace(PermissionError("simulated lock")):
            self.assertEqual(self.install(skip_cli=True), 1)
        self.assertEqual(self.tree(self.bundle()), before)
        self.assertTrue(any("restored" in line for line in self.steps("Failed")), "\n".join(self.lines))
        self.assert_manifest_matches_disk()
        for app in ("claude", "codex"):  # registering now would load the restored, older bundle
            recovery = self.record()["apps"][app]["recovery"]
            self.assertIn(f"--app {app}; same --home/--python", recovery)
            self.assertIn("from this checkout in your terminal", recovery)
        self.lines.clear()
        self.assertEqual(self.install(skip_cli=True), 0, "\n".join(self.lines))
        self.assert_manifest_matches_disk()

    def test_an_interrupted_activation_is_recovered_by_the_next_install(self):
        with self.versioned("20260101000000"):
            self.install(skip_cli=True)
        # Not an Exception, so no rollback runs: the files are left half-replaced, as by a killed process.
        with self.versioned("20260102000000"), self.failing_replace(KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.install(skip_cli=True)
        self.lines.clear()
        self.assertEqual(self.install(skip_cli=True), 0, "\n".join(self.lines))
        self.assert_manifest_matches_disk()

    def test_an_interrupted_then_failed_activation_is_still_recovered(self):
        with self.versioned("20260101000000"):
            self.install(skip_cli=True)
        with self.versioned("20260102000000"), self.failing_replace(KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.install(skip_cli=True)
        for nth in (1, 2):  # before and after the half-replaced file is replaced once more
            with self.subTest(nth=nth), self.versioned(f"2026010{2 + nth}000000"), \
                    self.failing_replace(PermissionError("simulated lock"), nth):
                self.lines.clear()
                self.assertEqual(self.install(skip_cli=True), 1, "\n".join(self.lines))
                self.assertFalse(self.steps("Refused"), "\n".join(self.lines))  # nothing mistaken for the user's
        self.lines.clear()
        self.assertEqual(self.install(skip_cli=True), 0, "\n".join(self.lines))
        self.assert_manifest_matches_disk()

    def test_a_file_changed_after_preflight_is_not_replaced(self):
        self.install(skip_cli=True)
        target = self.bundle() / "AGENTS.md"
        real = install_apps.Installer.stage

        def stage_then_edit(installer, files):
            staged = real(installer, files)
            if target in files:  # the user edits the file while the install is running
                target.write_bytes(b"edited during the install\n")
            return staged
        self.lines.clear()
        with self.versioned("20260201000000"), mock.patch.object(install_apps.Installer, "stage", stage_then_edit):
            self.assertEqual(self.install(skip_cli=True), 1)
        self.assertEqual(target.read_bytes(), b"edited during the install\n")

    def test_a_runtime_failing_a_registered_app_self_test_is_not_activated(self):
        root = self.copy_package()
        self.fake_cli()
        self.assertEqual(self.installer(root=root).install(list(APPS)), 0, "\n".join(self.lines))
        runtime = self.home / ".tinker" / "runtime" / "tinker_runtime.py"
        before = runtime.read_bytes()
        (root / "scripts" / "tinker_runtime.py").write_bytes(before + b"\n# a newer runtime\n")
        real = install_apps.Installer.self_test

        def failing(installer, app, handler):
            if app == "codex":
                installer.step(app, "Failed", "simulated self-test failure")
                return False
            return real(installer, app, handler)
        self.lines.clear()
        with mock.patch.object(install_apps.Installer, "self_test", failing):
            self.assertEqual(self.installer(root=root).install(["claude"]), 1)
        self.assertEqual(runtime.read_bytes(), before)  # Codex still runs the runtime it was tested with
        self.assertTrue(any("codex" in line for line in self.steps("Refused")), "\n".join(self.lines))

    @unittest.skipUnless("antigravity" in APPS, "Antigravity needs a path without spaces or ~")
    def test_apps_outside_the_run_are_self_tested_with_their_own_interpreter(self):
        self.assertEqual(self.install(skip_cli=True), 0, "\n".join(self.lines))  # Antigravity activates without a CLI
        seen = {}

        def record(installer, app, handler):
            seen[app] = json.dumps(handler)
            return True
        other = "C:/Program Files/Python/python.exe"  # an interpreter Antigravity's hooks could never use
        with mock.patch.object(install_apps.Installer, "self_test", record):
            self.installer(python=other, skip_cli=True).install(["claude"])
        self.assertIn(other, seen.get("claude", ""))
        self.assertIn(Path(PYTHON).as_posix().split("/")[-1], seen.get("antigravity", ""))
        self.assertNotIn("Program Files", seen.get("antigravity", "Program Files"))

    def test_a_config_that_cannot_be_staged_is_reported(self):
        real = install_apps.Installer.stage

        def stage(installer, files):
            if any(path.name == "config.json" for path in files):
                raise OSError("simulated full disk")
            return real(installer, files)
        with mock.patch.object(install_apps.Installer, "stage", stage):
            self.assertEqual(self.install(skip_cli=True), 1)
        self.assertTrue(any("config.json" in line for line in self.steps("Failed")), "\n".join(self.lines))
        self.assertFalse((self.home / ".tinker" / "staging").exists())

    @unittest.skipUnless("antigravity" in APPS, "Antigravity needs a path without spaces or ~")
    def test_antigravity_uninstall_is_confirmed_by_its_own_manifest(self):
        self.install(skip_cli=True)
        folder = self.home / ".gemini" / "config" / "plugins" / "tinker"
        (folder / "skills" / "mine.md").write_bytes(b"mine\n")
        (self.home / ".gemini" / "config" / "config.json").write_text("{broken", encoding="utf-8")
        self.lines.clear()
        self.assertEqual(self.installer(skip_cli=True).uninstall(["antigravity"]), 0, "\n".join(self.lines))
        self.assertNotIn("antigravity", self.record()["apps"])
        self.assertEqual(self.tree(folder), {"skills/mine.md": b"mine\n"})

    def test_migration_attributes_a_digest_only_to_the_matching_version(self):
        state = self.home / ".tinker"
        state.mkdir()
        (state / "config.json").write_text(json.dumps({"version": "0.3.2", "charter_sha256": "a" * 64}), encoding="utf-8")
        (state / "apps.json").write_text(json.dumps({"apps": {
            "claude": {"version": "0.3.2", "registered": True}, "codex": {"version": "0.3.1", "registered": True}},
            "files": {}}), encoding="utf-8")
        installer = self.installer(dry_run=True)
        installer.migrate()
        self.assertEqual(installer.apps["claude"]["activated"]["charter_sha256"], "a" * 64)
        self.assertIsNone(installer.apps["codex"]["activated"]["charter_sha256"])  # its evidence was overwritten

    def test_failed_registration_is_recorded_as_partial_with_recovery(self):
        self.fake_cli(fail=("claude plugin install", "claude plugin update"))
        self.assertEqual(self.install(apps=("claude",)), 1)
        claude = self.record()["apps"]["claude"]
        self.assertIsNone(claude.get("activated", "missing"))
        self.assertEqual(claude.get("registration"), "disabled")
        self.assertIn("--app claude; same --home/--python", claude.get("recovery") or "")
        self.assertNotIn("plugin marketplace add", claude.get("recovery") or "")
        self.assertTrue((self.bundle() / ".claude-plugin" / "plugin.json").is_file())  # kept: recovery needs it
        self.assertFalse(self.steps("Next"))

    def test_codex_registration_guidance_distinguishes_hooks_from_plugin_enablement(self):
        self.fake_cli()
        self.assertEqual(self.install(apps=("codex",)), 0, "\n".join(self.lines))
        record = self.record()["apps"]["codex"]
        self.assertEqual(record["registration"], "enabled")
        self.assertEqual(record["activated"], record["rendered"])
        guidance = "\n".join(self.steps("Next"))
        self.assertIn("0.175.0", guidance)
        self.assertIn("/hooks", guidance)
        self.assertIn("do not assume", guidance)

    def test_registration_is_recorded_as_each_app_reports_it(self):
        self.fake_cli()
        self.assertEqual(self.install(), 0, "\n".join(self.lines))
        record = self.record()
        for app in APPS:
            with self.subTest(app=app):
                self.assertEqual(record["apps"][app]["registration"], "enabled")
                self.assertEqual(record["apps"][app]["activated"], record["apps"][app]["rendered"])

    @unittest.skipUnless("antigravity" in APPS, "Antigravity needs a path without spaces or ~")
    def test_antigravity_activation_requires_enabled_registration_after_rendering(self):
        for name, config, registration in (
            ("default", None, "enabled"),
            ("enabled", b'{"plugins":{"tinker":{"enabled":true}}}', "enabled"),
            ("disabled", b'{"plugins":{"tinker":{"enabled":false}}}', "disabled"),
            ("unknown", b'{broken', "unknown"),
        ):
            with self.subTest(name=name):
                home = self.home / name
                settings = home / ".gemini" / "config" / "config.json"
                if config is not None:
                    settings.parent.mkdir(parents=True)
                    settings.write_bytes(config)
                lines = []
                installer = install_apps.Installer(home, PYTHON, skip_cli=True, out=lines.append)
                self.assertEqual(installer.install(["antigravity"]), 0, "\n".join(lines))
                state = home / ".tinker"
                record = json.loads((state / "apps.json").read_text(encoding="utf-8"))["apps"]["antigravity"]
                hosts = json.loads((state / "config.json").read_text(encoding="utf-8"))["hosts"]
                self.assertEqual(record["registration"], registration)
                self.assertIsNotNone(record["rendered"])
                self.assertEqual(record["on_disk"], record["rendered"])
                self.assertTrue((settings.parent / "plugins" / "tinker" / "plugin.json").is_file())
                if config is None:
                    self.assertFalse(settings.exists())
                else:
                    self.assertEqual(settings.read_bytes(), config)
                if registration == "enabled":
                    self.assertEqual(record["activated"], record["rendered"])
                    self.assertIn("antigravity", hosts)
                    self.assertTrue(any("Restart Antigravity" in line for line in lines), lines)
                    self.assertIsNone(record["recovery"])
                else:
                    self.assertIsNone(record["activated"])
                    self.assertNotIn("antigravity", hosts)
                    self.assertFalse(any("Restart Antigravity" in line for line in lines), lines)
                    self.assertTrue(any("Pending" in line for line in lines), lines)
                    self.assertIn("enable tinker" if registration == "disabled" else "plugin settings", record["recovery"])

    @unittest.skipUnless("antigravity" in APPS, "Antigravity needs a path without spaces or ~")
    def test_antigravity_reinstall_does_not_report_previously_enabled_plugin_as_active(self):
        self.assertEqual(self.install(("antigravity",), skip_cli=True), 0)
        self.assertIsNotNone(self.record()["apps"]["antigravity"]["activated"])
        settings = self.home / ".gemini" / "config" / "config.json"
        config = b'{"plugins":{"tinker":{"enabled":false}}}'
        settings.write_bytes(config)
        self.lines.clear()
        self.assertEqual(self.install(("antigravity",), skip_cli=True), 0, "\n".join(self.lines))
        self.assertEqual(settings.read_bytes(), config)
        record = self.record()["apps"]["antigravity"]
        self.assertEqual(record["registration"], "disabled")
        self.assertIsNone(record["activated"])
        hosts = json.loads((self.home / ".tinker" / "config.json").read_text(encoding="utf-8"))["hosts"]
        self.assertNotIn("antigravity", hosts)
        self.assertFalse(self.steps("Next"))

    @unittest.skipUnless("antigravity" in APPS, "Antigravity needs a path without spaces or ~")
    def test_rendered_antigravity_plugin_still_gets_shared_runtime_self_test(self):
        settings = self.home / ".gemini" / "config" / "config.json"
        settings.parent.mkdir(parents=True)
        settings.write_bytes(b'{"plugins":{"tinker":{"enabled":false}}}')
        self.assertEqual(self.install(("antigravity",), skip_cli=True), 0)
        settings.write_bytes(b'{"plugins":{"tinker":{"enabled":true}}}')
        with mock.patch.object(install_apps.Installer, "self_test", autospec=True, return_value=True) as test:
            self.assertEqual(self.install(("claude",), skip_cli=True), 0, "\n".join(self.lines))
        self.assertEqual({call.args[1] for call in test.call_args_list}, {"claude", "antigravity"})

    @unittest.skipUnless("antigravity" in APPS, "Antigravity needs a path without spaces or ~")
    def test_other_host_refresh_reconciles_antigravity_without_claiming_unconfirmed_activation(self):
        enabled = b'{"plugins":{"tinker":{"enabled":true}}}'
        disabled = b'{"plugins":{"tinker":{"enabled":false}}}'
        for initial in (enabled, disabled):
            for name, external in (("enabled", enabled), ("disabled", disabled), ("unknown", b'{broken')):
                with self.subTest(initial=initial, external=external):
                    home = self.home / (("enabled" if initial == enabled else "disabled") + "-" + name)
                    settings = home / ".gemini" / "config" / "config.json"
                    settings.parent.mkdir(parents=True)
                    settings.write_bytes(initial)
                    lines = []
                    make = lambda: install_apps.Installer(home, PYTHON, skip_cli=True, out=lines.append)
                    self.assertEqual(make().install(["antigravity"]), 0, "\n".join(lines))
                    state = home / ".tinker"
                    read_record = lambda: json.loads((state / "apps.json").read_text(encoding="utf-8"))
                    old = read_record()["apps"]["antigravity"]
                    # A previously confirmed revision can predate the separate on-disk field.
                    if initial == enabled:
                        manifest = read_record()
                        manifest["apps"]["antigravity"].pop("on_disk")
                        (state / "apps.json").write_text(json.dumps(manifest), encoding="utf-8")
                    settings.write_bytes(external)
                    with mock.patch.object(install_apps.Installer, "self_test", autospec=True, return_value=True) as test:
                        self.assertEqual(make().install(["claude"]), 0, "\n".join(lines))
                    self.assertEqual({call.args[1] for call in test.call_args_list}, {"claude", "antigravity"})
                    record = read_record()["apps"]["antigravity"]
                    self.assertEqual(record["registration"], name)
                    self.assertEqual(record["on_disk"], old["on_disk"])
                    self.assertEqual(record["rendered"], old["rendered"])
                    self.assertEqual(settings.read_bytes(), external)
                    confirmed = initial == enabled and name == "enabled"
                    self.assertEqual(record["activated"], old["activated"] if confirmed else None)
                    hosts = json.loads((state / "config.json").read_text(encoding="utf-8"))["hosts"]
                    self.assertEqual("antigravity" in hosts, confirmed)
                    if not confirmed:
                        self.assertIn("--app antigravity", record["recovery"])

    @unittest.skipUnless("antigravity" in APPS, "Antigravity needs a path without spaces or ~")
    def test_other_host_refresh_refuses_enabled_or_unknown_legacy_antigravity_without_revision(self):
        enabled = b'{"plugins":{"tinker":{"enabled":true}}}'
        disabled = b'{"plugins":{"tinker":{"enabled":false}}}'
        for name, external in (("enabled", enabled), ("unknown", b'{broken'), ("disabled", disabled)):
            with self.subTest(name=name):
                home = self.home / name
                lines = []
                make = lambda: install_apps.Installer(home, PYTHON, skip_cli=True, out=lines.append)
                self.assertEqual(make().install(["antigravity"]), 0, "\n".join(lines))
                state = home / ".tinker"
                apps = state / "apps.json"
                record = json.loads(apps.read_text(encoding="utf-8"))
                version = record["apps"]["antigravity"]["activated"]["version"]
                record["schema"] = 1
                record["apps"]["antigravity"] = {"version": version, "registered": False}
                apps.write_text(json.dumps(record), encoding="utf-8")
                settings = home / ".gemini" / "config" / "config.json"
                settings.write_bytes(external)
                runtime = state / "runtime" / "tinker_runtime.py"
                config = state / "config.json"
                before = {p: p.read_bytes() for p in (apps, runtime, config)}
                with mock.patch.object(install_apps.Installer, "self_test", autospec=True, return_value=True) as test:
                    result = make().install(["claude"])
                if name == "disabled":
                    self.assertEqual(result, 0, "\n".join(lines))
                    self.assertEqual({call.args[1] for call in test.call_args_list}, {"claude"})
                    updated = json.loads(apps.read_text(encoding="utf-8"))["apps"]["antigravity"]
                    self.assertEqual(updated["registration"], "disabled")
                    self.assertIsNone(updated["activated"])
                    self.assertIn("--app antigravity", updated["recovery"])
                else:
                    self.assertEqual(result, 1, "\n".join(lines))
                    test.assert_not_called()
                    self.assertTrue(any("installed interpreter is not recorded" in line for line in lines), lines)
                    self.assertEqual({p: p.read_bytes() for p in before}, before)
                self.assertEqual(settings.read_bytes(), external)

    def test_antigravity_explicit_nonboolean_registration_is_unknown(self):
        settings = self.home / ".gemini" / "config" / "config.json"
        manifest = settings.parent / "plugins" / "tinker" / "plugin.json"
        manifest.parent.mkdir(parents=True)
        for value in (None, "false", 0, 1, {}, []):
            with self.subTest(value=value):
                manifest.write_text('{"name":"tinker"}', encoding="utf-8")
                settings.write_text(json.dumps({"plugins": {"tinker": {"enabled": value}}}), encoding="utf-8")
                self.assertEqual(self.installer().registration("antigravity"), "unknown")
                manifest.write_text(json.dumps({"name": "tinker", "disabled": value}), encoding="utf-8")
                settings.write_text('{"plugins":{"tinker":{"enabled":true}}}', encoding="utf-8")
                self.assertEqual(self.installer().registration("antigravity"), "unknown")
        for choice, plugin, expected in (({}, {}, "enabled"), ({"enabled": True}, {"disabled": False}, "enabled"),
                                         ({"enabled": False}, {}, "disabled"), ({}, {"disabled": True}, "disabled")):
            with self.subTest(choice=choice, plugin=plugin):
                settings.write_text(json.dumps({"plugins": {"tinker": choice}}), encoding="utf-8")
                manifest.write_text(json.dumps({"name": "tinker", **plugin}), encoding="utf-8")
                self.assertEqual(self.installer().registration("antigravity"), expected)

    def test_unreadable_host_settings_refuse_install_and_keep_uninstall_unknown(self):
        settings = self.home / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.install(apps=("claude",), skip_cli=True), 1)
        self.assertTrue(any("settings.json" in line for line in self.steps("Refused")), "\n".join(self.lines))
        self.assertFalse(self.bundle().exists())
        self.assertEqual(settings.read_text(encoding="utf-8"), "{broken")
        settings.write_text("{}", encoding="utf-8")
        bin_dir = self.fake_cli().parent
        self.lines.clear()
        self.assertEqual(self.install(apps=("claude",)), 0, "\n".join(self.lines))
        settings.write_text("{broken", encoding="utf-8")
        (bin_dir / "fail.txt").write_text("claude plugin uninstall", encoding="utf-8")
        self.lines.clear()
        self.assertEqual(self.installer().uninstall(["claude"]), 1)
        self.assertEqual(self.record()["apps"]["claude"]["registration"], "unknown")
        self.assertTrue((self.bundle() / ".claude-plugin" / "plugin.json").is_file())

    def test_updating_one_app_leaves_the_others_visibly_stale(self):
        root = self.copy_package()
        self.fake_cli()
        self.assertEqual(self.installer(root=root).install(list(APPS)), 0, "\n".join(self.lines))
        (root / "AGENTS.md").write_text((root / "AGENTS.md").read_text(encoding="utf-8") + "\nA new rule.\n",
                                        encoding="utf-8")
        self.lines.clear()
        self.assertEqual(self.installer(root=root).install(["claude"]), 0, "\n".join(self.lines))
        runtime = self.home / ".tinker" / "runtime" / "tinker_runtime.py"
        env = dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home))
        status = subprocess.run([PYTHON, "-I", "-S", str(runtime), "status"], capture_output=True, env=env,
                                timeout=60).stdout.decode("utf-8")
        self.assertRegex(status, r"- claude: current")
        for app in APPS[1:]:
            self.assertRegex(status, rf"- {app}: stale")
        record = self.record()
        self.assertNotEqual(record["apps"]["codex"]["activated"], record["apps"]["claude"]["activated"])
        payload = json.dumps({"session_id": "c1", "cwd": str(self.tmp), "source": "startup"}).encode("utf-8")
        context = subprocess.run([PYTHON, "-I", "-S", str(runtime), "session-start", "--host", "codex"], input=payload,
                                 capture_output=True, env=env, timeout=60).stdout.decode("utf-8")
        self.assertIn("checkout changed since install of this app (codex)", context)

    def test_an_earlier_manifest_is_read_as_is_and_migrated_only_by_an_install(self):
        self.install(("claude", "codex"), skip_cli=True)
        state = self.home / ".tinker"
        current = self.record()
        config = {"root": str(ROOT), "version": "0.3.20260101000000", "runtime": str(state / "runtime" / "tinker_runtime.py"),
                  "charter_sha256": install_apps.tinker_runtime.charter_digest(ROOT), "python": PYTHON}
        (state / "config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        files = dict(current["files"], **{str(state / "config.json"):
                                          hashlib.sha256((state / "config.json").read_bytes()).hexdigest()})
        legacy = {"version": config["version"], "root": str(ROOT), "files": files, "apps": {
            "claude": {"plugin": install_apps.PLUGIN_ID, "version": config["version"], "registered": True},
            "codex": {"plugin": install_apps.PLUGIN_ID, "version": config["version"], "registered": True,
                      "agents": current["apps"]["codex"]["agents"]}}}
        (state / "apps.json").write_text(json.dumps(legacy), encoding="utf-8")
        saved = (state / "apps.json").read_bytes()
        env = dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home))
        status = subprocess.run([PYTHON, "-I", "-S", str(state / "runtime" / "tinker_runtime.py"), "status"],
                                capture_output=True, env=env, timeout=60).stdout.decode("utf-8")
        self.assertRegex(status, r"- claude: current")
        self.assertEqual(self.install(dry_run=True, apps=("claude", "codex")), 0, "\n".join(self.lines))
        self.assertEqual((state / "apps.json").read_bytes(), saved)  # reading never migrates
        self.lines.clear()
        self.assertEqual(self.install(skip_cli=True, apps=("claude", "codex")), 0, "\n".join(self.lines))
        self.assertEqual(self.record().get("schema"), 2)
        self.assert_manifest_matches_disk()
        del legacy["files"][str(state / "runtime" / "tinker_runtime.py")]  # missing evidence is never ownership
        (state / "apps.json").write_text(json.dumps(legacy), encoding="utf-8")
        self.lines.clear()
        self.assertEqual(self.install(skip_cli=True, apps=("claude",)), 1)
        self.assertTrue(any("tinker_runtime.py" in line for line in self.steps("Refused")), "\n".join(self.lines))


class ManagedOwnershipTests(InstallCase):
    """Direct ownership checks use disposable paths, never a real host or its provider CLI."""

    def make_link(self, path, destination):
        try:
            path.symlink_to(destination, target_is_directory=destination.is_dir())
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlink unavailable on this test host: {error}")

    def test_descendant_links_preserve_external_files_and_refuse_missing_targets(self):
        external = self.tmp / "other-checkout"
        external.mkdir()
        (external / "SKILL.md").write_bytes(b"identical shipped skill")
        link = self.home / ".tinker" / "plugin" / "skills"
        link.parent.mkdir(parents=True)
        self.make_link(link, external)
        installer = self.installer(skip_cli=True)
        existing, absent = link / "SKILL.md", link / "new.md"
        installed_hash = install_apps.sha256(b"identical shipped skill")
        installer.files[str(existing)] = installed_hash
        for path in (existing, absent):
            with self.subTest(path=path):
                self.assertEqual(installer.owner(path), "foreign")
                self.assertTrue(installer.conflicts({path: b"new"}))
                staged = installer.stage({path: b"new"})
                self.assertFalse(installer.activate("bundle", staged))
        self.assertFalse(installer.remove_owned(existing, "bundle", link.parent))
        self.assertEqual((external / "SKILL.md").read_bytes(), b"identical shipped skill")
        self.assertFalse((external / "new.md").exists())
        self.assertEqual(installer.files[str(existing)], installed_hash)
        # A foreign leaf link with equal bytes must not be adopted as a no-op either.
        leaf = link.parent / "leaf.md"
        self.make_link(leaf, external / "SKILL.md")
        staged = installer.stage({leaf: b"identical shipped skill"})
        self.assertFalse(installer.activate("bundle", staged))
        self.assertNotIn(str(leaf), installer.files)
        self.assertTrue(leaf.is_symlink())
        self.assertEqual((external / "SKILL.md").read_bytes(), b"identical shipped skill")

    def test_selected_home_alias_remains_supported(self):
        selected_alias = self.tmp / "selected-home"
        ordinary = self.home / ".tinker" / "plugin" / "AGENTS.md"
        ordinary.parent.mkdir(parents=True)
        ordinary.write_bytes(b"recorded")
        self.make_link(selected_alias, self.home)
        through_alias = selected_alias / ordinary.relative_to(self.home)
        installer = install_apps.Installer(selected_alias, PYTHON, skip_cli=True, out=self.lines.append)
        installer.files[str(through_alias)] = install_apps.sha256(b"recorded")
        self.assertEqual(installer.owner(through_alias), "owned")
        self.assertEqual(ordinary.read_bytes(), b"recorded")

    def test_reparse_descendant_is_refused_without_needing_native_symlink_privilege(self):
        ordinary = self.home / ".tinker" / "plugin" / "AGENTS.md"
        ordinary.parent.mkdir(parents=True)
        ordinary.write_bytes(b"recorded")
        installer = self.installer(skip_cli=True)
        installer.files[str(ordinary)] = install_apps.sha256(b"recorded")
        # A Windows junction is a directory/reparse point, not necessarily a symlink.
        redirected = ordinary.parent
        real_lstat = os.lstat
        r = mock.Mock(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        with mock.patch.object(install_apps.os, "lstat",
                               side_effect=lambda path, *a, **k: r if Path(path) == redirected
                               else real_lstat(path, *a, **k)), \
             mock.patch.object(Path, "read_bytes", side_effect=AssertionError("must not read a redirected descendant")):
            self.assertEqual(installer.owner(ordinary), "foreign")
        self.assertEqual(ordinary.read_bytes(), b"recorded")

    def test_relative_home_path_scope_uses_only_descendants(self):
        relative_home = Path("selected-home")
        target = relative_home / ".tinker" / "plugin" / "AGENTS.md"
        folder = mock.Mock(st_mode=stat.S_IFDIR, st_file_attributes=0)
        file = mock.Mock(st_mode=stat.S_IFREG, st_file_attributes=0)
        with mock.patch.object(install_apps.os, "lstat",
                               side_effect=lambda path: file if Path(path) == target else folder) as inspect_path:
            self.assertEqual(install_apps.managed_path(relative_home, target), "file")
            self.assertEqual(install_apps.managed_path(relative_home, relative_home / ".." / "elsewhere"), "unsafe")
            self.assertNotIn(mock.call(relative_home), inspect_path.call_args_list)

    def test_windows_casefold_only_unit_records_refuse_without_forgetting(self):
        # PureWindowsPath folds case for containment even when a native directory is
        # case-sensitive. Ambiguous spellings may also alias one ordinary Windows file.
        home = PureWindowsPath("C:/selected-home")
        folder = home / ".gemini" / "config" / "plugins" / "tinker"
        exact, ambiguous = folder / "plugin.json", folder.parent / "Tinker" / "plugin.json"

        def fixture(paths, app, directory):
            installer = object.__new__(install_apps.Installer)
            installer.home, installer.state = home, home / ".tinker"
            installer.names = {"folder": "tinker"}
            installer.plugin_id, installer.marketplace = "tinker@tinker-local", "tinker-local"
            installer.steps, installer.failed, installer.unreadable, installer.dry = [], False, False, False
            installer.files = {str(path): "recorded-hash" for path in paths}
            installer.pending = {}
            installer.apps = {app: {"dir": str(directory)} if app == "antigravity" else {}}
            installer.artifacts = {"bundle": {"activated": {"version": "old"}}} if app == "claude" else {}
            return installer

        self.assertTrue(ambiguous.is_relative_to(folder))
        self.assertNotEqual(ambiguous.parts[:len(folder.parts)], folder.parts)
        with mock.patch.object(install_apps, "Path", PureWindowsPath), \
             mock.patch.object(install_apps, "managed_path", return_value="absent"):
            installer = fixture((exact, ambiguous), "antigravity", folder)
            prior = dict(installer.files)
            self.assertEqual(installer.recorded_under(folder), [str(exact)])
            self.assertEqual(installer.ambiguous_recorded_under(folder), [str(ambiguous)])
            with mock.patch.object(installer, "owner", return_value="owned") as owner, \
                 mock.patch.object(installer, "remove_owned") as remove:
                self.assertTrue(installer.conflicts({exact: b"new"}, folder))
                self.assertFalse(installer.remove_folder(folder, "antigravity"))
                owner.assert_not_called()
                remove.assert_not_called()
            self.assertEqual(installer.files, prior)
            with mock.patch.object(installer, "owner", return_value="absent") as owner:
                self.assertFalse(installer.remove_owned(ambiguous, "antigravity", folder))
                owner.assert_not_called()
            self.assertEqual(installer.files, prior)

            # Exact lexical records still reach normal ownership/removal checks.
            ordinary = fixture((exact,), "antigravity", folder)
            with mock.patch.object(ordinary, "remove_owned", return_value=True) as remove:
                self.assertTrue(ordinary.remove_folder(folder, "antigravity"))
                remove.assert_called_once()
                self.assertEqual(str(remove.call_args.args[0]), str(exact))

            # A selected AGY uninstall cannot discard its app record or run a CLI.
            installer = fixture((exact, ambiguous), "antigravity", folder)
            prior_apps, prior_files = dict(installer.apps), dict(installer.files)
            with mock.patch.object(installer, "config_root_matches", return_value=True), \
                 mock.patch.object(installer, "finish", side_effect=lambda **_: int(installer.failed)) as finish, \
                 mock.patch.object(installer, "cli") as cli, mock.patch.object(installer, "remove_folder") as remove:
                self.assertEqual(installer.uninstall(["antigravity"]), 1)
                finish.assert_called_once_with(save=False)
                cli.assert_not_called()
                remove.assert_not_called()
            self.assertEqual(installer.apps, prior_apps)
            self.assertEqual(installer.files, prior_files)

            # Even an ambiguous-only orphan bundle retains its artifact and ownership record.
            bundle = home / ".tinker" / "plugin"
            other = bundle.parent / "Plugin" / "AGENTS.md"
            installer = fixture((other,), "claude", bundle)
            prior_artifacts, prior_files = dict(installer.artifacts), dict(installer.files)
            with mock.patch.object(installer, "config_root_matches", return_value=True), \
                 mock.patch.object(installer, "migrate"), mock.patch.object(installer, "cli"), \
                 mock.patch.object(installer, "registration", return_value="disabled"), \
                 mock.patch.object(installer, "plugins", return_value={}), \
                 mock.patch.object(installer, "finish", side_effect=lambda **_: int(installer.failed)), \
                 mock.patch.object(installer, "remove_owned", return_value=True) as remove:
                self.assertEqual(installer.uninstall(["claude"]), 1)
                self.assertEqual([str(call.args[0]) for call in remove.call_args_list],
                                 [str(home / ".tinker" / "config.json")])
            self.assertEqual(installer.artifacts, prior_artifacts)
            self.assertEqual(installer.files, prior_files)

    def test_identical_late_foreign_file_is_not_enrolled_as_owned(self):
        installer = self.installer(skip_cli=True)
        target = self.home / ".tinker" / "plugin" / "AGENTS.md"
        content = b"same candidate content"
        self.assertEqual(installer.conflicts({target: content}), [])
        staged = installer.stage({target: content})
        target.parent.mkdir(parents=True)
        target.write_bytes(content)  # user creates it after preflight
        self.assertEqual(installer.owner(target), "foreign")
        self.assertFalse(installer.activate("bundle", staged))
        self.assertNotIn(str(target), installer.files)
        self.assertFalse(installer.remove_owned(target, "bundle"))
        self.assertEqual(target.read_bytes(), content)
        # A genuinely recorded previous or pending file remains an eligible no-op.
        key = str(target)
        digest = install_apps.sha256(content)
        installer.pending[key] = [digest]
        self.assertTrue(installer.activate("bundle", staged))
        self.assertEqual(installer.files[key], digest)
        self.assertNotIn(key, installer.pending)

    def test_post_replacement_drift_does_not_record_the_users_bytes(self):
        installer = self.installer(skip_cli=True)
        target = self.home / ".tinker" / "plugin" / "AGENTS.md"
        content = b"our staged content"
        staged = installer.stage({target: content})
        real_replace = install_apps.replace

        def replace_then_edit(source, destination):
            real_replace(source, destination)
            if destination == target:
                target.write_bytes(b"user changed this during activation")

        with mock.patch.object(install_apps, "replace", replace_then_edit):
            self.assertFalse(installer.activate("bundle", staged))
        self.assertNotIn(str(target), installer.files)
        self.assertEqual(installer.pending[str(target)], [install_apps.sha256(content)])
        self.assertTrue(installer.keep_staging)
        self.assertFalse(installer.remove_owned(target, "bundle"))
        self.assertEqual(target.read_bytes(), b"user changed this during activation")
        installer.finish(cleanup=True, save=False)
        self.assertTrue(installer.staging.is_dir())

    def test_ordinary_owned_activation_rollback_retains_original_revisions(self):
        installer = self.installer(skip_cli=True)
        folder = self.home / ".tinker" / "plugin"
        folder.mkdir(parents=True)
        first, second = folder / "first.md", folder / "second.md"
        old = {first: b"first old", second: b"second old"}
        for path, content in old.items():
            path.write_bytes(content)
            installer.files[str(path)] = install_apps.sha256(content)
        prior = dict(installer.files)
        staged = installer.stage({first: b"first new", second: b"second new"})
        real_replace = install_apps.replace
        failed = False

        def fail_second_once(source, destination):
            nonlocal failed
            if destination == second and not failed:
                failed = True
                raise PermissionError("fixture replacement failure")
            real_replace(source, destination)

        with mock.patch.object(install_apps, "replace", fail_second_once):
            self.assertFalse(installer.activate("bundle", staged))
        self.assertEqual({p: p.read_bytes() for p in old}, old)
        self.assertEqual(installer.files, prior)
        self.assertEqual(installer.pending, {})
        self.assertFalse(installer.keep_staging)
        self.assertTrue(any("previous files restored" in detail for _, _, detail in installer.steps))

    def test_copied_stale_app_paths_are_refused_before_removal_or_registration(self):
        other = self.tmp / "old-home"
        paths = {
            "antigravity": other / ".gemini" / "config" / "plugins" / "tinker" / "plugin.json",
            "codex": other / ".codex" / "agents" / "tinker-engineer.toml",
        }
        for path in paths.values():
            path.parent.mkdir(parents=True)
            path.write_bytes(b"previously recorded external file")
        state = self.home / ".tinker"
        state.mkdir()
        record = state / "apps.json"
        records = {"apps": {"antigravity": {"dir": str(paths["antigravity"].parent)},
                            "codex": {"agents": [str(paths["codex"])]}},
                   "files": {str(p): install_apps.sha256(p.read_bytes()) for p in paths.values()}}
        record.write_text(json.dumps(records), encoding="utf-8")
        before = record.read_bytes()
        with mock.patch.object(install_apps.Installer, "cli") as cli:
            for action in ("uninstall", "install"):
                with self.subTest(action=action):
                    installer = self.installer(skip_cli=True)
                    self.assertEqual(getattr(installer, action)(["antigravity", "codex"]), 1)
                    self.assertEqual(record.read_bytes(), before)
                    cli.assert_not_called()
        self.assertTrue(all(path.read_bytes() == b"previously recorded external file" for path in paths.values()))
        # Another AGY instance under the same home must not be selected either.
        installer = self.installer(skip_cli=True)
        installer.apps["antigravity"]["dir"] = str(self.home / ".gemini" / "config" / "plugins" / "tinker-personal")
        self.assertFalse(installer.recorded_scope_matches("antigravity"))
        named = self.installer(skip_cli=True, instance="personal")
        named.apps = {"antigravity": {"dir": str(self.home / ".gemini" / "config" / "plugins" / "tinker-personal")},
                      "codex": {"agents": [str(self.home / ".codex" / "agents" / "tinker-old-role.toml")]}}
        self.assertTrue(named.recorded_scope_matches("antigravity"))
        self.assertTrue(named.recorded_scope_matches("codex"))

    def test_linked_record_and_staging_paths_are_not_read_written_or_cleaned(self):
        external = self.tmp / "external-state"
        external.mkdir()
        record = external / "apps.json"
        record.write_text(json.dumps({"apps": {}, "files": {}, "keep": True}), encoding="utf-8")
        before = record.read_bytes()
        state = self.home / ".tinker"
        self.make_link(state, external)
        with mock.patch.object(install_apps.tinker_runtime, "read_state",
                               side_effect=AssertionError("must not read external records")):
            installer = self.installer(skip_cli=True)
            self.assertEqual(installer.uninstall([]), 1)
        self.assertEqual(record.read_bytes(), before)
        # A state link appearing after the installer inspected its original location cannot be saved through.
        fresh_home = self.tmp / "fresh-home"
        fresh_home.mkdir()
        fresh = install_apps.Installer(fresh_home, PYTHON, skip_cli=True, out=self.lines.append)
        self.make_link(fresh_home / ".tinker", external)
        with mock.patch.object(install_apps.tinker_runtime, "write_json") as write:
            with self.assertRaises(OSError):
                fresh.save()
            write.assert_not_called()
        # A linked staging ancestor is neither a fresh write location nor a cleanup target.
        another_home = self.tmp / "another-home"
        staging = another_home / ".tinker" / "staging"
        staging.parent.mkdir(parents=True)
        self.make_link(staging, external)
        other = install_apps.Installer(another_home, PYTHON, skip_cli=True, out=self.lines.append)
        with self.assertRaises(ValueError):
            other.stage({another_home / ".tinker" / "plugin" / "AGENTS.md": b"test"})
        run = external / "run"
        run.mkdir()
        sentinel = run / "keep.txt"
        sentinel.write_bytes(b"not Tinker's staging")
        other.staging = staging / "run"
        with mock.patch.object(install_apps.shutil, "rmtree") as remove:
            other.finish(cleanup=True, save=False)
            remove.assert_not_called()
        self.assertEqual(sentinel.read_bytes(), b"not Tinker's staging")
        self.assertEqual(record.read_bytes(), before)


    def test_legacy_config_unsafe_path_is_not_imported_by_unrelated_uninstall(self):
        for instance in ("", "personal"):
            state = self.home / install_apps.tinker_runtime.instance_names(instance)["home"]
            state.mkdir()
            config, record = state / "config.json", state / "apps.json"
            version = "legacy-version"
            legacy = {"apps": {"codex": {"version": version, "registered": True}}, "files": {}}
            for kind in ("symlink", "reparse", "ordinary"):
                with self.subTest(instance=instance, kind=kind):
                    record.write_text(json.dumps(legacy), encoding="utf-8")
                    digest = "LOCAL-DIGEST" if kind == "ordinary" else "OTHER-HOME-DIGEST"
                    config.write_text(json.dumps({"version": version, "charter_sha256": digest}), encoding="utf-8")
                    real_lstat = os.lstat
                    unsafe = mock.Mock(st_mode=stat.S_IFLNK if kind == "symlink" else stat.S_IFREG,
                                       st_file_attributes=0x400 if kind == "reparse" else 0)

                    def inspect(path, *args, **kwargs):
                        if kind != "ordinary" and Path(path) == config:
                            return unsafe
                        return real_lstat(path, *args, **kwargs)

                    rt = install_apps.tinker_runtime
                    with mock.patch.object(install_apps.os, "lstat", side_effect=inspect), \
                         mock.patch.object(rt, "read_state", wraps=rt.read_state) as read, \
                         mock.patch.object(install_apps.Installer, "cli") as cli:
                        installer = self.installer(skip_cli=True, instance=instance)
                        self.assertEqual(installer.uninstall(["claude"]), 0)
                        cli.assert_not_called()
                        self.assertEqual(mock.call(config) in read.call_args_list, kind == "ordinary")
                    saved = json.loads(record.read_text(encoding="utf-8"))
                    self.assertEqual(saved["schema"], 2)
                    revision = {"version": version, "charter_sha256": digest if kind == "ordinary" else None}
                    self.assertEqual(saved["apps"]["codex"]["rendered"], revision)
                    self.assertEqual(saved["apps"]["codex"]["activated"], revision)
                    self.assertEqual(json.loads(config.read_text(encoding="utf-8"))["charter_sha256"], digest)


class LegacyInstallStatusTests(InstallCase):
    """Read-only legacy status attributes a single recorded digest to its matching activated app."""

    def test_legacy_status_and_session_context_use_the_selected_installations_app_versions(self):
        rt = install_apps.tinker_runtime
        root = self.tmp / "checkout"
        root.mkdir()
        (root / "AGENTS.md").write_text("# Lead\n", encoding="utf-8")
        version = "0.3.2"
        digest = rt.charter_digest(root)
        settings = {"root": str(root), "version": version, "charter_sha256": digest}
        matching = {"version": version, "registered": True}
        older = {"version": "0.3.1", "registered": True}
        inactive = {"version": version, "registered": False}
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        for instance, apps, current, unknown in (
            ("", {"claude": matching, "codex": older, "antigravity": inactive}, ("claude",), ("codex", "antigravity")),
            ("personal", {"claude": older, "antigravity": matching}, ("antigravity",), ("claude", "codex")),
            ("orphan", None, (), ("claude", "codex", "antigravity")),
        ):
            with self.subTest(instance=instance):
                folder = self.home / rt.instance_names(instance)["home"]
                folder.mkdir()
                config_file, apps_file = folder / "config.json", folder / "apps.json"
                config_file.write_text(json.dumps(settings), encoding="utf-8")
                if apps is not None:
                    apps_file.write_text(json.dumps({"apps": apps, "files": {}}), encoding="utf-8")
                before = config_file.read_bytes(), apps_file.read_bytes() if apps_file.exists() else None
                result = subprocess.run([PYTHON, "-I", "-S", str(ROOT / "scripts/tinker_runtime.py"),
                                         "status", "--instance", instance], env=env, capture_output=True,
                                        text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                if apps is None:
                    # An orphan legacy config is not evidence that no app was installed.
                    # Only an owned, readable apps.json can establish an absent host record.
                    self.assertIn("- apps.json missing; app installation status unknown", result.stdout)
                    for host in rt.HOSTS:
                        self.assertNotIn(f"- {host}:", result.stdout)
                else:
                    for host in rt.HOSTS:
                        detail = ("current" if host in current else "not activated by the installer for the current checkout"
                                  if host in apps else "not installed")
                        self.assertIn(f"- {host}: {detail}", result.stdout)
                with mock.patch.object(rt, "state_dir", return_value=folder), \
                     mock.patch.object(rt, "repository_lines", return_value=[]), \
                     mock.patch.object(rt, "update_lines", return_value=[]), \
                     mock.patch.object(rt, "pending_requests", return_value=[]):
                    for host in current:
                        context = rt.session_context(host, {"session": "fixture", "cwd": root})
                        self.assertNotIn("installer has no record of activating", context)
                        self.assertNotIn("checkout changed since install", context)
                    for host in unknown:
                        context = rt.session_context(host, {"session": "fixture", "cwd": root})
                        self.assertIn(f"installer has no record of activating the current Tinker in this app ({host})",
                                      context)
                self.assertEqual((config_file.read_bytes(), apps_file.read_bytes() if apps_file.exists() else None),
                                 before)

    def test_legacy_missing_version_or_activation_is_unknown_and_modern_host_map_is_unchanged(self):
        rt = install_apps.tinker_runtime
        digest = rt.charter_digest(ROOT)
        matching = {"version": "0.3.2", "registered": True}
        settings = {"version": "0.3.2", "charter_sha256": digest}
        self.assertEqual(rt.install_state(settings, "claude", ROOT, matching), "current")
        self.assertEqual(rt.install_state(dict(settings, charter_sha256="0" * 64), "claude", ROOT, matching), "stale")
        for record in (None, {}, {"version": "0.3.1", "registered": True},
                       {"version": "0.3.2", "registered": False}, {"registered": True}):
            self.assertEqual(rt.install_state(settings, "claude", ROOT, record), "unknown")
        self.assertEqual(rt.install_state({"charter_sha256": digest}, "claude", ROOT, matching), "unknown")
        modern = {"hosts": {"claude": {"charter_sha256": digest}, "codex": {"charter_sha256": "0" * 64}}}
        self.assertEqual(rt.install_state(modern, "claude", ROOT), "current")
        self.assertEqual(rt.install_state(modern, "codex", ROOT, matching), "stale")
        self.assertEqual(rt.install_state(modern, "antigravity", ROOT, matching), "unknown")
        self.assertIsNone(rt.install_state({}, "claude", ROOT))


class InstanceTests(InstallCase):
    """--instance beside another Tinker installation that owns ~/.tinker and has tinker@tinker-local enabled."""

    def other_installation(self):
        """The other installation as its own installer left it; {path: bytes} of every file it owns."""
        state = self.home / ".tinker"
        theirs = {state / "apps.json": json.dumps({"Claude": {"plugin": "tinker", "version": "1.0"}}),
                  state / "config.json": json.dumps({"root": "C:/elsewhere", "team": "core"}),
                  state / "plugin" / ".claude-plugin" / "plugin.json": json.dumps({"name": "tinker"}),
                  self.home / ".codex" / "config.toml": '[plugins."tinker@tinker-local"]\nenabled = true\n',
                  self.home / ".gemini" / "config" / "plugins" / "tinker" / "plugin.json": json.dumps({"name": "tinker"})}
        for path, text in theirs.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"tinker@tinker-local": True}}))
        return {path: path.read_bytes() for path in theirs}

    def files_under(self, folder):
        return sorted(p for p in folder.rglob("*") if p.is_file())

    def test_hook_commands_name_the_installation_on_every_host(self):
        runtime = Path("/home/u/.tinker-personal/runtime/tinker_runtime.py")
        claude = install_apps.hook_commands("/usr/bin/python3", runtime, "pre-tool", "claude", "personal")
        self.assertEqual(claude["args"][-4:], ["--host", "claude", "--instance", "personal"])
        codex = install_apps.hook_commands("/usr/bin/python3", runtime, "pre-tool", "codex", "personal")
        self.assertTrue(codex["command"].endswith("pre-tool --host codex --instance personal"))
        self.assertTrue(codex["commandWindows"].endswith("--host codex --instance personal; exit $LASTEXITCODE"))
        antigravity = install_apps.antigravity_hooks("/usr/bin/python3", runtime, "personal")
        self.assertEqual(list(antigravity), ["tinker-personal"])
        self.assertTrue(antigravity["tinker-personal"]["Stop"][0]["command"].endswith("stop --host antigravity --instance personal"))
        self.assertNotIn("--instance", json.dumps(install_apps.claude_hooks("/usr/bin/python3", runtime)))
        for name in ("local", "Personal", "a b", "x" * 21, "--home"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    install_apps.hook_commands("/usr/bin/python3", runtime, "stop", "claude", name)
                with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    install_apps.main(["--instance", name, "--dry-run", "--home", str(self.home)])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_installs_beside_another_installation_and_leaves_it_enabled(self):
        log = self.fake_cli()
        theirs = self.other_installation()
        before = self.files_under(self.home / ".tinker")
        self.assertEqual(self.install(instance="personal"), 0, "\n".join(self.lines))
        self.assertEqual({p: p.read_bytes() for p in theirs}, theirs)
        self.assertEqual(self.files_under(self.home / ".tinker"), before)
        calls = [c.strip() for c in log.read_text().splitlines()]
        self.assertFalse([c for c in calls if "tinker-local" in c or c.startswith("codex")], calls)
        self.assertIn("claude plugin install tinker@tinker-personal --scope user", calls)
        self.assertIn("claude plugin disable tinker@tinker-personal --scope user", calls)
        enabled = json.loads((self.home / ".claude" / "settings.json").read_text(encoding="utf-8"))["enabledPlugins"]
        self.assertEqual(enabled, {"tinker@tinker-local": True, "tinker@tinker-personal": False})
        self.assertTrue(self.steps("Checked"), "\n".join(self.lines))  # the staged hook denied a tamper payload
        self.assertTrue(any("tinker@tinker-local stays the enabled" in line and
                            "claude plugin enable tinker@tinker-personal --scope user" in line and
                            "settings.local.json" in line for line in self.steps("Next")), "\n".join(self.lines))
        for app in APPS[1:]:
            self.assertTrue(any(line.startswith(app) and "stays out" in line for line in self.steps("Skipped")), app)
        state = self.home / ".tinker-personal"
        record = json.loads((state / "apps.json").read_text(encoding="utf-8"))
        self.assertEqual(set(record["apps"]), {"claude"})
        self.assertEqual(record["apps"]["claude"]["registration"], "disabled")
        bundle = state / "plugin"
        self.assertEqual(json.loads((bundle / ".claude-plugin" / "marketplace.json").read_text())["name"], "tinker-personal")
        self.assertEqual(json.loads((bundle / ".agents" / "plugins" / "marketplace.json").read_text())["name"], "tinker-personal")
        for event, groups in json.loads((bundle / "hooks" / "claude.json").read_text())["hooks"].items():
            with self.subTest(event=event):
                handler = groups[0]["hooks"][0]
                self.assertEqual(handler["args"][-2:], ["--instance", "personal"])
                self.assertEqual(Path(handler["args"][2]), state / "runtime" / "tinker_runtime.py")
        front = (bundle / "skills" / "tinker" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("`root` in `~/.tinker-personal/config.json`", front)
        self.assertIn('scripts/tinker_runtime.py" --instance personal`', front)
        self.assertNotRegex(front, r"~/\.tinker(?![\w-])")
        env = dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home))
        runtime = [PYTHON, "-I", "-S", str(state / "runtime" / "tinker_runtime.py")]
        status = subprocess.run([*runtime, "--instance", "personal", "status"], capture_output=True, env=env,
                                timeout=60).stdout.decode("utf-8")
        self.assertIn(f"home {state}", status)
        self.assertRegex(status, r"- claude: current; registration disabled")
        self.assertNotIn("belongs to another Tinker installation", status)
        default = subprocess.run([*runtime, "status"], capture_output=True, env=env, timeout=60).stdout.decode("utf-8")
        self.assertIn("belongs to another Tinker installation", default)
        self.lines.clear()
        log.write_text("")
        self.assertEqual(self.installer(instance="personal").uninstall(list(APPS)), 0, "\n".join(self.lines))
        calls = [c.strip() for c in log.read_text().splitlines()]
        self.assertEqual(calls, ["claude plugin uninstall tinker@tinker-personal --scope user",
                                 "claude plugin marketplace remove tinker-personal"])
        self.assertFalse(bundle.exists())
        self.assertEqual({p: p.read_bytes() for p in theirs}, theirs)
        enabled = json.loads((self.home / ".claude" / "settings.json").read_text(encoding="utf-8"))["enabledPlugins"]
        self.assertEqual(enabled, {"tinker@tinker-local": True})

    def test_reruns_keep_the_installation_the_user_enabled(self):
        self.fake_cli()
        self.other_installation()
        settings = self.home / ".claude" / "settings.json"
        cases = [({"tinker@tinker-local": True, "tinker@tinker-personal": False}, False),  # upgrade, still beside
                 ({"tinker@tinker-local": False, "tinker@tinker-personal": True}, True),   # after a switch
                 ({"tinker@tinker-local": True, "tinker@tinker-personal": True}, False)]   # both on: ours goes off
        self.assertEqual(self.install(apps=("claude",), instance="personal"), 0, "\n".join(self.lines))
        for enabled, ours in cases:
            with self.subTest(enabled=enabled):
                settings.write_text(json.dumps({"enabledPlugins": enabled}), encoding="utf-8")
                self.lines.clear()
                self.assertEqual(self.install(apps=("claude",), instance="personal"), 0, "\n".join(self.lines))
                self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["enabledPlugins"],
                                 dict(enabled, **{"tinker@tinker-personal": ours}))
                self.assertFalse(self.steps("Refused") + self.steps("Failed"), "\n".join(self.lines))
                self.assertTrue(any(("Start a new chat" if ours else "Installed but turned off") in line
                                    for line in self.steps("Next")), "\n".join(self.lines))

    def test_installs_into_every_app_under_its_own_names(self):
        log = self.fake_cli()
        theirs = self.other_installation()
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"tinker@tinker-local": False}}))
        codex = self.home / ".codex" / "config.toml"
        codex.write_text('[plugins."tinker@tinker-local"]\nenabled = false\n', encoding="utf-8")
        gemini = self.home / ".gemini" / "config" / "config.json"
        gemini.write_text(json.dumps({"plugins": {"tinker": {"enabled": False}}}), encoding="utf-8")
        theirs.update({path: path.read_bytes() for path in (codex, gemini)})
        self.assertEqual(self.install(instance="personal"), 0, "\n".join(self.lines))
        self.assertEqual({p: p.read_bytes() for p in theirs if p != codex}, {p: v for p, v in theirs.items() if p != codex})
        self.assertIn('[plugins."tinker@tinker-personal"]', codex.read_text(encoding="utf-8"))
        self.assertTrue(codex.read_bytes().startswith(theirs[codex]), codex.read_bytes())
        calls = [c.strip() for c in log.read_text().splitlines()]
        self.assertFalse([c for c in calls if "tinker-local" in c], calls)
        self.assertIn("codex plugin add tinker@tinker-personal", calls)
        self.assertFalse(self.steps("Skipped") + self.steps("Refused"), "\n".join(self.lines))
        if "antigravity" in APPS:
            folder = self.home / ".gemini" / "config" / "plugins" / "tinker-personal"
            self.assertEqual(json.loads((folder / "plugin.json").read_text(encoding="utf-8"))["name"], "tinker-personal")
            self.assertIn("--instance personal", (folder / "hooks.json").read_text(encoding="utf-8"))
        self.lines.clear()
        log.write_text("")
        self.assertEqual(self.installer(instance="personal").uninstall(list(APPS)), 0, "\n".join(self.lines))
        calls = [c.strip() for c in log.read_text().splitlines()]
        self.assertFalse([c for c in calls if "tinker-local" in c], calls)
        self.assertIn("codex plugin marketplace remove tinker-personal", calls)
        self.assertFalse((self.home / ".gemini" / "config" / "plugins" / "tinker-personal").exists())
        self.assertEqual({p: p.read_bytes() for p in theirs}, theirs)

    def test_without_app_clis_the_scoped_retry_explains_the_disabled_plugin(self):
        self.other_installation()
        self.assertEqual(self.install(apps=("claude",), dry_run=True, instance="personal"), 0, "\n".join(self.lines))
        self.assertTrue(any("claude plugin disable tinker@tinker-personal --scope user" in line
                            for line in self.steps("Would run")), "\n".join(self.lines))
        self.assertFalse((self.home / ".tinker-personal").exists())
        self.lines.clear()
        self.assertEqual(self.install(apps=("claude",), skip_cli=True, instance="personal"), 0, "\n".join(self.lines))
        self.assertTrue(any("--app claude --instance personal" in line and
                            "Keep this plugin disabled while another Tinker is enabled." in line
                            for line in self.steps("Pending")), "\n".join(self.lines))

    def test_its_own_plugin_id_enabled_without_its_records_is_refused(self):
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"tinker@tinker-personal": True}}))
        self.assertEqual(self.install(apps=("claude",), skip_cli=True, instance="personal"), 1)
        self.assertTrue(any("another Tinker" in line for line in self.steps("Refused")), "\n".join(self.lines))
        self.assertFalse((self.home / ".tinker-personal").exists())
        self.lines.clear()
        self.assertEqual(self.install(apps=("claude",), skip_cli=True), 1)  # the default installation sees it too
        self.assertTrue(any("tinker@tinker-personal" in line for line in self.steps("Refused")), "\n".join(self.lines))


class CodexLiteralHookPathTests(InstallCase):
    def test_codex_ordinary_paths_keep_the_exact_hook_definition(self):
        # Changing a declaration for users whose hooks already work would create
        # an unnecessary new trust review. Preserve their original spelling.
        python = str(self.home / "Python with spaces" / "python.exe")
        runtime = str(self.home / "O'Brien" / "tinker_runtime.py")
        handler = install_apps.hook_commands(python, runtime, "stop", "codex")
        self.assertEqual(handler, {"type": "command",
                                   "command": f'"{Path(python).as_posix()}" -I -S "{Path(runtime).as_posix()}" stop --host codex',
                                   "commandWindows": f'& "{python}" -I -S "{runtime}" stop --host codex; exit $LASTEXITCODE'})

    def test_codex_powershell_windows_literal_path_spelling(self):
        python = r"C:\budget $sum's\python.exe"
        runtime = r"C:\smart “quotes” and ’apostrophe `tick\runtime.py"
        handler = install_apps.hook_commands(python, runtime, "stop", "codex")
        self.assertEqual(handler["commandWindows"],
                         "& 'C:\\budget $sum''s\\python.exe' -I -S "
                         "'C:\\smart “quotes” and ’’apostrophe `tick\\runtime.py' stop --host codex; exit $LASTEXITCODE")

    def probe(self, label):
        folder = self.tmp / label
        folder.mkdir()
        runtime = folder / "runtime $tinker_literal.py"
        runtime.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\nraise SystemExit(7)\n", encoding="utf-8")
        python = Path(PYTHON)
        # Native Windows symlinks may need elevation; verify the interpreter
        # spelling separately there. Native POSIX checks both executable and script.
        if os.name != "nt":
            alias = folder / "python $tinker_literal"
            alias.symlink_to(python.resolve())
            python = alias
        return install_apps.hook_commands(python, runtime, "stop", "codex", "personal")

    def run_probe(self, shell, command, *args):
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                   XDG_CONFIG_HOME=str(self.home / "config"), XDG_CACHE_HOME=str(self.home / "cache"),
                   XDG_DATA_HOME=str(self.home / "data"), POWERSHELL_TELEMETRY_OPTOUT="1")
        env.pop("tinker_literal", None)
        done = subprocess.run([shell, *args, command], input="", capture_output=True, text=True,
                              cwd=self.tmp, env=env, timeout=30)
        self.assertEqual(done.returncode, 7, (done.stdout, done.stderr))
        self.assertEqual(json.loads(done.stdout), ["stop", "--host", "codex", "--instance", "personal"])

    @unittest.skipIf(os.name == "nt", "POSIX shell execution is tested on native POSIX hosts")
    def test_codex_posix_shells_launch_literally_named_files(self):
        shells = list(dict.fromkeys(shell for name in ("sh", "bash", "zsh") if (shell := shutil.which(name))))
        self.assertTrue(shells, "the native POSIX runner needs at least one POSIX shell")
        for label in ("budget $tinker_literal's", 'quoted" path with back\\slash ` tick!'):
            handler = self.probe(label)
            for shell in shells:
                with self.subTest(label=label, shell=shell):
                    self.run_probe(shell, handler["command"], "-c")

    def test_codex_powershell_launches_literally_named_files(self):
        shells = list(dict.fromkeys(shell for name in ("pwsh", "powershell") if (shell := shutil.which(name))))
        if not shells:
            self.skipTest("PowerShell unavailable")
        for label in ("budget $tinker_literal's", "smart “quotes” and ’apostrophe `tick"):
            handler = self.probe(label)
            for shell in shells:
                with self.subTest(label=label, shell=shell):
                    self.run_probe(shell, handler["commandWindows"], "-NoLogo", "-NoProfile", "-Command")

if __name__ == "__main__":
    unittest.main()
