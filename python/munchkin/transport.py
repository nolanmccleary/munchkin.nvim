"""Pluggable terminal transport adapters and 3-branch dispatch matrix."""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import store
from .store import IssueRecord, _pid_alive as pid_alive, munchkin_dir, session_key

STALE_BUSY_TTL_SECONDS = 600.0

AGENT_PROC_NAMES = {
    "agy": ("agy", "antigravity"),
    "claude": ("claude",),
    "codex": ("codex",),
}
SUPPORTED_HEADLESS_AGENTS = frozenset({"agy", "claude"})

_HEADLESS_ALLOW_TOOLS = (
    "create_issue",
    "list_issues",
    "search_issues",
    "get_issue",
    "update_staging",
    "sync_comments",
    "reply_consult",
    "log_reply",
    "get_intent",
    "interrogate_ask",
    "interrogate_finish",
    "record_assessment",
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
            "wezterm_socket": None,
        }
    if e.get("KITTY_WINDOW_ID"):
        return {
            "terminal": "kitty",
            "window_id": e["KITTY_WINDOW_ID"],
            "tmux_socket": None,
            "listen_on": e.get("KITTY_LISTEN_ON"),
            "wezterm_socket": None,
        }
    if e.get("WEZTERM_PANE"):
        return {
            "terminal": "wezterm",
            "window_id": e["WEZTERM_PANE"],
            "tmux_socket": None,
            "listen_on": None,
            "wezterm_socket": e.get("WEZTERM_UNIX_SOCKET"),
        }
    return {"terminal": "unknown", "window_id": None, "tmux_socket": None, "listen_on": None, "wezterm_socket": None}


def _run(
    cmd: list[str],
    *,
    input: str | None = None,
    timeout: float = 5,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    try:
        env = None
        if extra_env:
            env = dict(os.environ)
            env.update(extra_env)
        return subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _read_process_table() -> dict[int, tuple[int, str]]:
    """Return `{pid: (ppid, comm)}` from `ps`."""
    proc = _run(["ps", "-e", "-o", "pid=,ppid=,comm="], timeout=2)
    if proc is None or proc.returncode != 0:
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


def _read_ps_fg_table() -> dict[int, tuple[int, int, int, str, str]]:
    """Return `{pid: (ppid, pgid, tpgid, stat, comm)}` from `ps`."""
    proc = _run(["ps", "-e", "-o", "pid=,ppid=,pgid=,tpgid=,stat=,comm="], timeout=2)
    if proc is None or proc.returncode != 0:
        return {}
    table: dict[int, tuple[int, int, int, str, str]] = {}
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 5)
        if len(parts) >= 6:
            try:
                table[int(parts[0])] = (int(parts[1]), int(parts[2]), int(parts[3]), parts[4], parts[5])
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


def _comm_matches(comm: str, needles: tuple[str, ...]) -> bool:
    base = os.path.basename(str(comm or "").strip().rstrip("\x00")).lower()
    if not base:
        return False
    return any(base == n or base.startswith(n + "-") or base.startswith(n + ".") or base.startswith(n + " ") for n in needles)


def find_agent_pid(agent: str = "agy", start_pid: int | None = None) -> int | None:
    """Walk ancestor processes from start_pid to find the hosting agent binary PID."""
    key = str(agent or "").strip().lower()
    if not key:
        return None
    table = _read_process_table()
    if not table:
        return None
    needles = AGENT_PROC_NAMES.get(key, (key,))
    origin = start_pid if start_pid is not None else os.getpid()
    self_pid = os.getpid()
    for pid, comm in _walk_ancestors(origin, table):
        if start_pid is None and pid == self_pid:
            continue
        if _comm_matches(comm, needles):
            return pid
    return None


def _is_descendant(child_pid: int, ancestor_pid: int, table: dict[int, tuple[int, str]]) -> bool:
    return any(pid == ancestor_pid for pid, _ in _walk_ancestors(child_pid, table))


class TerminalAdapter(ABC):
    name: str

    def _agent_needles(self, session: dict[str, Any]) -> tuple[str, ...]:
        agent = str(session.get("agent", "agy"))
        return AGENT_PROC_NAMES.get(agent, (agent,))

    def _run_json(self, cmd: list[str], *, extra_env: dict[str, str] | None = None) -> Any | None:
        proc = _run(cmd, timeout=2, extra_env=extra_env)
        if proc is None or proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None

    def _send_steps(
        self,
        win_id: str,
        steps: list[tuple[str, list[str], str | None, float]],
        *,
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        for label, cmd, text_in, delay_before in steps:
            if delay_before > 0:
                time.sleep(delay_before)
            proc = _run(cmd, input=text_in, timeout=5, extra_env=extra_env)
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
        if pane_id is None or str(pane_id) == "":
            return False
        proc = _run(
            self._base(session) + ["list-panes", "-a", "-F", "#{pane_id}\t#{pane_current_command}\t#{pane_pid}\t#{pane_tty}"],
            timeout=2,
        )
        if proc is None or proc.returncode != 0:
            return False
        needles = self._agent_needles(session)
        sess_pid_raw = session.get("pid")
        sess_pid = None
        if sess_pid_raw is not None and not isinstance(sess_pid_raw, bool):
            with suppress(TypeError, ValueError):
                sess_pid = int(sess_pid_raw)
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3 or parts[0] != str(pane_id):
                continue
            cur_cmd = parts[1].strip()
            try:
                pane_pid = int(parts[2])
            except ValueError:
                pane_pid = 0
            if sess_pid is not None:
                if not pid_alive(sess_pid):
                    return False
                fg_table = _read_ps_fg_table()
                if sess_pid in fg_table:
                    _, sess_pgid, sess_tpgid, sess_stat, sess_comm = fg_table[sess_pid]
                    if "T" in sess_stat:
                        return False
                    proc_table = {p: (pp, c) for p, (pp, _, _, _, c) in fg_table.items()}
                    fg_pids = [p for p, (_, pg, tp, st, _) in fg_table.items() if tp > 0 and pg == tp and "T" not in st and (pane_pid == 0 or _is_descendant(p, pane_pid, proc_table))]
                    if fg_pids:
                        return any(p == sess_pid or _is_descendant(p, sess_pid, proc_table) for p in fg_pids)
                    if sess_tpgid > 0 and sess_pgid != sess_tpgid and not _comm_matches(cur_cmd, needles):
                        return False
                if _comm_matches(cur_cmd, needles):
                    return True
                if pane_pid and fg_table:
                    proc_table = {p: (pp, c) for p, (pp, _, _, _, c) in fg_table.items()}
                    return _is_descendant(sess_pid, pane_pid, proc_table)
                return False
            return _comm_matches(cur_cmd, needles)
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
        if win_id is None or str(win_id) == "":
            return False
        os_wins = self._run_json(self._base(session) + ["ls"])
        if not os_wins:
            return False
        needles = self._agent_needles(session)
        sess_pid_raw = session.get("pid")
        sess_pid = None
        if sess_pid_raw is not None and not isinstance(sess_pid_raw, bool):
            with suppress(TypeError, ValueError):
                sess_pid = int(sess_pid_raw)
        if sess_pid is not None and not pid_alive(sess_pid):
            return False
        proc_table: dict[int, tuple[int, str]] | None = None
        for osw in os_wins:
            if not isinstance(osw, dict):
                continue
            for tab in (osw.get("tabs") or []):
                for win in (tab.get("windows") or []):
                    if str(win.get("id")) != str(win_id):
                        continue
                    for fg in (win.get("foreground_processes") or []):
                        if not isinstance(fg, dict):
                            continue
                        raw_cmdline = fg.get("cmdline")
                        argv0 = ""
                        if isinstance(raw_cmdline, list) and raw_cmdline:
                            argv0 = str(raw_cmdline[0] or "")
                        exe_match = _comm_matches(argv0, needles)
                        fg_pid_raw = fg.get("pid")
                        if sess_pid is not None and fg_pid_raw is not None and not isinstance(fg_pid_raw, bool):
                            try:
                                fg_pid = int(fg_pid_raw)
                            except (TypeError, ValueError):
                                fg_pid = None
                            if fg_pid == sess_pid:
                                return True
                            if fg_pid is not None:
                                if proc_table is None:
                                    proc_table = _read_process_table()
                                if proc_table and _is_descendant(fg_pid, sess_pid, proc_table):
                                    return True
                            continue
                        if exe_match:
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

    def _extra_env(self, session: dict[str, Any]) -> dict[str, str] | None:
        sock = session.get("wezterm_socket")
        return {"WEZTERM_UNIX_SOCKET": str(sock)} if sock else None

    def is_alive(self, session: dict[str, Any]) -> bool:
        pane_id = session.get("window_id")
        if pane_id is None or str(pane_id) == "":
            return False
        panes = self._run_json(["wezterm", "cli", "list", "--format", "json"], extra_env=self._extra_env(session))
        if not panes:
            return False
        needles = self._agent_needles(session)
        sess_pid_raw = session.get("pid")
        sess_pid = None
        if sess_pid_raw is not None and not isinstance(sess_pid_raw, bool):
            with suppress(TypeError, ValueError):
                sess_pid = int(sess_pid_raw)
        if sess_pid is not None and not pid_alive(sess_pid):
            return False
        for p in panes:
            if not isinstance(p, dict) or str(p.get("pane_id")) != str(pane_id):
                continue
            fg_proc = str(p.get("foreground_process_name") or "")
            if not _comm_matches(fg_proc, needles):
                return False
            pane_pid = p.get("pid")
            if sess_pid is not None and pane_pid is not None and not isinstance(pane_pid, bool):
                try:
                    ip = int(pane_pid)
                except (TypeError, ValueError):
                    return False
                if ip != sess_pid:
                    table = _read_process_table()
                    if not (table and (_is_descendant(ip, sess_pid, table) or _is_descendant(sess_pid, ip, table))):
                        return False
            return True
        return False

    def send(self, session: dict[str, Any], text: str) -> dict[str, Any]:
        pane_id = str(session["window_id"])
        safe_text = text.replace("\x1b[200~", "").replace("\x1b[201~", "")
        base = ["wezterm", "cli", "send-text", "--pane-id", pane_id]
        extra_env = self._extra_env(session)
        return self._send_steps(
            pane_id,
            [
                ("send-text", base, safe_text, 0.0),
                ("enter", base, "\r", 0.1),
            ],
            extra_env=extra_env,
        )


ADAPTERS: dict[str, TerminalAdapter] = {
    "tmux": TmuxAdapter(),
    "kitty": KittyAdapter(),
    "wezterm": WezTermAdapter(),
}


def _session_superseded_in_window(sess: dict[str, Any], all_sessions: dict[str, Any]) -> bool:
    """Return True if a newer live session took over the same terminal window/socket (or unknown-term PID)."""
    term, win_id = sess.get("terminal"), sess.get("window_id")
    if not term:
        return False
    my_ts = float(sess.get("updated_at") or 0.0)
    my_key = session_key(str(sess.get("agent", "")), str(sess.get("convo_id", "")))
    if term == "unknown":
        my_pid = sess.get("pid")
        if not my_pid or not pid_alive(my_pid):
            return False
        return any(
            k != my_key
            and isinstance(other, dict)
            and other.get("terminal") == "unknown"
            and other.get("pid") == my_pid
            and float(other.get("updated_at") or 0.0) > my_ts
            for k, other in all_sessions.items()
        )
    if win_id is None or str(win_id) == "":
        return False
    return any(
        k != my_key
        and isinstance(other, dict)
        and other.get("terminal") == term
        and str(other.get("window_id")) == str(win_id)
        and other.get("tmux_socket") == sess.get("tmux_socket")
        and other.get("listen_on") == sess.get("listen_on")
        and other.get("wezterm_socket") == sess.get("wezterm_socket")
        and float(other.get("updated_at") or 0.0) > my_ts
        and pid_alive(other.get("pid"))
        for k, other in all_sessions.items()
    )


def _safe_convo_filename(convo_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(convo_id or "")).strip("._") or "session"


def _headless_lock_path(repo_root: Path, agent: str, convo_id: str) -> Path:
    safe_key = re.sub(r"[^A-Za-z0-9._-]+", "_", session_key(agent, convo_id)).strip("._") or "session"
    return munchkin_dir(repo_root) / ".locks" / f"{safe_key}.lock"


def _is_headless_busy(repo_root: Path, agent: str, convo_id: str) -> bool:
    if not munchkin_dir(repo_root).exists():
        return False
    lp = _headless_lock_path(repo_root, agent, convo_id)
    if not lp.exists():
        return False
    fd: int | None = None
    try:
        fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
    except OSError:
        return False
    finally:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)


def _build_headless_cmd(agent: str, convo_id: str, prompt: str) -> list[str]:
    """Construct headless CLI invocation for supported agents (`agy`, `claude`)."""
    skip_perms = os.environ.get("MUNCHKIN_HEADLESS_SKIP_PERMISSIONS") == "1"
    if agent == "claude":
        claude_settings = json.dumps({
            "permissions": {"allow": [f"mcp__munchkin__munchkin_{t}" for t in _HEADLESS_ALLOW_TOOLS]},
            "enabledMcpjsonServers": ["munchkin"],
        })
        cmd = [
            "claude",
            "--resume",
            convo_id,
            "-p",
            "--permission-mode",
            "acceptEdits",
            "--settings",
            claude_settings,
            "--output-format",
            "text",
        ]
        if skip_perms:
            cmd.append("--dangerously-skip-permissions")
        cmd.extend(["--", prompt])
        return cmd

    headless_settings = json.dumps({"permissions": {"allow": [f"mcp(munchkin_munchkin/munchkin_{t})" for t in _HEADLESS_ALLOW_TOOLS]}})
    cmd = ["agy", "--resume", convo_id, "-p", prompt, "--mode", "accept-edits", "--settings", headless_settings, "--output-format", "text"]
    if skip_perms:
        cmd.append("--dangerously-skip-permissions")
    return cmd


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
        term_name = str(sess.get("terminal", "unknown"))
        adapter = ADAPTERS.get(term_name)
        live_pane = bool(adapter is not None and adapter.is_alive(sess))
        if not (live_pane and adapter is not None):
            return {
                "ok": False,
                "error": (
                    f"{agent}/{convo_id} is running in an uncontrollable terminal ({term_name}); "
                    "close that terminal to allow headless dispatch or :MunchkinTransfer ownership."
                ),
            }
        run_state = str(sess.get("run_state", "idle"))
        age = time.time() - float(sess.get("updated_at") or 0.0)
        if run_state in {"running", "awaiting_permission"} and age < STALE_BUSY_TTL_SECONDS:
            return {"ok": True, "mode": "queued", "queued": True, "busy_reason": run_state}
        return {"ok": True, "mode": "live", "adapter": adapter.name, "session": sess}

    if agent not in SUPPORTED_HEADLESS_AGENTS:
        supported = ", ".join(sorted(SUPPORTED_HEADLESS_AGENTS))
        return {"ok": False, "error": f"Headless dispatch is supported for ({supported}) only (got '{agent}')."}
    if _is_headless_busy(repo_root, agent, convo_id):
        return {"ok": True, "mode": "queued", "queued": True, "busy_reason": "headless_active"}
    return {"ok": True, "mode": "headless"}


def dispatch_target(
    repo_root: Path,
    agent: str,
    convo_id: str,
    prompt: str,
    preflight: dict[str, Any],
    records: list[IssueRecord],
    *,
    _drain_depth: int = 0,
) -> dict[str, Any]:
    """Execute live PTY kick, queue if busy, or run headless `--resume` dispatch (`agy` / `claude`)."""
    mode = preflight.get("mode")
    if mode == "queued":
        return store.enqueue_dispatch(
            repo_root,
            agent,
            convo_id,
            prompt,
            issue_ids=[r.id for r in records],
        )

    if mode == "live":
        adapter_name = str(preflight.get("adapter", ""))
        adapter = ADAPTERS.get(adapter_name)
        if adapter is None:
            return {"ok": False, "error": f"Unknown adapter '{adapter_name}'"}
        prior = store.pop_dispatch_queue(repo_root, agent, convo_id)
        final_prompt = store.combine_queued_prompts(prior, prompt) if prior else prompt
        res = adapter.send(preflight["session"], final_prompt)
        if not res.get("ok"):
            if prior:
                store.prepend_dispatch_queue(repo_root, agent, convo_id, prior)
            return res
        store.mark_session_running(repo_root, agent, convo_id, run_state="running")
        return res

    if mode != "headless":
        return {"ok": False, "error": f"Invalid dispatch mode: {mode}"}
    if agent not in SUPPORTED_HEADLESS_AGENTS:
        return {"ok": False, "error": f"Unsupported headless agent: {agent}"}

    logs_dir = munchkin_dir(repo_root) / ".logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / f"{_safe_convo_filename(convo_id)}.log"
    lock_path = _headless_lock_path(repo_root, agent, convo_id)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    headless_ok = False
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            return store.enqueue_dispatch(
                repo_root,
                agent,
                convo_id,
                prompt,
                issue_ids=[r.id for r in records],
            )

        prior = store.pop_dispatch_queue(repo_root, agent, convo_id)
        final_prompt = store.combine_queued_prompts(prior, prompt) if prior else prompt
        cmd = _build_headless_cmd(agent, convo_id, final_prompt)
        strip_env = {
            "TMUX",
            "TMUX_PANE",
            "KITTY_WINDOW_ID",
            "KITTY_LISTEN_ON",
            "WEZTERM_PANE",
            "WEZTERM_UNIX_SOCKET",
            "ANTIGRAVITY_CONVERSATION_ID",
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_SESSION_ID",
        }
        child_env = {k: v for k, v in os.environ.items() if k not in strip_env}
        child_env["MUNCHKIN_HEADLESS"] = "1"

        try:
            proc = subprocess.run(cmd, cwd=str(repo_root), env=child_env, capture_output=True, text=True, timeout=300, check=False)
        except OSError as exc:
            if prior:
                store.prepend_dispatch_queue(repo_root, agent, convo_id, prior)
            return {"ok": False, "mode": "headless", "error": f"Failed to run {agent}: {exc}"}
        except subprocess.TimeoutExpired as exc:
            if prior:
                store.prepend_dispatch_queue(repo_root, agent, convo_id, prior)
            out_part = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err_part = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            with suppress(OSError):
                log_file.write_text(
                    f"$ {' '.join(cmd)}\ntimeout=300\n--- STDOUT ---\n{out_part}\n--- STDERR ---\n{err_part}\n",
                    encoding="utf-8",
                )
            return {"ok": False, "mode": "headless", "error": f"Headless {agent} run timed out after 300s. See {log_file}", "log_file": str(log_file)}

        with suppress(OSError):
            log_file.write_text(
                f"$ {' '.join(cmd)}\nexit={proc.returncode}\n--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}\n",
                encoding="utf-8",
            )
        stderr_text = proc.stderr or ""
        stderr_lower = stderr_text.lower()
        empty_out = not (proc.stdout or "").strip()
        explicit_deny = (agent == "agy") and bool(re.search(r"(?im)^\s*jetski:.*(?:auto-denied|no output produced)", stderr_text))
        claude_err = (agent == "claude") and empty_out and ("error" in stderr_lower)
        if proc.returncode != 0 or explicit_deny or claude_err or (empty_out and ("auto-denied" in stderr_lower or "no output produced" in stderr_lower)):
            if prior:
                store.prepend_dispatch_queue(repo_root, agent, convo_id, prior)
            return {
                "ok": False,
                "mode": "headless",
                "error": f"{agent} --resume failed or auto-denied a tool (exit {proc.returncode}). See {log_file}",
                "log_file": str(log_file),
            }
        headless_ok = True
        result: dict[str, Any] = {"ok": True, "mode": "headless", "log_file": str(log_file)}
    finally:
        if acquired:
            with suppress(OSError):
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(lock_fd)

    if headless_ok and _drain_depth < 10 and store.is_initialized(repo_root):
        st_after = store.read_state(repo_root)
        if store.has_queued_dispatches(st_after, agent, convo_id):
            flush_dispatch_queue(repo_root, agent, convo_id, delay=0.0, _drain_depth=_drain_depth + 1)
    return result


def flush_dispatch_queue(
    repo_root: Path,
    agent: str,
    convo_id: str,
    *,
    delay: float = 0.0,
    _drain_depth: int = 0,
) -> dict[str, Any]:
    """Drain queued outbound dispatches for `(agent, convo_id)` if the session is now idle."""
    if delay > 0:
        time.sleep(delay)
    if not store.is_initialized(repo_root):
        return {"ok": True, "flushed": 0}
    sk = session_key(agent, convo_id)
    items: list[dict[str, Any]] = []
    pf: dict[str, Any] = {}
    with store._locked_state(repo_root) as st:
        store._reconcile_state_dict(repo_root, st)
        q = (st.get("dispatch_queue") or {}).get(sk)
        if not isinstance(q, list) or not q:
            return {"ok": True, "flushed": 0}
        if store.is_paused(st, agent, convo_id):
            return {"ok": True, "flushed": 0, "skipped": "paused"}
        pf = preflight_target(repo_root, agent, convo_id, st)
        if pf.get("mode") == "queued":
            return {"ok": True, "flushed": 0, "deferred": True, "busy_reason": pf.get("busy_reason")}
        if not pf.get("ok"):
            return {"ok": False, "flushed": 0, "error": pf.get("error", "Preflight failed")}
        items = list(st["dispatch_queue"].pop(sk, []))
        if pf.get("mode") == "live":
            sess = (st.get("sessions") or {}).get(sk)
            if isinstance(sess, dict):
                sess["run_state"] = "running"
                sess["updated_at"] = time.time()

    combined = store.combine_queued_prompts(items)
    if not combined:
        return {"ok": True, "flushed": 0}
    try:
        res = dispatch_target(repo_root, agent, convo_id, combined, pf, [], _drain_depth=_drain_depth + 1)
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    if not res.get("ok"):
        store.prepend_dispatch_queue(repo_root, agent, convo_id, items)
        if pf.get("mode") == "live":
            store.mark_session_running(repo_root, agent, convo_id, run_state="idle")
        return {"ok": False, "flushed": 0, **res}
    return {"ok": True, "flushed": len(items), **res}
