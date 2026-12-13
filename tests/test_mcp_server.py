import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from munchkin import store


class TestMCPServerSubprocess(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        subprocess.run(["git", "init", str(self.repo)], check=True, capture_output=True)
        self.munchkin_root = Path(__file__).resolve().parents[1]
        store.init_env(self.repo, self.munchkin_root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_mcp_stdio_roundtrip(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.munchkin_root / "python")
        env["ANTIGRAVITY_CONVERSATION_ID"] = "c-mcp-1"

        proc = subprocess.Popen(
            [sys.executable, "-m", "munchkin.cli", "mcp", "--repo", str(self.repo)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin and proc.stdout

        def rpc(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            if "id" not in msg:
                return None
            return json.loads(proc.stdout.readline())

        init_resp = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "munchkin")
        rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})

        tools_resp = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertIn("munchkin_create_issue", tool_names)
        self.assertIn("munchkin_search_issues", tool_names)
        self.assertIn("munchkin_ask_agent", tool_names)

        create_resp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "munchkin_create_issue",
                    "arguments": {
                        "title": "Fix leak",
                        "issue_summary": "Memory leak in worker",
                        "proposed_fix": "Close buffer handle",
                    },
                },
            }
        )
        created = json.loads(create_resp["result"]["content"][0]["text"])
        self.assertTrue(created["ok"])
        self.assertEqual(created["issue"]["id"], 0)

        search_resp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "munchkin_search_issues", "arguments": {"query": "worker"}},
            }
        )
        found = json.loads(search_resp["result"]["content"][0]["text"])
        self.assertEqual(len(found["issues"]), 1)
        self.assertEqual(found["issues"][0]["id"], 0)

        # Batch update_staging across two staged issues + drop_issue via MCP
        c2_resp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "munchkin_create_issue",
                    "arguments": {"title": "Umbrella", "issue_summary": "S2", "proposed_fix": "F2"},
                },
            }
        )
        self.assertTrue(json.loads(c2_resp["result"]["content"][0]["text"])["ok"])
        store.stage_issues(self.repo, [0, 1], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})

        batch_resp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "munchkin_update_staging",
                    "arguments": {
                        "updates": [
                            {"issue_id": 0, "staging": "Fixed #0", "files_touched": ["a.py"]},
                            {"issue_id": 1, "staging": "Updated #1", "files_touched": ["b.py"]},
                        ]
                    },
                },
            }
        )
        batch_data = json.loads(batch_resp["result"]["content"][0]["text"])
        self.assertTrue(batch_data["ok"])
        self.assertEqual(len(batch_data["issues"]), 2)
        self.assertEqual(store.read_state(self.repo)["pending_updates"], {})

        drop_resp = rpc(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "munchkin_drop_issue",
                    "arguments": {"issue_id": 1, "reason": "Split into subtasks"},
                },
            }
        )
        drop_data = json.loads(drop_resp["result"]["content"][0]["text"])
        self.assertTrue(drop_data["ok"])
        self.assertEqual(drop_data["dropped"][0]["id"], 1)
        self.assertEqual([r.id for r in store.scan_issues(self.repo)], [0])

        proc.stdin.close()
        rc = proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()
        self.assertEqual(rc, 0)

    def test_mcp_hot_reload_and_hard_restart(self):
        with tempfile.TemporaryDirectory() as mod_tmp:
            plug_copy = Path(mod_tmp) / "munchkin_copy"
            shutil.copytree(self.munchkin_root / "python", plug_copy / "python")
            raw_repo = Path(mod_tmp) / "late_repo"
            raw_repo.mkdir()
            subprocess.run(["git", "init", str(raw_repo)], check=True, capture_output=True)

            env = dict(os.environ)
            env["PYTHONPATH"] = str(plug_copy / "python")
            env["ANTIGRAVITY_CONVERSATION_ID"] = "c-mcp-reload"

            # Start MCP server BEFORE init_env to verify late PID self-registration
            proc = subprocess.Popen(
                [sys.executable, "-m", "munchkin.cli", "mcp", "--repo", str(raw_repo)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                env=env,
            )
            assert proc.stdin and proc.stdout and proc.stderr
            out_fd = proc.stdout.fileno()
            out_buf = bytearray()
            try:
                def send_lines(*msgs: dict) -> None:
                    payload = "".join(json.dumps(m) + "\n" for m in msgs).encode("utf-8")
                    proc.stdin.write(payload)
                    proc.stdin.flush()

                def read_line_timeout(timeout: float = 3.0) -> str:
                    deadline = time.time() + timeout
                    while b"\n" not in out_buf:
                        remaining = deadline - time.time()
                        self.assertGreater(remaining, 0.0, f"Timed out waiting for MCP server stdout after {timeout}s")
                        ready, _, _ = select.select([out_fd], [], [], remaining)
                        self.assertTrue(bool(ready), f"Timed out waiting for MCP server stdout after {timeout}s")
                        chunk = os.read(out_fd, 65536)
                        if chunk == b"":
                            err_txt = proc.stderr.read().decode("utf-8", errors="replace")
                            self.fail(f"MCP server exited prematurely (stderr={err_txt})")
                        out_buf.extend(chunk)
                    line_bytes, _, rest = out_buf.partition(b"\n")
                    out_buf[:] = rest
                    return line_bytes.decode("utf-8")

                # Pipelined/buffered batch of 2 messages in a single write must NOT hang in select()
                send_lines(
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
                )
                init_resp = json.loads(read_line_timeout())
                self.assertTrue(init_resp["result"]["capabilities"]["tools"]["listChanged"])
                self.assertEqual(init_resp["result"]["serverInfo"]["version"], "0.1.0")
                ping_resp = json.loads(read_line_timeout())
                self.assertEqual(ping_resp["id"], 2)

                # Pipelined notification + tools/list
                send_lines(
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                )
                tools_pre = json.loads(read_line_timeout())
                self.assertIn("munchkin_log_reply", {t["name"] for t in tools_pre["result"]["tools"]})

                # Now initialize repo AFTER MCP server started, wait for late PID self-registration
                store.init_env(raw_repo, plug_copy)
                deadline = time.time() + 3.0
                while time.time() < deadline:
                    if proc.pid in (store.read_state(raw_repo).get("mcp_pids") or []):
                        break
                    time.sleep(0.05)
                self.assertIn(proc.pid, store.read_state(raw_repo)["mcp_pids"])

                # Mutate mcp_server.py on disk and bump mtime forward so Python reloads bytecode cleanly
                mcp_file = plug_copy / "python" / "munchkin" / "mcp_server.py"
                mcp_file.write_text(
                    mcp_file.read_text(encoding="utf-8").replace('"version": "0.1.0"', '"version": "0.9.9-reloaded"'),
                    encoding="utf-8",
                )
                future_ts = time.time() + 5.0
                os.utime(mcp_file, (future_ts, future_ts))

                # Run REAL CLI `restart` subprocess (not just in-process store call)
                cli_rel = subprocess.run(
                    [sys.executable, "-m", "munchkin.cli", "restart", "--repo", str(raw_repo)],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=5,
                )
                self.assertEqual(cli_rel.returncode, 0, cli_rel.stderr)
                res_rel = json.loads(cli_rel.stdout)
                self.assertEqual(res_rel["mode"], "reload")
                self.assertIn(proc.pid, res_rel["signaled_pids"])

                notif = json.loads(read_line_timeout())
                self.assertEqual(notif["method"], "notifications/tools/list_changed")

                # Same stdio pipe remains alive, runs RELOADED code, and serves pipelined calls + errors
                send_lines(
                    {"jsonrpc": "2.0", "id": 4, "method": "initialize", "params": {}},
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "munchkin_create_issue",
                            "arguments": {
                                "title": "Reloaded create",
                                "issue_summary": "Summary",
                                "proposed_fix": "Fix",
                                "user_message": "Original user prompt",
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "munchkin_log_reply",
                            "arguments": {"issue_id": 0, "message": "Logged post-reload"},
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {"name": "munchkin_get_issue", "arguments": {"issue_id": 999}},
                    },
                )

                r_init2 = json.loads(read_line_timeout())
                self.assertEqual(r_init2["result"]["serverInfo"]["version"], "0.9.9-reloaded")

                r_create = json.loads(read_line_timeout())
                self.assertFalse(r_create["result"]["isError"])
                self.assertEqual(json.loads(r_create["result"]["content"][0]["text"])["issue"]["id"], 0)

                r_reply = json.loads(read_line_timeout())
                self.assertFalse(r_reply["result"]["isError"])
                hist = json.loads(r_reply["result"]["content"][0]["text"])["history"]
                self.assertEqual(len(hist), 3)

                r_err = json.loads(read_line_timeout())
                self.assertTrue(r_err["result"]["isError"])

                # Hard restart via REAL CLI `--hard` sends SIGTERM and clears mcp_pids
                cli_hard = subprocess.run(
                    [sys.executable, "-m", "munchkin.cli", "restart", "--hard", "--repo", str(raw_repo)],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=5,
                )
                self.assertEqual(cli_hard.returncode, 0, cli_hard.stderr)
                res_hard = json.loads(cli_hard.stdout)
                self.assertEqual(res_hard["mode"], "hard")
                self.assertIn(proc.pid, res_hard["signaled_pids"])
                self.assertEqual(store.read_state(raw_repo)["mcp_pids"], [])
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdin.close()
                proc.stdout.close()
                proc.stderr.close()

    def test_discover_mcp_pids_uses_untruncated_ps_and_hard_kills_untracked(self):
        with tempfile.TemporaryDirectory() as td:
            spaced_repo = Path(td) / "repo with spaces"
            other_repo = Path(td) / "other repo"
            spaced_repo.mkdir()
            other_repo.mkdir()
            subprocess.run(["git", "init", str(spaced_repo)], check=True, capture_output=True)
            store.init_env(spaced_repo, self.munchkin_root)

            long_py = "/opt/homebrew/Cellar/python@3.15/3.15.2/Frameworks/Python.framework/Versions/3.15/Resources/Python.app/Contents/MacOS/Python"
            ps_output = "\n".join(
                [
                    f"  41001 {long_py} -m munchkin.cli mcp --repo {spaced_repo}",
                    f"  41002 {long_py} -m munchkin.cli mcp --repo={spaced_repo}",
                    f"  41003 {long_py} -m munchkin.cli mcp --repo {other_repo}",
                    f"  41004 {long_py} -m munchkin.cli status --repo {spaced_repo}",
                    f"  {os.getpid()} {long_py} -m munchkin.cli mcp --repo {spaced_repo}",
                ]
            )
            fake_ps = mock.Mock(returncode=0, stdout=ps_output)
            real_subproc_run = subprocess.run

            def selective_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "ps":
                    return fake_ps
                return real_subproc_run(cmd, *args, **kwargs)

            with mock.patch.object(store.subprocess, "run", side_effect=selective_run) as m_run:
                pids = store._discover_mcp_pids(spaced_repo)
                self.assertEqual(pids, [41001, 41002])
                called_args = m_run.call_args[0][0]
                self.assertIn("-axww", called_args)

            kills: list[tuple[int, int]] = []
            with (
                mock.patch.object(store.subprocess, "run", side_effect=selective_run),
                mock.patch.object(store, "_pid_alive", return_value=True),
                mock.patch.object(store.os, "kill", side_effect=lambda p, s: kills.append((p, s))),
            ):
                res_rel = store.restart_env(spaced_repo, self.munchkin_root, hard=False)
                self.assertEqual(res_rel["signaled_pids"], [])
                self.assertEqual(res_rel["untracked_pids"], [41001, 41002])
                self.assertEqual(kills, [])

                res_hard = store.restart_env(spaced_repo, self.munchkin_root, hard=True)
                self.assertEqual(res_hard["mode"], "hard")
                self.assertEqual(res_hard["signaled_pids"], [41001, 41002])
                self.assertEqual(kills, [(41001, signal.SIGTERM), (41002, signal.SIGTERM)])


if __name__ == "__main__":
    unittest.main()
