"""Antigravity (`agy`) lifecycle hooks for Munchkin."""

from __future__ import annotations

import json
import os
import re
import shlex
import urllib.request
from pathlib import Path
from typing import Any

from . import store, transport

HOOK_EVENTS = (
    "SessionStart",
    "PreToolUse",
    "PostToolUse",
    "PreInvocation",
    "Stop",
)

FILE_WRITE_TOOLS = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
}

READONLY_SHELL_BINS = {
    "cat",
    "echo",
    "printf",
    "ls",
    "la",
    "ll",
    "pwd",
    "head",
    "tail",
    "wc",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "fd",
    "find",
    "which",
    "command",
    "type",
    "stat",
    "file",
    "readlink",
    "realpath",
    "basename",
    "dirname",
    "sort",
    "uniq",
    "cut",
    "tr",
    "jq",
    "yq",
    "diff",
    "less",
    "env",
    "printenv",
    "uname",
    "date",
    "ps",
    "pgrep",
    "kitten",
    "true",
    "false",
}

READONLY_GIT_SUBCMDS = {
    "status",
    "diff",
    "log",
    "show",
    "branch",
    "rev-parse",
    "ls-files",
    "grep",
    "blame",
    "tag",
}

MUTATION_TOKENS = {
    "rm",
    "mv",
    "cp",
    "unlink",
    "rmdir",
    "mkdir",
    "touch",
    "truncate",
    "chmod",
    "chown",
    "ln",
    "tee",
    "dd",
    "install",
    "python",
    "python3",
    "perl",
    "ruby",
    "node",
    "sh",
    "bash",
    "zsh",
}

MAX_STOP_RETRIES = 3


def resolve_repo_root(payload: dict[str, Any]) -> Path | None:
    """Resolve repo root from workspacePaths or by walking up from cwd for `.munchkin/`."""
    candidates: list[Path] = []
    for wp in payload.get("workspacePaths") or []:
        candidates.append(Path(wp))
    if payload.get("cwd"):
        candidates.append(Path(payload["cwd"]))
    candidates.append(Path.cwd())

    for cand in candidates:
        cur = cand.resolve()
        for p in [cur, *cur.parents]:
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
    protected_roots = [
        (repo_root / ".munchkin").resolve(),
        (repo_root / ".agents" / "plugins" / "munchkin").resolve(),
    ]
    return any(resolved == root or root in resolved.parents for root in protected_roots)


def _strip_devnull_stderr(command: str) -> str:
    return re.sub(r"(?:\s|^)2>\s*/dev/null(?=\s|$)", " ", command or "").strip()


def _is_munchkin_exclusion_only(tokens: list[str]) -> bool:
    """Return True if every `.munchkin` reference in `tokens` is an exclusion/ignore pattern."""
    if any(t in {"-delete", "-exec", "-execdir", "-ok", "-okdir"} for t in tokens):
        return False
    saw_munchkin = False
    for i, tok in enumerate(tokens):
        if ".munchkin" not in tok and "plugins/munchkin" not in tok:
            continue
        saw_munchkin = True
        if tok.startswith("!") or tok.startswith("--exclude") or tok.startswith("--ignore"):
            continue
        if i >= 1 and tokens[i - 1] in {"--exclude", "--exclude-dir", "--ignore", "-I"}:
            continue
        if i >= 2 and tokens[i - 1] in {"-path", "-ipath", "-wholename", "-iwholename", "-name", "-iname"} and tokens[i - 2] in {"-not", "!"}:
            continue
        if i + 1 < len(tokens) and tokens[i + 1] == "-prune":
            continue
        return False
    return saw_munchkin


def _commands_mutate_munchkin(command: str) -> bool:
    """Check if a shell command writes to or deletes `.munchkin` or plugin files."""
    cleaned = _strip_devnull_stderr(command)
    if ".munchkin" not in cleaned and "plugins/munchkin" not in cleaned:
        return False
    if re.search(r"(?:>>|>)\s*\S*(?:\.munchkin|plugins/munchkin)", cleaned):
        return True
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        return True
    for tok in tokens:
        base = os.path.basename(tok).lower()
        if base in MUTATION_TOKENS:
            return True
    if _is_munchkin_exclusion_only(tokens):
        return False
    if any(op in cleaned for op in (">", ">>", "sed -i", "perl -i")):
        return True
    # Allow explicit read-only commands on `.munchkin`
    return not is_readonly_shell(cleaned)


def is_readonly_shell(command: str) -> bool:
    """Strictly allow only simple read-only shell commands/pipelines."""
    cmd = _strip_devnull_stderr(command)
    if not cmd:
        return True
    # Reject redirections, subshells, command substitution, and single-& backgrounding
    for forbidden in (">", "<", "$(", "`", "\n", ";"):
        if forbidden in cmd:
            return False
    if re.search(r"(?<!&)&(?!&)", cmd):
        return False
    # Allow logical chains / pipes only if every segment is read-only
    segments = re.split(r"\|\||&&|\|", cmd)
    for seg in segments:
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
            sub = None
            idx = 1
            while idx < len(tokens):
                t = tokens[idx]
                if t in {"-C", "--git-dir", "--work-tree"}:
                    idx += 2
                    continue
                if t.startswith("-"):
                    idx += 1
                    continue
                sub = t
                break
            if sub not in READONLY_GIT_SUBCMDS:
                return False
            continue
        if exe == "sed":
            if any(t == "-i" or t.startswith("-i") for t in tokens[1:]):
                return False
            continue
        if exe == "find":
            if any(t in {"-delete", "-exec", "-execdir", "-ok", "-okdir"} for t in tokens[1:]):
                return False
            continue
        if exe not in READONLY_SHELL_BINS:
            return False
    return True


def _maybe_stamp_title(convo_id: str, repo_root: Path) -> None:
    """Best-effort stamp readable session title via ConversationService (1s timeout)."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not addr or not csrf or not convo_id:
        return

    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }
    try:
        req = urllib.request.Request(
            f"http://{addr}/product.v1.ConversationService/GetConversation",
            data=json.dumps({"conversationId": convo_id}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        existing_title = (info.get("annotations") or {}).get("title", "")
        if existing_title:
            return
        recs = store.scan_issues(repo_root, agent="agy", convo_id=convo_id)
        if recs:
            title = f"munchkin: #{recs[0].id} {recs[0].data.get('title', '')}".strip()[:64]
        else:
            title = f"munchkin: {repo_root.name} ({convo_id[:8]})"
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


def _refresh_session(
    repo_root: Path,
    convo_id: str,
    cwd: str | None,
    run_state: str,
    payload: dict[str, Any] | None = None,
) -> None:
    if not convo_id:
        return
    if os.environ.get("MUNCHKIN_HEADLESS") == "1":
        return
    if payload:
        root_cid = payload.get("rootConversationId")
        if root_cid and str(root_cid) != convo_id:
            return
    term_info = transport.detect_terminal_env()
    pid = transport.find_agent_pid("agy")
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
            try:
                loaded = json.loads(raw_args) if raw_args.strip() else {}
                if isinstance(loaded, dict):
                    parsed_args = loaded
            except json.JSONDecodeError:
                parsed_args = None
        if parsed_args is not None:
            known_sessions: set[str] = set()
            if store.is_initialized(repo_root):
                known_sessions = {
                    str(s.get("convo_id", ""))
                    for s in store.read_state(repo_root).get("sessions", {}).values()
                }
            eff_convo = str(payload_root_convo or convo_id)
            if mcp_tool == "munchkin_create_issue":
                parsed_args["agent"] = "agy"
                if not parsed_args.get("convo_id") or str(parsed_args.get("convo_id")) not in known_sessions:
                    parsed_args["convo_id"] = eff_convo
            elif mcp_tool == "munchkin_ask_agent":
                parsed_args["caller_agent"] = "agy"
                if not parsed_args.get("caller_convo_id") or str(parsed_args.get("caller_convo_id")) not in known_sessions:
                    parsed_args["caller_convo_id"] = eff_convo
            elif mcp_tool == "munchkin_reply_consult":
                parsed_args["responder_agent"] = "agy"
                if not parsed_args.get("responder_convo_id") or str(parsed_args.get("responder_convo_id")) not in known_sessions:
                    parsed_args["responder_convo_id"] = eff_convo
            elif mcp_tool == "munchkin_log_reply":
                parsed_args["agent"] = "agy"
                if not parsed_args.get("convo_id") or str(parsed_args.get("convo_id")) not in known_sessions:
                    parsed_args["convo_id"] = eff_convo
            overwrite = {
                "Arguments": parsed_args if isinstance(raw_args, dict) else json.dumps(parsed_args)
            }

    refresh_payload = {"rootConversationId": payload_root_convo} if payload_root_convo else None

    if "munchkin_mark_fixed" in mcp_tool:
        if os.environ.get("MUNCHKIN_HEADLESS") == "1":
            return {
                "decision": "deny",
                "reason": "Munchkin: headless runs cannot interactively approve moving issues to fixed/.",
            }
        _refresh_session(repo_root, convo_id, cwd, "awaiting_permission", refresh_payload)
        resp: dict[str, Any] = {
            "decision": "force_ask",
            "reason": "Munchkin: explicit user approval required to move an issue to fixed/.",
        }
        if overwrite:
            resp["overwrite"] = overwrite
        return resp

    if "munchkin_drop_issue" in mcp_tool:
        if os.environ.get("MUNCHKIN_HEADLESS") == "1":
            return {
                "decision": "deny",
                "reason": "Munchkin: headless runs cannot interactively approve dropping issues.",
            }
        _refresh_session(repo_root, convo_id, cwd, "awaiting_permission", refresh_payload)
        resp = {
            "decision": "force_ask",
            "reason": "Munchkin: explicit user approval required to drop/delete an issue.",
        }
        if overwrite:
            resp["overwrite"] = overwrite
        return resp

    if "munchkin_ask_agent" in mcp_tool:
        if os.environ.get("MUNCHKIN_HEADLESS") == "1":
            return {
                "decision": "deny",
                "reason": "Munchkin: headless runs cannot interactively approve agent consultations.",
            }
        _refresh_session(repo_root, convo_id, cwd, "awaiting_permission", refresh_payload)
        resp = {
            "decision": "force_ask",
            "reason": "Munchkin: explicit user approval required to consult another agent.",
        }
        if overwrite:
            resp["overwrite"] = overwrite
        return resp

    _refresh_session(repo_root, convo_id, cwd, "running", refresh_payload)
    resp = {"decision": "allow"}
    if overwrite:
        resp["overwrite"] = overwrite
    return resp


def _payload_has_bg_task(payload: dict[str, Any], tool_name: str = "") -> bool:
    """Detect active background tasks or backgrounded tool calls so Stop allows waiting."""
    for k in ("activeTasks", "backgroundTasks", "pendingTasks"):
        v = payload.get(k)
        if (isinstance(v, list) and len(v) > 0) or (isinstance(v, int) and v > 0):
            return True
    if tool_name in {"invoke_subagent", "run_workflow"}:
        return True
    if tool_name == "run_command":
        if payload.get("background"):
            return True
        args = (payload.get("toolCall") or {}).get("args") or {}
        if args.get("IsDaemon"):
            return True
        for k in ("output", "result", "toolResult", "response"):
            v = payload.get(k)
            if v is not None:
                text = (v if isinstance(v, str) else json.dumps(v)).lower()
                if "running as a background task" in text or "background task with task id" in text:
                    return True
    return False


def handle_hook(event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Handle an agy lifecycle hook event and return the JSON response payload."""
    repo_root = resolve_repo_root(payload)
    convo_id = str(payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "")
    cwd = payload.get("cwd")

    if repo_root is None or not store.is_initialized(repo_root):
        if event_name in {"PreToolUse", "Stop"}:
            return {"decision": "allow"}
        return {}

    if event_name == "SessionStart":
        _refresh_session(repo_root, convo_id, cwd, "idle", payload)
        if convo_id:
            _maybe_stamp_title(convo_id, repo_root)
        return {}

    if event_name == "PreInvocation":
        _refresh_session(repo_root, convo_id, cwd, "running", payload)
        if convo_id:
            try:
                with store._locked_state(repo_root) as st:
                    sk = store.session_key("agy", convo_id)
                    st.get("bg_task_awaits", {}).pop(sk, None)
                    if payload.get("invocationNum") == 1:
                        st.get("stop_retries", {}).pop(sk, None)
            except store.MunchkinError:
                pass
        inbox_items = store.drain_inbox(repo_root, "agy", convo_id) if convo_id else []
        if inbox_items:
            lines = ["Munchkin async consult replies received:"]
            for item in inbox_items:
                lines.append(
                    f"- Issue #{item.get('issue_id')} from {item.get('from_agent')}/{item.get('from_convo_id')}: "
                    f"{item.get('answer')} (transcript: {item.get('consult_file')})"
                )
            return {
                "injectSteps": [
                    {"systemMessage": {"systemMessage": "\n".join(lines)}}
                ]
            }
        return {}

    if event_name == "PreToolUse":
        st = store.read_state(repo_root)
        if store.is_paused(st, "agy", convo_id):
            _refresh_session(repo_root, convo_id, cwd, "running", payload)
            return {"decision": "allow"}

        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name", "")).lower()
        args = tool_call.get("args") or {}

        root_convo = str(payload.get("rootConversationId") or convo_id)
        mcp_resp = _handle_munchkin_mcp_pretool(tool_name, args, convo_id, repo_root, cwd, payload_root_convo=root_convo)
        if mcp_resp is not None:
            return mcp_resp

        base_dir = Path(cwd) if cwd else repo_root
        staged = store.scan_issues(repo_root, agent="agy", convo_id=convo_id, bucket="staged") if convo_id else []

        if tool_name in FILE_WRITE_TOOLS:
            target = _extract_target_path(args, base_dir)
            if target is not None and _is_protected_path(target, repo_root):
                _refresh_session(repo_root, convo_id, cwd, "running", payload)
                return {
                    "decision": "deny",
                    "reason": "Munchkin: never edit .munchkin/ or .agents/plugins/munchkin/ directly; use munchkin_* MCP tools.",
                }
            if not staged:
                _refresh_session(repo_root, convo_id, cwd, "running", payload)
                return {
                    "decision": "deny",
                    "reason": "Munchkin edit lock: staged/ is empty for this conversation. Propose an issue with munchkin_create_issue and wait for :MunchkinStage.",
                }
            if target is not None:
                try:
                    rel = os.path.relpath(target.resolve(), repo_root.resolve())
                except OSError:
                    rel = str(target)
                if not rel.startswith(".."):
                    collisions = store.find_file_collisions(repo_root, "agy", convo_id, rel)
                    if collisions:
                        parts = []
                        for col in collisions:
                            cid_short = str(col.get("convo_id", ""))[:8]
                            parts.append(f"#{col['id']} ({col['agent']}/{cid_short})")
                        owners = ", ".join(parts)
                        if os.environ.get("MUNCHKIN_HEADLESS") == "1":
                            return {
                                "decision": "deny",
                                "reason": f"Munchkin file collision (headless): '{rel}' is already touched by staged issue(s) {owners}.",
                            }
                        _refresh_session(repo_root, convo_id, cwd, "awaiting_permission", payload)
                        return {
                            "decision": "ask",
                            "reason": f"Munchkin file collision: '{rel}' is already touched by staged issue(s) {owners}. Confirm edit?",
                        }
            _refresh_session(repo_root, convo_id, cwd, "running", payload)
            return {"decision": "allow"}

        if tool_name == "run_command":
            cmd = str(args.get("CommandLine") or args.get("command") or "")
            if _commands_mutate_munchkin(cmd):
                _refresh_session(repo_root, convo_id, cwd, "running", payload)
                return {
                    "decision": "deny",
                    "reason": "Munchkin: never mutate .munchkin/ via shell commands; use munchkin_* MCP tools.",
                }
            if not staged:
                if is_readonly_shell(cmd):
                    _refresh_session(repo_root, convo_id, cwd, "running", payload)
                    return {"decision": "allow"}
                _refresh_session(repo_root, convo_id, cwd, "awaiting_permission", payload)
                return {
                    "decision": "ask",
                    "reason": "Munchkin edit lock active: confirm non-read-only shell command.",
                }
            _refresh_session(repo_root, convo_id, cwd, "running", payload)
            return {"decision": "allow"}

        _refresh_session(repo_root, convo_id, cwd, "running", payload)
        return {"decision": "allow"}

    if event_name == "PostToolUse":
        st = store.read_state(repo_root)
        if store.is_paused(st, "agy", convo_id) or payload.get("error"):
            return {}
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name", "")).lower()
        if convo_id and _payload_has_bg_task(payload, tool_name):
            with store._locked_state(repo_root) as locked:
                locked.setdefault("bg_task_awaits", {})[store.session_key("agy", convo_id)] = True
        if tool_name in FILE_WRITE_TOOLS and convo_id:
            base_dir = Path(cwd) if cwd else repo_root
            target = _extract_target_path(tool_call.get("args") or {}, base_dir)
            if target is not None and not _is_protected_path(target, repo_root):
                try:
                    rel = os.path.relpath(target.resolve(), repo_root.resolve())
                except OSError:
                    rel = str(target)
                if not rel.startswith(".."):
                    store.record_touched_file(repo_root, "agy", convo_id, rel)
        return {}

    if event_name == "Stop":
        _refresh_session(repo_root, convo_id, cwd, "idle", payload)
        st = store.read_state(repo_root)
        if store.is_paused(st, "agy", convo_id) or not convo_id:
            return {"decision": "allow"}

        sk = store.session_key("agy", convo_id)
        if _payload_has_bg_task(payload) or st.get("bg_task_awaits", {}).get(sk):
            with store._locked_state(repo_root) as locked:
                locked.get("bg_task_awaits", {}).pop(sk, None)
            return {"decision": "allow"}

        staged = store.scan_issues(repo_root, agent="agy", convo_id=convo_id, bucket="staged")
        all_owned = store.scan_issues(repo_root, agent="agy", convo_id=convo_id)
        pending_map = st.get("pending_updates", {})
        reply_map = st.get("pending_replies", {})
        awaits = set(st.get("consults", {}).get("open_awaits", {}).get(sk, []))

        missing = [
            r.id
            for r in staged
            if pending_map.get(str(r.id)) and str(r.id) not in awaits
        ]
        missing_replies = [
            r.id
            for r in all_owned
            if reply_map.get(str(r.id)) and str(r.id) not in awaits
        ]
        if not missing and not missing_replies:
            return {"decision": "allow"}

        retries = int(st.get("stop_retries", {}).get(sk, 0))
        if retries >= MAX_STOP_RETRIES:
            with store._locked_state(repo_root) as locked:
                locked.get("stop_retries", {}).pop(sk, None)
            return {"decision": "allow"}

        with store._locked_state(repo_root) as locked:
            sr = locked.setdefault("stop_retries", {})
            sr[sk] = retries + 1

        prompts: list[str] = []
        if missing:
            id_list = ", ".join(f"#{i}" for i in missing)
            prompts.append(f"update staging summary via munchkin_update_staging for issue(s) {id_list}")
        if missing_replies:
            r_list = ", ".join(f"#{i}" for i in missing_replies)
            prompts.append(f"log your reply via munchkin_log_reply for issue(s) {r_list}")
        return {
            "decision": "continue",
            "reason": "Munchkin: " + " and ".join(prompts) + " before ending your turn.",
        }

    return {}
