"""Seed-reproducible Python fuzz suite for yaml_io, hooks, mcp_server, and store."""

from __future__ import annotations

import json
import os
import random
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
from munchkin.yaml_io import (  # noqa: E402
    atomic_write_text,
    dumps_intent_yaml,
    dumps_issue_yaml,
    loads_intent_yaml,
    loads_issue_yaml,
    slugify,
)

SEED = int(os.environ.get("MUNCHKIN_FUZZ_SEED", "42"))
SCALE = max(1, int(os.environ.get("MUNCHKIN_FUZZ_SCALE", "1")))

FUZZED_MCP_TOOLS = (
    "munchkin_create_issue",
    "munchkin_list_issues",
    "munchkin_search_issues",
    "munchkin_get_issue",
    "munchkin_update_staging",
    "munchkin_sync_comments",
    "munchkin_mark_fixed",
    "munchkin_drop_issue",
    "munchkin_ask_agent",
    "munchkin_reply_consult",
    "munchkin_log_reply",
    "munchkin_get_intent",
    "munchkin_interrogate_ask",
    "munchkin_interrogate_finish",
    "munchkin_record_assessment",
)

FUZZED_HOOK_EVENTS = (
    "SessionStart",
    "PreToolUse",
    "PostToolUse",
    "PreInvocation",
    "Stop",
)

_YAML_TOKENS = [
    "alpha", "beta", "true", "false", "null", "0", "-1", "42",
    "a: b", "# comment", "[1, 2]", "{k: v}", "line1\nline2\n\nline3",
    'quote "x"', "single 'y'", "日本語", "🚀", "", "   ",
]


def _rand_text(rng: random.Random, max_tokens: int = 8) -> str:
    return " ".join(rng.choice(_YAML_TOKENS) for _ in range(rng.randint(0, max_tokens)))


class TestFuzz(unittest.TestCase):
    def test_fuzz_yaml_roundtrip_and_adversarial(self):
        rng = random.Random(SEED)
        for i in range(60 * SCALE):
            rec = {
                "id": i,
                "title": _rand_text(rng, 4) or f"Title {i}",
                "fixed": rng.choice([True, False]),
                "ownership_history": [
                    {"agent": rng.choice(["agy", "claude", "codex"]), "convo_id": f"c-{rng.randint(1, 9)}"}
                    for _ in range(rng.randint(0, 3))
                ],
                "issue_summary": _rand_text(rng, 6).rstrip("\n"),
                "proposed_fix": _rand_text(rng, 6).rstrip("\n"),
            }
            if rng.random() < 0.4:
                rec["assignee"] = {"agent": rng.choice(["agy", "claude"]), "convo_id": f"t-{rng.randint(1, 5)}"}
            if rng.random() < 0.6:
                rec["files_touched"] = [f"src/f{rng.randint(0, 5)}.py" for _ in range(rng.randint(0, 3))]
                rec["staging"] = _rand_text(rng, 5).rstrip("\n")
                rec["staging_comments"] = _rand_text(rng, 5).rstrip("\n")

            dumped = dumps_issue_yaml(rec)
            parsed = loads_issue_yaml(dumped)
            self.assertEqual(parsed, rec)

            sl = slugify(rec["title"])
            self.assertTrue(len(sl) >= 1 and len(sl) <= 48)
            self.assertNotIn("/", sl)

            # Adversarial malformed YAML never raises unhandled exception
            raw = "\n".join(rng.choice(_YAML_TOKENS + [":", "  - ", "key: |", "bad: [unclosed"]) for _ in range(rng.randint(1, 12)))
            res = loads_issue_yaml(raw)
            self.assertIsInstance(res, dict)

        for j in range(20 * SCALE):
            intent_doc = {
                "next_intent_id": j + 5,
                "entries": [
                    {
                        "id": idx + 1,
                        "topic": (_rand_text(rng, 2).replace("\n", " ").strip() or "general"),
                        "statement": _rand_text(rng, 5).rstrip("\n"),
                        "source_convo": f"agy:c{idx}",
                        "updated_at": "2026-12-13 18:20",
                    }
                    for idx in range(rng.randint(0, 4))
                ],
            }
            self.assertEqual(loads_intent_yaml(dumps_intent_yaml(intent_doc)), intent_doc)

    def test_fuzz_shell_guard_and_hooks(self):
        rng = random.Random(SEED + 1)
        dangerous_cmds = [
            "rm -rf .munchkin",
            "mv .munchkin/a b",
            "echo x > .munchkin/foo",
            "python3 -c 'open(\".munchkin/x\",\"w\")'",
            "cat foo | tee .agents/plugins/munchkin/hooks.json",
            "ls $(rm -rf .munchkin)",
            "ls `pwd`",
            "cat a > out.txt",
            "sleep 1 &",
            "echo a; rm b",
        ]
        for cmd in dangerous_cmds:
            self.assertFalse(hooks.is_readonly_shell(cmd), cmd)

        safe_cmds = [
            "ls -la",
            "git status && rg TODO",
            "cat README.md | head -n 5",
            "git diff --stat || true",
            "find . -maxdepth 2 -name '*.lua'",
        ]
        for cmd in safe_cmds:
            self.assertTrue(hooks.is_readonly_shell(cmd), cmd)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            store.init_env(repo, Path(REPO_ROOT))
            tool_names = ["edit_file", "write_file", "run_command", "read_file", "munchkin_mark_fixed", "munchkin_ask_agent", "munchkin_list_issues", "unknown_tool"]

            for i in range(40 * SCALE):
                ev = FUZZED_HOOK_EVENTS[i % len(FUZZED_HOOK_EVENTS)]
                tname = rng.choice(tool_names)
                payload = {
                    "workspacePaths": [str(repo)],
                    "conversationId": f"fuzz-{rng.randint(1, 3)}",
                    "cwd": str(repo),
                    "invocationNum": rng.randint(1, 4),
                    "toolCall": {
                        "name": tname,
                        "args": {
                            "Path": rng.choice([".munchkin/.state.json", "src/a.py", "README.md"]),
                            "CommandLine": rng.choice(dangerous_cmds + safe_cmds + ["pytest -q"]),
                        },
                    },
                }
                out = hooks.handle_hook(ev, payload)
                self.assertIsInstance(out, dict)
                json.dumps(out)
                if ev == "PreToolUse":
                    self.assertIn(out.get("decision"), {"allow", "deny", "ask", "force_ask"})
                elif ev == "Stop":
                    self.assertIn(out.get("decision"), {"allow", "continue"})

    def test_fuzz_mcp_tools(self):
        rng = random.Random(SEED + 2)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            store.init_env(repo, Path(REPO_ROOT))

            # Seed an issue & stage it so every MCP tool has valid targets during fuzzing
            rec = store.create_issue(repo, "agy", "c-fuzz", "Seed", "Summary", "Fix")
            store.stage_issues(repo, [rec.id], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})

            orig_pf = mcp_server.transport.preflight_target
            orig_dp = mcp_server.transport.dispatch_target
            mcp_server.transport.preflight_target = lambda *a: {"ok": True, "mode": "headless"}
            mcp_server.transport.dispatch_target = lambda *a: {"ok": True, "mode": "headless"}
            try:
                for i in range(25 * SCALE):
                    tname = FUZZED_MCP_TOOLS[i % len(FUZZED_MCP_TOOLS)]
                    if tname == "munchkin_mark_fixed":
                        r2 = store.create_issue(repo, "agy", "c-fuzz", f"F{i}", "S", "P")
                        store.stage_issues(repo, [r2.id], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})
                        iid = r2.id
                    else:
                        iid = rec.id
                    args_map = {
                        "munchkin_create_issue": {"title": f"T{i}", "issue_summary": "S", "proposed_fix": "P", "convo_id": "c-fuzz"},
                        "munchkin_list_issues": {},
                        "munchkin_search_issues": {"query": rng.choice(["Seed", "S", "missing"])},
                        "munchkin_get_issue": {"issue_id": iid},
                        "munchkin_update_staging": (
                            {"updates": [{"issue_id": iid, "staging": f"batch {i}", "files_touched": ["b.py"]}]}
                            if i % 2 == 1
                            else {"issue_id": iid, "staging": f"round {i}", "files_touched": ["a.py"]}
                        ),
                        "munchkin_sync_comments": {"issue_id": iid, "staging_comments": f"note {i}"},
                        "munchkin_mark_fixed": {"issue_id": iid},
                        "munchkin_drop_issue": {"issue_id": iid, "reason": "superseded"},
                        "munchkin_ask_agent": {"issue_id": iid, "target_agent": "agy", "target_convo_id": "c-other", "question": "q?", "caller_convo_id": "c-fuzz"},
                        "munchkin_reply_consult": {"issue_id": iid, "reply_to_agent": "agy", "reply_to_convo_id": "c-fuzz", "answer": "a!", "responder_convo_id": "c-other"},
                        "munchkin_log_reply": {"issue_id": iid, "message": f"reply {i}", "user_message": "terminal question" if i % 2 == 0 else None},
                        "munchkin_get_intent": {},
                        "munchkin_interrogate_ask": {"session_id": "missing-fuzz", "question": "Proceed?"},
                        "munchkin_interrogate_finish": {"session_id": "missing-fuzz", "summary": "Done"},
                        "munchkin_record_assessment": {"entries": [{"path": ".", "intent_score": 75, "bug_confidence": 80, "summary": "Fuzz"}]},
                    }
                    # Keep consults within round cap and avoid deleting main seeded issue
                    if tname in {"munchkin_ask_agent", "munchkin_drop_issue"}:
                        args_map[tname]["issue_id"] = store.create_issue(repo, "agy", "c-fuzz", f"Q{i}", "S", "P").id
                    resp = mcp_server.handle_rpc_message(
                        repo,
                        {"jsonrpc": "2.0", "id": i + 1, "method": "tools/call", "params": {"name": tname, "arguments": args_map[tname]}},
                    )
                    self.assertEqual(resp["jsonrpc"], "2.0")
                    self.assertIn("result", resp)

                # Malformed method returns JSON-RPC error cleanly
                err_resp = mcp_server.handle_rpc_message(repo, {"jsonrpc": "2.0", "id": 999, "method": "no/such"})
                self.assertIn("error", err_resp)

                # Adversarial MCP frames, non-dict params, bool IDs, string-as-list, path traversal
                adversarial_frames = [
                    [],
                    123,
                    "str",
                    None,
                    {"jsonrpc": "2.0", "id": 1001, "method": "tools/call", "params": "bad"},
                    {"jsonrpc": "2.0", "id": 1002, "method": "tools/call", "params": {"name": "munchkin_get_issue", "arguments": "bad"}},
                    {"jsonrpc": "2.0", "id": 1003, "method": "tools/call", "params": {"name": "munchkin_get_issue", "arguments": {"issue_id": True}}},
                    {"jsonrpc": "2.0", "id": 1004, "method": "tools/call", "params": {"name": "munchkin_update_staging", "arguments": {"issue_id": rec.id, "staging": "s", "files_touched": "a.py"}}},
                    {"jsonrpc": "2.0", "id": 1005, "method": "tools/call", "params": {"name": "munchkin_create_issue", "arguments": {"title": "T", "issue_summary": "S", "proposed_fix": "P", "agent": "../evil", "convo_id": "a/b"}}},
                    {"jsonrpc": "2.0", "id": 1006, "method": "tools/call", "params": {"name": "munchkin_interrogate_ask", "arguments": {"session_id": "s1", "question": "Q?", "superseded_ids": "123"}}},
                    {"jsonrpc": "2.0", "id": 1007, "method": "tools/call", "params": {"name": "munchkin_record_assessment", "arguments": {"entries": [{"path": "app.py", "intent_score": 80, "bug_confidence": 80, "summary": "ok", "intent_gaps": "not_a_list"}]}}},
                ]
                for frame in adversarial_frames:
                    aresp = mcp_server.handle_rpc_message(repo, frame)
                    self.assertIsInstance(aresp, dict)
                    self.assertTrue("error" in aresp or aresp.get("result", {}).get("isError") is True)
            finally:
                mcp_server.transport.preflight_target = orig_pf
                mcp_server.transport.dispatch_target = orig_dp

    def test_fuzz_store_state_machine_invariants(self):
        rng = random.Random(SEED + 3)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            store.init_env(repo, Path(REPO_ROOT))
            ok_pf = lambda *a: {"ok": True, "mode": "headless"}
            ok_dp = lambda *a: {"ok": True, "mode": "headless"}
            convos = [("agy", "c1"), ("agy", "c2"), ("claude", "cl1")]

            ops = [
                "create", "stage", "process", "update_staging", "sync_comments",
                "approve", "reopen", "transfer", "ask_reply", "chat", "drop",
                "interrogate", "assess", "pause_resume", "rm_reconcile",
            ]
            for step in range(90 * SCALE):
                recs = store.scan_issues(repo)
                op = rng.choice(ops)
                if op == "create" or not recs:
                    ag, cv = rng.choice(convos)
                    store.create_issue(repo, ag, cv, f"Issue {step}", f"Sum {step}", f"Fix {step}")
                elif op == "stage":
                    cand = [r for r in recs if r.bucket == "issues"]
                    if cand:
                        pick = rng.choice(cand)
                        store.stage_issues(repo, [pick.id], False, ok_pf, ok_dp)
                elif op == "process":
                    cand = [r for r in recs if r.bucket == "staged"]
                    if cand:
                        pick = rng.choice(cand)
                        if rng.random() < 0.5:
                            d = dict(pick.data)
                            d["staging_comments"] = f"comment {step}"
                            atomic_write_text(pick.path, dumps_issue_yaml(d))
                        store.process_issues(repo, [pick.id], False, ok_pf, ok_dp)
                elif op == "update_staging":
                    cand = [r for r in recs if r.bucket == "staged"]
                    if cand:
                        pick = rng.choice(cand)
                        store.update_staging(repo, pick.id, f"staged {step}", [f"f{step % 4}.py"])
                elif op == "sync_comments":
                    cand = [r for r in recs if r.bucket == "staged"]
                    if cand:
                        pick = rng.choice(cand)
                        store.sync_comments(repo, pick.id, f"sync {step}")
                elif op == "approve":
                    cand = [r for r in recs if r.bucket == "staged"]
                    if cand:
                        pick = rng.choice(cand)
                        store.approve_issues(repo, [pick.id], False)
                elif op == "reopen":
                    cand = [r for r in recs if r.bucket == "fixed"]
                    if cand:
                        pick = rng.choice(cand)
                        store.reopen_issues(repo, [pick.id])
                elif op == "transfer":
                    pick = rng.choice(recs)
                    ag, cv = rng.choice(convos)
                    store.transfer_issue(repo, pick.id, ag, cv)
                elif op == "ask_reply":
                    cand = [r for r in recs if r.bucket in {"issues", "staged"}]
                    if cand:
                        st_now = store.read_state(repo)
                        open_consults = st_now.get("consults", {}).get("open_awaits", {})
                        rounds = st_now.get("consults", {}).get("rounds", {})
                        if not open_consults:
                            eligible = [r for r in cand if int(rounds.get(str(r.id), 0) or 0) < store.MAX_CONSULT_ROUNDS]
                            if eligible:
                                pick = rng.choice(eligible)
                                store.ask_agent(repo, pick.id, "agy", "c1", "agy", "c2", f"Q {step}?", ok_pf, ok_dp)
                        else:
                            caller_sk, awaited = next(iter(open_consults.items()))
                            if awaited:
                                caller_ag, caller_cv = caller_sk.split(":", 1)
                                store.reply_consult(repo, int(awaited[0]), "agy", "c2", caller_ag, caller_cv, f"A {step}", ok_pf, ok_dp)
                elif op == "chat":
                    cand = [r for r in recs if r.bucket in {"issues", "staged"}]
                    if cand:
                        pick = rng.choice(cand)
                        store.chat_issue(repo, pick.id, f"Chat {step}", ok_pf, ok_dp)
                elif op == "drop":
                    if len(recs) > 2:
                        pick = rng.choice(recs)
                        store.drop_issues(repo, [pick.id])
                elif op == "interrogate":
                    st_now = store.read_state(repo)
                    active_sids = [
                        sid
                        for sid, sdata in (st_now.get("interrogations") or {}).items()
                        if isinstance(sdata, dict) and sdata.get("status") not in {"done", "aborted"}
                    ]
                    if active_sids:
                        store.stop_interrogation(repo, session_id=active_sids[0], preflight_fn=ok_pf, dispatch_fn=ok_dp, force=True)
                    else:
                        store.start_interrogation(repo, issue_id=None, agent="agy", convo_id="c1", preflight_fn=ok_pf, dispatch_fn=ok_dp)
                elif op == "assess":
                    store.record_assessment(repo, entries=[{"path": "app.py", "intent_score": 80, "bug_confidence": 85, "summary": f"S{step}"}], agent="agy", convo_id="c1")
                elif op == "pause_resume":
                    store.pause_env(repo)
                    store.resume_env(repo)
                elif op == "rm_reconcile":
                    if len(recs) > 2:
                        pick = rng.choice(recs)
                        pick.path.unlink()
                        store.reconcile_state(repo)

                # Verify core invariants after every transition
                cur = store.scan_issues(repo)
                ids = [r.id for r in cur]
                self.assertEqual(len(ids), len(set(ids)), "Duplicate issue ID across buckets!")
                st = store.read_state(repo)
                live_id_strs = {str(i) for i in ids}
                self.assertTrue(set(st["pending_updates"].keys()).issubset(live_id_strs))
                self.assertTrue(set(st["last_processed_comments_hash"].keys()).issubset(live_id_strs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
