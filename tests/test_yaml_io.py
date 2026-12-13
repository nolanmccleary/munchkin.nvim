import tempfile
import unittest
from pathlib import Path

from munchkin.yaml_io import atomic_write_text, dumps_issue_yaml, loads_issue_yaml, slugify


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


if __name__ == "__main__":
    unittest.main()
