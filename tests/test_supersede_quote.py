"""A supersede edge carries a scrubbed quote, and the schema names that field.

The edge is built by curate.py, which applies reviewed duplicates; phase3_lifecycle.py
built it until it stopped superseding unattended."""

import importlib.util
import os
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSupersedeEdge(unittest.TestCase):
    def setUp(self):
        self.m = _load(os.path.join(REPO, "scripts", "curate.py"), "curate")

    def test_the_edge_quotes_the_newer_memory(self):
        token = "ghp_" + ("c" * 20)
        edge = self.m.supersede_edge(
            "new", "old", 0.93456,
            {"solution_summary": f"call the helper instead of {token}",
             "embedding": [0.1, 0.2]},
        )
        self.assertEqual(edge["_from"], "shared_patterns/new")
        self.assertEqual(edge["_to"], "shared_patterns/old")
        self.assertEqual(edge["supporting_key"], "new")
        self.assertEqual(edge["sim"], 0.9346)
        self.assertNotIn(token, edge["quote"])
        self.assertIn("call the helper", edge["quote"])
        self.assertNotIn("embedding", edge)


class TestSchemaNamesTheQuote(unittest.TestCase):
    def test_the_schema_declares_the_fields_verify_checks(self):
        with open(os.path.join(REPO, "scripts", "setup_schema.py"), encoding="utf-8") as fh:
            text = fh.read()
        with open(os.path.join(REPO, "scripts", "verify.py"), encoding="utf-8") as fh:
            verify = fh.read()
        for name in ("revision_notes", "quote", "supporting_key"):
            self.assertIn(f'"{name}"', text)
            self.assertIn(f'"{name}"', verify)


if __name__ == "__main__":
    unittest.main()