"""Tests for `:MunchkinInterrogate` lifecycle, formalized intent corpus, and hooks."""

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
from munchkin.yaml_io import atomic_write_text, dumps_intent_yaml, loads_intent_yaml  # noqa: E402


class TestInterrogateAndIntent(unittest.TestCase):
    def _init_repo(self, td: str) -> Path:
        repo = Path(td)
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        store.init_env(repo, Path(REPO_ROOT))
        return repo

    def test_intent_yaml_roundtrip_multiline_and_specials(self):
        doc = {
            "next_intent_id": 4,
            "entries": [
                {
                    "id": 2,
                    "topic": "ipc: worker",
                    "statement": "  indented line\nline with # hash and colons: ok\n\nlast line",
                    "source_convo": "agy:c1",
                    "updated_at": "2026-12-13 18:20",
                },
                {
                    "id": 1,
                    "topic": "hooks",
                    "statement": "Always lock project edits until staged.",
                    "source_convo": "claude:c2",
                    "updated_at": "2026-12-13 18:10",
                },
            ],
        }
        dumped = dumps_intent_yaml(doc)
        parsed = loads_intent_yaml(dumped)
        self.assertEqual(parsed["next_intent_id"], 4)
        self.assertEqual([e["id"] for e in parsed["entries"]], [1, 2])
        self.assertEqual(parsed["entries"][0]["statement"], "Always lock project edits until staged.")
        self.assertEqual(parsed["entries"][1]["statement"], "  indented line\nline with # hash and colons: ok\n\nlast line")
        self.assertEqual(parsed["entries"][1]["topic"], "ipc: worker")

    def test_repo_interrogation_evolves_and_enforces_confirmed_discard(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._init_repo(td)
            store.register_session(repo, "agy", "convo-repo-1", terminal="tmux", window_id="%1", run_state="idle")
            dispatched: list[str] = []
            ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
            ok_dp = lambda r, ag, cv, prompt, pf, recs: (dispatched.append(prompt) or {"ok": True, "mode": "tmux"})

            # Round 1: repo-wide interrogation adds 2 active intents
            st_res = store.start_interrogation(repo, agent="agy", convo_id="convo-repo", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            sid1 = st_res["session"]["session_id"]
            self.assertEqual(st_res["session"]["scope"], "repo")
            self.assertEqual(len(dispatched), 1)

            ask1 = store.interrogate_ask(repo, session_id=sid1, question="Should .munchkin/ stay local-only via .git/info/exclude?")
            self.assertEqual(ask1["q_index"], 1)
            ans1 = store.answer_interrogation(repo, session_id=sid1, answer="yes", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertEqual(ans1["session"]["status"], "awaiting_agent")

            store.interrogate_ask(repo, session_id=sid1, question="Use a SQLite database for issue storage?")
            store.answer_interrogation(repo, session_id=sid1, answer="note", note="No DB, keep plain YAML and .convo.txt files.", preflight_fn=ok_pf, dispatch_fn=ok_dp)

            fin1 = store.interrogate_finish(
                repo,
                session_id=sid1,
                summary="Locked plain-file local storage rules.",
                add_intents=[
                    {"topic": "git", "statement": "Keep .munchkin/ local-only via .git/info/exclude."},
                    {"topic": "storage", "statement": "Use plain YAML files instead of SQLite."},
                ],
            )
            self.assertEqual(fin1["status"], "done")
            self.assertEqual(len(fin1["added"]), 2)
            corpus = store.get_intent_corpus(repo)
            self.assertEqual([e["id"] for e in corpus["entries"]], [1, 2])
            log_txt = store.intent_log_path(repo).read_text(encoding="utf-8")
            self.assertIn("Locked plain-file local storage rules.", log_txt)
            self.assertIn("No DB, keep plain YAML", log_txt)

            # Round 2: evolve corpus, test unconfirmed discard rejection, then confirmed discard + update
            st_res2 = store.start_interrogation(repo, agent="agy", convo_id="convo-repo-1", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            sid2 = st_res2["session"]["session_id"]
            store.interrogate_ask(repo, session_id=sid2, question="Is intent #1 obsolete and safe to discard?", obsolete_intent_id=1)
            # Answer NO to #1, then attempt illegal discard -> must fail
            store.answer_interrogation(repo, session_id=sid2, answer="no", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            with self.assertRaises(store.MunchkinError) as err_ctx:
                store.interrogate_finish(repo, session_id=sid2, summary="Try silent discard", discard_intents=[{"id": 1, "reason": "nope"}])
            self.assertIn("explicit user 'yes' confirmation", str(err_ctx.exception))

            # Confirm discard of intent #2 with YES -> allowed!
            store.interrogate_ask(repo, session_id=sid2, question="Newer YAML spec supersedes #2; discard intent #2?", obsolete_intent_id=2)
            store.answer_interrogation(repo, session_id=sid2, answer="yes", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            fin2 = store.interrogate_finish(
                repo,
                session_id=sid2,
                summary="Updated #1 and discarded obsolete #2.",
                update_intents=[{"id": 1, "topic": "git", "statement": "Keep .munchkin/ and plugin local via .git/info/exclude."}],
                discard_intents=[{"id": 2, "reason": "superseded by YAML schema spec"}],
            )
            self.assertEqual([d["id"] for d in fin2["discarded"]], [2])
            corpus2 = store.get_intent_corpus(repo)
            self.assertEqual([e["id"] for e in corpus2["entries"]], [1])
            self.assertIn("plugin local", corpus2["entries"][0]["statement"])
            log_txt2 = store.intent_log_path(repo).read_text(encoding="utf-8")
            self.assertIn("Discarded Intent #2 (superseded by YAML schema spec)", log_txt2)

    def test_hard_cap_20_early_stop_rollback_and_hooks(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._init_repo(td)
            store.register_session(repo, "agy", "c-cap", terminal="tmux", window_id="%2", run_state="idle")
            ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
            ok_dp = lambda *a: {"ok": True, "mode": "tmux"}
            fail_dp = lambda *a: {"ok": False, "error": "terminal dead"}

            # Dispatch failure on start rolls back cleanly
            with self.assertRaises(store.MunchkinError):
                store.start_interrogation(repo, agent="agy", convo_id="c-cap", preflight_fn=ok_pf, dispatch_fn=fail_dp)
            self.assertEqual(store.read_state(repo).get("interrogations"), {})

            # Start real session -> stop with 0 answered aborts immediately without dispatch
            s0 = store.start_interrogation(repo, agent="agy", convo_id="c-cap", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            sid0 = s0["session"]["session_id"]
            # Stop hook blocks when awaiting_agent
            stop_blk = hooks.handle_hook("Stop", {"workspacePaths": [str(repo)], "conversationId": "c-cap"})
            self.assertEqual(stop_blk["decision"], "continue")
            self.assertIn("munchkin_interrogate_ask", stop_blk["reason"])

            stop0 = store.stop_interrogation(repo, session_id=sid0, preflight_fn=ok_pf, dispatch_fn=fail_dp)
            self.assertTrue(stop0["aborted"])
            self.assertEqual(stop0["session"]["status"], "aborted")

            # New session reaches 20-question hard cap
            s1 = store.start_interrogation(repo, agent="agy", convo_id="c-cap", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            sid1 = s1["session"]["session_id"]
            for i in range(1, 21):
                store.interrogate_ask(repo, session_id=sid1, question=f"Question {i}?")
                # Stop hook allows agent turn end while awaiting_user
                self.assertEqual(hooks.handle_hook("Stop", {"workspacePaths": [str(repo)], "conversationId": "c-cap"})["decision"], "allow")
                if i == 1:
                    # Answer dispatch failure rolls back answer and keeps awaiting_user
                    with self.assertRaises(store.MunchkinError):
                        store.answer_interrogation(repo, session_id=sid1, answer="yes", preflight_fn=ok_pf, dispatch_fn=fail_dp)
                    self.assertEqual(store.get_interrogate_status(repo, session_id=sid1)["session"]["status"], "awaiting_user")
                ans_res = store.answer_interrogation(repo, session_id=sid1, answer="yes" if i % 2 else "no", preflight_fn=ok_pf, dispatch_fn=ok_dp)

            self.assertEqual(ans_res["session"]["status"], "closing")
            # Stop hook requires finish while closing
            stop_cls = hooks.handle_hook("Stop", {"workspacePaths": [str(repo)], "conversationId": "c-cap"})
            self.assertEqual(stop_cls["decision"], "continue")
            self.assertIn("munchkin_interrogate_finish", stop_cls["reason"])

            # Asking Q21 is rejected
            with self.assertRaises(store.MunchkinError):
                store.interrogate_ask(repo, session_id=sid1, question="Question 21?")

            fin = store.interrogate_finish(repo, session_id=sid1, summary="Reached cap of 20.")
            self.assertEqual(fin["status"], "done")
            self.assertEqual(hooks.handle_hook("Stop", {"workspacePaths": [str(repo)], "conversationId": "c-cap"})["decision"], "allow")

    def test_issue_scoped_interrogation_and_early_stop_with_answers(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._init_repo(td)
            store.register_session(repo, "agy", "c-iss", terminal="tmux", window_id="%3", run_state="idle")
            rec = store.create_issue(repo, "agy", "c-iss", "Parser edge", "Old summary", "Old fix")
            ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
            prompts: list[str] = []
            ok_dp = lambda r, ag, cv, prompt, pf, recs: (prompts.append(prompt) or {"ok": True, "mode": "tmux"})

            st_res = store.start_interrogation(repo, issue_id=rec.id, preflight_fn=ok_pf, dispatch_fn=ok_dp)
            sid = st_res["session"]["session_id"]
            # Reattach returns same session without extra dispatch
            reatt = store.start_interrogation(repo, issue_id=rec.id, preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertTrue(reatt["reattached"])
            self.assertEqual(len(prompts), 1)

            # MCP stdio tool roundtrip
            ask_rpc = mcp_server.handle_rpc_message(
                repo,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "munchkin_interrogate_ask", "arguments": {"session_id": sid, "question": "Reject empty strings?"}}},
            )
            ask_body = json.loads(ask_rpc["result"]["content"][0]["text"])
            self.assertTrue(ask_body["ok"])
            self.assertEqual(ask_body["q_index"], 1)

            store.answer_interrogation(repo, session_id=sid, answer="yes", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            # Ask Q2 then user stops early with Q2 unanswered -> Q2 dropped, Q1 saved via wrap-up kick
            store.interrogate_ask(repo, session_id=sid, question="Trim trailing whitespace too?")
            stop_res = store.stop_interrogation(repo, session_id=sid, preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertTrue(stop_res["closing"])
            self.assertEqual(len(stop_res["session"]["questions"]), 1)

            fin_rpc = mcp_server.handle_rpc_message(
                repo,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "munchkin_interrogate_finish",
                        "arguments": {
                            "session_id": sid,
                            "summary": "Clarified empty input rejection.",
                            "issue_summary": "Reject empty strings in token parser.",
                            "proposed_fix": "Guard empty input before lexing.",
                        },
                    },
                },
            )
            fin_body = json.loads(fin_rpc["result"]["content"][0]["text"])
            self.assertTrue(fin_body["ok"])

            refreshed = store.get_issue(repo, rec.id)
            self.assertEqual(refreshed.data["issue_summary"], "Reject empty strings in token parser.")
            self.assertEqual(refreshed.data["proposed_fix"], "Guard empty input before lexing.")
            hist = store.read_history(repo, rec.id)
            self.assertTrue(any("Clarified empty input rejection." in h["body"] for h in hist))

            # Intent query via MCP works too
            get_rpc = mcp_server.handle_rpc_message(
                repo, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "munchkin_get_intent", "arguments": {}}}
            )
            self.assertTrue(json.loads(get_rpc["result"]["content"][0]["text"])["ok"])

    def test_force_stop_interrogation_aborts_closing_session(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._init_repo(td)
            store.register_session(repo, "agy", "c-force", terminal="tmux", window_id="%4", run_state="idle")
            ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
            ok_dp = lambda *a: {"ok": True, "mode": "tmux"}
            st_res = store.start_interrogation(repo, agent="agy", convo_id="c-force", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            sid = st_res["session"]["session_id"]
            store.interrogate_ask(repo, session_id=sid, question="Q1?")
            store.answer_interrogation(repo, session_id=sid, answer="yes", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            closing = store.stop_interrogation(repo, session_id=sid, preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertEqual(closing["session"]["status"], "closing")

            forced = store.stop_interrogation(repo, session_id=sid, preflight_fn=ok_pf, dispatch_fn=ok_dp, force=True)
            self.assertEqual(forced["session"]["status"], "aborted")
            self.assertEqual(hooks.handle_hook("Stop", {"workspacePaths": [str(repo)], "conversationId": "c-force"})["decision"], "allow")

    def test_interrogate_prompt_polarity_note_feedback_and_bucket_guards(self):
        with tempfile.TemporaryDirectory() as td:
            repo = self._init_repo(td)
            store.register_session(repo, "agy", "c-pr", terminal="tmux", window_id="%5", run_state="idle")
            ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
            prompts: list[str] = []
            ok_dp = lambda r, ag, cv, prompt, pf, recs: (prompts.append(prompt) or {"ok": True, "mode": "tmux"})

            # Empty intent corpus skips munchkin_get_intent() in initial prompt and omits obsolete audit
            s0 = store.start_interrogation(repo, agent="agy", convo_id="c-pr", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            sid0 = s0["session"]["session_id"]
            self.assertIn("skip munchkin_get_intent()", prompts[-1])
            self.assertNotIn("Obsolete-intent audit", prompts[-1])
            store.interrogate_ask(repo, session_id=sid0, question="Confirm default?")
            store.stop_interrogation(repo, session_id=sid0, preflight_fn=ok_pf, dispatch_fn=ok_dp, force=True)

            # Non-empty intent corpus includes obsolete YES=discard polarity and NOTE feedback warning
            atomic_write_text(
                store.intent_path(repo),
                dumps_intent_yaml({
                    "next_intent_id": 2,
                    "entries": [{"id": 1, "topic": "cli", "statement": "Legacy rule.", "source_convo": "agy:c", "updated_at": "2026-12-13"}],
                }),
            )
            s1 = store.start_interrogation(repo, agent="agy", convo_id="c-pr", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            sid1 = s1["session"]["session_id"]
            self.assertIn("YES = discard #k", prompts[-1])
            store.interrogate_ask(repo, session_id=sid1, question="Discard legacy rule?", obsolete_intent_id=1)
            store.answer_interrogation(repo, session_id=sid1, answer="note", note="drop #1 and rename", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertIn("NOT confirmed for discard", prompts[-1])
            self.assertIn("Incorporate this NOTE", prompts[-1])
            # Dedicated YES unlocks #1 and lists it in _wrapup_prompt
            store.interrogate_ask(repo, session_id=sid1, question="Discard #1?", obsolete_intent_id=1)
            store.answer_interrogation(repo, session_id=sid1, answer="yes", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            store.stop_interrogation(repo, session_id=sid1, preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertIn("Confirmed discards for discard_intents: #1", prompts[-1])
            store.stop_interrogation(repo, session_id=sid1, preflight_fn=ok_pf, dispatch_fn=ok_dp, force=True)

            # Issue-scoped wrapup on unstaged issues/ forbids passing staging
            rec = store.create_issue(repo, "agy", "c-pr", "Spec check", "S", "F")
            si = store.start_interrogation(repo, issue_id=rec.id, preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertIn("do NOT pass staging", prompts[-1])
            sid_i = si["session"]["session_id"]
            store.interrogate_ask(repo, session_id=sid_i, question="Keep S?")
            store.answer_interrogation(repo, session_id=sid_i, answer="yes", preflight_fn=ok_pf, dispatch_fn=ok_dp)
            store.stop_interrogation(repo, session_id=sid_i, preflight_fn=ok_pf, dispatch_fn=ok_dp)
            self.assertIn("do NOT pass staging", prompts[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
