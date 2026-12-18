<p align="center">
  <img src="assets/munchkin.png" width="160" alt="Munchkin mascot" />
</p>

<h1 align="center">munchkin</h1>

<p align="center">
  Stop herding AI coding agents across five terminal tabs while cleaning up diffs you never asked for.
</p>

---

## What is this?

Working with multiple AI coding sessions at once breaks down in two predictable ways:

1. **Premature edits:** You ask an agent to investigate something and it immediately rewrites 8 files before you even agree with the diagnosis.
2. **Thread soup & terminal disorientation:** You run 2–3 agents across different issues (or juggle multiple bugs in one warm agent session) and immediately lose track of which terminal owns what, which fix was actually verified, and which conversation a follow-up belongs to.

Most multi-agent tools try to solve this by throwing each task into an isolated git worktree + Electron GUI and letting agents rip in parallel, leaving you to sort through huge diffs later. **Munchkin takes the opposite bet:**

- **Hooks lock edits before staging.** Until you approve a short YAML spec, agents can explore freely (read files, grep, run read-only shell checks) but cannot mutate project code. You review a 5-line plan instead of a 500-line wrong turn.
- **Plain files are the state machine.** Issues live under `.munchkin/<agent>/<convo_id>/{issues,staged,fixed}/*.yaml` and per-issue conversation threads live under `.munchkin/consults/<id>.convo.txt`. No database, no daemon lock-in, zero external dependencies.
- **Review and steer from Neovim.** One two-pane board (`:MunchkinBoard`) keeps your queue, diffs, agent staging summaries, and issue-scoped chats right next to your code—and kicks replies directly back into live terminal panes (`tmux`, `kitty`, `wezterm`) or headless runs.

---

## Why it's nice

- **Built to be paused:** Not every fix needs a ticket. Hit `:MunchkinPause` (repo-wide or for a single session) whenever you want to riff 1-on-1 in the terminal with zero ceremony, and `:MunchkinResume` when you're juggling multiple threads again.
- **Zero-disorientation issue threads on warm sessions:** Instead of burning cold-start tokens spinning up a new conversation per tiny bug, one warm agent can hold multiple issues while `:MunchkinBoard` splits each issue into its own framed card and scrollable `Conversation` history.
- **Pre-flight & collision safety:** Munchkin tracks `files_touched` across staged issues and warns if two agents are editing the same file. When you stage or chat on an issue, pre-flight checks route to the live terminal pane if the agent is idle there, queue into `dispatch_queue` and auto-flush on `Stop` if the agent is mid-turn (or drain after an active headless run), run `agy --resume` or `claude --resume -p` headlessly if no terminal holds it, or block safely with an actionable transfer option if it's stuck in an uncontrollable shell.
- **Cross-agent handoffs:** Reassign any issue cleanly across agents/conversations (`:MunchkinTransfer`) with full `ownership_history`, or let agents consult each other asynchronously via `.munchkin/consults/<id>.convo.txt`.
- **Health radar & adaptive interrogation (`:MunchkinAssess` + `:MunchkinInterrogate`):** Spot silent drift across your repo with a two-pane health explorer (`:MunchkinAssess -i`) that scores **Intent Clarity** separately from **Bug Confidence** and flags modified/stale files automatically via SHA-256 hashes. Press `i` on any low-clarity target to run a 1-by-1 yes/no `:MunchkinInterrogate` loop that saves settled rules into `.munchkin/intent.yaml` (and confirms before discarding obsolete ones).
- **Stupidly fast & native to Neovim:** Pure stdlib Python backend + persistent stdio `--worker` IPC (~1–2ms UI round-trips) + `uv`-based statusline & file-watcher debouncing + reversible, surgical cleanup (`:MunchkinClear` removes `.munchkin/` and plugin hooks without touching your own `AGENTS.md` or user hooks).

---

## How it fits together

Under the hood, Munchkin has no database and no custom background daemon—the whole protocol lives in plain-text files under `.munchkin/` (kept local via `.git/info/exclude`), and Neovim sits on top as an interactive overlay.

### 1. Issue YAMLs (`.munchkin/<agent>/<convo_id>/{issues,staged,fixed}/<id>-<slug>.yaml`)
Every issue is one YAML file owned by a specific `<agent>/<convo_id>` conversation, with a globally unique, monotonically increasing `<id>`. **The directory bucket *is* the state machine:**

- `issues/` — proposed specs (`title`, `issue_summary`, `proposed_fix`, `ownership_history`). While a conversation has nothing in `staged/`, hooks block edits to project files so agents can investigate and write specs without mutating your codebase.
- `staged/` — work you've approved to implement. Moving an issue here unlocks edits for that conversation and tracks `files_touched`, the agent's `staging` summary, your `staging_comments`, and a `fixed` flag.
- `fixed/` — approved, completed issues (still reopenable back into `staged/` whenever something needs another pass).

Reassigning an issue (`:MunchkinTransfer`) moves its YAML into the target conversation's matching bucket and appends the previous owner to `ownership_history`. Agents mutate these files exclusively through Munchkin's MCP tools while everything stays human-readable on disk.

### 2. Conversation logs (`.munchkin/consults/<id>.convo.txt`) & Intent Corpus (`.munchkin/intent.yaml`)
A warm agent session often juggles multiple issues inside one long terminal chat, which turns into thread soup quickly. Each issue therefore keeps its own append-only transcript at `.munchkin/consults/<id>.convo.txt`.

Everything tied to that issue lands there in chronological order: the initial user prompt that triggered it, spec/staging updates, inline replies from the board (enforced via `munchkin_log_reply`), and async cross-agent consults (`munchkin_ask_agent` / `munchkin_reply_consult`). You get clean, issue-scoped context without paying cold-start tokens for a fresh session on every bug.

Repo-wide decisions live separately in a formalized active corpus at `.munchkin/intent.yaml` (with an append-only Q&A and discard audit log at `.munchkin/intent.log.txt`), built and evolved via `:MunchkinInterrogate`. Any agent can read settled repo intent via `munchkin_get_intent`, and obsolete entries can only be discarded after you explicitly answer `yes` to a `obsolete_intent_id` confirmation question.

### 3. Health assessments (`.munchkin/assess.json`)
Each assessed source file records two orthogonal calibrated scores—`intent_score` (0–100, how clearly its behavior/thresholds match `.munchkin/intent.yaml` and context) and `bug_confidence` (0–100, how confident the model is that it's bug-free)—alongside concrete `intent_gaps`, `bug_risks`, the file's SHA-256 `file_hash`, and `.munchkin/intent.yaml`'s `intent_hash`.

Directory health bars roll up deterministically from their descendant files, and whenever you edit a file or update repo intent, affected files and ancestor folders automatically flip to `stale` so cached scores never mislead you.

### 4. State JSON (`.munchkin/.state.json`)
A single JSON file—serialized under `.munchkin/.lock` (`fcntl.flock`)—handles the runtime coordination that doesn't belong inside individual issue YAMLs:

- **Counters & pause controls:** `next_issue_id`, `next_interrogate_id`, repo-wide `paused`, and per-conversation `paused_sessions`.
- **Live session registry (`sessions`):** tracks each conversation's PID, terminal (`tmux`, `kitty`, `wezterm`), window/pane ID, and run state so pre-flight checks know whether to send input to a live idle pane, resume headlessly via `agy --resume` / `claude --resume -p`, or refuse safely with a transfer hint.
- **Hook gates & bookkeeping:** `pending_updates`, `pending_replies`, `pending_assessments`, active `interrogations`, and `dispatch_queue` drive the `Stop` hook so agents don't forget to summarize staged work, log replies, record assessment scores, or finish/ask the next interrogation question (with `bg_task_awaits` so waiting on async background tasks doesn't false-trigger, and auto-flushing queued requests as soon as the agent goes idle), while `last_processed_comments_hash`, `consults`, and `mcp_reload_seq` / `mcp_pids` handle dedup, consult inboxes, and in-place MCP hot-reloads.

### 5. The Neovim overlay
You never have to hand-edit `.munchkin/` files or hunt across terminal tabs. The Neovim plugin maps those on-disk files directly into fast, keyboard-driven views next to your code:

- **`:MunchkinBoard` (`:MunchkinIssues`)** projects the `issues/`, `staged/`, and `fixed/` directories into a left-hand queue (`<Left>`/`<Right>` switches buckets, `<Space>` queues `Stage`/`Approve`/`Re-stage`) and renders the selected YAML as a clean framed card on the right—embedding `.munchkin/consults/<id>.convo.txt` as an inline expandable **Conversation** box where you can scroll history and reply directly (`<CR>` kicks immediately; `c` flushes queued actions; `i` interrogates the selected issue).
- **`:MunchkinAssess [-i] [path]`** projects `.munchkin/assess.json` into a two-pane recursive tree health explorer (`<CR>` folds/unfolds folders or focuses RHS, `\`/`<Left>` jumps to parent folder, `<Space>` queues a target `[x]`, `o` persistently toggles `[i]` ignore, `a` queues all non-ignored targets in scope, `c` submits queued targets, `i` launches `:MunchkinInterrogate` focused on that target's `intent_gaps`, `m` cycles model/agent, `e` opens the file in a code split).
- **`:MunchkinInterrogate [id]`** opens a centered 1-by-1 adaptive yes/no modal (`y`/`n`/`e` clarification note/`q` stop & save/`X` force-abort, capped at 20 questions) for settling repo-wide `.munchkin/intent.yaml` or tightening an issue spec.
- **`:MunchkinIssue`** opens a floating composer backed by `.state.json`'s `sessions` so you can pick an agent, describe a task, and dispatch it without leaving your code buffer.
- **`:MunchkinDiff`** reads `files_touched` from the issue YAML and opens a scoped working-tree `git diff` split on the right.
- **`statusline()`** watches `.munchkin/` asynchronously via `uv` and surfaces live session, pause, and bucket counts with zero subprocess overhead.

Under the hood, Lua talks to a persistent stdio Python `--worker` process (~1–2ms UI round-trips) while every mutation goes through the exact same atomic Python store—so the files on disk remain the single source of truth.

See [PROTOCOL.md](PROTOCOL.md) for the complete protocol spec and [AGENTS.md](AGENTS.md) for contributor/testing rules.

---

## Screenshots

### Two-pane Issue Board (`:MunchkinBoard`)
Switch columns (`Pending` / `Staged` / `Fixed`) with `<Left>`/`<Right>`, queue actions straight from the LHS with `<Space>`, inspect framed cards on the RHS, and batch-submit with `c`.
![Munchkin Issue Board](assets/board.png)

### Inline Conversation & History
Move down into **Conversation** on any issue card to auto-expand its transcript and reply inline (`<CR>` sends immediately while preserving queued LHS actions; `<C-j>`/`<S-CR>` adds newlines).
![Munchkin Inline Issue Conversation](assets/conversation.png)

### Floating Issue Composer (`:MunchkinIssue`)
Pick any live or previous agent session and kick a new issue request straight from your code buffer so the agent investigates and specs it out.
![Munchkin New Issue Composer](assets/composer.png)

### Oil-Style Health Explorer (`:MunchkinAssess -i`)
Browse recursive **Intent Clarity**, **Bug Confidence**, and harmonic-mean health bars directory-by-directory (`<CR>` fold/focus, `\`/`<Left>` parent, `<Space>` queue, `a` queue all, `c` submit, `m` cycle model, `i` interrogate gaps, `[stale]` flagged automatically on file/intent edits).
![Munchkin Health Explorer](assets/assess.png)

### Adaptive Interrogation Modal (`:MunchkinInterrogate`)
Answer crisp 1-by-1 yes/no questions (`y`/`n`/`e` note/`q` stop & save/`X` force-abort) to settle repo-wide `.munchkin/intent.yaml`, refine issue specs, and confirm discarding obsolete entries.
![Munchkin Adaptive Interrogation](assets/interrogate.png)

---

## Quick Start

Install with `lazy.nvim` (or add the plugin root to `runtimepath` and call `require("munchkin").setup()`):

```lua
{
  dir = vim.fn.stdpath("config") .. "/local/munchkin",
  lazy = false,
  config = function()
    require("munchkin").setup()
  end,
}
```

Typical loop inside a git repo:
1. Run `:MunchkinInit` once (wires `.munchkin/`, `.agents/plugins/munchkin/`, Claude Code config `.mcp.json` / `.claude/`, and `.git/info/exclude`).
2. Chat with your agent or send a task with `:MunchkinIssue` — it proposes specs via `munchkin_create_issue`.
3. Open `:MunchkinBoard`, review cards, queue `<Space>`, submit with `c`, and inspect diffs with `d` (`:MunchkinDiff`).
4. Iterate inline via the card's `Conversation` box or `:MunchkinProcess`, then approve into `fixed/` (or hit `:MunchkinPause` anytime to disable hooks temporarily).
5. Run `:MunchkinAssess` (or `:MunchkinAssess -i` to browse cached bars) after a sprint to catch low-clarity or buggy modules, press `i` to settle intent via `:MunchkinInterrogate`, and queue re-checks with `<Space>` or `a`, then submit with `c`.

---

## Commands

- `:MunchkinInit` — Initialize `.munchkin/`, `.agents/plugins/munchkin/` (`agy`), `.mcp.json` + `.claude/{rules/munchkin.md,settings.local.json}` (`claude`), and `.git/info/exclude`.
- `:MunchkinRestart[!]` — Refresh agent plugin bundles (when changed) and trigger an in-place MCP hot-reload (`notifications/tools/list_changed`); MCP servers also auto-reload on Python source edits. Use `!` (`SIGTERM`) only to clean up orphaned processes, never during a live session (restart the agent cleanly instead). Also restarts the Neovim watcher.
- `:MunchkinStage [-all | <id...>]` — Pre-flight check target convos, move `issues/` → `staged/`, and kick agents.
- `:MunchkinProcess [-all | <id...>]` — Kick `staged/` issues whose `staging_comments` changed since last run (flags `fixed: true` without moving).
- `:MunchkinApprove [-all | <id...>]` — Mark `fixed: true` and move `staged/` → `fixed/`.
- `:MunchkinReopen <id...>` — Mark `fixed: false` and move `fixed/` → `staged/`.
- `:MunchkinTransfer <id> <agent> <convo_prefix>` — Reassign issue ownership (supports unique conversation ID prefixes) and append `ownership_history`.
- `:MunchkinPause [convo_prefix]` / `:MunchkinResume [convo_prefix]` — Pause/resume hook enforcement repo-wide or for one conversation.
- `:MunchkinClear[!]` — Destroy Munchkin state and plugin bundle cleanly (without deleting user `AGENTS.md` or user hooks).
- `:MunchkinStatus` — Show environment state, live sessions, and issue counts.
- `:MunchkinIssue` — Open the interactive floating issue composer (select a known agent session with `<Space>`, write a description, and press `<CR>` to kick it to the agent to investigate and spec via `munchkin_create_issue`).
- `:MunchkinInterrogate [id]` — Launch an adaptive 1-by-1 yes/no interrogation overlay (max 20 questions; `y`/`n`/`e` note/`q` stop & save/`X` force-abort). With no argument, interrogates repo-wide intent into `.munchkin/intent.yaml` (with confirmed invalidation of obsolete entries); with an `<id>`, refines that issue's convo log and YAML spec.
- `:MunchkinAssess [-i] [path]` — Evaluate intent clarity & bug-free confidence across the whole repo, a folder (recursively), or a single file into `.munchkin/assess.json` with SHA-256 staleness tracking. `-i` opens the cached two-pane tree health explorer without auto-dispatching (`<CR>` fold/focus, `<Left>` collapse/parent, `\` parent, `<Right>` expand/child, `<Space>` queue toggle, `o` toggle `[i]` persistent ignore, `a` queue all, `c` submit queued, `i` interrogate gaps, `m` cycle model/agent, `e` edit file).
- `:MunchkinIssues [pending|staged|fixed]` — Open the two-pane interactive issue UI (LHS columns via `<Left>`/`<Right>`, `<Space>` shorthand to queue `Stage`/`Approve`/`Re-stage`, `<CR>` opens RHS card with an inline expandable `Conversation` section for scrolling issue history & sending messages via `<CR>`, `c` batched submit, `i` interrogate).
- `:MunchkinBoard` — Alias for `:MunchkinIssues`.
- `:MunchkinDiff [id]` — Open a working-tree `git diff` scratch buffer on the RHS scoped to an issue's `files_touched`.

Use `require("munchkin").statusline()` in your statusline/winbar for a zero-subprocess live indicator.

Run `:checkhealth munchkin` to verify Python, `agy`/`claude` CLIs, and terminal adapter availability.

---

## Configuration

```lua
require("munchkin").setup({
  python_cmd = "python3",
  auto_init = false,
  watch = true,
  headless_skip_permissions = false, -- Pass --dangerously-skip-permissions on headless agy/claude runs (hooks still enforce locks)
  color_pending = "#6366f1",         -- Indigo highlight for pending column entries
  color_staged = "#14b8a6",          -- Teal highlight for staged column entries
  color_fixed = "#22c55e",           -- Green highlight for fixed column entries
  color_cursor = "#eab308",          -- Yellow highlight for selected cursor row
})
```

---

## MCP Tools & Lifecycle Hooks

MCP tools exposed via `.agents/plugins/munchkin/mcp_config.json` (`agy`) and `.mcp.json` (`claude`):
- `munchkin_create_issue`, `munchkin_list_issues`, `munchkin_search_issues`, `munchkin_get_issue`, `munchkin_update_staging`, `munchkin_sync_comments`, `munchkin_mark_fixed`, `munchkin_drop_issue`, `munchkin_ask_agent`, `munchkin_reply_consult`, `munchkin_log_reply`, `munchkin_get_intent`, `munchkin_interrogate_ask`, `munchkin_interrogate_finish`, `munchkin_record_assessment`.

Hook events enforced via `.agents/plugins/munchkin/hooks.json` (`agy`) and `.claude/settings.local.json` (`claude`):
- `SessionStart`, `UserPromptSubmit` (`claude`), `PreToolUse`, `PostToolUse`, `PreInvocation` (`agy`), `Stop`.

---

## Verification

```sh
bash tests/run_ci_local.sh          # Full local CI parity gate
bash tests/run_ci_local.sh --audit  # Parity gate + Surface Scorecard + Python & Lua coverage
MUNCHKIN_FUZZ_SCALE=3 python3 tests/test_fuzz.py
MUNCHKIN_FUZZ_SCALE=3 nvim --headless -u NONE -i NONE --cmd "set rtp+=." -l tests/fuzz_lua.lua
```
