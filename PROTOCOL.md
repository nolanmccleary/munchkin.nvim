# Munchkin Protocol Specification (v1 — Locked)

## 1. Overview & Core Principles

Munchkin bridges **Neovim** and local AI coding agents (starting with **Antigravity / `agy`**, extensible to **Claude Code** and **Codex**) through a structured, directory-backed issue workflow—without ever interrupting or replacing the user's normal terminal chat.

- **Eliminate User Disorientation:** Human-facing issue YAMLs stay minimal, readable, and single-block editable. Internal machine bookkeeping never clutters issue files.
- **Canonical Terminal Chat:** The user can converse freely in the live `agy` terminal window at any time, switch away, keep windows side-by-side, or compose in Neovim and "kick" the live window without closing it.
- **Single Source of Truth:** The living `.munchkin/` directory tree and its YAML files **are** the system state. There is **no** derived `issues.json` index file; queries scan `.munchkin/` directly via the local MCP server and shared core.
- **Strict Mutation Boundary:** Agents **never** edit `.munchkin/` files directly (enforced by `PreToolUse` hooks). Every agent mutation goes through typed local stdio MCP tool calls (`munchkin_*`). Users may edit YAMLs directly on disk (or via future Neovim UI).
- **Single Point of Entry per State Transition:** Every lifecycle move (`issues/` → `staged/`, `staged/` → `fixed/`, `fixed/` → `staged/`, ownership transfer) has exactly one authoritative command.
- **Token Efficiency:** Same-conversation kicks send compact issue-ID pointers rather than re-injecting summaries the model already knows; reassigned issues inject `issue_summary` and `proposed_fix`; `:MunchkinProcess` skips any `staged/` YAML whose `staging_comments` have not changed since the last run.

---

## 2. Repository & Directory Layout

By default, all Munchkin files inside a target repository are **local-only** and automatically added to `.git/info/exclude` so `git status` and tracked `.gitignore` / `AGENTS.md` files stay completely clean.

### `.munchkin/` (Living State)

```text
.munchkin/
├── .state.json                   # Internal machine bookkeeping (never user-facing)
├── consults/
│   └── <id>.convo.txt            # Async cross-agent transcript per issue (survives moves/transfers)
└── <agent>/                      # Created lazily (agy/, claude/, codex/, ...)
    └── <convo_id>/
        ├── issues/
        │   └── <id>-<slug>.yaml  # Proposed issues awaiting :MunchkinStage
        ├── staged/
        │   └── <id>-<slug>.yaml  # Staged issues (edits unlocked; awaits review/:MunchkinProcess/:MunchkinApprove)
        └── fixed/
            └── <id>-<slug>.yaml  # Approved issues (reopenable via :MunchkinReopen)
```

### `.agents/plugins/munchkin/` (`agy`) & Claude Code (`.claude/` + `.mcp.json`)

For `agy`, Munchkin installs a self-contained native plugin under `.agents/plugins/munchkin/` rather than mutating tracked root `AGENTS.md` or the user's own `.agents/hooks.json`:

```text
.agents/plugins/munchkin/
├── plugin.json                   # Plugin manifest
├── mcp_config.json               # Local stdio MCP server registration (munchkin_*)
├── hooks.json                    # Lifecycle hooks (SessionStart, PreToolUse, PostToolUse, PreInvocation, Stop)
└── rules/
    └── AGENTS.md                 # Contract instructions loaded automatically by agy when plugin is active
```

For **Claude Code (`claude`)**, `:MunchkinInit` / `:MunchkinRestart` also merge non-destructively (without clobbering user entries):

- `.claude/rules/munchkin.md` — Contract instructions pointing Claude directly at `mcp__munchkin__munchkin_*`.
- `.mcp.json` — Merges the `"munchkin"` stdio server under `mcpServers` (preserving existing servers; excluded in `.git/info/exclude` unless already git-tracked).
- `.claude/settings.local.json` — Adds `"munchkin"` to `enabledMcpjsonServers` and appends `munchkin.cli hook --agent claude` handlers under `hooks` (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`), preserving existing user settings and hooks.

- **Surgical removal:** `:MunchkinClear` strips only Munchkin's managed blocks, hook entries, and server registrations so user-owned `.mcp.json`, `.claude/settings.local.json`, `AGENTS.md`, and `.agents/hooks.json` stay intact (deleting `.mcp.json` or `.claude/settings.local.json` only if empty).

---

## 3. Issue Identity & Human-Facing YAML Schema

### Issue Identity
- **`id`:** Global monotonic integer starting at `0` (`0, 1, 2, ...`), unique across all agents and conversations in the repository for the duration of the session (reset only on `:MunchkinClear`).
- **Ownership:** Current owner `(agent, convo_id)` and bucket (`issues`, `staged`, `fixed`) are encoded directly by the file's directory path: `.munchkin/<agent>/<convo_id>/<bucket>/<id>-<slug>.yaml`.
- **`model` omitted:** Model names are intentionally omitted from the issue schema.

### `issues/` YAML Fields

```yaml
id: 0
title: "Fix data leaks"
fixed: false
# Optional: set only when assigning to a different (agent, convo_id)
assignee:
  agent: agy
  convo_id: "<target-convo-id>"
ownership_history: []             # Chronological list of prior { agent, convo_id } owners
issue_summary: |
  Concise summary of the problem.
proposed_fix: |
  Concise summary of the proposed solution.
```

### Additional `staged/` YAML Fields

Added/initialized when `:MunchkinStage` moves the file from `issues/` to `staged/`:

```yaml
files_touched: []                 # List of repo-relative file paths modified for this issue
staging: |
  Concise summary of changes made / current implementation status.
staging_comments: |
  User review notes (single editable block).
```

### Internal Bookkeeping (`.munchkin/.state.json`)

Kept strictly out of YAML files to prevent user disorientation:
- `paused` (`bool`): Whether Munchkin enforcement hooks are paused repo-wide.
- `paused_sessions` (`list[str]`): Optional list of `<agent>:<convo_id>` session keys individually paused.
- `next_issue_id` (`int`): Global monotonic counter (starts at `0`).
- `sessions`: Live session/terminal registry keyed by `(agent, convo_id)` (PID, terminal adapter, window/pane ID, `cwd`, `run_state`, last-seen timestamp).
- `last_processed_comments_hash`: Map of `issue_id -> sha256(staging_comments)` for `:MunchkinProcess` change detection.
- `pending_updates`: Map of `issue_id -> bool` (set on `:MunchkinStage` / `:MunchkinProcess` kick, cleared when `munchkin_update_staging` runs).
- `dispatch_queue`: Per-session FIFO list of outbound prompts queued while an agent is busy, auto-flushed on `Stop` (when live) or drained inline after headless runs complete.
- `consults`: Async consultation state (open awaits exempting `Stop`, round/hop counters, queued inbox replies awaiting `PreInvocation`).

---

## 4. Environment Lifecycle & Neovim Commands

Every state transition has a single authoritative entry point.

| Command | Behavior & Invariants |
| :--- | :--- |
| **`:MunchkinInit`** | Initializes `.munchkin/` (`.state.json` with `paused: false`, `next_issue_id: 0`), installs `.agents/plugins/munchkin/` (`agy`) and Claude Code config (`.claude/rules/munchkin.md`, `.claude/settings.local.json`, `.mcp.json`), and adds local-only entries to `.git/info/exclude` (excluding `.mcp.json` only when untracked). |
| **`:MunchkinRestart[!]`** | Refreshes `.agents/plugins/munchkin/` and Claude Code plugin config (when changed), hot-reloads live stdio MCP server modules (`SIGUSR1` + `mcp_reload_seq` + `notifications/tools/list_changed`; servers also auto-reload on source edits or unknown-tool calls) without dropping active agent pipes, and restarts the Neovim watcher. `!` (`SIGTERM`) is only for orphaned processes — never run it during a live agent session. |
| **`:MunchkinPause [convo]`** | Valid only when initialized. Sets `paused: true` repo-wide (or adds the resolved conversation to `paused_sessions`). Paused hooks pass through so targeted agent(s) behave as normal. |
| **`:MunchkinResume [convo]`** | Valid only when initialized. Clears repo-wide `paused` and `paused_sessions` (or removes the resolved conversation from `paused_sessions`), restoring hook enforcement. |
| **`:MunchkinClear[!]`** | Destroys `.munchkin/` and `.agents/plugins/munchkin/`, removes `.claude/rules/munchkin.md` and Munchkin entries from `.claude/settings.local.json`, `.mcp.json`, `.git/info/exclude`, `AGENTS.md`, and `.agents/hooks.json` without deleting user-owned files or settings. |
| **`:MunchkinStage [-all \| <id...>]`** | 1. **Pre-flight check first:** verifies target `(agent, convo_id)` is dispatchable. If unreachable (e.g., open in an unsupported terminal), aborts cleanly and leaves the YAML in `issues/`.<br>2. Moves `issues/` → `staged/` (moving into `assignee`'s `<agent>/<convo_id>/staged/` folder if reassigned, appending prior owner to `ownership_history`).<br>3. Initializes `files_touched`, `staging`, and `staging_comments`.<br>4. Marks `pending_updates[id] = true`.<br>5. Sends one batched kick per target `(agent, convo_id)` (compact ID pointer for same convo; includes `issue_summary` + `proposed_fix` for reassigned or previously transferred issues). Serialized across distinct `(agent, convo_id)` pairs in v1. |
| **`:MunchkinProcess [-all \| <id...>]`** | 1. **Never moves issues to `fixed/`:** if any targeted YAML has `fixed: true`, flags/warns the user to use `:MunchkinApprove` instead.<br>2. Hashes `staging_comments` and compares against `last_processed_comments_hash`; skips any YAML with unchanged comments.<br>3. Pre-flight checks target reachability, marks `pending_updates`, updates hashes, and sends a batched kick per `(agent, convo_id)` (serialized across distinct convos in v1). |
| **`:MunchkinApprove [-all \| <id...>]`** | Single entry point to close issues: sets `fixed: true` and moves `staged/` → `fixed/`. Accepts `-all` or one/more issue IDs (e.g., `:MunchkinApprove 1 2`). |
| **`:MunchkinReopen <id...>`** | Reopens completed issues: sets `fixed: false` and moves `fixed/` → `staged/`. |
| **`:MunchkinTransfer <id> <agent> <convo_prefix>`** | Explicitly reassigns an issue (resolving unique conversation ID prefixes): moves the YAML to `<agent>/<convo_id>/<current_bucket>/`, appends the previous `{agent, convo_id}` to `ownership_history`, and clears stale `pending_updates` on the previous owner. |
| **`:MunchkinStatus` / `:MunchkinIssues`** | Displays current initialization state, counts, and live sessions, or opens the two-pane interactive issue UI (`Pending`/`Staged`/`Fixed` on LHS, `<Space>` queues `[STAGE]`/`[APPROVE]`/`[RE-STAGE]`, `x`/`X` queues `[DROP]`, `<CR>` focuses RHS card with inline expandable **Conversation** box and `Your Message` prompt where `<CR>` kicks issue-scoped `chat`, `c` batch-submits queued actions). |
| **`:MunchkinIssue`** | Opens an interactive floating composer listing known agent sessions from `.munchkin/.state.json` (`<Space>` radio select), validates a non-empty issue description, and kicks it on `<CR>` so the agent investigates and specs out the issue via `munchkin_create_issue`. |
| **`:MunchkinBoard` / `:MunchkinDiff [id]`** | `:MunchkinBoard` aliases `:MunchkinIssues`; `:MunchkinDiff` opens a working-tree `git diff` scratch buffer scoped to an issue's `files_touched`. |

### Direct User Deletion (`rm`)
- If the user deletes any YAML directly on disk (or via Neovim), filesystem reconciliation cleanly drops stale entries from `pending_updates`, `last_processed_comments_hash`, and active consult state in `.state.json`.

---

## 5. Edit-Lock Invariant & Agent Hook Enforcement

Configuration lives in `.agents/plugins/munchkin/hooks.json` (`agy`) and `.claude/settings.local.json` (`claude`, calling `munchkin.cli hook --agent claude <Event>`), backed by `.agents/plugins/munchkin/rules/AGENTS.md` and `.claude/rules/munchkin.md`.

### Edit-Lock Rule
- In normal chat, project code edits (`edit_file`/`write_file` on `agy`; `Edit`/`Write`/`MultiEdit`/`NotebookEdit` on `claude`) are **blocked** whenever `<agent>/<convo_id>/staged/` is empty (a future `direct_stage` flag may relax this).
- Once an issue is in `staged/`, edits remain **unlocked** while any issue sits in `staged/` so direct terminal feedback works seamlessly.

### Hook Responsibilities

| Hook | Behavior |
| :--- | :--- |
| **`SessionStart`** *(refreshed on `PreInvocation`/`UserPromptSubmit`/`Stop`)* | Records/refreshes `{ agent, convo_id, pid, terminal, window_id, cwd }` in `.state.json` (skipping subagents with `rootConversationId` or Claude `agent_id`). For `agy`, stamps a readable conversation handle via `ConversationService/UpdateConversation` (`annotations.title`) if unset. |
| **`PreToolUse`** | • **If paused:** immediate `"allow"` pass-through (`agy`) or `{}` (`claude`, preserving Claude's own permission mode).<br>• **Always (while active):** hard `"deny"` any direct file write or mutating shell (`run_command`/`Bash`) targeting `.munchkin/`, `.agents/plugins/munchkin/`, or `.claude/rules/munchkin.md` (read-only exclusion patterns like `find . -not -path './.munchkin*'` and `2>/dev/null` are allowed).<br>• **Gated MCP calls:** `"force_ask"` (`agy`) / `permissionDecision: "ask"` (`claude`) interactively (`"deny"` headlessly) on `munchkin_mark_fixed`, `munchkin_drop_issue`, and `munchkin_ask_agent`. Safe `mcp__munchkin__munchkin_*` calls inject `agent` + `convo_id` via `updatedInput` (Claude) or `overwrite` (`agy`).<br>• **When `staged/` is empty:** hard `"deny"` project file edits; read-only shell passes through; non-read-only shell asks confirmation.<br>• **When `staged/` is non-empty:** project edits unlocked, with a cross-agent file-collision soft lock (`"ask"` interactively, `"deny"` headlessly) if another conversation's staged issue already lists that file in `files_touched`. |
| **`PostToolUse`** | Captures file paths modified by `agy`/`claude` file-write tools into `files_touched`, and marks active backgrounded commands/subagents (`run_in_background`, `IsDaemon`, `invoke_subagent`) so `Stop` lets the agent wait for completion notifications. |
| **`PreInvocation`** / **`UserPromptSubmit`** | Clears completed turn background-task wait flags and injects queued async consult replies (`injectSteps` for `agy`; `hookSpecificOutput.additionalContext` for Claude `UserPromptSubmit`) before the model runs. |
| **`Stop`** | Blocks turn exit (`{"decision": "continue", ...}` for `agy`; `{"decision": "block", ...}` for `claude`, bounded by `MAX_STOP_RETRIES`) **only** when this `(agent, convo_id)` still owns unaddressed work: staged `pending_updates[id]`, pending `pending_replies[id]`, active `interrogations`, or `pending_assessments`, and no background task exemption (`bg_task_awaits`) applies. Normal exploratory chat exits freely. |

---

## 6. Local Stdio MCP Server (`munchkin_*` Tools)

All agent reads/mutations of `.munchkin/` go through a local stdio MCP server configured in `.agents/plugins/munchkin/mcp_config.json`, backed by the same core library/binary used by Neovim:

- `munchkin_create_issue`: Allocates the next global `id` from `.state.json` and writes `<id>-<slug>.yaml` into `.munchkin/<agent>/<convo_id>/issues/` (with optional `user_message` logged to `consults/<id>.convo.txt` and optional `assignee_agent`/`assignee_convo_id`).
- `munchkin_list_issues` / `munchkin_search_issues`: Scans `.munchkin/` directly and returns compact matching metadata (replaces `issues.json`).
- `munchkin_get_issue`: Reads the full YAML (and consult transcript if present) for a given `id`.
- `munchkin_update_staging`: Updates `staging`, `files_touched`, and clears `pending_updates[id]` (supports single `{issue_id, staging, files_touched?}` or batch `{"updates": [...]}`).
- `munchkin_sync_comments`: Syncs terminal-side feedback into `staging_comments` **and** updates `last_processed_comments_hash` so `:MunchkinProcess -all` will not wastefully re-kick unchanged comments.
- `munchkin_mark_fixed`: Requests user approval (`force_ask` in `PreToolUse`) to move a staged issue to `fixed/`.
- `munchkin_drop_issue`: Requests user approval (`force_ask` in `PreToolUse`) to delete an obsolete or superseded issue YAML and reconcile `.state.json`.
- `munchkin_ask_agent`: Gated by `force_ask`; dispatches an asynchronous consultation (`issue_id`, `target_agent`, `target_convo_id`, `question`, optional `caller_agent`/`caller_convo_id`) via `consults/<id>.convo.txt`.
- `munchkin_reply_consult`: Appends a reply (`issue_id`, `reply_to_agent`, `reply_to_convo_id`, `answer`, optional `responder_agent`/`responder_convo_id`—never falling back to issue owner) to `consults/<id>.convo.txt` and dispatches/queues delivery back to the requesting agent.
- `munchkin_log_reply`: Appends a concise agent reply (and optional terminal-side `user_message`) to `consults/<id>.convo.txt` and clears `pending_replies[id]`.
- `munchkin_get_intent`: Reads the active formalized repo intent corpus from `.munchkin/intent.yaml`.
- `munchkin_interrogate_ask`: Poses one adaptive yes/no question (`session_id`, `question`, optional `obsolete_intent_id`) in an active `:MunchkinInterrogate` loop (hard cap of 20 questions).
- `munchkin_interrogate_finish`: Finalizes an active interrogation session (`session_id`, `summary`, optional `add_intents`/`update_intents`/`discard_intents`, optional issue spec refinements). Enforces that any entry in `discard_intents` was explicitly confirmed `"yes"` via `munchkin_interrogate_ask(obsolete_intent_id=...)`.
- `munchkin_record_assessment`: Persists calibrated `intent_score` (0–100), `bug_confidence` (0–100), `summary`, `intent_gaps`, and `bug_risks` (single or batch `entries=[...]`) into `.munchkin/assess.json` with SHA-256 file & `.munchkin/intent.yaml` hashes.

---

## 7. Dispatch & Terminal Transport Matrix

Terminal interaction sits behind a pluggable adapter interface (`find_session`, `is_alive`, `send`), with **Kitty** implemented first (`kitten @ ls`, `kitten @ send-text --bracketed-paste=enable --stdin`, short delay, `kitten @ send-key enter`), extensible later to **tmux**, **WezTerm**, and **Neovim `:terminal`**.

### 3-Branch Dispatch Matrix (Checked During Pre-Flight)

1. **Live agent on `<convo_id>` in a controllable terminal (verified live in `foreground_processes`):**
   - If idle: kick live via PTY bracketed paste + delayed `Enter`.
   - If busy (`running` / `awaiting_permission`): enqueue the prompt into `.munchkin/.state.json`'s `dispatch_queue` and auto-flush (batched FIFO) as soon as its `Stop` hook marks the session idle.
2. **Live agent on `<convo_id>` in an uncontrollable/unsupported terminal:**
   - **Refuse pre-flight** and report clearly. Never spawn a parallel headless `--resume -p` against an already-open conversation. User can close that terminal (allowing headless dispatch) or `:MunchkinTransfer` ownership.
3. **No live agent process running `<convo_id>`:**
   - Dispatch headlessly in the background: `agy --resume <convo_id> -p "<msg>"` (or `claude --resume <convo_id> -p --permission-mode acceptEdits ... -- "<msg>"`), with non-interactive MCP tool allowlisting so the user can `/resume` into it anytime later. If another headless run for `(agent, convo_id)` is already active, enqueue into `dispatch_queue` and drain immediately once the active run releases its lock.

---

## 8. Asynchronous Cross-Agent Consultation (`consults/<id>.convo.txt`)

Consultations are **non-blocking** so multiple agents can be kicked in parallel and reply out of order:

1. Calling agent invokes `munchkin_ask_agent(issue_id, target_agent, target_convo_id, question)` (approved via `force_ask`).
2. Tool appends `<caller_agent> (<caller_convo_id>): <question>` to `.munchkin/consults/<id>.convo.txt`, marks the caller's consult await state (exempting it from `Stop` trapping), dispatches to the target using the Section 7 matrix, and returns immediately.
3. Target agent investigates and calls `munchkin_reply_consult(issue_id, reply_to_agent, reply_to_convo_id, answer)`, which appends `<target_agent> (<target_convo_id>): <answer>` to `.munchkin/consults/<id>.convo.txt`.
4. If the caller is idle in a controllable terminal or offline, the reply is kicked back immediately; if the caller is currently busy in a turn, the reply is queued in `.state.json` and injected on its next `PreInvocation`.
5. Consultations enforce a bounded round/hop cap to prevent infinite agent-to-agent loops.

---

## 9. Adaptive Interrogation (`:MunchkinInterrogate`) & Repo Intent Corpus

1. **Scope:**
   - `:MunchkinInterrogate` (no arg) opens an agent picker and runs against the whole repository codebase, persisting active architectural/behavioral decisions to `.munchkin/intent.yaml` (with an append-only Q&A audit log at `.munchkin/intent.log.txt`).
   - `:MunchkinInterrogate <id>` (or `i` on a row in `:MunchkinBoard`) targets that issue's owning conversation, appending the Q&A transcript to `.munchkin/consults/<id>.convo.txt` and tightening the issue YAML (`issue_summary`, `proposed_fix`, or `staging`).
2. **Adaptive 1-by-1 Loop (Hard Cap 20):**
   - Each turn, the agent calls `munchkin_interrogate_ask` with one yes/no question and ends its turn.
   - The Neovim overlay accepts `y` (Yes), `n` (No), `e` (free-text clarification/override note), or `q` (stop early & save answers collected so far).
   - Python strictly rejects Q21 and transitions to `closing` at Q20 (or on early exit after >=1 answered question) so the agent finalizes via `munchkin_interrogate_finish`.
   - `Stop` hook traps agents in `awaiting_agent` or `closing` until they either pose the next question or finalize; `awaiting_user` turns pass through cleanly.
3. **Confirmed Invalidation of Obsolete Intent:**
   - `.munchkin/intent.yaml` keeps only currently valid repo intent entries (`id`, `topic`, `statement`, `source_convo`, `updated_at`) so agents do not burn context tokens on dead decisions.
   - When newer code/features render an existing entry `#k` obsolete or redundant, the agent confirms removal via `munchkin_interrogate_ask(..., obsolete_intent_id=k)`. `munchkin_interrogate_finish` forbids discarding any entry not explicitly confirmed `"yes"` by the user, and logs discard reasons to `.munchkin/intent.log.txt`.

---

## 10. Health Assessment (`:MunchkinAssess`)

1. **Scope:**
   - `:MunchkinAssess [path]` runs a fresh assessment across the entire repo (default `.`), a folder (recursively), or a single file, and opens the two-pane explorer immediately.
   - `:MunchkinAssess -i [path]` opens the two-pane recursive tree explorer using cached assessments without auto-dispatching (`<CR>` toggles directory fold or focuses RHS detail, `\`/`<Left>` jumps to parent directory, `<Right>` expands/enters, `<Space>` toggles target queue `[x]` from LHS or RHS, `o` toggles persistent `[i]` ignore, `a` toggle-queues all non-ignored targets in current scope, `c` submits queued targets in batch, `i` launches focused `:MunchkinInterrogate`, `m` switches sticky model/agent, `e` opens file in edit pane).
2. **Calibrated Scoring & Staleness:**
   - Each assessed file stores `intent_score` (0–100, penalizing unexplained/contradictory code vs. `.munchkin/intent.yaml`), `bug_confidence` (0–100), `health_score` (average), `intent_gaps`, `bug_risks`, `file_hash`, and `intent_hash` in `.munchkin/assess.json`.
   - Directory health bars roll up deterministically from descendant file scores (`assessed_files / total_files`). Any file modification or `.munchkin/intent.yaml` change automatically marks affected entries and ancestor folders `stale`.
   - `Stop` hook enforces recording via `munchkin_record_assessment` while `pending_assessments` holds an active run for that conversation.

---

## 11. Step 0 Pre-Implementation Verification Items

Before writing production plugin/server code:
1. **Hook environment inheritance check:** Verify empirically whether `agy`'s `SessionStart` hook subprocess inherits `KITTY_WINDOW_ID` / `KITTY_LISTEN_ON` / `ppid`, or whether Kitty window matching must fall back to `kitten @ ls` (`cwd` + `foreground_processes`).
2. **Kitty PTY submission timing check:** Smoke-test `kitten @ send-text --bracketed-paste=enable --stdin` + delay + `kitten @ send-key enter` on a live `agy` Kitty window.
3. **Core / MCP language decision:** Select the implementation language for the shared core CLI + stdio MCP server (e.g., Python, Go, or Rust) alongside Lua for the Neovim plugin.
