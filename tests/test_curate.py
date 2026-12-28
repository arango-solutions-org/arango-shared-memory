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

    def test_every_write_is_behind_yes(self):
        restore = self.main[self.main.index('_arg("--restore")'):self.main.index('_arg("--apply")')]
        apply = self.main[self.main.index('_arg("--apply")'):self.main.index("too_young(")]
        for section, queries in ((restore, ("RESTORE_AQL",)), (apply, ("RETIRE_AQL", "KEEP_AQL"))):
            guard = re.search(r"if not confirmed:\n(.*\n){0,6}?\s+return 0", section)
            self.assertIsNotNone(guard, "a dry-run guard that returns before writing")
            for q in queries:
                with self.subTest(q=q):
                    self.assertGreater(section.index(f"execute({q}"), guard.start())

    def test_the_undo_is_printed_before_the_retire_runs(self):
        self.assertLess(self.main.index("--restore {batch} --yes"),
                        self.main.index("execute(RETIRE_AQL"))

    def test_the_batch_key_does_not_depend_on_clock_resolution(self):
        self.assertIn("secrets.token_hex", self.main[:self.main.index("execute(RETIRE_AQL")])

    def test_no_reserved_word_is_used_as_a_bare_object_key(self):
        for name in ("LOAD_AQL", "RETIRE_AQL", "RESTORE_AQL", "KEEP_AQL"):
            for key in BARE_KEY.findall(getattr(curate, name)):
                with self.subTest(query=name, key=key):
                    self.assertNotIn(key.upper(), RESERVED)

    def test_the_load_query_returns_every_field_classify_reads(self):
        read = set(re.findall(r'mem\.get\("(\w+)"\)', self.src))
        kept = set(re.findall(r'"(\w+)"', curate.LOAD_AQL[curate.LOAD_AQL.index("KEEP("):]))
        self.assertLessEqual(read, kept, f"LOAD_AQL drops {read - kept}")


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
