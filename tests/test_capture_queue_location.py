"""Guard: the capture queues must not follow the shell's current directory.

The Stop hook wrote `.pattern-capture-queue/` and `.pattern-capture-git/` relative to
the cwd, and the SessionStart digest read the first one relative to ITS cwd. A session
that ended in a subdirectory therefore queued its candidates where no digest looked.
Issue #44 is the same defect in the drift queue; a survey of one machine on 2026-12-28
found about 27 stray capture directories in 8 projects.

Two anchors, because the two queues describe different things:

  - transcript candidates belong to the SESSION, so they follow CLAUDE_PROJECT_DIR.
    The cwd's repository is not enough: a session that visits another repository would
    file its lessons there, and one that visits a worktree would queue them twice.
  - mined commits belong to the working tree the cwd is in, exactly like drift state.
"""

import json
import os
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(REPO, "templates", ".claude", "hooks")
QUEUE = ".pattern-capture-queue"
GIT_QUEUE = ".pattern-capture-git"


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   cwd=cwd, check=True, capture_output=True)


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.repo = self.make_repo("repo")
        self.other = self.make_repo("other")
        self.sub = os.path.join(self.repo, "frontend")
        self.wt = os.path.join(self.tmp, "wt")
        _git(self.repo, "worktree", "add", "-q", self.wt)
        self.transcript = os.path.join(self.tmp, "t.jsonl")
        self.write_transcript()

    def make_repo(self, name):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(path, "frontend"))
        with open(os.path.join(path, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        # A project id is what makes the digest run at all.
        with open(os.path.join(path, "AGENTS.md"), "w", encoding="utf-8") as fh:
            fh.write(f"- PROJECT_ID: {name}\n")
        _git(path, "init", "-q")
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", "init")
        return path

    def write_transcript(self):
        """Enough tool calls to count as a real session, and one user correction."""
        with open(self.transcript, "w", encoding="utf-8") as fh:
            for i in range(6):
                fh.write(json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": f"t{i}", "name": "Bash",
                     "input": {"command": "ls"}}]}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": f"t{i}",
                     "content": "ok"}]}}) + "\n")
            fh.write(json.dumps({"type": "user", "message": {
                "content": "no, that's wrong, use the other table"}}) + "\n")

    def run_hook(self, name, cwd, project=None, payload=None):
        env = dict(os.environ)
        env.pop("CLAUDE_PROJECT_DIR", None)
        if project:
            env["CLAUDE_PROJECT_DIR"] = project
        # Nothing listens here: the capture notice is printed before any network call.
        env["ARANGO_HOSTS"] = "http://127.0.0.1:9"
        return subprocess.run([sys.executable, os.path.join(HOOKS, name)], cwd=cwd,
                              env=env, input=json.dumps(payload or {}), text=True,
                              capture_output=True, timeout=60, check=True).stdout

    def stop(self, cwd, project=None, session="s1"):
        self.run_hook("capture_candidates.py", cwd, project,
                      {"session_id": session, "transcript_path": self.transcript})

    def found(self, name):
        """Every directory called `name` below the fixture, relative to it."""
        return sorted(os.path.relpath(os.path.join(base, name), self.tmp)
                      for base, dirs, _ in os.walk(self.tmp) if name in dirs)

    def queue_file(self, base, session="s1"):
        return os.path.join(base, QUEUE, f"{session}.json")


class TestTheTranscriptQueueBelongsToTheSession(_Case):
    def test_a_stop_in_a_subdirectory_queues_at_the_repo_root(self):
        for label, project in (("with CLAUDE_PROJECT_DIR", self.repo), ("without", None)):
            with self.subTest(label):
                self.stop(self.sub, project, session=label.split()[0])
                self.assertEqual(self.found(QUEUE), [os.path.join("repo", QUEUE)])

    def test_a_session_started_in_a_subdirectory_queues_at_the_repo_root(self):
        self.stop(self.sub, project=self.sub)
        self.assertEqual(self.found(QUEUE), [os.path.join("repo", QUEUE)])

    def test_a_visit_to_another_repository_does_not_move_the_queue(self):
        """The cwd's working-tree root, on its own, would file this in the wrong project."""
        self.stop(self.other, project=self.repo)
        self.assertEqual(self.found(QUEUE), [os.path.join("repo", QUEUE)])

    def test_a_visit_to_a_worktree_does_not_split_the_queue(self):
        self.stop(self.repo, project=self.repo)
        self.stop(self.wt, project=self.repo)
        self.assertEqual(self.found(QUEUE), [os.path.join("repo", QUEUE)])

    def test_triage_sticks_when_the_next_stop_is_elsewhere(self):
        """The ledger sits beside the queue, so a second queue forgot every triage."""
        self.stop(self.repo, project=self.repo)
        os.remove(self.queue_file(self.repo))
        self.stop(self.sub, project=self.repo)
        self.stop(self.sub, project=self.repo, session="s2")
        left = [n for q in self.found(QUEUE)
                for n in os.listdir(os.path.join(self.tmp, q)) if n.endswith(".json")]
        self.assertEqual(left, [], "a triaged candidate came back")

    def test_a_project_outside_git_still_gets_a_queue(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        self.stop(plain)
        self.assertTrue(os.path.isfile(self.queue_file(plain)))

    def test_the_queue_stays_out_of_git(self):
        self.stop(self.sub, project=self.repo)
        out = subprocess.run(["git", "status", "--porcelain"], cwd=self.repo,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out, "")


class TestTheDigestReadsWhatTheMinerWrote(_Case):
    def test_from_anywhere_in_the_session(self):
        self.stop(self.sub, project=self.repo)
        for label, cwd in (("root", self.repo), ("subdirectory", self.sub),
                           ("another repository", self.other)):
            with self.subTest(cwd=label):
                out = self.run_hook("session_recall.py", cwd, self.repo)
                self.assertIn("1 candidate", out)
                self.assertIn(os.path.join(self.repo, QUEUE) + "/", out,
                              "the notice must say where the files are")

    def test_control_no_notice_without_candidates(self):
        out = self.run_hook("session_recall.py", self.sub, self.repo)
        self.assertNotIn("candidate", out)


class TestTheCommitQueueBelongsToTheWorkingTree(_Case):
    def commit(self, cwd, subject):
        _git(cwd, "commit", "-q", "--allow-empty", "-m", subject)

    def subjects(self, base):
        d = os.path.join(base, GIT_QUEUE)
        out = []
        for name in os.listdir(d):
            if name.endswith(".json"):
                with open(os.path.join(d, name), encoding="utf-8") as fh:
                    out += [c["summary"] for c in json.load(fh)["candidates"]]
        return out

    def test_a_stop_in_a_subdirectory_mines_against_the_root_stamp(self):
        """A second stamp counted as a first run there, which queues nothing."""
        self.run_hook("capture_candidates.py", self.repo, self.repo)   # stamps HEAD
        self.commit(self.repo, "a lesson")
        self.run_hook("capture_candidates.py", self.sub, self.repo)
        self.assertEqual(self.found(GIT_QUEUE), [os.path.join("repo", GIT_QUEUE)])
        self.assertEqual(self.subjects(self.repo), ["a lesson"])

    def test_control_a_worktree_mines_its_own_commits(self):
        """Its HEAD is not the main checkout's, so it keeps its own stamp."""
        self.run_hook("capture_candidates.py", self.wt, self.repo)
        self.commit(self.wt, "on the branch")
        self.run_hook("capture_candidates.py", self.wt, self.repo)
        self.assertEqual(self.subjects(self.wt), ["on the branch"])


if __name__ == "__main__":
    unittest.main()
