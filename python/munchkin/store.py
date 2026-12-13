"""Core state, issue store, lifecycle transitions, and locking for Munchkin."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from . import plugin_gen
from .yaml_io import atomic_write_text, dumps_issue_yaml, loads_issue_yaml, slugify

BUCKETS = ("issues", "staged", "fixed")
MAX_CONSULT_ROUNDS = 6


class MunchkinError(RuntimeError):
    """Domain error with user-facing message."""


@dataclass
class IssueRecord:
    id: int
    bucket: str
    agent: str
    convo_id: str
    path: Path
    data: dict[str, Any]

    def summary_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.data.get("title", ""),
            "fixed": bool(self.data.get("fixed", False)),
            "bucket": self.bucket,
            "agent": self.agent,
            "convo_id": self.convo_id,
            "assignee": self.data.get("assignee"),
            "ownership_history": self.data.get("ownership_history", []),
            "files_touched": self.data.get("files_touched", []),
            "path": str(self.path),
        }

    def detail_dict(self) -> dict[str, Any]:
        out = self.summary_dict()
        out["issue_summary"] = str(self.data.get("issue_summary") or "")
        out["proposed_fix"] = str(self.data.get("proposed_fix") or "")
        out["staging"] = str(self.data.get("staging") or "")
        out["staging_comments"] = str(self.data.get("staging_comments") or "")
        return out


def munchkin_dir(repo_root: Path) -> Path:
    return repo_root / ".munchkin"


def state_path(repo_root: Path) -> Path:
    return munchkin_dir(repo_root) / ".state.json"


def lock_path(repo_root: Path) -> Path:
    return munchkin_dir(repo_root) / ".lock"


def consult_path(repo_root: Path, issue_id: int) -> Path:
    return munchkin_dir(repo_root) / "consults" / f"{issue_id}.convo.txt"


def is_initialized(repo_root: Path) -> bool:
    return munchkin_dir(repo_root).is_dir() and state_path(repo_root).is_file()


def session_key(agent: str, convo_id: str) -> str:
    return f"{agent}:{convo_id}"


def hash_text(text: str | None) -> str:
    normalized = (text or "").replace("\r\n", "\n").rstrip("\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _default_state() -> dict[str, Any]:
    return {
        "version": 1,
        "paused": False,
        "paused_sessions": [],
        "next_issue_id": 0,
        "sessions": {},
        "last_processed_comments_hash": {},
        "pending_updates": {},
        "pending_replies": {},
        "pending_issue_prompts": {},
        "mcp_reload_seq": 0,
        "mcp_pids": [],
        "stop_retries": {},
        "bg_task_awaits": {},
        "consults": {
            "open_awaits": {},
            "inbox": {},
            "rounds": {},
        },
    }


@contextmanager
def _locked_state(repo_root: Path) -> Iterator[dict[str, Any]]:
    if not is_initialized(repo_root):
        raise MunchkinError("Munchkin is not initialized in this repo. Run :MunchkinInit first.")
    lp = lock_path(repo_root)
    lp.parent.mkdir(parents=True, exist_ok=True)
    with open(lp, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            st = _read_state_unlocked(repo_root)
            yield st
            atomic_write_text(state_path(repo_root), json.dumps(st, indent=2, sort_keys=True) + "\n")
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _read_state_unlocked(repo_root: Path) -> dict[str, Any]:
    sp = state_path(repo_root)
    if not sp.is_file():
        return _default_state()
    raw = json.loads(sp.read_text(encoding="utf-8"))
    base = _default_state()
    for k, v in raw.items():
        if k == "consults" and isinstance(v, dict):
            base["consults"].update(v)
        else:
            base[k] = v
    return base


def read_state(repo_root: Path) -> dict[str, Any]:
    """Read `.state.json` safely under shared lock."""
    if not is_initialized(repo_root):
        raise MunchkinError("Munchkin is not initialized in this repo. Run :MunchkinInit first.")
    lp = lock_path(repo_root)
    with open(lp, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_SH)
        try:
            return _read_state_unlocked(repo_root)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def scan_issues(
    repo_root: Path,
    agent: str | None = None,
    convo_id: str | None = None,
    bucket: str | None = None,
) -> list[IssueRecord]:
    """Scan `.munchkin/<agent>/<convo_id>/{issues,staged,fixed}/*.yaml` directly."""
    root = munchkin_dir(repo_root)
    if not root.is_dir():
        return []

    records: list[IssueRecord] = []
    for agent_dir in sorted(root.iterdir()):
        if not agent_dir.is_dir() or agent_dir.name in {"consults", ".logs"} or agent_dir.name.startswith("."):
            continue
        if agent is not None and agent_dir.name != agent:
            continue
        for convo_dir in sorted(agent_dir.iterdir()):
            if not convo_dir.is_dir() or convo_dir.name.startswith("."):
                continue
            if convo_id is not None and convo_dir.name != convo_id:
                continue
            for b_name in BUCKETS:
                if bucket is not None and b_name != bucket:
                    continue
                b_dir = convo_dir / b_name
                if not b_dir.is_dir():
                    continue
                for ypath in sorted(b_dir.glob("*.yaml")):
                    try:
                        data = loads_issue_yaml(ypath.read_text(encoding="utf-8"))
                    except OSError:
                        continue
                    raw_id = data.get("id")
                    if not isinstance(raw_id, int):
                        # Fallback to filename prefix `<id>-...`
                        prefix = ypath.stem.split("-", 1)[0]
                        if prefix.isdigit():
                            raw_id = int(prefix)
                            data["id"] = raw_id
                        else:
                            continue
                    records.append(
                        IssueRecord(
                            id=raw_id,
                            bucket=b_name,
                            agent=agent_dir.name,
                            convo_id=convo_dir.name,
                            path=ypath,
                            data=data,
                        )
                    )
    records.sort(key=lambda r: r.id)
    return records


def _reconcile_state_dict(repo_root: Path, st: dict[str, Any]) -> None:
    """Drop stale bookkeeping for YAMLs deleted directly on disk by the user."""
    records = scan_issues(repo_root)
    live_ids = {str(r.id) for r in records}
    staged_ids = {str(r.id) for r in records if r.bucket == "staged"}

    for mapping_key in ("last_processed_comments_hash", "pending_updates", "pending_replies"):
        mapping = st.get(mapping_key, {})
        for k in list(mapping.keys()):
            if k not in live_ids:
                del mapping[k]
            elif mapping_key == "pending_updates" and k not in staged_ids:
                del mapping[k]

    consults = st.setdefault("consults", {"open_awaits": {}, "inbox": {}, "rounds": {}})
    rounds = consults.setdefault("rounds", {})
    for k in list(rounds.keys()):
        if k not in live_ids:
            del rounds[k]

    open_awaits = consults.setdefault("open_awaits", {})
    for sk, awaited_ids in list(open_awaits.items()):
        if isinstance(awaited_ids, list):
            kept = [str(i) for i in awaited_ids if str(i) in live_ids]
            if kept:
                open_awaits[sk] = kept
            else:
                del open_awaits[sk]


def reconcile_state(repo_root: Path) -> None:
    """Reconcile `.state.json` against the living `.munchkin/` directory."""
    if not is_initialized(repo_root):
        return
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)


def init_env(repo_root: Path, munchkin_root: Path, python_exe: str | None = None) -> dict[str, Any]:
    """Initialize `.munchkin/`, `.agents/plugins/munchkin/`, and `.git/info/exclude`."""
    m_dir = munchkin_dir(repo_root)
    m_dir.mkdir(parents=True, exist_ok=True)
    (m_dir / "consults").mkdir(parents=True, exist_ok=True)
    sp = state_path(repo_root)
    if not sp.exists():
        atomic_write_text(sp, json.dumps(_default_state(), indent=2, sort_keys=True) + "\n")
    plugin_dir = plugin_gen.install_agy_plugin(repo_root, munchkin_root, python_exe=python_exe)
    plugin_gen.add_git_excludes(repo_root)
    return {
        "ok": True,
        "initialized": True,
        "munchkin_dir": str(m_dir),
        "plugin_dir": str(plugin_dir),
    }


def is_paused(st: dict[str, Any], agent: str | None = None, convo_id: str | None = None) -> bool:
    """Return True if repo-wide pause is active or `(agent, convo_id)` is individually paused."""
    if bool(st.get("paused", False)):
        return True
    if agent and convo_id:
        return session_key(agent, convo_id) in (st.get("paused_sessions") or [])
    return False


def _known_convos(repo_root: Path, st: dict[str, Any], agent: str | None = None) -> list[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for sess in st.get("sessions", {}).values():
        a = str(sess.get("agent", "") or "")
        c = str(sess.get("convo_id", "") or "")
        if a and c and (agent is None or a == agent):
            found.add((a, c))
    root = munchkin_dir(repo_root)
    if root.is_dir():
        for agent_dir in root.iterdir():
            if not agent_dir.is_dir() or agent_dir.name in {"consults", ".logs"} or agent_dir.name.startswith("."):
                continue
            if agent is not None and agent_dir.name != agent:
                continue
            for convo_dir in agent_dir.iterdir():
                if convo_dir.is_dir() and not convo_dir.name.startswith("."):
                    found.add((agent_dir.name, convo_dir.name))
    return sorted(found)


def resolve_convo_id(
    repo_root: Path,
    agent: str,
    prefix: str,
    *,
    allow_new: bool = False,
    state: dict[str, Any] | None = None,
) -> str:
    """Resolve an exact conversation ID or unambiguous prefix for `agent`."""
    if not prefix:
        raise MunchkinError("Conversation ID/prefix must not be empty.")
    st = state if state is not None else (read_state(repo_root) if is_initialized(repo_root) else {})
    candidates = [cid for _, cid in _known_convos(repo_root, st, agent=agent)]
    if prefix in candidates:
        return prefix
    matches = [c for c in candidates if c.startswith(prefix)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise MunchkinError(f"Ambiguous conversation prefix '{prefix}' for {agent}: matches {', '.join(matches[:5])}")
    if allow_new:
        return prefix
    raise MunchkinError(f"No conversation matching '{prefix}' found for {agent}.")


def resolve_session_target(
    repo_root: Path,
    target: str,
    *,
    state: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve `<agent>/<prefix>`, `<agent>:<prefix>`, or `<prefix>` to a single known `(agent, convo_id)`."""
    if "/" in target:
        spec_agent, prefix = target.split("/", 1)
    elif ":" in target:
        spec_agent, prefix = target.split(":", 1)
    else:
        spec_agent, prefix = None, target
    if not prefix:
        raise MunchkinError(f"No conversation matching '{target}' found.")
    st = state if state is not None else (read_state(repo_root) if is_initialized(repo_root) else {})
    candidates = _known_convos(repo_root, st, agent=spec_agent)
    exact = [item for item in candidates if item[1] == prefix]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        labels = [f"{a}/{c}" for a, c in exact[:5]]
        raise MunchkinError(f"Ambiguous conversation '{target}': matches {', '.join(labels)}")
    matches = [item for item in candidates if item[1].startswith(prefix)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        labels = [f"{a}/{c}" for a, c in matches[:5]]
        raise MunchkinError(f"Ambiguous conversation prefix '{target}': matches {', '.join(labels)}")
    raise MunchkinError(f"No conversation matching '{target}' found.")


def pause_env(repo_root: Path, target: str | None = None) -> dict[str, Any]:
    """Pause Munchkin hook enforcement repo-wide or for one conversation."""
    with _locked_state(repo_root) as st:
        if target is None:
            st["paused"] = True
            return {"ok": True, "paused": True, "paused_sessions": list(st.get("paused_sessions", []))}
        agent, cid = resolve_session_target(repo_root, target, state=st)
        sk = session_key(agent, cid)
        paused_list = set(st.get("paused_sessions") or [])
        paused_list.add(sk)
        st["paused_sessions"] = sorted(paused_list)
        return {
            "ok": True,
            "paused": bool(st.get("paused", False)),
            "paused_session": sk,
            "paused_sessions": list(st["paused_sessions"]),
        }


def resume_env(repo_root: Path, target: str | None = None) -> dict[str, Any]:
    """Resume Munchkin hook enforcement repo-wide or for one conversation."""
    with _locked_state(repo_root) as st:
        if target is None:
            st["paused"] = False
            st["paused_sessions"] = []
            return {"ok": True, "paused": False, "paused_sessions": []}
        agent, cid = resolve_session_target(repo_root, target, state=st)
        sk = session_key(agent, cid)
        paused_list = [s for s in (st.get("paused_sessions") or []) if s != sk]
        st["paused_sessions"] = sorted(paused_list)
        return {
            "ok": True,
            "paused": bool(st.get("paused", False)),
            "resumed_session": sk,
            "paused_sessions": list(st["paused_sessions"]),
        }


def clear_env(repo_root: Path) -> dict[str, Any]:
    """Destroy `.munchkin/` and plugin artifacts while preserving user files."""
    m_dir = munchkin_dir(repo_root)
    if m_dir.exists():
        shutil.rmtree(m_dir)
    plugin_gen.clear_plugin_and_markers(repo_root)
    return {"ok": True, "cleared": True}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def register_mcp_pid(repo_root: Path, pid: int) -> None:
    """Record a running MCP server PID in `.state.json` (pruning dead PIDs)."""
    if not is_initialized(repo_root) or pid <= 0:
        return
    with _locked_state(repo_root) as st:
        live = sorted({int(p) for p in (st.get("mcp_pids") or []) if int(p) > 0 and _pid_alive(int(p))} | {int(pid)})
        st["mcp_pids"] = live


def unregister_mcp_pid(repo_root: Path, pid: int) -> None:
    """Remove an exiting MCP server PID from `.state.json`."""
    if not is_initialized(repo_root) or pid <= 0:
        return
    with _locked_state(repo_root) as st:
        live = sorted({int(p) for p in (st.get("mcp_pids") or []) if int(p) > 0 and int(p) != int(pid) and _pid_alive(int(p))})
        st["mcp_pids"] = live


def _discover_mcp_pids(repo_root: Path) -> list[int]:
    """Discover running `munchkin.cli mcp --repo <repo>` PIDs via untruncated `ps`."""
    try:
        proc = subprocess.run(
            ["ps", "-axww", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    target_repo = str(repo_root.resolve())
    self_pid = os.getpid()
    found: set[int] = set()
    for line in proc.stdout.splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid <= 0 or pid == self_pid:
            continue
        cmd = parts[1]
        if not re.search(r"\bmunchkin\.cli\b.*\bmcp\b", cmd):
            continue
        m_repo = re.search(r"--repo(?:\s+|=)(.+)$", cmd)
        if not m_repo:
            continue
        raw_repo = m_repo.group(1).strip()
        if " --" in raw_repo:
            raw_repo = raw_repo.split(" --", 1)[0].strip()
        raw_repo = raw_repo.strip("'\"")
        if not raw_repo:
            continue
        try:
            if str(Path(raw_repo).resolve()) == target_repo:
                found.add(pid)
        except OSError:
            continue
    return sorted(found)


def restart_env(
    repo_root: Path,
    munchkin_root: Path,
    *,
    hard: bool = False,
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Refresh plugin bundle and hot-reload (or hard-stop if `hard=True`) running MCP server(s)."""
    if not is_initialized(repo_root):
        raise MunchkinError("Munchkin is not initialized in this repo. Run :MunchkinInit first.")
    plugin_dir = plugin_gen.install_agy_plugin(repo_root, munchkin_root, python_exe=python_exe)
    plugin_gen.add_git_excludes(repo_root)

    signaled: list[int] = []
    untracked: list[int] = []
    with _locked_state(repo_root) as st:
        seq = int(st.get("mcp_reload_seq", 0)) + 1
        st["mcp_reload_seq"] = seq
        live_pids = sorted({int(p) for p in (st.get("mcp_pids") or []) if int(p) > 0 and _pid_alive(int(p))})
        discovered = _discover_mcp_pids(repo_root)
        untracked = sorted(p for p in discovered if p not in set(live_pids))
        targets = sorted(set(live_pids) | set(untracked)) if hard else live_pids
        sig = signal.SIGTERM if hard else getattr(signal, "SIGUSR1", None)
        if sig is not None:
            for p in targets:
                try:
                    os.kill(p, sig)
                    signaled.append(p)
                except OSError:
                    pass
        st["mcp_pids"] = [] if hard else live_pids

    return {
        "ok": True,
        "mode": "hard" if hard else "reload",
        "reload_seq": seq,
        "signaled_pids": signaled,
        "untracked_pids": untracked,
        "plugin_dir": str(plugin_dir),
    }


def register_session(
    repo_root: Path,
    agent: str,
    convo_id: str,
    *,
    pid: int | None = None,
    terminal: str | None = None,
    window_id: str | None = None,
    listen_on: str | None = None,
    tmux_socket: str | None = None,
    cwd: str | None = None,
    run_state: str | None = None,
) -> None:
    """Upsert live session/terminal metadata in `.state.json`."""
    if not is_initialized(repo_root):
        return
    with _locked_state(repo_root) as st:
        sessions = st.setdefault("sessions", {})
        key = session_key(agent, convo_id)
        entry = dict(sessions.get(key, {}))
        entry["agent"] = agent
        entry["convo_id"] = convo_id
        if pid is not None:
            entry["pid"] = pid
        if terminal is not None:
            entry["terminal"] = terminal
        if window_id is not None:
            entry["window_id"] = window_id
        if listen_on is not None:
            entry["listen_on"] = listen_on
        if tmux_socket is not None:
            entry["tmux_socket"] = tmux_socket
        if cwd is not None:
            entry["cwd"] = cwd
        if run_state is not None:
            entry["run_state"] = run_state
        entry["updated_at"] = time.time()
        sessions[key] = entry


def create_issue(
    repo_root: Path,
    agent: str,
    convo_id: str,
    title: str,
    issue_summary: str,
    proposed_fix: str,
    assignee: dict[str, str] | None = None,
    user_message: str | None = None,
) -> IssueRecord:
    """Create a new issue YAML in `.munchkin/<agent>/<convo_id>/issues/`."""
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        issue_id = int(st.get("next_issue_id", 0))
        st["next_issue_id"] = issue_id + 1

        slug = slugify(title)
        target_dir = munchkin_dir(repo_root) / agent / convo_id / "issues"
        target_dir.mkdir(parents=True, exist_ok=True)
        ypath = target_dir / f"{issue_id}-{slug}.yaml"

        data: dict[str, Any] = {
            "id": issue_id,
            "title": title,
            "fixed": False,
            "ownership_history": [],
            "issue_summary": issue_summary,
            "proposed_fix": proposed_fix,
        }
        if assignee:
            data["assignee"] = {
                "agent": assignee["agent"],
                "convo_id": assignee["convo_id"],
            }
        atomic_write_text(ypath, dumps_issue_yaml(data))
        stashed = str(st.get("pending_issue_prompts", {}).pop(session_key(agent, convo_id), "") or "").strip()
        init_user = str(user_message or "").strip() or stashed
        if init_user:
            append_history(repo_root, issue_id, "user", init_user, role="user")
        init_body = (
            f"Title: {title}\n"
            f"Summary: {issue_summary.strip()}\n"
            f"Proposed Fix: {proposed_fix.strip()}"
        )
        append_history(repo_root, issue_id, f"{agent} ({convo_id[:8]})", init_body, role="agent")
        return IssueRecord(
            id=issue_id,
            bucket="issues",
            agent=agent,
            convo_id=convo_id,
            path=ypath,
            data=data,
        )


def get_issue(repo_root: Path, issue_id: int) -> IssueRecord:
    for rec in scan_issues(repo_root):
        if rec.id == issue_id:
            return rec
    raise MunchkinError(f"Issue #{issue_id} not found.")


def search_issues(
    repo_root: Path,
    query: str | None = None,
    agent: str | None = None,
    convo_id: str | None = None,
    bucket: str | None = None,
) -> list[IssueRecord]:
    records = scan_issues(repo_root, agent=agent, convo_id=convo_id, bucket=bucket)
    if not query:
        return records
    q = query.lower()
    matched: list[IssueRecord] = []
    for rec in records:
        haystack = "\n".join(
            [
                str(rec.id),
                str(rec.data.get("title", "")),
                str(rec.data.get("issue_summary", "")),
                str(rec.data.get("proposed_fix", "")),
                str(rec.data.get("staging", "")),
                str(rec.data.get("staging_comments", "")),
                rec.agent,
                rec.convo_id,
            ]
        ).lower()
        if q in haystack:
            matched.append(rec)
    return matched


def _select_by_ids_or_all(
    records: list[IssueRecord],
    issue_ids: list[int],
    all_flag: bool,
    bucket_name: str,
) -> list[IssueRecord]:
    if all_flag:
        return [r for r in records if r.bucket == bucket_name]
    if not issue_ids:
        raise MunchkinError(f"Specify -all or one or more issue IDs in {bucket_name}/.")
    by_id = {r.id: r for r in records}
    selected: list[IssueRecord] = []
    for iid in issue_ids:
        rec = by_id.get(iid)
        if rec is None:
            raise MunchkinError(f"Issue #{iid} not found.")
        if rec.bucket != bucket_name:
            raise MunchkinError(f"Issue #{iid} is in '{rec.bucket}/', expected '{bucket_name}/'.")
        selected.append(rec)
    return selected


def _resolve_target_owner(rec: IssueRecord) -> tuple[str, str, bool]:
    assignee = rec.data.get("assignee")
    if isinstance(assignee, dict) and assignee.get("agent") and assignee.get("convo_id"):
        t_agent = str(assignee["agent"])
        t_convo = str(assignee["convo_id"])
        reassigned = (t_agent != rec.agent) or (t_convo != rec.convo_id)
        return t_agent, t_convo, reassigned
    return rec.agent, rec.convo_id, False


def _build_stage_prompt(
    items: list[tuple[IssueRecord, bool]],
    comments_by_id: dict[int, str] | None = None,
) -> str:
    lines = ["Munchkin :MunchkinStage — work the following staged issue(s):"]
    comments_map = comments_by_id or {}
    for rec, reassigned in items:
        title = str(rec.data.get("title", ""))
        comment = str(comments_map.get(rec.id, "")).strip()
        if reassigned:
            history = rec.data.get("ownership_history") or []
            if history and isinstance(history[-1], dict):
                prev_a = history[-1].get("agent", "")
                prev_c = history[-1].get("convo_id", "")
                prev = f"{prev_a}/{prev_c}"
            else:
                prev = f"{rec.agent}/{rec.convo_id}"
            summary = str(rec.data.get("issue_summary", "")).strip()
            fix = str(rec.data.get("proposed_fix", "")).strip()
            lines.append(
                f"\n- Issue #{rec.id} ({title}) [reassigned from {prev}]:\n"
                f"  issue_summary: {summary}\n"
                f"  proposed_fix: {fix}"
            )
        else:
            lines.append(f"- Issue #{rec.id}: {title}")
        if comment:
            lines.append(f"  user_comment:\n  {comment}")
    lines.append(
        '\nAfter implementing changes, call munchkin_update_staging (in agy: call_mcp_tool with ServerName="munchkin_munchkin", ToolName="munchkin_update_staging") for each issue with your staging summary and files_touched.'
    )
    return "\n".join(lines)


def _build_batch_prompt(actions: list[dict[str, Any]]) -> str:
    lines = ["Munchkin batch dispatch — work the following issue(s):"]
    for item in actions:
        kind = item["kind"]
        rec: IssueRecord = item["rec"]
        comment = str(item.get("comment") or "").strip()
        title = str(rec.data.get("title", ""))
        if kind == "stage":
            if item.get("reassigned"):
                history = rec.data.get("ownership_history") or []
                if history and isinstance(history[-1], dict):
                    prev_a = history[-1].get("agent", "")
                    prev_c = history[-1].get("convo_id", "")
                    prev = f"{prev_a}/{prev_c}"
                else:
                    prev = f"{rec.agent}/{rec.convo_id}"
                summary = str(rec.data.get("issue_summary", "")).strip()
                fix = str(rec.data.get("proposed_fix", "")).strip()
                lines.append(
                    f"\n- Issue #{rec.id} ({title}) [stage, reassigned from {prev}]:\n"
                    f"  issue_summary: {summary}\n"
                    f"  proposed_fix: {fix}"
                )
            else:
                lines.append(f"\n- Issue #{rec.id}: {title} [stage]")
            if comment:
                lines.append(f"  user_comment:\n  {comment}")
        elif kind == "restage":
            lines.append(f"\n- Issue #{rec.id} ({title}) [re-staged from fixed/]:")
            if comment:
                lines.append(f"  user_comment:\n  {comment}")
        elif kind == "comment":
            lines.append(
                f"\n- Issue #{rec.id} ({title}) [review comment]:\n"
                f"  staging_comments:\n  {comment}"
            )
    lines.append(
        '\nAfter implementing changes, call munchkin_update_staging (in agy: call_mcp_tool with ServerName="munchkin_munchkin", ToolName="munchkin_update_staging") for each issue with your staging summary and files_touched.'
    )
    return "\n".join(lines)


def _build_process_prompt(records: list[IssueRecord]) -> str:
    lines = ["Munchkin :MunchkinProcess — address updated staging_comments on:"]
    for rec in records:
        comments = str(rec.data.get("staging_comments", "")).strip()
        lines.append(
            f"\n- Issue #{rec.id} ({rec.data.get('title', '')}):\n"
            f"  staging_comments:\n  {comments}"
        )
    lines.append(
        '\nAfter updating the implementation, call munchkin_update_staging (in agy: call_mcp_tool with ServerName="munchkin_munchkin", ToolName="munchkin_update_staging") for each issue.'
    )
    return "\n".join(lines)


def stage_issues(
    repo_root: Path,
    issue_ids: list[int],
    all_flag: bool,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Pre-flight check, move issues/ -> staged/, and kick per (agent, convo_id) serially."""
    kicks: list[tuple[tuple[str, str], str, dict[str, Any], list[IssueRecord]]] = []
    aborted: list[dict[str, Any]] = []
    staged_records: list[IssueRecord] = []

    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        all_records = scan_issues(repo_root)
        selected = _select_by_ids_or_all(all_records, issue_ids, all_flag, "issues")
        if not selected:
            return {"ok": True, "staged": [], "dispatched": [], "aborted": [], "message": "No issues in issues/ to stage."}

        grouped: dict[tuple[str, str], list[tuple[IssueRecord, bool]]] = {}
        for rec in selected:
            t_agent, t_convo, reassigned = _resolve_target_owner(rec)
            grouped.setdefault((t_agent, t_convo), []).append((rec, reassigned))

        for (t_agent, t_convo), group_items in grouped.items():
            pf = preflight_fn(repo_root, t_agent, t_convo, st)
            if not pf.get("ok"):
                aborted.append(
                    {
                        "agent": t_agent,
                        "convo_id": t_convo,
                        "issue_ids": [r.id for r, _ in group_items],
                        "error": pf.get("error", "Target unreachable"),
                    }
                )
                continue

            moved_for_group: list[tuple[IssueRecord, bool]] = []
            for rec, reassigned in group_items:
                data = dict(rec.data)
                if reassigned:
                    history = list(data.get("ownership_history") or [])
                    history.append({"agent": rec.agent, "convo_id": rec.convo_id})
                    data["ownership_history"] = history
                data.pop("assignee", None)
                data.setdefault("files_touched", [])
                data.setdefault("staging", "")
                data.setdefault("staging_comments", "")

                dest_dir = munchkin_dir(repo_root) / t_agent / t_convo / "staged"
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest_path = dest_dir / rec.path.name
                atomic_write_text(dest_path, dumps_issue_yaml(data))
                if rec.path != dest_path and rec.path.exists():
                    rec.path.unlink()

                st.setdefault("pending_updates", {})[str(rec.id)] = True
                st.setdefault("stop_retries", {}).pop(session_key(t_agent, t_convo), None)
                st.setdefault("last_processed_comments_hash", {})[str(rec.id)] = hash_text(
                    str(data.get("staging_comments", ""))
                )

                new_rec = IssueRecord(
                    id=rec.id,
                    bucket="staged",
                    agent=t_agent,
                    convo_id=t_convo,
                    path=dest_path,
                    data=data,
                )
                staged_records.append(new_rec)
                needs_context = reassigned or bool(data.get("ownership_history"))
                moved_for_group.append((new_rec, needs_context))

            prompt = _build_stage_prompt(moved_for_group)
            kicks.append(((t_agent, t_convo), prompt, pf, [r for r, _ in moved_for_group]))

    # Dispatch outside the state lock, serially across distinct (agent, convo_id)
    dispatched: list[dict[str, Any]] = []
    for (t_agent, t_convo), prompt, pf, recs in kicks:
        res = dispatch_fn(repo_root, t_agent, t_convo, prompt, pf, recs)
        dispatched.append(
            {
                "agent": t_agent,
                "convo_id": t_convo,
                "issue_ids": [r.id for r in recs],
                **res,
            }
        )

    ok = len(aborted) == 0 and all(d.get("ok", False) for d in dispatched)
    return {
        "ok": ok,
        "staged": [r.summary_dict() for r in staged_records],
        "dispatched": dispatched,
        "aborted": aborted,
    }


def process_issues(
    repo_root: Path,
    issue_ids: list[int],
    all_flag: bool,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Kick staged/ issues whose staging_comments changed; flag fixed:true without moving."""
    kicks: list[tuple[tuple[str, str], str, dict[str, Any], list[IssueRecord]]] = []
    flagged_fixed: list[int] = []
    skipped_unchanged: list[int] = []
    aborted: list[dict[str, Any]] = []
    processed_ids: list[int] = []

    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        all_records = scan_issues(repo_root)
        selected = _select_by_ids_or_all(all_records, issue_ids, all_flag, "staged")
        if not selected:
            return {
                "ok": True,
                "processed": [],
                "skipped_unchanged": [],
                "flagged_fixed": [],
                "dispatched": [],
                "aborted": [],
                "message": "No issues in staged/ to process.",
            }

        hashes = st.setdefault("last_processed_comments_hash", {})
        grouped: dict[tuple[str, str], list[IssueRecord]] = {}

        for rec in selected:
            if bool(rec.data.get("fixed", False)):
                flagged_fixed.append(rec.id)
                continue
            cur_hash = hash_text(str(rec.data.get("staging_comments", "")))
            prev_hash = hashes.get(str(rec.id), hash_text(""))
            if cur_hash == prev_hash:
                skipped_unchanged.append(rec.id)
                continue
            grouped.setdefault((rec.agent, rec.convo_id), []).append(rec)

        for (t_agent, t_convo), group_recs in grouped.items():
            pf = preflight_fn(repo_root, t_agent, t_convo, st)
            if not pf.get("ok"):
                aborted.append(
                    {
                        "agent": t_agent,
                        "convo_id": t_convo,
                        "issue_ids": [r.id for r in group_recs],
                        "error": pf.get("error", "Target unreachable"),
                    }
                )
                continue

            for rec in group_recs:
                cmt = str(rec.data.get("staging_comments", ""))
                hashes[str(rec.id)] = hash_text(cmt)
                st.setdefault("pending_updates", {})[str(rec.id)] = True
                st.setdefault("stop_retries", {}).pop(session_key(t_agent, t_convo), None)
                if cmt.strip():
                    append_history(repo_root, rec.id, "user", cmt.strip(), role="user")
                processed_ids.append(rec.id)

            kicks.append(((t_agent, t_convo), _build_process_prompt(group_recs), pf, group_recs))

    dispatched: list[dict[str, Any]] = []
    for (t_agent, t_convo), prompt, pf, recs in kicks:
        res = dispatch_fn(repo_root, t_agent, t_convo, prompt, pf, recs)
        dispatched.append(
            {
                "agent": t_agent,
                "convo_id": t_convo,
                "issue_ids": [r.id for r in recs],
                **res,
            }
        )

    ok = len(aborted) == 0 and all(d.get("ok", False) for d in dispatched)
    return {
        "ok": ok,
        "processed": processed_ids,
        "skipped_unchanged": skipped_unchanged,
        "flagged_fixed": flagged_fixed,
        "dispatched": dispatched,
        "aborted": aborted,
    }


def approve_issues(repo_root: Path, issue_ids: list[int], all_flag: bool) -> dict[str, Any]:
    """Set fixed: true and move staged/ -> fixed/."""
    approved: list[dict[str, Any]] = []
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        all_records = scan_issues(repo_root)
        selected = _select_by_ids_or_all(all_records, issue_ids, all_flag, "staged")
        for rec in selected:
            data = dict(rec.data)
            data["fixed"] = True
            dest_dir = munchkin_dir(repo_root) / rec.agent / rec.convo_id / "fixed"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = dest_dir / rec.path.name
            atomic_write_text(dest_path, dumps_issue_yaml(data))
            if rec.path != dest_path and rec.path.exists():
                rec.path.unlink()
            st.get("pending_updates", {}).pop(str(rec.id), None)
            approved.append({"id": rec.id, "path": str(dest_path)})
    return {"ok": True, "approved": approved}


def reopen_issues(repo_root: Path, issue_ids: list[int]) -> dict[str, Any]:
    """Set fixed: false and move fixed/ -> staged/."""
    if not issue_ids:
        raise MunchkinError("Specify one or more issue IDs to reopen.")
    reopened: list[dict[str, Any]] = []
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        all_records = scan_issues(repo_root)
        selected = _select_by_ids_or_all(all_records, issue_ids, False, "fixed")
        for rec in selected:
            data = dict(rec.data)
            data["fixed"] = False
            data.setdefault("files_touched", [])
            data.setdefault("staging", "")
            data.setdefault("staging_comments", "")
            dest_dir = munchkin_dir(repo_root) / rec.agent / rec.convo_id / "staged"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = dest_dir / rec.path.name
            atomic_write_text(dest_path, dumps_issue_yaml(data))
            if rec.path != dest_path and rec.path.exists():
                rec.path.unlink()
            reopened.append({"id": rec.id, "path": str(dest_path)})
    return {"ok": True, "reopened": reopened}


def drop_issues(repo_root: Path, issue_ids: list[int]) -> dict[str, Any]:
    """Delete issue YAML(s) from disk and reconcile `.state.json`."""
    if not issue_ids:
        raise MunchkinError("Specify one or more issue IDs to drop.")
    dropped: list[dict[str, Any]] = []
    with _locked_state(repo_root) as st:
        by_id = {r.id: r for r in scan_issues(repo_root)}
        for iid in issue_ids:
            rec = by_id.get(int(iid))
            if rec is None:
                raise MunchkinError(f"Issue #{iid} not found.")
            if rec.path.exists():
                rec.path.unlink()
            cpath = consult_path(repo_root, rec.id)
            if cpath.exists():
                cpath.unlink()
            dropped.append({"id": rec.id, "bucket": rec.bucket, "path": str(rec.path)})
        _reconcile_state_dict(repo_root, st)
    return {"ok": True, "dropped": dropped}


def apply_batch(
    repo_root: Path,
    batch: dict[str, Any],
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Atomically apply drop/approve/stage/restage/comment batch and kick per target convo."""
    raw_drop = [int(x) for x in (batch.get("drop") or [])]
    drop_set = set(raw_drop)
    raw_approve = [int(x) for x in (batch.get("approve") or []) if int(x) not in drop_set]
    approve_set = set(raw_approve)

    def _norm_comment_items(key: str, excluded: set[int]) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        for entry in batch.get(key) or []:
            if isinstance(entry, dict) and "id" in entry:
                iid = int(entry["id"])
                if iid not in excluded:
                    out.append((iid, str(entry.get("comment") or "")))
        return out

    stage_reqs = _norm_comment_items("stage", drop_set)
    restage_reqs = _norm_comment_items("restage", drop_set)
    comment_reqs = _norm_comment_items("comment", drop_set | approve_set)

    dropped: list[dict[str, Any]] = []
    approved: list[dict[str, Any]] = []
    staged: list[dict[str, Any]] = []
    restaged: list[dict[str, Any]] = []
    commented: list[dict[str, Any]] = []
    aborted: list[dict[str, Any]] = []
    kicks: list[tuple[tuple[str, str], str, dict[str, Any], list[IssueRecord]]] = []

    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        by_id = {r.id: r for r in scan_issues(repo_root)}

        for iid in raw_drop:
            rec = by_id.pop(iid, None)
            if rec is not None:
                if rec.path.exists():
                    rec.path.unlink()
                cpath = consult_path(repo_root, rec.id)
                if cpath.exists():
                    cpath.unlink()
                dropped.append({"id": rec.id, "bucket": rec.bucket, "path": str(rec.path)})
        if dropped:
            _reconcile_state_dict(repo_root, st)
            by_id = {r.id: r for r in scan_issues(repo_root)}

        for iid in raw_approve:
            rec = by_id.get(iid)
            if rec is None or rec.bucket != "staged":
                continue
            data = dict(rec.data)
            data["fixed"] = True
            dest_dir = munchkin_dir(repo_root) / rec.agent / rec.convo_id / "fixed"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = dest_dir / rec.path.name
            atomic_write_text(dest_path, dumps_issue_yaml(data))
            if rec.path != dest_path and rec.path.exists():
                rec.path.unlink()
            st.get("pending_updates", {}).pop(str(rec.id), None)
            approved.append({"id": rec.id, "path": str(dest_path)})
            by_id[iid] = IssueRecord(rec.id, "fixed", rec.agent, rec.convo_id, dest_path, data)

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for iid, cmt in stage_reqs:
            rec = by_id.get(iid)
            if rec is None or rec.bucket != "issues":
                continue
            t_agent, t_convo, reassigned = _resolve_target_owner(rec)
            grouped.setdefault((t_agent, t_convo), []).append(
                {"kind": "stage", "rec": rec, "reassigned": reassigned, "comment": cmt}
            )
        for iid, cmt in restage_reqs:
            rec = by_id.get(iid)
            if rec is None or rec.bucket != "fixed":
                continue
            grouped.setdefault((rec.agent, rec.convo_id), []).append(
                {"kind": "restage", "rec": rec, "reassigned": False, "comment": cmt}
            )
        for iid, cmt in comment_reqs:
            rec = by_id.get(iid)
            if rec is None or rec.bucket != "staged" or not cmt.strip():
                continue
            grouped.setdefault((rec.agent, rec.convo_id), []).append(
                {"kind": "comment", "rec": rec, "reassigned": False, "comment": cmt}
            )

        for (t_agent, t_convo), items in grouped.items():
            pf = preflight_fn(repo_root, t_agent, t_convo, st)
            if not pf.get("ok"):
                aborted.append(
                    {
                        "agent": t_agent,
                        "convo_id": t_convo,
                        "issue_ids": [it["rec"].id for it in items],
                        "error": pf.get("error", "Target unreachable"),
                    }
                )
                continue

            prompt_actions: list[dict[str, Any]] = []
            recs_for_group: list[IssueRecord] = []
            for it in items:
                kind = it["kind"]
                rec = it["rec"]
                cmt = it["comment"]
                data = dict(rec.data)

                if kind == "stage":
                    if it["reassigned"]:
                        history = list(data.get("ownership_history") or [])
                        history.append({"agent": rec.agent, "convo_id": rec.convo_id})
                        data["ownership_history"] = history
                    data.pop("assignee", None)
                    data.setdefault("files_touched", [])
                    data.setdefault("staging", "")
                    if cmt.strip():
                        data["staging_comments"] = cmt
                    else:
                        data.setdefault("staging_comments", "")
                    dest_dir = munchkin_dir(repo_root) / t_agent / t_convo / "staged"
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest_path = dest_dir / rec.path.name
                    atomic_write_text(dest_path, dumps_issue_yaml(data))
                    if rec.path != dest_path and rec.path.exists():
                        rec.path.unlink()
                    new_rec = IssueRecord(rec.id, "staged", t_agent, t_convo, dest_path, data)
                    staged.append(new_rec.summary_dict())
                    needs_ctx = bool(it["reassigned"] or data.get("ownership_history"))
                    prompt_actions.append(
                        {"kind": "stage", "rec": new_rec, "reassigned": needs_ctx, "comment": cmt}
                    )
                elif kind == "restage":
                    data["fixed"] = False
                    data.setdefault("files_touched", [])
                    data.setdefault("staging", "")
                    if cmt.strip():
                        data["staging_comments"] = cmt
                    else:
                        data.setdefault("staging_comments", "")
                    dest_dir = munchkin_dir(repo_root) / rec.agent / rec.convo_id / "staged"
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest_path = dest_dir / rec.path.name
                    atomic_write_text(dest_path, dumps_issue_yaml(data))
                    if rec.path != dest_path and rec.path.exists():
                        rec.path.unlink()
                    new_rec = IssueRecord(rec.id, "staged", rec.agent, rec.convo_id, dest_path, data)
                    restaged.append(new_rec.summary_dict())
                    prompt_actions.append(
                        {"kind": "restage", "rec": new_rec, "reassigned": False, "comment": cmt}
                    )
                else:
                    data["staging_comments"] = cmt
                    atomic_write_text(rec.path, dumps_issue_yaml(data))
                    new_rec = IssueRecord(rec.id, "staged", rec.agent, rec.convo_id, rec.path, data)
                    commented.append(new_rec.summary_dict())
                    prompt_actions.append(
                        {"kind": "comment", "rec": new_rec, "reassigned": False, "comment": cmt}
                    )

                st.setdefault("pending_updates", {})[str(rec.id)] = True
                st.setdefault("stop_retries", {}).pop(session_key(t_agent, t_convo), None)
                st.setdefault("last_processed_comments_hash", {})[str(rec.id)] = hash_text(
                    str(data.get("staging_comments", ""))
                )
                if cmt.strip():
                    append_history(repo_root, rec.id, "user", cmt.strip(), role="user")
                recs_for_group.append(new_rec)

            kicks.append(((t_agent, t_convo), _build_batch_prompt(prompt_actions), pf, recs_for_group))

    dispatched: list[dict[str, Any]] = []
    for (t_agent, t_convo), prompt, pf, recs in kicks:
        res = dispatch_fn(repo_root, t_agent, t_convo, prompt, pf, recs)
        dispatched.append(
            {
                "agent": t_agent,
                "convo_id": t_convo,
                "issue_ids": [r.id for r in recs],
                **res,
            }
        )

    ok = len(aborted) == 0 and all(d.get("ok", False) for d in dispatched)
    return {
        "ok": ok,
        "dropped": dropped,
        "approved": approved,
        "staged": staged,
        "restaged": restaged,
        "commented": commented,
        "dispatched": dispatched,
        "aborted": aborted,
    }


def transfer_issue(
    repo_root: Path,
    issue_id: int,
    target_agent: str,
    target_convo_id: str,
) -> dict[str, Any]:
    """Reassign an issue to a new (agent, convo_id), preserving bucket and history."""
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        target_convo_id = resolve_convo_id(
            repo_root, target_agent, target_convo_id, allow_new=True, state=st
        )
        rec = get_issue(repo_root, issue_id)
        if rec.agent == target_agent and rec.convo_id == target_convo_id:
            return {"ok": True, "transferred": rec.summary_dict(), "unchanged": True}

        data = dict(rec.data)
        history = list(data.get("ownership_history") or [])
        history.append({"agent": rec.agent, "convo_id": rec.convo_id})
        data["ownership_history"] = history
        data.pop("assignee", None)

        dest_dir = munchkin_dir(repo_root) / target_agent / target_convo_id / rec.bucket
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / rec.path.name
        atomic_write_text(dest_path, dumps_issue_yaml(data))
        if rec.path != dest_path and rec.path.exists():
            rec.path.unlink()

        st.get("pending_updates", {}).pop(str(rec.id), None)
        st.get("stop_retries", {}).pop(session_key(rec.agent, rec.convo_id), None)

        updated = IssueRecord(
            id=rec.id,
            bucket=rec.bucket,
            agent=target_agent,
            convo_id=target_convo_id,
            path=dest_path,
            data=data,
        )
        return {"ok": True, "transferred": updated.summary_dict()}


def _apply_staging_update(
    repo_root: Path,
    st: dict[str, Any],
    rec: IssueRecord,
    staging: str,
    files_touched: list[str] | None = None,
) -> IssueRecord:
    if rec.bucket != "staged":
        raise MunchkinError(f"Issue #{rec.id} is in '{rec.bucket}/'; only staged issues can update staging.")
    data = dict(rec.data)
    data["staging"] = staging
    if files_touched:
        explicit_files = sorted({f for f in files_touched if f})
        if explicit_files:
            data["files_touched"] = explicit_files
    atomic_write_text(rec.path, dumps_issue_yaml(data))
    st.get("pending_updates", {}).pop(str(rec.id), None)
    st.get("pending_replies", {}).pop(str(rec.id), None)
    st.get("stop_retries", {}).pop(session_key(rec.agent, rec.convo_id), None)
    hist_body = staging.strip()
    if files_touched:
        explicit_files = sorted({f for f in files_touched if f})
        if explicit_files:
            hist_body = f"{hist_body}\nFiles: {', '.join(explicit_files)}" if hist_body else f"Files: {', '.join(explicit_files)}"
    if hist_body:
        append_history(repo_root, rec.id, f"{rec.agent} ({rec.convo_id[:8]})", hist_body, role="agent")
    return IssueRecord(
        id=rec.id,
        bucket=rec.bucket,
        agent=rec.agent,
        convo_id=rec.convo_id,
        path=rec.path,
        data=data,
    )


def update_staging(
    repo_root: Path,
    issue_id: int,
    staging: str,
    files_touched: list[str] | None = None,
) -> IssueRecord:
    """Update `staging` (and replace `files_touched` when provided) on a staged issue, clearing pending update."""
    with _locked_state(repo_root) as st:
        rec = get_issue(repo_root, issue_id)
        return _apply_staging_update(repo_root, st, rec, staging, files_touched)


def update_staging_batch(
    repo_root: Path,
    updates: list[dict[str, Any]],
) -> list[IssueRecord]:
    """Update multiple staged issues in a single locked operation."""
    if not updates:
        raise MunchkinError("updates list must not be empty.")
    with _locked_state(repo_root) as st:
        by_id = {r.id: r for r in scan_issues(repo_root)}
        targets: list[tuple[IssueRecord, str, list[str] | None]] = []
        for entry in updates:
            if not isinstance(entry, dict) or "issue_id" not in entry or "staging" not in entry:
                raise MunchkinError("Each update entry requires 'issue_id' and 'staging'.")
            iid = int(entry["issue_id"])
            rec = by_id.get(iid)
            if rec is None:
                raise MunchkinError(f"Issue #{iid} not found.")
            if rec.bucket != "staged":
                raise MunchkinError(f"Issue #{iid} is in '{rec.bucket}/'; only staged issues can update staging.")
            targets.append((rec, str(entry["staging"]), entry.get("files_touched")))
        return [_apply_staging_update(repo_root, st, rec, staging, ft) for rec, staging, ft in targets]


def sync_comments(repo_root: Path, issue_id: int, staging_comments: str) -> IssueRecord:
    """Update `staging_comments` from terminal feedback and sync processed hash."""
    with _locked_state(repo_root) as st:
        rec = get_issue(repo_root, issue_id)
        if rec.bucket != "staged":
            raise MunchkinError(f"Issue #{issue_id} is in '{rec.bucket}/'; only staged issues have staging_comments.")
        data = dict(rec.data)
        data["staging_comments"] = staging_comments
        atomic_write_text(rec.path, dumps_issue_yaml(data))
        st.setdefault("last_processed_comments_hash", {})[str(issue_id)] = hash_text(staging_comments)
        if staging_comments.strip():
            append_history(repo_root, issue_id, "user", staging_comments.strip(), role="user")
        return IssueRecord(
            id=rec.id,
            bucket=rec.bucket,
            agent=rec.agent,
            convo_id=rec.convo_id,
            path=rec.path,
            data=data,
        )


def mark_fixed(repo_root: Path, issue_id: int) -> IssueRecord:
    """Move a staged issue to fixed/ after explicit user approval (MCP force_ask)."""
    with _locked_state(repo_root) as st:
        rec = get_issue(repo_root, issue_id)
        if rec.bucket != "staged":
            raise MunchkinError(f"Issue #{issue_id} is in '{rec.bucket}/'; only staged issues can be marked fixed.")
        data = dict(rec.data)
        data["fixed"] = True
        dest_dir = munchkin_dir(repo_root) / rec.agent / rec.convo_id / "fixed"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / rec.path.name
        atomic_write_text(dest_path, dumps_issue_yaml(data))
        if rec.path != dest_path and rec.path.exists():
            rec.path.unlink()
        st.get("pending_updates", {}).pop(str(issue_id), None)
        return IssueRecord(
            id=rec.id,
            bucket="fixed",
            agent=rec.agent,
            convo_id=rec.convo_id,
            path=dest_path,
            data=data,
        )


def find_file_collisions(
    repo_root: Path,
    agent: str,
    convo_id: str,
    rel_path: str,
) -> list[dict[str, Any]]:
    """Return other conversations' staged issues that already touched `rel_path`."""
    if not is_initialized(repo_root) or not rel_path:
        return []
    target_norm = os.path.normpath(rel_path)
    collisions: list[dict[str, Any]] = []
    for rec in scan_issues(repo_root, bucket="staged"):
        if rec.agent == agent and rec.convo_id == convo_id:
            continue
        touched = {os.path.normpath(str(p)) for p in (rec.data.get("files_touched") or []) if p}
        if target_norm in touched:
            collisions.append(
                {
                    "id": rec.id,
                    "agent": rec.agent,
                    "convo_id": rec.convo_id,
                    "title": rec.data.get("title", ""),
                }
            )
    return collisions


def record_touched_file(repo_root: Path, agent: str, convo_id: str, rel_path: str) -> None:
    """Append a repo-relative touched file path to staged issues for (agent, convo_id)."""
    if not is_initialized(repo_root) or not rel_path:
        return
    with _locked_state(repo_root):
        staged_recs = scan_issues(repo_root, agent=agent, convo_id=convo_id, bucket="staged")
        for rec in staged_recs:
            data = dict(rec.data)
            files = list(data.get("files_touched") or [])
            if rel_path not in files:
                files.append(rel_path)
                files.sort()
                data["files_touched"] = files
                atomic_write_text(rec.path, dumps_issue_yaml(data))


_HISTORY_HDR_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] (.+?):\s*$")
_LEGACY_CONSULT_RE = re.compile(r"^([A-Za-z0-9_-]+ \([^)]+\)): (.*)$")


def append_history(
    repo_root: Path,
    issue_id: int,
    speaker: str,
    text: str,
    *,
    role: str = "agent",
) -> Path:
    """Append a structured timestamped message block to `.munchkin/consults/<id>.convo.txt`."""
    clean = str(text or "").strip()
    cpath = consult_path(repo_root, issue_id)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    if not clean:
        return cpath
    ts = time.strftime("%Y-%m-%d %H:%M")
    body_lines = ["  " + ln for ln in clean.splitlines()]
    block = f"[{ts}] {speaker}:\n" + "\n".join(body_lines) + "\n\n"
    existing = cpath.read_text(encoding="utf-8") if cpath.exists() else ""
    if existing and not existing.endswith("\n"):
        existing += "\n"
    atomic_write_text(cpath, existing + block)
    return cpath


def read_history(repo_root: Path, issue_id: int) -> list[dict[str, str]]:
    """Parse `.munchkin/consults/<id>.convo.txt` into ordered message records."""
    cpath = consult_path(repo_root, issue_id)
    if not cpath.is_file():
        return []
    entries: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    cur_lines: list[str] = []

    def _flush() -> None:
        nonlocal cur, cur_lines
        if cur is not None:
            body = "\n".join(cur_lines).strip()
            if body:
                entries.append({**cur, "body": body})
        cur = None
        cur_lines = []

    for ln in cpath.read_text(encoding="utf-8").splitlines():
        m_hdr = _HISTORY_HDR_RE.match(ln)
        if m_hdr:
            _flush()
            ts, spk = m_hdr.group(1), m_hdr.group(2)
            cur = {"timestamp": ts, "speaker": spk, "role": "user" if spk == "user" else "agent"}
            cur_lines = []
            continue
        m_leg = _LEGACY_CONSULT_RE.match(ln)
        if m_leg and not ln.startswith(" "):
            _flush()
            spk, rest = m_leg.group(1), m_leg.group(2)
            cur = {"timestamp": "", "speaker": spk, "role": "user" if spk == "user" else "agent"}
            cur_lines = [rest]
            continue
        if cur is not None:
            cur_lines.append(ln[2:] if ln.startswith("  ") else ln)

    _flush()
    return entries


def _append_consult_line(repo_root: Path, issue_id: int, speaker_agent: str, speaker_convo: str, text: str) -> Path:
    return append_history(repo_root, issue_id, f"{speaker_agent} ({speaker_convo})", text, role="agent")


def ask_agent(
    repo_root: Path,
    issue_id: int,
    caller_agent: str,
    caller_convo_id: str,
    target_agent: str,
    target_convo_id: str,
    question: str,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Record an async question in consults/<id>.convo.txt and dispatch to target."""
    rec = get_issue(repo_root, issue_id)
    with _locked_state(repo_root) as st:
        consults = st.setdefault("consults", {"open_awaits": {}, "inbox": {}, "rounds": {}})
        rounds = consults.setdefault("rounds", {})
        cur_round = int(rounds.get(str(issue_id), 0)) + 1
        if cur_round > MAX_CONSULT_ROUNDS:
            raise MunchkinError(
                f"Consult round cap ({MAX_CONSULT_ROUNDS}) reached for issue #{issue_id}."
            )
        pf = preflight_fn(repo_root, target_agent, target_convo_id, st)
        if not pf.get("ok"):
            raise MunchkinError(pf.get("error", "Target agent unreachable for consultation."))

        rounds[str(issue_id)] = cur_round
        cpath = _append_consult_line(repo_root, issue_id, caller_agent, caller_convo_id, question)
        awaits = consults.setdefault("open_awaits", {}).setdefault(session_key(caller_agent, caller_convo_id), [])
        if str(issue_id) not in awaits:
            awaits.append(str(issue_id))

    prompt = (
        f"Munchkin consult for Issue #{issue_id} ({rec.data.get('title', '')}) "
        f"from {caller_agent}/{caller_convo_id}:\n\n"
        f"{question.strip()}\n\n"
        f"Transcript: {cpath}\n"
        f"When ready, call munchkin_reply_consult(issue_id={issue_id}, "
        f"reply_to_agent='{caller_agent}', reply_to_convo_id='{caller_convo_id}', answer=...)."
    )
    res = dispatch_fn(repo_root, target_agent, target_convo_id, prompt, pf, [rec])
    return {
        "ok": bool(res.get("ok")),
        "issue_id": issue_id,
        "round": cur_round,
        "consult_file": str(cpath),
        "dispatch": res,
    }


def reply_consult(
    repo_root: Path,
    issue_id: int,
    responder_agent: str,
    responder_convo_id: str,
    reply_to_agent: str,
    reply_to_convo_id: str,
    answer: str,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Append consult reply and kick caller (or queue into inbox if caller is busy)."""
    rec = get_issue(repo_root, issue_id)

    caller_sk = session_key(reply_to_agent, reply_to_convo_id)
    should_queue = False
    pf: dict[str, Any] = {}

    with _locked_state(repo_root) as st:
        cpath = _append_consult_line(repo_root, issue_id, responder_agent, responder_convo_id, answer)
        consults = st.setdefault("consults", {"open_awaits": {}, "inbox": {}, "rounds": {}})
        open_awaits = consults.setdefault("open_awaits", {})
        if caller_sk in open_awaits:
            open_awaits[caller_sk] = [i for i in open_awaits[caller_sk] if i != str(issue_id)]
            if not open_awaits[caller_sk]:
                del open_awaits[caller_sk]

        sess = st.get("sessions", {}).get(caller_sk, {})
        run_state = sess.get("run_state", "idle")
        if run_state == "running":
            should_queue = True
        else:
            pf = preflight_fn(repo_root, reply_to_agent, reply_to_convo_id, st)
            if not pf.get("ok"):
                should_queue = True

        if should_queue:
            inbox = consults.setdefault("inbox", {}).setdefault(caller_sk, [])
            inbox.append(
                {
                    "issue_id": issue_id,
                    "from_agent": responder_agent,
                    "from_convo_id": responder_convo_id,
                    "answer": answer,
                    "consult_file": str(cpath),
                }
            )
            return {
                "ok": True,
                "queued": True,
                "issue_id": issue_id,
                "consult_file": str(cpath),
            }

    prompt = (
        f"Munchkin consult reply for Issue #{issue_id} ({rec.data.get('title', '')}) "
        f"from {responder_agent}/{responder_convo_id}:\n\n{answer.strip()}"
    )
    res = dispatch_fn(repo_root, reply_to_agent, reply_to_convo_id, prompt, pf, [rec])
    return {
        "ok": bool(res.get("ok")),
        "queued": False,
        "issue_id": issue_id,
        "consult_file": str(cpath),
        "dispatch": res,
    }


def drain_inbox(repo_root: Path, agent: str, convo_id: str) -> list[dict[str, Any]]:
    """Pop all queued consult replies for (agent, convo_id)."""
    if not is_initialized(repo_root):
        return []
    sk = session_key(agent, convo_id)
    with _locked_state(repo_root) as st:
        inbox = st.get("consults", {}).get("inbox", {})
        items = list(inbox.pop(sk, []))
    return items


def status_summary(repo_root: Path, *, full: bool = False) -> dict[str, Any]:
    if not is_initialized(repo_root):
        return {"ok": True, "initialized": False}
    reconcile_state(repo_root)
    st = read_state(repo_root)
    records = scan_issues(repo_root)
    counts = {b: 0 for b in BUCKETS}
    for rec in records:
        counts[rec.bucket] = counts.get(rec.bucket, 0) + 1
    issues_out: list[dict[str, Any]] = []
    for r in records:
        if full:
            d = r.detail_dict()
            d["history"] = read_history(repo_root, r.id)
            issues_out.append(d)
        else:
            issues_out.append(r.summary_dict())
    sessions = sorted(
        st.get("sessions", {}).values(),
        key=lambda s: (
            -float(s.get("updated_at", 0.0) or 0.0),
            str(s.get("agent", "")),
            str(s.get("convo_id", "")),
        ),
    )
    return {
        "ok": True,
        "initialized": True,
        "paused": bool(st.get("paused", False)),
        "paused_sessions": list(st.get("paused_sessions", [])),
        "next_issue_id": int(st.get("next_issue_id", 0)),
        "counts": counts,
        "sessions": sessions,
        "pending_updates": st.get("pending_updates", {}),
        "pending_replies": st.get("pending_replies", {}),
        "issues": issues_out,
    }


def chat_issue(
    repo_root: Path,
    issue_id: int,
    message: str,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Append a user message to an issue's convo history, set pending_replies, and kick the owning agent."""
    if not is_initialized(repo_root):
        raise MunchkinError("Munchkin is not initialized in this repository.")
    clean_msg = str(message or "").strip()
    if not clean_msg:
        raise MunchkinError("Message must not be empty.")

    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        rec = get_issue(repo_root, issue_id)
        pf = preflight_fn(repo_root, rec.agent, rec.convo_id, st)
        if not pf.get("ok"):
            return {
                "ok": False,
                "rolled_back": True,
                "issue_id": issue_id,
                "agent": rec.agent,
                "convo_id": rec.convo_id,
                "error": pf.get("error", "Preflight failed"),
            }
        cpath = consult_path(repo_root, issue_id)
        cpath_existed = cpath.is_file()
        prev_size = cpath.stat().st_size if cpath_existed else 0
        had_pending = str(rec.id) in (st.get("pending_replies") or {})
        append_history(repo_root, issue_id, "user", clean_msg, role="user")
        expected_size = cpath.stat().st_size if cpath.is_file() else 0
        st.setdefault("pending_replies", {})[str(rec.id)] = True
        st.setdefault("stop_retries", {}).pop(session_key(rec.agent, rec.convo_id), None)

    title = str(rec.data.get("title") or "")
    prompt = (
        f"Munchkin message regarding Issue #{rec.id} ({title}, bucket: {rec.bucket}):\n\n"
        f"{clean_msg}\n\n"
        f"Reply to the user and log your concise reply to this issue's history via "
        f"munchkin_log_reply(issue_id={rec.id}, message=...)."
    )
    res = dispatch_fn(repo_root, rec.agent, rec.convo_id, prompt, pf, [rec])
    rolled_back = False
    if not res.get("ok"):
        with _locked_state(repo_root) as st:
            if cpath.is_file() and cpath.stat().st_size == expected_size:
                if cpath_existed:
                    with cpath.open("rb+") as fh:
                        fh.truncate(prev_size)
                else:
                    cpath.unlink(missing_ok=True)
                if not had_pending:
                    st.get("pending_replies", {}).pop(str(rec.id), None)
                rolled_back = True
    return {
        "ok": bool(res.get("ok")),
        "rolled_back": rolled_back,
        "issue_id": issue_id,
        "agent": rec.agent,
        "convo_id": rec.convo_id,
        "history": read_history(repo_root, issue_id),
        **res,
    }


def log_reply(
    repo_root: Path,
    issue_id: int,
    agent: str,
    convo_id: str,
    message: str,
    user_message: str | None = None,
) -> dict[str, Any]:
    """Append an agent reply (and optional terminal user_message) to `.munchkin/consults/<id>.convo.txt`."""
    clean_msg = str(message or "").strip()
    if not clean_msg:
        raise MunchkinError("Reply message must not be empty.")
    with _locked_state(repo_root) as st:
        get_issue(repo_root, issue_id)
        if user_message and str(user_message).strip():
            append_history(repo_root, issue_id, "user", str(user_message).strip(), role="user")
        append_history(repo_root, issue_id, f"{agent} ({convo_id[:8]})", clean_msg, role="agent")
        st.get("pending_replies", {}).pop(str(issue_id), None)
        st.get("stop_retries", {}).pop(session_key(agent, convo_id), None)
    return {
        "ok": True,
        "issue_id": issue_id,
        "history_file": str(consult_path(repo_root, issue_id)),
        "history": read_history(repo_root, issue_id),
    }


def kick_message(
    repo_root: Path,
    agent: str,
    convo_id: str,
    message: str,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Send an ad-hoc user issue request to an agent conversation so it can spec out an issue."""
    if not is_initialized(repo_root):
        raise MunchkinError("Munchkin is not initialized in this repository.")
    clean_msg = str(message or "").strip()
    if not clean_msg:
        raise MunchkinError("Issue description must not be empty.")

    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        resolved_convo = resolve_convo_id(repo_root, agent, convo_id, allow_new=False, state=st)
        pf = preflight_fn(repo_root, agent, resolved_convo, st)
        if not pf.get("ok"):
            return {
                "ok": False,
                "agent": agent,
                "convo_id": resolved_convo,
                "error": pf.get("error", "Preflight failed"),
            }
        st.setdefault("pending_issue_prompts", {})[session_key(agent, resolved_convo)] = clean_msg

    prompt = (
        "Munchkin new issue request from user:\n\n"
        f"{clean_msg}\n\n"
        "Investigate this request and spec out the issue using munchkin_create_issue "
        "(with a clear title, issue_summary, proposed_fix, and user_message set to the user's request above). "
        "Do not edit project files until the user stages the issue."
    )
    res = dispatch_fn(repo_root, agent, resolved_convo, prompt, pf, [])
    return {
        "ok": bool(res.get("ok")),
        "agent": agent,
        "convo_id": resolved_convo,
        **res,
    }
