"""Antigravity (`agy`) lifecycle hooks for Munchkin."""

from __future__ import annotations

import json
import os
import re
import shlex
import time
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import store, transport

HOOK_EVENTS = ("SessionStart", "PreToolUse", "PostToolUse", "PreInvocation", "Stop")

FILE_WRITE_TOOLS = frozenset(
    "edit_file write_file replace_file_content multi_replace_file_content write_to_file".split()
)
READONLY_SHELL_BINS = frozenset(
    (
        "cat echo printf ls la ll pwd head tail wc grep egrep fgrep rg fd find which command type "
        "stat file readlink realpath basename dirname sort uniq cut tr jq yq diff less env printenv "
        "uname date ps pgrep kitten true false"
    ).split()
)
READONLY_GIT_SUBCMDS = frozenset("status diff log show branch rev-parse ls-files grep blame tag".split())
MUTATION_TOKENS = frozenset(
    "rm mv cp unlink rmdir mkdir touch truncate chmod chown ln tee dd install python python3 perl ruby node sh bash zsh".split()
)

_DEVNULL_RE = re.compile(r"(?:\s|^)2>\s*/dev/null(?=\s|$)")
_MUNCHKIN_REDIR_RE = re.compile(r"(?:>>|>)\s*\S*(?:\.munchkin|plugins/munchkin)")
_SINGLE_AMP_RE = re.compile(r"(?<!&)&(?!&)")
_PIPE_SPLIT_RE = re.compile(r"\|\||&&|\|")

_MCP_CONVO_FIELDS = {
    "munchkin_create_issue": ("agent", "convo_id"),
    "munchkin_ask_agent": ("caller_agent", "caller_convo_id"),
    "munchkin_reply_consult": ("responder_agent", "responder_convo_id"),
    "munchkin_log_reply": ("agent", "convo_id"),
}
_GATED_MCP_TOOLS = {
    "munchkin_mark_fixed": (
        "Munchkin: headless runs cannot interactively approve moving issues to fixed/.",
        "Munchkin: explicit user approval required to move an issue to fixed/.",
    ),
    "munchkin_drop_issue": (
        "Munchkin: headless runs cannot interactively approve dropping issues.",
        "Munchkin: explicit user approval required to drop/delete an issue.",
    ),
    "munchkin_ask_agent": (
        "Munchkin: headless runs cannot interactively approve agent consultations.",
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
    for key in ("Path", "path", "TargetFile", "target_file", "file_path", "FilePath"):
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
    return any(
        resolved == root or root in resolved.parents
        for root in ((repo_root / ".munchkin").resolve(), (repo_root / ".agents" / "plugins" / "munchkin").resolve())
    )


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


def _is_munchkin_exclusion_only(tokens: list[str]) -> bool:
    if any(t in {"-delete", "-exec", "-execdir", "-ok", "-okdir"} for t in tokens):
        return False
    saw = False
    for i, tok in enumerate(tokens):
        if ".munchkin" not in tok and "plugins/munchkin" not in tok:
            continue
        saw = True
        if tok.startswith(("!", "--exclude", "--ignore")):
            continue
        if i >= 1 and tokens[i - 1] in {"--exclude", "--exclude-dir", "--ignore", "-I"}:
            continue
        if i >= 2 and tokens[i - 1] in {"-path", "-ipath", "-wholename", "-iwholename", "-name", "-iname"} and tokens[i - 2] in {"-not", "!"}:
            continue
        if i + 1 < len(tokens) and tokens[i + 1] == "-prune":
            continue
        return False
    return saw


def _commands_mutate_munchkin(command: str) -> bool:
    cleaned = _strip_devnull_stderr(command)
    if ".munchkin" not in cleaned and "plugins/munchkin" not in cleaned:
        return False
    if _MUNCHKIN_REDIR_RE.search(cleaned):
        return True
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        return True
    if any(os.path.basename(tok).lower() in MUTATION_TOKENS for tok in tokens):
        return True
    return False if _is_munchkin_exclusion_only(tokens) else not is_readonly_shell(cleaned)


def is_readonly_shell(command: str) -> bool:
    """Strictly allow only simple read-only shell commands/pipelines."""
    cmd = _strip_devnull_stderr(command)
    if not cmd:
        return True
    if any(ch in cmd for ch in (">", "<", "$(", "`", "\n", ";")) or _SINGLE_AMP_RE.search(cmd):
        return False
    for seg in _PIPE_SPLIT_RE.split(cmd):
        seg = seg.strip()
        if not seg:
            return False
        try:
            tokens = shlex.split(seg)
        except ValueError:
            return False
        if not tokens:
            return False
        exe = os.path.basename(tokens[0]).lower()
        if exe == "git":
            sub, idx = None, 1
            while idx < len(tokens):
                t = tokens[idx]
                if t in {"-C", "--git-dir", "--work-tree"}:
                    idx += 2
                elif t.startswith("-"):
                    idx += 1
                else:
                    sub = t
                    break
            if sub not in READONLY_GIT_SUBCMDS:
                return False
        elif exe == "sed":
            if any(t == "-i" or t.startswith("-i") for t in tokens[1:]):
                return False
        elif exe == "find":
            if any(t in {"-delete", "-exec", "-execdir", "-ok", "-okdir"} for t in tokens[1:]):
                return False
        elif exe not in READONLY_SHELL_BINS:
            return False
    return True


def _maybe_stamp_title(convo_id: str, repo_root: Path) -> None:
    """Best-effort stamp readable session title via ConversationService (1s timeout)."""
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
        recs = store.scan_issues(repo_root, agent="agy", convo_id=convo_id)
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
    root_cid = payload.get("rootConversationId") if payload else None
    return not (root_cid and str(root_cid) != convo_id)


def _refresh_session(
    repo_root: Path,
    convo_id: str,
    cwd: str | None,
    run_state: str,
    payload: dict[str, Any] | None = None,
    *,
    state: dict[str, Any] | None = None,
) -> None:
    if not _should_track_session(convo_id, payload):
        return
    term_info = transport.detect_terminal_env()
    st = state if state is not None else store.read_state(repo_root)
    sess = st.get("sessions", {}).get(store.session_key("agy", convo_id))
    cached_pid = sess.get("pid") if isinstance(sess, dict) else None
    pid_live = bool(cached_pid and transport.pid_alive(int(cached_pid)))
    if (
        isinstance(sess, dict)
        and pid_live
        and sess.get("run_state") == run_state
        and sess.get("cwd") == cwd
        and sess.get("terminal") == term_info["terminal"]
        and sess.get("window_id") == term_info["window_id"]
        and sess.get("listen_on") == term_info["listen_on"]
        and sess.get("tmux_socket") == term_info["tmux_socket"]
    ):
        return
    pid = int(cached_pid) if pid_live else transport.find_agent_pid("agy")
    store.register_session(
        repo_root,
        "agy",
        convo_id,
        pid=pid,
        terminal=term_info["terminal"],
        window_id=term_info["window_id"],
        listen_on=term_info["listen_on"],
        tmux_socket=term_info["tmux_socket"],
        cwd=cwd,
        run_state=run_state,
    )


def _handle_munchkin_mcp_pretool(
    tool_name: str,
    args: dict[str, Any],
    convo_id: str,
    repo_root: Path,
    cwd: str | None,
    st: dict[str, Any],
    payload_root_convo: str | None = None,
) -> dict[str, Any] | None:
    """Detect direct or call_mcp_tool-wrapped munchkin_* calls, enforce gates, and inject convo_id."""
    is_wrapper = tool_name == "call_mcp_tool"
    if is_wrapper:
        server_name = str(args.get("ServerName") or args.get("server_name") or "").lower()
        inner_name = str(args.get("ToolName") or args.get("tool_name") or "").lower()
        if not inner_name.startswith("munchkin_") and "munchkin" not in server_name:
            return None
        mcp_tool = inner_name
    elif "munchkin_" in tool_name:
        mcp_tool = tool_name
    else:
        return None

    overwrite: dict[str, Any] | None = None
    if is_wrapper and convo_id:
        raw_args = args.get("Arguments")
        parsed_args: dict[str, Any] | None = None
        if isinstance(raw_args, dict):
            parsed_args = dict(raw_args)
        elif isinstance(raw_args, str):
            with suppress(json.JSONDecodeError):
                loaded = json.loads(raw_args) if raw_args.strip() else {}
                if isinstance(loaded, dict):
                    parsed_args = loaded
        if parsed_args is not None:
            for prefix, fields in _MCP_CONVO_FIELDS.items():
                if mcp_tool == prefix:
                    known = {str(s.get("convo_id", "")) for s in st.get("sessions", {}).values()}
                    agent_f, convo_f = fields
                    parsed_args[agent_f] = "agy"
                    if not parsed_args.get(convo_f) or str(parsed_args.get(convo_f)) not in known:
                        parsed_args[convo_f] = str(payload_root_convo or convo_id)
                    break
            overwrite = {"Arguments": parsed_args if isinstance(raw_args, dict) else json.dumps(parsed_args)}

    refresh_payload = {"rootConversationId": payload_root_convo} if payload_root_convo else None
    for gate_name, (headless_reason, ask_reason) in _GATED_MCP_TOOLS.items():
        if gate_name in mcp_tool:
            if os.environ.get("MUNCHKIN_HEADLESS") == "1":
                return {"decision": "deny", "reason": headless_reason}
            _refresh_session(repo_root, convo_id, cwd, "awaiting_permission", refresh_payload, state=st)
            resp: dict[str, Any] = {"decision": "force_ask", "reason": ask_reason}
            if overwrite:
                resp["overwrite"] = overwrite
            return resp

    _refresh_session(repo_root, convo_id, cwd, "running", refresh_payload, state=st)
    resp = {"decision": "allow"}
    if overwrite:
        resp["overwrite"] = overwrite
    return resp


def _payload_has_bg_task(payload: dict[str, Any], tool_name: str = "") -> bool:
    """Detect active background tasks or backgrounded tool calls so Stop allows waiting."""
    for k in ("activeTasks", "backgroundTasks", "pendingTasks"):
        v = payload.get(k)
        if (isinstance(v, list) and v) or (isinstance(v, int) and v > 0):
            return True
    if tool_name in {"invoke_subagent", "run_workflow"}:
        return True
    if tool_name == "run_command":
        if payload.get("background") or ((payload.get("toolCall") or {}).get("args") or {}).get("IsDaemon"):
            return True
        for k in ("output", "result", "toolResult", "response"):
            v = payload.get(k)
            if v is not None:
                text = (v if isinstance(v, str) else json.dumps(v)).lower()
                if "running as a background task" in text or "background task with task id" in text:
                    return True
    return False


def _handle_pre_invocation(repo_root: Path, convo_id: str, cwd: str | None, payload: dict[str, Any]) -> dict[str, Any]:
    if not convo_id:
        return {}
    track = _should_track_session(convo_id, payload)
    term_info = transport.detect_terminal_env() if track else None
    inbox_items: list[dict[str, Any]] = []
    try:
        with store._locked_state(repo_root) as st:
            sk = store.session_key("agy", convo_id)
            if track and term_info is not None:
                sessions = st.setdefault("sessions", {})
                entry = dict(sessions.get(sk, {}))
                cached_pid = entry.get("pid")
                pid = int(cached_pid) if (cached_pid and transport.pid_alive(int(cached_pid))) else transport.find_agent_pid("agy")
                entry.update({"agent": "agy", "convo_id": convo_id, "cwd": cwd, "run_state": "running", **term_info})
                if pid is not None:
                    entry["pid"] = pid
                entry["updated_at"] = time.time()
                sessions[sk] = entry
            st.get("bg_task_awaits", {}).pop(sk, None)
            if payload.get("invocationNum") == 1:
                st.get("stop_retries", {}).pop(sk, None)
            inbox_items = list(st.get("consults", {}).get("inbox", {}).pop(sk, []))
    except store.MunchkinError:
        return {}

    if not inbox_items:
        return {}
    lines = ["Munchkin async consult replies received:"] + [
        f"- Issue #{it.get('issue_id')} from {it.get('from_agent')}/{it.get('from_convo_id')}: {it.get('answer')} (transcript: {it.get('consult_file')})"
        for it in inbox_items
    ]
    return {"injectSteps": [{"systemMessage": {"systemMessage": "\n".join(lines)}}]}


def _handle_pre_tool_use(repo_root: Path, convo_id: str, cwd: str | None, payload: dict[str, Any]) -> dict[str, Any]:
    st = store.read_state(repo_root)
    if store.is_paused(st, "agy", convo_id):
        _refresh_session(repo_root, convo_id, cwd, "running", payload, state=st)
        return {"decision": "allow"}

    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name", "")).lower()
    args = tool_call.get("args") or {}
    root_convo = str(payload.get("rootConversationId") or convo_id)

    mcp_resp = _handle_munchkin_mcp_pretool(tool_name, args, convo_id, repo_root, cwd, st, payload_root_convo=root_convo)
    if mcp_resp is not None:
        return mcp_resp

    resp: dict[str, Any] = {"decision": "allow"}
    run_state = "running"

    if tool_name in FILE_WRITE_TOOLS:
        target = _extract_target_path(args, Path(cwd) if cwd else repo_root)
        if target is not None and _is_protected_path(target, repo_root):
            resp = {"decision": "deny", "reason": "Munchkin: never edit .munchkin/ or .agents/plugins/munchkin/ directly; use munchkin_* MCP tools."}
        elif not _has_staged_issues(repo_root, "agy", convo_id):
            resp = {"decision": "deny", "reason": "Munchkin edit lock: staged/ is empty for this conversation. Propose an issue with munchkin_create_issue and wait for :MunchkinStage."}
        elif target is not None:
            rel = _repo_relpath(target, repo_root)
            if not rel.startswith(".."):
                cols = store.find_file_collisions(repo_root, "agy", convo_id, rel)
                if cols:
                    owners = ", ".join(f"#{c['id']} ({c['agent']}/{str(c.get('convo_id', ''))[:8]})" for c in cols)
                    if os.environ.get("MUNCHKIN_HEADLESS") == "1":
                        return {"decision": "deny", "reason": f"Munchkin file collision (headless): '{rel}' is already touched by staged issue(s) {owners}."}
                    resp = {"decision": "ask", "reason": f"Munchkin file collision: '{rel}' is already touched by staged issue(s) {owners}. Confirm edit?"}
                    run_state = "awaiting_permission"
    elif tool_name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        if _commands_mutate_munchkin(cmd):
            resp = {"decision": "deny", "reason": "Munchkin: never mutate .munchkin/ via shell commands; use munchkin_* MCP tools."}
        elif not _has_staged_issues(repo_root, "agy", convo_id) and not is_readonly_shell(cmd):
            resp = {"decision": "ask", "reason": "Munchkin edit lock active: confirm non-read-only shell command."}
            run_state = "awaiting_permission"

    _refresh_session(repo_root, convo_id, cwd, run_state, payload, state=st)
    return resp


def _handle_post_tool_use(repo_root: Path, convo_id: str, cwd: str | None, payload: dict[str, Any]) -> dict[str, Any]:
    if not convo_id or payload.get("error"):
        return {}
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name", "")).lower()
    is_write = tool_name in FILE_WRITE_TOOLS
    is_bg = _payload_has_bg_task(payload, tool_name)
    if not is_write and not is_bg:
        return {}
    if store.is_paused(store.read_state(repo_root), "agy", convo_id):
        return {}
    if is_bg:
        with store._locked_state(repo_root) as locked:
            locked.setdefault("bg_task_awaits", {})[store.session_key("agy", convo_id)] = True
    if is_write:
        target = _extract_target_path(tool_call.get("args") or {}, Path(cwd) if cwd else repo_root)
        if target is not None and not _is_protected_path(target, repo_root):
            rel = _repo_relpath(target, repo_root)
            if not rel.startswith(".."):
                store.record_touched_file(repo_root, "agy", convo_id, rel)
    return {}


def _handle_stop(repo_root: Path, convo_id: str, cwd: str | None, payload: dict[str, Any]) -> dict[str, Any]:
    st = store.read_state(repo_root)
    _refresh_session(repo_root, convo_id, cwd, "idle", payload, state=st)
    if not convo_id or store.is_paused(st, "agy", convo_id):
        return {"decision": "allow"}

    sk = store.session_key("agy", convo_id)
    if _payload_has_bg_task(payload) or st.get("bg_task_awaits", {}).get(sk):
        if sk in (st.get("bg_task_awaits") or {}):
            with store._locked_state(repo_root) as locked:
                locked.get("bg_task_awaits", {}).pop(sk, None)
        return {"decision": "allow"}

    pending_map = st.get("pending_updates", {})
    reply_map = st.get("pending_replies", {})
    if not pending_map and not reply_map:
        return {"decision": "allow"}

    all_owned = store.scan_issues(repo_root, agent="agy", convo_id=convo_id)
    awaits = set(st.get("consults", {}).get("open_awaits", {}).get(sk, []))
    missing = [r.id for r in all_owned if r.bucket == "staged" and pending_map.get(str(r.id)) and str(r.id) not in awaits]
    missing_replies = [r.id for r in all_owned if reply_map.get(str(r.id)) and str(r.id) not in awaits]
    if not missing and not missing_replies:
        return {"decision": "allow"}

    retries = int(st.get("stop_retries", {}).get(sk, 0))
    with store._locked_state(repo_root) as locked:
        sr = locked.setdefault("stop_retries", {})
        if retries >= MAX_STOP_RETRIES:
            sr.pop(sk, None)
            return {"decision": "allow"}
        sr[sk] = retries + 1

    prompts: list[str] = []
    if missing:
        prompts.append(f"update staging summary via munchkin_update_staging for issue(s) {', '.join(f'#{i}' for i in missing)}")
    if missing_replies:
        prompts.append(f"log your reply via munchkin_log_reply for issue(s) {', '.join(f'#{i}' for i in missing_replies)}")
    return {"decision": "continue", "reason": f"Munchkin: {' and '.join(prompts)} before ending your turn."}


def handle_hook(event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Handle an agy lifecycle hook event and return the JSON response payload."""
    repo_root = resolve_repo_root(payload)
    if repo_root is None:
        return {"decision": "allow"} if event_name in {"PreToolUse", "Stop"} else {}

    convo_id = str(payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "")
    cwd = payload.get("cwd")

    if event_name == "SessionStart":
        _refresh_session(repo_root, convo_id, cwd, "idle", payload)
        if convo_id:
            _maybe_stamp_title(convo_id, repo_root)
        return {}
    if event_name == "PreInvocation":
        return _handle_pre_invocation(repo_root, convo_id, cwd, payload)
    if event_name == "PreToolUse":
        return _handle_pre_tool_use(repo_root, convo_id, cwd, payload)
    if event_name == "PostToolUse":
        return _handle_post_tool_use(repo_root, convo_id, cwd, payload)
    if event_name == "Stop":
        return _handle_stop(repo_root, convo_id, cwd, payload)
    return {}
