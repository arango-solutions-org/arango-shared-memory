"""The secret scrubber used by the capture miner and, as an identical copy, by save-pattern."""

import os
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(REPO, "templates", ".claude", "hooks", "secret_scrub.py")
SIBLING = os.path.join(
    os.path.dirname(REPO),
    "arango-solutions-mcp-server",
    "src",
    "arangodb_mcp",
    "mcp_tools",
    "secret_scrub.py",
)


def _load():
    import importlib.util

    spec = importlib.util.spec_from_file_location("secret_scrub", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSecretScrub(unittest.TestCase):
    def setUp(self):
        self.s = _load()

    def test_an_ordinary_correction_is_unchanged(self):
        text = "no, that's wrong — use the existing helper, ask ada@example.com"
        self.assertEqual(self.s.scrub(text), text)
        self.assertEqual(self.s.findings(text), [])

    def test_a_placeholder_assignment_is_left_alone(self):
        text = "set password=changeme and api_key=<token>"
        self.assertEqual(self.s.scrub(text), text)
        self.assertEqual(self.s.findings(text), [])

    def test_an_assigned_secret_and_a_url_password_are_redacted(self):
        text = "postgres://app:s3cret-pass@db.internal/app password=hunter22"
        out = self.s.scrub(text)
        self.assertNotIn("s3cret-pass", out)
        self.assertNotIn("hunter22", out)
        self.assertIn("db.internal", out)
        self.assertIn("password=", out)
        self.assertIn("[REDACTED:url_password]", out)
        self.assertIn("[REDACTED:assigned_secret]", out)

    def test_a_document_reports_the_field_and_skips_the_embedding(self):
        token = "sk-" + ("d" * 24)
        hits = list(self.s.iter_findings({
            "_key": "proj_testing_20260101",
            "embedding": [0.1, 0.2, token],
            "problem_description": "the helper is fine",
            "solution_summary": token,
            "tags": ["auth", token],
        }))
        self.assertEqual(hits, [
            ("solution_summary", "api_key"),
            ("tags", "api_key"),
        ])

    def test_a_quote_keeps_the_lesson_and_drops_the_token(self):
        token = "sk-" + ("e" * 24)
        fields = self.s.memory_quote(
            {"solution_summary": f"use the helper, not {token}", "problem_description": "p"},
            "newer-key",
        )
        self.assertEqual(fields["supporting_key"], "newer-key")
        self.assertNotIn(token, fields["quote"])
        self.assertIn("use the helper", fields["quote"])
        self.assertIn("[REDACTED:api_key]", fields["quote"])

    def test_first_in_fields_names_the_field_and_the_rule(self):
        hit = self.s.first_in_fields({
            "problem_description": "the helper is fine",
            "solution_summary": "call it with sk-" + ("d" * 24),
        })
        self.assertEqual(hit, ("solution_summary", "api_key"))

    def test_the_server_copy_matches_this_one(self):
        if not os.path.isfile(SIBLING):
            self.skipTest("arango-solutions-mcp-server checkout is not beside this repo")
        with open(HOOK, encoding="utf-8") as fh:
            here = fh.read()
        with open(SIBLING, encoding="utf-8") as fh:
            there = fh.read()
        self.assertEqual(here, there, "save-pattern's scrubber drifted from the hook copy")


if __name__ == "__main__":
    unittest.main()