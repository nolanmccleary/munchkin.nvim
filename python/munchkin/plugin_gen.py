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
     - `munchkin_get_intent`: `{}` (read the active repo-wide intent corpus in `.munchkin/intent.yaml`)
     - `munchkin_interrogate_ask`: `{"session_id", "question", optional "obsolete_intent_id"}` (pose one adaptive yes/no question during `:MunchkinInterrogate`, hard cap 20)
     - `munchkin_interrogate_finish`: `{"session_id", "summary", optional "add_intents", optional "update_intents", optional "discard_intents", optional "issue_summary", optional "proposed_fix", optional "staging"}`
     - `munchkin_record_assessment`: `{"entries": [{"path", "intent_score", "bug_confidence", optional "summary", optional "intent_gaps", optional "bug_risks"}], optional "target"}` (also accepts single-entry fields)
2. **Propose before editing project code:**
   - During normal conversation, project file edits are blocked while your `<agent>/<convo_id>/staged/` bucket is empty.
   - After diagnosing an issue with the user, create an issue YAML with `munchkin_create_issue` (`title`, `issue_summary`, `proposed_fix`, `user_message` = the user's message that raised/motivated the issue, and optional `assignee_agent`/`assignee_convo_id`). Keep summaries concise so they double as your chat summary without wasting tokens.
3. **Working staged issues (`:MunchkinStage` / `:MunchkinProcess`):**
   - When kicked with issue IDs, implement the fix in project files and update each issue's `staging` summary and `files_touched` via `munchkin_update_staging` before ending your turn.
   - If the user provides review feedback directly in the terminal instead of editing `staging_comments`, sync it via `munchkin_sync_comments`.
   - Never move an issue to `fixed/` without explicit user approval (`munchkin_mark_fixed` requires user confirmation, or the user runs `:MunchkinApprove`).
4. **Per-issue conversation history & cross-agent lookup:**
   - When kicked with a user message from an issue's Convo History pane, log your concise reply via `munchkin_log_reply`. When discussing an issue directly in the terminal, always pass BOTH `user_message` (what the user asked/said) and `message` (your reply) to `munchkin_log_reply` so the thread captures both sides.
   - Use `munchkin_search_issues` and `munchkin_get_issue` to inspect issues owned by other agents/conversations.
   - If you need clarification from another agent's conversation, call `munchkin_ask_agent` (asynchronous via `.munchkin/consults/<id>.convo.txt`). When asked a consult question, answer via `munchkin_reply_consult`.
5. **Repo Intent Corpus & Interrogation (`:MunchkinInterrogate`):**
   - Check `munchkin_get_intent` before proposing architectural changes so settled repo decisions stay consistent.
   - During `:MunchkinInterrogate`, inspect the codebase (and issue/intent corpus), ask ONE crisp yes/no question at a time via `munchkin_interrogate_ask`, and end your turn to wait for the user's answer (max 20 questions).
   - If newer code/features made an existing `.munchkin/intent.yaml` entry `#k` obsolete or redundant, confirm its removal first with `obsolete_intent_id=k`; `munchkin_interrogate_finish` rejects unconfirmed discards.
6. **Codebase & Target Health Assessment (`:MunchkinAssess`):**
   - Always call `munchkin_get_intent()` first and actually read every file in scope (never score uniformly or inflate defaults).
   - Anchor `intent_score` cleanly (`90–100` justified by `.munchkin/intent.yaml`/specs, `45–69` for unexplained magic thresholds/policies — and `<=70` if `.munchkin/intent.yaml` is empty while encoding non-obvious policies — `0–44` for dead/contradictory logic) and `bug_confidence` (`90–100` verified/safe, `45–69` concrete hazards, `0–44` active bug).
   - Cite symbol/policy-specific `intent_gaps` whenever `intent_score < 90` and concrete function/branch `bug_risks` whenever `bug_confidence < 90`, then record via `munchkin_record_assessment`.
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
