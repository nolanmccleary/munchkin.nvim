"""Pure-stdlib stdio MCP JSON-RPC 2.0 server for Munchkin."""

from __future__ import annotations

import json
import os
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
                "capabilities": {"tools": {}},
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


def serve_stdio(repo_root: Path) -> int:
    """Run newline-delimited JSON-RPC 2.0 loop over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"munchkin mcp: invalid JSON: {exc}\n")
            continue
        resp = handle_rpc_message(repo_root, msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0
