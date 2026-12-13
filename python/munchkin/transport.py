"""Pluggable terminal transport adapters and 3-branch dispatch matrix."""

from __future__ import annotations

import json
import os
import subprocess
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from .store import IssueRecord, munchkin_dir, session_key

AGENT_PROC_NAMES = {
    "agy": ("agy", "antigravity"),
    "claude": ("claude",),
    "codex": ("codex",),
}


def detect_terminal_env(env: dict[str, str] | None = None) -> dict[str, str | None]:
    """Detect hosting terminal with priority: tmux > kitty > wezterm > unknown."""
    e = env if env is not None else os.environ
    if e.get("TMUX") and e.get("TMUX_PANE"):
        socket_path = e["TMUX"].split(",", 1)[0]
        return {
            "terminal": "tmux",
            "window_id": e["TMUX_PANE"],
            "tmux_socket": socket_path,
            "listen_on": None,
        }
    if e.get("KITTY_WINDOW_ID"):
        return {
            "terminal": "kitty",
            "window_id": e["KITTY_WINDOW_ID"],
            "tmux_socket": None,
            "listen_on": e.get("KITTY_LISTEN_ON"),
        }
    if e.get("WEZTERM_PANE"):
        return {
            "terminal": "wezterm",
            "window_id": e["WEZTERM_PANE"],
            "tmux_socket": None,
            "listen_on": None,
        }
    return {
        "terminal": "unknown",
        "window_id": None,
        "tmux_socket": None,
        "listen_on": None,
    }


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_process_table() -> dict[int, tuple[int, str]]:
    """Return {pid: (ppid, comm)} from `ps`."""
    try:
        proc = subprocess.run(
            ["ps", "-e", "-o", "pid=,ppid=,comm="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except OSError:
        return {}
    table: dict[int, tuple[int, str]] = {}
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        table[pid] = (ppid, parts[2])
    return table


def find_agent_pid(agent: str = "agy", start_pid: int | None = None) -> int | None:
    """Walk ancestor processes from start_pid to find the hosting agent binary PID."""
    table = _read_process_table()
    if not table:
        return None
    needles = AGENT_PROC_NAMES.get(agent, (agent,))
    cur = start_pid or os.getpid()
    seen: set[int] = set()
    while cur and cur not in seen and cur in table:
        seen.add(cur)
        ppid, comm = table[cur]
        low = comm.lower()
        if any(n in low for n in needles):
            return cur
        cur = ppid
    return None


def _is_descendant(child_pid: int, ancestor_pid: int, table: dict[int, tuple[int, str]]) -> bool:
    cur = child_pid
    seen: set[int] = set()
    while cur and cur not in seen and cur in table:
        if cur == ancestor_pid:
            return True
        seen.add(cur)
        cur = table[cur][0]
    return False


class TerminalAdapter(ABC):
    name: str

    @abstractmethod
    def is_alive(self, session: dict[str, Any]) -> bool:
        """Verify the target pane exists and is actively running the agent (not bare shell)."""

    @abstractmethod
    def send(self, session: dict[str, Any], text: str) -> dict[str, Any]:
        """Inject prompt text via bracketed paste + delayed Enter."""


class TmuxAdapter(TerminalAdapter):
    name = "tmux"

    def _base_cmd(self, session: dict[str, Any]) -> list[str]:
        cmd = ["tmux"]
        sock = session.get("tmux_socket")
        if sock:
            cmd.extend(["-S", str(sock)])
        return cmd

    def is_alive(self, session: dict[str, Any]) -> bool:
        pane_id = session.get("window_id")
        if not pane_id:
            return False
        try:
            proc = subprocess.run(
                self._base_cmd(session) + ["list-panes", "-a", "-F", "#{pane_id}\t#{pane_current_command}\t#{pane_pid}"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except OSError:
            return False
        if proc.returncode != 0:
            return False

        agent = str(session.get("agent", "agy"))
        needles = AGENT_PROC_NAMES.get(agent, (agent,))
        sess_pid = session.get("pid")
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3 or parts[0] != str(pane_id):
                continue
            cur_cmd = parts[1].lower()
            try:
                pane_pid = int(parts[2])
            except ValueError:
                pane_pid = 0
            if any(n in cur_cmd for n in needles):
                return True
            if sess_pid and pid_alive(int(sess_pid)):
                table = _read_process_table()
                if pane_pid and _is_descendant(int(sess_pid), pane_pid, table):
                    return True
            return False
        return False

    def send(self, session: dict[str, Any], text: str) -> dict[str, Any]:
        pane_id = str(session["window_id"])
        buf_name = f"munchkin_{os.getpid()}"
        base = self._base_cmd(session)
        p1 = subprocess.run(
            base + ["load-buffer", "-b", buf_name, "-"],
            input=text,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if p1.returncode != 0:
            return {"ok": False, "error": f"tmux load-buffer failed: {p1.stderr.strip()}"}

        p2 = subprocess.run(
            base + ["paste-buffer", "-p", "-d", "-b", buf_name, "-t", pane_id],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if p2.returncode != 0:
            return {"ok": False, "error": f"tmux paste-buffer failed: {p2.stderr.strip()}"}

        time.sleep(0.1)
        p3 = subprocess.run(
            base + ["send-keys", "-t", pane_id, "Enter"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if p3.returncode != 0:
            return {"ok": False, "error": f"tmux send-keys failed: {p3.stderr.strip()}"}
        return {"ok": True, "mode": "live", "terminal": "tmux", "window_id": pane_id}


class KittyAdapter(TerminalAdapter):
    name = "kitty"

    def _base_cmd(self, session: dict[str, Any]) -> list[str]:
        cmd = ["kitten", "@"]
        listen_on = session.get("listen_on")
        if listen_on:
            cmd.extend(["--to", str(listen_on)])
        return cmd

    def is_alive(self, session: dict[str, Any]) -> bool:
        win_id = session.get("window_id")
        if not win_id:
            return False
        try:
            proc = subprocess.run(
                self._base_cmd(session) + ["ls"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except OSError:
            return False
        if proc.returncode != 0:
            return False
        try:
            os_wins = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return False

        agent = str(session.get("agent", "agy"))
        needles = AGENT_PROC_NAMES.get(agent, (agent,))
        sess_pid = session.get("pid")
        for osw in os_wins:
            for tab in osw.get("tabs", []):
                for win in tab.get("windows", []):
                    if str(win.get("id")) != str(win_id):
                        continue
                    for fg in win.get("foreground_processes", []):
                        cmdline = " ".join(str(x) for x in fg.get("cmdline", [])).lower()
                        if any(n in cmdline for n in needles):
                            return True
                        if sess_pid and fg.get("pid") == int(sess_pid):
                            return True
                    return False
        return False

    def send(self, session: dict[str, Any], text: str) -> dict[str, Any]:
        win_id = str(session["window_id"])
        base = self._base_cmd(session)
        p1 = subprocess.run(
            base + ["send-text", "--match", f"id:{win_id}", "--bracketed-paste=enable", "--stdin"],
            input=text,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if p1.returncode != 0:
            return {"ok": False, "error": f"kitty send-text failed: {p1.stderr.strip()}"}

        time.sleep(0.1)
        p2 = subprocess.run(
            base + ["send-key", "--match", f"id:{win_id}", "enter"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if p2.returncode != 0:
            return {"ok": False, "error": f"kitty send-key failed: {p2.stderr.strip()}"}
        return {"ok": True, "mode": "live", "terminal": "kitty", "window_id": win_id}


class WezTermAdapter(TerminalAdapter):
    name = "wezterm"

    def is_alive(self, session: dict[str, Any]) -> bool:
        pane_id = session.get("window_id")
        if not pane_id:
            return False
        try:
            proc = subprocess.run(
                ["wezterm", "cli", "list", "--format", "json"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except OSError:
            return False
        if proc.returncode != 0:
            return False
        try:
            panes = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return False
        agent = str(session.get("agent", "agy"))
        needles = AGENT_PROC_NAMES.get(agent, (agent,))
        for p in panes:
            if str(p.get("pane_id")) == str(pane_id):
                title = f"{p.get('title', '')} {p.get('foreground_process_name', '')}".lower()
                return any(n in title for n in needles)
        return False

    def send(self, session: dict[str, Any], text: str) -> dict[str, Any]:
        pane_id = str(session["window_id"])
        wrapped = f"\x1b[200~{text}\x1b[201~"
        p1 = subprocess.run(
            ["wezterm", "cli", "send-text", "--pane-id", pane_id, "--no-paste"],
            input=wrapped,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if p1.returncode != 0:
            return {"ok": False, "error": f"wezterm send-text failed: {p1.stderr.strip()}"}
        time.sleep(0.1)
        p2 = subprocess.run(
            ["wezterm", "cli", "send-text", "--pane-id", pane_id, "--no-paste"],
            input="\r",
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if p2.returncode != 0:
            return {"ok": False, "error": f"wezterm enter failed: {p2.stderr.strip()}"}
        return {"ok": True, "mode": "live", "terminal": "wezterm", "window_id": pane_id}


ADAPTERS: dict[str, TerminalAdapter] = {
    "tmux": TmuxAdapter(),
    "kitty": KittyAdapter(),
    "wezterm": WezTermAdapter(),
}


def _session_superseded_in_window(sess: dict[str, Any], all_sessions: dict[str, Any]) -> bool:
    """Return True if a newer live session took over the same (terminal, window_id)."""
    term = sess.get("terminal")
    win_id = sess.get("window_id")
    if not term or not win_id or term == "unknown":
        return False
    my_ts = float(sess.get("updated_at", 0.0))
    my_key = session_key(str(sess.get("agent", "")), str(sess.get("convo_id", "")))
    for k, other in all_sessions.items():
        if k == my_key:
            continue
        if other.get("terminal") == term and other.get("window_id") == win_id:
            if float(other.get("updated_at", 0.0)) > my_ts and pid_alive(other.get("pid")):
                return True
    return False


def preflight_target(
    repo_root: Path,
    agent: str,
    convo_id: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate the 3-branch dispatch matrix without mutating issues."""
    sessions = state.get("sessions", {})
    sess = sessions.get(session_key(agent, convo_id))

    if sess and pid_alive(sess.get("pid")) and not _session_superseded_in_window(sess, sessions):
        run_state = str(sess.get("run_state", "idle"))
        if run_state in {"running", "awaiting_permission"}:
            return {
                "ok": False,
                "error": (
                    f"{agent}/{convo_id} is currently busy ({run_state}); "
                    "wait for it to finish or approve the prompt before dispatching."
                ),
            }
        term_name = str(sess.get("terminal", "unknown"))
        adapter = ADAPTERS.get(term_name)
        if adapter is not None and adapter.is_alive(sess):
            return {
                "ok": True,
                "mode": "live",
                "adapter": adapter.name,
                "session": sess,
            }
        return {
            "ok": False,
            "error": (
                f"{agent}/{convo_id} is running in an uncontrollable terminal ({term_name}); "
                "close that terminal to allow headless dispatch or :MunchkinTransfer ownership."
            ),
        }

    if agent != "agy":
        return {
            "ok": False,
            "error": f"Headless dispatch is currently implemented for 'agy' only (got '{agent}').",
        }
    return {"ok": True, "mode": "headless"}


def dispatch_target(
    repo_root: Path,
    agent: str,
    convo_id: str,
    prompt: str,
    preflight: dict[str, Any],
    records: list[IssueRecord],
) -> dict[str, Any]:
    """Execute live PTY kick or headless `agy --resume` dispatch."""
    mode = preflight.get("mode")
    if mode == "live":
        adapter_name = str(preflight.get("adapter", ""))
        adapter = ADAPTERS.get(adapter_name)
        if adapter is None:
            return {"ok": False, "error": f"Unknown adapter '{adapter_name}'"}
        return adapter.send(preflight["session"], prompt)

    if mode == "headless":
        if agent != "agy":
            return {"ok": False, "error": f"Unsupported headless agent: {agent}"}
        logs_dir = munchkin_dir(repo_root) / ".logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_file = logs_dir / f"{convo_id}.log"
        headless_settings = json.dumps(
            {
                "permissions": {
                    "allow": [
                        "mcp(munchkin_munchkin/munchkin_create_issue)",
                        "mcp(munchkin_munchkin/munchkin_list_issues)",
                        "mcp(munchkin_munchkin/munchkin_search_issues)",
                        "mcp(munchkin_munchkin/munchkin_get_issue)",
                        "mcp(munchkin_munchkin/munchkin_update_staging)",
                        "mcp(munchkin_munchkin/munchkin_sync_comments)",
                        "mcp(munchkin_munchkin/munchkin_reply_consult)",
                        "mcp(munchkin_munchkin/munchkin_log_reply)",
                    ]
                }
            }
        )
        cmd = [
            "agy",
            "--resume",
            convo_id,
            "-p",
            prompt,
            "--mode",
            "accept-edits",
            "--settings",
            headless_settings,
            "--output-format",
            "text",
        ]
        if os.environ.get("MUNCHKIN_HEADLESS_SKIP_PERMISSIONS") == "1":
            cmd.append("--dangerously-skip-permissions")
        child_env = dict(os.environ)
        for var in (
            "TMUX",
            "TMUX_PANE",
            "KITTY_WINDOW_ID",
            "KITTY_LISTEN_ON",
            "WEZTERM_PANE",
            "ANTIGRAVITY_CONVERSATION_ID",
        ):
            child_env.pop(var, None)
        child_env["MUNCHKIN_HEADLESS"] = "1"
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                env=child_env,
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
        except OSError as exc:
            return {"ok": False, "mode": "headless", "error": f"Failed to run agy: {exc}"}
        except subprocess.TimeoutExpired:
            return {"ok": False, "mode": "headless", "error": "Headless agy run timed out after 300s"}

        log_body = f"$ {' '.join(cmd)}\nexit={proc.returncode}\n--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}\n"
        log_file.write_text(log_body, encoding="utf-8")
        stderr_lower = (proc.stderr or "").lower()
        if proc.returncode != 0 or "auto-denied" in stderr_lower or "no output produced" in stderr_lower:
            return {
                "ok": False,
                "mode": "headless",
                "error": f"agy --resume failed or auto-denied a tool (exit {proc.returncode}). See {log_file}",
                "log_file": str(log_file),
            }
        return {
            "ok": True,
            "mode": "headless",
            "log_file": str(log_file),
        }

    return {"ok": False, "error": f"Invalid dispatch mode: {mode}"}
