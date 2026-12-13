import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from munchkin import hooks, mcp_server, store, transport


class TestHooksAndTransport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        subprocess.run(["git", "init", str(self.repo)], check=True, capture_output=True)
        self.munchkin_root = Path(__file__).resolve().parents[1]
        store.init_env(self.repo, self.munchkin_root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_terminal_detection_priority(self):
        env = {
            "TMUX": "/tmp/tmux-501/default,1,0",
            "TMUX_PANE": "%6",
            "KITTY_WINDOW_ID": "1",
            "WEZTERM_PANE": "2",
        }
        self.assertEqual(transport.detect_terminal_env(env)["terminal"], "tmux")
        del env["TMUX"]
        self.assertEqual(transport.detect_terminal_env(env)["terminal"], "kitty")
        del env["KITTY_WINDOW_ID"]
        self.assertEqual(transport.detect_terminal_env(env)["terminal"], "wezterm")
        del env["WEZTERM_PANE"]
        self.assertEqual(transport.detect_terminal_env(env)["terminal"], "unknown")

    def test_preflight_three_branches(self):
        # Branch 3: no live session -> headless
        pf_headless = transport.preflight_target(self.repo, "agy", "c-new", {"sessions": {}})
        self.assertEqual(pf_headless["mode"], "headless")

        # Branch 2: live PID in uncontrollable terminal -> refuse
        store.register_session(
            self.repo, "agy", "c-live", pid=os.getpid(), terminal="unknown", run_state="idle"
        )
        st = store.read_state(self.repo)
        pf_refuse = transport.preflight_target(self.repo, "agy", "c-live", st)
        self.assertFalse(pf_refuse["ok"])

        # Branch 1: live PID + controllable tmux adapter -> live
        store.register_session(
            self.repo, "agy", "c-tmux", pid=os.getpid(), terminal="tmux", window_id="%9", run_state="idle"
        )
        st2 = store.read_state(self.repo)
        with mock.patch.object(transport.ADAPTERS["tmux"], "is_alive", return_value=True):
            pf_live = transport.preflight_target(self.repo, "agy", "c-tmux", st2)
            self.assertTrue(pf_live["ok"])
            self.assertEqual(pf_live["mode"], "live")

    def test_pre_tool_use_edit_lock_and_gates(self):
        base = {"workspacePaths": [str(self.repo)], "conversationId": "c1", "cwd": str(self.repo)}

        # Protected path always denied
        res_prot = hooks.handle_hook(
            "PreToolUse",
            {**base, "toolCall": {"name": "write_file", "args": {"Path": str(self.repo / ".munchkin" / ".state.json")}}},
        )
        self.assertEqual(res_prot["decision"], "deny")

        # Mutating shell command on .munchkin denied
        res_rm = hooks.handle_hook(
            "PreToolUse",
            {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf .munchkin"}}},
        )
        self.assertEqual(res_rm["decision"], "deny")

        # Project edit blocked when staged/ is empty
        res_edit = hooks.handle_hook(
            "PreToolUse",
            {**base, "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "main.py")}}},
        )
        self.assertEqual(res_edit["decision"], "deny")

        # Read-only shell allowed when locked; mutating shell asks
        res_rg = hooks.handle_hook(
            "PreToolUse",
            {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": "git status && rg foo"}}},
        )
        self.assertEqual(res_rg["decision"], "allow")
        res_mut = hooks.handle_hook(
            "PreToolUse",
            {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}}},
        )
        self.assertEqual(res_mut["decision"], "ask")

        # Gated MCP tools always force_ask
        res_fix = hooks.handle_hook(
            "PreToolUse",
            {**base, "toolCall": {"name": "munchkin_mark_fixed", "args": {"issue_id": 0}}},
        )
        self.assertEqual(res_fix["decision"], "force_ask")

        res_ask = hooks.handle_hook(
            "PreToolUse",
            {**base, "toolCall": {"name": "munchkin_ask_agent", "args": {"issue_id": 0}}},
        )
        self.assertEqual(res_ask["decision"], "force_ask")

        # Pause unlocks everything
        store.pause_env(self.repo)
        res_paused = hooks.handle_hook(
            "PreToolUse",
            {**base, "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "main.py")}}},
        )
        self.assertEqual(res_paused["decision"], "allow")
        store.resume_env(self.repo)

        # Staging an issue unlocks project edits + PostToolUse tracks files_touched + Stop enforces update
        rec = store.create_issue(self.repo, "agy", "c1", "Bug", "S", "F")
        store.stage_issues(self.repo, [rec.id], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})

        res_unlocked = hooks.handle_hook(
            "PreToolUse",
            {**base, "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "src" / "app.py")}}},
        )
        self.assertEqual(res_unlocked["decision"], "allow")

        hooks.handle_hook(
            "PostToolUse",
            {**base, "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "src" / "app.py")}}},
        )
        self.assertEqual(store.get_issue(self.repo, 0).data["files_touched"], ["src/app.py"])

        # Stop blocks up to MAX_STOP_RETRIES until update_staging is called
        stop1 = hooks.handle_hook("Stop", base)
        self.assertEqual(stop1["decision"], "continue")
        store.update_staging(self.repo, 0, "Implemented fix")
        stop2 = hooks.handle_hook("Stop", base)
        self.assertEqual(stop2["decision"], "allow")

    def test_stop_retry_cap_and_consult_inbox(self):
        base = {"workspacePaths": [str(self.repo)], "conversationId": "c1", "cwd": str(self.repo)}
        rec = store.create_issue(self.repo, "agy", "c1", "Bug", "S", "F")
        store.stage_issues(self.repo, [rec.id], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})

        for _ in range(hooks.MAX_STOP_RETRIES):
            self.assertEqual(hooks.handle_hook("Stop", base)["decision"], "continue")
        # Cap reached -> allows exit
        self.assertEqual(hooks.handle_hook("Stop", base)["decision"], "allow")

        # Consult inbox delivered on PreInvocation
        store.register_session(self.repo, "agy", "c1", run_state="running")
        store.reply_consult(
            self.repo, 0, "claude", "cl-1", "agy", "c1", "Check pool.py", lambda *a: {"ok": True}, lambda *a: {"ok": True}
        )
        pre_inv = hooks.handle_hook("PreInvocation", {**base, "invocationNum": 2})
        self.assertIn("injectSteps", pre_inv)
        self.assertIn("Check pool.py", pre_inv["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_stop_blocks_pending_reply_on_pending_issue_until_log_reply(self):
        base = {"workspacePaths": [str(self.repo)], "conversationId": "c1", "cwd": str(self.repo)}
        rec = store.create_issue(self.repo, "agy", "c1", "Question on pending", "Summary", "Fix")
        # User kicks chat message on an un-staged (issues/) issue
        res = store.chat_issue(
            self.repo,
            rec.id,
            "Can we fix this without breaking backward compat?",
            lambda *a: {"ok": True, "mode": "headless"},
            lambda *a: {"ok": True, "mode": "headless"},
        )
        self.assertTrue(res["ok"])
        stop1 = hooks.handle_hook("Stop", base)
        self.assertEqual(stop1["decision"], "continue")
        self.assertIn("munchkin_log_reply", stop1["reason"])

        # Logging reply unblocks Stop immediately
        store.log_reply(self.repo, rec.id, "agy", "c1", "Yes, keeping the old flag as default.")
        stop2 = hooks.handle_hook("Stop", base)
        self.assertEqual(stop2["decision"], "allow")

    def test_call_mcp_tool_wrapper_overwrite_and_force_ask(self):
        store.register_session(self.repo, "agy", "root-1", run_state="idle")
        base = {
            "workspacePaths": [str(self.repo)],
            "conversationId": "root-1",
            "rootConversationId": "root-1",
            "cwd": str(self.repo),
        }

        # Dict Arguments preserved as dict with injected convo_id
        res_dict = hooks.handle_hook(
            "PreToolUse",
            {
                **base,
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "munchkin_munchkin",
                        "ToolName": "munchkin_create_issue",
                        "Arguments": {"title": "T", "issue_summary": "S", "proposed_fix": "F"},
                    },
                },
            },
        )
        self.assertEqual(res_dict["decision"], "allow")
        self.assertIsInstance(res_dict["overwrite"]["Arguments"], dict)
        self.assertEqual(res_dict["overwrite"]["Arguments"]["convo_id"], "root-1")
        self.assertEqual(res_dict["overwrite"]["Arguments"]["agent"], "agy")

        # String Arguments preserved as JSON string with stale convo_id overwritten
        res_str = hooks.handle_hook(
            "PreToolUse",
            {
                **base,
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "munchkin_munchkin",
                        "ToolName": "munchkin_create_issue",
                        "Arguments": json.dumps({"title": "T", "convo_id": "stale-999"}),
                    },
                },
            },
        )
        self.assertEqual(res_str["decision"], "allow")
        self.assertIsInstance(res_str["overwrite"]["Arguments"], str)
        self.assertEqual(json.loads(res_str["overwrite"]["Arguments"])["convo_id"], "root-1")

        # Gated wrapped tools still force_ask interactively
        res_wrapped_fix = hooks.handle_hook(
            "PreToolUse",
            {
                **base,
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "munchkin_munchkin",
                        "ToolName": "munchkin_mark_fixed",
                        "Arguments": {"issue_id": 0},
                    },
                },
            },
        )
        self.assertEqual(res_wrapped_fix["decision"], "force_ask")

    def test_subagent_root_convo_and_headless_isolation(self):
        # Subagent payload (conversationId != rootConversationId) does not pollute sessions
        hooks.handle_hook(
            "PreInvocation",
            {
                "workspacePaths": [str(self.repo)],
                "conversationId": "sub-1",
                "rootConversationId": "parent-1",
                "cwd": str(self.repo),
            },
        )
        self.assertNotIn("agy:sub-1", store.read_state(self.repo)["sessions"])

        # MUNCHKIN_HEADLESS=1 skips _refresh_session and denies gated MCP tools
        with mock.patch.dict(os.environ, {"MUNCHKIN_HEADLESS": "1", "TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%9"}):
            hooks.handle_hook(
                "PreInvocation",
                {
                    "workspacePaths": [str(self.repo)],
                    "conversationId": "headless-1",
                    "cwd": str(self.repo),
                },
            )
            self.assertNotIn("agy:headless-1", store.read_state(self.repo)["sessions"])

            res_fix = hooks.handle_hook(
                "PreToolUse",
                {
                    "workspacePaths": [str(self.repo)],
                    "conversationId": "headless-1",
                    "cwd": str(self.repo),
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "munchkin_munchkin", "ToolName": "munchkin_mark_fixed", "Arguments": {"issue_id": 0}},
                    },
                },
            )
            self.assertEqual(res_fix["decision"], "deny")

    def test_mcp_resolve_caller_ignores_unrelated_env_convo(self):
        store.register_session(self.repo, "agy", "pane-1", pid=os.getpid())
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "orchestrator-other"}):
            agent, convo = mcp_server._resolve_caller(self.repo, {})
            self.assertEqual(agent, "agy")
            self.assertEqual(convo, "pane-1")

    def test_headless_dispatch_env_settings_and_autodenied_stderr(self):
        fake_proc = subprocess.CompletedProcess(
            args=["agy"],
            returncode=0,
            stdout="",
            stderr="jetski: no output produced — a tool required permission so it was auto-denied.",
        )
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            return fake_proc

        with mock.patch.dict(
            os.environ,
            {"TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%6", "ANTIGRAVITY_CONVERSATION_ID": "parent"},
        ):
            with mock.patch("subprocess.run", side_effect=fake_run):
                res = transport.dispatch_target(
                    self.repo, "agy", "target-1", "Do work", {"mode": "headless"}, []
                )
        self.assertFalse(res["ok"])
        self.assertIn("--settings", captured["cmd"])
        self.assertEqual(captured["env"].get("MUNCHKIN_HEADLESS"), "1")
        self.assertNotIn("TMUX", captured["env"])
        self.assertNotIn("ANTIGRAVITY_CONVERSATION_ID", captured["env"])

        # --dangerously-skip-permissions omitted by default, appended when opt-in env is set
        self.assertNotIn("--dangerously-skip-permissions", captured["cmd"])
        captured2 = {}

        def fake_run2(cmd, **kwargs):
            captured2["cmd"] = cmd
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

        with mock.patch.dict(os.environ, {"MUNCHKIN_HEADLESS_SKIP_PERMISSIONS": "1"}):
            with mock.patch("subprocess.run", side_effect=fake_run2):
                res2 = transport.dispatch_target(
                    self.repo, "agy", "target-1", "Do work", {"mode": "headless"}, []
                )
        self.assertTrue(res2["ok"])
        self.assertIn("--dangerously-skip-permissions", captured2["cmd"])

    def test_per_session_pause_and_cross_agent_file_collision_guard(self):
        store.register_session(self.repo, "agy", "c-paused")
        store.register_session(self.repo, "agy", "c-locked")
        store.pause_env(self.repo, "c-paused")

        # c-paused is allowed to edit; c-locked stays denied
        res_p = hooks.handle_hook(
            "PreToolUse",
            {
                "workspacePaths": [str(self.repo)],
                "conversationId": "c-paused",
                "cwd": str(self.repo),
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "foo.py")}},
            },
        )
        self.assertEqual(res_p["decision"], "allow")

        res_l = hooks.handle_hook(
            "PreToolUse",
            {
                "workspacePaths": [str(self.repo)],
                "conversationId": "c-locked",
                "cwd": str(self.repo),
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "foo.py")}},
            },
        )
        self.assertEqual(res_l["decision"], "deny")

        # Stage one issue in c-paused touching shared.py and one in c-locked
        store.resume_env(self.repo)
        r_a = store.create_issue(self.repo, "agy", "c-paused", "A", "S", "F")
        r_b = store.create_issue(self.repo, "agy", "c-locked", "B", "S", "F")
        store.stage_issues(self.repo, [r_a.id, r_b.id], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})
        store.record_touched_file(self.repo, "agy", "c-paused", "src/shared.py")

        # Interactively: collision asks confirmation; headlessly: denies
        payload_col = {
            "workspacePaths": [str(self.repo)],
            "conversationId": "c-locked",
            "cwd": str(self.repo),
            "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "src" / "shared.py")}},
        }
        res_col = hooks.handle_hook("PreToolUse", payload_col)
        self.assertEqual(res_col["decision"], "ask")
        self.assertIn("collision", res_col["reason"].lower())

        with mock.patch.dict(os.environ, {"MUNCHKIN_HEADLESS": "1"}):
            res_col_hl = hooks.handle_hook("PreToolUse", payload_col)
            self.assertEqual(res_col_hl["decision"], "deny")

        # Editing an untouched file proceeds normally
        res_ok = hooks.handle_hook(
            "PreToolUse",
            {
                "workspacePaths": [str(self.repo)],
                "conversationId": "c-locked",
                "cwd": str(self.repo),
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo / "src" / "other.py")}},
            },
        )
        self.assertEqual(res_ok["decision"], "allow")

    def test_readonly_exclusion_commands_drop_gate_and_background_stop_exemption(self):
        base = {"workspacePaths": [str(self.repo)], "conversationId": "c-swift", "cwd": str(self.repo)}

        # 1. Read-only exclusion patterns mentioning .munchkin are allowed even when edit lock active
        for cmd in (
            "find . -not -path './.munchkin*'",
            "find . -not -path './.munchkin*' 2>/dev/null",
            "rg --glob '!.munchkin*' foo",
            "find . -path './.munchkin' -prune -o -type f -print",
        ):
            res = hooks.handle_hook(
                "PreToolUse",
                {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
            )
            self.assertEqual(res["decision"], "allow", f"Expected allow for {cmd!r}, got {res}")

        # Actual mutations or redirections to .munchkin still hard-denied
        for bad_cmd in (
            "find .munchkin -delete",
            "find . -not -path './.munchkin*' > .munchkin/out.txt",
            "echo x >> .munchkin/out.txt",
        ):
            res = hooks.handle_hook(
                "PreToolUse",
                {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}}},
            )
            self.assertEqual(res["decision"], "deny", f"Expected deny for {bad_cmd!r}, got {res}")

        # 2. munchkin_drop_issue requires force_ask interactively and denies headlessly
        drop_payload = {
            **base,
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "munchkin_munchkin", "ToolName": "munchkin_drop_issue", "Arguments": {"issue_id": 0}},
            },
        }
        self.assertEqual(hooks.handle_hook("PreToolUse", drop_payload)["decision"], "force_ask")
        with mock.patch.dict(os.environ, {"MUNCHKIN_HEADLESS": "1"}):
            self.assertEqual(hooks.handle_hook("PreToolUse", drop_payload)["decision"], "deny")

        # 3. Backgrounded run_command exempts immediate Stop turn, then enforces again after PreInvocation wakeup
        rec = store.create_issue(self.repo, "agy", "c-swift", "Build fix", "S", "F")
        store.stage_issues(self.repo, [rec.id], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})

        hooks.handle_hook(
            "PostToolUse",
            {
                **base,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "make test"}},
                "output": "Tool is running as a background task with task id: abc/task-1",
            },
        )
        stop_wait = hooks.handle_hook("Stop", base)
        self.assertEqual(stop_wait["decision"], "allow")

        # Next turn resumes after task notification -> Stop now requires update_staging
        hooks.handle_hook("PreInvocation", {**base, "invocationNum": 2})
        stop_enforce = hooks.handle_hook("Stop", base)
        self.assertEqual(stop_enforce["decision"], "continue")


if __name__ == "__main__":
    unittest.main()
