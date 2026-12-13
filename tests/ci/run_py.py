#!/usr/bin/env python3
"""Python unit, fuzz, and contract runner with scoped warning enforcement and --audit scorecard."""

from __future__ import annotations

import argparse
import ast
import glob
import os
import re
import sys
import trace
import unittest
import warnings

TESTS_CI_DIR = os.path.dirname(os.path.abspath(__file__))
TESTS_DIR = os.path.dirname(TESTS_CI_DIR)
REPO_ROOT = os.path.dirname(TESTS_DIR)
PYTHON_DIR = os.path.join(REPO_ROOT, "python")

for _p in (TESTS_DIR, PYTHON_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _configure_warnings() -> None:
    warnings.simplefilter("default")
    warnings.filterwarnings("error", category=SyntaxWarning)
    mod_pat = r"^(?:munchkin(?:\..*)?|test_.*)"
    warnings.filterwarnings("error", category=DeprecationWarning, module=mod_pat)
    warnings.filterwarnings("error", category=ResourceWarning, module=mod_pat)


def _run_suite() -> unittest.TestResult:
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=TESTS_DIR, pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2)
    return runner.run(suite)


def _count_executable_lines(path: str) -> set[int]:
    with open(path, "r", encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=path)
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt) and hasattr(node, "lineno"):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue
            lines.add(node.lineno)
    return lines


def _print_audit_scorecard(py_counts: dict[tuple[str, int], int] | None) -> None:
    from munchkin import cli, hooks, mcp_server, transport  # noqa: E402
    import test_fuzz  # noqa: E402

    def _read(rel: str) -> str:
        with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as fh:
            return fh.read()

    cmds_src = _read("lua/munchkin/commands.lua")
    cfg_src = _read("lua/munchkin/config.lua")

    live_cmds = set(re.findall(r'nvim_create_user_command\("(Munchkin[A-Za-z]+)"', cmds_src))
    def_block = re.search(r"M\.defaults\s*=\s*\{(.*?)\n\}", cfg_src, re.DOTALL)
    leaf_count = len([ln for ln in def_block.group(1).splitlines() if "=" in ln and not ln.strip().startswith("--")]) if def_block else 0
    lua_suites = sorted(glob.glob(os.path.join(TESTS_DIR, "nvim", "test_*.lua")))

    print("\n== Surface Scorecard (--audit) ==")
    print(f"  User Commands (:Munchkin*): {len(live_cmds)} (interlocked across commands.lua, README, doc/munchkin.txt)")
    print(f"  Config Leaf Keys          : {leaf_count} (interlocked across config.lua, init.lua defaults, README, doc/munchkin.txt)")
    print(f"  CLI Subcommands           : {len(cli.CLI_SUBCOMMANDS)}")
    print(f"  MCP Tools                 : {len(mcp_server.TOOLS)} (fuzz={len(test_fuzz.FUZZED_MCP_TOOLS)})")
    print(f"  Hook Events               : {len(hooks.HOOK_EVENTS)} (fuzz={len(test_fuzz.FUZZED_HOOK_EVENTS)})")
    print(f"  Terminal Adapters         : {len(transport.ADAPTERS)}")
    print(f"  Lua Test Modules          : {len(lua_suites)} domain files")

    if py_counts is not None:
        print("\n== Python Line Coverage (--audit) ==")
        tot_hit, tot_exec = 0, 0
        for fp in sorted(glob.glob(os.path.join(PYTHON_DIR, "munchkin", "*.py"))):
            norm = os.path.abspath(fp)
            exec_lines = _count_executable_lines(norm)
            hit_lines = {ln for (f, ln), cnt in py_counts.items() if cnt > 0 and os.path.abspath(f) == norm and ln in exec_lines}
            nh, ne = len(hit_lines), len(exec_lines)
            tot_hit += nh
            tot_exec += ne
            pct = (nh * 100.0 / ne) if ne else 100.0
            print(f"  {os.path.basename(fp):<24s} {nh:4d} / {ne:4d} ({pct:5.1f}%)")
        tot_pct = (tot_hit * 100.0 / tot_exec) if tot_exec else 100.0
        print(f"  TOTAL                    {tot_hit:4d} / {tot_exec:4d} ({tot_pct:5.1f}%)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Python tests for munchkin")
    parser.add_argument("--audit", action="store_true", help="Print surface scorecard and Python trace line coverage")
    args = parser.parse_args()

    _configure_warnings()
    os.chdir(REPO_ROOT)

    py_counts: dict[tuple[str, int], int] | None = None
    if args.audit:
        tracer = trace.Trace(count=True, trace=False, ignoredirs=[sys.prefix, sys.exec_prefix])
        result = tracer.runfunc(_run_suite)
        py_counts = tracer.results().counts
    else:
        result = _run_suite()

    if len(result.skipped) > 0:
        print(f"ERROR: {len(result.skipped)} Python test(s) were skipped; zero skips allowed.", file=sys.stderr)
        return 1
    if not result.wasSuccessful():
        return 1

    if args.audit:
        _print_audit_scorecard(py_counts)
    print("PYTHON_SUITE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
