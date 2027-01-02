"""DB-free tests for the /prd-sync drift-alert citation sweep (Phase 2.6).

Run from the repo root:  python3 -m unittest discover tests

Every scenario is a real git repository in a temp dir: the sweep's whole job is to
compare a file at an alert's stamped commit with the working tree, so a fake git
would test the fake.
"""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = os.path.join(REPO, "templates", ".claude", "skills", "prd-sync")
SCRIPT = os.path.join(SKILL, "sweep_alerts.py")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sw = _load("sweep_alerts", SCRIPT)
ce = _load("check_evidence_for_sweep", os.path.join(SKILL, "check_evidence.py"))

BODY = [f"line {n}" for n in range(1, 41)]
BODY[19] = "def target_function(arg):"  # line 20
BODY[29] = "OTHER_CONSTANT = 3"  # line 30


class GitRepo:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.root, *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, rel, lines):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write("\n".join(lines) + "\n")

    def commit(self, msg="c"):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "--short", "HEAD")

    def close(self):
        self.tmp.cleanup()


class SweepCase(unittest.TestCase):
    def setUp(self):
        self.repo = GitRepo()
        self.repo.write("src/mod.py", BODY)
        self.repo.write("src/other.py", ["x = 1"])
        self.stamp = self.repo.commit("baseline")
        self.git = sw.Git(self.repo.root)

    def tearDown(self):
        self.repo.close()

    def sweep(self, evidence, commit="STAMP", base=None):
        commit = self.stamp if commit == "STAMP" else commit
        base_commit = self.git.resolve(base) if base else None
        return sw.sweep_alert(self.git, {"req_id": "FR-1", "evidence": evidence,
                                         "commit": commit},
                              base_commit, base.split("/")[-1] if base else "")

    def verdicts(self, result):
        return [c["verdict"] for c in result["citations"]]


class TestParseCitations(unittest.TestCase):
    def test_path_range_and_bare_continuations(self):
        got = sw.parse_citations(
            "src/a.py:10 (`do_it`); :20-22 (helper_fn) and src/b.ts:5 (makeThing)")
        self.assertEqual(got, [("src/a.py", 10, 10, "do_it"),
                               ("src/a.py", 20, 22, "helper_fn"),
                               ("src/b.ts", 5, 5, "makeThing")])

    def test_bare_continuation_before_any_path_names_nothing(self):
        self.assertEqual(sw.parse_citations(":12 then src/a.py:3"),
                         [("src/a.py", 3, 3, None)])

    def test_a_leading_dot_is_part_of_the_path(self):
        self.assertEqual(sw.parse_citations(".github/workflows/ci.yml:8 (`run`); :12 (.claude/a.py:3-4)"),
                         [(".github/workflows/ci.yml", 8, 8, "run"),
                          (".github/workflows/ci.yml", 12, 12, None),
                          (".claude/a.py", 3, 4, None)])

    def test_a_relative_prefix_or_an_ellipsis_is_not(self):
        for text, path in (("./src/a.py:2", "src/a.py"), ("../src/a.py:2", "src/a.py"),
                           ("see ...a.py:2", "a.py")):
            self.assertEqual(sw.parse_citations(text)[0][:2], (path, 2), text)

    def test_times_and_versions_are_not_citations(self):
        self.assertEqual(sw.parse_citations("re-cited 2026-12-26T15:30:00Z at v0.8:2"), [])

    def test_prose_yields_no_term_hint(self):
        # "the" and "DONE" are words, not symbols; a wrong hint is worse than none.
        self.assertIsNone(sw.parse_citations("src/a.py:1 (the delete action)")[0][3])
        self.assertIsNone(sw.parse_citations("src/a.py:1 (clause 3, DONE)")[0][3])

    def test_code_shaped_tokens_are_term_hints(self):
        for text, term in (("(MAX_RETRIES = 2)", "MAX_RETRIES"),
                           ("(the delete-connection-profile action)",
                            "delete-connection-profile"),
                           ("(calls openProfile here)", "openProfile")):
            self.assertEqual(sw.parse_citations("src/a.py:1 " + text)[0][3], term)


class TestStageOne(SweepCase):
    def test_a_citation_into_an_untouched_file_is_unchanged(self):
        self.repo.write("src/other.py", ["x = 2", "y = 3"])
        self.repo.commit()
        r = self.sweep("src/mod.py:20 (target_function)")
        self.assertEqual(self.verdicts(r), ["unchanged"])
        self.assertEqual(r["status"], "clean")


    def test_a_citation_under_a_dot_directory_is_found(self):
        # Its dot was dropped, so an alert citing CI always needed a look (#42).
        self.repo.write(".github/workflows/ci.yml", BODY)
        stamp = self.repo.commit()
        r = self.sweep(".github/workflows/ci.yml:20 (target_function)", commit=stamp)
        self.assertEqual(self.verdicts(r), ["unchanged"])
        self.assertEqual(r["status"], "clean")


class TestStageTwo(SweepCase):
    def test_a_displaced_line_under_a_dot_directory_is_remapped(self):
        self.repo.write(".github/workflows/ci.yml", BODY)
        stamp = self.repo.commit()
        self.repo.write(".github/workflows/ci.yml", ["new"] + BODY)
        r = self.sweep(".github/workflows/ci.yml:20 (target_function)", commit=stamp)
        self.assertEqual(r["status"], "remap")
        self.assertEqual(r["suggested_evidence"], ".github/workflows/ci.yml:21 (target_function)")

    def test_an_edit_below_the_line_leaves_it_intact(self):
        self.repo.write("src/mod.py", BODY + ["appended"])
        self.repo.commit()
        r = self.sweep("src/mod.py:20 (target_function)")
        self.assertEqual(self.verdicts(r), ["intact"])
        self.assertEqual(r["status"], "clean")

    def test_lines_inserted_above_displace_it_and_suggest_the_recite(self):
        self.repo.write("src/mod.py", ["new"] * 8 + BODY)
        self.repo.commit()
        r = self.sweep("src/mod.py:20 (target_function); :30 (OTHER_CONSTANT)")
        self.assertEqual(self.verdicts(r), ["displaced", "displaced"])
        self.assertEqual(r["status"], "remap")
        # Rewritten in the alert's own wording: the bare continuation stays bare.
        self.assertEqual(r["suggested_evidence"],
                         "src/mod.py:28 (target_function); :38 (OTHER_CONSTANT)")
        self.assertTrue(all(c["term_found"] for c in r["citations"]))

    def test_an_off_by_one_the_term_gate_cannot_see_is_caught(self):
        """The reason this sweep maps lines instead of reusing the term check.

        One inserted line puts the symbol inside check_evidence's TERM_CONTEXT
        window, so the stale citation verifies green there; the line map does not
        have a window.
        """
        self.repo.write("src/mod.py", ["new"] + BODY)
        self.repo.commit()
        verdict, _ = ce.check_evidence_item("src/mod.py:20", term="target_function",
                                            root=self.repo.root)
        self.assertEqual(verdict, "verified", "precondition: the term gate passes it")
        r = self.sweep("src/mod.py:20 (target_function)")
        self.assertEqual(self.verdicts(r), ["displaced"])
        self.assertEqual(r["citations"][0]["new_evidence"], "src/mod.py:21")

    def test_a_range_maps_both_ends(self):
        self.repo.write("src/mod.py", ["a", "b"] + BODY)
        self.repo.commit()
        r = self.sweep("src/mod.py:20-21 (target_function)")
        self.assertEqual(r["suggested_evidence"], "src/mod.py:22-23 (target_function)")

    def test_a_leading_bare_number_does_not_misalign_the_rewrite(self):
        # ":5" before any path names nothing and is skipped by the parser; the
        # rewrite must skip the same span, or it renumbers the wrong citation.
        self.repo.write("src/mod.py", ["new"] * 2 + BODY)
        self.repo.commit()
        r = self.sweep("see :5 first, then src/mod.py:20 (target_function)")
        self.assertEqual(r["suggested_evidence"],
                         "see :5 first, then src/mod.py:22 (target_function)")

    def test_a_line_inserted_inside_a_cited_range_is_an_edit(self):
        body = BODY[:20] + ["inserted"] + BODY[20:]
        self.repo.write("src/mod.py", body)
        self.repo.commit()
        r = self.sweep("src/mod.py:20-21 (target_function)")
        self.assertEqual(self.verdicts(r), ["edited"])

    def test_an_edited_line_needs_a_person(self):
        body = list(BODY)
        body[19] = "def target_function(arg, extra):"
        self.repo.write("src/mod.py", body)
        self.repo.commit()
        r = self.sweep("src/mod.py:20 (target_function)")
        self.assertEqual(self.verdicts(r), ["edited"])
        self.assertEqual(r["status"], "needs_look")
        self.assertIsNone(r["restamp"])

    def test_uncommitted_edits_count(self):
        # The audit reads the working tree, so the sweep must too.
        self.repo.write("src/mod.py", ["new"] * 3 + BODY)
        r = self.sweep("src/mod.py:20 (target_function)")
        self.assertEqual(r["citations"][0]["new_evidence"], "src/mod.py:23")


class TestUnverifiable(SweepCase):
    # The detail is asserted, not just the verdict: "no stamp" and "the stamp lacks
    # this path" both end unverifiable, but they send a person to different fixes.
    def test_no_stamp(self):
        r = self.sweep("src/mod.py:20", commit=None)
        self.assertEqual(self.verdicts(r), ["unverifiable"])
        self.assertEqual(r["status"], "needs_look")
        self.assertIn("commit stamp is missing", r["citations"][0]["detail"])

    def test_a_stamp_this_clone_does_not_have(self):
        # A squash-merged branch commit that never reached the default branch.
        r = self.sweep("src/mod.py:20", commit="deadbeef")
        self.assertEqual(self.verdicts(r), ["unverifiable"])
        self.assertIn("commit stamp is missing", r["citations"][0]["detail"])

    def test_a_path_the_stamp_does_not_contain(self):
        self.repo.write("src/new.py", ["a"])
        self.repo.commit()
        self.assertEqual(self.verdicts(self.sweep("src/new.py:1")), ["unverifiable"])

    def test_a_deleted_file(self):
        os.remove(os.path.join(self.repo.root, "src/mod.py"))
        self.assertEqual(self.verdicts(self.sweep("src/mod.py:20")), ["unverifiable"])

    def test_a_line_past_the_end_at_the_stamp(self):
        self.assertEqual(self.verdicts(self.sweep("src/mod.py:400")), ["unverifiable"])

    def test_evidence_without_a_citation(self):
        r = self.sweep("no pointer recorded")
        self.assertEqual(r["status"], "needs_look")


class TestRestamp(SweepCase):
    def test_stamps_the_base_commit_not_the_branch_commit(self):
        """A branch commit can be squashed away; main's commit for the same tree is permanent."""
        self.repo.write("src/mod.py", ["new"] + BODY)
        main_commit = self.repo.commit("on main")
        self.repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.repo.git("checkout", "-q", "-b", "feature")
        self.repo.write("unrelated.txt", ["z"])
        self.repo.commit("branch-only")
        r = self.sweep("src/mod.py:20 (target_function)", base="origin/main")
        self.assertEqual(r["restamp"], {"branch": "main", "commit": main_commit})

    def test_refused_when_a_cited_file_differs_from_base(self):
        self.repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.repo.write("src/mod.py", ["new"] + BODY)  # unmerged, uncommitted
        r = self.sweep("src/mod.py:20 (target_function)", base="origin/main")
        self.assertEqual(r["status"], "remap")
        self.assertIsNone(r["restamp"])
        self.assertIn("src/mod.py", r["restamp_blocked"])

    def test_without_a_base_stamps_head_only_when_clean(self):
        self.repo.write("src/other.py", ["x = 9"])
        head = self.repo.commit()
        self.assertEqual(self.sweep("src/mod.py:20")["restamp"],
                         {"branch": None, "commit": head})
        self.repo.write("src/mod.py", BODY + ["dirty"])
        self.assertIsNone(self.sweep("src/mod.py:20")["restamp"])


class TestCli(SweepCase):
    def run_main(self, argv, stdin):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), redirect_stdout(out):
            code = sw.main(argv)
        return code, json.loads(out.getvalue())

    def test_exit_0_when_every_alert_is_clean(self):
        code, out = self.run_main(
            ["--root", self.repo.root],
            json.dumps({"alerts": [{"req_id": "A", "evidence": "src/mod.py:20",
                                    "commit": self.stamp}]}))
        self.assertEqual(code, 0)
        self.assertEqual(out["summary"]["clean"], 1)

    def test_exit_1_when_anything_needs_action(self):
        self.repo.write("src/mod.py", ["new"] + BODY)
        code, out = self.run_main(
            ["--root", self.repo.root],
            json.dumps([{"req_id": "A", "evidence": "src/mod.py:20", "commit": self.stamp}]))
        self.assertEqual(code, 1)
        self.assertEqual(out["summary"]["remap"], 1)

    def test_exit_2_on_malformed_input_bad_base_or_no_git(self):
        self.assertEqual(self.run_main(["--root", self.repo.root], "not json")[0], 2)
        self.assertEqual(self.run_main(["--root", self.repo.root, "--base", "origin/nope"],
                                       '{"alerts": []}')[0], 2)
        with tempfile.TemporaryDirectory() as bare:
            self.assertEqual(self.run_main(["--root", bare], '{"alerts": []}')[0], 2)

    def test_from_db_reads_only_this_projects_open_alerts(self):
        seen = {}

        def fake_aql(host, db, auth, query, bind_vars=None, insecure=False):
            seen.update(query=query, bind_vars=bind_vars, db=db)
            return [{"req_id": "A", "evidence": "src/mod.py:20", "commit": self.stamp,
                     "detected_at": "2026-08-03T10:00:00Z"}]

        fake = types.SimpleNamespace(
            parse_claude_md=lambda: {"project_id": "proj-x"},
            resolve=lambda key, default="": default, aql=fake_aql)
        with mock.patch.dict(sys.modules, {"session_recall": fake}):
            code, out = self.run_main(["--root", self.repo.root, "--from-db"], "")
        self.assertEqual(code, 0)
        self.assertEqual(out["project_id"], "proj-x")
        self.assertEqual(seen["bind_vars"], {"pid": "proj-x"})
        self.assertIn('a.status == "open"', seen["query"])
        self.assertIn("a.commit", seen["query"])
        # Without the stored date the caller cannot pass it back, and the write resets it.
        self.assertIn("a.detected_at", seen["query"])
        self.assertEqual(out["alerts"][0]["detected_at"], "2026-08-03T10:00:00Z")

    def test_the_hooks_it_imports_ship_beside_it(self):
        # --from-db resolves session_recall from ../../hooks in both installs.
        self.assertTrue(os.path.isfile(
            os.path.join(SKILL, "..", "..", "hooks", "session_recall.py")))


if __name__ == "__main__":
    unittest.main()
