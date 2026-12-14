"""Tests for `:MunchkinAssess`, hash staleness, directory rollups, and hooks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TESTS_DIR)
PYTHON_DIR = os.path.join(REPO_ROOT, "python")
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

from munchkin import hooks, mcp_server, store  # noqa: E402
from munchkin.yaml_io import atomic_write_text, dumps_intent_yaml  # noqa: E402


class TestAssess(unittest.TestCase):
    def _setup_repo(self, td: str) -> Path:
        repo = Path(td)
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        (repo / "src").mkdir()
        (repo / "src" / "main.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        (repo / "src" / "util.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (repo / "src" / "nested").mkdir()
        (repo / "src" / "nested" / "deep.py").write_text("DEEP = True\n", encoding="utf-8")
        store.init_env(repo, Path(REPO_ROOT))
        store.register_session(repo, "agy", "c-assess", terminal="tmux", window_id="%5", run_state="idle")
        return repo

    def test_assess_single_dir_rollup_and_hash_staleness(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._setup_repo(td)
            ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
            prompts: list[str] = []
            ok_dp = lambda r, ag, cv, prompt, pf, recs: (prompts.append(prompt) or {"ok": True, "mode": "tmux"})
            fail_dp = lambda *a: {"ok": False, "error": "terminal dead"}

            # Path outside repo fails cleanly
            with self.assertRaises(store.MunchkinError):
                store.start_assessment(repo, target="../outside.py", agent="agy", convo_id="c-assess", preflight_fn=ok_pf, dispatch_fn=ok_dp)

            # Dispatch failure rolls back pending_assessments
            with self.assertRaises(store.MunchkinError):
                store.start_assessment(repo, target="src", agent="agy", convo_id="c-assess", preflight_fn=ok_pf, dispatch_fn=fail_dp)
            self.assertEqual(store.read_state(repo).get("pending_assessments"), {})

            # Start directory assessment on src
            res = store.start_assessment(repo, target="src", agent="agy", convo_id="c-assess", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertTrue(res["ok"])
            self.assertEqual(res["target"], "src")
            self.assertEqual(res["file_count"], 3)
            self.assertIn("src/main.py", prompts[-1])

            # Stop hook blocks while pending assessment exists
            blk = hooks.handle_hook("Stop", {"workspacePaths": [str(repo)], "conversationId": "c-assess"})
            self.assertEqual(blk["decision"], "continue")
            self.assertIn("munchkin_record_assessment", blk["reason"])

            # Record batch scores (partial: 2 of 3 files in src + clamps out-of-range scores)
            rec_res = mcp_server.handle_rpc_message(
                repo,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "munchkin_record_assessment",
                        "arguments": {
                            "target": "src",
                            "entries": [
                                {
                                    "path": "src/main.py",
                                    "intent_score": 120,
                                    "bug_confidence": 80,
                                    "summary": "Entrypoint clear.",
                                    "intent_gaps": ["Missing CLI flag rationale"],
                                    "bug_risks": ["Unchecked return value"],
                                },
                                {
                                    "path": "src/util.py",
                                    "intent_score": 60,
                                    "bug_confidence": 40,
                                    "summary": "No overflow guard.",
                                    "intent_gaps": ["Why helper bypasses validator?"],
                                    "bug_risks": ["Assumes numeric inputs"],
                                },
                            ],
                        },
                    },
                },
            )
            body = json.loads(rec_res["result"]["content"][0]["text"])
            self.assertTrue(body["ok"])
            self.assertEqual(body["count"], 2)

            # Stop hook allows once recorded
            self.assertEqual(hooks.handle_hook("Stop", {"workspacePaths": [str(repo)], "conversationId": "c-assess"})["decision"], "allow")

            # Verify Oil-style view & directory rollups at root and inside src
            root_view = store.get_assess_view(repo, ".")
            self.assertIsNone(root_view["parent_dir"])
            src_row = next(c for c in root_view["children"] if c["path"] == "src")
            self.assertEqual(src_row["kind"], "dir")
            self.assertEqual(src_row["total_files"], 3)
            self.assertEqual(src_row["assessed_files"], 2)
            self.assertEqual(src_row["intent_score"], 80)  # avg(100 clamped, 60)
            self.assertEqual(src_row["bug_confidence"], 60)  # avg(80, 40)
            self.assertEqual(src_row["health_score"], 70)
            self.assertFalse(src_row["stale"])

            src_view = store.get_assess_view(repo, "src")
            self.assertEqual(src_view["parent_dir"], ".")
            self.assertEqual([c["name"] for c in src_view["children"]], ["nested", "main.py", "util.py"])

            # Verify recursive tree preserves multi-level hierarchy and parent_path
            root_tree = root_view["tree"]
            src_node = next(n for n in root_tree if n["path"] == "src")
            self.assertEqual(src_node["depth"], 0)
            self.assertEqual(src_node["parent_path"], ".")
            nested_node = next(n for n in src_node["children"] if n["path"] == "src/nested")
            self.assertEqual(nested_node["depth"], 1)
            self.assertEqual(nested_node["parent_path"], "src")
            deep_node = nested_node["children"][0]
            self.assertEqual(deep_node["path"], "src/nested/deep.py")
            self.assertEqual(deep_node["depth"], 2)
            self.assertEqual(deep_node["parent_path"], "src/nested")

            # Edit src/util.py -> stale_reasons includes 'file modified' and src rolls up stale_files=1
            (repo / "src" / "util.py").write_text("def add(a, b):\n    return int(a) + int(b)\n", encoding="utf-8")
            src_after_edit = store.get_assess_view(repo, "src")
            util_row = next(c for c in src_after_edit["children"] if c["path"] == "src/util.py")
            self.assertTrue(util_row["stale"])
            self.assertIn("file modified", util_row["stale_reasons"])
            self.assertTrue(src_after_edit["dir_eval"]["stale"])
            self.assertEqual(src_after_edit["dir_eval"]["stale_files"], 1)

            # Re-record util.py via single-entry MCP form -> clears file staleness
            mcp_server.handle_rpc_message(
                repo,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "munchkin_record_assessment",
                        "arguments": {
                            "path": "src/util.py",
                            "intent_score": 70,
                            "bug_confidence": 70,
                            "summary": "Casts explicit.",
                        },
                    },
                },
            )
            util_fresh = store.get_assess_view(repo, "src/util.py")["target_eval"]
            self.assertFalse(util_fresh["stale"])

            # Modify .munchkin/intent.yaml -> marks all assessed entries stale ('intent updated')
            atomic_write_text(
                store.intent_path(repo),
                dumps_intent_yaml({
                    "next_intent_id": 2,
                    "entries": [{"id": 1, "topic": "cli", "statement": "Explicit flags required.", "source_convo": "agy:c", "updated_at": "2026-12-13 18:55"}],
                }),
            )
            stale_view = store.get_assess_view(repo, "src/main.py")["target_eval"]
            self.assertTrue(stale_view["stale"])
            self.assertIn("intent updated", stale_view["stale_reasons"])

            # Targeted interrogation from assess gap puts gap details in prompt
            int_res = store.start_interrogation(repo, agent="agy", convo_id="c-assess", focus_path="src/main.py", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertEqual(int_res["session"]["focus_path"], "src/main.py")
            self.assertIn("Missing CLI flag rationale", prompts[-1])
            self.assertIn("src/main.py", prompts[-1])

    def test_assess_batched_targets_dedup_and_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._setup_repo(td)
            ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
            prompts: list[str] = []
            ok_dp = lambda r, ag, cv, prompt, pf, recs: (prompts.append(prompt) or {"ok": True, "mode": "tmux"})
            fail_dp = lambda *a: {"ok": False, "error": "pane dead"}

            with self.assertRaises(store.MunchkinError):
                store.start_assessment(
                    repo,
                    targets=["src", "README.md"],
                    agent="agy",
                    convo_id="c-assess",
                    preflight_fn=ok_pf,
                    dispatch_fn=fail_dp,
                )
            self.assertEqual(store.read_state(repo).get("pending_assessments"), {})

            res = store.start_assessment(
                repo,
                targets=["src/main.py", "src", "README.md"],
                agent="agy",
                convo_id="c-assess",
                preflight_fn=ok_pf,
                dispatch_fn=ok_dp,
            )
            self.assertEqual(res["targets"], ["README.md", "src"])
            self.assertEqual(res["file_count"], 4)
            pending = store.read_state(repo).get("pending_assessments", {})
            self.assertEqual(set(pending.keys()), {"src", "README.md"})

            store.record_assessment(
                repo,
                target="src",
                entries=[
                    {"path": "src/main.py", "intent_score": 80, "bug_confidence": 85, "summary": "Ok"},
                    {"path": "src/util.py", "intent_score": 82, "bug_confidence": 88, "summary": "Ok"},
                    {"path": "src/nested/deep.py", "intent_score": 90, "bug_confidence": 90, "summary": "Ok"},
                    {"path": "README.md", "intent_score": 95, "bug_confidence": 95, "summary": "Ok"},
                ],
                agent="agy",
                convo_id="c-assess",
            )
            self.assertEqual(store.read_state(repo).get("pending_assessments"), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
