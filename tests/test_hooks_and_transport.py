import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from munchkin import hooks, mcp_server, plugin_gen, store, transport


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

        # Registered session with pid=None must not raise TypeError in preflight or _pid_alive
        self.assertFalse(store._pid_alive(None))
        self.assertFalse(store._pid_alive(False))
        store.register_session(self.repo, "agy", "c-nopid", terminal="tmux", window_id="%9", run_state="idle")
        st_nopid = store.read_state(self.repo)
        pf_nopid = transport.preflight_target(self.repo, "agy", "c-nopid", st_nopid)
        self.assertTrue(pf_nopid["ok"])
        self.assertEqual(pf_nopid["mode"], "headless")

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
        settings_idx = captured["cmd"].index("--settings") + 1
        allowed_tools = json.loads(captured["cmd"][settings_idx])["permissions"]["allow"]
        self.assertIn("mcp(munchkin_munchkin/munchkin_get_intent)", allowed_tools)
        self.assertIn("mcp(munchkin_munchkin/munchkin_record_assessment)", allowed_tools)
        expected_non_gated = {
            t["name"].removeprefix("munchkin_")
            for t in mcp_server.TOOLS
            if t["name"] not in hooks._GATED_MCP_TOOLS
        }
        self.assertTrue(expected_non_gated.issubset(set(transport._HEADLESS_ALLOW_TOOLS)))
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

    def test_shell_guard_bypasses_bg_continuation_stop_retry_cleanup_and_adapters(self):
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%9"}):
            hooks.handle_hook("SessionStart", {"workspacePaths": [str(self.repo)], "conversationId": "c-hard"})

        base = {"workspacePaths": [str(self.repo)], "conversationId": "c-hard"}

        # Wrapper / dangerous tool flag bypasses blocked; quoted alternation & exclusion allowed
        bypass_cmds = [
            "env rm -rf .munchkin",
            "command rm -rf .munchkin/x",
            "kitten @ send-text -- .munchkin",
            "fd -e yaml -x rm .munchkin",
            "yq -i '.version = 2' .munchkin/.state.json",
            "find . -fprint .munchkin/out.txt",
            "rg --pre sh .munchkin",
            "sed -i '' 's/a/b/' .munchkin/.state.json",
        ]
        for cmd in bypass_cmds:
            res = hooks.handle_hook(
                "PreToolUse",
                {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
            )
            self.assertEqual(res["decision"], "deny", f"Expected deny for bypass {cmd!r}, got {res}")

        for ok_cmd in ('rg "foo|bar" src/', "find . -not -path './.munchkin*'"):
            res = hooks.handle_hook(
                "PreToolUse",
                {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": ok_cmd}}},
            )
            self.assertEqual(res["decision"], "allow", f"Expected allow for {ok_cmd!r}, got {res}")

        # PostToolUse transitions awaiting_permission -> running
        with store._locked_state(self.repo) as st:
            st["sessions"]["agy:c-hard"]["run_state"] = "awaiting_permission"
        hooks.handle_hook(
            "PostToolUse",
            {**base, "toolCall": {"name": "read_file", "args": {"Path": str(self.repo / "a.py")}}},
        )
        self.assertEqual(store.read_state(self.repo)["sessions"]["agy:c-hard"]["run_state"], "running")

        # bg_task_awaits survives continuation PreInvocation (invocationNum > 1), cleared on invocationNum == 1
        rec = store.create_issue(self.repo, "agy", "c-hard", "BG Test", "S", "F")
        store.stage_issues(self.repo, [rec.id], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})
        with store._locked_state(self.repo) as st:
            st.setdefault("bg_task_awaits", {})["agy:c-hard"] = True

        hooks.handle_hook("PreInvocation", {**base, "invocationNum": 3})
        self.assertTrue(store.read_state(self.repo)["bg_task_awaits"].get("agy:c-hard"))
        hooks.handle_hook("PreInvocation", {**base, "invocationNum": 1})
        self.assertNotIn("agy:c-hard", store.read_state(self.repo).get("bg_task_awaits", {}))

        # Stop keeps run_state="running" while returning continue, and clears owned pending keys at MAX_STOP_RETRIES
        stop1 = hooks.handle_hook("Stop", base)
        self.assertEqual(stop1["decision"], "continue")
        self.assertEqual(store.read_state(self.repo)["sessions"]["agy:c-hard"]["run_state"], "running")

        for _ in range(hooks.MAX_STOP_RETRIES):
            hooks.handle_hook("Stop", base)
        st_after = store.read_state(self.repo)
        self.assertNotIn(str(rec.id), st_after["pending_updates"])
        self.assertEqual(st_after["sessions"]["agy:c-hard"]["run_state"], "idle")

        # Terminal adapters + socket superseded check + STALE_BUSY_TTL_SECONDS + headless flock
        with mock.patch("munchkin.transport.subprocess.run") as mrun, mock.patch("munchkin.transport.pid_alive", return_value=True):
            mrun.return_value = subprocess.CompletedProcess([], 0, stdout="%9\tbash\t12345\t/dev/ttys001\n", stderr="")
            self.assertFalse(transport.TmuxAdapter().is_alive({"agent": "agy", "window_id": "%9"}))
            mrun.return_value = subprocess.CompletedProcess([], 0, stdout="%9\tagy\t12345\t/dev/ttys001\n", stderr="")
            with mock.patch("munchkin.transport._read_ps_fg_table", return_value={12345: (100, 12345, 12345, "T", "agy")}):
                self.assertFalse(transport.TmuxAdapter().is_alive({"agent": "agy", "window_id": "%9", "pid": 12345}))
            with mock.patch("munchkin.transport._read_ps_fg_table", return_value={12345: (100, 12345, 12345, "S+", "agy")}):
                self.assertTrue(transport.TmuxAdapter().is_alive({"agent": "agy", "window_id": "%9", "pid": 12345}))

            kitty_tabs = json.dumps([
                {"tabs": [{"windows": [{"id": 7, "foreground_processes": [{"cmdline": None, "pid": 111}, {"cmdline": ["agy", "--cli"], "pid": 4321}]}]}]}
            ])
            mrun.return_value = subprocess.CompletedProcess([], 0, stdout=kitty_tabs, stderr="")
            self.assertTrue(transport.KittyAdapter().is_alive({"agent": "agy", "window_id": "7"}))

            wez_panes = json.dumps([{"pane_id": 0, "foreground_process_name": "/usr/local/bin/agy"}])
            mrun.return_value = subprocess.CompletedProcess([], 0, stdout=wez_panes, stderr="")
            self.assertTrue(transport.WezTermAdapter().is_alive({"agent": "agy", "window_id": "0"}))

        old_sess = {
            "agent": "agy",
            "convo_id": "old",
            "terminal": "tmux",
            "window_id": "%9",
            "tmux_socket": "/tmp/s1",
            "updated_at": 100.0,
        }
        with mock.patch("munchkin.transport.pid_alive", return_value=True):
            self.assertFalse(
                transport._session_superseded_in_window(
                    old_sess,
                    {
                        "agy:old": old_sess,
                        "agy:new": {"agent": "agy", "convo_id": "new", "terminal": "tmux", "window_id": "%9", "tmux_socket": "/tmp/s2", "pid": 54321, "updated_at": 200.0},
                    },
                )
            )
            self.assertTrue(
                transport._session_superseded_in_window(
                    old_sess,
                    {
                        "agy:old": old_sess,
                        "agy:new": {"agent": "agy", "convo_id": "new", "terminal": "tmux", "window_id": "%9", "tmux_socket": "/tmp/s1", "pid": 54321, "updated_at": 200.0},
                    },
                )
            )

        # STALE_BUSY_TTL_SECONDS expires ancient running state during preflight
        store.register_session(self.repo, "agy", "c-ttl", terminal="tmux", window_id="%9", run_state="running")
        with store._locked_state(self.repo) as st:
            st["sessions"]["agy:c-ttl"]["updated_at"] = 1.0
        with mock.patch("munchkin.transport._is_headless_busy", return_value=False), mock.patch.object(
            transport.TmuxAdapter, "is_alive", return_value=True
        ):
            pf = transport.preflight_target(self.repo, "agy", "c-ttl", store.read_state(self.repo))
        self.assertTrue(pf["ok"])

        # Headless dispatch flock releases lock and captures partial stdout on TimeoutExpired
        with mock.patch(
            "munchkin.transport.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["agy"], 5, output="partial-out", stderr="partial-err"),
        ):
            dp = transport.dispatch_target(self.repo, "agy", "c-flock", "hello", {"ok": True, "mode": "headless"}, [])
        self.assertFalse(dp["ok"])
        self.assertIn("timed out", dp["error"].lower())
        self.assertIn("partial-out", Path(dp["log_file"]).read_text(encoding="utf-8"))

        # Token budget & MCP-only discipline interlocks on always-loaded prompt surfaces
        self.assertLess(len(plugin_gen.AGENTS_RULES_CONTENT), 2000)
        compact_tools = json.dumps(mcp_server.TOOLS, separators=(",", ":"))
        self.assertLess(len(compact_tools), 6500)

        # PreInvocation consult inbox systemMessage omits internal .munchkin/ paths
        store.register_session(self.repo, "agy", "c-in1", terminal="tmux", window_id="%11", run_state="running")
        store.register_session(self.repo, "agy", "c-in2", terminal="tmux", window_id="%12", run_state="idle")
        rec_in = store.create_issue(self.repo, "agy", "c-in1", "Inbox path check", "S", "F")
        store.reply_consult(self.repo, rec_in.id, "agy", "c-in2", "agy", "c-in1", "Looks clean", lambda *a: {"ok": True, "mode": "tmux"}, lambda *a: {"ok": True})
        pre_inv = hooks.handle_hook("PreInvocation", {"workspacePaths": [str(self.repo)], "conversationId": "c-in1", "invocationNum": 1})
        sys_msg = pre_inv["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Looks clean", sys_msg)
        self.assertNotIn(".munchkin/", sys_msg)
        self.assertIn("munchkin_get_issue", sys_msg)

    def test_claude_hooks_and_headless_dispatch(self):
        base = {"session_id": "cl-1", "cwd": str(self.repo), "hook_event_name": "SessionStart"}
        self.assertEqual(hooks.handle_hook("SessionStart", base, agent="claude"), {})
        sess = store.read_state(self.repo)["sessions"]["claude:cl-1"]
        self.assertEqual(sess["agent"], "claude")
        self.assertEqual(sess["run_state"], "idle")

        # UserPromptSubmit injects queued consult replies via hookSpecificOutput.additionalContext
        store.register_session(self.repo, "claude", "cl-1", terminal="tmux", window_id="%11", run_state="running")
        store.register_session(self.repo, "agy", "ag-2", terminal="tmux", window_id="%12", run_state="idle")
        rec_c = store.create_issue(self.repo, "claude", "cl-1", "Claude bug", "Sum", "Fix")
        store.reply_consult(self.repo, rec_c.id, "agy", "ag-2", "claude", "cl-1", "Check edge case", lambda *a: {"ok": True, "mode": "tmux"}, lambda *a: {"ok": True})
        ups = hooks.handle_hook("UserPromptSubmit", {"session_id": "cl-1", "cwd": str(self.repo), "prompt": "hi"}, agent="claude")
        self.assertEqual(ups["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("Check edge case", ups["hookSpecificOutput"]["additionalContext"])

        # PreToolUse when staged/ is empty: Edit/Write/NotebookEdit denied, protected paths denied, read-only Bash -> {}
        res_edit = hooks.handle_hook(
            "PreToolUse",
            {"session_id": "cl-1", "cwd": str(self.repo), "tool_name": "Edit", "tool_input": {"file_path": str(self.repo / "app.py")}},
            agent="claude",
        )
        self.assertEqual(res_edit["hookSpecificOutput"]["permissionDecision"], "deny")

        res_nb = hooks.handle_hook(
            "PreToolUse",
            {"session_id": "cl-1", "cwd": str(self.repo), "tool_name": "NotebookEdit", "tool_input": {"notebook_path": str(self.repo / ".claude" / "rules" / "munchkin.md")}},
            agent="claude",
        )
        self.assertEqual(res_nb["hookSpecificOutput"]["permissionDecision"], "deny")

        res_ro = hooks.handle_hook(
            "PreToolUse",
            {"session_id": "cl-1", "cwd": str(self.repo), "tool_name": "Bash", "tool_input": {"command": "git status"}},
            agent="claude",
        )
        self.assertEqual(res_ro, {})

        res_mut = hooks.handle_hook(
            "PreToolUse",
            {"session_id": "cl-1", "cwd": str(self.repo), "tool_name": "Bash", "tool_input": {"command": "pytest -q"}},
            agent="claude",
        )
        self.assertEqual(res_mut["hookSpecificOutput"]["permissionDecision"], "ask")

        # Direct Claude MCP tool injects agent/convo_id via updatedInput and gates mark_fixed/drop_issue/ask_agent
        res_mcp = hooks.handle_hook(
            "PreToolUse",
            {"session_id": "cl-1", "cwd": str(self.repo), "tool_name": "mcp__munchkin__munchkin_log_reply", "tool_input": {"issue_id": 0, "message": "Hi"}},
            agent="claude",
        )
        self.assertEqual(res_mcp["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertEqual(res_mcp["hookSpecificOutput"]["updatedInput"]["agent"], "claude")
        self.assertEqual(res_mcp["hookSpecificOutput"]["updatedInput"]["convo_id"], "cl-1")

        res_gate = hooks.handle_hook(
            "PreToolUse",
            {"session_id": "cl-1", "cwd": str(self.repo), "tool_name": "mcp__munchkin__munchkin_mark_fixed", "tool_input": {"issue_id": 0}},
            agent="claude",
        )
        self.assertEqual(res_gate["hookSpecificOutput"]["permissionDecision"], "ask")
        with mock.patch.dict(os.environ, {"MUNCHKIN_HEADLESS": "1"}):
            res_gate_hl = hooks.handle_hook(
                "PreToolUse",
                {"session_id": "cl-1", "cwd": str(self.repo), "tool_name": "mcp__munchkin__munchkin_mark_fixed", "tool_input": {"issue_id": 0}},
                agent="claude",
            )
        self.assertEqual(res_gate_hl["hookSpecificOutput"]["permissionDecision"], "deny")

        # Staging unlocks Edit/Write/MultiEdit -> pass-through {} (not allow!), PostToolUse records files_touched
        store.stage_issues(self.repo, [rec_c.id], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})
        res_unlocked = hooks.handle_hook(
            "PreToolUse",
            {"session_id": "cl-1", "cwd": str(self.repo), "tool_name": "MultiEdit", "tool_input": {"file_path": str(self.repo / "main.py")}},
            agent="claude",
        )
        self.assertEqual(res_unlocked, {})

        # Subagent PostToolUse (agent_id present) records files_touched without clobbering parent PID/run_state
        with mock.patch("munchkin.transport.detect_terminal_env", return_value={"terminal": "tmux", "window_id": "%99"}):
            hooks.handle_hook(
                "PostToolUse",
                {"session_id": "cl-1", "agent_id": "sub-1", "cwd": str(self.repo), "tool_name": "Write", "tool_input": {"file_path": str(self.repo / "main.py")}},
                agent="claude",
            )
        self.assertIn("main.py", store.get_issue(self.repo, rec_c.id).data["files_touched"])
        self.assertNotEqual(store.read_state(self.repo)["sessions"]["claude:cl-1"].get("window_id"), "%99")

        # Stop blocks with Claude schema until pending_updates cleared (and respects run_in_background)
        res_stop = hooks.handle_hook("Stop", {"session_id": "cl-1", "cwd": str(self.repo), "stop_hook_active": False}, agent="claude")
        self.assertEqual(res_stop["decision"], "block")
        self.assertIn("munchkin_update_staging", res_stop["reason"])

        hooks.handle_hook(
            "PostToolUse",
            {"session_id": "cl-1", "cwd": str(self.repo), "tool_name": "Bash", "tool_input": {"command": "sleep 5", "run_in_background": True}},
            agent="claude",
        )
        self.assertEqual(hooks.handle_hook("Stop", {"session_id": "cl-1", "cwd": str(self.repo)}, agent="claude"), {})

        # Headless preflight & dispatch for claude strips CLAUDECODE env and passes --resume / -- / prompt
        pf_cl = transport.preflight_target(self.repo, "claude", "cl-headless", {"sessions": {}})
        self.assertTrue(pf_cl["ok"])
        self.assertEqual(pf_cl["mode"], "headless")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_SESSION_ID": "stale", "MUNCHKIN_HEADLESS_SKIP_PERMISSIONS": "1"}), mock.patch(
            "munchkin.transport.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="Done", stderr="")
        ) as mrun:
            dp_cl = transport.dispatch_target(self.repo, "claude", "cl-headless", "-leading dash prompt", pf_cl, [])
        self.assertTrue(dp_cl["ok"])
        cmd_called = mrun.call_args.args[0]
        env_called = mrun.call_args.kwargs["env"]
        self.assertEqual(cmd_called[0], "claude")
        self.assertIn("--resume", cmd_called)
        self.assertIn("--permission-mode", cmd_called)
        self.assertIn("acceptEdits", cmd_called)
        self.assertIn("--dangerously-skip-permissions", cmd_called)
        self.assertEqual(cmd_called[-2:], ["--", "-leading dash prompt"])
        self.assertNotIn("CLAUDECODE", env_called)
        self.assertNotIn("CLAUDE_SESSION_ID", env_called)
        self.assertEqual(env_called["MUNCHKIN_HEADLESS"], "1")

    def test_outbound_dispatch_queue_on_busy_and_stop_flush(self):
        import fcntl

        store.register_session(
            self.repo, "claude", "cl-q1", pid=os.getpid(), terminal="tmux", window_id="%21", run_state="running"
        )
        r0 = store.create_issue(self.repo, "claude", "cl-q1", "First issue", "Sum0", "Fix0")
        r1 = store.create_issue(self.repo, "claude", "cl-q1", "Second issue", "Sum1", "Fix1")

        # 1. Busy controllable live pane preflights to mode="queued"; uncontrollable still refuses
        with mock.patch.object(transport.ADAPTERS["tmux"], "is_alive", return_value=True):
            pf_q = transport.preflight_target(self.repo, "claude", "cl-q1", store.read_state(self.repo))
        self.assertTrue(pf_q["ok"])
        self.assertEqual(pf_q["mode"], "queued")

        store.register_session(self.repo, "agy", "ag-unk", pid=os.getpid(), terminal="unknown", run_state="running")
        pf_unk = transport.preflight_target(self.repo, "agy", "ag-unk", store.read_state(self.repo))
        self.assertFalse(pf_unk["ok"])

        # 2. Enqueue stage, chat, and kick while busy
        with mock.patch.object(transport.ADAPTERS["tmux"], "is_alive", return_value=True):
            res_stage = store.stage_issues(self.repo, [r0.id], False, transport.preflight_target, transport.dispatch_target)
            res_chat = store.chat_issue(self.repo, r1.id, "Check edge case", transport.preflight_target, transport.dispatch_target)
            res_kick = store.kick_message(self.repo, "claude", "cl-q1", "Audit logging", transport.preflight_target, transport.dispatch_target)
        self.assertTrue(res_stage["ok"])
        self.assertEqual(res_stage["dispatched"][0]["mode"], "queued")
        self.assertTrue(res_chat["ok"])
        self.assertEqual(res_chat["mode"], "queued")
        self.assertTrue(res_kick["ok"])
        self.assertEqual(res_kick["mode"], "queued")

        st_mid = store.read_state(self.repo)
        self.assertEqual(len(st_mid["dispatch_queue"]["claude:cl-q1"]), 3)
        self.assertEqual(store.status_summary(self.repo)["queued_count"], 3)

        # 3. Stop hook STILL enforces already-delivered pending_updates (e.g. from pre-existing work),
        #    while exempting queued stage(#0)/chat(#1) until they are flushed!
        r_deliv = store.create_issue(self.repo, "claude", "cl-q1", "Delivered earlier", "S2", "F2")
        with store._locked_state(self.repo) as st:
            st["pending_updates"][str(r_deliv.id)] = True
        # Move r_deliv to staged manually so Stop sees an already-delivered staged obligation
        deliv_staged = r_deliv.path.parent.parent / "staged" / r_deliv.path.name
        deliv_staged.parent.mkdir(parents=True, exist_ok=True)
        r_deliv.path.replace(deliv_staged)

        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-501/default,1,0", "TMUX_PANE": "%21"}), mock.patch(
            "munchkin.transport.find_agent_pid", return_value=os.getpid()
        ), mock.patch("munchkin.hooks._spawn_queue_flush") as m_spawn:
            blk = hooks.handle_hook("Stop", {"session_id": "cl-q1", "cwd": str(self.repo)}, agent="claude")
            self.assertEqual(blk["decision"], "block")
            self.assertIn(f"issue_id={r_deliv.id}", blk["reason"])
            self.assertNotIn(f"issue_id={r0.id}", blk["reason"])
            self.assertNotIn(f"issue_id={r1.id}", blk["reason"])
            m_spawn.assert_not_called()

            # Once delivered update clears, Stop allows idle (exempting queued #0/#1) and spawns flush
            store.update_staging(self.repo, r_deliv.id, "Done", [])
            alw = hooks.handle_hook("Stop", {"session_id": "cl-q1", "cwd": str(self.repo)}, agent="claude")
            self.assertEqual(alw, {})
            m_spawn.assert_called_once_with(self.repo.resolve(), "claude", "cl-q1")

        # 4. flush_dispatch_queue respects pause, deferred-if-busy, re-prepends on error, and batches FIFO on success
        store.pause_env(self.repo, "cl-q1")
        self.assertEqual(transport.flush_dispatch_queue(self.repo, "claude", "cl-q1")["skipped"], "paused")
        store.resume_env(self.repo, "cl-q1")

        store.mark_session_running(self.repo, "claude", "cl-q1", run_state="running")
        with mock.patch.object(transport.ADAPTERS["tmux"], "is_alive", return_value=True):
            self.assertTrue(transport.flush_dispatch_queue(self.repo, "claude", "cl-q1")["deferred"])

        store.mark_session_running(self.repo, "claude", "cl-q1", run_state="idle")
        with mock.patch.object(transport.ADAPTERS["tmux"], "is_alive", return_value=True), mock.patch.object(
            transport.ADAPTERS["tmux"], "send", return_value={"ok": False, "error": "tmux hiccup"}
        ):
            fail_fl = transport.flush_dispatch_queue(self.repo, "claude", "cl-q1")
        self.assertFalse(fail_fl["ok"])
        self.assertEqual(len(store.read_state(self.repo)["dispatch_queue"]["claude:cl-q1"]), 3)
        self.assertEqual(store.read_state(self.repo)["sessions"]["claude:cl-q1"]["run_state"], "idle")

        sent_prompts: list[str] = []
        with mock.patch.object(transport.ADAPTERS["tmux"], "is_alive", return_value=True), mock.patch.object(
            transport.ADAPTERS["tmux"],
            "send",
            side_effect=lambda sess, text: (sent_prompts.append(text) or {"ok": True, "mode": "live"}),
        ):
            ok_fl = transport.flush_dispatch_queue(self.repo, "claude", "cl-q1")
        self.assertTrue(ok_fl["ok"])
        self.assertEqual(ok_fl["flushed"], 3)
        self.assertEqual(len(sent_prompts), 1)
        self.assertIn("Queued Request 1/3", sent_prompts[0])
        self.assertIn("Check edge case", sent_prompts[0])
        self.assertIn("Audit logging", sent_prompts[0])
        self.assertFalse(store.read_state(self.repo)["dispatch_queue"])
        self.assertEqual(store.read_state(self.repo)["sessions"]["claude:cl-q1"]["run_state"], "running")

        # 5. Headless busy race (BlockingIOError) queues cleanly and headless completion drains queued follow-ups
        lock_path = transport._headless_lock_path(self.repo, "claude", "cl-hlq")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(transport.preflight_target(self.repo, "claude", "cl-hlq", {"sessions": {}})["mode"], "queued")
            race_res = transport.dispatch_target(self.repo, "claude", "cl-hlq", "queued via race", {"ok": True, "mode": "headless"}, [])
            self.assertEqual(race_res["mode"], "queued")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        hl_prompts: list[str] = []

        def fake_headless(cmd, **kwargs):
            hl_prompts.append(cmd[-1])
            if len(hl_prompts) == 1:
                store.enqueue_dispatch(self.repo, "claude", "cl-hlq", "Arrived mid-run", kind="chat")
            return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

        with mock.patch("munchkin.transport.subprocess.run", side_effect=fake_headless):
            dp_drain = transport.dispatch_target(self.repo, "claude", "cl-hlq", "Trigger run", {"ok": True, "mode": "headless"}, [])
        self.assertTrue(dp_drain["ok"])
        self.assertEqual(len(hl_prompts), 2)
        self.assertIn("queued via race", hl_prompts[0])
        self.assertIn("Trigger run", hl_prompts[0])
        self.assertEqual(hl_prompts[1], "Arrived mid-run")


if __name__ == "__main__":
    unittest.main()
