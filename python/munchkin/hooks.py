"""Agent (`agy` and `claude`) lifecycle hooks for Munchkin."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import store, transport

HOOK_EVENTS = ("SessionStart", "PreToolUse", "PostToolUse", "PreInvocation", "Stop")
CLAUDE_HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")

FILE_WRITE_TOOLS = frozenset(
    "edit_file write_file replace_file_content multi_replace_file_content write_to_file".split()
)
CLAUDE_FILE_WRITE_TOOLS = frozenset({"edit", "write", "multiedit", "notebookedit"})
ALL_FILE_WRITE_TOOLS = FILE_WRITE_TOOLS | CLAUDE_FILE_WRITE_TOOLS
SHELL_TOOLS = frozenset({"run_command", "bash"})
READONLY_SHELL_BINS = frozenset(
    (
        "cat echo printf ls la ll pwd head tail wc grep egrep fgrep rg fd find which type "
        "stat file readlink realpath basename dirname sort uniq cut tr jq yq diff less printenv "
        "uname date ps pgrep true false"
    ).split()
)
READONLY_GIT_SUBCMDS = frozenset("status diff log show branch rev-parse ls-files grep blame tag".split())
MUTATION_TOKENS = frozenset(
    "rm mv cp unlink rmdir mkdir touch truncate chmod chown ln tee dd install python python3 perl ruby node sh bash zsh".split()
)

_DEVNULL_RE = re.compile(r"(?:\s|^)2>\s*/dev/null(?=\s|$)")
_MUNCHKIN_REDIR_RE = re.compile(r"(?:>>|>)\s*\S*(?:\.munchkin|plugins/munchkin|\.claude/rules/munchkin\.md)")
_SED_WRITE_RE = re.compile(r"(?:^|[;\n])\s*(?:[0-9,$ ]+|/[^/]*/)?\s*[we]\b|s(.)[^\n]*\1[^\n]*\1[a-zA-Z]*e\b")

_MCP_CONVO_FIELDS = {
    "munchkin_create_issue": ("agent", "convo_id"),
    "munchkin_ask_agent": ("caller_agent", "caller_convo_id"),
    "munchkin_reply_consult": ("responder_agent", "responder_convo_id"),
    "munchkin_log_reply": ("agent", "convo_id"),
    "munchkin_record_assessment": ("agent", "convo_id"),
}
_GATED_MCP_TOOLS = {
    "munchkin_mark_fixed": (
        "Munchkin: headless runs cannot approve moving issues to fixed/; leave in staged/, call munchkin_update_staging, and let the user run :MunchkinApprove.",
        "Munchkin: explicit user approval required to move an issue to fixed/.",
    ),
    "munchkin_drop_issue": (
        "Munchkin: headless runs cannot approve dropping issues; leave intact and note your drop recommendation in staging or munchkin_log_reply.",
        "Munchkin: explicit user approval required to drop/delete an issue.",
    ),
    "munchkin_ask_agent": (
        "Munchkin: headless runs cannot approve agent consultations; use munchkin_search_issues/get_issue or note the open question in staging/munchkin_log_reply.",
        "Munchkin: explicit user approval required to consult another agent.",
    ),
}

MAX_STOP_RETRIES = 3


def resolve_repo_root(payload: dict[str, Any]) -> Path | None:
    """Resolve repo root from workspacePaths or by walking up from cwd for `.munchkin/`."""
    candidates = [Path(wp) for wp in (payload.get("workspacePaths") or [])]
    if payload.get("cwd"):
        candidates.append(Path(payload["cwd"]))
    candidates.append(Path.cwd())
    for cand in candidates:
        cur = cand.resolve()
        for p in (cur, *cur.parents):
            if store.is_initialized(p):
                return p
    return None


def _extract_target_path(args: dict[str, Any], base_dir: Path) -> Path | None:
    for key in ("Path", "path", "TargetFile", "target_file", "file_path", "FilePath", "notebook_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            p = Path(val.strip())
            return p if p.is_absolute() else (base_dir / p)
    return None


def _is_protected_path(target: Path, repo_root: Path) -> bool:
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    protected_roots = (
        (repo_root / ".munchkin").resolve(),
        (repo_root / ".agents" / "plugins" / "munchkin").resolve(),
        (repo_root / ".claude" / "rules" / "munchkin.md").resolve(),
    )
    return any(resolved == root or root in resolved.parents for root in protected_roots)


def _repo_relpath(target: Path, repo_root: Path) -> str:
    try:
        return os.path.relpath(target.resolve(), repo_root.resolve())
    except OSError:
        return str(target)


def _has_staged_issues(repo_root: Path, agent: str, convo_id: str) -> bool:
    if not convo_id:
        return False
    s_dir = store.munchkin_dir(repo_root) / agent / convo_id / "staged"
    try:
        with os.scandir(s_dir) as it:
            return any(e.name.endswith(".yaml") and e.is_file() for e in it)
    except OSError:
        return False


def _strip_devnull_stderr(command: str) -> str:
    return _DEVNULL_RE.sub(" ", command or "").strip()


def _scan_shell_segments(cmd: str) -> list[str] | None:
    """Split a shell command on unquoted pipes/&&/||, returning None if unsafe redirects/subshells appear."""
    in_single = False
    in_double = False
    esc = False
    cur: list[str] = []
    segments: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            cur.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            cur.append(ch)
            esc = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
            i += 1
            continue
        if in_single:
            cur.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "`" or (ch == "$" and i + 1 < n and cmd[i + 1] == "("):
                return None
            cur.append(ch)
            i += 1
            continue
        if ch in {">", "<", "`", "\n", ";"} or (ch == "$" and i + 1 < n and cmd[i + 1] == "("):
            return None
        if ch == "&":
            if i + 1 < n and cmd[i + 1] == "&":
                seg = "".join(cur).strip()
                if not seg:
                    return None
                segments.append(seg)
                cur = []
                i += 2
                continue
            return None
        if ch == "|":
            seg = "".join(cur).strip()
            if not seg:
                return None
            segments.append(seg)
            cur = []
            i += 2 if (i + 1 < n and cmd[i + 1] == "|") else 1
            continue
        cur.append(ch)
        i += 1
    if in_single or in_double or esc:
        return None
    last = "".join(cur).strip()
    if not last:
        return None
    segments.append(last)
    return segments


def _has_dangerous_tool_flags(tokens: list[str]) -> bool:
    if not tokens:
        return True
    exe = os.path.basename(tokens[0]).lower()
    args = tokens[1:]
    if exe == "git":
        sub, idx = None, 1
        while idx < len(tokens):
            t = tokens[idx]
            if t == "-c" or t.startswith("-c") or t in {"--config-env", "--output"} or t.startswith("--output="):
                return True
            if t in {"-C", "--git-dir", "--work-tree", "--namespace"}:
                idx += 2
            elif t.startswith("-"):
                idx += 1
            else:
                sub = t
                break
        if sub not in READONLY_GIT_SUBCMDS:
            return True
        after = tokens[idx + 1 :]
        if any(a == "--output" or a.startswith("--output=") for a in after):
            return True
        if sub in {"branch", "tag"}:
            mut_flags = {
                "-d", "-D", "-m", "-M", "-c", "-C", "-f", "--force", "--delete", "--copy", "--move",
                "--edit-description", "-u", "--set-upstream-to", "--unset-upstream", "-a", "-s",
                "--annotate", "--sign", "-F", "--file",
            }
            val_flags = {"-l", "--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort", "--format"}
            skip_val = False
            for a in after:
                if skip_val:
                    skip_val = False
                    continue
                if a in mut_flags:
                    return True
                if a in val_flags:
                    skip_val = True
                    continue
                if not a.startswith("-"):
                    return True
        return False
    if exe == "sed":
        saw_script = False
        expect_script = False
        for t in args:
            if expect_script:
                saw_script = True
                expect_script = False
                if _SED_WRITE_RE.search(t):
                    return True
                continue
            if t in {"-e", "--expression"}:
                expect_script = True
                continue
            if t in {"-f", "--file"} or t.startswith("--file=") or (t.startswith("-f") and t != "-"):
                return True
            if t == "--in-place" or t.startswith("--in-place="):
                return True
            if t.startswith("-") and not t.startswith("--") and "i" in t[1:]:
                return True
            if not t.startswith("-") and not saw_script:
                saw_script = True
                if _SED_WRITE_RE.search(t):
                    return True
        return expect_script
    if exe == "find":
        return any(
            t in {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
            for t in args
        )
    if exe == "fd":
        return any(t in {"-x", "--exec", "-X", "--exec-batch"} or t.startswith(("--exec=", "--exec-batch=")) for t in args)
    if exe == "yq":
        return any(
            t == "-i" or t == "--inplace" or t.startswith("--inplace=") or (t.startswith("-") and not t.startswith("--") and "i" in t[1:])
            for t in args
        )
    if exe == "rg":
        return any(t == "--pre" or t.startswith("--pre=") for t in args)
    return exe not in READONLY_SHELL_BINS


_PROTECTED_MARKERS = (".munchkin", "plugins/munchkin", ".claude/rules/munchkin.md")


def _mentions_protected_marker(text: str) -> bool:
    return any(m in text for m in _PROTECTED_MARKERS)


def _is_munchkin_exclusion_only(tokens: list[str]) -> bool:
    if tokens and _has_dangerous_tool_flags(tokens) and os.path.basename(tokens[0]).lower() in {"find", "fd", "sed", "yq", "rg", "git"}:
        return False
    saw = False
    for i, tok in enumerate(tokens):
        if not _mentions_protected_marker(tok):
            continue
        saw = True
        if tok.startswith(("!", "--exclude", "--ignore")):
            continue
        if i >= 1 and tokens[i - 1] in {"--exclude", "--exclude-dir", "--ignore", "-I", "-E", "--ignore-file", "--glob"}:
            continue
        if i >= 2 and tokens[i - 1] in {"-path", "-ipath", "-wholename", "-iwholename", "-name", "-iname"} and tokens[i - 2] in {"-not", "!"}:
            continue
        if i + 1 < len(tokens) and tokens[i + 1] == "-prune":
            continue
        return False
    return saw


def _commands_mutate_munchkin(command: str) -> bool:
    cleaned = _strip_devnull_stderr(command)
    if not _mentions_protected_marker(cleaned):
        return False
    segs = _scan_shell_segments(cleaned)
    if segs is None:
        return True
    if _MUNCHKIN_REDIR_RE.search(cleaned) and not all(
        shlex.split(s) and os.path.basename(shlex.split(s)[0]).lower() in READONLY_SHELL_BINS
        for s in segs
    ):
        return True
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        return True
    if any(os.path.basename(tok).lower() in MUTATION_TOKENS for tok in tokens):
        return True
    if any(t in {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls", "-x", "--exec", "-X", "--exec-batch", "--inplace", "--pre", "--in-place"} for t in tokens):
        return True
    if _is_munchkin_exclusion_only(tokens):
        for seg in segs:
            try:
                stoks = shlex.split(seg)
            except ValueError:
                return True
            if stoks and os.path.basename(stoks[0]).lower() in {"find", "fd", "sed", "yq", "rg", "git"} and _has_dangerous_tool_flags(stoks):
                return True
        return False
    return not is_readonly_shell(cleaned)


def is_readonly_shell(command: str) -> bool:
    """Strictly allow only simple read-only shell commands/pipelines."""
    cmd = _strip_devnull_stderr(command)
    if not cmd:
        return True
    segs = _scan_shell_segments(cmd)
    if segs is None:
        return False
    for seg in segs:
        try:
            tokens = shlex.split(seg)
        except ValueError:
            return False
        if not tokens or _has_dangerous_tool_flags(tokens):
            return False
    return True


def _detect_agent(event_name: str, payload: dict[str, Any], explicit_agent: str | None = None) -> str:
    if explicit_agent:
        return explicit_agent
    if event_name == "UserPromptSubmit" or any(k in payload for k in ("session_id", "tool_name", "hook_event_name")):
        return "claude"
    return "agy"


def _extract_convo_id(payload: dict[str, Any], agent: str) -> str:
    if agent == "claude":
        return str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "")
    return str(payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "")


def _extract_tool_call(payload: dict[str, Any], agent: str) -> tuple[str, dict[str, Any]]:
    if agent == "claude" or ("tool_name" in payload and "toolCall" not in payload):
        raw_args = payload.get("tool_input")
        return str(payload.get("tool_name") or "").lower(), raw_args if isinstance(raw_args, dict) else {}
    tool_call = payload.get("toolCall")
    tc = tool_call if isinstance(tool_call, dict) else {}
    raw_args = tc.get("args")
    return str(tc.get("name") or "").lower(), raw_args if isinstance(raw_args, dict) else {}


def _maybe_stamp_title(convo_id: str, repo_root: Path, agent: str = "agy") -> None:
    """Best-effort stamp readable session title via ConversationService (1s timeout)."""
    if agent != "agy":
        return
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not addr or not csrf or not convo_id:
        return
    headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1", "x-antigravity-csrf-token": csrf}
    try:
        req = urllib.request.Request(
            f"http://{addr}/product.v1.ConversationService/GetConversation",
            data=json.dumps({"conversationId": convo_id}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        if (info.get("annotations") or {}).get("title", ""):
            return
        recs = store.scan_issues(repo_root, agent=agent, convo_id=convo_id)
        title = f"munchkin: #{recs[0].id} {recs[0].data.get('title', '')}".strip()[:64] if recs else f"munchkin: {repo_root.name} ({convo_id[:8]})"
        upd = urllib.request.Request(
            f"http://{addr}/product.v1.ConversationService/UpdateConversation",
            data=json.dumps({"conversationId": convo_id, "annotations": {"title": title}}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(upd, timeout=1.0):
            pass
    except Exception:
        return


def _should_track_session(convo_id: str, payload: dict[str, Any] | None) -> bool:
    if not convo_id or os.environ.get("MUNCHKIN_HEADLESS") == "1":
        return False
    if payload and payload.get("agent_id"):
        return False
    root_cid = payload.get("rootConversationId") if payload else None
    return not (root_cid and str(root_cid) != convo_id)


def _refresh_session(
    repo_root: Path,
    convo_id: str,
    cwd: str | None,
    run_state: str,
    payload: dict[str, Any] | None = None,
    *,
    agent: str = "agy",
    state: dict[str, Any] | None = None,
    force_refresh: bool = False,
) -> None:
    if not _should_track_session(convo_id, payload):
        return
    term_info = transport.detect_terminal_env()
    st = state if state is not None else store.read_state(repo_root)
    sessions = st.get("sessions", {}) if isinstance(st, dict) else {}
    sk = store.session_key(agent, convo_id)
    sess = sessions.get(sk)
    cached_pid = sess.get("pid") if isinstance(sess, dict) else None
    pid_live = False
    if cached_pid and not isinstance(cached_pid, bool):
        with suppress(TypeError, ValueError):
            pid_live = transport.pid_alive(int(cached_pid))
    same_pane = (
        isinstance(sess, dict)
        and sess.get("terminal") == term_info.get("terminal")
        and sess.get("window_id") == term_info.get("window_id")
        and sess.get("listen_on") == term_info.get("listen_on")
        and sess.get("tmux_socket") == term_info.get("tmux_socket")
        and sess.get("wezterm_socket") == term_info.get("wezterm_socket")
    )
    superseded = False
    if isinstance(sess, dict) and term_info.get("terminal") and term_info.get("window_id") is not None:
        my_ts = float(sess.get("updated_at") or 0.0)
        for okey, other in sessions.items():
            if okey == sk or not isinstance(other, dict):
                continue
            if (
                other.get("terminal") == term_info.get("terminal")
                and other.get("window_id") == term_info.get("window_id")
                and other.get("listen_on") == term_info.get("listen_on")
                and other.get("tmux_socket") == term_info.get("tmux_socket")
                and other.get("wezterm_socket") == term_info.get("wezterm_socket")
                and float(other.get("updated_at") or 0.0) >= my_ts
            ):
                superseded = True
                break
    if (
        not force_refresh
        and not superseded
        and same_pane
        and pid_live
        and sess.get("run_state") == run_state
        and sess.get("cwd") == cwd
    ):
        return
    pid = int(cached_pid) if (same_pane and pid_live and not force_refresh) else transport.find_agent_pid(agent)
    store.register_session(
        repo_root,
        agent,
        convo_id,
        pid=pid,
        terminal=term_info.get("terminal"),
        window_id=term_info.get("window_id"),
        listen_on=term_info.get("listen_on"),
        tmux_socket=term_info.get("tmux_socket"),
        wezterm_socket=term_info.get("wezterm_socket"),
        cwd=cwd,
        run_state=run_state,
        clear_stale_pid=True,
    )


def _extract_mcp_tool(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
    """Identify wrapped or direct munchkin_* MCP tool calls; returns (is_wrapper, mcp_tool_name)."""
    is_wrapper = tool_name == "call_mcp_tool" or tool_name.endswith(":call_mcp_tool")
    if is_wrapper:
        server_name = str(args.get("ServerName") or args.get("server_name") or "").lower()
        inner_name = str(args.get("ToolName") or args.get("tool_name") or "").lower()
        if not inner_name.startswith("munchkin_") and "munchkin" not in server_name:
            return False, ""
        return True, inner_name
    if tool_name.startswith("mcp__") and "__munchkin_" in tool_name:
        return False, tool_name.split("__")[-1]
    if tool_name.startswith("munchkin_") or ":munchkin_" in tool_name:
        return False, tool_name.split(":")[-1]
    return False, ""


def _handle_munchkin_mcp_pretool(
    tool_name: str,
    args: dict[str, Any],
    convo_id: str,
    repo_root: Path,
    cwd: str | None,
    st: dict[str, Any],
    payload_root_convo: str | None = None,
    *,
    agent: str = "agy",
    is_paused: bool = False,
    refresh_payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Detect direct or wrapped munchkin_* calls, enforce gates, and inject convo_id."""
    is_wrapper, mcp_tool = _extract_mcp_tool(tool_name, args)
    if not mcp_tool:
        return None

    overwrite: dict[str, Any] | None = None
    updated_input: dict[str, Any] | None = None
    effective_convo = str(payload_root_convo or convo_id)
    if is_wrapper and effective_convo and mcp_tool.startswith("munchkin_"):
        args_key = "Arguments" if "Arguments" in args else ("arguments" if "arguments" in args else "Arguments")
        raw_args = args.get(args_key)
        parsed_args: dict[str, Any] | None = None
        if raw_args is None:
            parsed_args = {}
        elif isinstance(raw_args, dict):
            parsed_args = dict(raw_args)
        elif isinstance(raw_args, str):
            with suppress(json.JSONDecodeError):
                loaded = json.loads(raw_args) if raw_args.strip() else {}
                if isinstance(loaded, dict):
                    parsed_args = loaded
        if parsed_args is not None:
            fields = _MCP_CONVO_FIELDS.get(mcp_tool)
            if fields is not None:
                agent_f, convo_f = fields
                parsed_args[agent_f] = agent
                parsed_args[convo_f] = effective_convo
            overwrite = {args_key: parsed_args if isinstance(raw_args, (dict, type(None))) else json.dumps(parsed_args)}
    elif not is_wrapper and agent == "claude" and effective_convo:
        fields = _MCP_CONVO_FIELDS.get(mcp_tool)
        if fields is not None:
            agent_f, convo_f = fields
            updated_input = dict(args)
            updated_input[agent_f] = agent
            updated_input[convo_f] = effective_convo

    if refresh_payload is None and payload_root_convo:
        refresh_payload = {"rootConversationId": payload_root_convo}

    def _finish(decision: str, reason: str | None = None) -> dict[str, Any]:
        resp: dict[str, Any] = {"decision": decision, "_is_munchkin_mcp": True}
        if reason is not None:
            resp["reason"] = reason
        if overwrite:
            resp["overwrite"] = overwrite
        if updated_input is not None:
            resp["_updated_input"] = updated_input
        return resp

    if is_paused:
        _refresh_session(repo_root, convo_id, cwd, "running", refresh_payload, agent=agent, state=st)
        return _finish("allow")

    for gate_name, (headless_reason, ask_reason) in _GATED_MCP_TOOLS.items():
        if gate_name in mcp_tool:
            if os.environ.get("MUNCHKIN_HEADLESS") == "1":
                return _finish("deny", headless_reason)
            _refresh_session(repo_root, convo_id, cwd, "awaiting_permission", refresh_payload, agent=agent, state=st)
            return _finish("force_ask", ask_reason)

    _refresh_session(repo_root, convo_id, cwd, "running", refresh_payload, agent=agent, state=st)
    return _finish("allow")


def _payload_has_bg_task(payload: dict[str, Any], tool_name: str = "", args: dict[str, Any] | None = None) -> bool:
    """Detect active background tasks or backgrounded tool calls so Stop allows waiting."""
    for k in ("activeTasks", "backgroundTasks", "pendingTasks"):
        v = payload.get(k)
        if (isinstance(v, list) and v) or (isinstance(v, int) and v > 0):
            return True
    if tool_name in {"invoke_subagent", "run_workflow"}:
        return True
    if tool_name in {"bash", "agent", "task"} and bool((args or {}).get("run_in_background")):
        return True
    if tool_name in SHELL_TOOLS or tool_name in {"agent", "task"}:
        if payload.get("background") or ((payload.get("toolCall") or {}).get("args") or {}).get("IsDaemon"):
            return True
        for k in ("output", "result", "toolResult", "response", "tool_response"):
            v = payload.get(k)
            if v is not None:
                text = (v if isinstance(v, str) else json.dumps(v)).lower()
                if "running as a background task" in text or "background task with task id" in text or "run_in_background" in text:
                    return True
    return False


def _handle_pre_invocation(
    repo_root: Path,
    convo_id: str,
    cwd: str | None,
    payload: dict[str, Any],
    *,
    agent: str = "agy",
) -> dict[str, Any]:
    if not convo_id:
        return {}
    track = _should_track_session(convo_id, payload)
    term_info = transport.detect_terminal_env() if track else None
    inbox_items: list[dict[str, Any]] = []
    is_new_turn = True if agent == "claude" else (payload.get("invocationNum") == 1)
    try:
        with store._locked_state(repo_root) as st:
            sk = store.session_key(agent, convo_id)
            if track and term_info is not None:
                sessions = st.setdefault("sessions", {})
                entry = dict(sessions.get(sk, {}))
                same_pane = (
                    entry.get("terminal") == term_info.get("terminal")
                    and entry.get("window_id") == term_info.get("window_id")
                    and entry.get("listen_on") == term_info.get("listen_on")
                    and entry.get("tmux_socket") == term_info.get("tmux_socket")
                    and entry.get("wezterm_socket") == term_info.get("wezterm_socket")
                )
                cached_pid = entry.get("pid")
                pid_live = False
                if cached_pid and not isinstance(cached_pid, bool):
                    with suppress(TypeError, ValueError):
                        pid_live = transport.pid_alive(int(cached_pid))
                pid = int(cached_pid) if (same_pane and pid_live) else transport.find_agent_pid(agent)
                for tk in ("terminal", "window_id", "listen_on", "tmux_socket", "wezterm_socket"):
                    if term_info.get(tk) is None:
                        entry.pop(tk, None)
                    else:
                        entry[tk] = term_info[tk]
                entry.update({"agent": agent, "convo_id": convo_id, "cwd": cwd, "run_state": "running"})
                if pid is not None:
                    entry["pid"] = pid
                else:
                    entry.pop("pid", None)
                entry["updated_at"] = time.time()
                sessions[sk] = entry
            if is_new_turn:
                st.get("bg_task_awaits", {}).pop(sk, None)
                st.get("stop_retries", {}).pop(sk, None)
            inbox_items = list(st.get("consults", {}).get("inbox", {}).pop(sk, []))
    except store.MunchkinError:
        return {}

    if not inbox_items:
        return {}
    lines = ["Munchkin async consult replies received:"] + [
        f"- Issue #{it.get('issue_id')} ({it.get('from_agent')}/{it.get('from_convo_id')}): {it.get('answer')}"
        for it in inbox_items
    ]
    lines.append("Incorporate these replies into your task; call munchkin_get_issue(issue_id=...) if you need full issue/transcript context.")
    joined = "\n".join(lines)
    if agent == "claude":
        return {"_additional_context": joined}
    return {"injectSteps": [{"systemMessage": {"systemMessage": joined}}]}


def _handle_pre_tool_use(
    repo_root: Path,
    convo_id: str,
    cwd: str | None,
    payload: dict[str, Any],
    *,
    agent: str = "agy",
) -> dict[str, Any]:
    st = store.read_state(repo_root)
    tool_name, args = _extract_tool_call(payload, agent)
    root_convo = str(payload.get("rootConversationId") or convo_id)
    effective_convo = root_convo or convo_id
    paused = store.is_paused(st, agent, effective_convo)

    mcp_resp = _handle_munchkin_mcp_pretool(
        tool_name,
        args,
        convo_id,
        repo_root,
        cwd,
        st,
        payload_root_convo=root_convo,
        agent=agent,
        is_paused=paused,
        refresh_payload=payload,
    )
    if mcp_resp is not None:
        return mcp_resp

    if paused:
        _refresh_session(repo_root, convo_id, cwd, "running", payload, agent=agent, state=st)
        return {"decision": "allow"}

    resp: dict[str, Any] = {"decision": "allow"}
    run_state = "running"

    if tool_name in ALL_FILE_WRITE_TOOLS:
        target = _extract_target_path(args, Path(cwd) if cwd else repo_root)
        if target is not None and _is_protected_path(target, repo_root):
            prot_msg = (
                "Munchkin: never edit .munchkin/, .agents/plugins/munchkin/, or .claude/rules/munchkin.md directly; use munchkin_* MCP tools."
                if agent == "claude"
                else 'Munchkin: never edit .munchkin/ or .agents/plugins/munchkin/ directly; use munchkin_* MCP tools (ServerName="munchkin_munchkin").'
            )
            resp = {"decision": "deny", "reason": prot_msg}
        elif not _has_staged_issues(repo_root, agent, effective_convo):
            resp = {"decision": "deny", "reason": "Munchkin edit lock: staged/ is empty. Propose an issue via munchkin_create_issue(title, issue_summary, proposed_fix, user_message) and wait for :MunchkinStage."}
        elif target is not None:
            rel = _repo_relpath(target, repo_root)
            if not rel.startswith(".."):
                cols = store.find_file_collisions(repo_root, agent, effective_convo, rel)
                if cols:
                    owners = ", ".join(f"#{c['id']} ({c['agent']}/{str(c.get('convo_id', ''))[:8]})" for c in cols)
                    if os.environ.get("MUNCHKIN_HEADLESS") == "1":
                        return {"decision": "deny", "reason": f"Munchkin file collision (headless): skip '{rel}', already touched by staged issue(s) {owners}; inspect via munchkin_get_issue and note conflict in munchkin_update_staging."}
                    resp = {"decision": "ask", "reason": f"Munchkin file collision: '{rel}' is already touched by staged issue(s) {owners}. Confirm edit?"}
                    run_state = "awaiting_permission"
    elif tool_name in SHELL_TOOLS:
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        if _commands_mutate_munchkin(cmd):
            resp = {"decision": "deny", "reason": "Munchkin: never mutate .munchkin/, .agents/plugins/munchkin/, or .claude/rules/munchkin.md via shell; use munchkin_* MCP tools."}
        elif not _has_staged_issues(repo_root, agent, effective_convo) and not is_readonly_shell(cmd):
            resp = {"decision": "ask", "reason": "Munchkin edit lock active (staged/ is empty): confirm non-read-only shell command."}
            run_state = "awaiting_permission"

    _refresh_session(repo_root, convo_id, cwd, run_state, payload, agent=agent, state=st)
    return resp


def _handle_post_tool_use(
    repo_root: Path,
    convo_id: str,
    cwd: str | None,
    payload: dict[str, Any],
    *,
    agent: str = "agy",
) -> dict[str, Any]:
    if not convo_id or payload.get("error") or payload.get("is_error"):
        return {}
    effective_convo = str(payload.get("rootConversationId") or convo_id)
    st = store.read_state(repo_root)
    eff_sk = store.session_key(agent, effective_convo)
    eff_sess = (st.get("sessions") or {}).get(eff_sk)
    if isinstance(eff_sess, dict) and eff_sess.get("run_state") == "awaiting_permission" and not payload.get("agent_id"):
        _refresh_session(repo_root, effective_convo, cwd, "running", None, agent=agent, state=st)

    tool_name, args = _extract_tool_call(payload, agent)
    is_write = tool_name in ALL_FILE_WRITE_TOOLS
    is_bg = _payload_has_bg_task(payload, tool_name, args)
    if not is_write and not is_bg:
        return {}
    if store.is_paused(st, agent, effective_convo):
        return {}
    if is_bg:
        with store._locked_state(repo_root) as locked:
            locked.setdefault("bg_task_awaits", {})[eff_sk] = True
            if effective_convo != convo_id:
                locked["bg_task_awaits"][store.session_key(agent, convo_id)] = True
    if is_write:
        target = _extract_target_path(args, Path(cwd) if cwd else repo_root)
        if target is not None and not _is_protected_path(target, repo_root):
            rel = _repo_relpath(target, repo_root)
            if not rel.startswith(".."):
                store.record_touched_file(repo_root, agent, effective_convo, rel)
    return {}


def _spawn_queue_flush(repo_root: Path, agent: str, convo_id: str) -> None:
    """Spawn a detached delayed queue flush after an idle Stop transition."""
    if os.environ.get("MUNCHKIN_NO_AUTO_FLUSH") == "1" or os.environ.get("MUNCHKIN_HEADLESS") == "1":
        return
    py_dir = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    parts = [p for p in existing_pp.split(os.pathsep) if p]
    if py_dir not in parts:
        env["PYTHONPATH"] = os.pathsep.join([py_dir, *parts]) if parts else py_dir
    with suppress(OSError):
        subprocess.Popen(
            [
                sys.executable or "python3",
                "-m",
                "munchkin.cli",
                "flush",
                "--repo",
                str(repo_root),
                "--agent",
                agent,
                "--convo",
                convo_id,
                "--delay",
                "0.8",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )


def _handle_stop(
    repo_root: Path,
    convo_id: str,
    cwd: str | None,
    payload: dict[str, Any],
    *,
    agent: str = "agy",
) -> dict[str, Any]:
    st = store.read_state(repo_root)
    if not convo_id or store.is_paused(st, agent, convo_id):
        _refresh_session(repo_root, convo_id, cwd, "idle", payload, agent=agent, state=st)
        return {"decision": "allow"}

    sk = store.session_key(agent, convo_id)
    if _payload_has_bg_task(payload) or st.get("bg_task_awaits", {}).get(sk):
        if sk in (st.get("bg_task_awaits") or {}):
            with store._locked_state(repo_root) as locked:
                locked.get("bg_task_awaits", {}).pop(sk, None)
        _refresh_session(repo_root, convo_id, cwd, "idle", payload, agent=agent, state=st)
        return {"decision": "allow"}

    queued_items = list((st.get("dispatch_queue") or {}).get(sk) or [])
    queued_update_ids = {
        int(i)
        for it in queued_items
        if isinstance(it, dict) and it.get("kind") in {"stage", "process", "generic"}
        for i in (it.get("issue_ids") or [])
    }
    queued_reply_ids = {
        int(i)
        for it in queued_items
        if isinstance(it, dict) and it.get("kind") in {"chat", "generic"}
        for i in (it.get("issue_ids") or [])
    }
    has_queued_assess = any(isinstance(it, dict) and it.get("kind") == "assess" for it in queued_items)
    has_queued_interrogate = any(isinstance(it, dict) and it.get("kind") == "interrogate" for it in queued_items)

    def _allow_idle(cur_state: dict[str, Any] | None = None) -> dict[str, Any]:
        _refresh_session(repo_root, convo_id, cwd, "idle", payload, agent=agent, state=cur_state)
        if queued_items:
            _spawn_queue_flush(repo_root, agent, convo_id)
        return {"decision": "allow"}

    pending_map = st.get("pending_updates", {})
    reply_map = st.get("pending_replies", {})
    interrogations = st.get("interrogations", {})
    pending_ints = [] if has_queued_interrogate else [
        (sid, s.get("status"))
        for sid, s in sorted(interrogations.items())
        if isinstance(s, dict)
        and s.get("agent") == agent
        and s.get("convo_id") == convo_id
        and s.get("status") in {"awaiting_agent", "closing"}
    ]
    pending_assesses = [] if has_queued_assess else [
        (pkey, str(pinfo.get("target") or pkey), [str(f) for f in (pinfo.get("files") or [])])
        for pkey, pinfo in sorted((st.get("pending_assessments") or {}).items())
        if isinstance(pinfo, dict)
        and pinfo.get("agent") == agent
        and pinfo.get("convo_id") == convo_id
    ]
    if not pending_map and not reply_map and not pending_ints and not pending_assesses:
        return _allow_idle(st)

    all_owned = store.scan_issues(repo_root, agent=agent, convo_id=convo_id) if (pending_map or reply_map) else []
    awaits = set(st.get("consults", {}).get("open_awaits", {}).get(sk, []))
    missing = [
        r.id for r in all_owned
        if r.bucket == "staged"
        and pending_map.get(str(r.id))
        and str(r.id) not in awaits
        and r.id not in queued_update_ids
    ]
    missing_replies = [
        r.id for r in all_owned
        if reply_map.get(str(r.id))
        and str(r.id) not in awaits
        and r.id not in queued_reply_ids
    ]
    if not missing and not missing_replies and not pending_ints and not pending_assesses:
        return _allow_idle(st)

    with store._locked_state(repo_root) as locked:
        sr = locked.setdefault("stop_retries", {})
        retries = int(sr.get(sk, 0))
        if retries >= MAX_STOP_RETRIES:
            sr.pop(sk, None)
            pu = locked.get("pending_updates")
            if isinstance(pu, dict):
                for iid in missing:
                    pu.pop(str(iid), None)
            pr = locked.get("pending_replies")
            if isinstance(pr, dict):
                for iid in missing_replies:
                    pr.pop(str(iid), None)
            pa = locked.get("pending_assessments")
            if isinstance(pa, dict):
                for pkey, _, _ in pending_assesses:
                    pinfo = pa.get(pkey)
                    if isinstance(pinfo, dict) and pinfo.get("agent") == agent and pinfo.get("convo_id") == convo_id:
                        pa.pop(pkey, None)
            allow_after_cap = True
        else:
            sr[sk] = retries + 1
            allow_after_cap = False

    if allow_after_cap:
        return _allow_idle()

    prompts: list[str] = []
    if len(missing) == 1:
        prompts.append(f"call munchkin_update_staging(issue_id={missing[0]}, staging=..., files_touched=[...])")
    elif len(missing) >= 2:
        miss_ids = ", ".join(f"#{i}" for i in missing)
        prompts.append(f"call munchkin_update_staging(updates=[...]) for {miss_ids}")
    if len(missing_replies) == 1:
        prompts.append(f"call munchkin_log_reply(issue_id={missing_replies[0]}, message=...)")
    elif len(missing_replies) >= 2:
        rep_ids = ", ".join(f"#{i}" for i in missing_replies)
        prompts.append(f"call munchkin_log_reply for issues {rep_ids}")
    if pending_assesses:
        aparts: list[str] = []
        for _, lbl, rem_files in pending_assesses:
            if rem_files:
                preview = ", ".join(rem_files[:8])
                extra = f", +{len(rem_files) - 8} more" if len(rem_files) > 8 else ""
                aparts.append(f"{lbl} ({len(rem_files)} remaining: {preview}{extra})")
            else:
                aparts.append(lbl)
        joined_aparts = "; ".join(aparts)
        prompts.append(f"call munchkin_record_assessment(entries=[...]) for {joined_aparts}")
    for sid, st_code in pending_ints:
        if st_code == "closing":
            prompts.append(f"call munchkin_interrogate_finish(session_id='{sid}', summary=...) (do not ask more questions)")
        else:
            prompts.append(
                f"call munchkin_interrogate_ask(session_id='{sid}', question=...) with ONE atomic yes/no question (then end your turn) "
                f"or munchkin_interrogate_finish(session_id='{sid}', summary=...)"
            )
    _refresh_session(repo_root, convo_id, cwd, "running", payload, agent=agent, state=st)
    joined_prompts = "; ".join(prompts)
    return {"decision": "continue", "reason": f"Munchkin: {joined_prompts} before ending your turn."}


def _format_claude_output(event_name: str, resp: dict[str, Any]) -> dict[str, Any]:
    """Translate internal Munchkin hook response into Claude Code's hook JSON contract."""
    if event_name in {"SessionStart", "PostToolUse"}:
        return {}
    if event_name in {"UserPromptSubmit", "PreInvocation"}:
        ctx = resp.get("_additional_context")
        if ctx:
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": str(ctx)}}
        return {}
    if event_name == "PreToolUse":
        decision = resp.get("decision")
        reason = resp.get("reason")
        updated_input = resp.get("_updated_input")
        is_mcp = bool(resp.get("_is_munchkin_mcp"))
        if decision == "deny":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": str(reason or "Denied by Munchkin."),
                }
            }
        if decision in {"ask", "force_ask"}:
            out: dict[str, Any] = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "ask",
                    "permissionDecisionReason": str(reason or "Confirmation required by Munchkin."),
                }
            }
            if isinstance(updated_input, dict):
                out["hookSpecificOutput"]["updatedInput"] = updated_input
            return out
        if decision == "allow" and (is_mcp or isinstance(updated_input, dict)):
            out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
            if isinstance(updated_input, dict):
                out["hookSpecificOutput"]["updatedInput"] = updated_input
            return out
        return {}
    if event_name == "Stop":
        if resp.get("decision") == "continue":
            return {"decision": "block", "reason": str(resp.get("reason") or "")}
        return {}
    return {}


def handle_hook(event_name: str, payload: dict[str, Any], *, agent: str | None = None) -> dict[str, Any]:
    """Handle an agy or Claude Code lifecycle hook event and return the JSON response payload."""
    resolved_agent = _detect_agent(event_name, payload, agent)
    repo_root = resolve_repo_root(payload)
    if repo_root is None:
        if resolved_agent == "claude":
            return {}
        return {"decision": "allow"} if event_name in {"PreToolUse", "Stop"} else {}

    convo_id = _extract_convo_id(payload, resolved_agent)
    cwd = payload.get("cwd")

    resp: dict[str, Any] = {}
    if event_name == "SessionStart":
        _refresh_session(repo_root, convo_id, cwd, "idle", payload, agent=resolved_agent, force_refresh=True)
        if convo_id:
            _maybe_stamp_title(convo_id, repo_root, agent=resolved_agent)
    elif event_name in {"PreInvocation", "UserPromptSubmit"}:
        resp = _handle_pre_invocation(repo_root, convo_id, cwd, payload, agent=resolved_agent)
    elif event_name == "PreToolUse":
        resp = _handle_pre_tool_use(repo_root, convo_id, cwd, payload, agent=resolved_agent)
    elif event_name == "PostToolUse":
        resp = _handle_post_tool_use(repo_root, convo_id, cwd, payload, agent=resolved_agent)
    elif event_name == "Stop":
        resp = _handle_stop(repo_root, convo_id, cwd, payload, agent=resolved_agent)

    if resolved_agent == "claude":
        return _format_claude_output(event_name, resp)
    return {k: v for k, v in resp.items() if not str(k).startswith("_")}
