"""Generator and surgical cleaner for Munchkin's agy plugin & git excludes."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .yaml_io import atomic_write_text

GIT_EXCLUDE_START = "# >>> munchkin"
GIT_EXCLUDE_END = "# <<< munchkin"
AGENTS_MD_START = "<!-- >>> munchkin -->"
AGENTS_MD_END = "<!-- <<< munchkin -->"

PLUGIN_REL_DIR = Path(".agents") / "plugins" / "munchkin"

AGENTS_RULES_CONTENT = """# Munchkin Contract

This repository uses **Munchkin** to coordinate issue tracking, staged fixes, and multi-agent handoffs.

## Mandatory Rules

1. **Never edit `.munchkin/` or `.agents/plugins/munchkin/` directly.**
   - All reads/writes to issues, staging summaries, comments, and cross-agent consults **must** go through `munchkin_*` MCP tools.
   - In Antigravity (`agy`), invoke these immediately via `call_mcp_tool` with `ServerName: "munchkin_munchkin"`, `ToolName: "<tool>"`, and `Arguments: {...}` (do **not** spend steps reading `~/.gemini` docs or plugin files):
     - `munchkin_create_issue`: `{"title", "issue_summary", "proposed_fix", optional "user_message", optional "assignee_agent", optional "assignee_convo_id"}`
     - `munchkin_list_issues`: `{optional "agent", optional "convo_id", optional "bucket"}`
     - `munchkin_search_issues`: `{"query", optional "agent", optional "convo_id", optional "bucket"}`
     - `munchkin_get_issue`: `{"issue_id"}`
     - `munchkin_update_staging`: `{"issue_id", "staging", optional "files_touched": [...]}` (or batch `{"updates": [{"issue_id", "staging", optional "files_touched"}, ...]}`)
     - `munchkin_sync_comments`: `{"issue_id", "staging_comments"}`
     - `munchkin_mark_fixed`: `{"issue_id"}` (requires user confirmation)
     - `munchkin_drop_issue`: `{"issue_id", optional "reason"}` (requires user confirmation to delete obsolete/superseded issues)
     - `munchkin_ask_agent`: `{"issue_id", "target_agent", "target_convo_id", "question"}` (requires user confirmation)
     - `munchkin_reply_consult`: `{"issue_id", "reply_to_agent", "reply_to_convo_id", "answer"}`
     - `munchkin_log_reply`: `{"issue_id", "message", optional "user_message"}` (log a concise response or terminal discussion into the issue's convo history)
2. **Propose before editing project code:**
   - During normal conversation, project file edits are blocked while your `<agent>/<convo_id>/staged/` bucket is empty.
   - After diagnosing an issue with the user, create an issue YAML with `munchkin_create_issue` (`title`, `issue_summary`, `proposed_fix`, `user_message` = the user's message that raised/motivated the issue, and optional `assignee`). Keep summaries concise so they double as your chat summary without wasting tokens.
3. **Working staged issues (`:MunchkinStage` / `:MunchkinProcess`):**
   - When kicked with issue IDs, implement the fix in project files and update each issue's `staging` summary and `files_touched` via `munchkin_update_staging` before ending your turn.
   - If the user provides review feedback directly in the terminal instead of editing `staging_comments`, sync it via `munchkin_sync_comments`.
   - Never move an issue to `fixed/` without explicit user approval (`munchkin_mark_fixed` requires user confirmation, or the user runs `:MunchkinApprove`).
4. **Per-issue conversation history & cross-agent lookup:**
   - When kicked with a user message from an issue's Convo History pane, log your concise reply via `munchkin_log_reply`. When discussing an issue directly in the terminal, always pass BOTH `user_message` (what the user asked/said) and `message` (your reply) to `munchkin_log_reply` so the thread captures both sides.
   - Use `munchkin_search_issues` and `munchkin_get_issue` to inspect issues owned by other agents/conversations.
   - If you need clarification from another agent's conversation, call `munchkin_ask_agent` (asynchronous via `.munchkin/consults/<id>.convo.txt`). When asked a consult question, answer via `munchkin_reply_consult`.
"""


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
            timeout=3,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            resolved = Path(proc.stdout.strip())
            if not resolved.is_absolute():
                resolved = repo_root / resolved
            return resolved
    except OSError:
        pass
    if git_entry.is_dir():
        return git_entry / "info" / "exclude"
    return None


def add_git_excludes(repo_root: Path) -> None:
    """Add `.munchkin/` and `.agents/plugins/munchkin/` to `.git/info/exclude`."""
    exclude_path = _git_exclude_path(repo_root)
    if exclude_path is None:
        return

    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
    cleaned = _strip_marker_block(existing, GIT_EXCLUDE_START, GIT_EXCLUDE_END)
    block = "\n".join(
        [
            GIT_EXCLUDE_START,
            ".munchkin/",
            ".agents/plugins/munchkin/",
            GIT_EXCLUDE_END,
        ]
    )
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    new_content = f"{cleaned}{block}\n"
    atomic_write_text(exclude_path, new_content)


def remove_git_excludes(repo_root: Path) -> None:
    """Remove Munchkin's managed block from `.git/info/exclude`."""
    exclude_path = _git_exclude_path(repo_root)
    if exclude_path is None or not exclude_path.exists():
        return
    existing = exclude_path.read_text(encoding="utf-8")
    cleaned = _strip_marker_block(existing, GIT_EXCLUDE_START, GIT_EXCLUDE_END)
    if cleaned != existing:
        atomic_write_text(exclude_path, cleaned)


def _strip_marker_block(text: str, start_marker: str, end_marker: str) -> str:
    pattern = re.compile(
        r"(?:\r?\n)?" + re.escape(start_marker) + r".*?" + re.escape(end_marker) + r"(?:\r?\n)?",
        flags=re.DOTALL,
    )
    stripped = re.sub(pattern, "\n", text)
    if stripped == "\n":
        return ""
    return stripped.lstrip("\n") if text.startswith(start_marker) else stripped


def install_agy_plugin(repo_root: Path, munchkin_root: Path, python_exe: str | None = None) -> Path:
    """Write `.agents/plugins/munchkin/` bundle for Antigravity (`agy`)."""
    py = python_exe or sys.executable or "python3"
    py_path = (munchkin_root / "python").resolve()
    plugin_dir = repo_root / PLUGIN_REL_DIR
    rules_dir = plugin_dir / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)

    # plugin.json
    atomic_write_text(
        plugin_dir / "plugin.json",
        json.dumps({"name": "munchkin"}, indent=2) + "\n",
    )

    # mcp_config.json
    mcp_cfg = {
        "mcpServers": {
            "munchkin": {
                "command": py,
                "args": ["-m", "munchkin.cli", "mcp", "--repo", str(repo_root.resolve())],
                "env": {
                    "PYTHONPATH": str(py_path),
                },
            }
        }
    }
    atomic_write_text(
        plugin_dir / "mcp_config.json",
        json.dumps(mcp_cfg, indent=2) + "\n",
    )

    # hooks.json
    def hook_cmd(event_name: str) -> str:
        return (
            f"PYTHONPATH={shlex.quote(str(py_path))} "
            f"{shlex.quote(py)} -m munchkin.cli hook {shlex.quote(event_name)}"
        )

    hooks_cfg = {
        "munchkin": {
            "SessionStart": [
                {"type": "command", "command": hook_cmd("SessionStart"), "timeout": 5},
            ],
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {"type": "command", "command": hook_cmd("PreToolUse"), "timeout": 5},
                    ],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "edit_file|write_file|replace_file_content|multi_replace_file_content|write_to_file",
                    "hooks": [
                        {"type": "command", "command": hook_cmd("PostToolUse"), "timeout": 5},
                    ],
                }
            ],
            "PreInvocation": [
                {"type": "command", "command": hook_cmd("PreInvocation"), "timeout": 5},
            ],
            "Stop": [
                {"type": "command", "command": hook_cmd("Stop"), "timeout": 5},
            ],
        }
    }
    atomic_write_text(
        plugin_dir / "hooks.json",
        json.dumps(hooks_cfg, indent=2) + "\n",
    )

    # rules/AGENTS.md
    atomic_write_text(rules_dir / "AGENTS.md", AGENTS_RULES_CONTENT)

    return plugin_dir


def clear_plugin_and_markers(repo_root: Path) -> None:
    """Remove `.agents/plugins/munchkin/` and strip any Munchkin markers surgically."""
    plugin_dir = repo_root / PLUGIN_REL_DIR
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)

    # Clean up empty parent directories we created if nothing else is in them
    for rel in (Path(".agents") / "plugins", Path(".agents")):
        candidate = repo_root / rel
        if candidate.is_dir() and not any(candidate.iterdir()):
            candidate.rmdir()

    remove_git_excludes(repo_root)

    # Surgical cleanup if root AGENTS.md has Munchkin markers (never delete AGENTS.md)
    root_agents_md = repo_root / "AGENTS.md"
    if root_agents_md.is_file():
        existing = root_agents_md.read_text(encoding="utf-8")
        cleaned = _strip_marker_block(existing, AGENTS_MD_START, AGENTS_MD_END)
        if cleaned != existing:
            atomic_write_text(root_agents_md, cleaned)

    # Surgical cleanup if .agents/hooks.json has munchkin* keys (never delete user hooks)
    shared_hooks = repo_root / ".agents" / "hooks.json"
    if shared_hooks.is_file():
        try:
            data = json.loads(shared_hooks.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            removed = [k for k in list(data.keys()) if k == "munchkin" or k.startswith("munchkin-")]
            if removed:
                for k in removed:
                    del data[k]
                atomic_write_text(shared_hooks, json.dumps(data, indent=2) + "\n")
