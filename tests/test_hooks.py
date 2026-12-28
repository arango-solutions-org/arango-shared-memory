"""DB-free tests for the project-side hooks (stdlib unittest).

Covers: drift_queue.py marker behavior (code vs PRD edits), the drift stop gate's
block/allow/bypass rails, and session_recall.py's CLAUDE.md parsing + fail-open
guarantee. Run from the repo root:  python3 -m unittest discover tests
"""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(REPO, "templates", ".claude", "hooks")
CURSOR_HOOKS = os.path.join(REPO, "templates", ".cursor", "hooks")
DRIFT_QUEUE = os.path.join(HOOKS, "drift_queue.py")
STOP_GATE = os.path.join(HOOKS, "drift_stop_gate.sh")
SESSION_RECALL = os.path.join(HOOKS, "session_recall.py")
CLAUDE_APPLY_TRACKER = os.path.join(HOOKS, "pattern_apply_tracker.py")
CURSOR_APPLY_TRACKER = os.path.join(CURSOR_HOOKS, "shared_memory_apply_tracker.py")
CURSOR_STOP_GATE = os.path.join(CURSOR_HOOKS, "shared_memory_stop_gate.py")
DISMISS = os.path.join(HOOKS, "dismiss_surfaced.py")

CLAUDE_MD = """# PROJECT: Demo
- PROJECT_ID: demo-api
- PROJECT_TYPE: web-api
- PRD_FILE: docs/PRD.md
"""


def _load_session_recall():
    spec = importlib.util.spec_from_file_location("session_recall", SESSION_RECALL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TmpProject(unittest.TestCase):
    """Base: a temp project dir with a rendered CLAUDE.md."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cwd = self.dir.name
        with open(os.path.join(self.cwd, "CLAUDE.md"), "w") as fh:
            fh.write(CLAUDE_MD)

    def tearDown(self):
        self.dir.cleanup()

    def queue_files(self):
        """The markers, as the gate counts them: the stamp and .gitignore are dotfiles."""
        qdir = os.path.join(self.cwd, ".prd-drift-queue")
        names = os.listdir(qdir) if os.path.isdir(qdir) else []
        return sorted(n for n in names if not n.startswith("."))


class TestDriftQueue(TmpProject):
    def run_hook(self, payload):
        return subprocess.run(
            [sys.executable, DRIFT_QUEUE],
            input=json.dumps(payload) if not isinstance(payload, str) else payload,
            capture_output=True, text=True, cwd=self.cwd)

    def test_source_edit_queues_plain_marker(self):
        proc = self.run_hook({"tool_input": {"file_path": "src/auth/jwt.ts"}})
        self.assertEqual(proc.returncode, 0)
        markers = self.queue_files()
        self.assertEqual(len(markers), 1)
        self.assertFalse(markers[0].startswith("prd_"))
        self.assertIn("Implementation file modified", proc.stdout)

    def test_prd_edit_queues_prd_marker(self):
        proc = self.run_hook({"tool_input": {"file_path": "docs/PRD.md"}})
        self.assertEqual(proc.returncode, 0)
        markers = self.queue_files()
        self.assertEqual(len(markers), 1)
        self.assertTrue(markers[0].startswith("prd_"))
        self.assertIn("Requirements may have changed", proc.stdout)

    def test_non_source_edit_is_ignored(self):
        proc = self.run_hook({"tool_input": {"file_path": "notes/scratch.txt"}})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(self.queue_files(), [])
        self.assertEqual(proc.stdout, "")

    def test_out_of_repo_source_edit_is_ignored(self):
        # An absolute source path outside the project (e.g. a sibling repo edited in
        # the same session) must NOT queue drift here.
        with tempfile.TemporaryDirectory() as other:
            outside = os.path.join(other, "lib", "thing.py")
            proc = self.run_hook({"tool_input": {"file_path": outside}})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(self.queue_files(), [])
        self.assertEqual(proc.stdout, "")

    def test_dot_claude_edit_is_ignored(self):
        # .claude/ internals (hooks/config/skills) are not PRD-tracked implementation.
        proc = self.run_hook({"tool_input": {"file_path": ".claude/hooks/drift_queue.py"}})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(self.queue_files(), [])
        self.assertEqual(proc.stdout, "")

    def test_garbage_stdin_fails_open(self):
        proc = self.run_hook("this is not json")
        self.assertEqual(proc.returncode, 0)


class TestStopGate(TmpProject):
    def run_gate(self, payload=None):
        return subprocess.run(
            ["bash", STOP_GATE],
            input=json.dumps(payload or {}), capture_output=True, text=True,
            cwd=self.cwd)

    def _queue(self, *names):
        qdir = os.path.join(self.cwd, ".prd-drift-queue")
        os.makedirs(qdir, exist_ok=True)
        for n in names:
            open(os.path.join(qdir, n), "w").close()

    def test_empty_queue_allows_stop(self):
        proc = self.run_gate()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    def test_nonempty_queue_blocks(self):
        self._queue("1_x.py", "prd_2_PRD.md")
        proc = self.run_gate()
        self.assertEqual(proc.returncode, 0)
        out = json.loads(proc.stdout)
        self.assertEqual(out["decision"], "block")
        self.assertIn("2 change(s)", out["reason"])
        self.assertIn("1 PRD edit(s)", out["reason"])

    def test_stop_hook_active_never_double_blocks(self):
        self._queue("1_x.py")
        proc = self.run_gate({"stop_hook_active": True})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    def test_bypass_marker_disables_gate(self):
        self._queue("1_x.py")
        open(os.path.join(self.cwd, ".no-drift-gate"), "w").close()
        proc = self.run_gate()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    def _state(self, sid="session-1", **state):
        state_dir = os.path.join(self.cwd, ".claude", ".shared-memory-sessions")
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, f"{sid}.json"), "w") as fh:
            json.dump(state, fh)

    def test_pending_pattern_attribution_blocks_once(self):
        self._state(surfaced_keys=["p1"], applied_keys=[])
        proc = self.run_gate({"session_id": "session-1"})
        self.assertEqual(proc.returncode, 0)
        out = json.loads(proc.stdout)
        self.assertEqual(out["decision"], "block")
        self.assertIn("1 surfaced pattern(s) unresolved", out["reason"])

    def test_dismissed_keys_resolve_the_apply_gate(self):
        # The regression this suite missed: with only applied_keys counted, an 8-result
        # search where 2 were reused left 6 pending forever, so the gate could never be
        # satisfied without marking every result applied — which its own message forbids.
        surfaced = [f"p{i}" for i in range(1, 9)]
        self._state(surfaced_keys=surfaced, applied_keys=["p1", "p2"],
                    dismissed_keys=surfaced[2:])
        proc = self.run_gate({"session_id": "session-1"})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    def test_partial_dismissal_still_blocks(self):
        # Dismissal must resolve only what it names; one unreviewed key still gates.
        surfaced = [f"p{i}" for i in range(1, 9)]
        self._state(surfaced_keys=surfaced, applied_keys=["p1"], dismissed_keys=surfaced[1:7])
        proc = self.run_gate({"session_id": "session-1"})
        out = json.loads(proc.stdout)
        self.assertEqual(out["decision"], "block")
        self.assertIn("1 surfaced pattern(s) unresolved", out["reason"])

    def test_block_message_names_a_runnable_command(self):
        # Prose ("state that explicitly") has no effect on the state file, so the message
        # must name the tool and the exact keys, or the gate stays unsatisfiable in practice.
        self._state(surfaced_keys=["p1", "p2"], applied_keys=["p1"])
        out = json.loads(self.run_gate({"session_id": "session-1"}).stdout)
        self.assertIn("dismiss_surfaced.py session-1 p2", out["reason"])

    def test_block_message_offers_the_failed_outcome(self):
        """The gate used to offer two doors and neither could mean "it didn't help".

        Applied counted as a success; dismissed meant reviewed-and-never-tried. A
        pattern that WAS tried and did not work had no door, so the honest verdict went
        out through the dismissal one and vanished. Measured 2026-09-28: 113 applies,
        0 failures, and not one of 119 patterns had ever recorded a failure — which
        made success_rate a constant and the ranking multiplier built on it inert.
        """
        self._state(surfaced_keys=["p1", "p2"], applied_keys=["p1"])
        reason = json.loads(self.run_gate({"session_id": "session-1"}).stdout)["reason"]
        self.assertIn("outcome='failed'", reason)
        # all three doors must be distinguishable, or the agent picks the easy one
        self.assertIn("outcome='worked'", reason)
        self.assertIn("dismiss_surfaced.py session-1 p2", reason)
        # and it must say which door NOT to use for a tried-and-abandoned pattern
        self.assertIn("Do not use (3) for something you actually tried", reason)

    def test_a_shell_edit_is_reconciled_and_the_gate_still_emits_json(self):
        """A shell edit is invisible to the edit hook, so the reconciler has to queue it.

        Its notice must not reach stdout: a Stop hook's stdout has to be pure JSON, or
        the block decision is ignored and the session ends with unaudited changes.
        """
        hooks = os.path.join(self.cwd, ".claude", "hooks")
        os.makedirs(hooks)
        for name in ("drift_queue.py", "reconcile_drift_queue.py", "hook_paths.py"):
            shutil.copy(os.path.join(HOOKS, name), hooks)
        app = os.path.join(self.cwd, "app.py")
        with open(app, "w") as fh:
            fh.write("x = 1\n")
        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
            subprocess.run(git + args, cwd=self.cwd, check=True)
        with open(app, "w") as fh:
            fh.write("x = 2\n")
        out = json.loads(self.run_gate().stdout)
        self.assertEqual(out["decision"], "block")


class TestReconcileAgainstAuditedTree(TmpProject):
    """The stamp records the audited WORKING TREE, so audited-but-uncommitted work is quiet.

    Regression for the loop found in argos on 2026-09-29: the stamp held HEAD while the
    audit read the working tree, so every /prd-sync ended with its own audited files
    re-queued and the gate firing again on zero change — indefinitely, since re-running
    the sync re-stamped the same HEAD.
    """

    GIT = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]

    #: Contents of the project's .gitignore, or None for no .gitignore at all.
    GITIGNORE = None

    def setUp(self):
        super().setUp()
        hooks = os.path.join(self.cwd, ".claude", "hooks")
        os.makedirs(hooks)
        for name in ("drift_queue.py", "reconcile_drift_queue.py", "hook_paths.py"):
            shutil.copy(os.path.join(HOOKS, name), hooks)
        self._write("app.py", "x = 1\n")
        if self.GITIGNORE is not None:
            self._write(".gitignore", self.GITIGNORE)
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")

    def git(self, *args):
        return subprocess.run(self.GIT + list(args), cwd=self.cwd, check=True,
                              capture_output=True, text=True).stdout

    def _write(self, rel, text):
        path = os.path.join(self.cwd, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def mark_synced(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(".claude", "hooks", "reconcile_drift_queue.py"),
             "--mark-synced"], cwd=self.cwd, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def run_gate(self):
        return subprocess.run(["bash", STOP_GATE], input="{}", capture_output=True,
                              text=True, cwd=self.cwd)

    def assertQuiet(self):
        proc = self.run_gate()
        self.assertEqual(proc.stdout.strip(), "", f"gate blocked; stderr: {proc.stderr}")

    def assertBlocks(self):
        out = json.loads(self.run_gate().stdout)
        self.assertEqual(out["decision"], "block")

    def test_audited_uncommitted_work_does_not_requeue(self):
        # The argos shape: a modified tracked file, new untracked source, and a PRD edit,
        # none of it committed when the audit ran.
        self._write("app.py", "x = 2\n")
        self._write(os.path.join("src", "new_mod.py"), "y = 1\n")
        self._write(os.path.join("docs", "PRD.md"), "# PRD\n")
        self.assertBlocks()          # unaudited: must block
        self.mark_synced()
        self.assertQuiet()           # audited and unchanged: must not loop
        self.assertQuiet()           # ...and stays quiet on the next Stop, too

    def test_edit_after_the_audit_is_still_caught(self):
        self._write("app.py", "x = 2\n")
        self.mark_synced()
        self._write("app.py", "x = 3\n")
        self.assertBlocks()

    def test_new_untracked_file_after_the_audit_is_still_caught(self):
        self.mark_synced()
        self._write(os.path.join("src", "later.py"), "z = 1\n")
        self.assertBlocks()

    def test_committing_audited_work_stays_quiet(self):
        self._write("app.py", "x = 2\n")
        self.mark_synced()
        self.git("add", "-A")
        self.git("commit", "-qm", "audited")
        self.assertQuiet()

    def test_reverting_to_the_audited_content_is_not_drift(self):
        self._write("app.py", "x = 2\n")
        self.mark_synced()
        self._write("app.py", "x = 3\n")
        self._write("app.py", "x = 2\n")
        self.assertQuiet()

    def test_legacy_commit_stamp_keeps_the_old_behaviour(self):
        # Repos stamped before this change hold a commit SHA. It must still resolve
        # (to that commit's tree) rather than be treated as absent.
        head = self.git("rev-parse", "HEAD").strip()
        qdir = os.path.join(self.cwd, ".prd-drift-queue")
        os.makedirs(qdir, exist_ok=True)
        with open(os.path.join(qdir, ".last-sync"), "w") as fh:
            fh.write(head + "\n")
        self._write("app.py", "x = 2\n")
        self.assertBlocks()

    def test_stamp_is_a_tree_object(self):
        self._write("app.py", "x = 2\n")
        self.mark_synced()
        with open(os.path.join(self.cwd, ".prd-drift-queue", ".last-sync")) as fh:
            ref = fh.read().split()[0]
        self.assertEqual(self.git("cat-file", "-t", ref).strip(), "tree")

    def test_mark_synced_clears_markers_only_and_leaves_the_real_index_alone(self):
        self._write("app.py", "x = 2\n")
        self._write(os.path.join("src", "new_mod.py"), "y = 1\n")
        qdir = os.path.join(self.cwd, ".prd-drift-queue")
        os.makedirs(os.path.join(qdir, "keepdir"))
        for name in ("1_app.py", "prd_2_PRD.md"):
            open(os.path.join(qdir, name), "w").close()
        before = self.git("status", "--porcelain", "--untracked-files=all")
        self.mark_synced()
        # The directory's own .gitignore is kept like the stamp: both are dotfiles.
        self.assertEqual(sorted(os.listdir(qdir)), [".gitignore", ".last-sync", "keepdir"])
        # The snapshot runs in a scratch index: nothing gets staged, and untracked
        # files stay untracked.
        after = self.git("status", "--porcelain", "--untracked-files=all")

        def comparable(status):
            # Running the reconciler imports drift_queue, so Python writes a __pycache__
            # beside it — an import side effect, not an index change.
            return sorted(l for l in status.splitlines()
                          if ".prd-drift-queue" not in l and "__pycache__" not in l)
        self.assertEqual(comparable(after), comparable(before))
        staged = subprocess.run(self.GIT + ["diff", "--cached", "--quiet"], cwd=self.cwd)
        self.assertEqual(staged.returncode, 0, "real index was modified")


class TestReconcileWithBootstrapGitignore(TestReconcileAgainstAuditedTree):
    """Every test above, in a repo whose .gitignore is what bootstrap_project.sh writes.

    Regression for the first version of the tree stamp (2026-09-30): the snapshot staged
    with an exclude pathspec naming `.prd-drift-queue`, and once that directory is
    gitignored — which bootstrap does in every project — git reports the pathspec as an
    attempt to add an ignored path and exits 1. The snapshot then read as failed,
    mark-synced wrote a legacy commit stamp, and the reconciler fell back to the old
    scan: the endless re-queue loop came back in exactly the standard configuration,
    while every test passed because no test repo ignored the queue directory.
    """

    GITIGNORE = (".prd-drift-queue/\n.pattern-capture-queue/\n.claude/\nCLAUDE.md\n"
                 ".no-drift-gate\n")


class TestCaptureMiner(unittest.TestCase):
    """The Stop-hook miner should detect resolved failures for Bash AND MCP tools."""

    def _load(self):
        spec = importlib.util.spec_from_file_location(
            "capture_candidates", os.path.join(HOOKS, "capture_candidates.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _transcript(self, entries):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "t.jsonl")
        with open(p, "w") as fh:
            for obj in entries:
                fh.write(json.dumps(obj) + "\n")
        return p

    @staticmethod
    def _use(tid, name, command=""):
        return {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tid, "name": name, "input": {"command": command}}]}}

    @staticmethod
    def _result(tid, out, is_error=False):
        return {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid, "content": out, "is_error": is_error}]}}

    def _use_mcp(self, tid, name, given):
        entry = self._use(tid, name)
        entry["message"]["content"][0]["input"] = given
        return entry

    def test_mines_bash_and_mcp_corrected_calls(self):
        cc = self._load()
        entries = [
            self._use("b1", "Bash", "cd x && git rebase origin/main 2>&1 | tail -3"),
            self._result("b1", "error: cannot rebase: You have unstaged changes."),
            self._use_mcp("m1", "execute-aql-query",
                          {"aql_query": "FOR p IN c RETURN {k: p._key, desc: p.text}"}),
            self._result("m1", json.dumps({"result": {
                "error": "AQL: syntax error, unexpected DESC", "error_code": 1501}})),
            self._use("b2", "Bash", "cd x && git rebase --autostash origin/main"),
            self._result("b2", "Successfully rebased"),
            self._use_mcp("m2", "execute-aql-query",
                          {"aql_query": "FOR p IN c RETURN {k: p._key, descr: p.text}"}),
            self._result("m2", json.dumps({"result": {"rows": []}})),
        ]
        candidates, n = cc.mine(self._transcript(entries))
        self.assertEqual(n, 4)                       # 4 tool events recorded (Bash + MCP)
        git, aql = (c["evidence"] for c in candidates)
        self.assertEqual(git, {
            "tool": "git", "error": "error: cannot rebase: You have unstaged changes.",
            "failed": "git rebase origin/main",
            "succeeded": "git rebase --autostash origin/main"})
        self.assertEqual(aql["tool"], "execute-aql-query")
        self.assertIn("unexpected DESC", aql["error"])
        self.assertIn("descr:", aql["succeeded"])

    def test_edit_write_churn_is_ignored(self):
        cc = self._load()
        entries = [
            self._use("e1", "Edit", ""),
            self._result("e1", "error: file not found", is_error=True),
            self._use("e2", "Edit", ""),
            self._result("e2", "ok"),
        ]
        candidates, n = cc.mine(self._transcript(entries))
        self.assertEqual(n, 0)          # Edit/Write are not captured
        self.assertEqual(candidates, [])


class TestCaptureCorrectedCalls(unittest.TestCase):
    """A candidate is a call that was wrong and the change that fixed it.

    Until 2026-12-25 any failure followed by a success of "the same program" (the
    first word of the last pipeline segment) was a candidate. 68 local transcripts
    yielded 1,070, and of 40 sampled 2 were real. The cases are modelled on those.
    """

    _load = TestCaptureMiner._load
    _transcript = TestCaptureMiner._transcript
    _use = staticmethod(TestCaptureMiner._use)
    _use_mcp = TestCaptureMiner._use_mcp
    _result = staticmethod(TestCaptureMiner._result)

    def _pairs(self, before, error, after, tool="Bash", ok="done", between=()):
        cc = self._load()
        if tool == "Bash":
            before, after = {"command": before}, {"command": after}
        # Bash failures carry the harness flag, so a pair that is not mined was
        # rejected by the pairing rules and not because the failure went unnoticed.
        entries = [self._use_mcp("a", tool, before),
                   self._result("a", error, is_error=tool == "Bash")]
        for i, command in enumerate(between):
            entries += [self._use(f"x{i}", "Bash", command), self._result(f"x{i}", "ok")]
        entries += [self._use_mcp("b", tool, after), self._result("b", ok)]
        return [c["evidence"] for c in cc.mine(self._transcript(entries))[0]]

    def test_corrected_commands_are_mined(self):
        for before, error, after in (
            ("git branch -d topic/x", "error: the branch 'topic/x' is not fully merged",
             "git branch -D topic/x"),
            ("cd w; git grep -n 'def f' -A30 -- src | head",
             "fatal: unable to resolve revision: -A30", "git grep -n 'def f' -- src"),
            ("docker run -d --name db -p 127.0.0.1:18529:8529 arangodb:3.12 && sleep 5",
             "docker: Error response from daemon: port is already allocated",
             "docker run -d --name db -p 127.0.0.1:18631:8529 arangodb:3.12"),
            # -q is normally only noise, but here it is what the program rejected.
            ("python3 -m venv .v -q", "venv: error: unrecognized arguments: -q",
             "python3 -m venv .v"),
            ("byoc rollback --to 1.9.1 <<'E'\nit's unbalanced\nE",
             "error: app 1.9.1 is not uploaded. Available: 1.9.0-1, 1.9.1-1",
             "byoc rollback --to 1.9.1-1"),
        ):
            with self.subTest(before=before):
                self.assertEqual(len(self._pairs(before, error, after)), 1)

    def test_unrelated_or_routine_pairs_are_not(self):
        fail = "error: cannot rebase: You have unstaged changes."
        for why, before, error, after in (
            ("same trailing program only", "git rebase main | tail -3", fail,
             "gh pr list --limit 3 | tail -3"),
            ("identical retry", "git rebase main", fail, "git rebase main"),
            ("only verbosity changed", "git rebase main", fail, "git rebase -q main"),
            ("another subcommand", "git rebase main", fail, "git status main"),
            ("a test turning green", "pytest -q tests/a.py", "FAILED tests/a.py::t - boom",
             "pytest -q -x tests/a.py"),
            ("another program failed", "git show docs/x --stat; ls docs/x",
             "ls: docs/x: invalid argument", "git show docs/y --stat"),
            ("the target was not there", "git show v2 --stat",
             "fatal: ambiguous argument 'v2': unknown revision", "git show v1 --stat"),
            ("the same call also worked later", "git rebase main", fail,
             "git rebase main && git rebase --autostash main"),
            ("shell plumbing", "sed -n -z 1p x", "sed: invalid option -- z", "sed -n 1p x"),
            ("a different call altogether", "gh run list --branch a", "gh: unknown flag --branch",
             "gh run list --limit 3 --json name,status -q .[0].name --repo a/b"),
            ("the error names an argument both share, and no option changed",
             "docker exec webapp ready -U me", "error: webapp is paused",
             "docker exec webapp ready -U you"),
            ("an outage", "gh api repos/a/b --jq .id", "error: api: connection refused",
             "gh api repos/a/c --jq .id"),
            ("a missing token scope", "gh api orgs/a/x --jq .id",
             'gh: This API operation needs the "admin:org" scope.', "gh api repos/a/x --jq .id"),
            ("no error text to judge by", "git rebase main", "FAILED",
             "git rebase --autostash main"),
            ("unparseable shell", "git rebase 'main", fail, "git rebase --autostash main"),
        ):
            with self.subTest(why=why):
                self.assertEqual(self._pairs(before, error, after), [])

    def test_the_correction_must_follow_soon(self):
        case = ("git rebase main", "error: cannot rebase: You have unstaged changes.",
                "git rebase --autostash main")
        window = self._load().WINDOW
        self.assertEqual(len(self._pairs(*case, between=["ls"] * (window - 1))), 1)
        self.assertEqual(self._pairs(*case, between=["ls"] * window), [])

    def test_mcp_pairs_need_a_teaching_error_and_a_changed_call(self):
        def error(message):
            return json.dumps({"contractVersion": "3.0", "status": "error", "data": None,
                               "error": {"code": "1", "message": message}},
                              separators=(",", ":"))
        base = {"collection_name": "alerts", "search_fields": {"_key": "a"},
                "document_data": {"_key": "a", "state": "resolved"}}
        fixed = dict(base, document_data={"_key": "a", "state": "closed"})
        tool = "mcp__mem-mcp__upsert-document"
        rule = error("alerts: state must be open or closed")
        self.assertEqual(self._pairs(base, rule, fixed, tool), [{
            "tool": tool, "error": "alerts: state must be open or closed",
            "failed": '{"document_data.state": "resolved"}',
            "succeeded": '{"document_data.state": "closed"}'}])
        for why, text, after in (
            ("identical retry", rule, base),
            ("another document", rule, {"collection_name": "other", "x": [1, 2, 3, 4, 5, 6]}),
            ("timeout", error("runtime_limit_exceeded"), fixed),
            ("the schema error already says the fix",
             error("1 validation error for upsertArguments search_fields Field required"), fixed),
            ("an error with no content", error("AQL Error: None"), fixed),
        ):
            with self.subTest(why=why):
                self.assertEqual(self._pairs(base, text, after, tool), [])

    def test_a_successful_call_that_returns_an_error_text_did_not_fail(self):
        returned = ('{"contractVersion":"3.0","status":"success","data":'
                    '{"note":"error: AQL [ERR 1501] seen earlier"}}')
        self.assertEqual(self._pairs({"k": "a", "limit": 5, "x": 1}, returned,
                                     {"k": "a", "limit": 6, "x": 1}, "mcp__m-x__read-doc"), [])

    def test_one_mistake_repeated_is_one_candidate(self):
        entries = []
        for i in range(3):
            entries += [
                self._use(f"f{i}", "Bash", f"git branch -d topic/{i}"),
                self._result(f"f{i}", f"error: the branch 'topic/{i}' is not fully merged"),
                self._use(f"s{i}", "Bash", f"git branch -D topic/{i}"),
                self._result(f"s{i}", "Deleted")]
        self.assertEqual(len(self._load().mine(self._transcript(entries))[0]), 1)

    def test_pasted_and_quoted_text_is_not_a_correction(self):
        cc = self._load()

        def corrections(text):
            entry = {"type": "user", "message": {"content": text}}
            return cc.mine(self._transcript([entry]))[0]

        self.assertEqual(corrections('Should we file the "still wrong" issues?'), [])
        self.assertEqual(corrections("no need, leave it running"), [])
        self.assertEqual(corrections(
            '<pasted_content id="1"> that\'s wrong </pasted_content id="1"> summarise it'), [])
        self.assertEqual(len(corrections(
            'that\'s wrong <pasted_content id="1"> x </pasted_content id="1">')), 1)
        self.assertEqual(len(corrections("No dont do that")), 1)


class TestCaptureErrorMarkers(unittest.TestCase):
    """A result is a failure by its text only when the text has the shape of a diagnostic.

    The marker pattern once matched `401`, `403`, `500`, `failed`, `error` and
    `Exception` wherever they stood. Triage of one project's queue on 2026-12-25 found 3 of
    its 8 candidates were such matches inside data and prose, and across 60 local
    transcripts the pattern called a fifth of all unflagged results failures.
    """

    _load = TestCaptureMiner._load
    _transcript = TestCaptureMiner._transcript
    _use = staticmethod(TestCaptureMiner._use)
    _result = staticmethod(TestCaptureMiner._result)

    #: Output of commands that worked, modelled on real transcripts with the values
    #: replaced. The first three have the shape of the hits that triage found.
    NOT_FAILURES = (
        "OWNS 2 12 24 22 1940312 0\nUSES 2 1 2 2 150076 0",
        '{"obs":[{"_key":"proj_20260102_174500_1","detail":"..."}],"error":null}',
        "Every saved query MUST run and return non-error results.",
        # status codes that are only numbers
        "497-    self,\n498-    db: StandardDatabase,\n500-    retries: int,",
        "| run-a | 6 | 0.401 | 0.342 | 0.500 |",
        "src/a.py:10:1: F401 'typing.Tuple' imported but unused",
        "#403 OPEN updated 11-20T06:54 comments=0",
        "99a5403 docs: describe the retry policy",
        'assert "LIMIT 500" in sql',
        "raise HTTPException(status_code=500, detail=str(e))",
        # failed, as a counter or in prose
        '{"_key":"k","usage_count":4,"applied_worked":3,"applied_failed":0}',
        "{'claims': 2, 'verified': 2, 'failed': 0, 'action_required': ''}",
        "test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured",
        "5563 passed, 107 skipped, 16 xfailed, 939 warnings in 87.12s",
        "fix(api): say when the check was skipped, not just when it failed (#21)",
        # error, in prose and in source being read
        "refused with an error naming the column, and loads nothing.",
        "### 8.5 Error handling\n\nAll error messages shown to the user are short.",
        'eprintln!("error: {err}");',
        'error_msg = f"parse error: {exc}"',
        "match err {\n    Error::Parse { message, line, .. } => {",
        "import urllib.error\nimport urllib.request",
        "All checks passed!\n0 errors, 0 warnings",
        # Exception, in source being read
        "    try:\n        col.insert(doc)\n    except Exception:\n        return {}",
        "    except Exception as exc:  # noqa: BLE001",
        "    except (KeyError, FooException):\n        pass",
        "from fastapi import Depends, HTTPException, Request",
        "a named exception: NotConfigured, raised from the request helper",
    )

    #: Output of commands that failed without the harness saying so, e.g. behind a pipe.
    FAILURES = (
        "Traceback (most recent call last):\n  File \"x.py\", line 1",
        "zsh: command not found: shuf",
        "ls: AGENTS.md: No such file or directory",
        "AQLQueryExecuteError: [HTTP 400][ERR 1501] syntax error, unexpected DESC",
        "fatal: not a git repository",
        '{"result": {"error": "AQL: syntax error", "error_code": 1501}}',
        "✗ 2 checks did not pass",
        "error: failed to push some refs to 'origin'",
        "src/a.py:90: error: Incompatible types in assignment  [assignment]",
        "Error response from daemon: No such container: x",
        "ERROR tests/test_parser.py - ImportError",
        "error[E0308]: mismatched types",
        "app/layout.tsx(1,31): error TS2307: Cannot find module 'next'",
        "Found 3 errors in 1 file (checked 97 source files)",
        "!!!!! Interrupted: 1 error during collection !!!!!",
        "FAILED tests/test_x.py::test_y - AssertionError",
        "1 failed, 97 passed, 1 deselected in 1.60s",
        "test result: FAILED. 22 passed; 2 failed; 0 ignored",
        "trim trailing whitespace..................................Failed",
        "java.lang.IllegalStateException: no session",
        "EXCEPTION: AQLQueryExecuteError",
        'Exception in thread "main" java.lang.Error',
        "gh: Resource not accessible by integration (HTTP 403)",
        "HTTP/1.1 500 Internal Server Error",
        "error: POST /api/v1/items -> HTTP 500: {\"code\":13}",
        '{"message":"Must have admin rights","status":"403"}',
        "request finished status_code=500 path=/graphs",
        '{"code":401,"error":true,"errorMessage":"User not authenticated","errorNum":11}',
        "requests.exceptions.HTTPError: 403 Client Error: Forbidden for url",
        "401 Unauthorized",
    )

    def test_working_output_that_mentions_a_marker_is_not_a_failure(self):
        cc = self._load()
        for out in self.NOT_FAILURES:
            with self.subTest(out=out):
                m = cc.ERROR_MARKER_RE.search(out)
                self.assertIsNone(m, m and "matched %r" % m.group(0))

    def test_a_diagnostic_is_a_failure(self):
        cc = self._load()
        for out in self.FAILURES:
            with self.subTest(out=out):
                self.assertIsNotNone(cc.ERROR_MARKER_RE.search(out))

    def _candidates(self, output, **flag):
        """Queue size for a call that returned `output`, then worked once corrected."""
        cc = self._load()
        return len(cc.mine(self._transcript([
            self._use("b1", "Bash", "pairs run --all"), self._result("b1", output, **flag),
            self._use("b2", "Bash", "pairs run"), self._result("b2", "done")]))[0])

    def test_a_number_in_the_output_queues_no_candidate(self):
        """End to end: a count that happens to contain 403."""
        said = "\npairs: unknown option --all"
        self.assertEqual(self._candidates(self.NOT_FAILURES[0] + said), 0)
        self.assertEqual(self._candidates("HTTP 403" + said), 1)       # control

    def test_the_harness_flag_still_counts_without_any_marker(self):
        said = "pairs: unknown option --all"
        self.assertIsNone(self._load().ERROR_MARKER_RE.search(said))
        self.assertEqual(self._candidates(said, is_error=True), 1)
        self.assertEqual(self._candidates(said), 0)                    # control


class TestCaptureTriageSticks(unittest.TestCase):
    """Deleting a reviewed queue file must not be undone by the next stop.

    The miner runs at every stop and re-reads the whole transcript. Until the
    ledger existed, the queue file /pattern-save had just deleted came back at
    the next stop with the same candidates, so triage never stuck: in an
    arango-entity-resolution session on 2026-12-19..21 the same 8 candidates
    were deleted three times and returned each time.
    """

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cwd = self.dir.name
        self.transcript = os.path.join(self.cwd, "t.jsonl")
        self.queue = os.path.join(self.cwd, ".pattern-capture-queue", "sess-1.json")
        self.write(5)

    def write(self, n):
        """A transcript with n distinct resolved failures (2n tool calls)."""
        with open(self.transcript, "w") as fh:
            for i in range(n):
                for tid, ok in ((f"f{i}", False), (f"s{i}", True)):
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [
                        {"type": "tool_use", "id": tid, "name": "Bash",
                         "input": {"command": f"tool{i} run "
                                              + ("--good" if ok else "--bad")}}]}}) + "\n")
                    fh.write(json.dumps({"type": "user", "message": {"content": [
                        {"type": "tool_result", "tool_use_id": tid,
                         "content": "ok" if ok else f"tool{i}: unknown option --bad",
                         "is_error": not ok}]}}) + "\n")

    def stop(self, session="sess-1"):
        # The queue follows CLAUDE_PROJECT_DIR: inherited, it would be the real project's.
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
        subprocess.run([sys.executable, os.path.join(HOOKS, "capture_candidates.py")],
                       cwd=self.cwd, env=env, input=json.dumps(
                           {"transcript_path": self.transcript, "session_id": session}),
                       text=True, capture_output=True, timeout=30, check=True)

    def queued(self):
        if not os.path.exists(self.queue):
            return []
        with open(self.queue) as fh:
            return [c["summary"].split("'")[1] for c in json.load(fh)["candidates"]]

    def test_a_deleted_queue_file_stays_deleted(self):
        self.stop()
        self.assertEqual(len(self.queued()), 5)
        os.remove(self.queue)
        self.stop()
        self.assertFalse(os.path.exists(self.queue),
                         f"triaged candidates came back: {self.queued()}")

    def test_control_an_untriaged_queue_survives_the_next_stop(self):
        """Without this, the test above would pass if the miner queued nothing."""
        self.stop()
        first = self.queued()
        self.stop()
        self.assertEqual(self.queued(), first)
        self.assertEqual(len(first), 5)

    def test_a_new_candidate_after_triage_is_queued_alone(self):
        self.stop()
        os.remove(self.queue)
        self.write(6)
        self.stop()
        self.assertEqual(self.queued(), ["tool5"])

    def test_removing_one_entry_dismisses_only_that_one(self):
        self.stop()
        with open(self.queue) as fh:
            data = json.load(fh)
        data["candidates"] = [c for c in data["candidates"] if "'tool0'" not in c["summary"]]
        with open(self.queue, "w") as fh:
            json.dump(data, fh)
        self.stop()
        self.assertEqual(sorted(self.queued()), ["tool1", "tool2", "tool3", "tool4"])

    def test_triaged_candidates_do_not_crowd_out_unseen_ones(self):
        """The cap of 8 is applied after triage, or candidates 9+ would never surface."""
        self.write(10)
        self.stop()
        self.assertEqual(len(self.queued()), 8)
        os.remove(self.queue)
        self.stop()
        self.assertEqual(sorted(self.queued()), ["tool8", "tool9"])

    def test_a_lesson_queued_in_one_session_is_not_queued_in_the_next(self):
        self.stop()
        self.write(6)
        self.stop("sess-2")
        with open(self.queue.replace("sess-1", "sess-2")) as fh:
            queued = json.load(fh)["candidates"]
        self.assertEqual([c["evidence"]["tool"] for c in queued], ["tool5"])

    def test_the_digest_does_not_count_the_ledger(self):
        """session_recall counts *.json in the queue directory as pending reviews."""
        self.stop()
        os.remove(self.queue)
        self.stop()
        names = os.listdir(os.path.dirname(self.queue))
        self.assertEqual([n for n in names if n.endswith(".json")], [])
        self.assertIn(".seen-sess-1", names)


class TestCursorApplyGate(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cwd = self.dir.name
        self.previous = os.getcwd()
        os.chdir(self.cwd)
        self.tracker = _load("cursor_apply_tracker", CURSOR_APPLY_TRACKER)
        self.stop = _load("cursor_stop_gate", CURSOR_STOP_GATE)

    def tearDown(self):
        os.chdir(self.previous)
        self.dir.cleanup()

    def test_search_then_apply_clears_pending_attribution(self):
        search = {
            "conversation_id": "conv-1",
            "tool_name": "pattern-search",
            "tool_input": {"query_text": "a hard problem"},
            "tool_output": json.dumps(
                {"results": [{"_key": "pattern-a"}, {"_key": "pattern-b"}]}
            ),
        }
        state, surfaced = self.tracker.update_state(search)
        self.assertEqual(surfaced, ["pattern-a", "pattern-b"])
        self.assertEqual(state["last_query"], "a hard problem")
        self.assertIn("pattern-a", self.stop.followup(search))

        applied = {
            "conversation_id": "conv-1",
            "tool_name": "pattern-applied",
            "tool_input": {"keys": ["pattern-a", "pattern-b"]},
        }
        self.tracker.update_state(applied)
        self.assertEqual(self.stop.followup(applied), "")

    def test_viewed_results_are_not_auto_applied(self):
        payload = {
            "conversation_id": "conv-2",
            "tool_name": "MCP:pattern-search",
            "tool_output": {"result": [{"_key": "only-surfaced"}]},
        }
        self.tracker.update_state(payload)
        message = self.stop.followup(payload)
        self.assertIn("1 surfaced pattern(s) unresolved", message)
        self.assertIn("pattern-applied with only those key(s)", message)
        # Must name a runnable command, not just describe the desired state.
        self.assertIn("dismiss_surfaced.py conv-2 only-surfaced", message)
        # Cursor parity on the third door (see the Claude gate test for why).
        self.assertIn("outcome='failed'", message)
        self.assertIn("outcome='worked'", message)
        self.assertIn("Do not use (3) for something you actually tried", message)

    def test_dismissed_keys_resolve_the_cursor_gate(self):
        # Cursor keeps its session state under .cursor/, so it needs the same
        # resolved = applied | dismissed arithmetic as the Claude gate.
        payload = {
            "conversation_id": "conv-3",
            "tool_name": "pattern-search",
            "tool_output": json.dumps({"results": [{"_key": "a"}, {"_key": "b"}]}),
        }
        self.tracker.update_state(payload)
        self.assertIn("2 surfaced pattern(s) unresolved", self.stop.followup(payload))

        path = os.path.join(".cursor", ".shared-memory-sessions", "conv-3.json")
        with open(path) as fh:
            state = json.load(fh)
        state["applied_keys"] = ["a"]
        state["dismissed_keys"] = ["b"]
        with open(path, "w") as fh:
            json.dump(state, fh)
        self.assertEqual(self.stop.followup(payload), "")

    def test_cursor_drift_gate_ignores_the_stamp_and_gitignore(self):
        """After /prd-sync the queue holds only dotfiles; counting them blocked forever."""
        os.makedirs(".prd-drift-queue")
        for name in (".last-sync", ".gitignore"):
            open(os.path.join(".prd-drift-queue", name), "w").close()
        self.assertEqual(self.stop.followup({"conversation_id": "conv-4"}), "")

    def test_cursor_drift_gate_returns_followup(self):
        os.makedirs(".prd-drift-queue")
        open(".prd-drift-queue/1_app.py", "w").close()
        open(".prd-drift-queue/prd_2_PRD.md", "w").close()
        message = self.stop.followup({"conversation_id": "conv-3"})
        self.assertIn("2 change(s)", message)
        self.assertIn("1 PRD edit(s)", message)


class TestDismissSurfaced(unittest.TestCase):
    """The third state: reviewed, and deliberately not reused."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.previous = os.getcwd()
        os.chdir(self.dir.name)

    def tearDown(self):
        os.chdir(self.previous)
        self.dir.cleanup()

    def _seed(self, runtime=".claude", sid="s1", **state):
        d = os.path.join(runtime, ".shared-memory-sessions")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"{sid}.json"), "w") as fh:
            json.dump(state, fh)
        return os.path.join(d, f"{sid}.json")

    def _run(self, *args):
        return subprocess.run([sys.executable, DISMISS, *args],
                              capture_output=True, text=True)

    def test_dismissal_records_without_writing_an_apply_event(self):
        path = self._seed(surfaced_keys=["p1", "p2"], applied_keys=["p1"])
        proc = self._run("s1", "p2")
        self.assertEqual(proc.returncode, 0)
        with open(path) as fh:
            state = json.load(fh)
        self.assertEqual(state["dismissed_keys"], ["p2"])
        # Reuse attribution must remain the sole business of pattern-applied, or
        # dismissal would inflate usage_count and corrupt success-rate ranking.
        self.assertEqual(state["applied_keys"], ["p1"])

    def test_refuses_key_never_surfaced(self):
        self._seed(surfaced_keys=["p1"])
        proc = self._run("s1", "never-seen")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Not surfaced", proc.stderr)

    def test_refuses_key_already_applied(self):
        self._seed(surfaced_keys=["p1"], applied_keys=["p1"])
        proc = self._run("s1", "p1")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Already attributed", proc.stderr)

    def test_refuses_when_session_has_no_state(self):
        proc = self._run("ghost-session", "p1")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("No surfaced state", proc.stderr)

    def test_finds_cursor_state_too(self):
        # One tool serves both runtimes; Cursor namespaces its state under .cursor/.
        path = self._seed(runtime=".cursor", sid="conv-9", surfaced_keys=["c1"])
        self.assertEqual(self._run("conv-9", "c1").returncode, 0)
        with open(path) as fh:
            self.assertEqual(json.load(fh)["dismissed_keys"], ["c1"])


class TestClaudeApplyTracker(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.previous = os.getcwd()
        os.chdir(self.dir.name)
        self.tracker = _load("claude_apply_tracker", CLAUDE_APPLY_TRACKER)

    def tearDown(self):
        os.chdir(self.previous)
        self.dir.cleanup()

    def test_tracks_search_and_apply_without_auto_applying(self):
        # update() returns {"surfaced": [...], "contested": ...} since 2026-11-14: the
        # hook now also checks an apply claim against the project's own checks, and a
        # bare list had nowhere to carry that. See tests/test_outcome_evidence.py.
        result = self.tracker.update({
            "session_id": "s1",
            "tool_name": "mcp__arangodb-memory-mcp__pattern-search",
            "tool_response": {"result": {"patterns": [{"_key": "p1"}]}},
        })
        self.assertEqual(result["surfaced"], ["p1"])
        self.assertIsNone(result["contested"])
        path = os.path.join(".claude", ".shared-memory-sessions", "s1.json")
        with open(path) as fh:
            state = json.load(fh)
        self.assertEqual(state["surfaced_keys"], ["p1"])
        self.assertNotIn("applied_keys", state)

        self.tracker.update({
            "session_id": "s1",
            "tool_name": "mcp__arangodb-memory-mcp__pattern-applied",
            "tool_input": {"keys": ["p1"]},
        })
        with open(path) as fh:
            state = json.load(fh)
        self.assertEqual(state["applied_keys"], ["p1"])


class TestSessionRecallParsing(unittest.TestCase):
    def setUp(self):
        self.mod = _load_session_recall()
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.dir.cleanup()

    def _write(self, text):
        path = os.path.join(self.dir.name, "CLAUDE.md")
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def test_rendered_values_parse(self):
        path = self._write(CLAUDE_MD)
        cfg = self.mod.parse_claude_md(path)
        self.assertEqual(cfg["project_id"], "demo-api")
        self.assertEqual(cfg["project_type"], "web-api")
        self.assertEqual(cfg["prd_file"], "docs/PRD.md")

    def test_unrendered_placeholders_are_skipped(self):
        path = self._write("- PROJECT_ID: <unique-kebab-case-id>\n"
                           "- PRD_FILE: <relative path to your PRD, e.g. docs/PRD.md>\n")
        cfg = self.mod.parse_claude_md(path)
        self.assertNotIn("project_id", cfg)
        self.assertNotIn("prd_file", cfg)

    def test_missing_file_returns_empty(self):
        self.assertEqual(self.mod.parse_claude_md(
            os.path.join(self.dir.name, "nope.md")), {})

    def test_markdown_decorated_values_parse(self):
        """Humans format these docs: `id`, **id**, "id".

        A real project (arango-sparql-py) wrapped every identity value in
        backticks; the old [A-Za-z0-9._-]+ pattern could not match it, so
        project_id came back empty and the ENTIRE digest returned early — silent,
        indistinguishable from "nothing to report" (same failure mode as the
        reserved-keyword bug in PR #1).
        """
        path = self._write("- PROJECT_ID: `arango-sparql-py`\n"
                           "- PROJECT_TYPE: **microservice**\n"
                           '- PRD_FILE: "docs/architecture/PRD.md"\n')
        cfg = self.mod.parse_claude_md(path)
        self.assertEqual(cfg["project_id"], "arango-sparql-py")
        self.assertEqual(cfg["project_type"], "microservice")
        self.assertEqual(cfg["prd_file"], "docs/architecture/PRD.md")

    def test_decorated_placeholders_are_still_skipped(self):
        """Stripping decoration must not let a placeholder through."""
        path = self._write("- PROJECT_ID: `<unique-kebab-case-id>`\n")
        self.assertNotIn("project_id", self.mod.parse_claude_md(path))

    def test_agents_md_is_preferred_over_claude_md(self):
        # AGENTS.md (the consolidated canonical doc) wins when both exist; a stale
        # CLAUDE.md left over from the migration must not shadow it.
        with open(os.path.join(self.dir.name, "AGENTS.md"), "w") as fh:
            fh.write("- PROJECT_ID: from-agents\n- PRD_FILE: docs/PRD.md\n")
        with open(os.path.join(self.dir.name, "CLAUDE.md"), "w") as fh:
            fh.write("- PROJECT_ID: from-claude\n- PRD_FILE: STALE.md\n")
        cwd = os.getcwd()
        os.chdir(self.dir.name)  # no-arg parse resolves relative names against CWD
        try:
            cfg = self.mod.parse_claude_md()
        finally:
            os.chdir(cwd)
        self.assertEqual(cfg["project_id"], "from-agents")
        self.assertEqual(cfg["prd_file"], "docs/PRD.md")

    def test_falls_back_to_claude_md_when_no_agents_md(self):
        # Legacy repos that never migrated (only CLAUDE.md present) still resolve.
        with open(os.path.join(self.dir.name, "CLAUDE.md"), "w") as fh:
            fh.write(CLAUDE_MD)
        cwd = os.getcwd()
        os.chdir(self.dir.name)
        try:
            cfg = self.mod.parse_claude_md()
        finally:
            os.chdir(cwd)
        self.assertEqual(cfg["project_id"], "demo-api")
        self.assertEqual(cfg["prd_file"], "docs/PRD.md")

    def test_recall_logging_is_distinct_from_interactive_search(self):
        calls = []
        original = self.mod.aql
        self.mod.aql = lambda *args, **kwargs: calls.append((args, kwargs))
        previous = os.environ.pop("SHARED_MEMORY_DISABLE_RECALL_LOG", None)
        try:
            self.mod.log_recall("http://db", "memory", "auth", "demo-api", ["p1"])
        finally:
            self.mod.aql = original
            if previous is not None:
                os.environ["SHARED_MEMORY_DISABLE_RECALL_LOG"] = previous
        self.assertEqual(len(calls), 1)
        query = calls[0][0][3]
        self.assertIn('mode: "session_recall"', query)
        self.assertEqual(calls[0][0][4], {"pid": "demo-api", "keys": ["p1"]})


class TestDigestCap(unittest.TestCase):
    """REQ-030: a printed-size cap shortens the protocol before it drops a
    higher-priority line. Drop order is the reverse of the keep order:
    top-ranked, then feedback, then alert ids, then the staleness line."""

    def setUp(self):
        self.mod = _load_session_recall()

    def _digest(self, cap, feedback=None, top=None, alerts=None):
        return self.mod.compose_digest(
            "[SHARED-MEMORY] Session digest for project 'demo':",
            "  Open drift gaps: 2",
            alerts if alerts is not None else ["REQ-001", "REQ-002"],
            "  ⚠ PRD changed since the last sync — requirements may have shifted.",
            feedback if feedback is not None else ["    - prefer the explicit outcome"],
            top if top is not None else ["    - [pattern/api] retry budget  (k1)"],
            cap=cap, gap_suffix="   Last /prd-sync: never")

    def test_alert_ids_sit_between_the_count_and_the_sync_time(self):
        text, _ = self._digest(cap=10**9)
        self.assertIn("  Open drift gaps: 2 — REQ-001, REQ-002   Last /prd-sync: never", text)

    def test_the_lowest_ranked_top_memory_drops_first(self):
        top = ["    - first-ranked", "    - second-ranked"]
        with_first, _ = self._digest(cap=10**9, top=top[:1])
        short = with_first.replace(self.mod.PROTOCOL_FULL, self.mod.PROTOCOL_SHORT)
        text, kept = self._digest(cap=len(short), top=top)
        self.assertEqual(kept, 1)
        self.assertIn("first-ranked", text)
        self.assertNotIn("second-ranked", text)

    def test_under_cap_keeps_the_full_protocol_and_every_section(self):
        text, kept = self._digest(cap=10000)
        self.assertIn("pattern you tried that did not help", text)
        self.assertIn("⚠ PRD changed", text)
        self.assertIn("REQ-001", text)
        self.assertIn("prefer the explicit outcome", text)
        self.assertIn("retry budget", text)
        self.assertEqual(kept, 1)
        self.assertLessEqual(len(text), 10000)

    def test_cap_shortens_the_protocol_before_dropping_a_section(self):
        full, _ = self._digest(cap=10**9)
        short = full.replace(self.mod.PROTOCOL_FULL, self.mod.PROTOCOL_SHORT)
        self.assertLess(len(short), len(full))
        text, kept = self._digest(cap=len(short))
        self.assertNotIn("pattern you tried that did not help", text)
        self.assertIn("worked or failed", text)
        self.assertIn("⚠ PRD changed", text)
        self.assertIn("REQ-001", text)
        self.assertIn("prefer the explicit outcome", text)
        self.assertEqual(kept, 1)

    def test_top_ranked_drops_before_feedback_alerts_or_staleness(self):
        feedback = ["    - " + ("f" * 40)]
        top = ["    - " + ("t" * 40), "    - " + ("u" * 40)]
        without_top, _ = self._digest(cap=10**9, feedback=feedback, top=[])
        short = without_top.replace(self.mod.PROTOCOL_FULL, self.mod.PROTOCOL_SHORT)
        text, kept = self._digest(cap=len(short), feedback=feedback, top=top)
        self.assertEqual(kept, 0)
        self.assertNotIn(self.mod.TOP_HEADER, text)
        self.assertIn("ffff", text)
        self.assertIn("REQ-001", text)
        self.assertIn("⚠ PRD changed", text)

    def test_feedback_drops_only_after_top_ranked_is_gone(self):
        feedback = ["    - keep-me", "    - drop-me-first"]
        top = ["    - top-line"]
        bare, _ = self._digest(cap=10**9, feedback=[], top=[])
        short = bare.replace(self.mod.PROTOCOL_FULL, self.mod.PROTOCOL_SHORT)
        # Room for the feedback header and one line, not the second and not top.
        one = short + "\n" + self.mod.FEEDBACK_HEADER + "\n    - keep-me"
        text, kept = self._digest(cap=len(one), feedback=feedback, top=top)
        self.assertEqual(kept, 0)
        self.assertIn("keep-me", text)
        self.assertNotIn("drop-me-first", text)
        self.assertNotIn("top-line", text)
        self.assertIn("REQ-002", text)
        self.assertIn("⚠ PRD changed", text)

    def test_an_alert_id_drops_only_after_memories_are_gone(self):
        feedback = ["    - guidance"]
        top = ["    - a pattern"]
        bare, _ = self._digest(cap=10**9, feedback=[], top=[], alerts=["REQ-001"])
        short = bare.replace(self.mod.PROTOCOL_FULL, self.mod.PROTOCOL_SHORT)
        # A trimmed id list says how many it leaves out, so the cap has to fit
        # "REQ-001, +1 more" or the last id is dropped with the one that did not fit.
        text, _kept = self._digest(cap=len(short) + len(", +1 more"), feedback=feedback, top=top,
                                   alerts=["REQ-001", "REQ-002-LONGER-THAN-THE-NOTE"])
        self.assertNotIn("guidance", text)
        self.assertNotIn("a pattern", text)
        self.assertIn("REQ-001", text)
        self.assertNotIn("REQ-002", text)
        self.assertIn("REQ-001, +1 more", text)
        self.assertIn("⚠ PRD changed", text)

    def test_staleness_is_the_last_line_dropped(self):
        header = "[SHARED-MEMORY] Session digest for project 'demo':"
        gap = "  Open drift gaps: 2   Last /prd-sync: never"
        floor = "\n".join([header, gap, self.mod.PROTOCOL_SHORT])
        text, kept = self._digest(cap=len(floor))
        self.assertEqual(kept, 0)
        self.assertNotIn("⚠ PRD changed", text)
        self.assertNotIn("REQ-001", text)
        self.assertIn("Last /prd-sync", text)
        self.assertIn("worked or failed", text)

    def _main_with_open_gaps(self, total):
        """Run main() against a database holding ``total`` open alerts."""
        mod = self.mod
        gaps = [{"req": f"REQ-{n:03d}"} for n in range(1, total + 1)]

        def fake_aql(_host, _db, _auth, query, *_args, **_kwargs):
            if "project_registry" in query:
                return [{"last_sync": "2026-12-01T00:00:00Z"}]
            if "drift_alerts" in query:
                # Honour the query: what it does not ask for, it does not get.
                if "LENGTH(gaps)" not in query:
                    return gaps[:10]
                return [{"total": total, "shown": gaps[:10]}]
            return []

        out = io.StringIO()
        with mock.patch.multiple(
                mod, aql=fake_aql, capture_queue_notice=lambda: None,
                log_recall=lambda *a, **k: None,
                parse_claude_md=lambda *a, **k: {"project_id": "demo"}), \
                contextlib.redirect_stdout(out):
            self.assertEqual(mod.main(), 0)
        return next(line for line in out.getvalue().splitlines()
                    if "Open drift gaps" in line)

    def test_the_gap_count_is_the_total_not_the_number_listed(self):
        """REQ-030: r2g had 16 open gaps on 2026-12-28 and the digest said 10."""
        line = self._main_with_open_gaps(16)
        self.assertIn("Open drift gaps: 16 — REQ-001,", line)
        self.assertIn("REQ-010, +6 more", line)
        self.assertNotIn("REQ-011", line)

    def test_a_complete_gap_list_says_nothing_about_more(self):
        line = self._main_with_open_gaps(10)
        self.assertIn("Open drift gaps: 10 — REQ-001,", line)
        self.assertNotIn("more", line)

    def test_no_open_gaps_prints_a_bare_zero(self):
        self.assertIn("Open drift gaps: 0   Last /prd-sync:", self._main_with_open_gaps(0))

    def test_the_recall_log_records_only_the_memories_printed(self):
        """main() must log the top-ranked keys the cap kept, not every key fetched."""
        mod = self.mod
        top_rows = [{"key": f"k{n}", "cat": "api", "type": "pattern",
                     "desc": f"memory number {n}"} for n in range(1, 6)]

        def fake_aql(_host, _db, _auth, query, *_args, **_kwargs):
            if "project_registry" in query:
                return [{"last_sync": "2026-12-01T00:00:00Z"}]
            if "drift_alerts" in query:
                return []
            if 'memory_type == "feedback"' in query:
                return []
            return top_rows

        logged = []
        original = {name: getattr(mod, name) for name in (
            "parse_claude_md", "capture_queue_notice", "aql", "log_recall",
            "compose_digest")}
        compose = mod.compose_digest
        # Room for the header, the gap line, two top-ranked lines and the short
        # protocol: three of the five fetched memories are cut.
        mod.parse_claude_md = lambda *a, **k: {"project_id": "demo", "project_type": "other"}
        mod.capture_queue_notice = lambda: None
        mod.aql = fake_aql
        mod.log_recall = lambda _h, _d, _a, _pid, keys, *_rest: logged.append(list(keys))
        bare, _ = compose("[SHARED-MEMORY] Session digest for project 'demo':",
                          "  Open drift gaps: 0", [], None, [],
                          [f"    - [pattern/api] memory number {n}  (k{n})" for n in (1, 2)],
                          cap=10**9, gap_suffix="   Last /prd-sync: 2026-12-01T00:00:00Z")
        cap = len(bare.replace(mod.PROTOCOL_FULL, mod.PROTOCOL_SHORT))
        mod.compose_digest = lambda *a, **k: compose(*a, **{**k, "cap": cap})
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                self.assertEqual(mod.main(), 0)
        finally:
            for name, value in original.items():
                setattr(mod, name, value)
        printed = out.getvalue()
        self.assertIn("(k1)", printed)
        self.assertIn("(k2)", printed)
        self.assertNotIn("(k3)", printed)
        self.assertEqual(logged, [["k1", "k2"]])


class TestSessionRecallFailOpen(TmpProject):
    def run_hook(self, with_claude_md=True):
        if not with_claude_md:
            os.remove(os.path.join(self.cwd, "CLAUDE.md"))
        env = dict(os.environ)
        # Force an unreachable host so the hook cannot touch a real database,
        # and env-pin every setting so ~/.claude.json is never consulted.
        env.update({"ARANGO_HOSTS": "http://127.0.0.1:9",
                    "ARANGO_ROOT_USERNAME": "nobody",
                    "ARANGO_ROOT_PASSWORD": "x",
                    "ARANGO_DEFAULT_DB_NAME": "memory",
                    "ARANGO_VERIFY_SSL": "true"})
        return subprocess.run([sys.executable, SESSION_RECALL],
                              capture_output=True, text=True, cwd=self.cwd, env=env,
                              timeout=30)

    def test_no_claude_md_exits_silently(self):
        proc = self.run_hook(with_claude_md=False)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    def test_unreachable_db_fails_open(self):
        proc = self.run_hook()
        self.assertEqual(proc.returncode, 0)

    def test_unreachable_db_fails_open_but_not_silent(self):
        # Fail-open must not mean fail-silent. A quiet exit makes a dead read path
        # indistinguishable from "nothing to report", which is how three multi-day
        # outages of this digest went unnoticed. The session must still succeed (rc 0)
        # AND the operator must be told the digest did not run.
        proc = self.run_hook()
        self.assertEqual(proc.returncode, 0)
        self.assertIn("[SHARED-MEMORY]", proc.stdout)
        self.assertIn("NOT active", proc.stdout)


if __name__ == "__main__":
    unittest.main()
