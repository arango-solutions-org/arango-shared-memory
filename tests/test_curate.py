"""DB-free tests for scripts/curate.py: who gets proposed, and that nothing is
retired without a human tick, a recheck and an undo.

The retire/keep/restore round trip against a real ArangoDB was run by hand when
this landed (a throwaway arangodb:3.12.12 container): restore put every field
back as it was, a re-apply retired nothing twice, and a candidate applied after
the report was written was skipped. CI has no database, so the write path is
pinned here structurally, the same way tests/test_triage.py pins triage.py.
"""

import importlib.util
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from test_aql_parses import BARE_KEY, RESERVED

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(REPO, "scripts", "curate.py")
_spec = importlib.util.spec_from_file_location("curate", PATH)
curate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(curate)  # must not need python-arango to import

NOW = datetime(2026, 12, 27, tzinfo=timezone.utc)


def iso(days_ago):
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


def mem(key="k", days_ago=100, **kw):
    return {"_key": key, "created_at": iso(days_ago), "problem_description": "d", **kw}


class TestWhoIsProposed(unittest.TestCase):
    def sig(self, m, shown=0):
        return curate.classify(m, shown, NOW)

    def test_a_young_memory_is_not_judged_however_little_it_is_used(self):
        self.assertIsNone(self.sig(mem(days_ago=59), shown=50))
        self.assertIsNone(self.sig(mem(days_ago=59), shown=0))

    def test_seen_often_and_never_chosen_is_passed_over(self):
        self.assertEqual(self.sig(mem(days_ago=60), shown=5), "passed over")
        self.assertIsNone(self.sig(mem(days_ago=60), shown=4))

    def test_never_returned_by_any_search_is_unreachable_once_old_enough(self):
        self.assertEqual(self.sig(mem(days_ago=90), shown=0), "unreachable")
        self.assertIsNone(self.sig(mem(days_ago=89), shown=0))

    def test_any_apply_protects_a_memory_from_the_exposure_signals(self):
        for field in ("usage_count", "applied_worked"):  # a failed apply: see failing
            with self.subTest(field=field):
                self.assertIsNone(self.sig(mem(days_ago=300, **{field: 1}), shown=99))

    def test_failing_needs_failures_at_least_matching_successes_and_no_age(self):
        self.assertEqual(self.sig(mem(days_ago=1, applied_failed=1)), "failing")
        self.assertEqual(self.sig(mem(applied_failed=2, applied_worked=2, usage_count=2)),
                         "failing")
        self.assertIsNone(self.sig(mem(applied_failed=1, applied_worked=2, usage_count=2)))

    def test_a_retired_or_superseded_memory_is_never_proposed(self):
        self.assertIsNone(self.sig(mem(superseded=True), shown=0))
        self.assertIsNone(self.sig(mem(valid_to=iso(5)), shown=0))

    def test_no_birth_date_means_no_judgement(self):
        m = mem()
        del m["created_at"]
        self.assertIsNone(self.sig(m, shown=0))

    def test_an_offset_free_timestamp_is_read_as_utc(self):
        # Older writers stored created_at without "Z"; that crashed the first live run.
        m = mem(created_at=(NOW - timedelta(days=100)).strftime("%Y-%m-%dT%H:%M:%S"))
        self.assertEqual(self.sig(m, shown=0), "unreachable")

    def test_a_kept_memory_is_not_proposed_again_until_the_keep_expires(self):
        self.assertIsNone(self.sig(mem(curation_kept_at=iso(179)), shown=0))
        self.assertEqual(self.sig(mem(curation_kept_at=iso(180)), shown=0), "unreachable")

    def test_too_young_counts_what_the_report_did_not_judge(self):
        mems = [mem("a", 10), mem("b", 10, usage_count=1), mem("c", 100)]
        self.assertEqual(curate.too_young(mems, NOW), 1)

    def test_candidates_are_ordered_by_signal_then_exposure(self):
        mems = [mem("u", 100), mem("p1", 100), mem("p2", 100), mem("f", 5, applied_failed=1)]
        got = curate.candidates(mems, {"p1": 6, "p2": 9}, NOW)
        self.assertEqual([c["_key"] for c in got], ["f", "p2", "p1", "u"])


class TestTheReportIsTheApproval(unittest.TestCase):
    def report(self, cands):
        return curate.render_report(cands, [], 0, 10, NOW, "/r.md",
                                    {"min_age": 60, "keep_days": 180})

    def test_every_candidate_is_rendered_unticked(self):
        cands = curate.candidates([mem("a", 100), mem("b", 100)], {"a": 7}, NOW)
        text = self.report(cands)
        self.assertEqual(curate.parse_ticked(text), [])
        self.assertEqual(sorted(curate.parse_unticked(text)), ["a", "b"])

    def test_a_tick_moves_a_key_from_kept_to_retired(self):
        text = self.report(curate.candidates([mem("a", 100), mem("b", 100)], {}, NOW))
        text = text.replace("- [ ] `a`", "- [x] `a`")
        self.assertEqual(curate.parse_ticked(text), ["a"])
        self.assertEqual(curate.parse_unticked(text), ["b"])

    def test_only_a_backticked_key_on_a_checkbox_line_counts(self):
        text = "- [x] a\n[x] `b`\n- [x] `c` and `d`\n* [X] `e`\n- [x] `c`\n"
        self.assertEqual(curate.parse_ticked(text), ["c", "e"])

    def test_a_key_both_ticked_and_unticked_is_retired_not_kept(self):
        self.assertEqual(curate.parse_unticked("- [x] `a`\n- [ ] `a`\n"), [])

    def test_apply_retires_only_what_is_still_a_candidate(self):
        current = curate.candidates([mem("a", 100)], {}, NOW)
        retire, skipped = curate.plan_apply(["a", "gone"], current)
        self.assertEqual([c["_key"] for c in retire], ["a"])
        self.assertEqual(skipped, ["gone"])

    def test_the_report_says_unticked_lines_will_be_kept(self):
        self.assertIn("unticked are recorded as kept", self.report([]))

    def test_a_second_run_never_overwrites_a_report_being_ticked(self):
        with tempfile.TemporaryDirectory() as d:
            first = curate.report_path(d, NOW)
            write(first, "- [ ] `a`\n")
            self.assertEqual(curate.report_path(d, NOW), first, "untouched: regenerate")
            write(first, "- [x] `a`\n")
            second = curate.report_path(d, NOW)
            self.assertNotEqual(second, first)
            self.assertTrue(second.endswith("-2.md"))


class TestTheWritePath(unittest.TestCase):
    """Structural: CI cannot reach a database, so pin the shape of every write."""

    @classmethod
    def setUpClass(cls):
        with open(PATH) as f:
            cls.src = f.read()
        cls.main = cls.src[cls.src.index("def main()"):]

    def test_retiring_rechecks_liveness_at_write_time(self):
        self.assertIn("FILTER p != null AND p.superseded != true AND p.valid_to == null",
                      curate.RETIRE_AQL)

    def test_retiring_sets_the_flag_the_default_search_filters_on(self):
        # The server's default view filters `superseded != true`, not valid_to; a
        # retirement that only closed valid_to would still be returned by searches.
        self.assertIn("superseded: true", curate.RETIRE_AQL)
        self.assertIn("valid_to: @now", curate.RETIRE_AQL)

    def test_retiring_stashes_every_field_it_overwrites(self):
        prior = curate.RETIRE_AQL[curate.RETIRE_AQL.index("retired_prior"):
                                  curate.RETIRE_AQL.index("retired_batch")]
        for field in ("superseded", "superseded_by", "valid_to", "invalidated_by",
                      "invalidation_reason"):
            self.assertIn(f"{field}: p.{field}", prior)

    def test_restore_touches_only_its_own_batch(self):
        self.assertIn("p.retired_batch == @batch AND p.invalidated_by == @batch",
                      curate.RESTORE_AQL)
        self.assertIn("MERGE(p.retired_prior", curate.RESTORE_AQL)

    def test_keep_and_retire_never_touch_a_dead_memory(self):
        self.assertIn("p.superseded != true AND p.valid_to == null", curate.KEEP_AQL)

    @staticmethod
    def guard(section):
        """The `if not confirmed:` block, read by indentation: (start, body lines)."""
        m = re.search(r"^( *)if not confirmed:\n", section, re.M)
        if not m:
            return None, []
        body = []
        for line in section[m.end():].splitlines():
            if line.strip() and len(line) - len(line.lstrip()) <= len(m.group(1)):
                break
            body.append(line)
        return m.start(), [ln for ln in body if ln.strip()]

    def test_every_write_is_behind_yes(self):
        restore = self.main[self.main.index('_arg("--restore")'):self.main.index('_arg("--apply")')]
        apply = self.main[self.main.index('_arg("--apply")'):self.main.index("too_young(")]
        for section, queries in ((restore, ("RESTORE_AQL", "UNEDGE_AQL")),
                                 (apply, ("RETIRE_AQL", "KEEP_AQL", "EDGE_AQL"))):
            start, body = self.guard(section)
            self.assertIsNotNone(start, "a dry-run guard")
            self.assertEqual(body[-1].strip(), "return 0", "the guard returns before writing")
            self.assertNotIn("_AQL", "".join(body), "the guard itself runs no write query")
            for q in queries:
                with self.subTest(q=q):
                    self.assertGreater(section.index(f"execute({q}"), start)

    def test_the_undo_is_printed_before_the_retire_runs(self):
        self.assertLess(self.main.index("--restore {batch} --yes"),
                        self.main.index("execute(RETIRE_AQL"))

    def test_the_batch_key_does_not_depend_on_clock_resolution(self):
        self.assertIn("secrets.token_hex", self.main[:self.main.index("execute(RETIRE_AQL")])

    def test_no_reserved_word_is_used_as_a_bare_object_key(self):
        for name in ("LOAD_AQL", "RETIRE_AQL", "RESTORE_AQL", "KEEP_AQL", "EDGE_AQL",
                     "UNEDGE_AQL", "EMBEDDINGS_AQL", "NEIGHBOURS_AQL"):
            for key in BARE_KEY.findall(getattr(curate, name)):
                with self.subTest(query=name, key=key):
                    self.assertNotIn(key.upper(), RESERVED)

    def test_the_load_query_returns_every_field_classify_reads(self):
        read = set(re.findall(r'mem\.get\("(\w+)"\)', self.src))
        kept = set(re.findall(r'"(\w+)"', curate.LOAD_AQL[curate.LOAD_AQL.index("KEEP("):]))
        self.assertLessEqual(read, kept, f"LOAD_AQL drops {read - kept}")


class TestDuplicates(unittest.TestCase):
    """Near-duplicates are proposed, never demoted unattended (phase3 did until 2026-12-28)."""

    def setUp(self):
        self.old = mem("old", days_ago=200, usage_count=4, problem_description="older copy")
        self.new = mem("new", days_ago=10, problem_description="newer copy")

    def test_the_older_copy_is_proposed_naming_the_newer(self):
        dups = curate.duplicates([("old", "new", 0.95)], [self.old, self.new])
        self.assertEqual(dups, {"old": {"by": "new", "sim": 0.95}})
        cands = curate.candidates([self.old, self.new], {}, NOW, dups)
        self.assertEqual([(c["_key"], c["signal"], c["duplicate_of"]) for c in cands],
                         [("old", "duplicate", "new")])
        self.assertEqual(cands[0]["duplicate_desc"], "newer copy")

    def test_input_order_does_not_change_which_half_is_proposed(self):
        a = curate.duplicates([("old", "new", 0.95)], [self.old, self.new])
        b = curate.duplicates([("new", "old", 0.95)], [self.new, self.old])
        self.assertEqual(a, b)

    def test_a_created_at_tie_splits_by_key_whichever_way_round(self):
        x, y = mem("a", days_ago=50), mem("b", days_ago=50)
        self.assertEqual(curate.duplicates([("a", "b", 0.99)], [x, y]),
                         curate.duplicates([("b", "a", 0.99)], [y, x]))
        self.assertEqual(list(curate.duplicates([("a", "b", 0.99)], [x, y])), ["a"])

    def test_below_the_threshold_self_matches_and_dead_partners_are_ignored(self):
        dead = mem("dead", days_ago=5, superseded=True)
        mems = [self.old, self.new, dead]
        self.assertEqual(curate.duplicates([("old", "new", 0.89)], mems), {})
        self.assertEqual(curate.duplicates([("old", "old", 1.0)], mems), {})
        self.assertEqual(curate.duplicates([("old", "dead", 0.99)], mems), {})
        self.assertEqual(curate.duplicates([("old", "missing", 0.99)], mems), {})
        self.assertEqual(curate.duplicates([("old", "new", 0.85)], mems, sim=0.80),
                         {"old": {"by": "new", "sim": 0.85}})

    def test_several_newer_copies_name_the_closest(self):
        newer2 = mem("new2", days_ago=5)
        dups = curate.duplicates([("old", "new", 0.91), ("old", "new2", 0.97),
                                  ("new", "new2", 0.80)], [self.old, self.new, newer2])
        self.assertEqual(dups, {"old": {"by": "new2", "sim": 0.97}})

    def test_failing_outranks_duplicate_and_a_keep_protects_it(self):
        self.assertEqual(curate.classify(mem(applied_failed=2), 0, NOW, duplicate_of="n"),
                         "failing")
        self.assertEqual(curate.classify(mem(usage_count=9), 0, NOW, duplicate_of="n"),
                         "duplicate")
        self.assertIsNone(curate.classify(mem(curation_kept_at=iso(1)), 0, NOW,
                                          duplicate_of="n"))
        self.assertIsNone(curate.classify(mem(superseded=True), 0, NOW, duplicate_of="n"))

    def test_the_report_ticks_only_the_older_key_and_shows_both_texts(self):
        dups = curate.duplicates([("old", "new", 0.95)], [self.old, self.new])
        cands = curate.candidates([self.old, self.new], {}, NOW, dups)
        text = curate.render_report(cands, [], 0, 2, NOW, "/r.md",
                                    {"min_age": 60, "keep_days": 180})
        self.assertIn("### Duplicate (1)", text)
        self.assertIn("duplicate of `new` (similarity 0.950)", text)
        self.assertIn("  - newer: newer copy", text)
        self.assertEqual(curate.parse_unticked(text), ["old"])
        self.assertEqual(curate.parse_ticked(text.replace("- [ ] `old`", "- [x] `old`")),
                         ["old"])

    def test_a_skipped_duplicate_check_is_said_not_hidden(self):
        text = curate.render_report([], [], 0, 0, NOW, "/r.md",
                                    {"min_age": 60, "keep_days": 180}, "skipped (no index)")
        self.assertIn("Duplicate check skipped (no index), so no duplicates are proposed.", text)


class TestTheDuplicateWritePath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(PATH) as f:
            cls.src = f.read()
        cls.main = cls.src[cls.src.index("def main()"):]
        with open(os.path.join(REPO, "scripts", "phase3_lifecycle.py")) as f:
            cls.phase3 = f.read()

    def test_retiring_names_the_replacement_and_sinks_importance_with_a_stash(self):
        r = curate.RETIRE_AQL
        self.assertIn("superseded_by: c.by", r)
        self.assertIn("importance: 1", r)
        prior = r[r.index("retired_prior:"):r.index("retired_batch:")]
        for field in ("importance: p.importance", "importance_original: p.importance_original"):
            self.assertIn(field, prior)

    def test_an_edge_is_added_only_where_none_exists_and_carries_its_batch(self):
        self.assertIn("FILTER DOCUMENT(CONCAT(\"pattern_supersedes/\", e._key)) == null",
                      curate.EDGE_AQL)
        self.assertIn("curation_batch: @batch", curate.EDGE_AQL)
        self.assertIn("FILTER e.curation_batch == @batch", curate.UNEDGE_AQL)

    def test_edges_are_built_only_for_duplicates_the_retire_actually_wrote(self):
        self.assertIn('c["signal"] == "duplicate" and c["_key"] in done', self.main)
        self.assertIn('"by": c.get("duplicate_of")', self.main)
        self.assertLess(self.main.index("execute(RETIRE_AQL"), self.main.index("execute(EDGE_AQL"))

    def test_a_missing_vector_index_skips_the_check_rather_than_failing_the_run(self):
        body = self.src[self.src.index("def near_pairs"):self.src.index("def load(")]
        self.assertIn("except AQLQueryExecuteError", body)

    def test_phase3_no_longer_demotes_or_supersedes_anything(self):
        code = self.phase3[self.phase3.index("def main()"):]
        # The stale report still READS importance; nothing may write a memory.
        for write in ('collection("shared_patterns")', "superseded_by", '"importance": 1',
                      "UPDATE ", "INSERT ", ".insert(", ".update(", "APPROX_NEAR",
                      "supersede_edge"):
            with self.subTest(write=write):
                self.assertNotIn(write, code)


class TestCaptureQueues(unittest.TestCase):
    def test_counts_files_and_candidates_per_checkout(self):
        with tempfile.TemporaryDirectory() as root:
            q = os.path.join(root, "proj", ".pattern-capture-queue")
            os.makedirs(q)
            for i, n in enumerate((2, 3)):
                with open(os.path.join(q, f"{i}.json"), "w") as f:
                    json.dump({"candidates": [{}] * n}, f)
            with open(os.path.join(q, "bad.json"), "w") as f:
                f.write("{not json")
            os.makedirs(os.path.join(root, "empty", ".pattern-capture-queue"))
            rows = curate.scan_capture_queues(root, datetime.now(timezone.utc))
        self.assertEqual([(r["project"], r["files"], r["candidates"]) for r in rows],
                         [("proj", 3, 5)])


if __name__ == "__main__":
    unittest.main()
