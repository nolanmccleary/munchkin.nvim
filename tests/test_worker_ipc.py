"""Subprocess NDJSON IPC tests for `python3 -m munchkin.cli --worker`."""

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


class TestWorkerIPC(unittest.TestCase):
    def _spawn_worker(self, cwd: str) -> subprocess.Popen[bytes]:
        env = dict(os.environ)
        py_path = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = PYTHON_DIR if not py_path else PYTHON_DIR + os.pathsep + py_path
        return subprocess.Popen(
            [sys.executable, "-m", "munchkin.cli", "--worker"],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

    def _send(self, proc: subprocess.Popen[bytes], payload: bytes) -> dict:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(payload)
        proc.stdin.flush()
        raw_line = proc.stdout.readline()
        self.assertTrue(raw_line, "Worker closed stdout unexpectedly")
        return json.loads(raw_line.decode("utf-8"))

    def test_worker_sequential_commands_errors_and_eof(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)

            with self._spawn_worker(str(repo)) as proc:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                try:
                    # 1. Sequential valid commands
                    res = self._send(proc, json.dumps({"args": ["init", "--repo", str(repo)]}).encode("utf-8") + b"\n")
                    self.assertEqual(res["code"], 0)
                    self.assertTrue(res["data"]["ok"])

                    res = self._send(proc, json.dumps({"args": ["status", "--repo", str(repo)]}).encode("utf-8") + b"\n")
                    self.assertEqual(res["code"], 0)
                    self.assertTrue(res["data"]["initialized"])

                    res = self._send(proc, json.dumps({"args": ["list", "--repo", str(repo)], "cwd": str(repo)}).encode("utf-8") + b"\n")
                    self.assertEqual(res["code"], 0)
                    self.assertEqual(res["data"]["issues"], [])

                    # 2. Malformed JSON, non-dict JSON, invalid args field, invalid UTF-8
                    res = self._send(proc, b"{bad json\n")
                    self.assertEqual(res["code"], 1)
                    self.assertFalse(res["data"]["ok"])

                    for bad in (b"[]\n", b"123\n", b"null\n", b'"str"\n'):
                        res = self._send(proc, bad)
                        self.assertEqual(res["code"], 1)
                        self.assertFalse(res["data"]["ok"])

                    res = self._send(proc, json.dumps({"args": "status"}).encode("utf-8") + b"\n")
                    self.assertEqual(res["code"], 1)

                    res = self._send(proc, b'{"args":["status"]}\xff\n')
                    self.assertEqual(res["code"], 1)
                    self.assertFalse(res["data"]["ok"])

                    # 3. argparse SystemExit (code=2, including `reopen -all` not rewritten) and MunchkinError (`reopen 999`, code=1)
                    res = self._send(proc, json.dumps({"args": ["nonexistent_subcommand"]}).encode("utf-8") + b"\n")
                    self.assertEqual(res["code"], 2)
                    self.assertFalse(res["data"]["ok"])

                    res = self._send(proc, json.dumps({"args": ["reopen", "--repo", str(repo), "-all"]}).encode("utf-8") + b"\n")
                    self.assertEqual(res["code"], 2)
                    self.assertFalse(res["data"]["ok"])

                    res = self._send(proc, json.dumps({"args": ["reopen", "--repo", str(repo), "999"]}).encode("utf-8") + b"\n")
                    self.assertEqual(res["code"], 1)
                    self.assertFalse(res["data"]["ok"])

                    # 4. Forbidden subcommands & payload-missing guards (must not block on stdin)
                    for args in (["hook", "Stop"], ["mcp"]):
                        res = self._send(proc, json.dumps({"args": args}).encode("utf-8") + b"\n")
                        self.assertEqual(res["code"], 1)
                        self.assertIn("not supported", res["data"]["error"])

                    for args in (["apply", "--repo", str(repo)], ["assess", "record", "--repo", str(repo)]):
                        res = self._send(proc, json.dumps({"args": args}).encode("utf-8") + b"\n")
                        self.assertEqual(res["code"], 1)
                        self.assertIn("--payload", res["data"]["error"])

                    # 5. Randomized NDJSON fuzz burst followed by valid command + clean EOF
                    rng = random.Random(2026)
                    garbage_inputs = [
                        b"   \n",  # whitespace-only skipped by worker? Wait: empty stripped lines are skipped, send valid JSON checks
                        b'{"args": [1, 2]}\n',
                        b'{"args": [], "cwd": 123}\n',
                        b'{"args": ["status", "--bad-flag"]}\n',
                        b'{"unexpected": true}\n',
                    ]
                    for _ in range(25):
                        line = rng.choice(garbage_inputs[1:])
                        res = self._send(proc, line)
                        self.assertIn(res["code"], (1, 2))
                        self.assertFalse(res["data"]["ok"])

                    # Blank line should be ignored cleanly before EOF
                    proc.stdin.write(b"\n")
                    res = self._send(proc, json.dumps({"args": ["status", "--repo", str(repo)]}).encode("utf-8") + b"\n")
                    self.assertEqual(res["code"], 0)
                    self.assertTrue(res["data"]["initialized"])

                    proc.stdin.close()
                    rc = proc.wait(timeout=10)
                    self.assertEqual(rc, 0)
                finally:
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None and not pipe.closed:
                            pipe.close()
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
