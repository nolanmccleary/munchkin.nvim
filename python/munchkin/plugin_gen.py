"""Generator and surgical cleaner for Munchkin's agy/Claude plugins & git excludes."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .yaml_io import atomic_write_text

GIT_EXCLUDE_START = "# >>> munchkin"
GIT_EXCLUDE_END = "# <<< munchkin"
AGENTS_MD_START = "<!-- >>> munchkin -->"
AGENTS_MD_END = "<!-- <<< munchkin -->"

PLUGIN_REL_DIR = Path(".agents") / "plugins" / "munchkin"
CLAUDE_RULES_REL_PATH = Path(".claude") / "rules" / "munchkin.md"
CLAUDE_SETTINGS_LOCAL_REL_PATH = Path(".claude") / "settings.local.json"
MCP_JSON_REL_PATH = Path(".mcp.json")
CLAUDE_HOOK_MARKER = "munchkin.cli hook --agent claude"

AGENTS_RULES_CONTENT = """# Munchkin Contract

1. **MCP-only `.munchkin/`:** Never read/edit `.munchkin/` or `.agents/plugins/munchkin/` directly (or via shell). Call `munchkin_*` via `call_mcp_tool(ServerName="munchkin_munchkin", ToolName="<tool>", Arguments={...})` immediately without reading `~/.gemini` or plugin files.
2. **Intent & edit lock:** Check `munchkin_get_intent` before architectural/policy changes. While `staged/` is empty, project edits are blocked: read relevant code first, then propose via `munchkin_create_issue` (root cause, files/symbols, proposed fix, `user_message`).
3. **Staged work (`:MunchkinStage`/`:MunchkinProcess`):** Call `munchkin_get_issue` if latest spec/history isn't in context; implement + verify; then call `munchkin_update_staging` with concise summary + exact per-issue `files_touched` (batch `updates=[...]` for >=2 issues since `PostToolUse` tags all staged issues). Sync terminal feedback via `munchkin_sync_comments`. `munchkin_mark_fixed`/`munchkin_drop_issue` require approval (denied headlessly).
4. **Chat & consults:** On `issues/`/`fixed/`, do not edit code—reply via `munchkin_log_reply`. On `staged/`, use `munchkin_log_reply` for Q&A or `munchkin_update_staging` after code edits. For terminal issue talks, pass `user_message` + `message` to `munchkin_log_reply`. Use `munchkin_search_issues`/`munchkin_get_issue` across convos; consult via `munchkin_ask_agent` and reply concisely via `munchkin_reply_consult` without editing code.
5. **Interrogate & Assess:** On `:MunchkinInterrogate` or `:MunchkinAssess` kicks, follow the dispatched protocol (`munchkin_interrogate_ask`/`munchkin_interrogate_finish` or `munchkin_record_assessment`).
"""

CLAUDE_RULES_CONTENT = """# Munchkin Contract

1. **MCP-only `.munchkin/`:** Never read/edit `.munchkin/`, `.agents/plugins/munchkin/`, or `.claude/rules/munchkin.md` directly (or via shell). Call `mcp__munchkin__munchkin_*` tools directly immediately without searching plugin files.
2. **Intent & edit lock:** Check `munchkin_get_intent` before architectural/policy changes. While `staged/` is empty, project edits are blocked: read relevant code first, then propose via `munchkin_create_issue` (root cause, files/symbols, proposed fix, `user_message`).
3. **Staged work (`:MunchkinStage`/`:MunchkinProcess`):** Call `munchkin_get_issue` if latest spec/history isn't in context; implement + verify; then call `munchkin_update_staging` with concise summary + exact per-issue `files_touched` (batch `updates=[...]` for >=2 issues since `PostToolUse` tags all staged issues). Sync terminal feedback via `munchkin_sync_comments`. `munchkin_mark_fixed`/`munchkin_drop_issue` require approval (denied headlessly).
4. **Chat & consults:** On `issues/`/`fixed/`, do not edit code—reply via `munchkin_log_reply`. On `staged/`, use `munchkin_log_reply` for Q&A or `munchkin_update_staging` after code edits. For terminal issue talks, pass `user_message` + `message` to `munchkin_log_reply`. Use `munchkin_search_issues`/`munchkin_get_issue` across convos; consult via `munchkin_ask_agent` and reply concisely via `munchkin_reply_consult` without editing code.
5. **Interrogate & Assess:** On `:MunchkinInterrogate` or `:MunchkinAssess` kicks, follow the dispatched protocol (`munchkin_interrogate_ask`/`munchkin_interrogate_finish` or `munchkin_record_assessment`).
"""


def _write_if_changed(path: Path, text: str) -> bool:
    """Atomically write text only when target does not exist or content changed."""
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == text:
                return False
        except OSError:
            pass
    atomic_write_text(path, text)
    return True


def _write_json(path: Path, data: Any) -> None:
    _write_if_changed(path, json.dumps(data, indent=2) + "\n")


_GIT_ENV_OVERRIDES = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
})


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_ENV_OVERRIDES}


def _strip_marker_block(text: str, start_marker: str, end_marker: str) -> str:
    pattern = re.compile(
        r"(?ms)^[ \t]*" + re.escape(start_marker) + r"[ \t]*\r?\n.*?^[ \t]*" + re.escape(end_marker) + r"[ \t]*(?:\r?\n|\Z)"
    )
    stripped = re.sub(pattern, "", text)
    if not stripped.strip():
        return ""
    return stripped


def _strip_file_markers(path: Path | None, start_marker: str, end_marker: str) -> None:
    if path is None or not path.is_file():
        return
    existing = path.read_text(encoding="utf-8")
    cleaned = _strip_marker_block(existing, start_marker, end_marker)
    if cleaned != existing:
        atomic_write_text(path, cleaned)


def _git_exclude_path(repo_root: Path) -> Path | None:
    """Resolve `.git/info/exclude` (works for standard repos and git worktrees)."""
    git_entry = repo_root / ".git"
    if not git_entry.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-path", "info/exclude"],
            capture_output=True,
            text=True,
            env=_clean_git_env(),
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            resolved = Path(proc.stdout.strip())
            return resolved if resolved.is_absolute() else (repo_root / resolved)
    except (subprocess.TimeoutExpired, OSError):
        pass
    return (git_entry / "info" / "exclude") if git_entry.is_dir() else None


def _other_worktrees_active(repo_root: Path) -> bool:
    """Return True if a sibling git worktree in the same repo still uses `.munchkin/`."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            env=_clean_git_env(),
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return False
        cur_root = repo_root.resolve()
        for line in proc.stdout.splitlines():
            if not line.startswith("worktree "):
                continue
            wt_path = Path(line[len("worktree "):].strip()).resolve()
            if wt_path != cur_root and (wt_path / ".munchkin").exists():
                return True
    except (subprocess.TimeoutExpired, OSError):
        return False
    return False


def _load_json_dict(path: Path) -> tuple[bool, dict[str, Any]]:
    """Load a JSON object file; returns (True, {}) when missing and (False, {}) on corrupt/non-dict JSON."""
    if not path.is_file():
        return True, {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, {}
    return (isinstance(data, dict), data if isinstance(data, dict) else {})


def _is_git_tracked(repo_root: Path, rel_path: str) -> bool:
    """Return True when `rel_path` is tracked in git's index."""
    if not (repo_root / ".git").exists():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--error-unmatch", rel_path],
            capture_output=True,
            text=True,
            env=_clean_git_env(),
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def add_git_excludes(repo_root: Path) -> None:
    """Add Munchkin runtime/plugin artifacts (and untracked `.mcp.json`) to `.git/info/exclude`."""
    exclude_path = _git_exclude_path(repo_root)
    if exclude_path is None:
        return
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
    cleaned = _strip_marker_block(existing, GIT_EXCLUDE_START, GIT_EXCLUDE_END)
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    entries = [
        GIT_EXCLUDE_START,
        ".munchkin/",
        ".agents/plugins/munchkin/",
        CLAUDE_RULES_REL_PATH.as_posix(),
        CLAUDE_SETTINGS_LOCAL_REL_PATH.as_posix(),
    ]
    if not _is_git_tracked(repo_root, MCP_JSON_REL_PATH.as_posix()):
        entries.append(MCP_JSON_REL_PATH.as_posix())
    entries.append(GIT_EXCLUDE_END)
    block = "\n".join(entries)
    _write_if_changed(exclude_path, f"{cleaned}{block}\n")


def remove_git_excludes(repo_root: Path) -> None:
    """Remove Munchkin's managed block from `.git/info/exclude` unless a sibling worktree uses it."""
    if _other_worktrees_active(repo_root):
        return
    _strip_file_markers(_git_exclude_path(repo_root), GIT_EXCLUDE_START, GIT_EXCLUDE_END)


def _strip_claude_munchkin_hooks(event_entries: Any) -> list[Any]:
    """Filter out Munchkin hook commands from a Claude hook event list while preserving user entries."""
    if not isinstance(event_entries, list):
        return []
    kept: list[Any] = []
    for entry in event_entries:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list):
            filtered_inner = [
                h for h in inner
                if not (isinstance(h, dict) and CLAUDE_HOOK_MARKER in str(h.get("command") or ""))
            ]
            if filtered_inner:
                new_entry = dict(entry)
                new_entry["hooks"] = filtered_inner
                kept.append(new_entry)
        elif CLAUDE_HOOK_MARKER not in str(entry.get("command") or ""):
            kept.append(entry)
    return kept


def install_agy_plugin(repo_root: Path, munchkin_root: Path, python_exe: str | None = None) -> Path:
    """Write `.agents/plugins/munchkin/` bundle for Antigravity (`agy`)."""
    py = python_exe or sys.executable or "python3"
    py_path = (munchkin_root / "python").resolve()
    plugin_dir = repo_root / PLUGIN_REL_DIR
    rules_dir = plugin_dir / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)

    _write_json(plugin_dir / "plugin.json", {"name": "munchkin"})
    _write_json(
        plugin_dir / "mcp_config.json",
        {
            "mcpServers": {
                "munchkin": {
                    "command": py,
                    "args": ["-m", "munchkin.cli", "mcp", "--repo", str(repo_root.resolve())],
                    "env": {"PYTHONPATH": str(py_path)},
                }
            }
        },
    )

    from . import hooks

    matchers = {
        "PreToolUse": "*",
        "PostToolUse": "|".join(sorted(hooks.FILE_WRITE_TOOLS | {"run_command", "invoke_subagent", "run_workflow"})),
    }

    def _hook_entry(ev: str) -> list[dict[str, Any]]:
        item = {"type": "command", "command": f"PYTHONPATH={shlex.quote(str(py_path))} {shlex.quote(py)} -m munchkin.cli hook {shlex.quote(ev)}", "timeout": 5}
        matcher = matchers.get(ev)
        return [{"matcher": matcher, "hooks": [item]}] if matcher else [item]

    _write_json(plugin_dir / "hooks.json", {"munchkin": {ev: _hook_entry(ev) for ev in hooks.HOOK_EVENTS}})
    _write_if_changed(rules_dir / "AGENTS.md", AGENTS_RULES_CONTENT)
    return plugin_dir


def install_claude_plugin(repo_root: Path, munchkin_root: Path, python_exe: str | None = None) -> dict[str, str]:
    """Non-destructively install Claude Code rules, `.mcp.json`, and `.claude/settings.local.json` hooks."""
    py = python_exe or sys.executable or "python3"
    py_path = (munchkin_root / "python").resolve()

    rules_path = repo_root / CLAUDE_RULES_REL_PATH
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    _write_if_changed(rules_path, CLAUDE_RULES_CONTENT)

    mcp_path = repo_root / MCP_JSON_REL_PATH
    mcp_ok, mcp_data = _load_json_dict(mcp_path)
    if mcp_ok:
        servers = mcp_data.get("mcpServers")
        if not isinstance(servers, dict):
            servers = {}
        else:
            servers = dict(servers)
        servers["munchkin"] = {
            "type": "stdio",
            "command": py,
            "args": ["-m", "munchkin.cli", "mcp", "--repo", str(repo_root.resolve())],
            "env": {"PYTHONPATH": str(py_path)},
        }
        mcp_data = dict(mcp_data)
        mcp_data["mcpServers"] = servers
        _write_json(mcp_path, mcp_data)

    from . import hooks

    settings_path = repo_root / CLAUDE_SETTINGS_LOCAL_REL_PATH
    st_ok, st_data = _load_json_dict(settings_path)
    if st_ok:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        st_data = dict(st_data)
        enabled = st_data.get("enabledMcpjsonServers")
        enabled_list = list(enabled) if isinstance(enabled, list) else []
        if "munchkin" not in enabled_list:
            enabled_list.append("munchkin")
        st_data["enabledMcpjsonServers"] = enabled_list

        existing_hooks = st_data.get("hooks")
        hooks_map = dict(existing_hooks) if isinstance(existing_hooks, dict) else {}
        for ev in hooks.CLAUDE_HOOK_EVENTS:
            cleaned_ev = _strip_claude_munchkin_hooks(hooks_map.get(ev))
            matcher = "Edit|Write|MultiEdit|NotebookEdit|Bash|Agent|Task" if ev == "PostToolUse" else ""
            cmd = f"PYTHONPATH={shlex.quote(str(py_path))} {shlex.quote(py)} -m munchkin.cli hook --agent claude {shlex.quote(ev)}"
            cleaned_ev.append({"matcher": matcher, "hooks": [{"type": "command", "command": cmd, "timeout": 5}]})
            hooks_map[ev] = cleaned_ev
        st_data["hooks"] = hooks_map
        _write_json(settings_path, st_data)

    return {
        "rules_path": str(rules_path),
        "settings_path": str(settings_path),
        "mcp_path": str(mcp_path),
    }


def remove_claude_plugin(repo_root: Path) -> None:
    """Surgically remove Munchkin's Claude Code rules, `.mcp.json` server, and local hook entries."""
    rules_path = repo_root / CLAUDE_RULES_REL_PATH
    if rules_path.is_file():
        rules_path.unlink()

    settings_path = repo_root / CLAUDE_SETTINGS_LOCAL_REL_PATH
    st_ok, st_data = _load_json_dict(settings_path)
    if settings_path.is_file() and st_ok:
        st_data = dict(st_data)
        enabled = st_data.get("enabledMcpjsonServers")
        if isinstance(enabled, list):
            filtered_enabled = [s for s in enabled if s != "munchkin"]
            if filtered_enabled:
                st_data["enabledMcpjsonServers"] = filtered_enabled
            else:
                st_data.pop("enabledMcpjsonServers", None)

        raw_hooks = st_data.get("hooks")
        if isinstance(raw_hooks, dict):
            new_hooks: dict[str, Any] = {}
            for ev, entries in raw_hooks.items():
                kept = _strip_claude_munchkin_hooks(entries)
                if kept:
                    new_hooks[ev] = kept
            if new_hooks:
                st_data["hooks"] = new_hooks
            else:
                st_data.pop("hooks", None)

        if st_data:
            _write_json(settings_path, st_data)
        else:
            settings_path.unlink()

    mcp_path = repo_root / MCP_JSON_REL_PATH
    mcp_ok, mcp_data = _load_json_dict(mcp_path)
    if mcp_path.is_file() and mcp_ok:
        mcp_data = dict(mcp_data)
        servers = mcp_data.get("mcpServers")
        if isinstance(servers, dict):
            new_servers = {k: v for k, v in servers.items() if k != "munchkin"}
            if new_servers:
                mcp_data["mcpServers"] = new_servers
            else:
                mcp_data.pop("mcpServers", None)
        if mcp_data:
            _write_json(mcp_path, mcp_data)
        else:
            mcp_path.unlink()

    for rel in (Path(".claude") / "rules", Path(".claude")):
        candidate = repo_root / rel
        if candidate.is_dir() and not any(candidate.iterdir()):
            candidate.rmdir()


def clear_plugin_and_markers(repo_root: Path) -> None:
    """Remove `.agents/plugins/munchkin/`, Claude plugin artifacts, and Munchkin markers surgically."""
    plugin_dir = repo_root / PLUGIN_REL_DIR
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)

    for rel in (Path(".agents") / "plugins", Path(".agents")):
        candidate = repo_root / rel
        if candidate.is_dir() and not any(candidate.iterdir()):
            candidate.rmdir()

    remove_claude_plugin(repo_root)
    remove_git_excludes(repo_root)
    _strip_file_markers(repo_root / "AGENTS.md", AGENTS_MD_START, AGENTS_MD_END)

    shared_hooks = repo_root / ".agents" / "hooks.json"
    if shared_hooks.is_file():
        try:
            data = json.loads(shared_hooks.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            filtered = {k: v for k, v in data.items() if k != "munchkin" and not k.startswith("munchkin-")}
            if len(filtered) != len(data):
                _write_json(shared_hooks, filtered)
