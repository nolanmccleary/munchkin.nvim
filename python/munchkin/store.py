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

_SKIP_ROOT_DIRS = frozenset({"consults", ".logs"})
_EMPTY_FILES_TOUCHED_RE = re.compile(r"^files_touched:\s*\[\s*\]\s*$", re.M)
_MCP_CMD_RE = re.compile(r"\bmunchkin\.cli\b.*\bmcp\b")
_MCP_REPO_RE = re.compile(r"--repo(?:\s+|=)(.+)$")
_HISTORY_HDR_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] (.+?):\s*$")
_LEGACY_CONSULT_RE = re.compile(r"^([A-Za-z0-9_-]+ \([^)]+\)): (.*)$")
_UPDATE_STAGING_HINT = (
    'After implementing changes, call munchkin_update_staging '
    '(in agy: call_mcp_tool with ServerName="munchkin_munchkin", ToolName="munchkin_update_staging") '
    'for each issue with your staging summary and files_touched.'
)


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
        for k in ("issue_summary", "proposed_fix", "staging", "staging_comments"):
            out[k] = str(self.data.get(k) or "")
        return out


# ── Paths, locking & state serialization ─────────────────────────────────────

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
        "consults": {"open_awaits": {}, "inbox": {}, "rounds": {}},
    }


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
            before_raw = json.dumps(st, indent=2, sort_keys=True) + "\n"
            yield st
            after_raw = json.dumps(st, indent=2, sort_keys=True) + "\n"
            if after_raw != before_raw:
                atomic_write_text(state_path(repo_root), after_raw)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def read_state(repo_root: Path) -> dict[str, Any]:
    """Read `.state.json` safely under shared lock."""
    if not is_initialized(repo_root):
        raise MunchkinError("Munchkin is not initialized in this repo. Run :MunchkinInit first.")
    with open(lock_path(repo_root), "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_SH)
        try:
            return _read_state_unlocked(repo_root)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


# ── Issue scanning, O(1)-parse index & reconciliation ────────────────────────

def _iter_convo_dirs(
    root: Path,
    agent: str | None = None,
    convo_id: str | None = None,
) -> Iterator[tuple[str, str, Path]]:
    """Yield `(agent, convo_id, convo_path)` using direct jumps and `os.scandir`."""
    if not root.is_dir():
        return
    if agent is not None:
        a_dir = root / agent
        if not a_dir.is_dir():
            return
        agent_pairs = [(agent, a_dir)]
    else:
        try:
            with os.scandir(root) as it:
                agent_pairs = [
                    (e.name, Path(e.path))
                    for e in it
                    if e.is_dir() and e.name not in _SKIP_ROOT_DIRS and not e.name.startswith(".")
                ]
        except OSError:
            return

    for a_name, a_path in agent_pairs:
        if convo_id is not None:
            c_dir = a_path / convo_id
            if c_dir.is_dir():
                yield a_name, convo_id, c_dir
            continue
        try:
            with os.scandir(a_path) as it:
                for e in it:
                    if e.is_dir() and not e.name.startswith("."):
                        yield a_name, e.name, Path(e.path)
        except OSError:
            continue


def _parse_yaml_record(ypath: Path, bucket: str, agent: str, convo_id: str) -> IssueRecord | None:
    try:
        data = loads_issue_yaml(ypath.read_text(encoding="utf-8"))
    except OSError:
        return None
    raw_id = data.get("id")
    if not isinstance(raw_id, int):
        prefix = ypath.stem.split("-", 1)[0]
        if not prefix.isdigit():
            return None
        raw_id = int(prefix)
        data["id"] = raw_id
    return IssueRecord(id=raw_id, bucket=bucket, agent=agent, convo_id=convo_id, path=ypath, data=data)


def _scan_issue_index(
    repo_root: Path,
    *,
    agent: str | None = None,
    convo_id: str | None = None,
    bucket: str | None = None,
) -> list[tuple[int, str, str, str, Path]]:
    """Scan issue paths without parsing YAML unless filename lacks `<id>-` prefix."""
    root = munchkin_dir(repo_root)
    buckets = (bucket,) if bucket is not None else BUCKETS
    out: list[tuple[int, str, str, str, Path]] = []
    for a_name, c_name, c_path in _iter_convo_dirs(root, agent=agent, convo_id=convo_id):
        for b_name in buckets:
            b_dir = c_path / b_name
            try:
                with os.scandir(b_dir) as it:
                    for e in it:
                        if not e.name.endswith(".yaml") or not e.is_file():
                            continue
                        ypath = Path(e.path)
                        prefix = e.name[:-5].split("-", 1)[0]
                        if prefix.isdigit():
                            out.append((int(prefix), b_name, a_name, c_name, ypath))
                        else:
                            rec = _parse_yaml_record(ypath, b_name, a_name, c_name)
                            if rec is not None:
                                out.append((rec.id, b_name, a_name, c_name, ypath))
            except OSError:
                continue
    return out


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
    buckets = (bucket,) if bucket is not None else BUCKETS
    records: list[IssueRecord] = []
    for a_name, c_name, c_path in _iter_convo_dirs(root, agent=agent, convo_id=convo_id):
        for b_name in buckets:
            b_dir = c_path / b_name
            try:
                with os.scandir(b_dir) as it:
                    for e in it:
                        if e.name.endswith(".yaml") and e.is_file():
                            rec = _parse_yaml_record(Path(e.path), b_name, a_name, c_name)
                            if rec is not None:
                                records.append(rec)
            except OSError:
                continue
    records.sort(key=lambda r: r.id)
    return records


def _reconcile_state_dict(
    repo_root: Path,
    st: dict[str, Any],
    *,
    records: list[IssueRecord] | None = None,
) -> bool:
    """Drop stale bookkeeping for YAMLs deleted directly on disk; return whether `st` changed."""
    if records is not None:
        items = [(r.id, r.bucket) for r in records]
    else:
        items = [(iid, bkt) for iid, bkt, _, _, _ in _scan_issue_index(repo_root)]
    live_ids = {str(iid) for iid, _ in items}
    staged_ids = {str(iid) for iid, bkt in items if bkt == "staged"}
    changed = False

    for mapping_key in ("last_processed_comments_hash", "pending_updates", "pending_replies"):
        mapping = st.get(mapping_key, {})
        for k in list(mapping.keys()):
            if k not in live_ids or (mapping_key == "pending_updates" and k not in staged_ids):
                del mapping[k]
                changed = True

    consults = st.setdefault("consults", {"open_awaits": {}, "inbox": {}, "rounds": {}})
    rounds = consults.setdefault("rounds", {})
    for k in list(rounds.keys()):
        if k not in live_ids:
            del rounds[k]
            changed = True

    open_awaits = consults.setdefault("open_awaits", {})
    for sk, awaited_ids in list(open_awaits.items()):
        if isinstance(awaited_ids, list):
            kept = [str(i) for i in awaited_ids if str(i) in live_ids]
            if kept != awaited_ids:
                changed = True
                if kept:
                    open_awaits[sk] = kept
                else:
                    del open_awaits[sk]
    return changed


def reconcile_state(repo_root: Path) -> None:
    """Reconcile `.state.json` against the living `.munchkin/` directory."""
    if not is_initialized(repo_root):
        return
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)


# ── Environment, sessions, pause & MCP PID lifecycle ─────────────────────────

def init_env(repo_root: Path, munchkin_root: Path, python_exe: str | None = None) -> dict[str, Any]:
    """Initialize `.munchkin/`, `.agents/plugins/munchkin/`, and `.git/info/exclude`."""
    m_dir = munchkin_dir(repo_root)
    (m_dir / "consults").mkdir(parents=True, exist_ok=True)
    sp = state_path(repo_root)
    if not sp.exists():
        atomic_write_text(sp, json.dumps(_default_state(), indent=2, sort_keys=True) + "\n")
    plugin_dir = plugin_gen.install_agy_plugin(repo_root, munchkin_root, python_exe=python_exe)
    plugin_gen.add_git_excludes(repo_root)
    return {"ok": True, "initialized": True, "munchkin_dir": str(m_dir), "plugin_dir": str(plugin_dir)}


def is_paused(st: dict[str, Any], agent: str | None = None, convo_id: str | None = None) -> bool:
    """Return True if repo-wide pause is active or `(agent, convo_id)` is individually paused."""
    if bool(st.get("paused", False)):
        return True
    return bool(agent and convo_id and session_key(agent, convo_id) in (st.get("paused_sessions") or []))


def _known_convos(repo_root: Path, st: dict[str, Any], agent: str | None = None) -> list[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for sess in st.get("sessions", {}).values():
        a = str(sess.get("agent", "") or "")
        c = str(sess.get("convo_id", "") or "")
        if a and c and (agent is None or a == agent):
            found.add((a, c))
    for a_name, c_name, _ in _iter_convo_dirs(munchkin_dir(repo_root), agent=agent):
        found.add((a_name, c_name))
    return sorted(found)


def _match_prefix(
    candidates: list[tuple[str, str]],
    prefix: str,
    label: str,
) -> tuple[str, str] | None:
    exact = [c for c in candidates if c[1] == prefix]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise MunchkinError(f"Ambiguous conversation '{label}': matches {', '.join(f'{a}/{c}' for a, c in exact[:5])}")
    matches = [c for c in candidates if c[1].startswith(prefix)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise MunchkinError(f"Ambiguous conversation prefix '{label}': matches {', '.join(f'{a}/{c}' for a, c in matches[:5])}")
    return None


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
    matched = _match_prefix(_known_convos(repo_root, st, agent=agent), prefix, prefix)
    if matched is not None:
        return matched[1]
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
    matched = _match_prefix(_known_convos(repo_root, st, agent=spec_agent), prefix, target)
    if matched is None:
        raise MunchkinError(f"No conversation matching '{target}' found.")
    return matched


def _toggle_pause(repo_root: Path, target: str | None, *, pausing: bool) -> dict[str, Any]:
    with _locked_state(repo_root) as st:
        if target is None:
            st["paused"] = pausing
            if not pausing:
                st["paused_sessions"] = []
            return {"ok": True, "paused": pausing, "paused_sessions": list(st.get("paused_sessions", []))}
        agent, cid = resolve_session_target(repo_root, target, state=st)
        sk = session_key(agent, cid)
        cur = set(st.get("paused_sessions") or [])
        cur.add(sk) if pausing else cur.discard(sk)
        st["paused_sessions"] = sorted(cur)
        key_name = "paused_session" if pausing else "resumed_session"
        return {
            "ok": True,
            "paused": bool(st.get("paused", False)),
            key_name: sk,
            "paused_sessions": list(st["paused_sessions"]),
        }


def pause_env(repo_root: Path, target: str | None = None) -> dict[str, Any]:
    """Pause Munchkin hook enforcement repo-wide or for one conversation."""
    return _toggle_pause(repo_root, target, pausing=True)


def resume_env(repo_root: Path, target: str | None = None) -> dict[str, Any]:
    """Resume Munchkin hook enforcement repo-wide or for one conversation."""
    return _toggle_pause(repo_root, target, pausing=False)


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


def _live_mcp_pids(st: dict[str, Any], *, exclude: int | None = None) -> set[int]:
    return {
        int(p)
        for p in (st.get("mcp_pids") or [])
        if int(p) > 0 and int(p) != exclude and _pid_alive(int(p))
    }


def register_mcp_pid(repo_root: Path, pid: int) -> None:
    """Record a running MCP server PID in `.state.json` (pruning dead PIDs)."""
    if not is_initialized(repo_root) or pid <= 0:
        return
    with _locked_state(repo_root) as st:
        st["mcp_pids"] = sorted(_live_mcp_pids(st) | {int(pid)})


def unregister_mcp_pid(repo_root: Path, pid: int) -> None:
    """Remove an exiting MCP server PID from `.state.json`."""
    if not is_initialized(repo_root) or pid <= 0:
        return
    with _locked_state(repo_root) as st:
        st["mcp_pids"] = sorted(_live_mcp_pids(st, exclude=int(pid)))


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
        if "munchkin.cli" not in line:
            continue
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid <= 0 or pid == self_pid or not _MCP_CMD_RE.search(parts[1]):
            continue
        m_repo = _MCP_REPO_RE.search(parts[1])
        if not m_repo:
            continue
        raw_repo = m_repo.group(1).split(" --", 1)[0].strip().strip("'\"")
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
    discovered = _discover_mcp_pids(repo_root)

    signaled: list[int] = []
    untracked: list[int] = []
    with _locked_state(repo_root) as st:
        seq = int(st.get("mcp_reload_seq", 0)) + 1
        st["mcp_reload_seq"] = seq
        live_pids = sorted(_live_mcp_pids(st))
        live_set = set(live_pids)
        untracked = sorted(p for p in discovered if p not in live_set)
        targets = sorted(live_set | set(untracked)) if hard else live_pids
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
    updates = {
        k: v
        for k, v in (
            ("pid", pid),
            ("terminal", terminal),
            ("window_id", window_id),
            ("listen_on", listen_on),
            ("tmux_socket", tmux_socket),
            ("cwd", cwd),
            ("run_state", run_state),
        )
        if v is not None
    }
    with _locked_state(repo_root) as st:
        sessions = st.setdefault("sessions", {})
        key = session_key(agent, convo_id)
        entry = dict(sessions.get(key, {}))
        entry["agent"] = agent
        entry["convo_id"] = convo_id
        entry.update(updates)
        entry["updated_at"] = time.time()
        sessions[key] = entry


# ── Issue helpers, transitions & dispatch ────────────────────────────────────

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

        target_dir = munchkin_dir(repo_root) / agent / convo_id / "issues"
        target_dir.mkdir(parents=True, exist_ok=True)
        ypath = target_dir / f"{issue_id}-{slugify(title)}.yaml"

        data: dict[str, Any] = {
            "id": issue_id,
            "title": title,
            "fixed": False,
            "ownership_history": [],
            "issue_summary": issue_summary,
            "proposed_fix": proposed_fix,
        }
        if assignee:
            data["assignee"] = {"agent": assignee["agent"], "convo_id": assignee["convo_id"]}
        atomic_write_text(ypath, dumps_issue_yaml(data))
        stashed = str(st.get("pending_issue_prompts", {}).pop(session_key(agent, convo_id), "") or "").strip()
        init_user = str(user_message or "").strip() or stashed
        if init_user:
            append_history(repo_root, issue_id, "user", init_user, role="user")
        init_body = f"Title: {title}\nSummary: {issue_summary.strip()}\nProposed Fix: {proposed_fix.strip()}"
        append_history(repo_root, issue_id, f"{agent} ({convo_id[:8]})", init_body, role="agent")
        return IssueRecord(id=issue_id, bucket="issues", agent=agent, convo_id=convo_id, path=ypath, data=data)


def get_issue(repo_root: Path, issue_id: int) -> IssueRecord:
    """Return a single `IssueRecord` by ID with O(1) YAML parsing."""
    for iid, bucket, agent, convo_id, ypath in _scan_issue_index(repo_root):
        if iid == issue_id:
            rec = _parse_yaml_record(ypath, bucket, agent, convo_id)
            if rec is not None:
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
    return [
        rec
        for rec in records
        if any(
            q in str(v).lower()
            for v in (
                rec.id,
                rec.data.get("title", ""),
                rec.data.get("issue_summary", ""),
                rec.data.get("proposed_fix", ""),
                rec.data.get("staging", ""),
                rec.data.get("staging_comments", ""),
                rec.agent,
                rec.convo_id,
            )
        )
    ]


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
    for iid in dict.fromkeys(issue_ids):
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
        return t_agent, t_convo, (t_agent != rec.agent) or (t_convo != rec.convo_id)
    return rec.agent, rec.convo_id, False


def _prev_owner(rec: IssueRecord) -> str:
    history = rec.data.get("ownership_history") or []
    if history and isinstance(history[-1], dict):
        return f"{history[-1].get('agent', '')}/{history[-1].get('convo_id', '')}"
    return f"{rec.agent}/{rec.convo_id}"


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
            lines.append(
                f"\n- Issue #{rec.id} ({title}) [reassigned from {_prev_owner(rec)}]:\n"
                f"  issue_summary: {str(rec.data.get('issue_summary', '')).strip()}\n"
                f"  proposed_fix: {str(rec.data.get('proposed_fix', '')).strip()}"
            )
        else:
            lines.append(f"- Issue #{rec.id}: {title}")
        if comment:
            lines.append(f"  user_comment:\n  {comment}")
    lines.append(f"\n{_UPDATE_STAGING_HINT}")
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
                lines.append(
                    f"\n- Issue #{rec.id} ({title}) [stage, reassigned from {_prev_owner(rec)}]:\n"
                    f"  issue_summary: {str(rec.data.get('issue_summary', '')).strip()}\n"
                    f"  proposed_fix: {str(rec.data.get('proposed_fix', '')).strip()}"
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
            lines.append(f"\n- Issue #{rec.id} ({title}) [review comment]:\n  staging_comments:\n  {comment}")
    lines.append(f"\n{_UPDATE_STAGING_HINT}")
    return "\n".join(lines)


def _build_process_prompt(records: list[IssueRecord]) -> str:
    lines = ["Munchkin :MunchkinProcess — address updated staging_comments on:"]
    for rec in records:
        comments = str(rec.data.get("staging_comments", "")).strip()
        lines.append(f"\n- Issue #{rec.id} ({rec.data.get('title', '')}):\n  staging_comments:\n  {comments}")
    lines.append(
        '\nAfter updating the implementation, call munchkin_update_staging '
        '(in agy: call_mcp_tool with ServerName="munchkin_munchkin", ToolName="munchkin_update_staging") for each issue.'
    )
    return "\n".join(lines)


def _write_record(
    repo_root: Path,
    rec: IssueRecord,
    data: dict[str, Any],
    *,
    bucket: str | None = None,
    agent: str | None = None,
    convo_id: str | None = None,
) -> IssueRecord:
    t_bucket = bucket or rec.bucket
    t_agent = agent or rec.agent
    t_convo = convo_id or rec.convo_id
    dest_dir = munchkin_dir(repo_root) / t_agent / t_convo / t_bucket
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / rec.path.name
    atomic_write_text(dest_path, dumps_issue_yaml(data))
    if rec.path != dest_path and rec.path.exists():
        rec.path.unlink()
    return IssueRecord(id=rec.id, bucket=t_bucket, agent=t_agent, convo_id=t_convo, path=dest_path, data=data)


def _ensure_staged_fields(data: dict[str, Any], comment: str = "") -> None:
    data.setdefault("files_touched", [])
    data.setdefault("staging", "")
    if comment.strip():
        data["staging_comments"] = comment
    else:
        data.setdefault("staging_comments", "")


def _stage_record(
    repo_root: Path,
    rec: IssueRecord,
    t_agent: str,
    t_convo: str,
    reassigned: bool,
    comment: str = "",
) -> tuple[IssueRecord, bool]:
    data = dict(rec.data)
    if reassigned:
        history = list(data.get("ownership_history") or [])
        history.append({"agent": rec.agent, "convo_id": rec.convo_id})
        data["ownership_history"] = history
    data.pop("assignee", None)
    _ensure_staged_fields(data, comment)
    new_rec = _write_record(repo_root, rec, data, bucket="staged", agent=t_agent, convo_id=t_convo)
    return new_rec, bool(reassigned or data.get("ownership_history"))


def _approve_record(repo_root: Path, st: dict[str, Any], rec: IssueRecord) -> IssueRecord:
    data = dict(rec.data)
    data["fixed"] = True
    new_rec = _write_record(repo_root, rec, data, bucket="fixed")
    st.get("pending_updates", {}).pop(str(rec.id), None)
    return new_rec


def _restage_record(repo_root: Path, rec: IssueRecord, comment: str = "") -> IssueRecord:
    data = dict(rec.data)
    data["fixed"] = False
    _ensure_staged_fields(data, comment)
    return _write_record(repo_root, rec, data, bucket="staged")


def _unlink_issue(repo_root: Path, rec: IssueRecord) -> dict[str, Any]:
    if rec.path.exists():
        rec.path.unlink()
    cpath = consult_path(repo_root, rec.id)
    if cpath.exists():
        cpath.unlink()
    return {"id": rec.id, "bucket": rec.bucket, "path": str(rec.path)}


def _mark_kicked(
    st: dict[str, Any],
    issue_id: int,
    agent: str,
    convo_id: str,
    *,
    comments: str | None = None,
) -> None:
    st.setdefault("pending_updates", {})[str(issue_id)] = True
    st.setdefault("stop_retries", {}).pop(session_key(agent, convo_id), None)
    if comments is not None:
        st.setdefault("last_processed_comments_hash", {})[str(issue_id)] = hash_text(comments)


def _preflight_group(
    repo_root: Path,
    agent: str,
    convo_id: str,
    issue_ids: list[int],
    st: dict[str, Any],
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    aborted: list[dict[str, Any]],
) -> dict[str, Any] | None:
    pf = preflight_fn(repo_root, agent, convo_id, st)
    if pf.get("ok"):
        return pf
    aborted.append({
        "agent": agent,
        "convo_id": convo_id,
        "issue_ids": issue_ids,
        "error": pf.get("error", "Target unreachable"),
    })
    return None


def _run_kicks(
    repo_root: Path,
    kicks: list[tuple[tuple[str, str], str, dict[str, Any], list[IssueRecord]]],
    aborted: list[dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]]]:
    dispatched = [
        {
            "agent": t_agent,
            "convo_id": t_convo,
            "issue_ids": [r.id for r in recs],
            **dispatch_fn(repo_root, t_agent, t_convo, prompt, pf, recs),
        }
        for (t_agent, t_convo), prompt, pf, recs in kicks
    ]
    return len(aborted) == 0 and all(d.get("ok", False) for d in dispatched), dispatched


# ── Public issue lifecycle APIs ──────────────────────────────────────────────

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
        all_records = scan_issues(repo_root)
        _reconcile_state_dict(repo_root, st, records=all_records)
        selected = _select_by_ids_or_all(all_records, issue_ids, all_flag, "issues")
        if not selected:
            return {"ok": True, "staged": [], "dispatched": [], "aborted": [], "message": "No issues in issues/ to stage."}

        grouped: dict[tuple[str, str], list[tuple[IssueRecord, bool]]] = {}
        for rec in selected:
            t_agent, t_convo, reassigned = _resolve_target_owner(rec)
            grouped.setdefault((t_agent, t_convo), []).append((rec, reassigned))

        for (t_agent, t_convo), group_items in grouped.items():
            pf = _preflight_group(repo_root, t_agent, t_convo, [r.id for r, _ in group_items], st, preflight_fn, aborted)
            if pf is None:
                continue
            moved_for_group: list[tuple[IssueRecord, bool]] = []
            for rec, reassigned in group_items:
                new_rec, needs_ctx = _stage_record(repo_root, rec, t_agent, t_convo, reassigned)
                _mark_kicked(st, rec.id, t_agent, t_convo, comments=str(new_rec.data.get("staging_comments", "")))
                staged_records.append(new_rec)
                moved_for_group.append((new_rec, needs_ctx))
            kicks.append(((t_agent, t_convo), _build_stage_prompt(moved_for_group), pf, [r for r, _ in moved_for_group]))

    ok, dispatched = _run_kicks(repo_root, kicks, aborted, dispatch_fn)
    return {"ok": ok, "staged": [r.summary_dict() for r in staged_records], "dispatched": dispatched, "aborted": aborted}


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
        all_records = scan_issues(repo_root)
        _reconcile_state_dict(repo_root, st, records=all_records)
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
        empty_hash = hash_text("")
        grouped: dict[tuple[str, str], list[IssueRecord]] = {}
        for rec in selected:
            if bool(rec.data.get("fixed", False)):
                flagged_fixed.append(rec.id)
            elif hash_text(str(rec.data.get("staging_comments", ""))) == hashes.get(str(rec.id), empty_hash):
                skipped_unchanged.append(rec.id)
            else:
                grouped.setdefault((rec.agent, rec.convo_id), []).append(rec)

        for (t_agent, t_convo), group_recs in grouped.items():
            pf = _preflight_group(repo_root, t_agent, t_convo, [r.id for r in group_recs], st, preflight_fn, aborted)
            if pf is None:
                continue
            for rec in group_recs:
                cmt = str(rec.data.get("staging_comments", ""))
                _mark_kicked(st, rec.id, t_agent, t_convo, comments=cmt)
                if cmt.strip():
                    append_history(repo_root, rec.id, "user", cmt.strip(), role="user")
                processed_ids.append(rec.id)
            kicks.append(((t_agent, t_convo), _build_process_prompt(group_recs), pf, group_recs))

    ok, dispatched = _run_kicks(repo_root, kicks, aborted, dispatch_fn)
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
        all_records = scan_issues(repo_root)
        _reconcile_state_dict(repo_root, st, records=all_records)
        for rec in _select_by_ids_or_all(all_records, issue_ids, all_flag, "staged"):
            new_rec = _approve_record(repo_root, st, rec)
            approved.append({"id": new_rec.id, "path": str(new_rec.path)})
    return {"ok": True, "approved": approved}


def reopen_issues(repo_root: Path, issue_ids: list[int]) -> dict[str, Any]:
    """Set fixed: false and move fixed/ -> staged/."""
    if not issue_ids:
        raise MunchkinError("Specify one or more issue IDs to reopen.")
    reopened: list[dict[str, Any]] = []
    with _locked_state(repo_root) as st:
        all_records = scan_issues(repo_root)
        _reconcile_state_dict(repo_root, st, records=all_records)
        for rec in _select_by_ids_or_all(all_records, issue_ids, False, "fixed"):
            new_rec = _restage_record(repo_root, rec)
            reopened.append({"id": new_rec.id, "path": str(new_rec.path)})
    return {"ok": True, "reopened": reopened}


def drop_issues(repo_root: Path, issue_ids: list[int]) -> dict[str, Any]:
    """Delete issue YAML(s) from disk and reconcile `.state.json`."""
    if not issue_ids:
        raise MunchkinError("Specify one or more issue IDs to drop.")
    dropped: list[dict[str, Any]] = []
    with _locked_state(repo_root) as st:
        by_id = {iid: (iid, bkt, ag, cid, yp) for iid, bkt, ag, cid, yp in _scan_issue_index(repo_root)}
        for iid in dict.fromkeys(int(x) for x in issue_ids):
            hit = by_id.pop(iid, None)
            if hit is None:
                raise MunchkinError(f"Issue #{iid} not found.")
            rec = IssueRecord(id=hit[0], bucket=hit[1], agent=hit[2], convo_id=hit[3], path=hit[4], data={})
            dropped.append(_unlink_issue(repo_root, rec))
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

    def _norm(key: str, excluded: set[int]) -> list[tuple[int, str]]:
        return [
            (int(e["id"]), str(e.get("comment") or ""))
            for e in (batch.get(key) or [])
            if isinstance(e, dict) and "id" in e and int(e["id"]) not in excluded
        ]

    stage_reqs = _norm("stage", drop_set)
    restage_reqs = _norm("restage", drop_set)
    comment_reqs = _norm("comment", drop_set | approve_set)

    dropped: list[dict[str, Any]] = []
    approved: list[dict[str, Any]] = []
    staged: list[dict[str, Any]] = []
    restaged: list[dict[str, Any]] = []
    commented: list[dict[str, Any]] = []
    aborted: list[dict[str, Any]] = []
    kicks: list[tuple[tuple[str, str], str, dict[str, Any], list[IssueRecord]]] = []

    with _locked_state(repo_root) as st:
        by_id = {r.id: r for r in scan_issues(repo_root)}
        _reconcile_state_dict(repo_root, st, records=list(by_id.values()))

        for iid in raw_drop:
            rec = by_id.pop(iid, None)
            if rec is not None:
                dropped.append(_unlink_issue(repo_root, rec))
        if dropped:
            _reconcile_state_dict(repo_root, st, records=list(by_id.values()))

        for iid in raw_approve:
            rec = by_id.get(iid)
            if rec is not None and rec.bucket == "staged":
                new_rec = _approve_record(repo_root, st, rec)
                approved.append({"id": new_rec.id, "path": str(new_rec.path)})
                by_id[iid] = new_rec

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for iid, cmt in stage_reqs:
            rec = by_id.get(iid)
            if rec is not None and rec.bucket == "issues":
                ta, tc, reassigned = _resolve_target_owner(rec)
                grouped.setdefault((ta, tc), []).append({"kind": "stage", "rec": rec, "reassigned": reassigned, "comment": cmt})
        for iid, cmt in restage_reqs:
            rec = by_id.get(iid)
            if rec is not None and rec.bucket == "fixed":
                grouped.setdefault((rec.agent, rec.convo_id), []).append({"kind": "restage", "rec": rec, "reassigned": False, "comment": cmt})
        for iid, cmt in comment_reqs:
            rec = by_id.get(iid)
            if rec is not None and rec.bucket == "staged" and cmt.strip():
                grouped.setdefault((rec.agent, rec.convo_id), []).append({"kind": "comment", "rec": rec, "reassigned": False, "comment": cmt})

        for (t_agent, t_convo), items in grouped.items():
            pf = _preflight_group(repo_root, t_agent, t_convo, [it["rec"].id for it in items], st, preflight_fn, aborted)
            if pf is None:
                continue
            prompt_actions: list[dict[str, Any]] = []
            recs_for_group: list[IssueRecord] = []
            for it in items:
                kind, rec, cmt = it["kind"], it["rec"], it["comment"]
                if kind == "stage":
                    new_rec, needs_ctx = _stage_record(repo_root, rec, t_agent, t_convo, it["reassigned"], cmt)
                    staged.append(new_rec.summary_dict())
                    prompt_actions.append({"kind": "stage", "rec": new_rec, "reassigned": needs_ctx, "comment": cmt})
                elif kind == "restage":
                    new_rec = _restage_record(repo_root, rec, cmt)
                    restaged.append(new_rec.summary_dict())
                    prompt_actions.append({"kind": "restage", "rec": new_rec, "reassigned": False, "comment": cmt})
                else:
                    data = dict(rec.data)
                    data["staging_comments"] = cmt
                    new_rec = _write_record(repo_root, rec, data)
                    commented.append(new_rec.summary_dict())
                    prompt_actions.append({"kind": "comment", "rec": new_rec, "reassigned": False, "comment": cmt})

                _mark_kicked(st, rec.id, t_agent, t_convo, comments=str(new_rec.data.get("staging_comments", "")))
                if cmt.strip():
                    append_history(repo_root, rec.id, "user", cmt.strip(), role="user")
                recs_for_group.append(new_rec)
            kicks.append(((t_agent, t_convo), _build_batch_prompt(prompt_actions), pf, recs_for_group))

    ok, dispatched = _run_kicks(repo_root, kicks, aborted, dispatch_fn)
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
        target_convo_id = resolve_convo_id(repo_root, target_agent, target_convo_id, allow_new=True, state=st)
        rec = get_issue(repo_root, issue_id)
        if rec.agent == target_agent and rec.convo_id == target_convo_id:
            return {"ok": True, "transferred": rec.summary_dict(), "unchanged": True}

        data = dict(rec.data)
        history = list(data.get("ownership_history") or [])
        history.append({"agent": rec.agent, "convo_id": rec.convo_id})
        data["ownership_history"] = history
        data.pop("assignee", None)
        updated = _write_record(repo_root, rec, data, agent=target_agent, convo_id=target_convo_id)
        st.get("pending_updates", {}).pop(str(rec.id), None)
        st.get("stop_retries", {}).pop(session_key(rec.agent, rec.convo_id), None)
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
    explicit_files = sorted({f for f in files_touched if f}) if files_touched else []
    if explicit_files:
        data["files_touched"] = explicit_files
    updated = _write_record(repo_root, rec, data)
    st.get("pending_updates", {}).pop(str(rec.id), None)
    st.get("pending_replies", {}).pop(str(rec.id), None)
    st.get("stop_retries", {}).pop(session_key(rec.agent, rec.convo_id), None)
    hist_body = staging.strip()
    if explicit_files:
        files_line = f"Files: {', '.join(explicit_files)}"
        hist_body = f"{hist_body}\n{files_line}" if hist_body else files_line
    if hist_body:
        append_history(repo_root, rec.id, f"{rec.agent} ({rec.convo_id[:8]})", hist_body, role="agent")
    return updated


def update_staging(
    repo_root: Path,
    issue_id: int,
    staging: str,
    files_touched: list[str] | None = None,
) -> IssueRecord:
    """Update `staging` (and replace `files_touched` when provided) on a staged issue, clearing pending update."""
    with _locked_state(repo_root) as st:
        return _apply_staging_update(repo_root, st, get_issue(repo_root, issue_id), staging, files_touched)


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
        updated = _write_record(repo_root, rec, data)
        st.setdefault("last_processed_comments_hash", {})[str(issue_id)] = hash_text(staging_comments)
        if staging_comments.strip():
            append_history(repo_root, issue_id, "user", staging_comments.strip(), role="user")
        return updated


def mark_fixed(repo_root: Path, issue_id: int) -> IssueRecord:
    """Move a staged issue to fixed/ after explicit user approval (MCP force_ask)."""
    with _locked_state(repo_root) as st:
        rec = get_issue(repo_root, issue_id)
        if rec.bucket != "staged":
            raise MunchkinError(f"Issue #{issue_id} is in '{rec.bucket}/'; only staged issues can be marked fixed.")
        return _approve_record(repo_root, st, rec)


# ── Collision & touched-file tracking ────────────────────────────────────────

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
    for a_name, c_name, c_path in _iter_convo_dirs(munchkin_dir(repo_root)):
        if a_name == agent and c_name == convo_id:
            continue
        b_dir = c_path / "staged"
        try:
            with os.scandir(b_dir) as it:
                entries = [Path(e.path) for e in it if e.name.endswith(".yaml") and e.is_file()]
        except OSError:
            continue
        for ypath in entries:
            try:
                raw = ypath.read_text(encoding="utf-8")
            except OSError:
                continue
            if "files_touched:" not in raw or _EMPTY_FILES_TOUCHED_RE.search(raw):
                continue
            rec = _parse_yaml_record(ypath, "staged", a_name, c_name)
            if rec is None:
                continue
            touched = {os.path.normpath(str(p)) for p in (rec.data.get("files_touched") or []) if p}
            if target_norm in touched:
                collisions.append({"id": rec.id, "agent": rec.agent, "convo_id": rec.convo_id, "title": rec.data.get("title", "")})
    collisions.sort(key=lambda c: c["id"])
    return collisions


def record_touched_file(repo_root: Path, agent: str, convo_id: str, rel_path: str) -> None:
    """Append a repo-relative touched file path to staged issues for (agent, convo_id)."""
    if not is_initialized(repo_root) or not rel_path:
        return
    with _locked_state(repo_root):
        for rec in scan_issues(repo_root, agent=agent, convo_id=convo_id, bucket="staged"):
            files = list(rec.data.get("files_touched") or [])
            if rel_path not in files:
                data = dict(rec.data)
                files.append(rel_path)
                data["files_touched"] = sorted(files)
                atomic_write_text(rec.path, dumps_issue_yaml(data))


# ── History, consults, chat & status summary ─────────────────────────────────

def append_history(
    repo_root: Path,
    issue_id: int,
    speaker: str,
    text: str,
    *,
    role: str = "agent",
) -> Path:
    """Append a structured timestamped message block to `.munchkin/consults/<id>.convo.txt`."""
    del role
    clean = str(text or "").strip()
    cpath = consult_path(repo_root, issue_id)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    if not clean:
        return cpath
    ts = time.strftime("%Y-%m-%d %H:%M")
    body_lines = ["  " + ln for ln in clean.splitlines()]
    block = f"[{ts}] {speaker}:\n" + "\n".join(body_lines) + "\n\n"
    with open(cpath, "a+b") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        prefix = b""
        if size > 0:
            fh.seek(size - 1)
            if fh.read(1) != b"\n":
                prefix = b"\n"
            fh.seek(0, os.SEEK_END)
        fh.write(prefix + block.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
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
            raise MunchkinError(f"Consult round cap ({MAX_CONSULT_ROUNDS}) reached for issue #{issue_id}.")
        pf = preflight_fn(repo_root, target_agent, target_convo_id, st)
        if not pf.get("ok"):
            raise MunchkinError(pf.get("error", "Target agent unreachable for consultation."))

        rounds[str(issue_id)] = cur_round
        cpath = append_history(repo_root, issue_id, f"{caller_agent} ({caller_convo_id})", question, role="agent")
        awaits = consults.setdefault("open_awaits", {}).setdefault(session_key(caller_agent, caller_convo_id), [])
        if str(issue_id) not in awaits:
            awaits.append(str(issue_id))

    prompt = (
        f"Munchkin consult for Issue #{issue_id} ({rec.data.get('title', '')}) "
        f"from {caller_agent}/{caller_convo_id}:\n\n{question.strip()}\n\n"
        f"Transcript: {cpath}\nWhen ready, call munchkin_reply_consult(issue_id={issue_id}, "
        f"reply_to_agent='{caller_agent}', reply_to_convo_id='{caller_convo_id}', answer=...)."
    )
    res = dispatch_fn(repo_root, target_agent, target_convo_id, prompt, pf, [rec])
    return {"ok": bool(res.get("ok")), "issue_id": issue_id, "round": cur_round, "consult_file": str(cpath), "dispatch": res}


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
    pf: dict[str, Any] = {}

    with _locked_state(repo_root) as st:
        cpath = append_history(repo_root, issue_id, f"{responder_agent} ({responder_convo_id})", answer, role="agent")
        consults = st.setdefault("consults", {"open_awaits": {}, "inbox": {}, "rounds": {}})
        open_awaits = consults.setdefault("open_awaits", {})
        if caller_sk in open_awaits:
            kept = [i for i in open_awaits[caller_sk] if i != str(issue_id)]
            if kept:
                open_awaits[caller_sk] = kept
            else:
                del open_awaits[caller_sk]

        run_state = st.get("sessions", {}).get(caller_sk, {}).get("run_state", "idle")
        should_queue = run_state == "running"
        if not should_queue:
            pf = preflight_fn(repo_root, reply_to_agent, reply_to_convo_id, st)
            should_queue = not pf.get("ok")

        if should_queue:
            consults.setdefault("inbox", {}).setdefault(caller_sk, []).append({
                "issue_id": issue_id,
                "from_agent": responder_agent,
                "from_convo_id": responder_convo_id,
                "answer": answer,
                "consult_file": str(cpath),
            })
            return {"ok": True, "queued": True, "issue_id": issue_id, "consult_file": str(cpath)}

    prompt = (
        f"Munchkin consult reply for Issue #{issue_id} ({rec.data.get('title', '')}) "
        f"from {responder_agent}/{responder_convo_id}:\n\n{answer.strip()}"
    )
    res = dispatch_fn(repo_root, reply_to_agent, reply_to_convo_id, prompt, pf, [rec])
    return {"ok": bool(res.get("ok")), "queued": False, "issue_id": issue_id, "consult_file": str(cpath), "dispatch": res}


def drain_inbox(repo_root: Path, agent: str, convo_id: str) -> list[dict[str, Any]]:
    """Pop all queued consult replies for (agent, convo_id)."""
    if not is_initialized(repo_root):
        return []
    sk = session_key(agent, convo_id)
    with _locked_state(repo_root) as st:
        return list(st.get("consults", {}).get("inbox", {}).pop(sk, []))


def status_summary(repo_root: Path, *, full: bool = False) -> dict[str, Any]:
    if not is_initialized(repo_root):
        return {"ok": True, "initialized": False}
    st = read_state(repo_root)
    records = scan_issues(repo_root)
    if _reconcile_state_dict(repo_root, dict(st), records=records):
        with _locked_state(repo_root) as locked_st:
            _reconcile_state_dict(repo_root, locked_st, records=records)
            st = dict(locked_st)

    counts = {b: 0 for b in BUCKETS}
    for rec in records:
        counts[rec.bucket] = counts.get(rec.bucket, 0) + 1
    issues_out = [
        {**r.detail_dict(), "history": read_history(repo_root, r.id)} if full else r.summary_dict()
        for r in records
    ]
    sessions = sorted(
        st.get("sessions", {}).values(),
        key=lambda s: (-float(s.get("updated_at", 0.0) or 0.0), str(s.get("agent", "")), str(s.get("convo_id", ""))),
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

    prompt = (
        f"Munchkin message regarding Issue #{rec.id} ({rec.data.get('title') or ''}, bucket: {rec.bucket}):\n\n"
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
    clean_msg = str(message or "").strip()
    if not clean_msg:
        raise MunchkinError("Issue description must not be empty.")
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        resolved_convo = resolve_convo_id(repo_root, agent, convo_id, allow_new=False, state=st)
        pf = preflight_fn(repo_root, agent, resolved_convo, st)
        if not pf.get("ok"):
            return {"ok": False, "agent": agent, "convo_id": resolved_convo, "error": pf.get("error", "Preflight failed")}
        st.setdefault("pending_issue_prompts", {})[session_key(agent, resolved_convo)] = clean_msg

    prompt = (
        f"Munchkin new issue request from user:\n\n{clean_msg}\n\n"
        "Investigate this request and spec out the issue using munchkin_create_issue "
        "(with a clear title, issue_summary, proposed_fix, and user_message set to the user's request above). "
        "Do not edit project files until the user stages the issue."
    )
    res = dispatch_fn(repo_root, agent, resolved_convo, prompt, pf, [])
    return {"ok": bool(res.get("ok")), "agent": agent, "convo_id": resolved_convo, **res}
