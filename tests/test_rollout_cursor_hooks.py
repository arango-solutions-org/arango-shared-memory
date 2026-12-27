"""DB-free tests for Cursor hook rollout/merge behavior."""

import fnmatch
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "rollout_cursor_hooks.py"


def _load():
    spec = importlib.util.spec_from_file_location("rollout_cursor_hooks", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _exported_script(testcase):
    """The rollout in a plain copy of this repo. Run in place it asks origin whether the
    checkout is old, so these tests would need a network and fail on an older branch."""
    temp = tempfile.TemporaryDirectory()
    testcase.addCleanup(temp.cleanup)
    copy = Path(temp.name).resolve() / "export"
    (copy / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, copy / "scripts")
    shutil.copytree(REPO / "templates", copy / "templates",
                    ignore=shutil.ignore_patterns("__pycache__"))
    return copy / "scripts" / SCRIPT.name


class TestRolloutCursorHooks(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name) / "project"
        (self.project / ".claude" / "hooks").mkdir(parents=True)
        (self.project / ".claude" / "hooks" / "session_recall.py").write_text(
            "#!/usr/bin/env python3\n", encoding="utf-8"
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_discovery_requires_bootstrapped_session_hook(self):
        other = Path(self.temp.name) / "unrelated"
        other.mkdir()
        self.assertEqual(self.mod.discover(Path(self.temp.name)), [self.project])

    def test_discovery_skips_linked_worktrees(self):
        """A linked worktree uses its main checkout's hooks; refreshing it touched
        worktrees of an excluded project that EXCLUDED_PROJECTS could not name."""
        wt = Path(self.temp.name) / "cdf-feature"
        (wt / ".claude" / "hooks").mkdir(parents=True)
        (wt / ".claude" / "hooks" / "session_recall.py").write_text("", encoding="utf-8")
        (wt / ".git").write_text("gitdir: /src/cdf/.git/worktrees/cdf-feature\n",
                                 encoding="utf-8")
        sub = Path(self.temp.name) / "with-submodule-git"
        (sub / ".claude" / "hooks").mkdir(parents=True)
        (sub / ".claude" / "hooks" / "session_recall.py").write_text("", encoding="utf-8")
        (sub / ".git").write_text("gitdir: ../.git/modules/x\n", encoding="utf-8")
        self.assertEqual(self.mod.discover(Path(self.temp.name)), [self.project, sub])

    def test_discovery_skips_another_checkouts_templates(self):
        """Run from a worktree of this repo, the main checkout's templates/ is not ours."""
        other = Path(self.temp.name) / "arango-shared-memory"
        (other / "scripts").mkdir(parents=True)
        (other / "scripts" / "rollout_cursor_hooks.py").write_text("", encoding="utf-8")
        hooks = other / "templates" / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "session_recall.py").write_text("", encoding="utf-8")
        self.assertEqual(self.mod.discover(Path(self.temp.name)), [self.project])

    def test_discovers_a_skills_only_project(self):
        """A project with skills but no hooks must still be reachable.

        The old predicate required .claude/hooks/session_recall.py, so a half-installed
        project — skills placed, hooks never — was invisible to every rollout and could
        never be refreshed. That is precisely the population most likely to be stale.
        """
        skills_only = Path(self.temp.name) / "skills-only"
        (skills_only / ".claude" / "skills" / "prd-sync").mkdir(parents=True)
        (skills_only / ".claude" / "skills" / "prd-sync" / "SKILL.md").write_text(
            "# stale\n", encoding="utf-8")
        found = self.mod.discover(Path(self.temp.name))
        self.assertIn(skills_only, found)
        self.assertIn(self.project, found)

    def test_excluded_projects_are_never_discovered(self):
        """A named exclusion must survive every future --apply."""
        self.mod.EXCLUDED_PROJECTS = ("left-alone",)
        excluded = Path(self.temp.name) / "left-alone"
        (excluded / ".claude" / "hooks").mkdir(parents=True)
        (excluded / ".claude" / "hooks" / "session_recall.py").write_text("x\n", encoding="utf-8")
        found = self.mod.discover(Path(self.temp.name))
        self.assertNotIn(excluded, found, "excluded project was discovered")
        self.assertIn(self.project, found, "exclusion must not suppress other projects")

    def test_a_project_can_opt_out_with_a_marker_file(self):
        """Self-service opt-out, mirroring the .no-drift-gate bypass convention."""
        optout = Path(self.temp.name) / "opted-out"
        (optout / ".claude" / "hooks").mkdir(parents=True)
        (optout / ".claude" / "hooks" / "session_recall.py").write_text("x\n", encoding="utf-8")
        self.assertIn(optout, self.mod.discover(Path(self.temp.name)))
        (optout / self.mod.OPT_OUT_MARKER).write_text("", encoding="utf-8")
        self.assertNotIn(optout, self.mod.discover(Path(self.temp.name)))

    def test_discovery_still_ignores_unrelated_repos(self):
        """Widening the predicate must not widen the blast radius."""
        for name, rel in (("plain", None),
                          ("has-git", ".git/config"),
                          ("other-claude-skills", ".claude/skills/some-other-skill/SKILL.md")):
            repo = Path(self.temp.name) / name
            if rel is None:
                repo.mkdir()
            else:
                (repo / rel).parent.mkdir(parents=True)
                (repo / rel).write_text("x\n", encoding="utf-8")
            self.assertNotIn(repo, self.mod.discover(Path(self.temp.name)),
                             f"{name} should not be treated as bootstrapped")

    def test_merge_preserves_unrelated_cursor_hooks(self):
        existing = {
            "version": 1,
            "hooks": {
                "afterFileEdit": [{"command": ".cursor/hooks/format.sh"}],
                "beforeShellExecution": [{"command": ".cursor/hooks/network-gate.sh"}],
            },
        }
        template = json.loads(
            (REPO / "templates" / ".cursor" / "hooks.json").read_text(encoding="utf-8")
        )
        merged = self.mod.merged_hooks(existing, template)
        edit_commands = [entry["command"] for entry in merged["hooks"]["afterFileEdit"]]
        self.assertIn(".cursor/hooks/format.sh", edit_commands)
        self.assertIn("python3 .cursor/hooks/shared_memory_drift_queue.py", edit_commands)
        self.assertEqual(
            merged["hooks"]["beforeShellExecution"], existing["hooks"]["beforeShellExecution"]
        )

    def test_merge_preserves_unrelated_claude_settings(self):
        existing = {
            "hooks": {
                "PostToolUse": [{"matcher": "Write", "hooks": [{"command": "format"}]}]
            },
            "permissions": {"allow": ["Bash(pytest*)"]},
        }
        template = json.loads(
            (REPO / "templates" / ".claude" / "settings.json").read_text(encoding="utf-8")
        )
        merged = self.mod.merged_claude_settings(existing, template)
        self.assertEqual(merged["permissions"], existing["permissions"])
        self.assertEqual(len(merged["hooks"]["PostToolUse"]), 2)
        self.assertIn(
            "pattern-search",
            merged["hooks"]["PostToolUse"][1]["matcher"],
        )

    def test_merge_rewrites_the_cwd_relative_hook_commands_in_place(self):
        """A project bootstrapped before 2026-11-06 runs `python3 .claude/hooks/x.py`,
        which fails in every git worktree. The rollout used to refresh only the
        apply-tracker entry, so the worktree-aware commands never reached it; appending
        them instead would run each hook twice."""
        template = json.loads(
            (REPO / "templates" / ".claude" / "settings.json").read_text(encoding="utf-8")
        )
        old = {
            "hooks": {
                "SessionStart": [{"hooks": [
                    {"type": "command", "command": "python3 .claude/hooks/session_recall.py",
                     "timeout": 15}]}],
                "PostToolUse": [
                    {"matcher": "Write|Edit", "hooks": [
                        {"type": "command", "command": "python3 .claude/hooks/drift_queue.py"},
                        {"type": "command", "command": "ruff format"}]},
                    {"matcher": "mcp__arangodb-memory-mcp__(pattern-search|pattern-applied)",
                     "hooks": [{"type": "command",
                                "command": "python3 .claude/hooks/pattern_apply_tracker.py"}]},
                ],
                "Stop": [{"hooks": [
                    {"type": "command", "command": "python3 .claude/hooks/capture_candidates.py",
                     "timeout": 10},
                    {"type": "command", "command": "bash .claude/hooks/drift_stop_gate.sh"}]}],
            },
            "permissions": {"allow": ["Bash(pytest*)"]},
        }
        merged = self.mod.merged_claude_settings(old, template)

        def commands(settings):
            return [h["command"] for groups in settings["hooks"].values()
                    for g in groups for h in g["hooks"]]

        wanted = set(commands(template))
        canonical = [c for c in commands(merged) if ".claude/hooks/" in c]
        self.assertEqual(sorted(canonical), sorted(wanted), "every canonical hook, once")
        self.assertIn("ruff format", commands(merged))
        self.assertEqual(merged["hooks"]["PostToolUse"][0]["matcher"], "Write|Edit")
        self.assertEqual(merged["permissions"], old["permissions"])
        self.assertEqual(self.mod.merged_claude_settings(merged, template), merged)

    def test_apply_syncs_skills_into_subdirectories(self):
        """Skills must refresh, and must land in their nested paths.

        This tool synced only hooks for its whole life; bootstrap_project.sh places
        skills once and skips existing files, so skills drifted silently and
        permanently — 29 of 32 deployed prd-sync/SKILL.md copies were stale, one by
        140 lines. Unlike hooks, skills carry a subdirectory, so a flat copy would
        put them in the wrong place or crash on a missing parent.
        """
        stamp = "20260825_000000"
        status, changes = self.mod.install(self.project, apply=True, stamp=stamp)
        self.assertEqual(status, "updated")

        skills = self.project / ".claude" / "skills"
        for rel in self.mod.CLAUDE_SKILL_FILES:
            src = self.mod.CLAUDE_TEMPLATE_ROOT / "skills" / rel
            if not src.exists():
                continue
            dst = skills / rel
            self.assertTrue(dst.is_file(), f"{rel} not installed")
            self.assertEqual(dst.read_bytes(), src.read_bytes(), f"{rel} content differs")
            self.assertIn(f".claude/skills/{rel}", changes)

        # a second pass must be a no-op, not a re-copy
        status2, changes2 = self.mod.install(self.project, apply=True, stamp=stamp)
        self.assertNotIn(status2, ("error",))
        self.assertEqual([c for c in changes2 if c.startswith(".claude/skills/")], [])

    def test_apply_backs_up_a_drifted_skill_before_overwriting(self):
        """A stale skill is replaced, but never without a recoverable copy."""
        stamp = "20260825_000001"
        rel = "prd-sync/SKILL.md"
        dst = self.project / ".claude" / "skills" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text("# an old, drifted skill\n", encoding="utf-8")

        self.mod.install(self.project, apply=True, stamp=stamp)
        backup = dst.with_name(f"{dst.name}.pre-update.{stamp}")
        self.assertTrue(backup.is_file(), "no backup written before overwrite")
        self.assertEqual(backup.read_text(encoding="utf-8"), "# an old, drifted skill\n")
        self.assertNotEqual(dst.read_text(encoding="utf-8"), "# an old, drifted skill\n")

    def test_apply_installs_hooks_and_is_idempotent(self):
        status, _ = self.mod.install(self.project, apply=True, stamp="test")
        self.assertEqual(status, "updated")
        self.assertTrue((self.project / ".cursor" / "hooks.json").is_file())
        mode = (
            self.project / ".cursor" / "hooks" / self.mod.CURSOR_HOOK_FILES[0]
        ).stat().st_mode
        self.assertTrue(mode & 0o100)
        self.assertIn(
            ".cursor/.shared-memory-sessions/",
            (self.project / ".gitignore").read_text(encoding="utf-8"),
        )

        status, changes = self.mod.install(self.project, apply=True, stamp="test2")
        self.assertEqual((status, changes), ("unchanged", []))

    def test_apply_installs_and_refreshes_the_estate_rules(self):
        """A verbatim rule lands in .cursor/rules, a drifted copy is backed up, and
        a second pass is a no-op.

        bootstrap_project.sh places a rule once and skips existing files, so without
        this a rule fixed in templates/ would never reach a project bootstrapped
        before the fix.
        """
        rel = ".cursor/rules/fix-upstream-dont-fork.mdc"
        self.assertIn("fix-upstream-dont-fork.mdc", self.mod.CURSOR_RULE_FILES)
        src = self.mod.TEMPLATE_ROOT / "rules" / "fix-upstream-dont-fork.mdc"
        dst = self.project / rel

        status, changes = self.mod.install(self.project, apply=True, stamp="r1")
        self.assertEqual(status, "updated")
        self.assertIn(rel, changes)
        self.assertEqual(dst.read_bytes(), src.read_bytes())
        self.assertFalse(dst.stat().st_mode & 0o100, "a rule is a document, not executable")

        dst.write_text("# an old, drifted rule\n", encoding="utf-8")
        _, changes = self.mod.install(self.project, apply=True, stamp="r2")
        self.assertIn(rel, changes)
        backup = dst.with_name(f"{dst.name}.pre-update.r2")
        self.assertEqual(backup.read_text(encoding="utf-8"), "# an old, drifted rule\n")
        self.assertEqual(dst.read_bytes(), src.read_bytes())
        self.assertIn(
            ".cursor/rules/*.mdc.pre-update.*",
            (self.project / ".gitignore").read_text(encoding="utf-8"),
        )

        _, changes = self.mod.install(self.project, apply=True, stamp="r3")
        self.assertNotIn(rel, changes)

    def test_the_rendered_workflow_rule_is_not_refreshed(self):
        """workflow.mdc is rendered per project; comparing it byte-for-byte with the
        template would overwrite every project's PRD path."""
        self.assertNotIn("workflow.mdc", self.mod.CURSOR_RULE_FILES)

    def test_every_hook_the_stop_gate_names_is_shipped(self):
        """The gate runs its helper scripts with `|| true`, so a missing one fails silently.

        reconcile_drift_queue.py was added to templates and to the gate but to neither
        installer, so projects set up by them never received it.
        """
        gate = (REPO / "templates/.claude/hooks/drift_stop_gate.sh").read_text(encoding="utf-8")
        bootstrap = (REPO / "scripts/bootstrap_project.sh").read_text(encoding="utf-8")
        # `$HOOK_DIR/x.py` is how the gate names a sibling now: the same script runs
        # copied into <project>/.claude/hooks and from the shared-memory plugin, where
        # the project has no .claude/hooks at all.
        named = set(re.findall(r"(?:\.claude/hooks|\$HOOK_DIR)/(\w+\.py)", gate))
        self.assertIn("reconcile_drift_queue.py", named)
        for name in sorted(named):
            self.assertIn(name, self.mod.CLAUDE_HOOK_FILES)
            self.assertTrue(f'place ".claude/hooks/{name}"' in bootstrap,
                            f"bootstrap_project.sh never places {name}")
        # The reconciler imports classify/enqueue, which older drift_queue.py copies lack.
        self.assertIn("drift_queue.py", self.mod.CLAUDE_HOOK_FILES)


class TestAVersionedProjectIsReportedAndUpdatedByPullRequest(unittest.TestCase):
    """contextual-data-fabric delivers .claude/ to its team through git.

    Excluding it let its copies fall behind with nothing reporting it. Treating it like
    the others would let the post-merge hook modify tracked files in a shared checkout.
    """

    STALE = "# an old hook\n"

    def setUp(self):
        self.mod = _load()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.script = _exported_script(self)
        self.versioned = self._project(self.root / self.mod.VERSIONED_PROJECTS[0])
        self.ordinary = self._project(self.root / "ordinary")

    def _project(self, path):
        (path / ".claude" / "hooks").mkdir(parents=True)
        (path / ".claude" / "hooks" / "session_recall.py").write_text(self.STALE, encoding="utf-8")
        (path / ".gitignore").write_text("build/\n", encoding="utf-8")
        # Present and stale, so refreshing it reaches the backup rule for settings too.
        (path / ".claude" / "settings.json").write_text(
            '{"permissions": {"allow": ["Bash(x)"]}}\n', encoding="utf-8")
        return path

    def _run(self, *args):
        # A home with no ~/code, the default --root: not everyone keeps their repos there.
        return subprocess.run([sys.executable, str(self.script), *map(str, args)],
                              capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.root)})

    def _files(self, project):
        return {str(p.relative_to(project)): p.read_bytes()
                for p in project.rglob("*") if p.is_file()}

    def test_a_bulk_apply_reports_it_and_writes_nothing(self):
        before = self._files(self.versioned)
        out = self._run("--root", self.root, "--apply")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("needs-pr=1", out.stdout)
        self.assertEqual(self._files(self.versioned), before)
        self.assertIn("updated=1", out.stdout, "control: the ordinary project is refreshed")
        self.assertNotEqual((self.ordinary / ".claude/hooks/session_recall.py").read_text(
            encoding="utf-8"), self.STALE)

    def test_check_counts_it_and_names_a_fix_that_works(self):
        self._run("--root", self.root, "--apply")
        out = self._run("--root", self.root, "--check")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("behind=1", out.stdout)
        self.assertIn("--project <worktree> --apply", out.stdout)
        self.assertNotIn("run: python3 scripts/rollout_cursor_hooks.py --apply", out.stdout,
                         "a bulk --apply does not fix a versioned project")
        self._run("--project", self.versioned, "--apply")
        self.assertEqual(self._run("--root", self.root, "--check").returncode, 0)

    def test_check_still_names_the_bulk_fix_for_an_ordinary_project(self):
        self._run("--project", self.versioned, "--apply")
        out = self._run("--root", self.root, "--check")
        self.assertIn("run: python3 scripts/rollout_cursor_hooks.py --apply", out.stdout)
        self.assertNotIn("--project <worktree>", out.stdout)

    def test_named_it_is_refreshed_under_claude_only(self):
        out = self._run("--project", self.versioned, "--apply")
        self.assertEqual(out.returncode, 0, out.stderr)
        files = self._files(self.versioned)
        for name in self.mod.CLAUDE_HOOK_FILES:
            self.assertEqual(files[f".claude/hooks/{name}"],
                             (REPO / "templates/.claude/hooks" / name).read_bytes())
        self.assertEqual(files[".gitignore"], b"build/\n",
                         "an ignore line would hide the next new hook from its commit")
        self.assertEqual([f for f in files if ".pre-update." in f], [])
        settings = json.loads(files[".claude/settings.json"])
        self.assertEqual(settings["permissions"], {"allow": ["Bash(x)"]})
        self.assertIn("PostToolUse", settings["hooks"], "control: settings were refreshed")
        self.assertFalse((self.versioned / ".cursor").exists())
        self.assertEqual(self._files(self.ordinary)[".claude/hooks/session_recall.py"],
                         self.STALE.encode(), "--project must touch only that project")

    def test_a_worktree_of_it_is_recognised_whatever_its_name(self):
        worktree = self._project(self.root / "refresh-hooks")
        (worktree / ".git").write_text(
            f"gitdir: {self.versioned}/.git/worktrees/refresh-hooks\n", encoding="utf-8")
        other = self._project(self.root / "other-worktree")
        (other / ".git").write_text(
            f"gitdir: {self.ordinary}/.git/worktrees/other-worktree\n", encoding="utf-8")
        self.assertTrue(self.mod.is_versioned(worktree))
        self.assertFalse(self.mod.is_versioned(other))
        self._run("--project", worktree, "--apply")
        self.assertFalse((worktree / ".cursor").exists())
        self.assertEqual((worktree / ".gitignore").read_text(encoding="utf-8"), "build/\n")

    def test_naming_a_project_does_not_override_its_opt_out(self):
        (self.versioned / self.mod.OPT_OUT_MARKER).write_text("", encoding="utf-8")
        before = self._files(self.versioned)
        self.assertNotEqual(self._run("--project", self.versioned, "--apply").returncode, 0)
        self.assertEqual(self._files(self.versioned), before)


class TestItDoesNotAskProjectsToVersionWhatItOverwrites(unittest.TestCase):
    """9 of 30 projects tracked the Cursor hook scripts this tool rewrites. Their
    copies then follow the branch: checking out anything older than the last refresh
    reverts the hooks on disk, the next rollout restores them, and the tree is dirty
    again -- agentic-graph-analytics did precisely that on 2026-12-01, hours after
    its refresh was committed. The estate's own rule for this is already written
    down, in fix-upstream-dont-fork.mdc."""

    def setUp(self):
        self.mod = _load()

    def test_every_cursor_hook_it_overwrites_is_ignored(self):
        self.assertTrue(self.mod.CURSOR_HOOK_FILES, "nothing to check")
        for name in self.mod.CURSOR_HOOK_FILES:
            path = f".cursor/hooks/{name}"
            with self.subTest(hook=name):
                self.assertTrue(
                    any(fnmatch.fnmatch(path, pat) for pat in self.mod.IGNORE_LINES),
                    f"{path} is rewritten on every rollout but projects are still "
                    f"asked to version it")

    def test_the_hooks_manifest_it_rewrites_is_ignored(self):
        """install() rewrites .cursor/hooks.json whenever a template command changes,
        so versioning it reproduces the hook scripts' churn on the manifest itself.
        All 30 projects held only this tool's four entries when the line was added."""
        self.assertTrue(
            any(fnmatch.fnmatch(".cursor/hooks.json", pat)
                for pat in self.mod.IGNORE_LINES),
            ".cursor/hooks.json is rewritten on every rollout but projects are "
            "still asked to version it")

    def test_the_estate_rule_stays_versioned(self):
        """Not an oversight, and briefly got this wrong. The tool does overwrite
        .cursor/rules/fix-upstream-dont-fork.mdc, but arango-cypher-py,
        arango-entity-resolution, arango-schema-analyzer, arango-sparql-py and r2g
        each ship a tracked tests/test_upstream_markers.py ending in

            rule = RULE.read_text(encoding="utf-8")

        with no existence guard, so a clone without the file fails CI. Overwriting a
        file is not sufficient reason to ignore it -- nothing in a clone may read it."""
        self.assertNotIn(".cursor/rules/fix-upstream-dont-fork.mdc",
                         self.mod.IGNORE_LINES,
                         "five projects' tests read this file out of the clone")

    def test_a_project_s_own_rules_are_left_alone(self):
        """The rule must be ignored by name, never as `.cursor/rules/*.mdc`. Every one
        of the 30 bootstrapped projects keeps rules of its own in that directory --
        workflow.mdc is in all of them -- and those are the project's writing."""
        for path in (".cursor/rules/workflow.mdc",
                     ".cursor/rules/ui-architecture.mdc",
                     ".cursor/rules/test-what-you-touch.mdc",
                     ".cursor/rules/000-project-context.mdc"):
            with self.subTest(path=path):
                self.assertFalse(
                    any(fnmatch.fnmatch(path, pat) for pat in self.mod.IGNORE_LINES),
                    f"{path} belongs to the project, not to this tool")

    def test_the_rest_of_the_cursor_directory_is_left_alone(self):
        """The manifest rule must name one file. A project's MCP config and its own
        rules live beside it and are none of this tool's business."""
        for path in (".cursor/mcp.json",
                     ".cursor/environment.json",
                     ".cursor/rules/team-conventions.mdc"):
            with self.subTest(path=path):
                self.assertFalse(
                    any(fnmatch.fnmatch(path, pat) for pat in self.mod.IGNORE_LINES),
                    f"{path} belongs to the project, not to this tool")

    def test_a_hook_it_does_not_own_is_left_alone(self):
        """merge_hooks preserves unrelated Cursor hooks, so the ignore rule must not
        be `.cursor/hooks/*` -- that would quietly stop a project versioning its own."""
        for path in (".cursor/hooks/team_lint_gate.py",
                     ".cursor/hooks/shared_notes.py"):
            with self.subTest(path=path):
                self.assertFalse(
                    any(fnmatch.fnmatch(path, pat) for pat in self.mod.IGNORE_LINES),
                    f"{path} belongs to the project, not to this tool")


if __name__ == "__main__":
    unittest.main()
