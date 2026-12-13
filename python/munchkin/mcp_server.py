"""Pure-stdlib stdio MCP JSON-RPC 2.0 server for Munchkin."""

from __future__ import annotations

import importlib
import json
import os
import select
import signal
import sys
from pathlib import Path
from typing import Any

from . import store, transport

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "munchkin_create_issue",
        "description": "Create a new issue YAML in .munchkin/<agent>/<convo_id>/issues/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short issue title (e.g. 'Fix data leaks')."},
                "issue_summary": {"type": "string", "description": "Concise summary of the issue."},
                "proposed_fix": {"type": "string", "description": "Concise summary of the proposed fix."},
                "user_message": {"type": "string", "description": "The user's message or request that prompted creating this issue (recorded as the first convo history entry)."},
                "agent": {"type": "string", "description": "Origin agent name (defaults to 'agy')."},
                "convo_id": {"type": "string", "description": "Origin conversation ID (defaults to active session)."},
                "assignee_agent": {"type": "string", "description": "Optional target agent to assign to."},
                "assignee_convo_id": {"type": "string", "description": "Optional target conversation ID to assign to."},
            },
            "required": ["title", "issue_summary", "proposed_fix"],
        },
    },
    {
        "name": "munchkin_list_issues",
        "description": "List all Munchkin issues across .munchkin/ with compact metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string"},
                "convo_id": {"type": "string"},
                "bucket": {"type": "string", "enum": ["issues", "staged", "fixed"]},
            },
        },
    },
    {
        "name": "munchkin_search_issues",
        "description": "Search Munchkin issues by text query across titles, summaries, fixes, and comments.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "agent": {"type": "string"},
                "convo_id": {"type": "string"},
                "bucket": {"type": "string", "enum": ["issues", "staged", "fixed"]},
            },
            "required": ["query"],
        },
    },
    {
        "name": "munchkin_get_issue",
        "description": "Read the full YAML fields and optional consult transcript for an issue ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "integer"},
            },
            "required": ["issue_id"],
        },
    },
    {
        "name": "munchkin_update_staging",
        "description": "Update staging summary and files_touched on one staged issue or a batch via updates=[...].",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "integer"},
                "staging": {"type": "string", "description": "Concise summary of changes made."},
                "files_touched": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Repo-relative paths modified for this issue.",
                },
                "updates": {
                    "type": "array",
                    "description": "Optional batch list of {issue_id, staging, files_touched?} updates.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "issue_id": {"type": "integer"},
                            "staging": {"type": "string"},
                            "files_touched": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "required": ["issue_id", "staging"],
                    },
                },
            },
            "required": [],
        },
    },
    {
        "name": "munchkin_sync_comments",
        "description": "Sync terminal-side user feedback into staging_comments and record its hash.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "integer"},
                "staging_comments": {"type": "string"},
            },
            "required": ["issue_id", "staging_comments"],
        },
    },
    {
        "name": "munchkin_mark_fixed",
        "description": "Move a staged issue to fixed/ (gated by user approval hook).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "integer"},
            },
            "required": ["issue_id"],
        },
    },
    {
        "name": "munchkin_drop_issue",
        "description": "Request dropping/deleting an obsolete or superseded issue YAML (gated by user approval hook).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "integer"},
                "reason": {"type": "string", "description": "Why the issue is being dropped or superseded."},
            },
            "required": ["issue_id"],
        },
    },
    {
        "name": "munchkin_ask_agent",
        "description": "Asynchronously ask another agent conversation a question about an issue via consults/<id>.convo.txt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "integer"},
                "target_agent": {"type": "string"},
                "target_convo_id": {"type": "string"},
                "question": {"type": "string"},
                "caller_agent": {"type": "string"},
                "caller_convo_id": {"type": "string"},
            },
            "required": ["issue_id", "target_agent", "target_convo_id", "question"],
        },
    },
    {
        "name": "munchkin_reply_consult",
        "description": "Reply to an async consultation in consults/<id>.convo.txt and notify/queue the caller.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "integer"},
                "reply_to_agent": {"type": "string"},
                "reply_to_convo_id": {"type": "string"},
                "answer": {"type": "string"},
                "responder_agent": {"type": "string"},
                "responder_convo_id": {"type": "string"},
            },
            "required": ["issue_id", "reply_to_agent", "reply_to_convo_id", "answer"],
        },
    },
    {
        "name": "munchkin_log_reply",
        "description": "Log a concise agent reply (and optional terminal-side user message) into consults/<id>.convo.txt and clear pending reply status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "integer"},
                "message": {"type": "string", "description": "Concise summary of the agent's reply regarding this issue."},
                "user_message": {"type": "string", "description": "Optional terminal-side user prompt/feedback about this issue."},
                "agent": {"type": "string"},
                "convo_id": {"type": "string"},
            },
            "required": ["issue_id", "message"],
        },
    },
]


def _resolve_caller(
    repo_root: Path,
    args: dict[str, Any],
    agent_key: str = "agent",
    convo_key: str = "convo_id",
    issue_id: int | None = None,
) -> tuple[str, str]:
    agent = args.get(agent_key) or "agy"
    convo_id = args.get(convo_key)
    if convo_id:
        return str(agent), str(convo_id)

    env_convo = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    sessions: list[dict[str, Any]] = []
    if store.is_initialized(repo_root):
        sessions = list(store.read_state(repo_root).get("sessions", {}).values())

    if env_convo:
        known_ids = {str(s.get("convo_id", "")) for s in sessions}
        if not known_ids or env_convo in known_ids:
            return str(agent), str(env_convo)

    if issue_id is not None:
        try:
            rec = store.get_issue(repo_root, int(issue_id))
            return rec.agent, rec.convo_id
        except store.MunchkinError:
            pass
    if sessions:
        sessions.sort(key=lambda s: float(s.get("updated_at", 0.0)), reverse=True)
        return str(sessions[0].get("agent", "agy")), str(sessions[0]["convo_id"])
    raise store.MunchkinError("Could not determine conversation ID; pass convo_id explicitly.")


def _call_tool(repo_root: Path, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "munchkin_create_issue":
        agent, convo_id = _resolve_caller(repo_root, args)
        assignee = None
        if args.get("assignee_agent") and args.get("assignee_convo_id"):
            assignee = {
                "agent": str(args["assignee_agent"]),
                "convo_id": str(args["assignee_convo_id"]),
            }
        rec = store.create_issue(
            repo_root,
            agent=agent,
            convo_id=convo_id,
            title=str(args["title"]),
            issue_summary=str(args["issue_summary"]),
            proposed_fix=str(args["proposed_fix"]),
            assignee=assignee,
            user_message=args.get("user_message"),
        )
        return {"ok": True, "issue": rec.summary_dict()}

    if name == "munchkin_list_issues":
        recs = store.scan_issues(
            repo_root,
            agent=args.get("agent"),
            convo_id=args.get("convo_id"),
            bucket=args.get("bucket"),
        )
        return {"ok": True, "issues": [r.summary_dict() for r in recs]}

    if name == "munchkin_search_issues":
        recs = store.search_issues(
            repo_root,
            query=str(args.get("query", "")),
            agent=args.get("agent"),
            convo_id=args.get("convo_id"),
            bucket=args.get("bucket"),
        )
        return {"ok": True, "issues": [r.summary_dict() for r in recs]}

    if name == "munchkin_get_issue":
        issue_id = int(args["issue_id"])
        rec = store.get_issue(repo_root, issue_id)
        cpath = store.consult_path(repo_root, issue_id)
        consult_text = cpath.read_text(encoding="utf-8") if cpath.is_file() else ""
        return {
            "ok": True,
            "issue": {
                **rec.summary_dict(),
                "data": rec.data,
                "consult_transcript": consult_text,
            },
        }

    if name == "munchkin_update_staging":
        updates = args.get("updates")
        if isinstance(updates, list) and len(updates) > 0:
            recs = store.update_staging_batch(repo_root, updates)
            return {"ok": True, "issues": [r.summary_dict() for r in recs]}
        if "issue_id" not in args or "staging" not in args:
            raise store.MunchkinError("Provide issue_id + staging or a non-empty updates list.")
        rec = store.update_staging(
            repo_root,
            issue_id=int(args["issue_id"]),
            staging=str(args["staging"]),
            files_touched=args.get("files_touched"),
        )
        return {"ok": True, "issue": rec.summary_dict()}

    if name == "munchkin_sync_comments":
        rec = store.sync_comments(
            repo_root,
            issue_id=int(args["issue_id"]),
            staging_comments=str(args["staging_comments"]),
        )
        return {"ok": True, "issue": rec.summary_dict()}

    if name == "munchkin_mark_fixed":
        rec = store.mark_fixed(repo_root, issue_id=int(args["issue_id"]))
        return {"ok": True, "issue": rec.summary_dict()}

    if name == "munchkin_drop_issue":
        res = store.drop_issues(repo_root, [int(args["issue_id"])])
        return {"ok": True, "dropped": res["dropped"], "reason": str(args.get("reason") or "")}

    if name == "munchkin_ask_agent":
        issue_id = int(args["issue_id"])
        caller_agent, caller_convo = _resolve_caller(
            repo_root, args, agent_key="caller_agent", convo_key="caller_convo_id", issue_id=issue_id
        )
        return store.ask_agent(
            repo_root,
            issue_id=issue_id,
            caller_agent=caller_agent,
            caller_convo_id=caller_convo,
            target_agent=str(args["target_agent"]),
            target_convo_id=str(args["target_convo_id"]),
            question=str(args["question"]),
            preflight_fn=transport.preflight_target,
            dispatch_fn=transport.dispatch_target,
        )

    if name == "munchkin_reply_consult":
        issue_id = int(args["issue_id"])
        resp_agent, resp_convo = _resolve_caller(
            repo_root, args, agent_key="responder_agent", convo_key="responder_convo_id", issue_id=issue_id
        )
        return store.reply_consult(
            repo_root,
            issue_id=issue_id,
            responder_agent=resp_agent,
            responder_convo_id=resp_convo,
            reply_to_agent=str(args["reply_to_agent"]),
            reply_to_convo_id=str(args["reply_to_convo_id"]),
            answer=str(args["answer"]),
            preflight_fn=transport.preflight_target,
            dispatch_fn=transport.dispatch_target,
        )

    if name == "munchkin_log_reply":
        issue_id = int(args["issue_id"])
        agent, convo_id = _resolve_caller(repo_root, args, issue_id=issue_id)
        return store.log_reply(
            repo_root,
            issue_id=issue_id,
            agent=agent,
            convo_id=convo_id,
            message=str(args["message"]),
            user_message=args.get("user_message"),
        )

    raise store.MunchkinError(f"Unknown tool: {name}")


def handle_rpc_message(repo_root: Path, msg: dict[str, Any]) -> dict[str, Any] | None:
    """Handle one JSON-RPC 2.0 request/notification."""
    msg_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    # Notifications (no id) do not receive a response
    if msg_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "munchkin", "version": "0.1.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = str(params.get("name", ""))
        raw_args = params.get("arguments")
        try:
            if isinstance(raw_args, str):
                args = json.loads(raw_args) if raw_args.strip() else {}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}
            res = _call_tool(repo_root, tool_name, args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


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
    if _store_mod().is_initialized(repo_root):
        try:
            _store_mod().register_mcp_pid(repo_root, pid)
            registered = True
        except Exception:
            pass
        try:
            last_mtime_ns = sp.stat().st_mtime_ns
            last_seq = int(_store_mod().read_state(repo_root).get("mcp_reload_seq", 0))
        except Exception:
            pass

    sigusr1 = getattr(signal, "SIGUSR1", None)
    prev_handler = None
    if sigusr1 is not None:
        try:
            prev_handler = signal.signal(sigusr1, lambda _signum, _frame: reload_flag.__setitem__(0, True))
        except Exception:
            prev_handler = None

    def _maybe_reload() -> None:
        nonlocal active_mod, registered, last_seq, last_mtime_ns
        st_mod = _store_mod()
        if not registered and sp.is_file():
            try:
                st_mod.register_mcp_pid(repo_root, pid)
                registered = True
                last_mtime_ns = sp.stat().st_mtime_ns
                last_seq = int(st_mod.read_state(repo_root).get("mcp_reload_seq", 0))
            except Exception:
                pass
        triggered = reload_flag[0]
        reload_flag[0] = False
        cur_seq = last_seq
        if sp.is_file():
            try:
                cur_mtime = sp.stat().st_mtime_ns
                if triggered or cur_mtime != last_mtime_ns:
                    last_mtime_ns = cur_mtime
                    cur_seq = int(st_mod.read_state(repo_root).get("mcp_reload_seq", 0))
                    if cur_seq > last_seq:
                        triggered = True
            except Exception:
                pass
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
                    _maybe_reload()
                try:
                    ready, _, _ = select.select([fd], [], [], 0.25)
                except InterruptedError:
                    _maybe_reload()
                    continue
                except (OSError, ValueError):
                    break
                if not ready:
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except InterruptedError:
                    _maybe_reload()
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
            try:
                signal.signal(sigusr1, prev_handler)
            except Exception:
                pass
        try:
            _store_mod().unregister_mcp_pid(repo_root, pid)
        except Exception:
            pass
    return 0
