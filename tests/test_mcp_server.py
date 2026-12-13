import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
