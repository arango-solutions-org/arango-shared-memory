"""Merging a template change must not leave 30 checkouts running the old one.

The projects hold plain file copies, and `rollout_cursor_hooks.py` is a command
someone has to remember. Three times in twelve days -- 2026-11-19 (#20), 11-20 (#21),
11-24 (#22) -- a hook fix sat on master while every bootstrapped checkout ran the
version it replaced, and nothing anywhere reported it. Each time the gap was found by
a human happening to ask, which is not a mechanism.

Two things are guarded here:

  * `--check`, which turns "are they current?" into an exit code any cron job, CI
    step or person can ask for;
  * the post-merge hook, which makes a merge that changes templates/ deploy itself.

Every silence assertion below is paired with a positive control, because a hook that
quietly stopped running, or a check that stopped detecting, would otherwise make this
file pass while the problem came straight back.

Stdlib-only and source-level like the other guards here: CI installs no dependencies.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROLLOUT = os.path.join(REPO, "scripts", "rollout_cursor_hooks.py")
INSTALLER = os.path.join(REPO, "scripts", "install_rollout_on_merge.sh")


def _module():
    spec = importlib.util.spec_from_file_location("rollout", ROLLOUT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          timeout=60, check=True,
                          env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))


def _bootstrapped(root, name):
    """A project the rollout will discover, holding the CURRENT templates."""
    proj = os.path.join(root, name)
    shutil.copytree(os.path.join(REPO, "templates", ".claude"),
                    os.path.join(proj, ".claude"),
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(os.path.join(REPO, "templates", ".cursor"),
                    os.path.join(proj, ".cursor"),
                    ignore=shutil.ignore_patterns("__pycache__", "workflow.mdc"))
    # The rollout also keeps .gitignore current, so a fixture without these lines
    # reads as "behind" and every test here would pass for the wrong reason.
    with open(os.path.join(proj, ".gitignore"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(_module().IGNORE_LINES) + "\n")
    return proj


def _exported(base):
    """This repo's rollout and templates as plain files under *base*; returns the copy.

    Run in place the script asks origin whether the checkout is old, so its tests would
    need a network and would fail on any branch that is behind."""
    copy = os.path.join(base, "shared-memory")
    os.makedirs(os.path.join(copy, "scripts"))
    shutil.copy2(ROLLOUT, os.path.join(copy, "scripts"))
    shutil.copytree(os.path.join(REPO, "templates"), os.path.join(copy, "templates"),
                    ignore=shutil.ignore_patterns("__pycache__"))
    return copy


class TestTheCheckModeAnswersInAnExitCode(unittest.TestCase):
    def _run(self, root, *args):
        return subprocess.run(["python3", self.script, "--root", root, *args],
                              capture_output=True, text=True, timeout=120)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "code")
        os.makedirs(self.root)
        self.script = os.path.join(_exported(self._tmp.name), "scripts",
                                   "rollout_cursor_hooks.py")
        self.proj = _bootstrapped(self.root, "proj")

    def test_a_current_estate_exits_zero(self):
        r = self._run(self.root, "--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("behind=0", r.stdout)

    def test_a_stale_project_exits_one_and_is_named(self):
        target = os.path.join(self.proj, ".claude", "hooks", "pattern_apply_tracker.py")
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("\n# an older version\n")
        r = self._run(self.root, "--check")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("behind=1", r.stdout)
        self.assertIn("proj", r.stdout)
        self.assertIn("pattern_apply_tracker.py", r.stdout,
                      "the check says a project is behind without saying on what")

    def test_a_broken_project_exits_two_not_one(self):
        """An unreadable project is not the same as a stale one, and a cron job
        that cannot tell them apart will silence the wrong alarm."""
        with open(os.path.join(self.proj, ".claude", "settings.json"), "w",
                  encoding="utf-8") as fh:
            fh.write("{ not json")
        r = self._run(self.root, "--check")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("error", r.stdout)

    def test_check_never_writes(self):
        target = os.path.join(self.proj, ".claude", "hooks", "pattern_apply_tracker.py")
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("\n# an older version\n")
        with open(target, encoding="utf-8") as fh:
            before = fh.read()
        self._run(self.root, "--check")
        with open(target, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), before,
                             "--check modified a project; it reports, not deploys")

    def test_check_and_apply_together_are_refused(self):
        r = self._run(self.root, "--check", "--apply")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--check", r.stderr)

    def test_the_default_run_still_exits_zero_on_a_stale_estate(self):
        """The dry run's contract is unchanged: --check is what carries the signal."""
        with open(os.path.join(self.proj, ".claude", "hooks",
                               "pattern_apply_tracker.py"), "a", encoding="utf-8") as fh:
            fh.write("\n# older\n")
        self.assertEqual(self._run(self.root).returncode, 0)

    def test_one_definition_of_current_is_shared(self):
        """verify.py and the hook both ask stale_projects(); it must agree with the CLI."""
        mod = _module()
        from pathlib import Path
        stale, errored, total = mod.stale_projects(Path(self.root))
        self.assertEqual((len(stale), len(errored), total), (0, 0, 1))
        with open(os.path.join(self.proj, ".claude", "hooks",
                               "pattern_apply_tracker.py"), "a", encoding="utf-8") as fh:
            fh.write("\n# older\n")
        stale, errored, total = mod.stale_projects(Path(self.root))
        self.assertEqual((len(stale), len(errored), total), (1, 0, 1))


class TestAnOldCheckoutIsNotTrusted(unittest.TestCase):
    """2026-12-27: a checkout three commits old called 30 current projects behind, and
    the --apply it printed would have put the old hooks back on all of them.

    Real git throughout: a bare remote, a clone that is up to date, and one that is not.
    """

    TRACKER = os.path.join("templates", ".claude", "hooks", "pattern_apply_tracker.py")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = os.path.realpath(tmp.name)
        self.root = os.path.join(self.base, "code")
        os.makedirs(self.root)
        self.fresh = _exported(self.base)
        self.remote = os.path.join(self.base, "remote.git")
        _git(self.base, "init", "-q", "--bare", "-b", "master", self.remote)
        _git(self.fresh, "init", "-q", "-b", "master")
        _git(self.fresh, "remote", "add", "origin", self.remote)
        self._commit(self.fresh, "base")
        self.old = os.path.join(self.base, "old")
        _git(self.base, "clone", "-q", self.remote, self.old)
        self.proj = _bootstrapped(self.root, "proj")

    def _commit(self, repo, message, push=True):
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", message)
        if push:
            _git(repo, "push", "-q", "origin", "HEAD:master")

    def _append(self, repo, path, text):
        with open(os.path.join(repo, path), "a", encoding="utf-8") as fh:
            fh.write(text)

    def _run(self, repo, *args, **env):
        return subprocess.run(
            ["python3", os.path.join(repo, "scripts", "rollout_cursor_hooks.py"),
             "--root", self.root, *args],
            capture_output=True, text=True, timeout=120, env=dict(os.environ, **env))

    def _deployed(self):
        with open(os.path.join(self.proj, ".claude", "hooks",
                               "pattern_apply_tracker.py"), encoding="utf-8") as fh:
            return fh.read()

    def _ship_a_newer_hook(self):
        """Master moves on and the project gets it; self.old has not even fetched."""
        self._append(self.fresh, self.TRACKER, "\n# NEWER\n")
        self._commit(self.fresh, "newer hook")
        r = self._run(self.fresh, "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("# NEWER", self._deployed(), "control: a current checkout deploys")

    def test_apply_refuses_to_put_the_old_version_back(self):
        self._ship_a_newer_hook()
        r = self._run(self.old, "--apply")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("nothing was written", r.stderr)
        self.assertIn("pull --ff-only", r.stderr)
        self.assertIn("# NEWER", self._deployed(), "an old checkout downgraded a project")

    def test_naming_one_project_is_refused_too(self):
        self._ship_a_newer_hook()
        r = self._run(self.old, "--project", self.proj, "--apply")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("# NEWER", self._deployed())

    def test_check_blames_the_checkout_not_the_projects(self):
        self._ship_a_newer_hook()
        r = self._run(self.old, "--check")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("1 newer commit(s)", r.stderr)
        self.assertNotIn("--apply", r.stdout + r.stderr, "it still suggests the downgrade")
        self.assertNotIn("behind=", r.stdout)

    def test_a_dry_run_warns_and_still_reports(self):
        self._ship_a_newer_hook()
        r = self._run(self.old)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("out of date", r.stderr)
        self.assertIn("would-update=1", r.stdout)

    def test_pulling_is_the_fix_it_says_it_is(self):
        self._ship_a_newer_hook()
        _git(self.old, "pull", "-q", "--ff-only")
        r = self._run(self.old, "--check")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)

    def test_an_older_version_can_be_put_back_on_purpose(self):
        self._ship_a_newer_hook()
        r = self._run(self.old, "--apply", "--allow-older")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("# NEWER", self._deployed())
        self.assertEqual(self._run(self.old, "--check", "--allow-older").returncode, 2)

    def test_missing_commits_that_ship_nothing_do_not_matter(self):
        self._append(self.fresh, "notes.md", "hello\n")
        self._commit(self.fresh, "docs only")
        r = self._run(self.old, "--check")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)

    def test_a_squash_merged_branch_is_not_behind(self):
        """It lacks the squash commit but holds the same files."""
        self._ship_a_newer_hook()
        _git(self.old, "checkout", "-q", "-b", "feature")
        self._append(self.old, self.TRACKER, "\n# NEWER\n")
        self._commit(self.old, "same change, other commit", push=False)
        r = self._run(self.old, "--check")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)

    def test_unpushed_work_on_top_of_master_is_not_behind(self):
        self._append(self.old, self.TRACKER, "\n# LOCAL\n")
        self._commit(self.old, "local", push=False)
        r = self._run(self.old, "--apply")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        self.assertIn("# LOCAL", self._deployed())

    def test_unpushed_template_work_is_not_behind_a_docs_only_master(self):
        """Its files differ from master's, but none of the missing commits is why."""
        self._append(self.fresh, "notes.md", "hello\n")
        self._commit(self.fresh, "docs only")
        self._append(self.old, self.TRACKER, "\n# LOCAL\n")
        self._commit(self.old, "local", push=False)
        r = self._run(self.old, "--apply")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)

    def test_offline_it_says_so_and_carries_on(self):
        os.rename(self.remote, self.remote + ".gone")
        r = self._run(self.old, "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("origin could not be reached", r.stderr)

    def test_offline_it_still_uses_what_it_last_fetched(self):
        self._ship_a_newer_hook()
        _git(self.old, "fetch", "-q")
        os.rename(self.remote, self.remote + ".gone")
        self.assertEqual(self._run(self.old, "--apply").returncode, 3)
        self.assertIn("# NEWER", self._deployed())

    def test_a_shallow_clone_is_unknown_not_behind(self):
        """CI checks out one commit; from there every history question looks wrong."""
        self._ship_a_newer_hook()
        shallow = os.path.join(self.base, "shallow")
        _git(self.base, "clone", "-q", "--depth", "1", "file://" + self.remote, shallow)
        r = self._run(shallow, "--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("shallow clone", r.stderr)

    def test_a_copy_inside_another_repository_is_not_judged_by_it(self):
        self._ship_a_newer_hook()
        inner = _exported(os.path.join(self.old, "vendor"))
        r = self._run(inner, "--apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("not a git checkout", r.stderr)

    def test_a_hooks_git_dir_does_not_redirect_the_question(self):
        """Git exports GIT_DIR to hooks, and it beats -C."""
        self._ship_a_newer_hook()
        r = self._run(self.old, "--apply", GIT_DIR=os.path.join(self.fresh, ".git"),
                      GIT_WORK_TREE=self.fresh)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)


class TestMergingDeploys(unittest.TestCase):
    """The post-merge hook. Narrow on purpose: default branch, template changes only,
    and it may never fail the merge."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = self._tmp.name
        self.repo = os.path.join(self.base, "shared-memory")
        self.root = os.path.join(self.base, "code")
        os.makedirs(os.path.join(self.repo, "scripts"))
        os.makedirs(self.root)
        shutil.copy2(ROLLOUT, os.path.join(self.repo, "scripts"))
        shutil.copy2(INSTALLER, os.path.join(self.repo, "scripts"))
        shutil.copytree(os.path.join(REPO, "templates"),
                        os.path.join(self.repo, "templates"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        _git(self.repo, "init", "-q", "-b", "master")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "base")
        self.proj = _bootstrapped(self.root, "proj")
        self.home = os.path.join(self.base, "home")
        os.makedirs(self.home)

    def _install(self, *args):
        return subprocess.run(
            ["bash", os.path.join(self.repo, "scripts", "install_rollout_on_merge.sh"),
             "--root", self.root, *args],
            cwd=self.repo, capture_output=True, text=True, timeout=60,
            env=dict(os.environ, HOME=self.home))

    def _merge_changing(self, path, text, branch="feat"):
        """Make a change on a side branch and merge it into the current branch."""
        head = _git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "-q", "-b", branch)
        target = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(text)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", f"change {path}")
        _git(self.repo, "checkout", "-q", head)
        return subprocess.run(["git", "merge", "--no-edit", branch], cwd=self.repo,
                              capture_output=True, text=True, timeout=120,
                              env=dict(os.environ, HOME=self.home,
                                       GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))

    def _installed(self):
        return os.path.join(self.repo, ".git", "hooks", "post-merge")

    def _tracker(self):
        with open(os.path.join(self.proj, ".claude", "hooks",
                               "pattern_apply_tracker.py"), encoding="utf-8") as fh:
            return fh.read()

    def test_a_template_change_is_deployed_by_the_merge(self):
        self.assertEqual(self._install().returncode, 0)
        self.assertNotIn("# SENTINEL", self._tracker())
        r = self._merge_changing("templates/.claude/hooks/pattern_apply_tracker.py",
                                 "\n# SENTINEL\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("# SENTINEL", self._tracker(),
                      "the merge changed a template and the project did not follow")

    def test_without_the_hook_nothing_is_deployed(self):
        """The control for the test above: this is today's behaviour."""
        r = self._merge_changing("templates/.claude/hooks/pattern_apply_tracker.py",
                                 "\n# SENTINEL\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("# SENTINEL", self._tracker())

    def test_a_merge_that_touches_no_template_deploys_nothing(self):
        self._install()
        with open(os.path.join(self.proj, ".claude", "hooks",
                               "pattern_apply_tracker.py"), "a", encoding="utf-8") as fh:
            fh.write("\n# drifted locally\n")
        r = self._merge_changing("docs/notes.md", "hello\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("# drifted locally", self._tracker(),
                      "a docs-only merge ran the rollout")

    def test_a_feature_branch_merge_deploys_nothing(self):
        """A template change merged on a side branch must never reach 30 projects."""
        self._install()
        _git(self.repo, "checkout", "-q", "-b", "work")
        r = self._merge_changing("templates/.claude/hooks/pattern_apply_tracker.py",
                                 "\n# SENTINEL\n", branch="feat2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("# SENTINEL", self._tracker(),
                         "a merge on a feature branch deployed to the estate")

    def test_a_broken_rollout_never_fails_the_merge(self):
        """A deploy step that can fail a merge is worse than a stale copy."""
        self._install()
        with open(os.path.join(self.repo, "scripts", "rollout_cursor_hooks.py"),
                  "w", encoding="utf-8") as fh:
            fh.write("import sys\nsys.exit(3)\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "break the rollout")
        r = self._merge_changing("templates/.claude/hooks/pattern_apply_tracker.py",
                                 "\n# SENTINEL\n")
        self.assertEqual(r.returncode, 0,
                         f"the merge failed because the rollout did: {r.stderr[:300]}")

    def test_dry_run_mode_reports_without_writing(self):
        self.assertEqual(self._install("--dry-run").returncode, 0)
        r = self._merge_changing("templates/.claude/hooks/pattern_apply_tracker.py",
                                 "\n# SENTINEL\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("# SENTINEL", self._tracker(),
                         "--dry-run installed a hook that writes")
        log = os.path.join(self.home, ".arango-shared-memory", "rollout.log")
        self.assertTrue(os.path.exists(log), "the dry-run hook reported nowhere")
        with open(log, encoding="utf-8") as fh:
            self.assertIn("behind=1", fh.read())

    def test_an_existing_foreign_hook_is_backed_up_not_lost(self):
        hooks = os.path.join(self.repo, ".git", "hooks")
        os.makedirs(hooks, exist_ok=True)
        with open(self._installed(), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho someone elses hook\n")
        self._install()
        backups = [f for f in os.listdir(hooks) if f.startswith("post-merge.pre-shared-memory.")]
        self.assertEqual(len(backups), 1, f"foreign hook not preserved: {os.listdir(hooks)}")

    def test_installing_twice_leaves_one_hook_and_no_backup_of_our_own(self):
        self._install()
        self._install()
        hooks = os.path.join(self.repo, ".git", "hooks")
        backups = [f for f in os.listdir(hooks) if f.startswith("post-merge.pre-shared-memory.")]
        self.assertEqual(backups, [], "re-installing backed up our own hook")

    def test_uninstall_removes_ours_and_only_ours(self):
        self._install()
        self.assertTrue(os.path.exists(self._installed()))
        self._install("--uninstall")
        self.assertFalse(os.path.exists(self._installed()))
        with open(self._installed(), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho someone elses hook\n")
        self._install("--uninstall")
        self.assertTrue(os.path.exists(self._installed()),
                        "--uninstall deleted a hook it did not install")


class TestTheTwoScheduledSurfacesStayWired(unittest.TestCase):
    """Source-level, because both callers need python-arango, which CI does not
    install. The behaviour they call is covered above; what is guarded here is that
    they still call it. Deleting either line is how this quietly stops working."""

    def _read(self, name):
        with open(os.path.join(REPO, "scripts", name), encoding="utf-8") as fh:
            return fh.read()

    def test_verify_reports_the_estate(self):
        src = self._read("verify.py")
        self.assertIn("def report_deployed_hooks", src)
        self.assertIn("report_deployed_hooks()", src,
                      "verify.py defines the report but never calls it")
        self.assertIn("stale_projects", src,
                      "verify.py has its own idea of current instead of the shared one")

    def test_verify_never_fails_on_a_reporting_problem(self):
        """A line about the filesystem must not make shared memory look unhealthy."""
        src = self._read("verify.py")
        body = src.split("def report_deployed_hooks", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("except Exception", body,
                      "the deployment report can raise and take verify.py down")
        self.assertNotIn("c.fail", body,
                         "a stale checkout is not a failed health check")
        self.assertLess(body.index("source_state()"), body.index("stale_projects("),
                        "verify.py compares projects with templates that may be old")

    def test_the_weekly_job_asks_and_records_the_answer(self):
        src = self._read("maintain.py")
        self.assertIn('run("rollout_cursor_hooks.py", "--check")', src,
                      "the scheduled job does not check deployment, so nothing "
                      "unattended ever notices the estate is behind")
        tail = src.split('run("rollout_cursor_hooks.py", "--check")', 1)[1]
        self.assertIn("failed.append", tail.split("\n\n", 1)[0] + tail[:400],
                      "the weekly job checks and then ignores the answer")

    def test_the_weekly_job_only_reports(self):
        """--apply across 30 working trees, unattended, is not a maintenance pass."""
        src = self._read("maintain.py")
        self.assertNotIn('run("rollout_cursor_hooks.py", "--apply")', src)


if __name__ == "__main__":
    unittest.main()
