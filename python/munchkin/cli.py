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

    add("hook", repo=False).add_argument("event")
    add("mcp")
    return parser


def _dispatch(args: argparse.Namespace, repo_root: Path) -> tuple[dict[str, Any], int]:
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
            raw_json = args.payload if args.payload is not None else sys.stdin.read()
            payload = json.loads(raw_json) if (raw_json and raw_json.strip()) else {}
            if not isinstance(payload, dict):
                raise store.MunchkinError("apply payload must be a JSON object.")
            res = store.apply_batch(repo_root, payload, transport.preflight_target, transport.dispatch_target)
        elif cmd == "kick":
            res = store.kick_message(repo_root, args.agent, args.convo, args.message, transport.preflight_target, transport.dispatch_target)
        elif cmd == "chat":
            res = store.chat_issue(repo_root, args.id, args.message, transport.preflight_target, transport.dispatch_target)
        else:
            return {"ok": False, "error": f"Unknown command: {cmd}"}, 1
        return res, (0 if res.get("ok", True) else 1)
    except store.MunchkinError as exc:
        return {"ok": False, "error": str(exc)}, 1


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
            raw_argv = [str(x) for x in (req.get("args") or [])]
            norm_argv = ["--all" if t == "-all" else t for t in raw_argv]
            cwd = Path(req.get("cwd") or ".")
            sys.stdout = sys.stderr
            try:
                args = parser.parse_args(norm_argv)
                repo_attr = getattr(args, "repo", ".")
                repo_root = (cwd / repo_attr).resolve()
                payload, code = _dispatch(args, repo_root)
            finally:
                sys.stdout = real_out
        except SystemExit:
            payload, code = {"ok": False, "error": "Invalid CLI arguments"}, 2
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

    norm_argv = ["--all" if tok == "-all" else tok for tok in raw_argv]
    args = parser.parse_args(norm_argv)

    if args.cmd == "hook":
        raw = sys.stdin.read().strip()
        resp = hooks.handle_hook(args.event, json.loads(raw) if raw else {})
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
        return 0

    repo_root = Path(args.repo).resolve()
    if args.cmd == "mcp":
        return mcp_server.serve_stdio(repo_root)

    payload, code = _dispatch(args, repo_root)
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
