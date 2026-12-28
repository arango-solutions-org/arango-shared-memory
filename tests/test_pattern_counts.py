"""project_registry.patterns_contributed is computed, never incremented by hand.

/pattern-save used to tell the agent to read the counter and write it back plus one.
That step was skipped often enough that on 2026-12-28 the counter was too low in 19 of
29 projects (arango-ontoextract said 22 and held 84). maintain.py now sets it from the
stored memories, and the skill must not write it at all.

DB-free: the pass runs against a stub that records what it was asked to execute.
"""

import contextlib
import importlib.util
import io
import os
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_maintain():
    spec = importlib.util.spec_from_file_location(
        "maintain", os.path.join(REPO, "scripts", "maintain.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StubDB:
    def __init__(self, rows=(), collections=("shared_patterns", "project_registry")):
        self.rows, self.collections, self.queries = list(rows), collections, []
        self.aql = self

    def has_collection(self, name):
        return name in self.collections

    def execute(self, query, **_kwargs):
        self.queries.append(query)
        return iter(self.rows)


class TestPatternCounts(unittest.TestCase):
    def setUp(self):
        self.mod = _load_maintain()

    def _run(self, db, dry_run=False):
        self.mod.DRY_RUN = dry_run
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.mod.pattern_counts(db)
        return out.getvalue()

    def test_a_wrong_counter_is_corrected_and_reported(self):
        db = StubDB([{"project": "demo", "was": 22, "now": 84}])
        out = self._run(db)
        self.assertEqual(len(db.queries), 1)
        self.assertIn("UPDATE", db.queries[0])
        self.assertIn("demo: 22 -> 84", out)
        self.assertIn("corrected 1 project(s)", out)

    def test_a_dry_run_reports_without_writing(self):
        db = StubDB([{"project": "demo", "was": 22, "now": 84}])
        out = self._run(db, dry_run=True)
        self.assertNotIn("UPDATE", " ".join(db.queries))
        self.assertIn("demo: 22 -> 84", out)
        self.assertIn("would correct 1 project(s)", out)

    def test_a_missing_collection_is_skipped(self):
        db = StubDB(collections=("shared_patterns",))
        self.assertIn("skipped", self._run(db))
        self.assertEqual(db.queries, [])

    def test_maintenance_runs_the_pass_after_registry_nodes_are_created(self):
        with open(os.path.join(REPO, "scripts", "maintain.py"), encoding="utf-8") as fh:
            main = fh.read().split("def main()", 1)[1]
        self.assertIn("pattern_counts(db)", main)
        self.assertLess(main.index("patch_obs_provenance(db)"),
                        main.index("pattern_counts(db)"))


class TestTheSkillDoesNotWriteTheCounter(unittest.TestCase):
    def test_pattern_save_leaves_the_counter_to_maintenance(self):
        path = os.path.join(REPO, "templates", ".claude", "skills", "pattern-save", "SKILL.md")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn('"patterns_contributed"', text)
        self.assertNotIn("current count + 1", text)


if __name__ == "__main__":
    unittest.main()
