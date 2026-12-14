import stat
import tempfile
import unittest
from pathlib import Path

from munchkin.yaml_io import (
    atomic_write_text,
    dumps_intent_yaml,
    dumps_issue_yaml,
    loads_intent_yaml,
    loads_issue_yaml,
    slugify,
)


class TestYamlIO(unittest.TestCase):
    def test_roundtrip_staged_issue(self):
        orig = {
            "id": 7,
            "title": "Fix data leaks: session #2",
            "fixed": False,
            "ownership_history": [
                {"agent": "claude", "convo_id": "c-111"},
                {"agent": "agy", "convo_id": "a-222"},
            ],
            "issue_summary": "Line one\n\nParagraph two with # hash and: colon",
            "proposed_fix": "Patch handler\nAdd test",
            "files_touched": ["src/app.py", "tests/test_app.py"],
            "staging": "",
            "staging_comments": "Looks good overall.\nPlease rename helper.",
        }
        dumped = dumps_issue_yaml(orig)
        parsed = loads_issue_yaml(dumped)
        self.assertEqual(parsed, orig)

    def test_roundtrip_with_assignee(self):
        orig = {
            "id": 0,
            "title": "true",
            "fixed": True,
            "assignee": {"agent": "claude", "convo_id": "conv-9"},
            "ownership_history": [],
            "issue_summary": "Summary here",
            "proposed_fix": "Fix here",
        }
        dumped = dumps_issue_yaml(orig)
        parsed = loads_issue_yaml(dumped)
        self.assertEqual(parsed, orig)

    def test_slugify_and_atomic_write(self):
        self.assertEqual(slugify("Fix Data Leaks: Part #1!!"), "fix-data-leaks-part-1")
        self.assertEqual(slugify("   "), "issue")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sub" / "test.yaml"
            atomic_write_text(p, "hello: world\n")
            self.assertEqual(p.read_text(encoding="utf-8"), "hello: world\n")

            # Existing custom permissions are preserved across atomic overwrites
            p.chmod(0o640)
            atomic_write_text(p, "hello: updated\n")
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o640)

    def test_line_separator_control_roundtrip_and_bool_intent_id_rejected(self):
        # Single-line scalar with \r, \x0b, \x0c, \u2028, \u2029 roundtrips strictly on \n lines
        orig = {
            "id": 12,
            "title": "Ctrl\x0b\x0c\u2028\u2029Title",
            "fixed": False,
            "ownership_history": [{"agent": "agy", "convo_id": "c1"}],
            "issue_summary": "LineA\u2028Next\x0bForm\x0cEnd",
            "proposed_fix": "Fix1\r\nFix2\u2029Fix3",
            "files_touched": ["a.py"],
            "staging": "",
            "staging_comments": "",
        }
        parsed = loads_issue_yaml(dumps_issue_yaml(orig))
        self.assertEqual(parsed["title"], orig["title"])
        self.assertEqual(parsed["issue_summary"], orig["issue_summary"])
        # \r\n normalized to \n without creating stray lines
        self.assertEqual(parsed["proposed_fix"], "Fix1\nFix2\u2029Fix3")

        intent_orig = {
            "next_intent_id": 2,
            "entries": [
                {
                    "id": 1,
                    "topic": "architecture",
                    "statement": "Keep\x0bline\u2028break and\u2029sep",
                    "source_convo": "c1",
                    "updated_at": "2026-01-01T00:00:00Z",
                }
            ],
        }
        intent_parsed = loads_intent_yaml(dumps_intent_yaml(intent_orig))
        self.assertEqual(intent_parsed["entries"][0]["statement"], "Keep\x0bline\u2028break and\u2029sep")

        bad_intent = "next_intent_id: 2\nentries:\n  - id: true\n    topic: bad\n    statement: x\n"
        res_bad = loads_intent_yaml(bad_intent)
        self.assertEqual(res_bad["entries"], [])


if __name__ == "__main__":
    unittest.main()
