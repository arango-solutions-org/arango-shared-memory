"""The git shadow queue records subjects and paths, and the digest does not count it."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(REPO, "templates", ".claude", "hooks")

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HOOKS, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(cwd, *args):
    env = os.environ.copy()
    env.update(GIT_ENV)
    subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, env=env)


def _commit(cwd, message, filename, content):
    path = os.path.join(cwd, filename)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    _git(cwd, "add", filename)
    _git(cwd, "commit", "-m", message)


def _init(test=None):
    cwd = tempfile.mkdtemp()
    if test is not None:
        test.addCleanup(shutil.rmtree, cwd, True)
    _git(cwd, "init")
    _git(cwd, "config", "user.email", "t@example.com")
    _git(cwd, "config", "user.name", "Test")
    return cwd


class TestGitShadowQueue(unittest.TestCase):
    def setUp(self):
        self.m = _load("capture_git")

    def _files(self, cwd):
        path = os.path.join(cwd, ".pattern-capture-git")
        if not os.path.isdir(path):
            return []
        return [name for name in os.listdir(path) if name.endswith(".json")]

    def _tips(self, cwd):
        with open(os.path.join(cwd, ".pattern-capture-git", ".last-sha"), encoding="utf-8") as fh:
            return fh.read().split()

    def _stamp(self, cwd):
        return self._tips(cwd)[0]

    def _queued(self, cwd):
        """Every queued summary, oldest file first."""
        path = os.path.join(cwd, ".pattern-capture-git")
        out = []
        for name in sorted(self._files(cwd), key=lambda n: os.path.getmtime(os.path.join(path, n))):
            with open(os.path.join(path, name), encoding="utf-8") as fh:
                out.extend(c["summary"] for c in json.load(fh)["candidates"])
        return out

    def _start(self):
        cwd = _init(self)
        _commit(cwd, "initial", "readme.txt", "hello")
        _git(cwd, "branch", "-M", "main")
        self.m.mine_repo(cwd)
        return cwd

    def test_the_first_run_stamps_head_and_queues_nothing(self):
        cwd = _init(self)
        _commit(cwd, "initial\n\nsets up the repo", "readme.txt", "hello")
        head = subprocess.check_output(["git", "-C", cwd, "rev-parse", "HEAD"], text=True).strip()
        self.m.mine_repo(cwd)
        self.assertEqual(self._files(cwd), [])
        self.assertEqual(self._stamp(cwd), head)

    def test_a_new_commit_queues_the_subject_body_and_paths(self):
        cwd = _init(self)
        _commit(cwd, "initial", "readme.txt", "hello")
        self.m.mine_repo(cwd)
        marker = "DIFFMARKER_not_in_the_subject"
        _commit(cwd, "fix the helper\n\nuse the existing one", "src/helper.py", marker + "\n")
        self.m.mine_repo(cwd)
        files = self._files(cwd)
        self.assertEqual(len(files), 1)
        with open(os.path.join(cwd, ".pattern-capture-git", files[0]), encoding="utf-8") as fh:
            payload = json.load(fh)
        blob = json.dumps(payload)
        self.assertEqual(payload["source"], "git")
        self.assertNotIn(marker, blob)
        candidate = payload["candidates"][0]
        self.assertEqual(candidate["source"], "git")
        self.assertEqual(candidate["kind"], "git-commit")
        self.assertIn("fix the helper", candidate["summary"])
        self.assertIn("use the existing one", candidate["evidence"]["body"])
        self.assertEqual(candidate["evidence"]["paths"], ["src/helper.py"])

    def test_a_secret_in_the_message_is_redacted_and_the_diff_is_absent(self):
        cwd = _init(self)
        _commit(cwd, "initial", "readme.txt", "hello")
        self.m.mine_repo(cwd)
        token = "sk-" + ("a" * 24)
        hidden = "sk-" + ("b" * 24)
        _commit(cwd, f"rotate the key\n\nwas {token}", "src/config.py", hidden + "\n")
        self.m.mine_repo(cwd)
        with open(os.path.join(cwd, ".pattern-capture-git", self._files(cwd)[0]), encoding="utf-8") as fh:
            blob = fh.read()
        self.assertNotIn(token, blob)
        self.assertNotIn(hidden, blob)
        self.assertIn("[REDACTED:api_key]", blob)

    def test_an_unrelated_branch_is_not_dumped_and_the_line_is_not_forgotten(self):
        cwd = self._start()
        stamped = self._stamp(cwd)
        _git(cwd, "checkout", "--orphan", "other")
        _commit(cwd, "elsewhere", "other.txt", "nope")
        self.m.mine_repo(cwd)
        self.assertEqual(self._files(cwd), [])
        self.assertIn(stamped, self._tips(cwd))
        _git(cwd, "checkout", "-f", "main")
        _commit(cwd, "back on main", "main.txt", "yes")
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd), ["back on main"])

    def test_a_single_sha_stamp_from_before_still_reads(self):
        cwd = self._start()
        stamped = self._stamp(cwd)
        with open(os.path.join(cwd, ".pattern-capture-git", ".last-sha"), "w", encoding="utf-8") as fh:
            fh.write(stamped + "\n")
        _commit(cwd, "next", "next.txt", "n")
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd), ["next"])

    def test_an_amend_does_not_stop_the_miner(self):
        # The stall: the mined commit is no longer an ancestor of HEAD, and the
        # reflog keeps it alive, so the old miner queued nothing until gc.
        cwd = self._start()
        _commit(cwd, "first try", "a.txt", "1")
        self.m.mine_repo(cwd)
        _git(cwd, "commit", "--amend", "-m", "first try, reworded")
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd), ["first try"],
                         "a message-only amend is the same patch, so nothing new is queued")
        _commit(cwd, "after the amend", "b.txt", "2")
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd), ["first try", "after the amend"])

    def test_an_amend_that_changes_the_patch_is_queued(self):
        cwd = self._start()
        _commit(cwd, "first try", "a.txt", "1")
        self.m.mine_repo(cwd)
        with open(os.path.join(cwd, "a.txt"), "w", encoding="utf-8") as fh:
            fh.write("1 and a fix")
        _git(cwd, "commit", "-a", "--amend", "-m", "first try, fixed")
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd), ["first try", "first try, fixed"])

    def test_a_squash_merge_is_queued_once_and_mining_carries_on(self):
        cwd = self._start()
        _git(cwd, "checkout", "-b", "feat")
        _commit(cwd, "feat part one", "f1.txt", "1")
        _commit(cwd, "feat part two", "f2.txt", "2")
        self.m.mine_repo(cwd)
        _git(cwd, "checkout", "main")
        _commit(cwd, "a teammate's fix", "t.txt", "t")
        _git(cwd, "merge", "--squash", "feat")
        _git(cwd, "commit", "-m", "feat (#40)")
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd),
                         ["feat part one", "feat part two", "a teammate's fix", "feat (#40)"])
        _commit(cwd, "after the merge", "m.txt", "m")
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd)[-1], "after the merge")
        self.assertEqual(len(self._queued(cwd)), 5)

    def test_a_rebase_does_not_requeue_the_branch(self):
        cwd = self._start()
        _git(cwd, "checkout", "-b", "feat")
        _commit(cwd, "feat work", "f.txt", "f")
        self.m.mine_repo(cwd)
        _git(cwd, "checkout", "main")
        _commit(cwd, "main moved", "m.txt", "m")
        _git(cwd, "checkout", "feat")
        _git(cwd, "rebase", "main")
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd), ["feat work", "main moved"])

    def test_a_long_run_is_mined_in_batches_without_repeats(self):
        cwd = self._start()
        n = self.m.MAX_COMMITS + 5
        for i in range(n):
            _commit(cwd, f"commit {i:02d}", f"c{i}.txt", str(i))
        self.m.mine_repo(cwd)
        self.assertEqual(len(self._queued(cwd)), self.m.MAX_COMMITS)
        self.m.mine_repo(cwd)
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd), [f"commit {i:02d}" for i in range(n)])

    def test_a_git_failure_queues_nothing_and_keeps_the_stamp(self):
        cwd = self._start()
        stamped = self._tips(cwd)
        _commit(cwd, "not yet", "x.txt", "x")
        real = self.m._git
        self.m._git = lambda c, *args: None if args[:1] == ("log",) else real(c, *args)
        try:
            self.m.mine_repo(cwd)
        finally:
            self.m._git = real
        self.assertEqual(self._files(cwd), [])
        self.assertEqual(self._tips(cwd), stamped)
        self.m.mine_repo(cwd)
        self.assertEqual(self._queued(cwd), ["not yet"])

    def test_a_stop_without_a_transcript_still_stamps(self):
        cwd = _init(self)
        _commit(cwd, "initial", "readme.txt", "hello")
        miner = _load("capture_candidates")
        previous = os.getcwd()
        stdin = sys.stdin
        try:
            os.chdir(cwd)
            sys.stdin = io.StringIO("{}")
            self.assertEqual(miner.main(), 0)
        finally:
            os.chdir(previous)
            sys.stdin = stdin
        self.assertEqual(self._files(cwd), [])
        self.assertTrue(os.path.isfile(os.path.join(cwd, ".pattern-capture-git", ".last-sha")))


class TestTheDigestIgnoresTheGitQueue(unittest.TestCase):
    def setUp(self):
        # The queue follows CLAUDE_PROJECT_DIR: inherited, it would be the real project's.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CLAUDE_PROJECT_DIR", None)

    def test_only_the_transcript_queue_is_counted(self):
        recall = _load("session_recall")
        with tempfile.TemporaryDirectory() as cwd:
            git_dir = os.path.join(cwd, ".pattern-capture-git")
            os.makedirs(git_dir)
            with open(os.path.join(git_dir, "abc.json"), "w", encoding="utf-8") as fh:
                json.dump({"source": "git", "candidates": [{}, {}, {}]}, fh)
            previous = os.getcwd()
            try:
                os.chdir(cwd)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    recall.capture_queue_notice()
                self.assertEqual(buf.getvalue(), "")
                os.makedirs(".pattern-capture-queue")
                with open(".pattern-capture-queue/s.json", "w", encoding="utf-8") as fh:
                    json.dump({"candidates": [{"kind": "user-correction"}]}, fh)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    recall.capture_queue_notice()
            finally:
                os.chdir(previous)
            self.assertIn("1 candidate", buf.getvalue())
            self.assertIn(".pattern-capture-queue/", buf.getvalue())
            self.assertNotIn(".pattern-capture-git", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
