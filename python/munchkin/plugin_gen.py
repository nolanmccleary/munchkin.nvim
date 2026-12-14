"""Generator and surgical cleaner for Munchkin's agy plugin & git excludes."""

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

AGENTS_RULES_CONTENT = """# Munchkin Contract

1. **MCP-only `.munchkin/`:** Never read/edit `.munchkin/` or `.agents/plugins/munchkin/` directly (or via shell). Call `munchkin_*` via `call_mcp_tool(ServerName="munchkin_munchkin", ToolName="<tool>", Arguments={...})` immediately without reading `~/.gemini` or plugin files.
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


def add_git_excludes(repo_root: Path) -> None:
    """Add `.munchkin/` and `.agents/plugins/munchkin/` to `.git/info/exclude`."""
    exclude_path = _git_exclude_path(repo_root)
    if exclude_path is None:
        return
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
    cleaned = _strip_marker_block(existing, GIT_EXCLUDE_START, GIT_EXCLUDE_END)
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    block = "\n".join((GIT_EXCLUDE_START, ".munchkin/", ".agents/plugins/munchkin/", GIT_EXCLUDE_END))
    _write_if_changed(exclude_path, f"{cleaned}{block}\n")


def remove_git_excludes(repo_root: Path) -> None:
    """Remove Munchkin's managed block from `.git/info/exclude` unless a sibling worktree uses it."""
    if _other_worktrees_active(repo_root):
        return
    _strip_file_markers(_git_exclude_path(repo_root), GIT_EXCLUDE_START, GIT_EXCLUDE_END)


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


def clear_plugin_and_markers(repo_root: Path) -> None:
    """Remove `.agents/plugins/munchkin/` and strip any Munchkin markers surgically."""
    plugin_dir = repo_root / PLUGIN_REL_DIR
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)

    for rel in (Path(".agents") / "plugins", Path(".agents")):
        candidate = repo_root / rel
        if candidate.is_dir() and not any(candidate.iterdir()):
            candidate.rmdir()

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
