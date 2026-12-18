"""Command-line entry point for Neovim plugin, agy hooks, and MCP server."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _py_root = str(Path(__file__).resolve().parents[1])
    if _py_root not in sys.path:
        sys.path.insert(0, _py_root)
    __package__ = "munchkin"

from . import hooks, mcp_server, store, transport

CLI_SUBCOMMANDS = (
    "init",
    "restart",
    "pause",
    "resume",
    "clear",
    "status",
    "list",
    "create",
    "stage",
    "process",
    "approve",
    "reopen",
    "transfer",
    "apply",
    "kick",
    "chat",
    "interrogate",
    "assess",
    "flush",
    "hook",
    "mcp",
)


def _munchkin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _parse_targets(tokens: list[str]) -> tuple[list[int], bool]:
    all_flag = False
    ids: list[int] = []
    for tok in tokens:
        if tok in {"-all", "--all", "all"}:
            all_flag = True
        else:
            try:
                ids.append(int(tok))
            except ValueError as exc:
                raise store.MunchkinError(f"Invalid issue ID '{tok}': expected integer or -all.") from exc
    return ids, all_flag


def _resolve_target_args(args: argparse.Namespace) -> tuple[list[int], bool]:
    ids, all_flag = _parse_targets(args.targets)
    return ids, all_flag or bool(getattr(args, "all_flag", False))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="munchkin")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name: str, repo: bool = True):
        p = sub.add_parser(name)
        if repo:
            p.add_argument("--repo", default=".")
        return p

    add("init")
    p_restart = add("restart")
    p_restart.add_argument("--hard", action="store_true")

    for name in ("pause", "resume"):
        p = add(name)
        p.add_argument("target", nargs="?", default=None)

    add("clear")
    p_status = add("status")
    p_status.add_argument("--full", action="store_true")

    p_list = add("list")
    p_list.add_argument("--agent", default=None)
    p_list.add_argument("--convo", default=None)
    p_list.add_argument("--bucket", default=None)

    p_create = add("create")
    p_create.add_argument("--agent", default="agy")
    p_create.add_argument("--convo", required=True)
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--summary", required=True)
    p_create.add_argument("--fix", required=True)
    p_create.add_argument("--user-message", default=None)

    for name in ("stage", "process", "approve"):
        p = add(name)
        p.add_argument("-a", "--all", action="store_true", dest="all_flag")
        p.add_argument("targets", nargs="*")

    p_reopen = add("reopen")
    p_reopen.add_argument("targets", nargs="+")

    p_xfer = add("transfer")
    p_xfer.add_argument("issue_id", type=int)
    p_xfer.add_argument("agent")
    p_xfer.add_argument("convo_id")

    p_apply = add("apply")
    p_apply.add_argument("--payload", default=None)

    p_kick = add("kick")
    p_kick.add_argument("--agent", required=True)
    p_kick.add_argument("--convo", required=True)
    p_kick.add_argument("--message", required=True)

    p_chat = add("chat")
    p_chat.add_argument("--id", type=int, required=True)
    p_chat.add_argument("--message", required=True)

    p_int = add("interrogate")
    p_int.add_argument("action", choices=("start", "answer", "stop", "status", "intent"))
    p_int.add_argument("--id", type=int, default=None)
    p_int.add_argument("--agent", default=None)
    p_int.add_argument("--convo", default=None)
    p_int.add_argument("--session", default=None)
    p_int.add_argument("--focus", default=None)
    p_int.add_argument("--answer", default=None)
    p_int.add_argument("--note", default="")
    p_int.add_argument("--force", action="store_true")

    p_assess = add("assess")
    p_assess.add_argument("action", choices=("run", "view", "record", "ignore"))
    p_assess.add_argument("--target", default=".")
    p_assess.add_argument("--targets", nargs="*", default=None)
    p_assess.add_argument("--agent", default=None)
    p_assess.add_argument("--convo", default=None)
    p_assess.add_argument("--payload", default=None)

    p_flush = add("flush")
    p_flush.add_argument("--agent", default=None)
    p_flush.add_argument("--convo", default=None)
    p_flush.add_argument("--delay", type=float, default=0.0)

    p_hook = add("hook", repo=False)
    p_hook.add_argument("--agent", choices=("agy", "claude"), default=None)
    p_hook.add_argument("event")
    add("mcp")
    return parser


def _dispatch(args: argparse.Namespace, repo_root: Path, *, in_worker: bool = False) -> tuple[dict[str, Any], int]:
    cmd = args.cmd
    try:
        if cmd == "init":
            res = store.init_env(repo_root, _munchkin_root())
        elif cmd == "restart":
            res = store.restart_env(repo_root, _munchkin_root(), hard=bool(args.hard))
        elif cmd == "pause":
            res = store.pause_env(repo_root, args.target)
        elif cmd == "resume":
            res = store.resume_env(repo_root, args.target)
        elif cmd == "clear":
            res = store.clear_env(repo_root)
        elif cmd == "status":
            res = store.status_summary(repo_root, full=bool(args.full))
        elif cmd == "list":
            recs = store.scan_issues(repo_root, agent=args.agent, convo_id=args.convo, bucket=args.bucket)
            res = {"ok": True, "issues": [r.summary_dict() for r in recs]}
        elif cmd == "create":
            rec = store.create_issue(
                repo_root,
                agent=args.agent,
                convo_id=args.convo,
                title=args.title,
                issue_summary=args.summary,
                proposed_fix=args.fix,
                user_message=args.user_message,
            )
            res = {"ok": True, "issue": rec.summary_dict()}
        elif cmd == "stage":
            ids, all_flag = _resolve_target_args(args)
            res = store.stage_issues(repo_root, ids, all_flag, transport.preflight_target, transport.dispatch_target)
        elif cmd == "process":
            ids, all_flag = _resolve_target_args(args)
            res = store.process_issues(repo_root, ids, all_flag, transport.preflight_target, transport.dispatch_target)
        elif cmd == "approve":
            ids, all_flag = _resolve_target_args(args)
            res = store.approve_issues(repo_root, ids, all_flag)
        elif cmd == "reopen":
            ids, all_flag = _parse_targets(args.targets)
            if all_flag:
                raise store.MunchkinError(":MunchkinReopen requires explicit issue ID(s), not -all.")
            res = store.reopen_issues(repo_root, ids)
        elif cmd == "transfer":
            res = store.transfer_issue(repo_root, args.issue_id, args.agent, args.convo_id)
        elif cmd == "apply":
            if in_worker and args.payload is None:
                raise store.MunchkinError("apply requires --payload in worker mode.")
            raw_json = args.payload if args.payload is not None else sys.stdin.read()
            payload = json.loads(raw_json) if (raw_json and raw_json.strip()) else {}
            if not isinstance(payload, dict):
                raise store.MunchkinError("apply payload must be a JSON object.")
            res = store.apply_batch(repo_root, payload, transport.preflight_target, transport.dispatch_target)
        elif cmd == "kick":
            res = store.kick_message(repo_root, args.agent, args.convo, args.message, transport.preflight_target, transport.dispatch_target)
        elif cmd == "chat":
            res = store.chat_issue(repo_root, args.id, args.message, transport.preflight_target, transport.dispatch_target)
        elif cmd == "interrogate":
            act = args.action
            if act == "start":
                res = store.start_interrogation(
                    repo_root,
                    issue_id=args.id,
                    agent=args.agent,
                    convo_id=args.convo,
                    focus_path=args.focus,
                    preflight_fn=transport.preflight_target,
                    dispatch_fn=transport.dispatch_target,
                )
            elif act == "answer":
                if not args.session or not args.answer:
                    raise store.MunchkinError("interrogate answer requires --session and --answer.")
                res = store.answer_interrogation(
                    repo_root,
                    session_id=args.session,
                    answer=args.answer,
                    note=args.note,
                    preflight_fn=transport.preflight_target,
                    dispatch_fn=transport.dispatch_target,
                )
            elif act == "stop":
                if not args.session:
                    raise store.MunchkinError("interrogate stop requires --session.")
                res = store.stop_interrogation(
                    repo_root,
                    session_id=args.session,
                    force=bool(args.force),
                    preflight_fn=transport.preflight_target,
                    dispatch_fn=transport.dispatch_target,
                )
            elif act == "status":
                res = store.get_interrogate_status(repo_root, session_id=args.session, issue_id=args.id)
            else:
                res = store.get_intent_corpus(repo_root)
        elif cmd == "assess":
            act = args.action
            if act == "view":
                res = store.get_assess_view(repo_root, target=args.target)
            elif act == "ignore":
                res = store.toggle_assess_ignore(repo_root, args.target)
            elif act == "run":
                if not args.agent or not args.convo:
                    raise store.MunchkinError("assess run requires --agent and --convo.")
                res = store.start_assessment(
                    repo_root,
                    target=args.target,
                    targets=args.targets or None,
                    agent=args.agent,
                    convo_id=args.convo,
                    preflight_fn=transport.preflight_target,
                    dispatch_fn=transport.dispatch_target,
                )
            else:
                if in_worker and args.payload is None:
                    raise store.MunchkinError("assess record requires --payload in worker mode.")
                raw_json = args.payload if args.payload is not None else sys.stdin.read()
                payload = json.loads(raw_json) if (raw_json and raw_json.strip()) else {}
                if not isinstance(payload, dict):
                    raise store.MunchkinError("assess record payload must be a JSON object.")
                res = store.record_assessment(
                    repo_root,
                    entries=payload.get("entries") or [],
                    target=payload.get("target") or args.target,
                    agent=str(payload.get("agent") or args.agent or "agy"),
                    convo_id=str(payload.get("convo_id") or args.convo or ""),
                )
        elif cmd == "flush":
            if args.agent and args.convo:
                res = transport.flush_dispatch_queue(repo_root, args.agent, args.convo, delay=float(args.delay))
            else:
                st = store.read_state(repo_root) if store.is_initialized(repo_root) else {}
                dq = st.get("dispatch_queue") if isinstance(st, dict) else {}
                results: list[dict[str, Any]] = []
                if isinstance(dq, dict):
                    for sk_q in sorted(dq.keys()):
                        if ":" not in sk_q:
                            continue
                        ag, cv = sk_q.split(":", 1)
                        r_fl = transport.flush_dispatch_queue(repo_root, ag, cv, delay=float(args.delay))
                        results.append({"agent": ag, "convo_id": cv, **r_fl})
                res = {"ok": all(r.get("ok", False) for r in results), "flushed_sessions": results}
        else:
            return {"ok": False, "error": f"Unknown command: {cmd}"}, 1
        return res, (0 if res.get("ok", True) else 1)
    except (store.MunchkinError, json.JSONDecodeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}, 1


def _normalize_argv(raw_argv: list[str]) -> list[str]:
    out = list(raw_argv)
    # Find the subcommand while skipping leading --repo <val> / -C <val>.
    subcmd = None
    i = 0
    while i < len(out):
        tok = out[i]
        if tok == "--":
            break
        if tok in ("--repo", "-C"):
            i += 2
            continue
        if not tok.startswith("-"):
            subcmd = tok
            break
        i += 1
    if subcmd in {"stage", "process", "approve"}:
        rewritten: list[str] = []
        skip_next = False
        for idx, tok in enumerate(out):
            if tok == "--":
                rewritten.extend(out[idx:])
                break
            if skip_next:
                rewritten.append(tok)
                skip_next = False
                continue
            if tok in ("--repo", "-C"):
                rewritten.append(tok)
                skip_next = True
                continue
            rewritten.append("--all" if tok == "-all" else tok)
        return rewritten
    return out


def _serve_worker(parser: argparse.ArgumentParser) -> int:
    real_out = sys.stdout
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        code = 1
        payload: dict[str, Any]
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                raise ValueError("Worker request must be a JSON object.")
            raw_args = req.get("args")
            if raw_args is None:
                raw_args = []
            if not isinstance(raw_args, list):
                raise ValueError("Worker 'args' must be a JSON list.")
            raw_argv = [str(x) for x in raw_args]
            norm_argv = _normalize_argv(raw_argv)
            cwd_val = req.get("cwd")
            cwd = Path(str(cwd_val) if cwd_val else ".")
            sys.stdout = sys.stderr
            try:
                args = parser.parse_args(norm_argv)
                if args.cmd in {"hook", "mcp"}:
                    raise store.MunchkinError(f"'{args.cmd}' is not supported in worker mode.")
                repo_attr = getattr(args, "repo", ".")
                repo_root = (cwd / str(repo_attr)).resolve()
                payload, code = _dispatch(args, repo_root, in_worker=True)
            finally:
                sys.stdout = real_out
        except SystemExit as exc:
            exit_code = exc.code if isinstance(exc.code, int) else 2
            payload, code = {"ok": False, "error": "Invalid CLI arguments"}, exit_code
        except Exception as exc:
            payload, code = {"ok": False, "error": str(exc)}, 1
        real_out.write(json.dumps({"code": code, "data": payload}) + "\n")
        real_out.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv == ["--worker"]:
        return _serve_worker(parser)

    norm_argv = _normalize_argv(raw_argv)
    args = parser.parse_args(norm_argv)

    if args.cmd == "hook":
        raw = sys.stdin.read().strip()
        try:
            hook_payload = json.loads(raw) if raw else {}
        except Exception:
            hook_payload = {}
        payload_dict = hook_payload if isinstance(hook_payload, dict) else {}
        try:
            resp = hooks.handle_hook(args.event, payload_dict, agent=args.agent)
        except Exception as exc:
            sys.stderr.write(f"munchkin hook {args.event} error: {exc}\n")
            is_claude = args.agent == "claude" or any(
                k in payload_dict for k in ("session_id", "tool_name", "hook_event_name")
            )
            resp = {} if is_claude else {"decision": "allow"}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
        return 0

    repo_root = Path(args.repo).resolve()
    if args.cmd == "mcp":
        return mcp_server.serve_stdio(repo_root)

    try:
        payload, code = _dispatch(args, repo_root)
    except Exception as exc:
        payload, code = {"ok": False, "error": str(exc)}, 1
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
