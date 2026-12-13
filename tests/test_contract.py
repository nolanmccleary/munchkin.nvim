"""Deterministic core-to-test, cross-boundary, CLI/MCP/hook/doc parity interlocks."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TESTS_DIR)
PYTHON_DIR = os.path.join(REPO_ROOT, "python")

for _p in (TESTS_DIR, PYTHON_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from munchkin import cli, hooks, mcp_server, plugin_gen, store, transport  # noqa: E402
import test_fuzz  # noqa: E402


def _read(rel_path: str) -> str:
    with open(os.path.join(REPO_ROOT, rel_path), "r", encoding="utf-8") as fh:
        return fh.read()


def _run_cli(args: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(args)
    return rc, json.loads(buf.getvalue().strip())


class TestContractInterlocks(unittest.TestCase):
    def test_cli_subcommands_parity_and_probes(self):
        # 1. Every subcommand invoked from lua/munchkin/commands.lua exists in CLI_SUBCOMMANDS
        cmds_lua = _read("lua/munchkin/commands.lua")
        lua_cli_calls = set(re.findall(r'cli\.run_(?:sync|async)\(\{\s*"([a-z]+)"', cmds_lua))
        self.assertTrue(len(lua_cli_calls) > 0)
        for sub in lua_cli_calls:
            self.assertIn(sub, cli.CLI_SUBCOMMANDS, f"Lua calls unknown CLI subcommand '{sub}'")

        # 2. Every subcommand in CLI_SUBCOMMANDS is actively probed
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)

            rc, res = _run_cli(["init", "--repo", str(repo)])
            self.assertEqual(rc, 0)
            self.assertTrue(res["ok"])

            rc, res = _run_cli(["pause", "--repo", str(repo)])
            self.assertEqual(rc, 0)
            self.assertTrue(res["paused"])

            rc, res = _run_cli(["resume", "--repo", str(repo)])
            self.assertEqual(rc, 0)
            self.assertFalse(res["paused"])

            rc, res = _run_cli(["create", "--repo", str(repo), "--convo", "c1", "--title", "Probe", "--summary", "S", "--fix", "F"])
            self.assertEqual(rc, 0)
            self.assertEqual(res["issue"]["id"], 0)

            rc, res = _run_cli(["list", "--repo", str(repo)])
            self.assertEqual(rc, 0)
            self.assertEqual(len(res["issues"]), 1)

            rc, res = _run_cli(["status", "--repo", str(repo)])
            self.assertEqual(rc, 0)
            self.assertTrue(res["initialized"])

            orig_pf, orig_dp = transport.preflight_target, transport.dispatch_target
            transport.preflight_target = lambda *a: {"ok": True, "mode": "headless"}
            transport.dispatch_target = lambda *a: {"ok": True, "mode": "headless"}
            try:
                rc, res = _run_cli(["stage", "--repo", str(repo), "0"])
                self.assertEqual(rc, 0)

                rc, res = _run_cli(["process", "--repo", str(repo), "-all"])
                self.assertEqual(rc, 0)

                rc, res = _run_cli([
                    "kick", "--repo", str(repo), "--agent", "agy", "--convo", "c1",
                    "--message", "Probe ad-hoc issue kick",
                ])
                self.assertEqual(rc, 0)

                rc, res = _run_cli([
                    "chat", "--repo", str(repo), "--id", "0",
                    "--message", "Probe issue convo message",
                ])
                self.assertEqual(rc, 0)
            finally:
                transport.preflight_target = orig_pf
                transport.dispatch_target = orig_dp

            rc, res = _run_cli(["transfer", "--repo", str(repo), "0", "claude", "cl-1"])
            self.assertEqual(rc, 0)

            rc, res = _run_cli(["approve", "--repo", str(repo), "0"])
            self.assertEqual(rc, 0)

            rc, res = _run_cli(["reopen", "--repo", str(repo), "0"])
            self.assertEqual(rc, 0)

            rc, res = _run_cli(["apply", "--repo", str(repo), "--payload", json.dumps({"drop": [0]})])
            self.assertEqual(rc, 0)

            # hook subcommand
            old_stdin = sys.stdin
            try:
                sys.stdin = io.StringIO(json.dumps({"workspacePaths": [str(repo)], "conversationId": "c1"}))
                rc, res = _run_cli(["hook", "SessionStart"])
                self.assertEqual(rc, 0)
            finally:
                sys.stdin = old_stdin

            # mcp subcommand (EOF immediately exits 0)
            old_stdin = sys.stdin
            try:
                sys.stdin = io.StringIO("")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli.main(["mcp", "--repo", str(repo)])
                self.assertEqual(rc, 0)
            finally:
                sys.stdin = old_stdin

            rc, res = _run_cli(["restart", "--repo", str(repo)])
            self.assertEqual(rc, 0)
            self.assertEqual(res["mode"], "reload")

            rc, res = _run_cli(["clear", "--repo", str(repo)])
            self.assertEqual(rc, 0)

        probed = {
            "init", "restart", "pause", "resume", "clear", "status", "list", "create",
            "stage", "process", "approve", "reopen", "transfer", "apply", "kick", "chat", "hook", "mcp",
        }
        self.assertEqual(set(cli.CLI_SUBCOMMANDS), probed)

    def test_mcp_tools_fuzz_and_doc_parity(self):
        tool_names = [t["name"] for t in mcp_server.TOOLS]
        self.assertEqual(len(tool_names), len(set(tool_names)))
        self.assertEqual(set(tool_names), set(test_fuzz.FUZZED_MCP_TOOLS))

        proto = _read("PROTOCOL.md")
        readme = _read("README.md")
        helpdoc = _read("doc/munchkin.txt")
        for name in tool_names:
            self.assertIn(name, proto, f"MCP tool {name} missing from PROTOCOL.md")
            self.assertIn(name, readme, f"MCP tool {name} missing from README.md")
            self.assertIn(name, helpdoc, f"MCP tool {name} missing from doc/munchkin.txt")

    def test_hook_events_plugin_gen_and_fuzz_parity(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            plugin_gen.install_agy_plugin(repo, Path(REPO_ROOT))
            hooks_json = json.loads((repo / ".agents" / "plugins" / "munchkin" / "hooks.json").read_text(encoding="utf-8"))
            gen_events = set(hooks_json["munchkin"].keys())

        self.assertEqual(gen_events, set(hooks.HOOK_EVENTS))
        self.assertEqual(set(hooks.HOOK_EVENTS), set(test_fuzz.FUZZED_HOOK_EVENTS))

        readme = _read("README.md")
        helpdoc = _read("doc/munchkin.txt")
        for ev in hooks.HOOK_EVENTS:
            self.assertIn(ev, readme, f"Hook event {ev} missing from README.md")
            self.assertIn(ev, helpdoc, f"Hook event {ev} missing from doc/munchkin.txt")

    def test_commands_and_config_doc_parity_and_no_lowercase_leaks(self):
        cmds_lua = _read("lua/munchkin/commands.lua")
        all_cmds = re.findall(r'nvim_create_user_command\("([^"]+)"', cmds_lua)
        self.assertTrue(len(all_cmds) > 0)
        for cmd in all_cmds:
            self.assertRegex(cmd, r"^Munchkin[A-Z][A-Za-z]+$", f"Non-conforming or lowercase user command: {cmd}")

        cfg_lua = _read("lua/munchkin/config.lua")
        m_def = re.search(r"M\.defaults\s*=\s*\{(.*?)\n\}", cfg_lua, re.DOTALL)
        self.assertIsNotNone(m_def)
        cfg_keys = re.findall(r"^\s*([A-Za-z0-9_]+)\s*=", m_def.group(1), re.MULTILINE)
        self.assertTrue(len(cfg_keys) > 0)

        readme = _read("README.md")
        helpdoc = _read("doc/munchkin.txt")
        for cmd in all_cmds:
            self.assertIn(f":{cmd}", readme, f":{cmd} missing from README.md")
            self.assertIn(f":{cmd}", helpdoc, f":{cmd} missing from doc/munchkin.txt")
        for key in cfg_keys:
            self.assertIn(key, readme, f"Config key '{key}' missing from README.md")
            self.assertIn(key, helpdoc, f"Config key '{key}' missing from doc/munchkin.txt")

    def test_terminal_adapters_contract(self):
        for name, adapter in transport.ADAPTERS.items():
            self.assertEqual(adapter.name, name)
            self.assertIsInstance(adapter, transport.TerminalAdapter)
            # Missing window_id must return False safely without raising
            self.assertFalse(adapter.is_alive({"agent": "agy"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
