"""The shared-memory hooks and skills, shipped as a Claude Code plugin.

``templates/.claude`` is BOTH the source the copy installers (bootstrap_project.sh,
rollout_cursor_hooks.py) place into projects AND the root of the ``shared-memory``
plugin that ``.claude-plugin/marketplace.json`` serves. One tree, two installs, so a fix
cannot reach one and miss the other -- the delivery defect this repo has shipped more
than once.

What has to hold for that to be true:

  * the marketplace points at the plugin, and the plugin is named what it claims;
  * ``hooks/hooks.json`` (plugin) registers exactly the hooks ``settings.json`` (copy)
    does -- same events, matchers, scripts and timeouts -- or the two installs behave
    differently and nobody notices which one a teammate has;
  * the dispatcher ``hooks/run.sh`` keeps the opt-in doors of the copied wrapper, and
    DEFERS to a project that still carries the copied hooks: Claude Code runs a plugin
    hook and a settings hook side by side, so without deferral every edit queues twice
    and the Stop gate blocks twice;
  * nothing a hook or skill runs is addressed as if the scripts lived in the project.
    Under the plugin they live in the plugin cache, and the project has none of them.

Every silence assertion is paired with a positive control on the same fixture, as in
test_unconfigured_people_are_left_alone.py: a dispatcher that broke for an unrelated
reason would otherwise make the whole file pass.

Stdlib-only like the other guards here: CI installs no dependencies.
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(REPO, "templates", ".claude")
HOOKS = os.path.join(PLUGIN, "hooks")
SKILLS = os.path.join(PLUGIN, "skills")
SETTINGS = os.path.join(PLUGIN, "settings.json")
HOOKS_JSON = os.path.join(HOOKS, "hooks.json")
RUN_SH = os.path.join(HOOKS, "run.sh")
MARKETPLACE = os.path.join(REPO, ".claude-plugin", "marketplace.json")

#: Refused on every machine, so no test here can reach a real database.
NOWHERE = "http://127.0.0.1:9"


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _signature(doc, script_of):
    """{(event, matcher, script, timeout)} for every hook a settings-shaped doc registers."""
    out = set()
    for event, groups in (doc.get("hooks") or {}).items():
        for group in groups:
            for hook in group.get("hooks") or []:
                out.add((event, group.get("matcher"), script_of(hook["command"]),
                         hook.get("timeout")))
    return out


def _copied_script(command):
    return command.split("f=.claude/hooks/", 1)[1].split(";", 1)[0]


def _plugin_script(command):
    return command.rsplit(" ", 1)[1]


class TestManifests(unittest.TestCase):
    def test_the_marketplace_serves_the_plugin_from_this_tree(self):
        market = _load(MARKETPLACE)
        self.assertTrue(market.get("name"))
        self.assertTrue((market.get("owner") or {}).get("name"))
        entries = market.get("plugins") or []
        self.assertEqual([e.get("name") for e in entries], ["shared-memory"])
        source = entries[0]["source"]
        self.assertTrue(source.startswith("./"), "a relative source must start with ./")
        root = os.path.normpath(os.path.join(REPO, source))
        self.assertEqual(root, os.path.normpath(PLUGIN),
                         "the plugin must be the tree the copy installers ship, not a copy")
        manifest = _load(os.path.join(root, ".claude-plugin", "plugin.json"))
        self.assertEqual(manifest.get("name"), "shared-memory")

    def test_every_skill_has_frontmatter_naming_its_directory(self):
        """A skill without a description is listed by its heading ("PRD Sync Skill")."""
        for name in sorted(os.listdir(SKILLS)):
            path = os.path.join(SKILLS, name, "SKILL.md")
            if not os.path.isfile(path):
                continue
            with self.subTest(skill=name):
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
                self.assertTrue(text.startswith("---\n"), "no frontmatter")
                head = text.split("---\n", 2)[1]
                self.assertRegex(head, rf"(?m)^name: {re.escape(name)}$")
                desc = re.search(r"(?m)^description: (.+)$", head)
                self.assertIsNotNone(desc, "no description")
                value = desc.group(1)
                # A plain scalar with ": " in it is a YAML error; quote it.
                if ": " in value:
                    self.assertTrue(value.startswith('"') and value.endswith('"'),
                                    "a description containing ': ' must be quoted")


class TestHooksParity(unittest.TestCase):
    def test_the_plugin_registers_exactly_the_copied_hooks(self):
        copied = _signature(_load(SETTINGS), _copied_script)
        plugin = _signature(_load(HOOKS_JSON), _plugin_script)
        self.assertTrue(copied, "parsed no copied hooks -- the parser is broken")
        self.assertEqual(plugin, copied,
                         "hooks.json and settings.json disagree; a teammate's behaviour "
                         "would depend on which install they have")

    def test_every_plugin_hook_goes_through_the_dispatcher(self):
        for event, _, script, _ in _signature(_load(HOOKS_JSON), _plugin_script):
            with self.subTest(event=event, script=script):
                self.assertTrue(os.path.isfile(os.path.join(HOOKS, script)))
                self.assertNotEqual(script, "run.sh")
        for groups in _load(HOOKS_JSON)["hooks"].values():
            for group in groups:
                for hook in group["hooks"]:
                    self.assertTrue(hook["command"].startswith(
                        'bash "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" '), hook["command"])


class _Dispatch:
    """A plugin install holding run.sh and a probe script that records its stdin."""

    PROBE = ("import os, sys\n"
             "with open(os.environ['PROBE_OUT'], 'w') as fh:\n"
             "    fh.write(sys.stdin.read())\n")

    def __enter__(self):
        self.dir = tempfile.mkdtemp()
        self.hooks = os.path.join(self.dir, "plugin", "hooks")
        os.makedirs(self.hooks)
        shutil.copy(RUN_SH, self.hooks)
        with open(os.path.join(self.hooks, "probe.py"), "w", encoding="utf-8") as fh:
            fh.write(self.PROBE)
        self.home = os.path.join(self.dir, "home")
        self.project = os.path.join(self.dir, "proj")
        os.makedirs(self.home)
        os.makedirs(self.project)
        self.out = os.path.join(self.dir, "probe.out")
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.dir, ignore_errors=True)

    def settings(self, name, script, root=None):
        path = os.path.join(root or self.project, ".claude", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cmd = (f'f=.claude/hooks/{script}; for d in "$CLAUDE_PROJECT_DIR" .; do '
               'exec python3 "$d/$f"; done')
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"hooks": {"Stop": [{"hooks": [{"type": "command",
                                                      "command": cmd}]}]}}, fh)

    def run(self, script="probe.py", configured=True, project=None, **extra):
        if os.path.exists(self.out):
            os.remove(self.out)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": self.home,
               "PROBE_OUT": self.out,
               "CLAUDE_PROJECT_DIR": project or self.project}
        if configured:
            env["ARANGO_HOSTS"] = NOWHERE
        env.update(extra)
        proc = subprocess.run(["bash", os.path.join(self.hooks, "run.sh"), script],
                              input='{"session_id": "s1"}', capture_output=True,
                              text=True, env=env, timeout=30, check=False)
        self.assertion_context = proc
        ran = os.path.exists(self.out)
        payload = None
        if ran:
            with open(self.out, encoding="utf-8") as fh:
                payload = fh.read()
        return proc.returncode, ran, payload


class TestDispatcher(unittest.TestCase):
    def test_configured_runs_the_script_with_the_payload(self):
        """Positive control for everything below."""
        with _Dispatch() as d:
            code, ran, payload = d.run()
            self.assertEqual(code, 0)
            self.assertTrue(ran, d.assertion_context.stderr)
            self.assertEqual(json.loads(payload), {"session_id": "s1"})

    def test_unconfigured_people_are_left_alone(self):
        with _Dispatch() as d:
            self.assertEqual(d.run(configured=False)[:2], (0, False))
            # Control: the same person, once the memory server is in their MCP config.
            with open(os.path.join(d.home, ".claude.json"), "w", encoding="utf-8") as fh:
                json.dump({"mcpServers": {"arangodb-memory-mcp": {"command": "x"}}}, fh)
            self.assertEqual(d.run(configured=False)[:2], (0, True))

    def test_the_off_switch_silences_a_configured_person(self):
        with _Dispatch() as d:
            self.assertEqual(d.run(SHARED_MEMORY_HOOKS="0")[:2], (0, False))
            self.assertEqual(d.run(SHARED_MEMORY_HOOKS="1")[:2], (0, True))

    def test_defers_to_hooks_copied_into_the_project(self):
        for name in ("settings.json", "settings.local.json"):
            with self.subTest(settings=name), _Dispatch() as d:
                d.settings(name, "other.py")
                self.assertTrue(d.run()[1], "deferred to a copy of a DIFFERENT hook")
                d.settings(name, "probe.py")
                self.assertEqual(d.run()[:2], (0, False),
                                 f"plugin and copied hook would both fire ({name})")

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_defers_to_a_copy_in_the_main_checkout_of_a_worktree(self):
        with _Dispatch() as d:
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                   "commit.gpgsign=false"]
            subprocess.run(["git", "init", "-q", d.project], check=True)
            subprocess.run(git + ["-C", d.project, "commit", "-q", "--allow-empty", "-m",
                                  "i"], check=True)
            tree = os.path.join(d.dir, "wt")
            subprocess.run(["git", "-C", d.project, "worktree", "add", "-q", tree],
                           check=True)
            self.assertTrue(d.run(project=tree)[1], "control: no copy anywhere")
            d.settings("settings.json", "probe.py")
            self.assertEqual(d.run(project=tree)[:2], (0, False))

    def test_refuses_anything_but_a_file_name_in_its_own_directory(self):
        with _Dispatch() as d:
            os.makedirs(os.path.join(d.hooks, "sub"))
            shutil.copy(os.path.join(d.hooks, "probe.py"), os.path.join(d.hooks, "sub"))
            shutil.copy(os.path.join(d.hooks, "probe.py"), os.path.join(d.dir, "plugin"))
            for bad in ("sub/probe.py", "../probe.py", "", ".probe.py", "missing.py"):
                with self.subTest(arg=bad):
                    self.assertEqual(d.run(script=bad)[:2], (0, False))


class _PluginProject:
    """The real hooks installed as a plugin, and a project that holds none of them."""

    def __enter__(self):
        self.dir = tempfile.mkdtemp()
        self.hooks = os.path.join(self.dir, "plugin", "hooks")
        shutil.copytree(HOOKS, self.hooks, ignore=shutil.ignore_patterns("__pycache__"))
        self.project = os.path.join(self.dir, "proj")
        os.makedirs(self.project)
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.dir, ignore_errors=True)

    def gate(self, payload):
        env = {"PATH": os.environ.get("PATH", ""), "HOME": self.dir,
               "ARANGO_HOSTS": NOWHERE, "CLAUDE_PROJECT_DIR": self.project}
        proc = subprocess.run(["bash", os.path.join(self.hooks, "drift_stop_gate.sh")],
                              input=json.dumps(payload), capture_output=True, text=True,
                              cwd=self.project, env=env, timeout=60, check=False)
        return proc.stdout.strip()


class TestHooksRunFromOutsideTheProject(unittest.TestCase):
    def test_the_gate_names_the_dismiss_script_where_it_is_installed(self):
        with _PluginProject() as p:
            state = os.path.join(p.project, ".claude", ".shared-memory-sessions")
            os.makedirs(state)
            with open(os.path.join(state, "s1.json"), "w", encoding="utf-8") as fh:
                json.dump({"surfaced_keys": ["k1"]}, fh)
            out = p.gate({"session_id": "s1"})
            self.assertTrue(out, "the gate did not read the session state at all")
            reason = json.loads(out)["reason"]
            self.assertIn(os.path.join(p.hooks, "dismiss_surfaced.py"), reason)
            self.assertNotIn(os.path.join(p.project, ".claude", "hooks"), reason)

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_the_gate_runs_the_reconciler_installed_beside_it(self):
        """An edit no PostToolUse hook saw is still caught: the gate found its sibling."""
        with _PluginProject() as p:
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                   "commit.gpgsign=false", "-C", p.project]
            subprocess.run(["git", "init", "-q", p.project], check=True)
            with open(os.path.join(p.project, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")
            subprocess.run(git + ["add", "-A"], check=True)
            subprocess.run(git + ["commit", "-q", "-m", "i"], check=True)
            self.assertEqual(p.gate({"session_id": "s1"}), "", "control: nothing changed")
            with open(os.path.join(p.project, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("x = 2\n")
            out = p.gate({"session_id": "s1"})
            self.assertTrue(out, "the reconciler did not run from the plugin directory")
            self.assertEqual(json.loads(out)["decision"], "block")

    def test_a_bypass_file_in_the_project_covers_the_reconciler(self):
        with _PluginProject() as p:
            spec = importlib.util.spec_from_file_location(
                "reconcile_under_plugin", os.path.join(p.hooks, "reconcile_drift_queue.py"))
            mod = importlib.util.module_from_spec(spec)
            import sys
            sys.path.insert(0, p.hooks)
            try:
                spec.loader.exec_module(mod)
            finally:
                sys.path.remove(p.hooks)
            cwd, env = os.getcwd(), os.environ.get("CLAUDE_PROJECT_DIR")
            elsewhere = tempfile.mkdtemp()
            try:
                os.chdir(elsewhere)
                os.environ["CLAUDE_PROJECT_DIR"] = p.project
                self.assertFalse(mod.bypassed(), "control: no bypass file anywhere")
                open(os.path.join(p.project, ".no-drift-gate"), "w").close()
                self.assertTrue(mod.bypassed())
            finally:
                os.chdir(cwd)
                shutil.rmtree(elsewhere, ignore_errors=True)
                if env is None:
                    os.environ.pop("CLAUDE_PROJECT_DIR", None)
                else:
                    os.environ["CLAUDE_PROJECT_DIR"] = env


class TestSkillsArePortable(unittest.TestCase):
    #: A command that runs a script by its path inside the project's .claude/.
    CWD_RELATIVE = re.compile(r"python3\s+\"?\.claude/(?:hooks|skills)/")
    SKILL_DIR = re.compile(r"\$\{CLAUDE_SKILL_DIR\}/([A-Za-z0-9_./-]+\.(?:py|sh))")

    def _skills(self):
        for name in sorted(os.listdir(SKILLS)):
            path = os.path.join(SKILLS, name, "SKILL.md")
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    yield name, fh.read()

    def test_no_skill_runs_a_script_by_a_project_relative_path(self):
        for name, text in self._skills():
            with self.subTest(skill=name):
                self.assertIsNone(self.CWD_RELATIVE.search(text),
                                  "use ${CLAUDE_SKILL_DIR}: under the plugin the project "
                                  "has no .claude/hooks or .claude/skills")

    def test_every_skill_dir_path_resolves_in_both_layouts(self):
        found = 0
        for name, text in self._skills():
            for rel in self.SKILL_DIR.findall(text):
                found += 1
                with self.subTest(skill=name, path=rel):
                    self.assertTrue(os.path.isfile(
                        os.path.normpath(os.path.join(SKILLS, name, rel))))
        self.assertGreaterEqual(found, 2, "scanner found no ${CLAUDE_SKILL_DIR} paths")


if __name__ == "__main__":
    unittest.main()
