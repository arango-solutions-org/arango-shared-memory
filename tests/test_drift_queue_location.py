"""Guard: the drift queue must not follow the shell's current directory.

The queue, its stamp and the Stop gate were all addressed by the bare relative path
`.prd-drift-queue`, so every one of them resolved against the cwd. A tool call made
while the shell sat in a subdirectory wrote its marker to `<subdir>/.prd-drift-queue/`,
and the gate -- reading the project root -- never counted it.

Found in agentic-graph-analytics (2026-12-27): three markers had accumulated under
`frontend/.prd-drift-queue/` across five months, invisible to every gate run and to
every `--mark-synced`. Two quieter faults sat beside it, both from the same cause:

  - drift_queue.classify() derived the project root from os.getcwd(), so from a
    subdirectory an edit ELSEWHERE in the repository read as "outside this project"
    and queued nothing at all
  - reconcile_drift_queue.main() checked os.path.exists() on paths from
    `git diff-tree`, which are relative to the working-tree root, so from a
    subdirectory every recovered path was skipped in silence

The anchor is the working-tree root, not project_root(): drift state describes the
CONTENT of one tree, and a stamp stored beside a tree it does not describe makes
every file read as changed. A linked worktree therefore keeps its own queue, which
test_a_worktree_keeps_its_own_queue pins deliberately.
"""

import json
import os
import shutil
import subprocess
import unittest
from tempfile import TemporaryDirectory

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(REPO, "templates", ".claude", "hooks")
QUEUE = ".prd-drift-queue"


def _git(args, cwd):
    subprocess.run(["git"] + args, cwd=cwd, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class _Fixture:
    """A repo with the hooks installed, a subdirectory, and a linked worktree."""

    def __init__(self, tmp):
        self.repo = os.path.join(tmp, "repo")
        self.sub = os.path.join(self.repo, "frontend")
        self.wt = os.path.join(tmp, "wt")
        os.makedirs(os.path.join(self.repo, ".claude", "hooks"))
        os.makedirs(self.sub)
        for name in os.listdir(HOOKS):
            if name.endswith((".py", ".sh")):
                shutil.copy(os.path.join(HOOKS, name),
                            os.path.join(self.repo, ".claude", "hooks", name))
        _git(["init", "-q"], self.repo)
        self.write("app.py", "x = 1\n")
        self.write(os.path.join("frontend", "ui.py"), "y = 1\n")
        _git(["add", "-A"], self.repo)
        _git(["-c", "user.email=t@t", "-c", "user.name=t",
              "commit", "-q", "-m", "init"], self.repo)
        _git(["worktree", "add", "-q", self.wt], self.repo)

    def hook(self, name):
        return os.path.join(self.repo, ".claude", "hooks", name)

    def _env(self):
        env = dict(os.environ)
        env.pop("CLAUDE_PROJECT_DIR", None)
        return env

    def write(self, rel, text, base=None):
        path = os.path.join(base or self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def edited(self, path, cwd):
        """Run the PostToolUse hook as Claude Code would, from `cwd`."""
        return subprocess.run(
            ["python3", self.hook("drift_queue.py")], cwd=cwd, env=self._env(),
            input=json.dumps({"tool_input": {"file_path": path}}),
            text=True, capture_output=True, timeout=30)

    def reconcile(self, cwd, mark_synced=False):
        args = ["python3", self.hook("reconcile_drift_queue.py")]
        if mark_synced:
            args.append("--mark-synced")
        return subprocess.run(args, cwd=cwd, env=self._env(), text=True,
                              capture_output=True, timeout=60)

    def stop(self, cwd):
        r = subprocess.run(["bash", self.hook("drift_stop_gate.sh")], cwd=cwd,
                           env=self._env(), input=json.dumps({"session_id": "s1"}),
                           text=True, capture_output=True, timeout=60)
        try:
            return json.loads(r.stdout)
        except ValueError:
            return None

    def markers(self, base):
        """Marker names in `base`'s queue (dotfiles excluded), or None if no queue."""
        d = os.path.join(base, QUEUE)
        if not os.path.isdir(d):
            return None
        return sorted(n for n in os.listdir(d) if not n.startswith("."))


class TestTheQueueDoesNotFollowTheCwd(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fx = _Fixture(self._tmp.name)

    def test_an_edit_made_from_a_subdirectory_queues_at_the_repo_root(self):
        """The reproduction: this is what put three markers under frontend/."""
        self.fx.edited(os.path.join(self.fx.sub, "ui.py"), cwd=self.fx.sub)
        self.assertIsNone(self.fx.markers(self.fx.sub),
                          "a queue was created inside the subdirectory")
        self.assertEqual([m.split("_", 1)[1] for m in self.fx.markers(self.fx.repo)],
                         ["ui.py"])

    def test_from_a_subdirectory_an_edit_elsewhere_in_the_repo_still_counts(self):
        """classify() derived the project root from the cwd, so this queued nothing."""
        self.fx.edited(os.path.join(self.fx.repo, "app.py"), cwd=self.fx.sub)
        self.assertEqual([m.split("_", 1)[1] for m in self.fx.markers(self.fx.repo)],
                         ["app.py"],
                         "an edit outside the cwd was judged to be outside the project")

    def test_the_gate_counts_a_marker_queued_from_a_subdirectory(self):
        """The acceptance criterion: the gate and the writer must agree."""
        self.fx.reconcile(self.fx.repo, mark_synced=True)   # clean baseline
        self.fx.edited(os.path.join(self.fx.sub, "ui.py"), cwd=self.fx.sub)
        for label, cwd in (("repo root", self.fx.repo), ("subdirectory", self.fx.sub)):
            with self.subTest(cwd=label):
                out = self.fx.stop(cwd)
                self.assertIsNotNone(out, f"the gate saw no drift from the {label}")
                self.assertEqual(out["decision"], "block")

    def test_the_gate_still_allows_a_stop_when_the_queue_is_empty(self):
        """A 'fix' that merely counted something always would pass the test above."""
        self.fx.reconcile(self.fx.repo, mark_synced=True)
        for label, cwd in (("repo root", self.fx.repo), ("subdirectory", self.fx.sub)):
            with self.subTest(cwd=label):
                self.assertIsNone(self.fx.stop(cwd),
                                  f"the gate blocked from the {label} with no drift")

    def test_mark_synced_from_a_subdirectory_clears_and_stamps_the_root(self):
        self.fx.edited(os.path.join(self.fx.repo, "app.py"), cwd=self.fx.repo)
        self.assertTrue(self.fx.markers(self.fx.repo))
        r = self.fx.reconcile(self.fx.sub, mark_synced=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.fx.markers(self.fx.repo), [])
        self.assertIsNone(self.fx.markers(self.fx.sub),
                          "a second queue was stamped inside the subdirectory")
        self.assertTrue(os.path.isfile(
            os.path.join(self.fx.repo, QUEUE, ".last-sync")))

    def test_the_reconciler_recovers_a_shell_edit_when_run_from_a_subdirectory(self):
        """git reports paths relative to the working-tree root, not to the cwd."""
        self.fx.reconcile(self.fx.repo, mark_synced=True)
        self.fx.write("app.py", "x = 99\n")          # as a heredoc or sed -i would
        r = self.fx.reconcile(self.fx.sub)
        self.assertEqual([m.split("_", 1)[1] for m in self.fx.markers(self.fx.repo)],
                         ["app.py"],
                         f"nothing was recovered from the subdirectory: {r.stdout!r}")

    def test_a_worktree_keeps_its_own_queue(self):
        """Deliberate, and the one way this differs from the apply-gate fix (#11).

        The stamp records a tree snapshot. Pointing a worktree's drift state at the
        main checkout would store a stamp beside a tree it does not describe, and
        every file would then read as changed.
        """
        self.fx.edited(os.path.join(self.fx.wt, "app.py"), cwd=self.fx.wt)
        self.assertEqual([m.split("_", 1)[1] for m in self.fx.markers(self.fx.wt)],
                         ["app.py"])
        self.assertIsNone(self.fx.markers(self.fx.repo),
                          "the worktree's drift state leaked into the main checkout")

    def test_the_queue_stays_out_of_git(self):
        self.fx.edited(os.path.join(self.fx.sub, "ui.py"), cwd=self.fx.sub)
        r = subprocess.run(["git", "status", "--porcelain"], cwd=self.fx.repo,
                           capture_output=True, text=True, check=True)
        self.assertNotIn(QUEUE, r.stdout, f"the queue shows as untracked: {r.stdout!r}")


class TestOneDefinitionOfTheQueueDirectory(unittest.TestCase):
    """Four places addressed the directory independently; that is how the writer and
    the gate came to read different directories."""

    def test_the_reconciler_does_not_rebuild_the_path(self):
        with open(os.path.join(HOOKS, "reconcile_drift_queue.py"),
                  encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn('QUEUE_DIR = "', src,
                         "the reconciler defines its own queue path again")
        self.assertIn("from drift_queue import", src)
        self.assertIn("queue_dir", src)

    def test_the_gate_resolves_the_queue_through_the_writer(self):
        with open(os.path.join(HOOKS, "drift_stop_gate.sh"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("from drift_queue import queue_dir", src,
                      "the gate still counts a cwd-relative directory")
        self.assertIn('ls "$QUEUE"', src)

    def test_the_cursor_gate_anchors_to_the_working_tree_root(self):
        path = os.path.join(REPO, "templates", ".cursor", "hooks",
                            "shared_memory_stop_gate.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("_working_tree_root", src,
                      "the Cursor gate still lists a cwd-relative queue")
        self.assertNotIn('os.listdir(".prd-drift-queue")', src)


if __name__ == "__main__":
    unittest.main()
