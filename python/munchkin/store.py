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
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from . import plugin_gen
from .yaml_io import (
    atomic_write_text,
    dumps_intent_yaml,
    dumps_issue_yaml,
    loads_intent_yaml,
    loads_issue_yaml,
    slugify,
)

BUCKETS = ("issues", "staged", "fixed")
MAX_CONSULT_ROUNDS = 6
MAX_INTERROGATE_QUESTIONS = 20

_SKIP_ROOT_DIRS = frozenset({"consults", ".logs", ".locks"})
_EMPTY_FILES_TOUCHED_RE = re.compile(r"^files_touched:\s*\[\s*\]\s*$", re.M)
_MCP_CMD_RE = re.compile(r"\bmunchkin\.cli\s+mcp(?:\s|$)")
_MCP_REPO_RE = re.compile(r"--repo(?:\s+|=)(.+)$")
_HISTORY_HDR_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] (.+?):\s*$")
_LEGACY_CONSULT_RE = re.compile(r"^([A-Za-z0-9_-]+ \([^)]+\)): (.*)$")
def _indent_block(text: str, prefix: str = "  ") -> str:
    return f"\n{prefix}".join(str(text or "").strip().splitlines())


def _update_staging_hint(count: int) -> str:
    if count >= 2:
        return (
            "When done, update all issues in one call via "
            'munchkin_update_staging(updates=[{"issue_id": ..., "staging": ..., "files_touched": [...]}, ...]) '
            "with concise changes/verification and exact per-issue repo-relative files_touched."
        )
    return (
        "When done, call munchkin_update_staging(issue_id=..., staging=..., files_touched=[...]) "
        "with a concise summary of changes/verification and exact repo-relative files_touched."
    )


_UPDATE_STAGING_HINT = _update_staging_hint(1)


class MunchkinError(RuntimeError):
    """Domain error with user-facing message."""


def _validate_id_segment(val: Any, field_name: str) -> str:
    if isinstance(val, bool) or val is None:
        raise MunchkinError(f"Invalid {field_name}: must be a non-empty identifier.")
    s = str(val).strip()
    if not s or s in {".", ".."} or s.startswith(".") or "/" in s or "\\" in s or "\0" in s:
        raise MunchkinError(f"Invalid {field_name} '{val}': path separators and dot-segments are disallowed.")
    return s


def _parse_int_id(val: Any, field_name: str = "issue_id") -> int:
    if isinstance(val, bool) or val is None:
        raise MunchkinError(f"Invalid {field_name}: expected integer.")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise MunchkinError(f"Invalid {field_name} '{val}': expected integer.") from exc


@dataclass
class IssueRecord:
    id: int
    bucket: str
    agent: str
    convo_id: str
    path: Path
    data: dict[str, Any]

    def summary_dict(self) -> dict[str, Any]:
        raw_title = self.data.get("title")
        raw_hist = self.data.get("ownership_history")
        raw_files = self.data.get("files_touched")
        raw_assignee = self.data.get("assignee")
        return {
            "id": self.id,
            "title": "" if raw_title is None else str(raw_title),
            "fixed": bool(self.data.get("fixed", False)),
            "bucket": self.bucket,
            "agent": self.agent,
            "convo_id": self.convo_id,
            "assignee": raw_assignee if isinstance(raw_assignee, dict) else None,
            "ownership_history": list(raw_hist) if isinstance(raw_hist, list) else [],
            "files_touched": [str(f) for f in raw_files if f] if isinstance(raw_files, list) else [],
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


def intent_path(repo_root: Path) -> Path:
    return munchkin_dir(repo_root) / "intent.yaml"


def intent_log_path(repo_root: Path) -> Path:
    return munchkin_dir(repo_root) / "intent.log.txt"


def assess_path(repo_root: Path) -> Path:
    return munchkin_dir(repo_root) / "assess.json"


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
        "next_interrogate_id": 1,
        "sessions": {},
        "interrogations": {},
        "pending_assessments": {},
        "last_processed_comments_hash": {},
        "pending_updates": {},
        "pending_replies": {},
        "pending_issue_prompts": {},
        "dispatch_queue": {},
        "mcp_reload_seq": 0,
        "mcp_pids": [],
        "stop_retries": {},
        "bg_task_awaits": {},
        "consults": {"open_awaits": {}, "inbox": {}, "rounds": {}},
    }


def _quarantine_corrupt_state(sp: Path) -> None:
    if not sp.is_file():
        return
    corrupt_path = sp.with_name(f".state.json.corrupt.{int(time.time())}")
    with suppress(OSError):
        sp.replace(corrupt_path)


def _read_state_unlocked(repo_root: Path) -> dict[str, Any]:
    sp = state_path(repo_root)
    if not sp.is_file():
        return _default_state()
    try:
        raw = json.loads(sp.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        _quarantine_corrupt_state(sp)
        return _default_state()
    if not isinstance(raw, dict):
        _quarantine_corrupt_state(sp)
        return _default_state()

    base = _default_state()
    for k, default_val in base.items():
        if k not in raw:
            continue
        v = raw[k]
        if k == "consults":
            if isinstance(v, dict):
                for ck in ("open_awaits", "inbox", "rounds"):
                    if isinstance(v.get(ck), dict):
                        base["consults"][ck] = v[ck]
        elif isinstance(default_val, bool):
            if isinstance(v, bool):
                base[k] = v
        elif isinstance(default_val, int):
            if isinstance(v, int) and not isinstance(v, bool):
                base[k] = v
        elif isinstance(default_val, list):
            if isinstance(v, list):
                base[k] = v
        elif isinstance(default_val, dict):
            if isinstance(v, dict):
                base[k] = v
    return base


@contextmanager
def _locked_state(repo_root: Path) -> Iterator[dict[str, Any]]:
    if not is_initialized(repo_root):
        raise MunchkinError("Munchkin is not initialized in this repo. Run :MunchkinInit first.")
    lp = lock_path(repo_root)
    lp.parent.mkdir(parents=True, exist_ok=True)
    while True:
        lock_fh = open(lp, "a+", encoding="utf-8")
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            fd_st = os.fstat(lock_fh.fileno())
            with suppress(OSError):
                p_st = lp.stat()
                if (fd_st.st_ino, fd_st.st_dev) == (p_st.st_ino, p_st.st_dev):
                    break
        except OSError:
            pass
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        lock_fh.close()
        lp.parent.mkdir(parents=True, exist_ok=True)

    try:
        st = _read_state_unlocked(repo_root)
        before_raw = json.dumps(st, indent=2, sort_keys=True) + "\n"
        yield st
        after_raw = json.dumps(st, indent=2, sort_keys=True) + "\n"
        if after_raw != before_raw and state_path(repo_root).parent.is_dir():
            atomic_write_text(state_path(repo_root), after_raw)
    finally:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        lock_fh.close()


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
    except (OSError, UnicodeDecodeError):
        return None
    raw_id = data.get("id")
    if not isinstance(raw_id, int) or isinstance(raw_id, bool):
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

    inbox = consults.setdefault("inbox", {})
    for sk, msgs in list(inbox.items()):
        if not isinstance(msgs, list):
            del inbox[sk]
            changed = True
            continue
        kept_msgs = [m for m in msgs if isinstance(m, dict) and str(m.get("issue_id")) in live_ids]
        if len(kept_msgs) != len(msgs):
            changed = True
            if kept_msgs:
                inbox[sk] = kept_msgs
            else:
                del inbox[sk]

    interrogations = st.get("interrogations", {})
    if isinstance(interrogations, dict):
        for sid, isess in list(interrogations.items()):
            if (
                isinstance(isess, dict)
                and isess.get("scope") == "issue"
                and isess.get("issue_id") is not None
                and str(isess.get("issue_id")) not in live_ids
            ):
                del interrogations[sid]
                changed = True

    pending_assesses = st.get("pending_assessments", {})
    if isinstance(pending_assesses, dict):
        root_res = repo_root.resolve()
        for pkey, pinfo in list(pending_assesses.items()):
            if not isinstance(pinfo, dict):
                del pending_assesses[pkey]
                changed = True
                continue
            tgt_exists = True
            if pkey != ".":
                with suppress(OSError):
                    tgt_exists = (root_res / str(pkey)).exists()
            pfiles = pinfo.get("files") or []
            kept_files = [str(fp) for fp in pfiles if (root_res / str(fp)).is_file()]
            if not tgt_exists or (pfiles and not kept_files):
                del pending_assesses[pkey]
                changed = True
            elif len(kept_files) != len(pfiles):
                pinfo["files"] = kept_files
                changed = True

    dq = st.get("dispatch_queue")
    if not isinstance(dq, dict):
        st["dispatch_queue"] = {}
        changed = True
    else:
        for sk_q, q_items in list(dq.items()):
            if not isinstance(q_items, list):
                del dq[sk_q]
                changed = True
                continue
            kept_q = [it for it in q_items if isinstance(it, dict) and str(it.get("prompt") or "").strip()]
            if not kept_q:
                del dq[sk_q]
                changed = True
            elif len(kept_q) != len(q_items):
                dq[sk_q] = kept_q
                changed = True

    max_live_id = max((iid for iid, _ in items), default=-1)
    if int(st.get("next_issue_id", 0)) <= max_live_id:
        st["next_issue_id"] = max_live_id + 1
        changed = True
    return changed


def reconcile_state(repo_root: Path) -> None:
    """Reconcile `.state.json` against the living `.munchkin/` directory."""
    if not is_initialized(repo_root):
        return
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)


# ── Environment, sessions, pause & MCP PID lifecycle ─────────────────────────

def init_env(repo_root: Path, munchkin_root: Path, python_exe: str | None = None) -> dict[str, Any]:
    """Initialize `.munchkin/`, agent plugins (`agy` + `claude`), and `.git/info/exclude`."""
    m_dir = munchkin_dir(repo_root)
    (m_dir / "consults").mkdir(parents=True, exist_ok=True)
    sp = state_path(repo_root)
    if not sp.exists():
        atomic_write_text(sp, json.dumps(_default_state(), indent=2, sort_keys=True) + "\n")
    plugin_dir = plugin_gen.install_agy_plugin(repo_root, munchkin_root, python_exe=python_exe)
    claude_plugin = plugin_gen.install_claude_plugin(repo_root, munchkin_root, python_exe=python_exe)
    plugin_gen.add_git_excludes(repo_root)
    return {
        "ok": True,
        "initialized": True,
        "munchkin_dir": str(m_dir),
        "plugin_dir": str(plugin_dir),
        "claude_plugin": claude_plugin,
    }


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
                for sess in st.get("sessions", {}).values():
                    if isinstance(sess, dict) and sess.get("run_state") in {"running", "awaiting_permission"}:
                        sess["run_state"] = "idle"
                        sess["updated_at"] = time.time()
            return {"ok": True, "paused": pausing, "paused_sessions": list(st.get("paused_sessions", []))}
        agent, cid = resolve_session_target(repo_root, target, state=st)
        sk = session_key(agent, cid)
        cur = set(st.get("paused_sessions") or [])
        cur.add(sk) if pausing else cur.discard(sk)
        st["paused_sessions"] = sorted(cur)
        if not pausing:
            sess = st.get("sessions", {}).get(sk)
            if isinstance(sess, dict) and sess.get("run_state") in {"running", "awaiting_permission"}:
                sess["run_state"] = "idle"
                sess["updated_at"] = time.time()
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
    """Resume Munchkin hook enforcement (and clear wedged run_state) repo-wide or for one conversation."""
    return _toggle_pause(repo_root, target, pausing=False)


def clear_env(repo_root: Path) -> dict[str, Any]:
    """Destroy `.munchkin/` and plugin artifacts while preserving user files."""
    m_dir = munchkin_dir(repo_root)
    if m_dir.exists():
        lp = lock_path(repo_root)
        if lp.exists() or lp.parent.is_dir():
            with open(lp, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    sp = state_path(repo_root)
                    if sp.exists():
                        sp.unlink()
                    if m_dir.exists():
                        shutil.rmtree(m_dir)
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        else:
            shutil.rmtree(m_dir)
    plugin_gen.clear_plugin_and_markers(repo_root)
    return {"ok": True, "cleared": True}


def _pid_alive(pid: int | None) -> bool:
    if pid is None or isinstance(pid, bool):
        return False
    try:
        ip = int(pid)
    except (TypeError, ValueError):
        return False
    if ip <= 0:
        return False
    try:
        os.kill(ip, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _live_mcp_pids(st: dict[str, Any], *, exclude: int | None = None) -> set[int]:
    out: set[int] = set()
    for p in (st.get("mcp_pids") or []):
        if isinstance(p, bool) or not isinstance(p, (int, str)):
            continue
        try:
            ip = int(p)
        except (TypeError, ValueError):
            continue
        if ip > 0 and ip != exclude and _pid_alive(ip):
            out.add(ip)
    return out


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


def _discover_mcp_pids_checked(repo_root: Path) -> tuple[bool, list[int]]:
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
        return False, []
    if proc.returncode != 0:
        return False, []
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
    return True, sorted(found)


def _discover_mcp_pids(repo_root: Path) -> list[int]:
    """Return discovered `munchkin.cli mcp --repo <repo>` PIDs."""
    return _discover_mcp_pids_checked(repo_root)[1]


def restart_env(
    repo_root: Path,
    munchkin_root: Path,
    *,
    hard: bool = False,
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Refresh plugin bundles and hot-reload (or hard-stop if `hard=True`) running MCP server(s)."""
    if not is_initialized(repo_root):
        raise MunchkinError("Munchkin is not initialized in this repo. Run :MunchkinInit first.")
    plugin_dir = plugin_gen.install_agy_plugin(repo_root, munchkin_root, python_exe=python_exe)
    claude_plugin = plugin_gen.install_claude_plugin(repo_root, munchkin_root, python_exe=python_exe)
    plugin_gen.add_git_excludes(repo_root)
    ps_ok, discovered = _discover_mcp_pids_checked(repo_root)

    signaled: list[int] = []
    untracked: list[int] = []
    with _locked_state(repo_root) as st:
        seq = int(st.get("mcp_reload_seq", 0)) + 1
        st["mcp_reload_seq"] = seq
        live_pids = sorted(_live_mcp_pids(st))
        verified_live = sorted(set(live_pids) & set(discovered)) if ps_ok else live_pids
        verified_set = set(verified_live)
        untracked = sorted(p for p in discovered if p not in verified_set)
        targets = sorted(verified_set | set(untracked)) if hard else verified_live
        sig = signal.SIGTERM if hard else getattr(signal, "SIGUSR1", None)
        if sig is not None:
            for p in targets:
                try:
                    os.kill(p, sig)
                    signaled.append(p)
                except OSError:
                    pass
        st["mcp_pids"] = [] if hard else verified_live

    if hard:
        warning = "Hard stop sent SIGTERM to MCP server(s); restart active agent session(s) to reconnect munchkin."
    elif untracked:
        n_u = len(untracked)
        warning = (
            f"Found {n_u} legacy untracked MCP {'process' if n_u == 1 else 'processes'} that cannot hot-reload; "
            "restart your agent session cleanly (do NOT run :MunchkinRestart! during a live session)."
        )
    else:
        warning = ""

    return {
        "ok": True,
        "mode": "hard" if hard else "reload",
        "reload_seq": seq,
        "signaled_pids": signaled,
        "untracked_pids": untracked,
        "warning": warning,
        "plugin_dir": str(plugin_dir),
        "claude_plugin": claude_plugin,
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
    wezterm_socket: str | None = None,
    cwd: str | None = None,
    run_state: str | None = None,
    clear_stale_pid: bool = False,
) -> None:
    """Upsert live session/terminal metadata in `.state.json`."""
    if not is_initialized(repo_root):
        return
    clean_agent = _validate_id_segment(agent, "agent")
    clean_convo = _validate_id_segment(convo_id, "convo_id")
    updates = {
        k: v
        for k, v in (
            ("pid", pid),
            ("terminal", terminal),
            ("window_id", window_id),
            ("listen_on", listen_on),
            ("tmux_socket", tmux_socket),
            ("wezterm_socket", wezterm_socket),
            ("cwd", cwd),
            ("run_state", run_state),
        )
        if v is not None
    }
    with _locked_state(repo_root) as st:
        sessions = st.setdefault("sessions", {})
        key = session_key(clean_agent, clean_convo)
        entry = dict(sessions.get(key, {}))
        entry["agent"] = clean_agent
        entry["convo_id"] = clean_convo
        term_keys = ("window_id", "listen_on", "tmux_socket", "wezterm_socket")
        if terminal is not None and entry.get("terminal") and terminal != entry.get("terminal"):
            for tk in term_keys:
                entry.pop(tk, None)
            if pid is None:
                entry.pop("pid", None)
        if terminal is not None:
            for tk in term_keys:
                if tk not in updates:
                    entry.pop(tk, None)
        if clear_stale_pid and pid is None:
            entry.pop("pid", None)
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
    clean_agent = _validate_id_segment(agent, "agent")
    clean_convo = _validate_id_segment(convo_id, "convo_id")
    clean_assignee: dict[str, str] | None = None
    if assignee:
        clean_assignee = {
            "agent": _validate_id_segment(assignee.get("agent"), "assignee_agent"),
            "convo_id": _validate_id_segment(assignee.get("convo_id"), "assignee_convo_id"),
        }
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        issue_id = int(st.get("next_issue_id", 0))
        st["next_issue_id"] = issue_id + 1

        target_dir = munchkin_dir(repo_root) / clean_agent / clean_convo / "issues"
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
        if clean_assignee:
            data["assignee"] = clean_assignee
        atomic_write_text(ypath, dumps_issue_yaml(data))
        stashed = str(st.get("pending_issue_prompts", {}).pop(session_key(clean_agent, clean_convo), "") or "").strip()
        init_user = str(user_message or "").strip() or stashed
        if init_user:
            append_history(repo_root, issue_id, "user", init_user, role="user")
        init_body = f"Title: {title}\nSummary: {issue_summary.strip()}\nProposed Fix: {proposed_fix.strip()}"
        append_history(repo_root, issue_id, f"{clean_agent} ({clean_convo[:8]})", init_body, role="agent")
        return IssueRecord(id=issue_id, bucket="issues", agent=clean_agent, convo_id=clean_convo, path=ypath, data=data)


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
    need_ctx_cue = False
    for rec, reassigned in items:
        title = str(rec.data.get("title", ""))
        comment = str(comments_map.get(rec.id, "")).strip()
        if reassigned:
            need_ctx_cue = True
            sum_blk = _indent_block(rec.data.get("issue_summary", ""), "    ")
            fix_blk = _indent_block(rec.data.get("proposed_fix", ""), "    ")
            lines.append(
                f"\n- Issue #{rec.id} ({title}) [reassigned from {_prev_owner(rec)}]:\n"
                f"  issue_summary:\n    {sum_blk}\n"
                f"  proposed_fix:\n    {fix_blk}"
            )
        else:
            need_ctx_cue = True
            lines.append(f"- Issue #{rec.id}: {title}")
        if comment:
            cmt_blk = _indent_block(comment, "    ")
            lines.append(f"  user_comment:\n    {cmt_blk}")
    if need_ctx_cue:
        lines.append("\nIf an issue's latest spec or convo history isn't in context (or was interrogated), call munchkin_get_issue(issue_id=...) first.")
    lines.append(f"\n{_update_staging_hint(len(items))}")
    return "\n".join(lines)


def _build_batch_prompt(actions: list[dict[str, Any]]) -> str:
    lines = ["Munchkin batch dispatch — work the following issue(s):"]
    has_restage = False
    has_comment = False
    for item in actions:
        kind = item["kind"]
        rec: IssueRecord = item["rec"]
        comment = str(item.get("comment") or "").strip()
        title = str(rec.data.get("title", ""))
        if kind == "stage":
            if item.get("reassigned"):
                sum_blk = _indent_block(rec.data.get("issue_summary", ""), "    ")
                fix_blk = _indent_block(rec.data.get("proposed_fix", ""), "    ")
                lines.append(
                    f"\n- Issue #{rec.id} ({title}) [stage, reassigned from {_prev_owner(rec)}]:\n"
                    f"  issue_summary:\n    {sum_blk}\n"
                    f"  proposed_fix:\n    {fix_blk}"
                )
            else:
                lines.append(f"\n- Issue #{rec.id}: {title} [stage]")
            if comment:
                cmt_blk = _indent_block(comment, "    ")
                lines.append(f"  user_comment:\n    {cmt_blk}")
        elif kind == "restage":
            has_restage = True
            lines.append(f"\n- Issue #{rec.id} ({title}) [re-staged from fixed/]:")
            if comment:
                cmt_blk = _indent_block(comment, "    ")
                lines.append(f"  user_comment:\n    {cmt_blk}")
        elif kind == "comment":
            has_comment = True
            cmt_blk = _indent_block(comment or "(cleared)", "    ")
            lines.append(f"\n- Issue #{rec.id} ({title}) [review comment]:\n  staging_comments:\n    {cmt_blk}")
    notes: list[str] = ["Call munchkin_get_issue(issue_id=...) first if an issue's latest spec or history isn't in context."]
    if has_restage:
        notes.append("For [re-staged from fixed/] items, re-verify/rework against current code and any user_comment.")
    if has_comment:
        notes.append("For [review comment] items, address only the requested feedback cleanly.")
    lines.append("\n" + " ".join(notes))
    lines.append(f"\n{_update_staging_hint(len(actions))}")
    return "\n".join(lines)


def _build_process_prompt(records: list[IssueRecord]) -> str:
    lines = ["Munchkin :MunchkinProcess — address updated staging_comments on:"]
    for rec in records:
        comments = str(rec.data.get("staging_comments", "")).strip() or "(cleared)"
        cmt_blk = _indent_block(comments, "    ")
        lines.append(f"\n- Issue #{rec.id} ({rec.data.get('title', '')}):\n  staging_comments:\n    {cmt_blk}")
    lines.append("\nAddress only the requested feedback cleanly (call munchkin_get_issue(issue_id=...) first if prior context isn't in memory).")
    lines.append(f"\n{_update_staging_hint(len(records))}")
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


def _capture_issue_snap(repo_root: Path, st: dict[str, Any], rec: IssueRecord, sk: str) -> dict[str, Any]:
    cpath = consult_path(repo_root, rec.id)
    c_existed = cpath.is_file()
    c_prev_size = cpath.stat().st_size if c_existed else 0
    try:
        orig_text = rec.path.read_text(encoding="utf-8")
    except OSError:
        orig_text = dumps_issue_yaml(rec.data)
    sid = str(rec.id)
    pending_u = st.get("pending_updates") or {}
    hashes = st.get("last_processed_comments_hash") or {}
    retries = st.get("stop_retries") or {}
    return {
        "id": rec.id,
        "orig_path": rec.path,
        "orig_text": orig_text,
        "new_path": rec.path,
        "cpath": cpath,
        "c_existed": c_existed,
        "c_prev_size": c_prev_size,
        "c_expected_size": c_prev_size,
        "had_pending": sid in pending_u,
        "prev_pending": pending_u.get(sid),
        "had_hash": sid in hashes,
        "prev_hash": hashes.get(sid),
        "sk": sk,
        "had_retry": sk in retries,
        "prev_retry": retries.get(sk),
    }


def _finalize_snap(snap: dict[str, Any], new_path: Path) -> None:
    snap["new_path"] = new_path
    cpath = snap["cpath"]
    snap["c_expected_size"] = cpath.stat().st_size if cpath.is_file() else 0


def _rollback_snaps(repo_root: Path, snaps: list[dict[str, Any]]) -> bool:
    if not snaps:
        return False
    with _locked_state(repo_root) as st:
        pending_u = st.setdefault("pending_updates", {})
        hashes = st.setdefault("last_processed_comments_hash", {})
        retries = st.setdefault("stop_retries", {})
        for s in snaps:
            orig_path: Path = s["orig_path"]
            new_path: Path = s["new_path"]
            atomic_write_text(orig_path, s["orig_text"])
            if new_path != orig_path and new_path.exists():
                new_path.unlink(missing_ok=True)
            cpath: Path = s["cpath"]
            if s["c_expected_size"] != s["c_prev_size"] and cpath.is_file():
                with suppress(OSError):
                    if cpath.stat().st_size == s["c_expected_size"]:
                        if s["c_existed"]:
                            with cpath.open("rb+") as fh:
                                fh.truncate(s["c_prev_size"])
                        else:
                            cpath.unlink(missing_ok=True)
            sid = str(s["id"])
            if s["had_pending"]:
                pending_u[sid] = s["prev_pending"]
            else:
                pending_u.pop(sid, None)
            if s["had_hash"]:
                hashes[sid] = s["prev_hash"]
            else:
                hashes.pop(sid, None)
            sk = s["sk"]
            if s["had_retry"]:
                retries[sk] = s["prev_retry"]
            else:
                retries.pop(sk, None)
    return True


def _run_kicks(
    repo_root: Path,
    kicks: list[tuple[tuple[str, str], str, dict[str, Any], list[IssueRecord]]],
    aborted: list[dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
    rollbacks: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> tuple[bool, list[dict[str, Any]], set[int]]:
    dispatched: list[dict[str, Any]] = []
    rolled_back_ids: set[int] = set()
    for (t_agent, t_convo), prompt, pf, recs in kicks:
        try:
            d_res = dispatch_fn(repo_root, t_agent, t_convo, prompt, pf, recs)
        except Exception as exc:
            d_res = {"ok": False, "error": str(exc)}
        entry = {
            "agent": t_agent,
            "convo_id": t_convo,
            "issue_ids": [r.id for r in recs],
            **d_res,
        }
        if not d_res.get("ok", False) and rollbacks:
            snaps = rollbacks.get((t_agent, t_convo)) or []
            if _rollback_snaps(repo_root, snaps):
                entry["rolled_back"] = True
                rolled_back_ids.update(s["id"] for s in snaps)
        dispatched.append(entry)
    return len(aborted) == 0 and all(d.get("ok", False) for d in dispatched), dispatched, rolled_back_ids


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
    rollbacks: dict[tuple[str, str], list[dict[str, Any]]] = {}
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
            group_snaps: list[dict[str, Any]] = []
            sk = session_key(t_agent, t_convo)
            for rec, reassigned in group_items:
                snap = _capture_issue_snap(repo_root, st, rec, sk)
                new_rec, needs_ctx = _stage_record(repo_root, rec, t_agent, t_convo, reassigned)
                _mark_kicked(st, rec.id, t_agent, t_convo, comments=str(new_rec.data.get("staging_comments", "")))
                _finalize_snap(snap, new_rec.path)
                group_snaps.append(snap)
                staged_records.append(new_rec)
                moved_for_group.append((new_rec, needs_ctx))
            rollbacks[(t_agent, t_convo)] = group_snaps
            kicks.append(((t_agent, t_convo), _build_stage_prompt(moved_for_group), pf, [r for r, _ in moved_for_group]))

    ok, dispatched, rb_ids = _run_kicks(repo_root, kicks, aborted, dispatch_fn, rollbacks=rollbacks)
    kept_staged = [r.summary_dict() for r in staged_records if r.id not in rb_ids]
    return {"ok": ok, "staged": kept_staged, "dispatched": dispatched, "aborted": aborted}


def process_issues(
    repo_root: Path,
    issue_ids: list[int],
    all_flag: bool,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Kick staged/ issues whose staging_comments changed; flag fixed:true without moving."""
    kicks: list[tuple[tuple[str, str], str, dict[str, Any], list[IssueRecord]]] = []
    rollbacks: dict[tuple[str, str], list[dict[str, Any]]] = {}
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
            group_snaps: list[dict[str, Any]] = []
            sk = session_key(t_agent, t_convo)
            for rec in group_recs:
                snap = _capture_issue_snap(repo_root, st, rec, sk)
                cmt = str(rec.data.get("staging_comments", ""))
                _mark_kicked(st, rec.id, t_agent, t_convo, comments=cmt)
                if cmt.strip():
                    append_history(repo_root, rec.id, "user", cmt.strip(), role="user")
                _finalize_snap(snap, rec.path)
                group_snaps.append(snap)
                processed_ids.append(rec.id)
            rollbacks[(t_agent, t_convo)] = group_snaps
            kicks.append(((t_agent, t_convo), _build_process_prompt(group_recs), pf, group_recs))

    ok, dispatched, rb_ids = _run_kicks(repo_root, kicks, aborted, dispatch_fn, rollbacks=rollbacks)
    return {
        "ok": ok,
        "processed": [i for i in processed_ids if i not in rb_ids],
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
    norm_ids = list(dict.fromkeys(_parse_int_id(x) for x in issue_ids))
    dropped: list[dict[str, Any]] = []
    with _locked_state(repo_root) as st:
        by_id = {iid: (iid, bkt, ag, cid, yp) for iid, bkt, ag, cid, yp in _scan_issue_index(repo_root)}
        targets: list[IssueRecord] = []
        for iid in norm_ids:
            hit = by_id.pop(iid, None)
            if hit is None:
                raise MunchkinError(f"Issue #{iid} not found.")
            targets.append(IssueRecord(id=hit[0], bucket=hit[1], agent=hit[2], convo_id=hit[3], path=hit[4], data={}))
        for rec in targets:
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
    raw_drop = list(dict.fromkeys(_parse_int_id(x) for x in (batch.get("drop") or [])))
    drop_set = set(raw_drop)
    raw_approve = [x for x in dict.fromkeys(_parse_int_id(v) for v in (batch.get("approve") or [])) if x not in drop_set]
    approve_set = set(raw_approve)

    def _norm(key: str, excluded: set[int]) -> list[tuple[int, str]]:
        seen_ids: set[int] = set()
        out: list[tuple[int, str]] = []
        for e in (batch.get(key) or []):
            if not isinstance(e, dict) or "id" not in e:
                continue
            iid = _parse_int_id(e["id"])
            if iid in excluded or iid in seen_ids:
                continue
            seen_ids.add(iid)
            out.append((iid, str(e.get("comment") or "")))
        return out

    stage_reqs = _norm("stage", drop_set)
    restage_reqs = _norm("restage", drop_set)
    comment_reqs = _norm("comment", drop_set | approve_set)

    stage_ids = {i for i, _ in stage_reqs}
    restage_ids = {i for i, _ in restage_reqs}
    conflicts = (approve_set & restage_ids) | (approve_set & stage_ids) | (stage_ids & restage_ids)
    if conflicts:
        raise MunchkinError(f"Conflicting batch actions requested for issue(s): {sorted(conflicts)}.")

    dropped: list[dict[str, Any]] = []
    approved: list[dict[str, Any]] = []
    staged: list[dict[str, Any]] = []
    restaged: list[dict[str, Any]] = []
    commented: list[dict[str, Any]] = []
    aborted: list[dict[str, Any]] = []
    kicks: list[tuple[tuple[str, str], str, dict[str, Any], list[IssueRecord]]] = []
    rollbacks: dict[tuple[str, str], list[dict[str, Any]]] = {}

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
            group_snaps: list[dict[str, Any]] = []
            sk = session_key(t_agent, t_convo)
            for it in items:
                kind, rec, cmt = it["kind"], it["rec"], it["comment"]
                snap = _capture_issue_snap(repo_root, st, rec, sk)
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
                _finalize_snap(snap, new_rec.path)
                group_snaps.append(snap)
                recs_for_group.append(new_rec)
            rollbacks[(t_agent, t_convo)] = group_snaps
            kicks.append(((t_agent, t_convo), _build_batch_prompt(prompt_actions), pf, recs_for_group))

    ok, dispatched, rb_ids = _run_kicks(repo_root, kicks, aborted, dispatch_fn, rollbacks=rollbacks)
    return {
        "ok": ok,
        "dropped": dropped,
        "approved": approved,
        "staged": [x for x in staged if x["id"] not in rb_ids],
        "restaged": [x for x in restaged if x["id"] not in rb_ids],
        "commented": [x for x in commented if x["id"] not in rb_ids],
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
    clean_agent = _validate_id_segment(target_agent, "target_agent")
    clean_convo_arg = _validate_id_segment(target_convo_id, "target_convo_id")
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        resolved_convo = resolve_convo_id(repo_root, clean_agent, clean_convo_arg, allow_new=True, state=st)
        rec = get_issue(repo_root, _parse_int_id(issue_id))
        if rec.agent == clean_agent and rec.convo_id == resolved_convo:
            return {"ok": True, "transferred": rec.summary_dict(), "unchanged": True}

        data = dict(rec.data)
        history = list(data.get("ownership_history") or [])
        history.append({"agent": rec.agent, "convo_id": rec.convo_id})
        data["ownership_history"] = history
        data.pop("assignee", None)
        updated = _write_record(repo_root, rec, data, agent=clean_agent, convo_id=resolved_convo)
        st.get("pending_updates", {}).pop(str(rec.id), None)
        st.get("pending_replies", {}).pop(str(rec.id), None)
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
    if files_touched is not None and not isinstance(files_touched, list):
        raise MunchkinError("files_touched must be a list of repo-relative paths.")
    data = dict(rec.data)
    data["staging"] = staging
    explicit_files = sorted({str(f) for f in files_touched if str(f).strip()}) if files_touched else []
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
    iid = _parse_int_id(issue_id)
    if files_touched is not None and not isinstance(files_touched, list):
        raise MunchkinError("files_touched must be a list of repo-relative paths.")
    with _locked_state(repo_root) as st:
        return _apply_staging_update(repo_root, st, get_issue(repo_root, iid), staging, files_touched)


def update_staging_batch(
    repo_root: Path,
    updates: list[dict[str, Any]],
) -> list[IssueRecord]:
    """Update multiple staged issues in a single locked operation."""
    if not updates:
        raise MunchkinError("updates list must not be empty.")
    with _locked_state(repo_root) as st:
        by_id = {r.id: r for r in scan_issues(repo_root)}
        seen_ids: set[int] = set()
        targets: list[tuple[IssueRecord, str, list[str] | None]] = []
        for entry in updates:
            if not isinstance(entry, dict) or "issue_id" not in entry or "staging" not in entry:
                raise MunchkinError("Each update entry requires 'issue_id' and 'staging'.")
            iid = _parse_int_id(entry["issue_id"])
            if iid in seen_ids:
                raise MunchkinError(f"Duplicate issue_id #{iid} in updates batch.")
            seen_ids.add(iid)
            ft = entry.get("files_touched")
            if ft is not None and not isinstance(ft, list):
                raise MunchkinError("files_touched must be a list of repo-relative paths.")
            rec = by_id.get(iid)
            if rec is None:
                raise MunchkinError(f"Issue #{iid} not found.")
            if rec.bucket != "staged":
                raise MunchkinError(f"Issue #{iid} is in '{rec.bucket}/'; only staged issues can update staging.")
            targets.append((rec, str(entry["staging"]), ft))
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

def _append_file_block(path: Path, speaker: str, text: str) -> Path:
    """Append a structured timestamped block atomically to a log file."""
    clean = str(text or "").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not clean:
        return path
    ts = time.strftime("%Y-%m-%d %H:%M")
    body_lines = ["  " + ln for ln in clean.splitlines()]
    block = f"[{ts}] {speaker}:\n" + "\n".join(body_lines) + "\n\n"
    with open(path, "a+b") as fh:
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
    return path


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
    return _append_file_block(consult_path(repo_root, issue_id), speaker, text)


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
    iid = _parse_int_id(issue_id)
    clean_q = str(question or "").strip()
    if not clean_q:
        raise MunchkinError("Consult question must not be empty.")
    c_agent = _validate_id_segment(caller_agent, "caller_agent")
    c_convo = _validate_id_segment(caller_convo_id, "caller_convo_id")
    t_agent = _validate_id_segment(target_agent, "target_agent")
    t_convo_raw = _validate_id_segment(target_convo_id, "target_convo_id")
    caller_sk = session_key(c_agent, c_convo)

    with _locked_state(repo_root) as st:
        rec = get_issue(repo_root, iid)
        t_convo = resolve_convo_id(repo_root, t_agent, t_convo_raw, allow_new=True, state=st)
        consults = st.setdefault("consults", {"open_awaits": {}, "inbox": {}, "rounds": {}})
        rounds = consults.setdefault("rounds", {})
        had_round = str(iid) in rounds
        prev_round = rounds.get(str(iid))
        cur_round = int(prev_round or 0) + 1
        if cur_round > MAX_CONSULT_ROUNDS:
            raise MunchkinError(f"Consult round cap ({MAX_CONSULT_ROUNDS}) reached for issue #{iid}.")
        pf = preflight_fn(repo_root, t_agent, t_convo, st)
        if not pf.get("ok"):
            raise MunchkinError(pf.get("error", "Target agent unreachable for consultation."))

        cpath = consult_path(repo_root, iid)
        c_existed = cpath.is_file()
        c_prev_size = cpath.stat().st_size if c_existed else 0
        append_history(repo_root, iid, f"{c_agent} ({c_convo})", clean_q, role="agent")
        c_expected_size = cpath.stat().st_size if cpath.is_file() else 0

        rounds[str(iid)] = cur_round
        awaits = consults.setdefault("open_awaits", {}).setdefault(caller_sk, [])
        added_await = str(iid) not in awaits
        if added_await:
            awaits.append(str(iid))

    prompt = (
        f"Munchkin consult for Issue #{iid} ({rec.data.get('title', '')}) from {c_agent}/{c_convo}:\n\n"
        f"{clean_q}\n\n"
        f"Call munchkin_get_issue(issue_id={iid}) if you need full spec or prior transcript context. "
        "Do not edit project files for this consult; reply concisely via "
        f"munchkin_reply_consult(issue_id={iid}, reply_to_agent='{c_agent}', reply_to_convo_id='{c_convo}', "
        f"responder_agent='{t_agent}', responder_convo_id='{t_convo}', answer=...)."
    )
    try:
        res = dispatch_fn(repo_root, t_agent, t_convo, prompt, pf, [rec])
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}

    if not res.get("ok"):
        with _locked_state(repo_root) as st:
            cs = st.setdefault("consults", {"open_awaits": {}, "inbox": {}, "rounds": {}})
            rnds = cs.setdefault("rounds", {})
            if had_round:
                rnds[str(iid)] = prev_round
            else:
                rnds.pop(str(iid), None)
            if added_await:
                oa = cs.setdefault("open_awaits", {})
                if caller_sk in oa and isinstance(oa[caller_sk], list):
                    kept = [x for x in oa[caller_sk] if x != str(iid)]
                    if kept:
                        oa[caller_sk] = kept
                    else:
                        del oa[caller_sk]
            if cpath.is_file() and cpath.stat().st_size == c_expected_size:
                if c_existed:
                    with cpath.open("rb+") as fh:
                        fh.truncate(c_prev_size)
                else:
                    cpath.unlink(missing_ok=True)
    return {"ok": bool(res.get("ok")), "issue_id": iid, "round": cur_round, "consult_file": str(cpath), "dispatch": res}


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
    """Append consult reply and kick caller (or queue into inbox if caller is busy or dispatch fails)."""
    iid = _parse_int_id(issue_id)
    clean_ans = str(answer or "").strip()
    if not clean_ans:
        raise MunchkinError("Consult answer must not be empty.")
    r_agent = _validate_id_segment(responder_agent, "responder_agent")
    r_convo = _validate_id_segment(responder_convo_id, "responder_convo_id")
    to_agent = _validate_id_segment(reply_to_agent, "reply_to_agent")
    to_convo_raw = _validate_id_segment(reply_to_convo_id, "reply_to_convo_id")
    pf: dict[str, Any] = {}

    with _locked_state(repo_root) as st:
        rec = get_issue(repo_root, iid)
        to_convo = resolve_convo_id(repo_root, to_agent, to_convo_raw, allow_new=True, state=st)
        caller_sk = session_key(to_agent, to_convo)
        cpath = append_history(repo_root, iid, f"{r_agent} ({r_convo})", clean_ans, role="agent")
        consults = st.setdefault("consults", {"open_awaits": {}, "inbox": {}, "rounds": {}})
        open_awaits = consults.setdefault("open_awaits", {})
        if caller_sk in open_awaits:
            kept = [i for i in open_awaits[caller_sk] if i != str(iid)]
            if kept:
                open_awaits[caller_sk] = kept
            else:
                del open_awaits[caller_sk]

        run_state = st.get("sessions", {}).get(caller_sk, {}).get("run_state", "idle")
        should_queue = run_state == "running"
        if not should_queue:
            pf = preflight_fn(repo_root, to_agent, to_convo, st)
            should_queue = not pf.get("ok")

        inbox_payload = {
            "issue_id": iid,
            "from_agent": r_agent,
            "from_convo_id": r_convo,
            "answer": clean_ans,
            "consult_file": str(cpath),
        }
        if should_queue:
            consults.setdefault("inbox", {}).setdefault(caller_sk, []).append(inbox_payload)
            return {"ok": True, "queued": True, "issue_id": iid, "consult_file": str(cpath)}

    prompt = (
        f"Munchkin consult reply for Issue #{iid} ({rec.data.get('title', '')}) "
        f"from {r_agent}/{r_convo}:\n\n{clean_ans}\n\n"
        f"Resume Issue #{iid} with this answer (call munchkin_get_issue(issue_id={iid}) if needed; "
        "finish with munchkin_update_staging or munchkin_log_reply as appropriate)."
    )
    try:
        res = dispatch_fn(repo_root, to_agent, to_convo, prompt, pf, [rec])
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    if not res.get("ok"):
        with _locked_state(repo_root) as st:
            st.setdefault("consults", {}).setdefault("inbox", {}).setdefault(caller_sk, []).append(inbox_payload)
        return {"ok": True, "queued": True, "issue_id": iid, "consult_file": str(cpath), "dispatch": res}
    return {"ok": True, "queued": False, "issue_id": iid, "consult_file": str(cpath), "dispatch": res}


def drain_inbox(repo_root: Path, agent: str, convo_id: str) -> list[dict[str, Any]]:
    """Pop all queued consult replies for (agent, convo_id)."""
    if not is_initialized(repo_root):
        return []
    sk = session_key(agent, convo_id)
    with _locked_state(repo_root) as st:
        return list(st.get("consults", {}).get("inbox", {}).pop(sk, []))


def _infer_dispatch_kind(prompt: str) -> str:
    p = str(prompt or "")
    if p.startswith("Munchkin :MunchkinStage"):
        return "stage"
    if p.startswith("Munchkin :MunchkinProcess"):
        return "process"
    if p.startswith("Munchkin message regarding Issue #"):
        return "chat"
    if p.startswith("Munchkin new issue request"):
        return "kick"
    if p.startswith("Munchkin interrogation"):
        return "interrogate"
    if p.startswith("Munchkin :MunchkinAssess"):
        return "assess"
    if p.startswith("Munchkin consultation"):
        return "ask"
    return "generic"


def enqueue_dispatch(
    repo_root: Path,
    agent: str,
    convo_id: str,
    prompt: str,
    *,
    issue_ids: list[int] | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """Queue an outbound prompt for `(agent, convo_id)` when the session is busy."""
    sk = session_key(agent, convo_id)
    clean_ids = sorted({int(i) for i in (issue_ids or [])})
    entry = {
        "kind": kind or _infer_dispatch_kind(prompt),
        "prompt": str(prompt),
        "issue_ids": clean_ids,
        "queued_at": time.time(),
    }
    with _locked_state(repo_root) as st:
        q = st.setdefault("dispatch_queue", {}).setdefault(sk, [])
        q.append(entry)
        q_len = len(q)
    return {"ok": True, "mode": "queued", "queued": True, "queue_len": q_len}


def combine_queued_prompts(items: list[dict[str, Any]], extra_prompt: str | None = None) -> str:
    """Combine queued prompts (and optional trailing prompt) in strict FIFO order."""
    prompts = [
        str(it.get("prompt") or "").strip()
        for it in items
        if isinstance(it, dict) and str(it.get("prompt") or "").strip()
    ]
    if extra_prompt and str(extra_prompt).strip():
        prompts.append(str(extra_prompt).strip())
    if not prompts:
        return ""
    if len(prompts) == 1:
        return prompts[0]
    parts = [f"### Queued Request {idx}/{len(prompts)}\n{body}" for idx, body in enumerate(prompts, 1)]
    return (
        f"Munchkin queued {len(prompts)} request(s) while you were busy — handle each in order:\n\n"
        + "\n\n---\n\n".join(parts)
    )


def pop_dispatch_queue(repo_root: Path, agent: str, convo_id: str) -> list[dict[str, Any]]:
    """Atomically pop all queued prompts for `(agent, convo_id)`."""
    if not is_initialized(repo_root):
        return []
    sk = session_key(agent, convo_id)
    with _locked_state(repo_root) as st:
        dq = st.get("dispatch_queue")
        if not isinstance(dq, dict):
            return []
        items = dq.pop(sk, [])
        return list(items) if isinstance(items, list) else []


def prepend_dispatch_queue(repo_root: Path, agent: str, convo_id: str, items: list[dict[str, Any]]) -> None:
    """Re-prepend queued prompts to the front of `(agent, convo_id)`'s queue after a failed flush."""
    if not items or not is_initialized(repo_root):
        return
    sk = session_key(agent, convo_id)
    with _locked_state(repo_root) as st:
        dq = st.setdefault("dispatch_queue", {})
        cur = dq.get(sk)
        dq[sk] = list(items) + (list(cur) if isinstance(cur, list) else [])


def has_queued_dispatches(st: dict[str, Any], agent: str, convo_id: str) -> bool:
    """Return True when `(agent, convo_id)` has queued outbound dispatches waiting."""
    q = (st.get("dispatch_queue") or {}).get(session_key(agent, convo_id))
    return isinstance(q, list) and len(q) > 0


def mark_session_running(repo_root: Path, agent: str, convo_id: str, *, run_state: str = "running") -> None:
    """Update existing session's `run_state` and `updated_at` immediately upon dispatch."""
    if not is_initialized(repo_root):
        return
    sk = session_key(agent, convo_id)
    with _locked_state(repo_root) as st:
        sess = (st.get("sessions") or {}).get(sk)
        if isinstance(sess, dict):
            sess["run_state"] = run_state
            sess["updated_at"] = time.time()


def status_summary(repo_root: Path, *, full: bool = False) -> dict[str, Any]:
    if not is_initialized(repo_root):
        return {"ok": True, "initialized": False}
    with _locked_state(repo_root) as locked_st:
        records = scan_issues(repo_root)
        _reconcile_state_dict(repo_root, locked_st, records=records)
        st = dict(locked_st)
        paused_sessions = list(locked_st.get("paused_sessions", []))
        sessions_raw = [dict(s) for s in locked_st.get("sessions", {}).values() if isinstance(s, dict)]
        pending_updates = dict(locked_st.get("pending_updates", {}))
        pending_replies = dict(locked_st.get("pending_replies", {}))
        queued_dispatches = {
            str(k): len(v)
            for k, v in (locked_st.get("dispatch_queue") or {}).items()
            if isinstance(v, list) and v
        }

    counts = {b: 0 for b in BUCKETS}
    for rec in records:
        counts[rec.bucket] = counts.get(rec.bucket, 0) + 1
    issues_out = [
        {**r.detail_dict(), "history": read_history(repo_root, r.id)} if full else r.summary_dict()
        for r in records
    ]
    sessions = sorted(
        sessions_raw,
        key=lambda s: (-float(s.get("updated_at", 0.0) or 0.0), str(s.get("agent", "")), str(s.get("convo_id", ""))),
    )
    return {
        "ok": True,
        "initialized": True,
        "paused": bool(st.get("paused", False)),
        "paused_sessions": paused_sessions,
        "next_issue_id": int(st.get("next_issue_id", 0)),
        "counts": counts,
        "sessions": sessions,
        "pending_updates": pending_updates,
        "pending_replies": pending_replies,
        "queued_dispatches": queued_dispatches,
        "queued_count": sum(queued_dispatches.values()),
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
    iid = _parse_int_id(issue_id)
    clean_msg = str(message or "").strip()
    if not clean_msg:
        raise MunchkinError("Message must not be empty.")

    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        rec = get_issue(repo_root, iid)
        pf = preflight_fn(repo_root, rec.agent, rec.convo_id, st)
        if not pf.get("ok"):
            return {
                "ok": False,
                "rolled_back": True,
                "issue_id": iid,
                "agent": rec.agent,
                "convo_id": rec.convo_id,
                "error": pf.get("error", "Preflight failed"),
            }
        cpath = consult_path(repo_root, iid)
        cpath_existed = cpath.is_file()
        prev_size = cpath.stat().st_size if cpath_existed else 0
        had_pending = str(rec.id) in (st.get("pending_replies") or {})
        append_history(repo_root, iid, "user", clean_msg, role="user")
        expected_size = cpath.stat().st_size if cpath.is_file() else 0
        st.setdefault("pending_replies", {})[str(rec.id)] = True
        st.setdefault("stop_retries", {}).pop(session_key(rec.agent, rec.convo_id), None)

    if rec.bucket == "staged":
        chat_action = (
            f"For Q&A/discussion, log your concise reply via munchkin_log_reply(issue_id={rec.id}, message=...). "
            f"If the user asked for code changes, implement them and call munchkin_update_staging(issue_id={rec.id}, staging=..., files_touched=[...]) instead."
        )
    else:
        chat_action = (
            f"This issue is in {rec.bucket}/ — do NOT edit project files for it; "
            f"reply concisely and log via munchkin_log_reply(issue_id={rec.id}, message=...)."
        )
    prompt = (
        f"Munchkin message regarding Issue #{rec.id} ({rec.data.get('title') or ''}, bucket: {rec.bucket}):\n\n"
        f"{clean_msg}\n\n"
        f"Call munchkin_get_issue(issue_id={rec.id}) first if you need full spec or history. {chat_action}"
    )
    try:
        res = dispatch_fn(repo_root, rec.agent, rec.convo_id, prompt, pf, [rec])
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    rolled_back = False
    if not res.get("ok"):
        with _locked_state(repo_root) as st:
            if cpath.is_file() and cpath.stat().st_size == expected_size:
                if cpath_existed:
                    with cpath.open("rb+") as fh:
                        fh.truncate(prev_size)
                else:
                    cpath.unlink(missing_ok=True)
                rolled_back = True
            if not had_pending:
                st.get("pending_replies", {}).pop(str(rec.id), None)
    return {
        "ok": bool(res.get("ok")),
        "rolled_back": rolled_back,
        "issue_id": iid,
        "agent": rec.agent,
        "convo_id": rec.convo_id,
        "history": read_history(repo_root, iid),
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
    iid = _parse_int_id(issue_id)
    clean_msg = str(message or "").strip()
    if not clean_msg:
        raise MunchkinError("Reply message must not be empty.")
    with _locked_state(repo_root) as st:
        get_issue(repo_root, iid)
        if user_message and str(user_message).strip():
            append_history(repo_root, iid, "user", str(user_message).strip(), role="user")
        append_history(repo_root, iid, f"{agent} ({convo_id[:8]})", clean_msg, role="agent")
        st.get("pending_replies", {}).pop(str(iid), None)
        st.get("stop_retries", {}).pop(session_key(agent, convo_id), None)
    return {
        "ok": True,
        "issue_id": iid,
        "history_file": str(consult_path(repo_root, iid)),
        "history": read_history(repo_root, iid),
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
    clean_agent = _validate_id_segment(agent, "agent")
    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        resolved_convo = resolve_convo_id(repo_root, clean_agent, convo_id, allow_new=False, state=st)
        pf = preflight_fn(repo_root, clean_agent, resolved_convo, st)
        if not pf.get("ok"):
            return {"ok": False, "agent": clean_agent, "convo_id": resolved_convo, "error": pf.get("error", "Preflight failed")}
        p_map = st.setdefault("pending_issue_prompts", {})
        sk = session_key(clean_agent, resolved_convo)
        had_prev = sk in p_map
        prev_prompt = p_map.get(sk)
        p_map[sk] = clean_msg

    prompt = (
        f"Munchkin new issue request from user:\n\n{clean_msg}\n\n"
        "First check relevant code/symbols (and munchkin_get_intent() if policy choices apply; do not guess). "
        "Then spec the issue via munchkin_create_issue (crisp title, concrete issue_summary with root cause & files/symbols, "
        "actionable proposed_fix, and user_message). Do not edit project files until staged."
    )
    try:
        res = dispatch_fn(repo_root, clean_agent, resolved_convo, prompt, pf, [])
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    if not res.get("ok"):
        with _locked_state(repo_root) as st:
            pm = st.get("pending_issue_prompts") or {}
            if pm.get(sk) == clean_msg:
                if had_prev:
                    pm[sk] = prev_prompt
                else:
                    pm.pop(sk, None)
    return {"ok": bool(res.get("ok")), "agent": clean_agent, "convo_id": resolved_convo, **res}


# ── Intent corpus & adaptive yes/no interrogation ────────────────────────────

_ACTIVE_INTERROGATE_STATUSES = frozenset({"awaiting_agent", "awaiting_user", "closing"})


def read_intent_corpus(repo_root: Path) -> dict[str, Any]:
    """Read `.munchkin/intent.yaml` (returning empty default structure if absent)."""
    ipath = intent_path(repo_root)
    if not ipath.is_file():
        return {"next_intent_id": 1, "entries": []}
    return loads_intent_yaml(ipath.read_text(encoding="utf-8"))


def get_intent_corpus(repo_root: Path) -> dict[str, Any]:
    """Return active repo intent corpus metadata and entries."""
    if not is_initialized(repo_root):
        raise MunchkinError("Munchkin is not initialized in this repo. Run :MunchkinInit first.")
    corpus = read_intent_corpus(repo_root)
    return {
        "ok": True,
        "intent_file": str(intent_path(repo_root)),
        "intent_log": str(intent_log_path(repo_root)),
        "next_intent_id": corpus["next_intent_id"],
        "entries": corpus["entries"],
    }


def _find_active_interrogation(
    interrogations: dict[str, Any],
    *,
    scope: str | None = None,
    issue_id: int | None = None,
    agent: str | None = None,
    convo_id: str | None = None,
) -> dict[str, Any] | None:
    matches: list[dict[str, Any]] = []
    for s in interrogations.values():
        if not isinstance(s, dict) or s.get("status") not in _ACTIVE_INTERROGATE_STATUSES:
            continue
        if scope is not None and s.get("scope") != scope:
            continue
        if issue_id is not None and s.get("issue_id") != int(issue_id):
            continue
        if agent is not None and s.get("agent") != agent:
            continue
        if convo_id is not None and s.get("convo_id") != convo_id:
            continue
        matches.append(s)
    if not matches:
        return None
    matches.sort(key=lambda s: float(s.get("updated_at", 0.0) or 0.0), reverse=True)
    return dict(matches[0])


def get_interrogate_status(
    repo_root: Path,
    *,
    session_id: str | None = None,
    issue_id: int | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    """Return current interrogation state, active sessions, and intent entries."""
    if not is_initialized(repo_root):
        return {"ok": True, "initialized": False}
    st = read_state(repo_root)
    corpus = read_intent_corpus(repo_root)
    interrogations = st.get("interrogations", {})

    if session_id:
        sess = interrogations.get(session_id)
        if not isinstance(sess, dict):
            raise MunchkinError(f"Unknown interrogation session '{session_id}'.")
        selected: dict[str, Any] | None = dict(sess)
    else:
        eff_scope = "issue" if issue_id is not None else scope
        selected = _find_active_interrogation(interrogations, scope=eff_scope, issue_id=issue_id)

    active = [
        dict(s)
        for s in interrogations.values()
        if isinstance(s, dict) and s.get("status") in _ACTIVE_INTERROGATE_STATUSES
    ]
    active.sort(key=lambda s: float(s.get("updated_at", 0.0) or 0.0), reverse=True)
    return {
        "ok": True,
        "initialized": True,
        "session": selected,
        "repo_session": _find_active_interrogation(interrogations, scope="repo"),
        "active_sessions": active,
        "intent_entries": corpus["entries"],
    }


def _interrogate_prompt_initial(
    sid: str,
    scope: str,
    issue_rec: IssueRecord | None,
    intent_entries: list[dict[str, Any]],
    focus_context: dict[str, Any] | None = None,
) -> str:
    n_intents = len(intent_entries)
    intent_step = (
        f"read active repo intent ({n_intents} entries) via munchkin_get_intent()"
        if n_intents > 0
        else "note .munchkin/intent.yaml is EMPTY (0 entries; skip munchkin_get_intent())"
    )
    q_rules = (
        "Question craft:\n"
        "- Never ask what code, docs/tests, issue history, or intent.yaml already answer.\n"
        "- ONE atomic, single-axis YES/NO proposition at a time (1-2 sentences; NO 'A or B?' or compound 'A and B?'; state a positive default so YES confirms and NO rejects).\n"
        "- Binary-search highest-leverage ambiguities first; adapt to user NOTE answers (never re-ask what a note answered); stop early once clear — never pad to the cap.\n"
        "- End your turn silently (no chat recap) after each munchkin_interrogate_ask call."
    )
    obsolete_rule = (
        f"Obsolete-intent audit: check the {n_intents} existing intent entries against current code. For any contradicted, dead, or redundant entry #k, "
        f"ask ONE dedicated confirmation via munchkin_interrogate_ask(session_id='{sid}', question='...', obsolete_intent_id=k) phrased so YES = discard #k and NO = keep #k.\n"
        if n_intents > 0
        else ""
    )

    if scope == "issue" and issue_rec is not None:
        title = str(issue_rec.data.get("title") or "")
        staging_clause = ", staging" if issue_rec.bucket == "staged" else ""
        staging_note = (
            "include staging only if it changed"
            if issue_rec.bucket == "staged"
            else "do NOT pass staging (issue is not in staged/)"
        )
        return (
            f"Munchkin issue interrogation [{sid}] for Issue #{issue_rec.id} ({title}, bucket: {issue_rec.bucket}):\n\n"
            f"Goal: resolve ambiguity with high-signal YES/NO questions (max {MAX_INTERROGATE_QUESTIONS}; stop early once clear).\n"
            f"First inspect Issue #{issue_rec.id} via munchkin_get_issue(issue_id={issue_rec.id}), read relevant project code, and {intent_step}.\n"
            f"{q_rules}\n"
            f"{obsolete_rule}"
            "Protocol:\n"
            f"1. Call munchkin_interrogate_ask(session_id='{sid}', question='...') and END YOUR TURN.\n"
            f"2. When clear, call munchkin_interrogate_finish(session_id='{sid}', summary='...', ...) with a 1-3 sentence summary. "
            f"Only pass issue_summary/proposed_fix{staging_clause} that actually need tightening ({staging_note}; each provided field replaces the full YAML field — preserve kept details, omit unchanged fields)."
        )

    focus_block = ""
    if focus_context and focus_context.get("path"):
        fp = focus_context["path"]
        sc = focus_context.get("intent_score")
        sc_str = f"{sc}%" if sc is not None else "unassessed"
        gaps = focus_context.get("intent_gaps") or []
        gap_lines = "\n".join(f"  - {g}" for g in gaps[:8])
        gap_section = f"\nIdentified intent gaps to resolve first:\n{gap_lines}\n" if gap_lines else ""
        focus_block = (
            f"\nFocused target from :MunchkinAssess: '{fp}' (intent clarity: {sc_str}).\n"
            f"Read '{fp}' first, resolve its ambiguities first, and stop once settled.\n"
            f"{gap_section}"
        )
    return (
        f"Munchkin repo-wide interrogation [{sid}] (codebase scope):{focus_block}\n\n"
        f"Goal: settle architectural & behavioral intent across the repo with high-signal YES/NO questions (max {MAX_INTERROGATE_QUESTIONS}; stop early once clear).\n"
        f"First inspect relevant codebase files and {intent_step}.\n"
        f"{q_rules}\n"
        f"{obsolete_rule}"
        "Protocol:\n"
        f"1. Call munchkin_interrogate_ask(session_id='{sid}', question='...') and END YOUR TURN.\n"
        f"2. When clear, call munchkin_interrogate_finish(session_id='{sid}', summary='...', add_intents=[...], update_intents=[...], discard_intents=[...]): "
        "write 1-3 sentence summary plus atomic, timeless normative statements with short lowercase topic slugs (prefer update_intents over duplicates; no Q&A copy; discard_intents requires YES via obsolete_intent_id)."
    )


def start_interrogation(
    repo_root: Path,
    *,
    issue_id: int | None = None,
    agent: str | None = None,
    convo_id: str | None = None,
    focus_path: str | None = None,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Start or reattach to an adaptive yes/no interrogation session."""
    issue_rec: IssueRecord | None = None
    norm_focus: str | None = None
    focus_context: dict[str, Any] | None = None
    if focus_path and issue_id is None:
        norm_focus, _ = _norm_rel_target(repo_root, focus_path)
        with suppress(MunchkinError):
            view = get_assess_view(repo_root, target=norm_focus)
            focus_context = view.get("target_eval")

    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        corpus = read_intent_corpus(repo_root)
        if issue_id is not None:
            issue_rec = get_issue(repo_root, int(issue_id))
            scope = "issue"
            target_agent = issue_rec.agent
            target_convo = issue_rec.convo_id
            issue_title = str(issue_rec.data.get("title") or "")
            eff_iid: int | None = issue_rec.id
        else:
            if not agent or not convo_id:
                raise MunchkinError("Repo-wide interrogation requires agent and convo_id.")
            scope = "repo"
            target_agent = str(agent)
            target_convo = resolve_convo_id(repo_root, target_agent, str(convo_id), allow_new=False, state=st)
            issue_title = ""
            eff_iid = None

        interrogations = st.setdefault("interrogations", {})
        existing = _find_active_interrogation(
            interrogations,
            scope=scope,
            issue_id=eff_iid,
            agent=target_agent,
            convo_id=target_convo,
        )
        if existing is not None and not norm_focus:
            return {
                "ok": True,
                "reattached": True,
                "session": existing,
                "intent_entries": corpus["entries"],
            }

        pf = preflight_fn(repo_root, target_agent, target_convo, st)
        if not pf.get("ok"):
            raise MunchkinError(pf.get("error", "Preflight failed for interrogation target."))

        nid = int(st.get("next_interrogate_id", 1))
        st["next_interrogate_id"] = nid + 1
        sid = f"int-{nid}"
        now = time.time()
        sess: dict[str, Any] = {
            "session_id": sid,
            "scope": scope,
            "issue_id": eff_iid,
            "issue_title": issue_title,
            "focus_path": norm_focus,
            "agent": target_agent,
            "convo_id": target_convo,
            "status": "awaiting_agent",
            "max_questions": MAX_INTERROGATE_QUESTIONS,
            "questions": [],
            "confirmed_discards": [],
            "summary": "",
            "result": None,
            "created_at": now,
            "updated_at": now,
        }
        interrogations[sid] = sess
        st.setdefault("stop_retries", {}).pop(session_key(target_agent, target_convo), None)

    prompt = _interrogate_prompt_initial(sid, scope, issue_rec, corpus["entries"], focus_context=focus_context)
    recs = [issue_rec] if issue_rec is not None else []
    try:
        res = dispatch_fn(repo_root, target_agent, target_convo, prompt, pf, recs)
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    if not res.get("ok"):
        with _locked_state(repo_root) as st:
            s_cur = st.get("interrogations", {}).get(sid)
            if (
                isinstance(s_cur, dict)
                and s_cur.get("status") == "awaiting_agent"
                and not (s_cur.get("questions") or [])
                and s_cur.get("updated_at") == now
            ):
                st.get("interrogations", {}).pop(sid, None)
        raise MunchkinError(str(res.get("error") or "Failed to dispatch interrogation prompt."))

    latest_sess = read_state(repo_root).get("interrogations", {}).get(sid, sess)
    return {
        "ok": True,
        "reattached": False,
        "session": latest_sess,
        "intent_entries": corpus["entries"],
        **res,
    }


def interrogate_ask(
    repo_root: Path,
    *,
    session_id: str,
    question: str,
    obsolete_intent_id: int | None = None,
    agent: str | None = None,
    convo_id: str | None = None,
) -> dict[str, Any]:
    """MCP handler: agent poses the next yes/no question (hard cap MAX_INTERROGATE_QUESTIONS)."""
    del agent, convo_id
    clean_q = str(question or "").strip()
    if not clean_q:
        raise MunchkinError("Question must not be empty.")
    obs_id = _parse_int_id(obsolete_intent_id, "obsolete_intent_id") if obsolete_intent_id is not None else None

    cap_msg: str | None = None
    with _locked_state(repo_root) as st:
        sess = st.get("interrogations", {}).get(session_id)
        if not isinstance(sess, dict):
            raise MunchkinError(f"Unknown interrogation session '{session_id}'.")
        status = sess.get("status")
        if status in {"done", "aborted"}:
            raise MunchkinError(f"Interrogation '{session_id}' is already {status}.")
        if status == "closing":
            raise MunchkinError(
                f"Interrogation '{session_id}' is closing; do not ask more questions. Call munchkin_interrogate_finish now."
            )
        questions = sess.setdefault("questions", [])
        if status == "awaiting_user":
            raise MunchkinError(
                f"Interrogation '{session_id}' is already awaiting user's answer to Q{len(questions)}."
            )
        max_q = int(sess.get("max_questions", MAX_INTERROGATE_QUESTIONS))
        if len(questions) >= max_q:
            sess["status"] = "closing"
            sess["updated_at"] = time.time()
            cap_msg = f"Interrogation '{session_id}' reached the {max_q}-question hard cap. Call munchkin_interrogate_finish now."
        else:
            if obs_id is not None:
                active_ids = {int(e["id"]) for e in read_intent_corpus(repo_root)["entries"]}
                if obs_id not in active_ids:
                    raise MunchkinError(f"Intent entry #{obs_id} is not in active .munchkin/intent.yaml.")

            q_idx = len(questions) + 1
            now = time.time()
            questions.append({
                "index": q_idx,
                "question": clean_q,
                "obsolete_intent_id": obs_id,
                "answer": None,
                "note": "",
                "asked_at": time.strftime("%Y-%m-%d %H:%M"),
                "answered_at": None,
            })
            sess["status"] = "awaiting_user"
            sess["updated_at"] = now
            st.setdefault("stop_retries", {}).pop(session_key(sess["agent"], sess["convo_id"]), None)

    if cap_msg is not None:
        raise MunchkinError(cap_msg)

    out: dict[str, Any] = {
        "ok": True,
        "q_index": q_idx,
        "remaining": max_q - q_idx,
        "next_step": "End your turn silently (no chat recap); wait for user.",
    }
    if obs_id is not None:
        out["obsolete_intent_id"] = obs_id
    return out


def _wrapup_prompt(
    sess: dict[str, Any],
    reason: str,
    issue_rec: IssueRecord | None = None,
) -> str:
    sid = sess["session_id"]
    confirmed = [int(i) for i in (sess.get("confirmed_discards") or [])]
    if confirmed:
        c_list = ", ".join(f"#{i}" for i in confirmed)
        discard_hint = f"Confirmed discards for discard_intents: {c_list}."
    else:
        discard_hint = "No obsolete intents were confirmed YES — leave discard_intents empty."

    if sess.get("scope") == "issue" and sess.get("issue_id") is not None:
        bucket = issue_rec.bucket if issue_rec is not None else "issues"
        fields_hint = (
            "issue_summary/proposed_fix/staging"
            if bucket == "staged"
            else "issue_summary/proposed_fix (do NOT pass staging)"
        )
        return (
            f"{reason}\n\n"
            f"Do NOT ask more questions. Call munchkin_interrogate_finish(session_id='{sid}', summary='...', ...) now. "
            f"Only pass {fields_hint} if changed (replaces full YAML field; omit unchanged). {discard_hint}"
        )
    return (
        f"{reason}\n\n"
        f"Do NOT ask more questions. Call munchkin_interrogate_finish(session_id='{sid}', summary='...', ...) now. "
        f"Use atomic, timeless normative statements with short lowercase topic slugs (prefer update_intents over duplicates). {discard_hint}"
    )


def answer_interrogation(
    repo_root: Path,
    *,
    session_id: str,
    answer: str,
    note: str = "",
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
) -> dict[str, Any]:
    """Record the user's y/n/note answer and kick the interrogating agent for next step."""
    ans = str(answer or "").strip().lower()
    if ans not in {"yes", "no", "note"}:
        raise MunchkinError("Answer must be 'yes', 'no', or 'note'.")
    clean_note = str(note or "").strip()
    if ans == "note" and not clean_note:
        raise MunchkinError("Clarification note must not be empty.")

    issue_rec: IssueRecord | None = None
    with _locked_state(repo_root) as st:
        sess = st.get("interrogations", {}).get(session_id)
        if not isinstance(sess, dict):
            raise MunchkinError(f"Unknown interrogation session '{session_id}'.")
        if sess.get("status") != "awaiting_user":
            raise MunchkinError(f"Interrogation '{session_id}' is not waiting for a user answer (status={sess.get('status')}).")
        questions = sess.get("questions") or []
        if not questions or questions[-1].get("answer") is not None:
            raise MunchkinError(f"Interrogation '{session_id}' has no pending question.")

        target_agent = str(sess["agent"])
        target_convo = str(sess["convo_id"])
        pf = preflight_fn(repo_root, target_agent, target_convo, st)
        if not pf.get("ok"):
            raise MunchkinError(pf.get("error", "Preflight failed for interrogation target."))

        if sess.get("scope") == "issue" and sess.get("issue_id") is not None:
            with suppress(MunchkinError):
                issue_rec = get_issue(repo_root, int(sess["issue_id"]))

        last_q = questions[-1]
        prev_q = dict(last_q)
        prev_discards = list(sess.get("confirmed_discards") or [])
        prev_status = str(sess["status"])
        prev_updated = sess.get("updated_at")

        last_q["answer"] = ans
        last_q["note"] = clean_note
        last_q["answered_at"] = time.strftime("%Y-%m-%d %H:%M")

        obs_id = last_q.get("obsolete_intent_id")
        if obs_id is not None and ans == "yes":
            confirmed = sess.setdefault("confirmed_discards", [])
            if int(obs_id) not in confirmed:
                confirmed.append(int(obs_id))

        max_q = int(sess.get("max_questions", MAX_INTERROGATE_QUESTIONS))
        q_idx = int(last_q.get("index", len(questions)))
        reached_cap = len(questions) >= max_q
        sess["status"] = "closing" if reached_cap else "awaiting_agent"
        sess["updated_at"] = time.time()
        st.setdefault("stop_retries", {}).pop(session_key(target_agent, target_convo), None)
        snap_sess = dict(sess)

    ans_label = "YES" if ans == "yes" else ("NO" if ans == "no" else "NOTE")
    answer_line = f"Q{q_idx}/{max_q}: {ans_label}"
    if clean_note:
        answer_line += f" — {clean_note}"

    hints: list[str] = []
    if obs_id is not None:
        if ans == "yes":
            hints.append(f"Intent #{obs_id} confirmed for discard.")
        elif ans == "no":
            hints.append(f"Intent #{obs_id} kept (do NOT pass to discard_intents).")
        else:
            hints.append(
                f"Intent #{obs_id} NOT confirmed for discard (only YES unlocks discard_intents; use update_intents or ask a dedicated discard yes/no)."
            )
    if ans == "note":
        hints.append("Incorporate this NOTE directly (do not re-ask what it answered).")

    hint_str = " ".join(hints)
    if reached_cap:
        reason_hdr = f"[{session_id}] {answer_line}" + (f"\n{hint_str}" if hint_str else "") + f"\nHard cap of {max_q} reached."
        prompt = _wrapup_prompt(snap_sess, reason_hdr, issue_rec=issue_rec)
    else:
        rem = max_q - q_idx
        hint_line = f"{hint_str}\n" if hint_str else ""
        prompt = (
            f"[{session_id}] {answer_line}\n"
            f"{hint_line}"
            f"Next ({rem} left; finish now if clear): call munchkin_interrogate_ask(session_id='{session_id}', ...) or munchkin_interrogate_finish(session_id='{session_id}', ...)."
        )

    recs = [issue_rec] if issue_rec is not None else []
    snap_status = snap_sess.get("status")
    snap_updated = snap_sess.get("updated_at")
    try:
        res = dispatch_fn(repo_root, target_agent, target_convo, prompt, pf, recs)
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    if not res.get("ok"):
        with _locked_state(repo_root) as st:
            s_cur = st.get("interrogations", {}).get(session_id)
            if (
                isinstance(s_cur, dict)
                and s_cur.get("questions")
                and s_cur.get("status") == snap_status
                and s_cur.get("updated_at") == snap_updated
            ):
                s_cur["questions"][-1] = prev_q
                s_cur["confirmed_discards"] = prev_discards
                s_cur["status"] = prev_status
                s_cur["updated_at"] = prev_updated
        raise MunchkinError(str(res.get("error") or "Failed to dispatch answer to agent."))

    latest_sess = read_state(repo_root).get("interrogations", {}).get(session_id, snap_sess)
    return {
        "ok": True,
        "session": latest_sess,
        "intent_entries": read_intent_corpus(repo_root)["entries"],
        **res,
    }


def stop_interrogation(
    repo_root: Path,
    *,
    session_id: str,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
    force: bool = False,
) -> dict[str, Any]:
    """Stop an active interrogation early; aborts immediately if 0 answered or `force=True`, else kicks wrap-up."""
    issue_rec: IssueRecord | None = None
    with _locked_state(repo_root) as st:
        sess = st.get("interrogations", {}).get(session_id)
        if not isinstance(sess, dict):
            raise MunchkinError(f"Unknown interrogation session '{session_id}'.")
        status = sess.get("status")
        if status in {"done", "aborted"}:
            return {"ok": True, "session": dict(sess), "intent_entries": read_intent_corpus(repo_root)["entries"]}

        questions = sess.setdefault("questions", [])
        popped_unanswered = None
        if questions and questions[-1].get("answer") is None:
            popped_unanswered = questions.pop()
        answered_count = sum(1 for q in questions if q.get("answer") is not None)

        if force or answered_count == 0:
            sess["status"] = "aborted"
            sess["summary"] = "Force-stopped by user." if force else "Stopped before any questions were answered."
            sess["updated_at"] = time.time()
            st.setdefault("stop_retries", {}).pop(session_key(sess["agent"], sess["convo_id"]), None)
            return {
                "ok": True,
                "aborted": True,
                "session": dict(sess),
                "intent_entries": read_intent_corpus(repo_root)["entries"],
            }

        target_agent = str(sess["agent"])
        target_convo = str(sess["convo_id"])
        if status == "closing":
            return {
                "ok": True,
                "closing": True,
                "session": dict(sess),
                "intent_entries": read_intent_corpus(repo_root)["entries"],
            }

        pf = preflight_fn(repo_root, target_agent, target_convo, st)
        if not pf.get("ok"):
            if popped_unanswered is not None:
                questions.append(popped_unanswered)
            raise MunchkinError(pf.get("error", "Preflight failed for interrogation wrap-up."))

        if sess.get("scope") == "issue" and sess.get("issue_id") is not None:
            with suppress(MunchkinError):
                issue_rec = get_issue(repo_root, int(sess["issue_id"]))

        prev_status = str(status)
        prev_updated = sess.get("updated_at")
        sess["status"] = "closing"
        snap_updated = time.time()
        sess["updated_at"] = snap_updated
        st.setdefault("stop_retries", {}).pop(session_key(target_agent, target_convo), None)
        snap_sess = dict(sess)

    prompt = _wrapup_prompt(
        snap_sess,
        f"Munchkin interrogation [{session_id}] — User ended the interrogation early after {answered_count} answered question(s).",
        issue_rec=issue_rec,
    )
    recs = [issue_rec] if issue_rec is not None else []
    try:
        res = dispatch_fn(repo_root, target_agent, target_convo, prompt, pf, recs)
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    if not res.get("ok"):
        with _locked_state(repo_root) as st:
            s_cur = st.get("interrogations", {}).get(session_id)
            if isinstance(s_cur, dict) and s_cur.get("status") == "closing" and s_cur.get("updated_at") == snap_updated:
                if popped_unanswered is not None:
                    s_cur.setdefault("questions", []).append(popped_unanswered)
                s_cur["status"] = prev_status
                s_cur["updated_at"] = prev_updated
        raise MunchkinError(str(res.get("error") or "Failed to dispatch wrap-up to agent."))

    latest_sess = read_state(repo_root).get("interrogations", {}).get(session_id, snap_sess)
    return {
        "ok": True,
        "closing": True,
        "session": latest_sess,
        "intent_entries": read_intent_corpus(repo_root)["entries"],
        **res,
    }


def _format_interrogate_log(
    sess: dict[str, Any],
    clean_summary: str,
    added: list[dict[str, Any]],
    updated: list[dict[str, Any]],
    discarded: list[dict[str, Any]],
) -> str:
    lines = [f"Interrogation [{sess['session_id']}] ({sess['agent']}/{str(sess['convo_id'])[:8]}):"]
    for q in sess.get("questions") or []:
        if q.get("answer") is None:
            continue
        ans = str(q["answer"]).upper()
        obs_tag = f" [confirm obsolete intent #{q['obsolete_intent_id']}]" if q.get("obsolete_intent_id") is not None else ""
        lines.append(f"Q{q['index']}{obs_tag}: {q['question']}")
        ans_line = f"A{q['index']}: {ans}"
        if q.get("note"):
            ans_line += f" — {q['note']}"
        lines.append(ans_line)
    lines.append(f"Summary: {clean_summary}")
    for e in added:
        lines.append(f"+ Intent #{e['id']} [{e['topic']}]: {e['statement']}")
    for e in updated:
        lines.append(f"~ Updated Intent #{e['id']} [{e['topic']}]: {e['statement']}")
    for d in discarded:
        reason = f" ({d['reason']})" if d.get("reason") else ""
        lines.append(f"- Discarded Intent #{d['id']}{reason}")
    return "\n".join(lines)


def interrogate_finish(
    repo_root: Path,
    *,
    session_id: str,
    summary: str,
    add_intents: list[dict[str, Any]] | None = None,
    update_intents: list[dict[str, Any]] | None = None,
    discard_intents: list[Any] | None = None,
    issue_summary: str | None = None,
    proposed_fix: str | None = None,
    staging: str | None = None,
    agent: str | None = None,
    convo_id: str | None = None,
) -> dict[str, Any]:
    """MCP handler: persist interrogation results to intent corpus or issue convo+YAML."""
    del agent, convo_id
    clean_summary = str(summary or "").strip()
    if not clean_summary:
        raise MunchkinError("Summary must not be empty.")

    norm_discards: list[dict[str, Any]] = []
    for item in discard_intents or []:
        if isinstance(item, dict):
            if "id" not in item:
                raise MunchkinError("Each discard_intents entry must include 'id'.")
            norm_discards.append({"id": int(item["id"]), "reason": str(item.get("reason") or "").strip()})
        else:
            norm_discards.append({"id": int(item), "reason": ""})

    norm_updates: list[dict[str, Any]] = []
    for item in update_intents or []:
        if not isinstance(item, dict) or "id" not in item or not str(item.get("statement") or "").strip():
            raise MunchkinError("Each update_intents entry must include 'id' and non-empty 'statement'.")
        norm_updates.append({
            "id": int(item["id"]),
            "topic": str(item.get("topic") or "").strip(),
            "statement": str(item["statement"]).strip(),
        })

    norm_adds: list[dict[str, Any]] = []
    for item in add_intents or []:
        if not isinstance(item, dict) or not str(item.get("statement") or "").strip():
            raise MunchkinError("Each add_intents entry must include non-empty 'statement'.")
        norm_adds.append({
            "topic": str(item.get("topic") or "general").strip() or "general",
            "statement": str(item["statement"]).strip(),
        })

    added_out: list[dict[str, Any]] = []
    updated_out: list[dict[str, Any]] = []
    discarded_out: list[dict[str, Any]] = []
    updated_issue: dict[str, Any] | None = None

    with _locked_state(repo_root) as st:
        sess = st.get("interrogations", {}).get(session_id)
        if not isinstance(sess, dict):
            raise MunchkinError(f"Unknown interrogation session '{session_id}'.")
        if sess.get("status") in {"done", "aborted"}:
            raise MunchkinError(f"Interrogation '{session_id}' is already {sess.get('status')}.")

        confirmed = {int(i) for i in (sess.get("confirmed_discards") or [])}
        for d in norm_discards:
            if d["id"] not in confirmed:
                did = d["id"]
                raise MunchkinError(
                    f"Cannot discard intent #{did} without explicit user 'yes' confirmation via "
                    f"munchkin_interrogate_ask(obsolete_intent_id={did})."
                )

        questions = sess.setdefault("questions", [])
        if questions and questions[-1].get("answer") is None:
            questions.pop()

        now_str = time.strftime("%Y-%m-%d %H:%M")
        src_convo = session_key(str(sess["agent"]), str(sess["convo_id"]))
        mutate_corpus = sess.get("scope") == "repo" or bool(norm_discards or norm_updates or norm_adds)
        if mutate_corpus:
            corpus = read_intent_corpus(repo_root)
            by_id = {int(e["id"]): dict(e) for e in corpus["entries"]}
            for d in norm_discards:
                if d["id"] not in by_id:
                    raise MunchkinError(f"Cannot discard unknown or inactive intent #{d['id']}.")
                removed = by_id.pop(d["id"])
                discarded_out.append({"id": d["id"], "topic": removed.get("topic", ""), "reason": d["reason"]})
            for u in norm_updates:
                if u["id"] not in by_id:
                    raise MunchkinError(f"Cannot update unknown intent #{u['id']}.")
                ent = by_id[u["id"]]
                if u["topic"]:
                    ent["topic"] = u["topic"]
                ent["statement"] = u["statement"]
                ent["source_convo"] = src_convo
                ent["updated_at"] = now_str
                by_id[u["id"]] = ent
                updated_out.append(dict(ent))
            next_iid = int(corpus.get("next_intent_id", 1))
            for a in norm_adds:
                ent = {
                    "id": next_iid,
                    "topic": a["topic"],
                    "statement": a["statement"],
                    "source_convo": src_convo,
                    "updated_at": now_str,
                }
                by_id[next_iid] = ent
                added_out.append(dict(ent))
                next_iid += 1
            corpus["next_intent_id"] = next_iid
            corpus["entries"] = sorted(by_id.values(), key=lambda e: int(e["id"]))
            atomic_write_text(intent_path(repo_root), dumps_intent_yaml(corpus))

        log_text = _format_interrogate_log(sess, clean_summary, added_out, updated_out, discarded_out)
        if sess.get("scope") == "repo":
            _append_file_block(intent_log_path(repo_root), src_convo, log_text)
        elif sess.get("issue_id") is not None:
            iid = int(sess["issue_id"])
            rec = get_issue(repo_root, iid)
            append_history(repo_root, iid, f"{sess['agent']} ({str(sess['convo_id'])[:8]})", log_text, role="agent")
            new_data = dict(rec.data)
            changed_yaml = False
            if issue_summary is not None and str(issue_summary).strip():
                new_data["issue_summary"] = str(issue_summary).strip()
                changed_yaml = True
            if proposed_fix is not None and str(proposed_fix).strip():
                new_data["proposed_fix"] = str(proposed_fix).strip()
                changed_yaml = True
            if staging is not None and str(staging).strip() and rec.bucket == "staged":
                new_data["staging"] = str(staging).strip()
                changed_yaml = True
            if changed_yaml:
                atomic_write_text(rec.path, dumps_issue_yaml(new_data))
                rec.data = new_data
            updated_issue = rec.summary_dict()

        sess["status"] = "done"
        sess["summary"] = clean_summary
        sess["result"] = {
            "added": added_out,
            "updated": updated_out,
            "discarded": discarded_out,
            "issue_updated": updated_issue is not None,
        }
        sess["updated_at"] = time.time()
        st.setdefault("stop_retries", {}).pop(src_convo, None)

    out: dict[str, Any] = {
        "ok": True,
        "session_id": session_id,
        "status": "done",
        "scope": sess.get("scope"),
        "summary": clean_summary,
        "added": added_out,
        "updated": updated_out,
        "discarded": discarded_out,
    }
    if updated_issue is not None:
        out["issue"] = updated_issue
    return out


# ── Codebase/target health assessment (:MunchkinAssess) ─────────────────────

_ASSESS_SKIP_DIRS = frozenset({
    ".git", ".munchkin", ".agents", ".claude", "__pycache__", "node_modules",
    ".venv", "venv", "dist", "build", "vendor", ".next", ".nuxt", "target",
})
_ASSESS_SKIP_FILENAMES = frozenset({
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock",
    "Cargo.lock", "poetry.lock", "uv.lock", "Pipfile.lock", "Gemfile.lock",
    "composer.lock", "Podfile.lock", "Package.resolved", "go.sum", "flake.lock",
    ".DS_Store", ".mcp.json",
})
_ASSESS_SKIP_SUFFIXES = (".min.js", ".min.css", ".bundle.js", ".map", ".svg")


def _is_non_source_asset(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if any(p in _ASSESS_SKIP_DIRS for p in parts[:-1]):
        return True
    name = parts[-1]
    return name in _ASSESS_SKIP_FILENAMES or name.endswith(_ASSESS_SKIP_SUFFIXES)


def _sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _intent_corpus_hash(repo_root: Path) -> str:
    ip = intent_path(repo_root)
    return _sha256_file(ip) if ip.is_file() else ""


def _is_binary_file(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            chunk = fh.read(4096)
        return b"\x00" in chunk
    except OSError:
        return True


def _norm_rel_target(repo_root: Path, target: str | None) -> tuple[str, Path]:
    root = repo_root.resolve()
    raw = str(target or "").strip()
    if raw in {"", ".", "./"}:
        return ".", root
    cand = Path(raw)
    abs_p = (cand if cand.is_absolute() else (root / cand)).resolve()
    try:
        rel = abs_p.relative_to(root)
    except ValueError as exc:
        raise MunchkinError(f"Assessment target '{raw}' must be inside repo root.") from exc
    if not abs_p.exists():
        raise MunchkinError(f"Assessment target not found: '{raw}'.")
    rel_posix = rel.as_posix()
    return ("." if rel_posix == "." else rel_posix.strip("/")), abs_p


def _is_excluded_rel(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    return any(p in {".munchkin", ".agents", ".claude", ".git"} for p in parts)


def _list_repo_files(repo_root: Path, rel_target: str = ".") -> list[str]:
    root = repo_root.resolve()
    target_path = root if rel_target == "." else (root / rel_target)
    if target_path.is_symlink():
        return []
    if target_path.is_file():
        return [] if _is_excluded_rel(rel_target) or _is_binary_file(target_path) else [rel_target]

    rels: list[str] = []
    if (root / ".git").exists():
        cmd = ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"]
        if rel_target != ".":
            cmd.extend(["--", rel_target])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            for ln in proc.stdout.splitlines():
                p_str = ln.strip()
                if p_str.startswith("./"):
                    p_str = p_str[2:]
                if not p_str or _is_excluded_rel(p_str) or _is_non_source_asset(p_str):
                    continue
                fp = root / p_str
                if fp.is_symlink() or not fp.is_file() or _is_binary_file(fp):
                    continue
                try:
                    fp.resolve().relative_to(root)
                except ValueError:
                    continue
                rels.append(p_str)
            return sorted(set(rels))

    for dirpath, dirnames, filenames in os.walk(target_path, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _ASSESS_SKIP_DIRS)
        for fn in sorted(filenames):
            if fn == ".DS_Store":
                continue
            fp = Path(dirpath) / fn
            if fp.is_symlink() or not fp.is_file() or _is_binary_file(fp):
                continue
            try:
                rel = fp.resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            if not _is_excluded_rel(rel) and not _is_non_source_asset(rel):
                rels.append(rel)
    return sorted(set(rels))


def read_assessments(repo_root: Path) -> dict[str, Any]:
    ap = assess_path(repo_root)
    if not ap.is_file():
        return {"version": 1, "entries": {}, "ignored": []}
    try:
        data = json.loads(ap.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            raw_ig = data.get("ignored") or []
            ignored = sorted({str(p).strip("/") for p in raw_ig if isinstance(p, str) and str(p).strip()}) if isinstance(raw_ig, list) else []
            return {"version": int(data.get("version", 1)), "entries": dict(data["entries"]), "ignored": ignored}
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": 1, "entries": {}, "ignored": []}


def _match_ignored(rel_p: str, ignored_set: set[str]) -> tuple[bool, str | None]:
    """Return (is_direct_ignore, owning_ignore_path_or_None) for a repo-relative path."""
    if not rel_p or rel_p == "." or not ignored_set:
        return False, None
    if rel_p in ignored_set:
        return True, rel_p
    for anc in sorted(ignored_set):
        if rel_p.startswith(anc + "/"):
            return False, anc
    return False, None


def toggle_assess_ignore(repo_root: Path, target: str) -> dict[str, Any]:
    """Persistently toggle the `[i]` ignore flag for a file or directory in `.munchkin/assess.json`."""
    rel_p, _ = _norm_rel_target(repo_root, target)
    if rel_p == ".":
        raise MunchkinError("Cannot ignore repository root '.'.")
    if _is_excluded_rel(rel_p):
        raise MunchkinError(f"Excluded internal path cannot be toggled: '{rel_p}'.")

    with _locked_state(repo_root):
        doc = read_assessments(repo_root)
        ig_set = set(doc.get("ignored") or [])
        if rel_p in ig_set:
            ig_set.remove(rel_p)
            ignored_now = False
        else:
            _, owner = _match_ignored(rel_p, ig_set)
            if owner is not None:
                raise MunchkinError(f"'{rel_p}' is ignored via parent '{owner}/' — unignore '{owner}/' first.")
            ig_set = {p for p in ig_set if not p.startswith(rel_p + "/")}
            ig_set.add(rel_p)
            ignored_now = True
        doc["ignored"] = sorted(ig_set)
        atomic_write_text(assess_path(repo_root), json.dumps(doc, indent=2, sort_keys=True) + "\n")
    return {"ok": True, "path": rel_p, "ignored": ignored_now, "ignored_paths": doc["ignored"]}


def _harmonic_mean(values: list[float]) -> float:
    """Compute harmonic mean over non-negative scores; returns 0.0 if empty or any <= 0."""
    if not values or any(v <= 0.0 for v in values):
        return 0.0
    return len(values) / sum(1.0 / v for v in values)


def _eval_file_entry(
    repo_root: Path,
    rel_p: str,
    entries: dict[str, Any],
    cur_intent_hash: str,
    pending_files: set[str],
    ignored_set: set[str] | None = None,
) -> dict[str, Any]:
    ent = entries.get(rel_p)
    name = rel_p.rsplit("/", 1)[-1]
    is_direct, ig_owner = _match_ignored(rel_p, ignored_set or set())
    base: dict[str, Any] = {
        "path": rel_p,
        "name": name,
        "kind": "file",
        "assessed": False,
        "stale": False,
        "stale_reasons": [],
        "assessing": (rel_p in pending_files) and (ig_owner is None),
        "ignored": ig_owner is not None,
        "ignored_direct": is_direct,
        "ignored_inherited": (ig_owner is not None and not is_direct),
        "ignored_by": ig_owner or "",
        "intent_score": None,
        "bug_confidence": None,
        "health_score": None,
        "summary": "",
        "intent_gaps": [],
        "bug_risks": [],
        "agent": "",
        "convo_id": "",
        "updated_at": "",
        "total_files": 1,
        "assessed_files": 0,
        "stale_files": 0,
    }
    if not isinstance(ent, dict):
        return base

    cur_fhash = _sha256_file(repo_root / rel_p)
    reasons: list[str] = []
    if ent.get("file_hash", "") != cur_fhash:
        reasons.append("file modified")
    if ent.get("intent_hash", "") != cur_intent_hash:
        reasons.append("intent updated")

    isc = int(ent.get("intent_score", 0))
    bsc = int(ent.get("bug_confidence", 0))
    hsc = round(_harmonic_mean([float(isc), float(bsc)]))
    stale = bool(reasons)
    base.update({
        "assessed": True,
        "stale": stale,
        "stale_reasons": reasons,
        "intent_score": isc,
        "bug_confidence": bsc,
        "health_score": hsc,
        "summary": str(ent.get("summary") or ""),
        "intent_gaps": [str(x) for x in (ent.get("intent_gaps") or [])],
        "bug_risks": [str(x) for x in (ent.get("bug_risks") or [])],
        "agent": str(ent.get("agent") or ""),
        "convo_id": str(ent.get("convo_id") or ""),
        "updated_at": str(ent.get("updated_at") or ""),
        "assessed_files": 1,
        "stale_files": 1 if stale else 0,
    })
    return base


def _eval_dir_entry(
    dir_rel: str,
    file_evals: dict[str, dict[str, Any]],
    entries: dict[str, Any],
    cur_intent_hash: str,
    pending_map: dict[str, Any],
    ignored_set: set[str] | None = None,
) -> dict[str, Any]:
    prefix = "" if dir_rel == "." else (dir_rel + "/")
    all_descendants = [fe for fp, fe in file_evals.items() if (dir_rel == "." or fp.startswith(prefix))]
    dir_direct, dir_owner = _match_ignored(dir_rel, ignored_set or set())
    active_descendants = [fe for fe in all_descendants if not fe.get("ignored")]
    ignored_files = len(all_descendants) - len(active_descendants)
    total = len(active_descendants)
    assessed = [fe for fe in active_descendants if fe["assessed"]]
    stale_count = sum(1 for fe in assessed if fe["stale"])
    direct = entries.get(dir_rel) if (dir_owner is None and isinstance(entries.get(dir_rel), dict)) else None

    intent_avg: int | None = None
    bug_avg: int | None = None
    health_avg: int | None = None
    if dir_owner is None:
        if assessed:
            i_hm = _harmonic_mean([float(int(fe["intent_score"])) for fe in assessed])
            b_hm = _harmonic_mean([float(int(fe["bug_confidence"])) for fe in assessed])
            intent_avg = round(i_hm)
            bug_avg = round(b_hm)
            health_avg = round(_harmonic_mean([i_hm, b_hm]))
        elif direct is not None:
            intent_avg = int(direct.get("intent_score", 0))
            bug_avg = int(direct.get("bug_confidence", 0))
            health_avg = round(_harmonic_mean([float(intent_avg), float(bug_avg)]))

    reasons: list[str] = []
    if dir_owner is None:
        if stale_count > 0:
            reasons.append(f"{stale_count} stale file(s)")
        if direct is not None and direct.get("intent_hash", "") != cur_intent_hash:
            reasons.append("intent updated")

    gaps: list[str] = [str(x) for x in (direct.get("intent_gaps") or [])] if direct else []
    risks: list[str] = [str(x) for x in (direct.get("bug_risks") or [])] if direct else []
    if dir_owner is None:
        if not gaps:
            for fe in assessed:
                for g in fe.get("intent_gaps") or []:
                    gaps.append(f"[{fe['path']}] {g}")
                    if len(gaps) >= 12:
                        break
                if len(gaps) >= 12:
                    break
        if not risks:
            for fe in assessed:
                for rk in fe.get("bug_risks") or []:
                    risks.append(f"[{fe['path']}] {rk}")
                    if len(risks) >= 12:
                        break
                if len(risks) >= 12:
                    break

    assessing = (dir_owner is None) and (dir_rel in pending_map or any(fe.get("assessing") for fe in active_descendants))
    name = "." if dir_rel == "." else dir_rel.rsplit("/", 1)[-1]
    if dir_owner is not None:
        summary_str = f"Ignored ({ignored_files} file(s) excluded from assess & rollups)."
    elif direct is not None:
        summary_str = str(direct.get("summary") or "")
    elif total == 0 and ignored_files > 0:
        summary_str = f"All {ignored_files} file(s) ignored."
    elif assessed:
        ig_note = f" ({ignored_files} ignored)" if ignored_files > 0 else ""
        summary_str = f"Aggregated across {len(assessed)}/{total} assessed file(s){ig_note}."
    else:
        summary_str = "Not yet assessed."

    return {
        "path": dir_rel,
        "name": name,
        "kind": "dir",
        "assessed": (dir_owner is None) and (bool(assessed) or (direct is not None)),
        "stale": bool(reasons),
        "stale_reasons": reasons,
        "assessing": assessing,
        "ignored": dir_owner is not None,
        "ignored_direct": dir_direct,
        "ignored_inherited": (dir_owner is not None and not dir_direct),
        "ignored_by": dir_owner or "",
        "ignored_files": ignored_files,
        "intent_score": intent_avg,
        "bug_confidence": bug_avg,
        "health_score": health_avg,
        "summary": summary_str,
        "intent_gaps": gaps,
        "bug_risks": risks,
        "agent": str(direct.get("agent") or "") if direct else "",
        "convo_id": str(direct.get("convo_id") or "") if direct else "",
        "updated_at": str(direct.get("updated_at") or "") if direct else "",
        "total_files": total,
        "assessed_files": len(assessed),
        "stale_files": stale_count,
    }


def get_assess_view(repo_root: Path, target: str | None = None) -> dict[str, Any]:
    """Build Oil-style directory listing, rolled-up health scores, and target detail."""
    if not is_initialized(repo_root):
        return {"ok": True, "initialized": False}

    rel_target, abs_target = _norm_rel_target(repo_root, target)
    target_kind = "file" if abs_target.is_file() else "dir"
    if target_kind == "file":
        view_dir = rel_target.rsplit("/", 1)[0] if "/" in rel_target else "."
    else:
        view_dir = rel_target

    parent_dir: str | None
    if view_dir == ".":
        parent_dir = None
    elif "/" in view_dir:
        parent_dir = view_dir.rsplit("/", 1)[0]
    else:
        parent_dir = "."

    st = read_state(repo_root)
    doc = read_assessments(repo_root)
    entries = doc.get("entries", {})
    ignored_set = set(doc.get("ignored") or [])
    cur_intent_hash = _intent_corpus_hash(repo_root)

    pending_map = st.get("pending_assessments", {})
    pending_files: set[str] = set()
    for pinfo in pending_map.values():
        if isinstance(pinfo, dict):
            for fp in pinfo.get("files") or []:
                pending_files.add(str(fp))

    all_files = _list_repo_files(repo_root, ".")
    file_evals = {
        fp: _eval_file_entry(repo_root, fp, entries, cur_intent_hash, pending_files, ignored_set)
        for fp in all_files
    }

    dir_subfolders: dict[str, set[str]] = {}
    dir_files: dict[str, list[str]] = {}
    for fp in all_files:
        parts = fp.split("/")
        for i in range(len(parts) - 1):
            parent = "." if i == 0 else "/".join(parts[:i])
            child_d = "/".join(parts[: i + 1])
            dir_subfolders.setdefault(parent, set()).add(child_d)
        file_parent = "." if len(parts) == 1 else "/".join(parts[:-1])
        dir_files.setdefault(file_parent, []).append(fp)

    def _build_tree_children(parent_rel: str, depth: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for sub_d in sorted(dir_subfolders.get(parent_rel, ())):
            node = _eval_dir_entry(sub_d, file_evals, entries, cur_intent_hash, pending_map, ignored_set)
            node["depth"] = depth
            node["parent_path"] = parent_rel
            node["children"] = _build_tree_children(sub_d, depth + 1)
            out.append(node)
        for fp in sorted(dir_files.get(parent_rel, ())):
            fnode = dict(file_evals[fp])
            fnode["depth"] = depth
            fnode["parent_path"] = parent_rel
            out.append(fnode)
        return out

    tree = _build_tree_children(view_dir, 0)
    children = [{k: v for k, v in n.items() if k != "children"} for n in tree]

    dir_eval = _eval_dir_entry(view_dir, file_evals, entries, cur_intent_hash, pending_map, ignored_set)
    target_eval = file_evals.get(rel_target) if target_kind == "file" else dir_eval
    if target_eval is None:
        target_eval = _eval_file_entry(repo_root, rel_target, entries, cur_intent_hash, pending_files, ignored_set)

    sessions = sorted(
        st.get("sessions", {}).values(),
        key=lambda s: (-float(s.get("updated_at", 0.0) or 0.0), str(s.get("agent", "")), str(s.get("convo_id", ""))),
    )
    return {
        "ok": True,
        "initialized": True,
        "target": rel_target,
        "target_kind": target_kind,
        "view_dir": view_dir,
        "parent_dir": parent_dir,
        "target_eval": target_eval,
        "dir_eval": dir_eval,
        "children": children,
        "tree": tree,
        "ignored": sorted(ignored_set),
        "pending_assessments": [dict(v) for v in pending_map.values() if isinstance(v, dict)],
        "sessions": sessions,
    }


def _prune_covered_targets(raw_targets: list[tuple[str, Path]]) -> list[tuple[str, Path]]:
    seen: dict[str, Path] = {rel: absp for rel, absp in raw_targets}
    if "." in seen:
        return [(".", seen["."])]
    ordered = sorted(seen.keys(), key=lambda p: (p.count("/"), p))
    kept: list[tuple[str, Path]] = []
    kept_rels: list[str] = []
    for rel in ordered:
        if any(rel.startswith(anc + "/") for anc in kept_rels):
            continue
        kept.append((rel, seen[rel]))
        kept_rels.append(rel)
    return kept


def start_assessment(
    repo_root: Path,
    *,
    target: str | None = None,
    targets: list[str] | None = None,
    agent: str,
    convo_id: str,
    preflight_fn: Callable[[Path, str, str, dict[str, Any]], dict[str, Any]],
    dispatch_fn: Callable[[Path, str, str, str, dict[str, Any], list[IssueRecord]], dict[str, Any]],
    force: bool = False,
) -> dict[str, Any]:
    """Dispatch recursive code + intent assessment for one or more files/directories (or repo)."""
    if not agent or not convo_id:
        raise MunchkinError("Assessment requires agent and convo_id.")
    clean_targets = [str(t) for t in (targets or []) if str(t).strip()]
    raw_list = clean_targets if clean_targets else [str(target or ".")]
    norm_pairs = _prune_covered_targets([_norm_rel_target(repo_root, raw_t) for raw_t in raw_list])

    assess_doc = read_assessments(repo_root)
    stored_entries = assess_doc.get("entries", {})
    ignored_set = set(assess_doc.get("ignored") or [])
    cur_intent_hash = _intent_corpus_hash(repo_root)
    n_intents = len(read_intent_corpus(repo_root)["entries"])

    file_status: dict[str, str] = {}
    skipped_fresh = 0
    skipped_ignored = 0
    target_infos: list[tuple[str, str, list[str]]] = []
    for rel_t, abs_t in norm_pairs:
        kind_t = "file" if abs_t.is_file() else "dir"
        raw_flist = _list_repo_files(repo_root, rel_t)
        if not raw_flist:
            raise MunchkinError(f"No assessable source files found under '{rel_t}'.")
        flist = [fp for fp in raw_flist if _match_ignored(fp, ignored_set)[1] is None]
        skipped_ignored += len(raw_flist) - len(flist)
        if not flist:
            continue
        stale_or_new: list[str] = []
        for fp in flist:
            ev = _eval_file_entry(repo_root, fp, stored_entries, cur_intent_hash, set(), ignored_set)
            if not ev["assessed"]:
                file_status[fp] = "new"
                stale_or_new.append(fp)
            elif ev["stale"]:
                file_status[fp] = "stale: " + ", ".join(ev["stale_reasons"])
                stale_or_new.append(fp)
            else:
                file_status[fp] = "fresh"
        if kind_t == "dir" and not force and stale_or_new:
            skipped_fresh += len(flist) - len(stale_or_new)
            chosen = stale_or_new
        else:
            chosen = flist
        target_infos.append((rel_t, kind_t, chosen))

    if not target_infos:
        raise MunchkinError("All selected files are ignored ([i]); press 'o' to unignore before assessing.")

    target_files = sorted({fp for _, _, flist in target_infos for fp in flist})
    rel_target, kind, _ = target_infos[0]
    norm_targets = [r for r, _, _ in target_infos]

    with _locked_state(repo_root) as st:
        _reconcile_state_dict(repo_root, st)
        resolved_convo = resolve_convo_id(repo_root, agent, convo_id, allow_new=False, state=st)
        pf = preflight_fn(repo_root, agent, resolved_convo, st)
        if not pf.get("ok"):
            raise MunchkinError(pf.get("error", "Preflight failed for assessment target."))

        pending = st.setdefault("pending_assessments", {})
        now_ts = time.time()
        for t_rel, t_kind, t_files in target_infos:
            pending[t_rel] = {
                "target": t_rel,
                "kind": t_kind,
                "agent": agent,
                "convo_id": resolved_convo,
                "files": t_files,
                "started_at": now_ts,
            }
        st.setdefault("stop_retries", {}).pop(session_key(agent, resolved_convo), None)

    preview_limit = 30
    listed_preview = "\n".join(f"  - {fp} [{file_status[fp]}]" for fp in target_files[:preview_limit])
    more_line = (
        f"\n  ... (+{len(target_files) - preview_limit} more; returned automatically via remaining_files after each chunk)"
        if len(target_files) > preview_limit
        else ""
    )
    targets_disp = ", ".join(norm_targets)
    skipped_parts: list[str] = []
    if skipped_fresh:
        skipped_parts.append(f"{skipped_fresh} fresh skipped")
    if skipped_ignored:
        skipped_parts.append(f"{skipped_ignored} ignored skipped")
    skipped_note = (", " + ", ".join(skipped_parts)) if skipped_parts else ""
    scope_desc = (
        f"target '{rel_target}' ({kind}, {len(target_files)} file(s){skipped_note})"
        if len(norm_targets) == 1
        else f"targets [{targets_disp}] ({len(target_files)} file(s){skipped_note})"
    )
    intent_step = (
        f"1. Load intent FIRST: call munchkin_get_intent() ({n_intents} active entries in .munchkin/intent.yaml)."
        if n_intents > 0
        else "1. Intent corpus: .munchkin/intent.yaml is EMPTY (0 entries; skip munchkin_get_intent())."
    )
    chunk_step = (
        "4. Record in chunks of 10-15 files via munchkin_record_assessment(entries=[...]) "
        "(OMIT `target` so progress tracks automatically; follow `remaining_files` until `remaining_count == 0`)."
        if len(target_files) > 15
        else "4. Record all entries via munchkin_record_assessment(entries=[...]) (OMIT `target`) before ending your turn."
    )
    prompt = (
        f"Munchkin health assessment for {scope_desc}:\n\n"
        f"Files to assess:\n{listed_preview}{more_line}\n\n"
        "Protocol (STRICT — read code, extract evidence BEFORE scoring, differentiate sharply):\n"
        f"{intent_step}\n"
        "2. Read EVERY file in scope (never guess from names), then score BOTH axes independently "
        "(no halo effect — e.g. clean code with unexplained policy = intent 55 / bug 92; clear-intent code with a race = intent 95 / bug 48):\n"
        "   - intent_score (0-100) [why-it-exists & policy alignment]:\n"
        "       90-100: Purpose AND non-obvious policies/thresholds/trade-offs match .munchkin/intent.yaml or specs "
        "(pure boilerplate, thin types/re-exports, standard configs, or accurate docs with no hidden policy may score 85-95 even if intent.yaml is empty).\n"
        "       70-89 : Clear role; minor defaults inferred rather than confirmed.\n"
        "       45-69 : Unexplained magic constants, timeouts/retries, fallback order, silent drops/clamps, or product choices where one asks 'intentional?'. "
        "Policy-bearing files MUST score <= 69 when those policies are undocumented in .munchkin/intent.yaml.\n"
        "       0-44  : Contradicts .munchkin/intent.yaml, dead logic, or unclear purpose.\n"
        "   - bug_confidence (0-100) [confidence the file is bug-free]:\n"
        "       90-100: Clear invariants, explicit error handling, no credible failure modes (tested if non-trivial).\n"
        "       70-89 : Solid overall; minor edge-case assumptions.\n"
        "       45-69 : Concrete hazards (bounds, races/state, error swallowing, fragile branches).\n"
        "       0-44  : Confirmed or high-probability bug present now.\n"
        "   - File types: tests=contract alignment vs test soundness; configs=setting rationale vs misconfig risk; docs=intent fit vs accuracy.\n"
        "3. Per-entry output rules (NEVER assign uniform defaults across files):\n"
        "   - summary: <=140 chars — file role + top finding.\n"
        "   - intent_gaps: 1-5 symbol/policy questions framed for :MunchkinInterrogate (required if intent_score < 90; [] if >= 90).\n"
        "   - bug_risks: 1-5 items as 'symbol/line: trigger -> failure mode' (required if bug_confidence < 90; [] if >= 90).\n"
        f"{chunk_step}"
    )
    try:
        res = dispatch_fn(repo_root, agent, resolved_convo, prompt, pf, [])
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    if not res.get("ok"):
        with _locked_state(repo_root) as st:
            for t_rel in norm_targets:
                st.get("pending_assessments", {}).pop(t_rel, None)
        raise MunchkinError(str(res.get("error") or "Failed to dispatch assessment prompt."))

    return {
        "ok": True,
        "target": rel_target,
        "targets": norm_targets,
        "kind": kind,
        "file_count": len(target_files),
        "skipped_fresh": skipped_fresh,
        "skipped_ignored": skipped_ignored,
        "agent": agent,
        "convo_id": resolved_convo,
        **res,
    }


def _norm_str_list(val: Any, field_name: str) -> list[str]:
    if val is None:
        return []
    if not isinstance(val, list):
        raise MunchkinError(f"{field_name} must be a list of strings.")
    return [str(x).strip() for x in val if str(x).strip()]


def record_assessment(
    repo_root: Path,
    *,
    entries: list[dict[str, Any]],
    target: str | None = None,
    agent: str = "agy",
    convo_id: str = "",
) -> dict[str, Any]:
    """Persist calibrated intent/bug scores and file/intent hashes into `.munchkin/assess.json`."""
    if not entries or not isinstance(entries, list):
        raise MunchkinError("entries must be a non-empty list of assessment records.")

    cur_intent_hash = _intent_corpus_hash(repo_root)
    now_str = time.strftime("%Y-%m-%d %H:%M")
    recorded_paths: list[str] = []
    batch_scores: list[tuple[int, int, list[str], list[str], str]] = []

    with _locked_state(repo_root) as st:
        doc = read_assessments(repo_root)
        stored_entries = doc.setdefault("entries", {})

        for raw in entries:
            if not isinstance(raw, dict) or not str(raw.get("path") or "").strip():
                raise MunchkinError("Each assessment entry must include a non-empty 'path'.")
            rel_p, abs_p = _norm_rel_target(repo_root, str(raw["path"]))
            if _is_excluded_rel(rel_p):
                raise MunchkinError(f"Excluded internal path cannot be recorded: '{rel_p}'.")
            isc = max(0, min(100, _parse_int_id(raw.get("intent_score"), "intent_score")))
            bsc = max(0, min(100, _parse_int_id(raw.get("bug_confidence"), "bug_confidence")))
            hsc = round(_harmonic_mean([float(isc), float(bsc)]))
            fhash = _sha256_file(abs_p) if abs_p.is_file() else ""
            gaps = _norm_str_list(raw.get("intent_gaps"), "intent_gaps")
            risks = _norm_str_list(raw.get("bug_risks"), "bug_risks")
            stored_entries[rel_p] = {
                "path": rel_p,
                "kind": "file" if abs_p.is_file() else "dir",
                "intent_score": isc,
                "bug_confidence": bsc,
                "health_score": hsc,
                "summary": str(raw.get("summary") or "").strip(),
                "intent_gaps": gaps,
                "bug_risks": risks,
                "file_hash": fhash,
                "intent_hash": cur_intent_hash,
                "agent": str(agent),
                "convo_id": str(convo_id),
                "updated_at": now_str,
            }
            recorded_paths.append(rel_p)
            batch_scores.append((isc, bsc, gaps, risks, rel_p))

        atomic_write_text(assess_path(repo_root), json.dumps(doc, indent=2, sort_keys=True) + "\n")

        pending = st.setdefault("pending_assessments", {})
        rec_set = set(recorded_paths)
        norm_t: str | None = None
        if target is not None and str(target).strip():
            with suppress(MunchkinError):
                norm_t, _ = _norm_rel_target(repo_root, str(target))
                pending.pop(norm_t, None)
        for pkey, pinfo in list(pending.items()):
            if not isinstance(pinfo, dict):
                pending.pop(pkey, None)
                continue
            if norm_t and norm_t != "." and pkey.startswith(norm_t + "/"):
                pending.pop(pkey, None)
                continue
            orig_files = pinfo.get("files") or []
            rem = [str(f) for f in orig_files if str(f) not in rec_set]
            if pkey in rec_set or not rem:
                pending.pop(pkey, None)
            elif len(rem) != len(orig_files):
                pinfo["files"] = rem
        if convo_id:
            st.setdefault("stop_retries", {}).pop(session_key(agent, convo_id), None)

        rem_files_set: set[str] = set()
        rem_targets: list[str] = []
        for pkey, pinfo in sorted(pending.items()):
            if isinstance(pinfo, dict) and (
                not convo_id or (pinfo.get("agent") == agent and pinfo.get("convo_id") == convo_id)
            ):
                rem_targets.append(pkey)
                for fp in pinfo.get("files") or []:
                    rem_files_set.add(str(fp))
        rem_sorted = sorted(rem_files_set)

    warnings: list[str] = []
    missing_gaps = [p for isc, _, gaps, _, p in batch_scores if isc < 90 and not gaps]
    missing_risks = [p for _, bsc, _, risks, p in batch_scores if bsc < 90 and not risks]
    if missing_gaps:
        gap_sample = ", ".join(missing_gaps[:5])
        warnings.append(f"intent_score < 90 without intent_gaps on {len(missing_gaps)} file(s): {gap_sample}")
    if missing_risks:
        risk_sample = ", ".join(missing_risks[:5])
        warnings.append(f"bug_confidence < 90 without bug_risks on {len(missing_risks)} file(s): {risk_sample}")
    if len(batch_scores) >= 5:
        if len({x[0] for x in batch_scores}) == 1:
            warnings.append("All files in this batch share an identical intent_score; differentiate scores per file.")
        if len({x[1] for x in batch_scores}) == 1:
            warnings.append("All files in this batch share an identical bug_confidence; differentiate scores per file.")

    out: dict[str, Any] = {
        "ok": True,
        "recorded": recorded_paths,
        "count": len(recorded_paths),
        "remaining_count": len(rem_sorted),
        "remaining_files": rem_sorted[:30],
        "remaining_targets": rem_targets,
        "assess_file": str(assess_path(repo_root)),
    }
    if warnings:
        out["warnings"] = warnings
    return out
