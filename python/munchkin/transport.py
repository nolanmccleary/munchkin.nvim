"""Pluggable terminal transport adapters and 3-branch dispatch matrix."""

from __future__ import annotations

import json
import os
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .store import IssueRecord, _pid_alive as pid_alive, munchkin_dir, session_key

AGENT_PROC_NAMES = {
    "agy": ("agy", "antigravity"),
    "claude": ("claude",),
    "codex": ("codex",),
}

_HEADLESS_ALLOW_TOOLS = (
    "create_issue",
    "list_issues",
    "search_issues",
    "get_issue",
    "update_staging",
    "sync_comments",
    "reply_consult",
    "log_reply",
)


def detect_terminal_env(env: dict[str, str] | None = None) -> dict[str, str | None]:
    """Detect hosting terminal with priority: tmux > kitty > wezterm > unknown."""
    e = env if env is not None else os.environ
    if e.get("TMUX") and e.get("TMUX_PANE"):
        return {
            "terminal": "tmux",
            "window_id": e["TMUX_PANE"],
            "tmux_socket": e["TMUX"].split(",", 1)[0],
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
        return {"terminal": "wezterm", "window_id": e["WEZTERM_PANE"], "tmux_socket": None, "listen_on": None}
    return {"terminal": "unknown", "window_id": None, "tmux_socket": None, "listen_on": None}


def _run(cmd: list[str], *, input: str | None = None, timeout: float = 5) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _read_process_table() -> dict[int, tuple[int, str]]:
    """Return `{pid: (ppid, comm)}` from `ps`."""
    proc = _run(["ps", "-e", "-o", "pid=,ppid=,comm="], timeout=2)
    if proc is None:
        return {}
    table: dict[int, tuple[int, str]] = {}
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) >= 3:
            try:
                table[int(parts[0])] = (int(parts[1]), parts[2])
            except ValueError:
                continue
    return table


def _walk_ancestors(start_pid: int, table: dict[int, tuple[int, str]]) -> Iterator[tuple[int, str]]:
    cur = start_pid
    seen: set[int] = set()
    while cur and cur not in seen and cur in table:
        seen.add(cur)
        ppid, comm = table[cur]
        yield cur, comm
        cur = ppid


def find_agent_pid(agent: str = "agy", start_pid: int | None = None) -> int | None:
    """Walk ancestor processes from start_pid to find the hosting agent binary PID."""
    table = _read_process_table()
    if not table:
        return None
    needles = AGENT_PROC_NAMES.get(agent, (agent,))
    for pid, comm in _walk_ancestors(start_pid or os.getpid(), table):
        low = comm.lower()
        if any(n in low for n in needles):
            return pid
    return None


def _is_descendant(child_pid: int, ancestor_pid: int, table: dict[int, tuple[int, str]]) -> bool:
    return any(pid == ancestor_pid for pid, _ in _walk_ancestors(child_pid, table))


class TerminalAdapter(ABC):
    name: str

    def _agent_needles(self, session: dict[str, Any]) -> tuple[str, ...]:
        agent = str(session.get("agent", "agy"))
        return AGENT_PROC_NAMES.get(agent, (agent,))

    def _run_json(self, cmd: list[str]) -> Any | None:
        proc = _run(cmd, timeout=2)
        if proc is None or proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None

    def _send_steps(self, win_id: str, steps: list[tuple[str, list[str], str | None, float]]) -> dict[str, Any]:
        for label, cmd, text_in, delay_before in steps:
            if delay_before > 0:
                time.sleep(delay_before)
            proc = _run(cmd, input=text_in, timeout=5)
            if proc is None or proc.returncode != 0:
                err = proc.stderr.strip() if proc is not None else "command execution failed"
                return {"ok": False, "error": f"{self.name} {label} failed: {err}"}
        return {"ok": True, "mode": "live", "terminal": self.name, "window_id": win_id}

    @abstractmethod
    def is_alive(self, session: dict[str, Any]) -> bool:
        """Verify the target pane exists and is actively running the agent (not bare shell)."""

    @abstractmethod
    def send(self, session: dict[str, Any], text: str) -> dict[str, Any]:
        """Inject prompt text via bracketed paste + delayed Enter."""


class TmuxAdapter(TerminalAdapter):
    name = "tmux"

    def _base(self, session: dict[str, Any]) -> list[str]:
        sock = session.get("tmux_socket")
        return ["tmux", "-S", str(sock)] if sock else ["tmux"]

    def is_alive(self, session: dict[str, Any]) -> bool:
        pane_id = session.get("window_id")
        if not pane_id:
            return False
        proc = _run(self._base(session) + ["list-panes", "-a", "-F", "#{pane_id}\t#{pane_current_command}\t#{pane_pid}"], timeout=2)
        if proc is None or proc.returncode != 0:
            return False
        needles = self._agent_needles(session)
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
            if sess_pid and pid_alive(int(sess_pid)) and pane_pid:
                if _is_descendant(int(sess_pid), pane_pid, _read_process_table()):
                    return True
            return False
        return False

    def send(self, session: dict[str, Any], text: str) -> dict[str, Any]:
        pane_id = str(session["window_id"])
        buf_name = f"munchkin_{os.getpid()}"
        base = self._base(session)
        return self._send_steps(
            pane_id,
            [
                ("load-buffer", base + ["load-buffer", "-b", buf_name, "-"], text, 0.0),
                ("paste-buffer", base + ["paste-buffer", "-p", "-d", "-b", buf_name, "-t", pane_id], None, 0.0),
                ("send-keys", base + ["send-keys", "-t", pane_id, "Enter"], None, 0.1),
            ],
        )


class KittyAdapter(TerminalAdapter):
    name = "kitty"

    def _base(self, session: dict[str, Any]) -> list[str]:
        listen_on = session.get("listen_on")
        return ["kitten", "@", "--to", str(listen_on)] if listen_on else ["kitten", "@"]

    def is_alive(self, session: dict[str, Any]) -> bool:
        win_id = session.get("window_id")
        if not win_id:
            return False
        os_wins = self._run_json(self._base(session) + ["ls"])
        if not os_wins:
            return False
        needles = self._agent_needles(session)
        sess_pid = session.get("pid")
        for osw in os_wins:
            for tab in osw.get("tabs", []):
                for win in tab.get("windows", []):
                    if str(win.get("id")) != str(win_id):
                        continue
                    for fg in win.get("foreground_processes", []):
                        cmdline = " ".join(str(x) for x in fg.get("cmdline", [])).lower()
                        if any(n in cmdline for n in needles) or (sess_pid and fg.get("pid") == int(sess_pid)):
                            return True
                    return False
        return False

    def send(self, session: dict[str, Any], text: str) -> dict[str, Any]:
        win_id = str(session["window_id"])
        base = self._base(session)
        return self._send_steps(
            win_id,
            [
                ("send-text", base + ["send-text", "--match", f"id:{win_id}", "--bracketed-paste=enable", "--stdin"], text, 0.0),
                ("send-key", base + ["send-key", "--match", f"id:{win_id}", "enter"], None, 0.1),
            ],
        )


class WezTermAdapter(TerminalAdapter):
    name = "wezterm"

    def is_alive(self, session: dict[str, Any]) -> bool:
        pane_id = session.get("window_id")
        if not pane_id:
            return False
        panes = self._run_json(["wezterm", "cli", "list", "--format", "json"])
        if not panes:
            return False
        needles = self._agent_needles(session)
        for p in panes:
            if str(p.get("pane_id")) == str(pane_id):
                title = f"{p.get('title', '')} {p.get('foreground_process_name', '')}".lower()
                return any(n in title for n in needles)
        return False

    def send(self, session: dict[str, Any], text: str) -> dict[str, Any]:
        pane_id = str(session["window_id"])
        base = ["wezterm", "cli", "send-text", "--pane-id", pane_id, "--no-paste"]
        return self._send_steps(
            pane_id,
            [
                ("send-text", base, f"\x1b[200~{text}\x1b[201~", 0.0),
                ("enter", base, "\r", 0.1),
            ],
        )


ADAPTERS: dict[str, TerminalAdapter] = {
    "tmux": TmuxAdapter(),
    "kitty": KittyAdapter(),
    "wezterm": WezTermAdapter(),
}


def _session_superseded_in_window(sess: dict[str, Any], all_sessions: dict[str, Any]) -> bool:
    """Return True if a newer live session took over the same `(terminal, window_id)`."""
    term, win_id = sess.get("terminal"), sess.get("window_id")
    if not term or not win_id or term == "unknown":
        return False
    my_ts = float(sess.get("updated_at", 0.0))
    my_key = session_key(str(sess.get("agent", "")), str(sess.get("convo_id", "")))
    return any(
        k != my_key
        and other.get("terminal") == term
        and other.get("window_id") == win_id
        and float(other.get("updated_at", 0.0)) > my_ts
        and pid_alive(other.get("pid"))
        for k, other in all_sessions.items()
    )


def preflight_target(
    repo_root: Path,
    agent: str,
    convo_id: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate the 3-branch dispatch matrix without mutating issues."""
    del repo_root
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
            return {"ok": True, "mode": "live", "adapter": adapter.name, "session": sess}
        return {
            "ok": False,
            "error": (
                f"{agent}/{convo_id} is running in an uncontrollable terminal ({term_name}); "
                "close that terminal to allow headless dispatch or :MunchkinTransfer ownership."
            ),
        }

    if agent != "agy":
        return {"ok": False, "error": f"Headless dispatch is currently implemented for 'agy' only (got '{agent}')."}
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
    del records
    mode = preflight.get("mode")
    if mode == "live":
        adapter_name = str(preflight.get("adapter", ""))
        adapter = ADAPTERS.get(adapter_name)
        return adapter.send(preflight["session"], prompt) if adapter else {"ok": False, "error": f"Unknown adapter '{adapter_name}'"}

    if mode != "headless":
        return {"ok": False, "error": f"Invalid dispatch mode: {mode}"}
    if agent != "agy":
        return {"ok": False, "error": f"Unsupported headless agent: {agent}"}

    logs_dir = munchkin_dir(repo_root) / ".logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / f"{convo_id}.log"
    headless_settings = json.dumps({"permissions": {"allow": [f"mcp(munchkin_munchkin/munchkin_{t})" for t in _HEADLESS_ALLOW_TOOLS]}})
    cmd = ["agy", "--resume", convo_id, "-p", prompt, "--mode", "accept-edits", "--settings", headless_settings, "--output-format", "text"]
    if os.environ.get("MUNCHKIN_HEADLESS_SKIP_PERMISSIONS") == "1":
        cmd.append("--dangerously-skip-permissions")
    child_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"TMUX", "TMUX_PANE", "KITTY_WINDOW_ID", "KITTY_LISTEN_ON", "WEZTERM_PANE", "ANTIGRAVITY_CONVERSATION_ID"}
    }
    child_env["MUNCHKIN_HEADLESS"] = "1"

    try:
        proc = subprocess.run(cmd, cwd=str(repo_root), env=child_env, capture_output=True, text=True, timeout=300, check=False)
    except OSError as exc:
        return {"ok": False, "mode": "headless", "error": f"Failed to run agy: {exc}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "mode": "headless", "error": "Headless agy run timed out after 300s"}

    log_file.write_text(
        f"$ {' '.join(cmd)}\nexit={proc.returncode}\n--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}\n",
        encoding="utf-8",
    )
    stderr_lower = (proc.stderr or "").lower()
    if proc.returncode != 0 or "auto-denied" in stderr_lower or "no output produced" in stderr_lower:
        return {
            "ok": False,
            "mode": "headless",
            "error": f"agy --resume failed or auto-denied a tool (exit {proc.returncode}). See {log_file}",
            "log_file": str(log_file),
        }
    return {"ok": True, "mode": "headless", "log_file": str(log_file)}
