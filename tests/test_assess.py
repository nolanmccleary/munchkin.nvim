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
            self.assertEqual(src_row["intent_score"], 75)  # HM(100 clamped, 60)
            self.assertEqual(src_row["bug_confidence"], 53)  # HM(80, 40)
            self.assertEqual(src_row["health_score"], 62)  # HM(75, 53.33)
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

    def test_assess_chunking_freshness_lockfile_filter_and_calibration_warnings(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._setup_repo(td)
            # Lockfiles & minified assets excluded in dir sweeps, still allowed when targeted explicitly
            (repo / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
            (repo / "dist.min.js").write_text("var a=1;\n", encoding="utf-8")
            for i in range(42):
                (repo / "src" / f"m{i:02d}.py").write_text(f"VAL_{i} = {i}\n", encoding="utf-8")

            ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
            prompts: list[str] = []
            ok_dp = lambda r, ag, cv, prompt, pf, recs: (prompts.append(prompt) or {"ok": True, "mode": "tmux"})

            # 1. Lockfiles/minified excluded; >30 files uses chunking guidance & OMITS target=
            start = store.start_assessment(
                repo, targets=["src", "README.md"], agent="agy", convo_id="c-assess", preflight_fn=ok_pf, dispatch_fn=ok_dp
            )
            self.assertEqual(start["file_count"], 46)
            self.assertNotIn("package-lock.json", prompts[-1])
            self.assertNotIn("dist.min.js", prompts[-1])
            self.assertNotIn("target='", prompts[-1])
            self.assertIn("remaining_files", prompts[-1])
            self.assertIn("<= 69", prompts[-1])
            # Single-file explicit targeting still works for lockfiles
            self.assertEqual(store._list_repo_files(repo, "package-lock.json"), ["package-lock.json"])

            # 2. Incremental chunk recording without `target=` decrements pending cleanly and surfaces remaining files in Stop
            chunk1 = [
                {
                    "path": fp,
                    "intent_score": 80 + (idx % 5),
                    "bug_confidence": 85 + (idx % 4),
                    "summary": "Chunk 1",
                    "intent_gaps": ["Why?"],
                    "bug_risks": ["Edge"],
                }
                for idx, fp in enumerate(store._list_repo_files(repo, "src")[:15])
            ]
            rec1 = store.record_assessment(repo, entries=chunk1, agent="agy", convo_id="c-assess")
            self.assertEqual(rec1["remaining_count"], 31)
            self.assertEqual(len(rec1["remaining_files"]), 30)
            self.assertNotIn("warnings", rec1)

            stop_blk = hooks.handle_hook("Stop", {"workspacePaths": [str(repo)], "conversationId": "c-assess"})
            self.assertEqual(stop_blk["decision"], "continue")
            self.assertIn("remaining:", stop_blk["reason"])

            # Uniform scores + missing gaps/risks (<90) trigger non-fatal calibration warnings
            rest = [fp for fp in store._list_repo_files(repo, ".") if fp not in {e["path"] for e in chunk1}]
            chunk2 = [
                {"path": fp, "intent_score": 80, "bug_confidence": 85, "summary": "Uniform"}
                for fp in rest
            ]
            rec2 = store.record_assessment(repo, entries=chunk2, agent="agy", convo_id="c-assess")
            self.assertEqual(rec2["remaining_count"], 0)
            self.assertTrue(len(rec2.get("warnings") or []) >= 2)
            self.assertEqual(hooks.handle_hook("Stop", {"workspacePaths": [str(repo)], "conversationId": "c-assess"})["decision"], "allow")

            # 3. Freshness skip: modify 1 file -> only that file scheduled; 100%-fresh dir falls back to full dir
            (repo / "src" / "main.py").write_text("def main():\n    return 2\n", encoding="utf-8")
            partial = store.start_assessment(repo, target="src", agent="agy", convo_id="c-assess", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertEqual(partial["file_count"], 1)
            self.assertEqual(partial["skipped_fresh"], 44)
            store.record_assessment(repo, entries=[{"path": "src/main.py", "intent_score": 92, "bug_confidence": 92, "summary": "Updated"}], agent="agy", convo_id="c-assess")

            full_again = store.start_assessment(repo, target="src", agent="agy", convo_id="c-assess", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertEqual(full_again["file_count"], 45)
            self.assertEqual(full_again["skipped_fresh"], 0)

    def test_harmonic_mean_asymmetry_zero_veto_and_refactoring_invariance(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._setup_repo(td)
            # 1. Per-file harmonic mean penalizes single-axis failures: HM(95, 15) = 26
            store.record_assessment(
                repo,
                entries=[
                    {"path": "src/main.py", "intent_score": 95, "bug_confidence": 15, "summary": "Broken impl", "bug_risks": ["crash"]},
                    {"path": "src/util.py", "intent_score": 95, "bug_confidence": 95, "summary": "Solid"},
                    {"path": "src/nested/deep.py", "intent_score": 95, "bug_confidence": 95, "summary": "Solid"},
                    {"path": "README.md", "intent_score": 95, "bug_confidence": 95, "summary": "Solid"},
                ],
                agent="agy",
                convo_id="c-hm",
            )
            main_eval = store.get_assess_view(repo, "src/main.py")["target_eval"]
            self.assertEqual(main_eval["health_score"], 26)

            # 2. Refactoring invariance: moving files under extra subfolder levels preserves root & src scores
            #    (3 files at 95/95 + 1 file at 95/15 -> root intent=95, bug=41, health=57)
            root_before = store.get_assess_view(repo, ".")["dir_eval"]
            self.assertEqual(root_before["intent_score"], 95)
            self.assertEqual(root_before["bug_confidence"], 41)
            self.assertEqual(root_before["health_score"], 57)

            # Move src/main.py & src/util.py into src/deep1/deep2/ without changing any scores
            nested2 = repo / "src" / "deep1" / "deep2"
            nested2.mkdir(parents=True)
            (repo / "src" / "main.py").replace(nested2 / "main.py")
            (repo / "src" / "util.py").replace(nested2 / "util.py")
            store.record_assessment(
                repo,
                entries=[
                    {"path": "src/deep1/deep2/main.py", "intent_score": 95, "bug_confidence": 15, "summary": "Broken impl", "bug_risks": ["crash"]},
                    {"path": "src/deep1/deep2/util.py", "intent_score": 95, "bug_confidence": 95, "summary": "Solid"},
                    {"path": "src/nested/deep.py", "intent_score": 95, "bug_confidence": 95, "summary": "Solid"},
                    {"path": "README.md", "intent_score": 95, "bug_confidence": 95, "summary": "Solid"},
                ],
                agent="agy",
                convo_id="c-hm",
            )
            # Clear stale old paths from assess.json so root compares identical 4 files across nesting
            doc = store.read_assessments(repo)
            doc["entries"].pop("src/main.py", None)
            doc["entries"].pop("src/util.py", None)
            atomic_write_text(store.assess_path(repo), json.dumps(doc, indent=2, sort_keys=True) + "\n")

            root_after = store.get_assess_view(repo, ".")["dir_eval"]
            self.assertEqual(root_after["intent_score"], root_before["intent_score"])
            self.assertEqual(root_after["bug_confidence"], root_before["bug_confidence"])
            self.assertEqual(root_after["health_score"], root_before["health_score"])

            # 3. Zero veto propagates cleanly from leaf to ancestors
            store.record_assessment(
                repo,
                entries=[{"path": "src/deep1/deep2/main.py", "intent_score": 95, "bug_confidence": 0, "summary": "Zero", "bug_risks": ["panic"]}],
                agent="agy",
                convo_id="c-hm",
            )
            self.assertEqual(store.get_assess_view(repo, "src/deep1/deep2/main.py")["target_eval"]["health_score"], 0)
            self.assertEqual(store.get_assess_view(repo, "src")["dir_eval"]["health_score"], 0)
            self.assertEqual(store.get_assess_view(repo, ".")["dir_eval"]["health_score"], 0)

    def test_assess_persistent_ignore_flag_rollups_and_run_skip(self):
        import contextlib
        import io
        from munchkin import cli

        with tempfile.TemporaryDirectory() as td:
            repo = self._setup_repo(td)
            ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
            prompts: list[str] = []
            ok_dp = lambda r, ag, cv, prompt, pf, recs: (prompts.append(prompt) or {"ok": True, "mode": "tmux"})

            # Record assessments across all 4 files so scores exist before ignoring:
            # README.md = 100, src/main.py = 80, src/util.py = 80, src/nested/deep.py = 20
            store.record_assessment(
                repo,
                entries=[
                    {"path": "README.md", "intent_score": 100, "bug_confidence": 100, "summary": "ok"},
                    {"path": "src/main.py", "intent_score": 80, "bug_confidence": 80, "summary": "ok"},
                    {"path": "src/util.py", "intent_score": 80, "bug_confidence": 80, "summary": "ok"},
                    {"path": "src/nested/deep.py", "intent_score": 20, "bug_confidence": 20, "summary": "low"},
                ],
                target=".",
                agent="agy",
                convo_id="c-assess",
            )
            base_view = store.get_assess_view(repo, ".")
            self.assertEqual(base_view["dir_eval"]["total_files"], 4)
            self.assertEqual(base_view["dir_eval"]["assessed_files"], 4)
            self.assertEqual(base_view["dir_eval"]["ignored_files"], 0)
            base_health = base_view["dir_eval"]["health_score"]
            self.assertLess(base_health, 80)

            # Reject ignoring repo root or internal paths
            with self.assertRaises(store.MunchkinError):
                store.toggle_assess_ignore(repo, ".")
            with self.assertRaises(store.MunchkinError):
                store.toggle_assess_ignore(repo, ".munchkin/assess.json")

            # Ignore low-scoring src/nested folder -> excluded from src and root rollups/counts
            tog = store.toggle_assess_ignore(repo, "src/nested")
            self.assertTrue(tog["ok"])
            self.assertTrue(tog["ignored"])
            self.assertEqual(tog["ignored_paths"], ["src/nested"])

            # Inherited child cannot be independently toggled while parent is ignored
            with self.assertRaises(store.MunchkinError) as ctx:
                store.toggle_assess_ignore(repo, "src/nested/deep.py")
            self.assertIn("src/nested", str(ctx.exception))

            root_after = store.get_assess_view(repo, ".")
            self.assertEqual(root_after["dir_eval"]["total_files"], 3)
            self.assertEqual(root_after["dir_eval"]["assessed_files"], 3)
            self.assertEqual(root_after["dir_eval"]["ignored_files"], 1)
            self.assertGreater(root_after["dir_eval"]["health_score"], base_health)
            nested_view = store.get_assess_view(repo, "src/nested")
            self.assertTrue(nested_view["dir_eval"]["ignored"])
            self.assertTrue(nested_view["dir_eval"]["ignored_direct"])
            deep_view = store.get_assess_view(repo, "src/nested/deep.py")
            self.assertTrue(deep_view["target_eval"]["ignored"])
            self.assertTrue(deep_view["target_eval"]["ignored_inherited"])
            self.assertEqual(deep_view["target_eval"]["ignored_by"], "src/nested")

            # Ignoring a parent prunes redundant child ignore entries
            store.toggle_assess_ignore(repo, "src/main.py")
            self.assertEqual(sorted(store.read_assessments(repo)["ignored"]), ["src/main.py", "src/nested"])
            store.toggle_assess_ignore(repo, "src")
            self.assertEqual(store.read_assessments(repo)["ignored"], ["src"])

            # Root still has README.md; unignore src and ignore src/nested only for run_skip check
            store.toggle_assess_ignore(repo, "src")
            store.toggle_assess_ignore(repo, "src/nested")

            # start_assessment(".", force=True) skips src/nested/deep.py and preserves ignored across record_assessment
            run_res = store.start_assessment(
                repo,
                target=".",
                agent="agy",
                convo_id="c-assess",
                preflight_fn=ok_pf,
                dispatch_fn=ok_dp,
                force=True,
            )
            self.assertEqual(run_res["file_count"], 3)
            self.assertEqual(run_res["skipped_ignored"], 1)
            self.assertNotIn("src/nested/deep.py", prompts[-1])

            store.record_assessment(
                repo,
                entries=[{"path": "README.md", "intent_score": 95, "bug_confidence": 95, "summary": "re-checked"}],
                target=".",
                agent="agy",
                convo_id="c-assess",
            )
            self.assertEqual(store.read_assessments(repo)["ignored"], ["src/nested"])

            # If all files in scope are ignored, start_assessment fails cleanly
            with self.assertRaises(store.MunchkinError) as all_ign:
                store.start_assessment(
                    repo,
                    target="src/nested",
                    agent="agy",
                    convo_id="c-assess",
                    preflight_fn=ok_pf,
                    dispatch_fn=ok_dp,
                    force=True,
                )
            self.assertIn("ignored", str(all_ign.exception).lower())

            # Unignore src/nested -> cached score for deep.py restores immediately
            untog = store.toggle_assess_ignore(repo, "src/nested")
            self.assertFalse(untog["ignored"])
            restored = store.get_assess_view(repo, ".")
            self.assertEqual(restored["dir_eval"]["total_files"], 4)
            self.assertEqual(restored["dir_eval"]["ignored_files"], 0)
            self.assertEqual(store.get_assess_view(repo, "src/nested/deep.py")["target_eval"]["health_score"], 20)

            # cli.main(["assess", "ignore", ...]) round-trips cleanly
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["assess", "ignore", "--repo", str(repo), "--target", "README.md"])
            self.assertEqual(rc, 0)
            cli_out = json.loads(buf.getvalue())
            self.assertTrue(cli_out["ignored"])
            self.assertEqual(cli_out["path"], "README.md")
            self.assertEqual(store.read_assessments(repo)["ignored"], ["README.md"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
