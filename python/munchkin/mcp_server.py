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
    if required:
        schema["required"] = required
    return {"name": name, "description": description, "inputSchema": schema}


_STR_ARR = {"type": "array", "items": {"type": "string"}}
_ASSESS_ENTRY_PROPS = {
    "path": {"type": "string"},
    "intent_score": {"type": "integer"},
    "bug_confidence": {"type": "integer"},
    "summary": {"type": "string"},
    "intent_gaps": _STR_ARR,
    "bug_risks": _STR_ARR,
}

TOOLS: list[dict[str, Any]] = [
    _tool(
        "munchkin_create_issue",
        "Propose a new issue YAML in issues/.",
        {
            "title": "string",
            "issue_summary": "string",
            "proposed_fix": "string",
            "user_message": ("string", "User prompt that raised this issue (logged as first convo entry)."),
            "agent": "string",
            "convo_id": "string",
            "assignee_agent": "string",
            "assignee_convo_id": "string",
        },
        ["title", "issue_summary", "proposed_fix"],
    ),
    _tool(
        "munchkin_list_issues",
        "List issues across buckets with compact metadata.",
        {"agent": "string", "convo_id": "string", "bucket": "bucket"},
    ),
    _tool(
        "munchkin_search_issues",
        "Search issues by text across titles, summaries, fixes, and comments.",
        {"query": "string", "agent": "string", "convo_id": "string", "bucket": "bucket"},
        ["query"],
    ),
    _tool(
        "munchkin_get_issue",
        "Read full issue YAML fields and convo/consult transcript.",
        {"issue_id": "integer"},
        ["issue_id"],
    ),
    _tool(
        "munchkin_update_staging",
        "Update staging summary and exact repo-relative files_touched (single issue or batch updates=[...]).",
        {
            "issue_id": "integer",
            "staging": "string",
            "files_touched": _STR_ARR,
            "updates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"issue_id": {"type": "integer"}, "staging": {"type": "string"}, "files_touched": _STR_ARR},
                    "required": ["issue_id", "staging"],
                },
            },
        },
    ),
    _tool(
        "munchkin_sync_comments",
        "Sync terminal review feedback into staging_comments.",
        {"issue_id": "integer", "staging_comments": "string"},
        ["issue_id", "staging_comments"],
    ),
    _tool(
        "munchkin_mark_fixed",
        "Move a staged issue to fixed/ (requires interactive user approval).",
        {"issue_id": "integer"},
        ["issue_id"],
    ),
    _tool(
        "munchkin_drop_issue",
        "Delete an obsolete or superseded issue YAML (requires interactive user approval).",
        {"issue_id": "integer", "reason": "string"},
        ["issue_id"],
    ),
    _tool(
        "munchkin_ask_agent",
        "Asynchronously consult another agent conversation on an issue (requires interactive user approval).",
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
        "Reply to an async consultation and queue/deliver it to the caller.",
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
        "Log an agent reply (and optional terminal user_message) to issue convo history.",
        {
            "issue_id": "integer",
            "message": "string",
            "user_message": "string",
            "agent": "string",
            "convo_id": "string",
        },
        ["issue_id", "message"],
    ),
    _tool(
        "munchkin_get_intent",
        "Read active repo-wide intent corpus from .munchkin/intent.yaml.",
        {},
    ),
    _tool(
        "munchkin_interrogate_ask",
        "Pose ONE atomic yes/no question in an active interrogation session (max 20).",
        {
            "session_id": "string",
            "question": ("string", "Atomic yes/no proposition (no 'A or B?' / 'A and B?'; YES confirms)."),
            "obsolete_intent_id": ("integer", "Intent ID #k to confirm discarding (YES=discard, NO=keep)."),
        },
        ["session_id", "question"],
    ),
    _tool(
        "munchkin_interrogate_finish",
        "Finalize interrogation, persisting intent rules (timeless atomic statements, topic slugs) or changed issue fields.",
        {
            "session_id": "string",
            "summary": "string",
            "add_intents": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"topic": {"type": "string"}, "statement": {"type": "string"}},
                    "required": ["statement"],
                },
            },
            "update_intents": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}, "topic": {"type": "string"}, "statement": {"type": "string"}},
                    "required": ["id", "statement"],
                },
            },
            "discard_intents": {
                "type": "array",
                "description": "IDs confirmed YES via obsolete_intent_id.",
                "items": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}, "reason": {"type": "string"}},
                    "required": ["id"],
                },
            },
            "issue_summary": "string",
            "proposed_fix": "string",
            "staging": ("string", "Replacement staging notes (staged issues only; omit if unchanged)."),
        },
        ["session_id", "summary"],
    ),
    _tool(
        "munchkin_record_assessment",
        "Record calibrated scores (summary <=140c; intent_gaps/bug_risks required <90); returns remaining_count/remaining_files.",
        {
            "target": ("string", "Force-clear override; OMIT for incremental/chunked tracking."),
            "path": "string",
            "intent_score": "integer",
            "bug_confidence": "integer",
            "summary": "string",
            "intent_gaps": _STR_ARR,
            "bug_risks": _STR_ARR,
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": _ASSESS_ENTRY_PROPS,
                    "required": ["path", "intent_score", "bug_confidence"],
                },
            },
            "agent": "string",
            "convo_id": "string",
        },
    ),
]


def _opt_str_list(val: Any, field: str) -> list[str] | None:
    if val is None:
        return None
    if not isinstance(val, list):
        raise store.MunchkinError(f"{field} must be a list of strings.")
    return [str(x) for x in val]


def _req_nonempty_str(args: dict[str, Any], field: str) -> str:
    val = args.get(field)
    if val is None or isinstance(val, (dict, list, bool)):
        raise store.MunchkinError(f"{field} must be a non-empty string.")
    s = str(val).strip()
    if not s:
        raise store.MunchkinError(f"{field} must be a non-empty string.")
    return s


def _validate_opt_seg(val: Any, field: str) -> str | None:
    if val is None:
        return None
    if isinstance(val, (dict, list, bool)):
        raise store.MunchkinError(f"{field} must be a valid identifier string.")
    s = str(val).strip()
    if not s:
        return None
    return store._validate_id_segment(s, field)


def _resolve_caller(
    repo_root: Path,
    args: dict[str, Any],
    agent_key: str = "agent",
    convo_key: str = "convo_id",
    issue_id: int | None = None,
    *,
    allow_issue_fallback: bool = True,
) -> tuple[str, str]:
    explicit_agent = _validate_opt_seg(args.get(agent_key), agent_key)
    explicit_convo = _validate_opt_seg(args.get(convo_key), convo_key)
    if explicit_convo:
        return explicit_agent or "agy", explicit_convo

    sessions: list[dict[str, Any]] = []
    if store.is_initialized(repo_root):
        sessions = [
            s
            for s in (store.read_state(repo_root).get("sessions") or {}).values()
            if isinstance(s, dict) and s.get("convo_id")
        ]

    for env_var, default_agent in (("ANTIGRAVITY_CONVERSATION_ID", "agy"), ("CLAUDE_SESSION_ID", "claude")):
        env_convo = os.environ.get(env_var)
        if env_convo:
            matching = [s for s in sessions if str(s.get("convo_id", "")) == env_convo]
            if not sessions or matching:
                sess_agent = str(matching[0].get("agent") or "") if matching else ""
                resolved_agent = explicit_agent or sess_agent or default_agent
                return (
                    store._validate_id_segment(resolved_agent, agent_key),
                    store._validate_id_segment(str(env_convo), convo_key),
                )

    if allow_issue_fallback and issue_id is not None:
        with suppress(store.MunchkinError):
            rec = store.get_issue(repo_root, store._parse_int_id(issue_id, "issue_id"))
            return (
                store._validate_id_segment(explicit_agent or rec.agent, agent_key),
                store._validate_id_segment(rec.convo_id, convo_key),
            )
    if sessions:
        pool = [s for s in sessions if not explicit_agent or s.get("agent") == explicit_agent] or sessions
        pool.sort(key=lambda s: float(s.get("updated_at") or 0.0), reverse=True)
        return (
            store._validate_id_segment(str(explicit_agent or pool[0].get("agent") or "agy"), agent_key),
            store._validate_id_segment(str(pool[0]["convo_id"]), convo_key),
        )
    raise store.MunchkinError("Could not determine conversation ID; pass convo_id explicitly.")


def _min_issue(rec: store.IssueRecord) -> dict[str, Any]:
    return {"id": rec.id, "bucket": rec.bucket, "title": str(rec.data.get("title") or "")}


def _compact_issue(rec: store.IssueRecord) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": rec.id,
        "bucket": rec.bucket,
        "agent": rec.agent,
        "convo_id": rec.convo_id,
        "title": str(rec.data.get("title") or ""),
    }
    if rec.data.get("fixed"):
        out["fixed"] = True
    if rec.data.get("assignee"):
        out["assignee"] = rec.data["assignee"]
    if rec.data.get("ownership_history"):
        out["ownership_history"] = rec.data["ownership_history"]
    if rec.data.get("files_touched"):
        out["files_touched"] = rec.data["files_touched"]
    return out


def _ok_issue(rec: store.IssueRecord) -> dict[str, Any]:
    return {"ok": True, "issue": _min_issue(rec)}


def _handle_create(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    agent, convo_id = _resolve_caller(repo_root, args)
    aa = _validate_opt_seg(args.get("assignee_agent"), "assignee_agent")
    ac = _validate_opt_seg(args.get("assignee_convo_id"), "assignee_convo_id")
    if bool(aa) != bool(ac):
        raise store.MunchkinError("Provide both assignee_agent and assignee_convo_id.")
    assignee = {"agent": aa, "convo_id": ac} if (aa and ac) else None
    user_msg = args.get("user_message")
    if user_msg is not None and not isinstance(user_msg, str):
        raise store.MunchkinError("user_message must be a string.")
    return _ok_issue(
        store.create_issue(
            repo_root,
            agent=agent,
            convo_id=convo_id,
            title=_req_nonempty_str(args, "title"),
            issue_summary=_req_nonempty_str(args, "issue_summary"),
            proposed_fix=_req_nonempty_str(args, "proposed_fix"),
            assignee=assignee,
            user_message=user_msg,
        )
    )


def _handle_get(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    iid = store._parse_int_id(args.get("issue_id"), "issue_id")
    rec = store.get_issue(repo_root, iid)
    out = _compact_issue(rec)
    for key in ("issue_summary", "proposed_fix", "staging", "staging_comments"):
        val = str(rec.data.get(key) or "").strip()
        if val:
            out[key] = val
    cpath = store.consult_path(repo_root, iid)
    consult_text = cpath.read_text(encoding="utf-8").strip() if cpath.is_file() else ""
    if consult_text:
        out["consult_transcript"] = consult_text
    return {"ok": True, "issue": out}


def _handle_update_staging(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    updates = args.get("updates")
    if updates is not None and not isinstance(updates, list):
        raise store.MunchkinError("updates must be a list of update objects.")
    if isinstance(updates, list) and updates:
        return {"ok": True, "issues": [_min_issue(r) for r in store.update_staging_batch(repo_root, updates)]}
    if "issue_id" not in args or args.get("staging") is None or isinstance(args.get("staging"), (dict, list, bool)):
        raise store.MunchkinError("Provide issue_id + staging or a non-empty updates list.")
    files_touched = _opt_str_list(args.get("files_touched"), "files_touched")
    return _ok_issue(
        store.update_staging(
            repo_root,
            issue_id=store._parse_int_id(args.get("issue_id"), "issue_id"),
            staging=str(args["staging"]),
            files_touched=files_touched,
        )
    )


def _handle_ask(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    iid = store._parse_int_id(args.get("issue_id"), "issue_id")
    ca, cc = _resolve_caller(repo_root, args, agent_key="caller_agent", convo_key="caller_convo_id", issue_id=iid)
    target_agent = store._validate_id_segment(_req_nonempty_str(args, "target_agent"), "target_agent")
    target_convo = store._validate_id_segment(_req_nonempty_str(args, "target_convo_id"), "target_convo_id")
    question = _req_nonempty_str(args, "question")
    res = store.ask_agent(
        repo_root,
        issue_id=iid,
        caller_agent=ca,
        caller_convo_id=cc,
        target_agent=target_agent,
        target_convo_id=target_convo,
        question=question,
        preflight_fn=transport.preflight_target,
        dispatch_fn=transport.dispatch_target,
    )
    out: dict[str, Any] = {"ok": bool(res.get("ok")), "issue_id": iid, "round": res["round"]}
    if not out["ok"]:
        err = (res.get("dispatch") or {}).get("error")
        if err:
            out["error"] = err
    return out


def _handle_reply(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    iid = store._parse_int_id(args.get("issue_id"), "issue_id")
    ra, rc = _resolve_caller(
        repo_root,
        args,
        agent_key="responder_agent",
        convo_key="responder_convo_id",
        issue_id=iid,
        allow_issue_fallback=False,
    )
    reply_agent = store._validate_id_segment(_req_nonempty_str(args, "reply_to_agent"), "reply_to_agent")
    reply_convo = store._validate_id_segment(_req_nonempty_str(args, "reply_to_convo_id"), "reply_to_convo_id")
    answer = _req_nonempty_str(args, "answer")
    res = store.reply_consult(
        repo_root,
        issue_id=iid,
        responder_agent=ra,
        responder_convo_id=rc,
        reply_to_agent=reply_agent,
        reply_to_convo_id=reply_convo,
        answer=answer,
        preflight_fn=transport.preflight_target,
        dispatch_fn=transport.dispatch_target,
    )
    return {"ok": True, "queued": bool(res.get("queued")), "issue_id": iid}


def _handle_log_reply(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    iid = store._parse_int_id(args.get("issue_id"), "issue_id")
    agent, convo_id = _resolve_caller(repo_root, args, issue_id=iid)
    msg = _req_nonempty_str(args, "message")
    user_msg = args.get("user_message")
    if user_msg is not None and not isinstance(user_msg, str):
        raise store.MunchkinError("user_message must be a string.")
    res = store.log_reply(
        repo_root,
        issue_id=iid,
        agent=agent,
        convo_id=convo_id,
        message=msg,
        user_message=user_msg,
    )
    return {"ok": True, "issue_id": iid, "history_len": len(res.get("history") or [])}


def _handle_interrogate_ask(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    agent = _validate_opt_seg(args.get("agent"), "agent") or ""
    convo_id = _validate_opt_seg(args.get("convo_id"), "convo_id") or ""
    obs = args.get("obsolete_intent_id")
    res = store.interrogate_ask(
        repo_root,
        session_id=_req_nonempty_str(args, "session_id"),
        question=_req_nonempty_str(args, "question"),
        obsolete_intent_id=store._parse_int_id(obs, "obsolete_intent_id") if obs is not None else None,
        agent=agent,
        convo_id=convo_id,
    )
    out: dict[str, Any] = {
        "ok": True,
        "q_index": res["q_index"],
        "remaining": res["remaining"],
        "next_step": res["next_step"],
    }
    if res.get("obsolete_intent_id") is not None:
        out["obsolete_intent_id"] = res["obsolete_intent_id"]
    return out


def _handle_interrogate_finish(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    agent = _validate_opt_seg(args.get("agent"), "agent") or ""
    convo_id = _validate_opt_seg(args.get("convo_id"), "convo_id") or ""
    for field in ("add_intents", "update_intents", "discard_intents"):
        if args.get(field) is not None and not isinstance(args[field], list):
            raise store.MunchkinError(f"{field} must be a list.")
    res = store.interrogate_finish(
        repo_root,
        session_id=_req_nonempty_str(args, "session_id"),
        summary=_req_nonempty_str(args, "summary"),
        add_intents=args.get("add_intents"),
        update_intents=args.get("update_intents"),
        discard_intents=args.get("discard_intents"),
        issue_summary=args.get("issue_summary"),
        proposed_fix=args.get("proposed_fix"),
        staging=args.get("staging"),
        agent=agent,
        convo_id=convo_id,
    )
    out: dict[str, Any] = {"ok": True, "session_id": res["session_id"], "status": res["status"]}
    for out_k, src_k in (("added_ids", "added"), ("updated_ids", "updated"), ("discarded_ids", "discarded")):
        ids = [int(item["id"]) for item in (res.get(src_k) or []) if isinstance(item, dict) and "id" in item]
        if ids:
            out[out_k] = ids
    if isinstance(res.get("issue"), dict):
        out["issue_id"] = res["issue"]["id"]
    return out


def _handle_record_assessment(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    agent, convo_id = _resolve_caller(repo_root, args)
    entries = args.get("entries")
    if entries is not None and not isinstance(entries, list):
        raise store.MunchkinError("entries must be a list of assessment records.")
    if isinstance(entries, list) and entries:
        res = store.record_assessment(
            repo_root,
            entries=entries,
            target=args.get("target"),
            agent=agent,
            convo_id=convo_id,
        )
    else:
        if "path" not in args or "intent_score" not in args or "bug_confidence" not in args:
            raise store.MunchkinError("Provide entries=[...] or single-entry path, intent_score, and bug_confidence.")
        intent_gaps = _opt_str_list(args.get("intent_gaps"), "intent_gaps") or []
        bug_risks = _opt_str_list(args.get("bug_risks"), "bug_risks") or []
        res = store.record_assessment(
            repo_root,
            entries=[{
                "path": _req_nonempty_str(args, "path"),
                "intent_score": args["intent_score"],
                "bug_confidence": args["bug_confidence"],
                "summary": str(args.get("summary") or ""),
                "intent_gaps": intent_gaps,
                "bug_risks": bug_risks,
            }],
            target=args.get("target") or str(args["path"]),
            agent=agent,
            convo_id=convo_id,
        )
    out: dict[str, Any] = {
        "ok": True,
        "count": res["count"],
        "remaining_count": res.get("remaining_count", 0),
        "remaining_files": res.get("remaining_files", []),
        "remaining_targets": res.get("remaining_targets", []),
    }
    if res.get("warnings"):
        out["warnings"] = res["warnings"]
    return out


def _handle_list_issues(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    agent = _validate_opt_seg(args.get("agent"), "agent")
    convo = _validate_opt_seg(args.get("convo_id"), "convo_id")
    bucket = _validate_opt_seg(args.get("bucket"), "bucket")
    return {
        "ok": True,
        "issues": [_compact_issue(rec) for rec in store.scan_issues(repo_root, agent=agent, convo_id=convo, bucket=bucket)],
    }


def _handle_search_issues(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    agent = _validate_opt_seg(args.get("agent"), "agent")
    convo = _validate_opt_seg(args.get("convo_id"), "convo_id")
    bucket = _validate_opt_seg(args.get("bucket"), "bucket")
    return {
        "ok": True,
        "issues": [
            _compact_issue(rec)
            for rec in store.search_issues(repo_root, query=str(args.get("query") or ""), agent=agent, convo_id=convo, bucket=bucket)
        ],
    }


def _handle_sync_comments(repo_root: Path, args: dict[str, Any]) -> dict[str, Any]:
    if args.get("staging_comments") is None or isinstance(args.get("staging_comments"), (dict, list, bool)):
        raise store.MunchkinError("staging_comments must be a string.")
    return _ok_issue(
        store.sync_comments(
            repo_root,
            issue_id=store._parse_int_id(args.get("issue_id"), "issue_id"),
            staging_comments=str(args["staging_comments"]),
        )
    )


_TOOL_HANDLERS: dict[str, Callable[[Path, dict[str, Any]], dict[str, Any]]] = {
    "munchkin_create_issue": _handle_create,
    "munchkin_list_issues": _handle_list_issues,
    "munchkin_search_issues": _handle_search_issues,
    "munchkin_get_issue": _handle_get,
    "munchkin_update_staging": _handle_update_staging,
    "munchkin_sync_comments": _handle_sync_comments,
    "munchkin_mark_fixed": lambda r, a: _ok_issue(store.mark_fixed(r, issue_id=store._parse_int_id(a.get("issue_id"), "issue_id"))),
    "munchkin_drop_issue": lambda r, a: {
        "ok": True,
        "dropped": [{"id": d["id"], "bucket": d["bucket"]} for d in store.drop_issues(r, [store._parse_int_id(a.get("issue_id"), "issue_id")])["dropped"]],
    },
    "munchkin_ask_agent": _handle_ask,
    "munchkin_reply_consult": _handle_reply,
    "munchkin_log_reply": _handle_log_reply,
    "munchkin_get_intent": lambda r, _a: {"ok": True, "entries": store.get_intent_corpus(r)["entries"]},
    "munchkin_interrogate_ask": _handle_interrogate_ask,
    "munchkin_interrogate_finish": _handle_interrogate_finish,
    "munchkin_record_assessment": _handle_record_assessment,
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


def handle_rpc_message(repo_root: Path, msg: Any) -> dict[str, Any] | None:
    """Handle one JSON-RPC 2.0 request/notification."""
    if not isinstance(msg, dict):
        return _rpc_err(None, -32600, "Invalid Request: expected JSON object.")
    msg_id = msg.get("id")
    if msg_id is None:
        return None
    method = msg.get("method", "")
    raw_params = msg.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return _rpc_err(msg_id, -32602, "Invalid params: expected JSON object.")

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
                loaded = json.loads(raw_args) if raw_args.strip() else {}
                if not isinstance(loaded, dict):
                    raise store.MunchkinError("Tool arguments must decode to a JSON object.")
                args = loaded
            elif isinstance(raw_args, dict):
                args = raw_args
            elif raw_args is None:
                args = {}
            else:
                raise store.MunchkinError("Tool arguments must be a JSON object.")
            res = _call_tool(repo_root, str(params.get("name", "")), args)
            return _rpc_ok(
                msg_id,
                {"content": [{"type": "text", "text": json.dumps(res, separators=(",", ":"))}], "isError": not bool(res.get("ok", True))},
            )
        except Exception as exc:
            return _rpc_ok(msg_id, {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, separators=(",", ":"))}], "isError": True})
    return _rpc_err(msg_id, -32601, f"Method not found: {method}")


_RELOAD_ORDER = (
    "munchkin.yaml_io",
    "munchkin.plugin_gen",
    "munchkin.store",
    "munchkin.transport",
    "munchkin.hooks",
    "munchkin.mcp_server",
)
_PKG_DIR = Path(__file__).resolve().parent


def _source_fingerprint() -> tuple[tuple[str, int, int], ...]:
    """Return sorted (filename, mtime_ns, size) snapshot for munchkin package `.py` files."""
    sig: list[tuple[str, int, int]] = []
    try:
        with os.scandir(_PKG_DIR) as it:
            for entry in it:
                if not entry.name.endswith(".py"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                sig.append((entry.name, int(st.st_mtime_ns), int(st.st_size)))
    except OSError:
        return ()
    sig.sort()
    return tuple(sig)


def _validate_sources_compile() -> None:
    """Compile-check all package `.py` sources before reloading live modules."""
    for path in sorted(_PKG_DIR.glob("*.py")):
        src = path.read_text(encoding="utf-8")
        compile(src, str(path), "exec")


def _reload_munchkin_modules():
    """Reload Munchkin Python modules in dependency order without leaving torn module state."""
    _validate_sources_compile()
    importlib.invalidate_caches()
    prev_mods = {m: sys.modules.get(m) for m in _RELOAD_ORDER}
    try:
        for mod_name in _RELOAD_ORDER:
            mod = sys.modules.get(mod_name)
            if mod is not None:
                importlib.reload(mod)
    except Exception:
        for mod_name, old_mod in prev_mods.items():
            if old_mod is not None:
                sys.modules[mod_name] = old_mod
        raise
    return sys.modules[__name__]


def serve_stdio(repo_root: Path) -> int:
    """Run newline-delimited JSON-RPC 2.0 loop over stdin/stdout with hot-reload."""
    active_mod = sys.modules[__name__]
    pid = os.getpid()

    def _store_mod():
        return sys.modules.get("munchkin.store", store)

    initialized = False
    registered = False
    reload_flag = [False]
    last_seq = 0
    last_mtime_ns: int | None = None
    last_src_sig = _source_fingerprint()
    failed_src_sig: tuple[tuple[str, int, int], ...] | None = None
    checked_unknown_sig: tuple[tuple[str, int, int], ...] | None = None
    sp = _store_mod().state_path(repo_root)

    def _sync_registration(state: dict[str, Any] | None = None) -> None:
        nonlocal registered, last_seq, last_mtime_ns
        if not sp.is_file():
            registered = False
            last_seq = 0
            last_mtime_ns = None
            return
        st_mod = _store_mod()
        if not registered:
            with suppress(Exception):
                st_mod.register_mcp_pid(repo_root, pid)
                registered = True
                last_mtime_ns = sp.stat().st_mtime_ns
                last_seq = int(st_mod.read_state(repo_root).get("mcp_reload_seq", 0))
            return
        if state is not None and pid not in [int(p) for p in (state.get("mcp_pids") or []) if str(p).isdigit() or isinstance(p, int)]:
            with suppress(Exception):
                st_mod.register_mcp_pid(repo_root, pid)
                last_mtime_ns = sp.stat().st_mtime_ns

    _sync_registration()
    sigusr1 = getattr(signal, "SIGUSR1", None)
    prev_handler = None
    if sigusr1 is not None:
        with suppress(Exception):
            prev_handler = signal.signal(sigusr1, lambda _s, _f: reload_flag.__setitem__(0, True))

    def _maybe_reload(force: bool = False) -> bool:
        nonlocal active_mod, last_seq, last_mtime_ns, last_src_sig, failed_src_sig, checked_unknown_sig
        _sync_registration()
        sig_triggered = reload_flag[0]
        reload_flag[0] = False
        cur_seq = last_seq
        seq_bumped = False
        if sp.is_file():
            with suppress(Exception):
                cur_mtime = sp.stat().st_mtime_ns
                if sig_triggered or cur_mtime != last_mtime_ns:
                    last_mtime_ns = cur_mtime
                    st_data = _store_mod().read_state(repo_root)
                    _sync_registration(st_data)
                    cur_seq = int(st_data.get("mcp_reload_seq", 0))
                    if cur_seq < last_seq:
                        last_seq = cur_seq
                    else:
                        seq_bumped = cur_seq > last_seq
        cur_src_sig = _source_fingerprint()
        src_changed = (cur_src_sig != last_src_sig) and (cur_src_sig != failed_src_sig)
        if not (force or sig_triggered or seq_bumped or src_changed):
            return False
        if cur_src_sig == failed_src_sig and not sig_triggered:
            last_seq = max(last_seq, cur_seq)
            return False
        try:
            active_mod = active_mod._reload_munchkin_modules()
            last_seq = max(last_seq, cur_seq)
            last_src_sig = cur_src_sig
            failed_src_sig = None
            checked_unknown_sig = cur_src_sig
            if initialized:
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}) + "\n")
                sys.stdout.flush()
            return True
        except Exception as exc:
            failed_src_sig = cur_src_sig
            last_seq = max(last_seq, cur_seq)
            sys.stderr.write(f"munchkin mcp: reload failed: {exc}\n")
            return False

    def _dispatch_line(raw_line: str) -> None:
        nonlocal initialized, checked_unknown_sig
        line = raw_line.strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"munchkin mcp: invalid JSON: {exc}\n")
            return
        if not isinstance(msg, dict):
            sys.stdout.write(json.dumps(_rpc_err(None, -32600, "Invalid Request: expected JSON object.")) + "\n")
            sys.stdout.flush()
            return
        _maybe_reload()
        method = msg.get("method", "")
        if method == "tools/call":
            raw_p = msg.get("params")
            tool_name = str(raw_p.get("name", "")) if isinstance(raw_p, dict) else ""
            if tool_name and tool_name not in getattr(active_mod, "_TOOL_HANDLERS", {}):
                cur_sig = _source_fingerprint()
                if cur_sig != checked_unknown_sig:
                    checked_unknown_sig = cur_sig
                    _maybe_reload(force=True)
        resp = active_mod.handle_rpc_message(repo_root, msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
        if method in {"notifications/initialized", "tools/list", "tools/call"}:
            initialized = True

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
