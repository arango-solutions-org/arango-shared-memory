"""The git shadow queue records subjects and paths, and the digest does not count it."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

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


def _init():
    cwd = tempfile.mkdtemp()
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

    def _stamp(self, cwd):
        with open(os.path.join(cwd, ".pattern-capture-git", ".last-sha"), encoding="utf-8") as fh:
            return fh.read().strip()

    def test_the_first_run_stamps_head_and_queues_nothing(self):
        cwd = _init()
        _commit(cwd, "initial\n\nsets up the repo", "readme.txt", "hello")
        head = subprocess.check_output(["git", "-C", cwd, "rev-parse", "HEAD"], text=True).strip()
        self.m.mine_repo(cwd)
        self.assertEqual(self._files(cwd), [])
        self.assertEqual(self._stamp(cwd), head)

    def test_a_new_commit_queues_the_subject_body_and_paths(self):
        cwd = _init()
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
        cwd = _init()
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

    def test_an_unrelated_branch_does_not_move_the_stamp(self):
        cwd = _init()
        _commit(cwd, "initial", "readme.txt", "hello")
        self.m.mine_repo(cwd)
        stamped = self._stamp(cwd)
        _git(cwd, "checkout", "--orphan", "other")
        _commit(cwd, "elsewhere", "other.txt", "nope")
        self.m.mine_repo(cwd)
        self.assertEqual(self._stamp(cwd), stamped)
        self.assertEqual(self._files(cwd), [])

    def test_a_stop_without_a_transcript_still_stamps(self):
        cwd = _init()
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
