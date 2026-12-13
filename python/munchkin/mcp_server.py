"""Pure-stdlib stdio MCP JSON-RPC 2.0 server for Munchkin."""

from __future__ import annotations

import importlib
import json
import os
import select
import signal
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable

from . import store, transport

PROTOCOL_VERSION = "2024-11-05"


def _prop(spec: str | tuple[str, str] | dict[str, Any]) -> dict[str, Any]:
    if isinstance(spec, dict):
        return spec
    if spec == "bucket":
        return {"type": "string", "enum": ["issues", "staged", "fixed"]}
    if isinstance(spec, tuple):
        return {"type": spec[0], "description": spec[1]}
    return {"type": spec}


def _tool(
    name: str,
    description: str,
    props: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {k: _prop(v) for k, v in props.items()},
    }
    if required is not None:
        schema["required"] = required
    return {"name": name, "description": description, "inputSchema": schema}


_STR_ARR = {"type": "array", "items": {"type": "string"}}

TOOLS: list[dict[str, Any]] = [
    _tool(
        "munchkin_create_issue",
        "Create a new issue YAML in .munchkin/<agent>/<convo_id>/issues/.",
        {
            "title": ("string", "Short issue title (e.g. 'Fix data leaks')."),
            "issue_summary": ("string", "Concise summary of the issue."),
            "proposed_fix": ("string", "Concise summary of the proposed fix."),
            "user_message": ("string", "The user's message or request that prompted creating this issue (recorded as the first convo history entry)."),
            "agent": ("string", "Origin agent name (defaults to 'agy')."),
            "convo_id": ("string", "Origin conversation ID (defaults to active session)."),
            "assignee_agent": ("string", "Optional target agent to assign to."),
            "assignee_convo_id": ("string", "Optional target conversation ID to assign to."),
        },
        ["title", "issue_summary", "proposed_fix"],
    ),
    _tool(
        "munchkin_list_issues",
        "List all Munchkin issues across .munchkin/ with compact metadata.",
        {"agent": "string", "convo_id": "string", "bucket": "bucket"},
    ),
    _tool(
        "munchkin_search_issues",
        "Search Munchkin issues by text query across titles, summaries, fixes, and comments.",
        {"query": "string", "agent": "string", "convo_id": "string", "bucket": "bucket"},
        ["query"],
    ),
    _tool(
        "munchkin_get_issue",
        "Read the full YAML fields and optional consult transcript for an issue ID.",
        {"issue_id": "integer"},
        ["issue_id"],
    ),
    _tool(
        "munchkin_update_staging",
        "Update staging summary and files_touched on one staged issue or a batch via updates=[...].",
        {
            "issue_id": "integer",
            "staging": ("string", "Concise summary of changes made."),
            "files_touched": {**_STR_ARR, "description": "Repo-relative paths modified for this issue."},
            "updates": {
                "type": "array",
                "description": "Optional batch list of {issue_id, staging, files_touched?} updates.",
                "items": {
                    "type": "object",
                    "properties": {"issue_id": {"type": "integer"}, "staging": {"type": "string"}, "files_touched": _STR_ARR},
                    "required": ["issue_id", "staging"],
                },
            },
        },
        [],
    ),
    _tool(
        "munchkin_sync_comments",
        "Sync terminal-side user feedback into staging_comments and record its hash.",
        {"issue_id": "integer", "staging_comments": "string"},
        ["issue_id", "staging_comments"],
    ),
    _tool(
        "munchkin_mark_fixed",
        "Move a staged issue to fixed/ (gated by user approval hook).",
        {"issue_id": "integer"},
        ["issue_id"],
    ),
    _tool(
        "munchkin_drop_issue",
        "Request dropping/deleting an obsolete or superseded issue YAML (gated by user approval hook).",
        {"issue_id": "integer", "reason": ("string", "Why the issue is being dropped or superseded.")},
        ["issue_id"],
    ),
    _tool(
        "munchkin_ask_agent",
        "Asynchronously ask another agent conversation a question about an issue via consults/<id>.convo.txt.",
        {
            "issue_id": "integer",
            "target_agent": "string",
            "target_convo_id": "string",
            "question": "string",
            "caller_agent": "string",
            "caller_convo_id": "string",
        },
        ["issue_id", "target_agent", "target_convo_id", "question"],
    ),
    _tool(
        "munchkin_reply_consult",
        "Reply to an async consultation in consults/<id>.convo.txt and notify/queue the caller.",
        {
            "issue_id": "integer",
            "reply_to_agent": "string",
            "reply_to_convo_id": "string",
            "answer": "string",
            "responder_agent": "string",
            "responder_convo_id": "string",
        },
        ["issue_id", "reply_to_agent", "reply_to_convo_id", "answer"],
    ),
    _tool(
        "munchkin_log_reply",
        "Log a concise agent reply (and optional terminal-side user message) into consults/<id>.convo.txt and clear pending reply status.",
        {
            "issue_id": "integer",
            "message": ("string", "Concise summary of the agent's reply regarding this issue."),
            "user_message": ("string", "Optional terminal-side user prompt/feedback about this issue."),
            "agent": "string",
            "convo_id": "string",
        },
        ["issue_id", "message"],
    ),
]


def _resolve_caller(
    repo_root: Path,
    args: dict[str, Any],
    agent_key: str = "agent",
    convo_key: str = "convo_id",
    issue_id: int | None = None,
) -> tuple[str, str]:
    agent = str(args.get(agent_key) or "agy")
    if args.get(convo_key):
        return agent, str(args[convo_key])

    sessions: list[dict[str, Any]] = []
    if store.is_initialized(repo_root):
        sessions = list(store.read_state(repo_root).get("sessions", {}).values())

    env_convo = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if env_convo:
        known_ids = {str(s.get("convo_id", "")) for s in sessions}
        if not known_ids or env_convo in known_ids:
            return agent, str(env_convo)

    if issue_id is not None:
        with suppress(store.MunchkinError):
            rec = store.get_issue(repo_root, int(issue_id))
            return rec.agent, rec.convo_id
    if sessions:
        sessions.sort(key=lambda s: float(s.get("updated_at", 0.0)), reverse=True)
        return str(sessions[0].get("agent", "agy")), str(sessions[0]["convo_id"])
    raise store.MunchkinError("Could not determine conversation ID; pass convo_id explicitly.")


def _ok_issue(rec: store.IssueRecord) -> dict[str, Any]:
    return {"ok": True, "issue": rec.summary_dict()}


def _handle_create(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    agent, convo_id = _resolve_caller(repo_root, args)
    assignee = (
        {"agent": str(args["assignee_agent"]), "convo_id": str(args["assignee_convo_id"])}
        if args.get("assignee_agent") and args.get("assignee_convo_id")
        else None
    )
    return _ok_issue(
        store.create_issue(
            repo_root,
            agent=agent,
            convo_id=convo_id,
            title=str(args["title"]),
            issue_summary=str(args["issue_summary"]),
            proposed_fix=str(args["proposed_fix"]),
            assignee=assignee,
            user_message=args.get("user_message"),
        )
    )


def _handle_get(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    iid = int(args["issue_id"])
    rec = store.get_issue(repo_root, iid)
    cpath = store.consult_path(repo_root, iid)
    consult_text = cpath.read_text(encoding="utf-8") if cpath.is_file() else ""
    return {"ok": True, "issue": {**rec.summary_dict(), "data": rec.data, "consult_transcript": consult_text}}


def _handle_update_staging(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    updates = args.get("updates")
    if isinstance(updates, list) and updates:
        return {"ok": True, "issues": [r.summary_dict() for r in store.update_staging_batch(repo_root, updates)]}
    if "issue_id" not in args or "staging" not in args:
        raise store.MunchkinError("Provide issue_id + staging or a non-empty updates list.")
    return _ok_issue(
        store.update_staging(repo_root, issue_id=int(args["issue_id"]), staging=str(args["staging"]), files_touched=args.get("files_touched"))
    )


def _handle_ask(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    iid = int(args["issue_id"])
    ca, cc = _resolve_caller(repo_root, args, agent_key="caller_agent", convo_key="caller_convo_id", issue_id=iid)
    return store.ask_agent(
        repo_root,
        issue_id=iid,
        caller_agent=ca,
        caller_convo_id=cc,
        target_agent=str(args["target_agent"]),
        target_convo_id=str(args["target_convo_id"]),
        question=str(args["question"]),
        preflight_fn=transport.preflight_target,
        dispatch_fn=transport.dispatch_target,
    )


def _handle_reply(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    iid = int(args["issue_id"])
    ra, rc = _resolve_caller(repo_root, args, agent_key="responder_agent", convo_key="responder_convo_id", issue_id=iid)
    return store.reply_consult(
        repo_root,
        issue_id=iid,
        responder_agent=ra,
        responder_convo_id=rc,
        reply_to_agent=str(args["reply_to_agent"]),
        reply_to_convo_id=str(args["reply_to_convo_id"]),
        answer=str(args["answer"]),
        preflight_fn=transport.preflight_target,
        dispatch_fn=transport.dispatch_target,
    )


def _handle_log_reply(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    iid = int(args["issue_id"])
    agent, convo_id = _resolve_caller(repo_root, args, issue_id=iid)
    return store.log_reply(
        repo_root,
        issue_id=iid,
        agent=agent,
        convo_id=convo_id,
        message=str(args["message"]),
        user_message=args.get("user_message"),
    )


_TOOL_HANDLERS: dict[str, Callable[[Path, dict[str, Any]], dict[str, Any]]] = {
    "munchkin_create_issue": _handle_create,
    "munchkin_list_issues": lambda r, a: {
        "ok": True,
        "issues": [rec.summary_dict() for rec in store.scan_issues(r, agent=a.get("agent"), convo_id=a.get("convo_id"), bucket=a.get("bucket"))],
    },
    "munchkin_search_issues": lambda r, a: {
        "ok": True,
        "issues": [rec.summary_dict() for rec in store.search_issues(r, query=str(a.get("query", "")), agent=a.get("agent"), convo_id=a.get("convo_id"), bucket=a.get("bucket"))],
    },
    "munchkin_get_issue": _handle_get,
    "munchkin_update_staging": _handle_update_staging,
    "munchkin_sync_comments": lambda r, a: _ok_issue(store.sync_comments(r, issue_id=int(a["issue_id"]), staging_comments=str(a["staging_comments"]))),
    "munchkin_mark_fixed": lambda r, a: _ok_issue(store.mark_fixed(r, issue_id=int(a["issue_id"]))),
    "munchkin_drop_issue": lambda r, a: {"ok": True, "dropped": store.drop_issues(r, [int(a["issue_id"])])["dropped"], "reason": str(a.get("reason") or "")},
    "munchkin_ask_agent": _handle_ask,
    "munchkin_reply_consult": _handle_reply,
    "munchkin_log_reply": _handle_log_reply,
}


def _call_tool(repo_root: Path, name: str, args: dict[str, Any]) -> dict[str, Any]:
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        raise store.MunchkinError(f"Unknown tool: {name}")
    return handler(repo_root, args)


def _rpc_ok(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_err(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def handle_rpc_message(repo_root: Path, msg: dict[str, Any]) -> dict[str, Any] | None:
    """Handle one JSON-RPC 2.0 request/notification."""
    msg_id = msg.get("id")
    if msg_id is None:
        return None
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if method == "initialize":
        return _rpc_ok(
            msg_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "munchkin", "version": "0.1.0"},
            },
        )
    if method == "ping":
        return _rpc_ok(msg_id, {})
    if method == "tools/list":
        return _rpc_ok(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        raw_args = params.get("arguments")
        try:
            if isinstance(raw_args, str):
                args = json.loads(raw_args) if raw_args.strip() else {}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}
            res = _call_tool(repo_root, str(params.get("name", "")), args)
            return _rpc_ok(msg_id, {"content": [{"type": "text", "text": json.dumps(res, indent=2)}], "isError": False})
        except Exception as exc:
            return _rpc_ok(msg_id, {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}], "isError": True})
    return _rpc_err(msg_id, -32601, f"Method not found: {method}")


_RELOAD_ORDER = (
    "munchkin.yaml_io",
    "munchkin.plugin_gen",
    "munchkin.store",
    "munchkin.transport",
    "munchkin.hooks",
    "munchkin.mcp_server",
)


def _reload_munchkin_modules():
    """Reload Munchkin Python modules in dependency order without dropping stdio."""
    importlib.invalidate_caches()
    for mod_name in _RELOAD_ORDER:
        mod = sys.modules.get(mod_name)
        if mod is not None:
            importlib.reload(mod)
    return sys.modules[__name__]


def serve_stdio(repo_root: Path) -> int:
    """Run newline-delimited JSON-RPC 2.0 loop over stdin/stdout with hot-reload."""
    active_mod = sys.modules[__name__]
    pid = os.getpid()

    def _store_mod():
        return sys.modules.get("munchkin.store", store)

    registered = False
    reload_flag = [False]
    last_seq = 0
    last_mtime_ns: int | None = None
    sp = _store_mod().state_path(repo_root)

    def _sync_registration() -> None:
        nonlocal registered, last_seq, last_mtime_ns
        if registered or not sp.is_file():
            return
        st_mod = _store_mod()
        with suppress(Exception):
            st_mod.register_mcp_pid(repo_root, pid)
            registered = True
            last_mtime_ns = sp.stat().st_mtime_ns
            last_seq = int(st_mod.read_state(repo_root).get("mcp_reload_seq", 0))

    _sync_registration()
    sigusr1 = getattr(signal, "SIGUSR1", None)
    prev_handler = None
    if sigusr1 is not None:
        with suppress(Exception):
            prev_handler = signal.signal(sigusr1, lambda _s, _f: reload_flag.__setitem__(0, True))

    def _maybe_reload() -> None:
        nonlocal active_mod, last_seq, last_mtime_ns
        _sync_registration()
        triggered = reload_flag[0]
        reload_flag[0] = False
        cur_seq = last_seq
        if sp.is_file():
            with suppress(Exception):
                cur_mtime = sp.stat().st_mtime_ns
                if triggered or cur_mtime != last_mtime_ns:
                    last_mtime_ns = cur_mtime
                    cur_seq = int(_store_mod().read_state(repo_root).get("mcp_reload_seq", 0))
                    triggered = triggered or (cur_seq > last_seq)
        if not triggered:
            return
        last_seq = max(last_seq, cur_seq)
        try:
            active_mod = active_mod._reload_munchkin_modules()
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}) + "\n")
            sys.stdout.flush()
        except Exception as exc:
            sys.stderr.write(f"munchkin mcp: reload failed: {exc}\n")

    def _dispatch_line(raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"munchkin mcp: invalid JSON: {exc}\n")
            return
        _maybe_reload()
        resp = active_mod.handle_rpc_message(repo_root, msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()

    try:
        try:
            fd = sys.stdin.fileno()
        except Exception:
            fd = None

        if fd is None:
            for raw_line in sys.stdin:
                _dispatch_line(raw_line)
        else:
            buf = bytearray()
            while True:
                _maybe_reload()
                while b"\n" in buf:
                    line_bytes, _, rest = buf.partition(b"\n")
                    buf = bytearray(rest)
                    _dispatch_line(line_bytes.decode("utf-8", errors="replace"))
                try:
                    ready, _, _ = select.select([fd], [], [], 0.25)
                except InterruptedError:
                    continue
                except (OSError, ValueError):
                    break
                if not ready:
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except InterruptedError:
                    continue
                except OSError:
                    break
                if chunk == b"":
                    if buf.strip():
                        _dispatch_line(buf.decode("utf-8", errors="replace"))
                    break
                buf.extend(chunk)
    finally:
        if sigusr1 is not None and prev_handler is not None:
            with suppress(Exception):
                signal.signal(sigusr1, prev_handler)
        with suppress(Exception):
            _store_mod().unregister_mcp_pid(repo_root, pid)
    return 0
