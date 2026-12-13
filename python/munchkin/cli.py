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


def _emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="munchkin")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("--repo", default=".")

    p_restart = sub.add_parser("restart")
    p_restart.add_argument("--repo", default=".")
    p_restart.add_argument("--hard", action="store_true")

    p_pause = sub.add_parser("pause")
    p_pause.add_argument("--repo", default=".")
    p_pause.add_argument("target", nargs="?", default=None)

    p_resume = sub.add_parser("resume")
    p_resume.add_argument("--repo", default=".")
    p_resume.add_argument("target", nargs="?", default=None)

    p_clear = sub.add_parser("clear")
    p_clear.add_argument("--repo", default=".")

    p_status = sub.add_parser("status")
    p_status.add_argument("--repo", default=".")
    p_status.add_argument("--full", action="store_true")

    p_list = sub.add_parser("list")
    p_list.add_argument("--repo", default=".")
    p_list.add_argument("--agent", default=None)
    p_list.add_argument("--convo", default=None)
    p_list.add_argument("--bucket", default=None)

    p_create = sub.add_parser("create")
    p_create.add_argument("--repo", default=".")
    p_create.add_argument("--agent", default="agy")
    p_create.add_argument("--convo", required=True)
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--summary", required=True)
    p_create.add_argument("--fix", required=True)
    p_create.add_argument("--user-message", default=None)

    p_stage = sub.add_parser("stage")
    p_stage.add_argument("--repo", default=".")
    p_stage.add_argument("-a", "--all", action="store_true", dest="all_flag")
    p_stage.add_argument("targets", nargs="*")

    p_proc = sub.add_parser("process")
    p_proc.add_argument("--repo", default=".")
    p_proc.add_argument("-a", "--all", action="store_true", dest="all_flag")
    p_proc.add_argument("targets", nargs="*")

    p_app = sub.add_parser("approve")
    p_app.add_argument("--repo", default=".")
    p_app.add_argument("-a", "--all", action="store_true", dest="all_flag")
    p_app.add_argument("targets", nargs="*")

    p_reopen = sub.add_parser("reopen")
    p_reopen.add_argument("--repo", default=".")
    p_reopen.add_argument("targets", nargs="+")

    p_xfer = sub.add_parser("transfer")
    p_xfer.add_argument("--repo", default=".")
    p_xfer.add_argument("issue_id", type=int)
    p_xfer.add_argument("agent")
    p_xfer.add_argument("convo_id")

    p_apply = sub.add_parser("apply")
    p_apply.add_argument("--repo", default=".")
    p_apply.add_argument("--payload", default=None)

    p_kick = sub.add_parser("kick")
    p_kick.add_argument("--repo", default=".")
    p_kick.add_argument("--agent", required=True)
    p_kick.add_argument("--convo", required=True)
    p_kick.add_argument("--message", required=True)

    p_chat = sub.add_parser("chat")
    p_chat.add_argument("--repo", default=".")
    p_chat.add_argument("--id", type=int, required=True)
    p_chat.add_argument("--message", required=True)

    p_hook = sub.add_parser("hook")
    p_hook.add_argument("event")

    p_mcp = sub.add_parser("mcp")
    p_mcp.add_argument("--repo", default=".")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    norm_argv = ["--all" if tok == "-all" else tok for tok in raw_argv]
    args = parser.parse_args(norm_argv)

    if args.cmd == "hook":
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        resp = hooks.handle_hook(args.event, payload)
        return _emit(resp, 0)

    repo_root = Path(args.repo).resolve()

    if args.cmd == "mcp":
        return mcp_server.serve_stdio(repo_root)

    try:
        if args.cmd == "init":
            return _emit(store.init_env(repo_root, _munchkin_root()))
        if args.cmd == "restart":
            return _emit(store.restart_env(repo_root, _munchkin_root(), hard=bool(args.hard)))
        if args.cmd == "pause":
            return _emit(store.pause_env(repo_root, args.target))
        if args.cmd == "resume":
            return _emit(store.resume_env(repo_root, args.target))
        if args.cmd == "clear":
            return _emit(store.clear_env(repo_root))
        if args.cmd == "status":
            return _emit(store.status_summary(repo_root, full=bool(args.full)))
        if args.cmd == "list":
            recs = store.scan_issues(repo_root, agent=args.agent, convo_id=args.convo, bucket=args.bucket)
            return _emit({"ok": True, "issues": [r.summary_dict() for r in recs]})
        if args.cmd == "create":
            rec = store.create_issue(
                repo_root,
                agent=args.agent,
                convo_id=args.convo,
                title=args.title,
                issue_summary=args.summary,
                proposed_fix=args.fix,
                user_message=args.user_message,
            )
            return _emit({"ok": True, "issue": rec.summary_dict()})
        if args.cmd == "stage":
            ids, all_flag = _parse_targets(args.targets)
            all_flag = all_flag or bool(args.all_flag)
            res = store.stage_issues(repo_root, ids, all_flag, transport.preflight_target, transport.dispatch_target)
            return _emit(res, 0 if res.get("ok") else 1)
        if args.cmd == "process":
            ids, all_flag = _parse_targets(args.targets)
            all_flag = all_flag or bool(args.all_flag)
            res = store.process_issues(repo_root, ids, all_flag, transport.preflight_target, transport.dispatch_target)
            return _emit(res, 0 if res.get("ok") else 1)
        if args.cmd == "approve":
            ids, all_flag = _parse_targets(args.targets)
            all_flag = all_flag or bool(args.all_flag)
            return _emit(store.approve_issues(repo_root, ids, all_flag))
        if args.cmd == "reopen":
            ids, all_flag = _parse_targets(args.targets)
            if all_flag:
                raise store.MunchkinError(":MunchkinReopen requires explicit issue ID(s), not -all.")
            return _emit(store.reopen_issues(repo_root, ids))
        if args.cmd == "transfer":
            return _emit(store.transfer_issue(repo_root, args.issue_id, args.agent, args.convo_id))
        if args.cmd == "apply":
            raw_json = args.payload if args.payload is not None else sys.stdin.read()
            payload = json.loads(raw_json) if (raw_json and raw_json.strip()) else {}
            if not isinstance(payload, dict):
                raise store.MunchkinError("apply payload must be a JSON object.")
            res = store.apply_batch(repo_root, payload, transport.preflight_target, transport.dispatch_target)
            return _emit(res, 0 if res.get("ok") else 1)
        if args.cmd == "kick":
            res = store.kick_message(
                repo_root,
                args.agent,
                args.convo,
                args.message,
                transport.preflight_target,
                transport.dispatch_target,
            )
            return _emit(res, 0 if res.get("ok") else 1)
        if args.cmd == "chat":
            res = store.chat_issue(
                repo_root,
                args.id,
                args.message,
                transport.preflight_target,
                transport.dispatch_target,
            )
            return _emit(res, 0 if res.get("ok") else 1)
    except store.MunchkinError as exc:
        return _emit({"ok": False, "error": str(exc)}, 1)

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
