<p align="center">
  <img src="assets/munchkin.png" width="160" alt="Munchkin mascot" />
</p>

<h1 align="center">munchkin</h1>

<p align="center">
  Stop herding AI coding agents across five terminal tabs and while cleaning up diffs you never asked for.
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
- **Pre-flight & collision safety:** Munchkin tracks `files_touched` across staged issues and warns if two agents are editing the same file. When you stage or chat on an issue, pre-flight checks route to the live terminal pane if the agent is idle there, run `agy --resume` headlessly if no terminal holds it, or block safely with an actionable transfer option if it's stuck in an uncontrollable shell.
- **Cross-agent handoffs:** Reassign any issue cleanly across agents/conversations (`:MunchkinTransfer`) with full `ownership_history`, or let agents consult each other asynchronously via `.munchkin/consults/<id>.convo.txt`.
- **Stupidly fast & native to Neovim:** Pure stdlib Python backend + persistent stdio `--worker` IPC (~1–2ms UI round-trips) + `uv`-based statusline & file-watcher debouncing + reversible, surgical cleanup (`:MunchkinClear` removes `.munchkin/` and plugin hooks without touching your own `AGENTS.md` or user hooks).

---

## How it fits together

Under the hood, Munchkin has no database and no custom background daemon—the whole protocol lives in three plain-text primitives under `.munchkin/` (kept local via `.git/info/exclude`), and Neovim sits on top as an interactive overlay.

### 1. Issue YAMLs (`.munchkin/<agent>/<convo_id>/{issues,staged,fixed}/<id>-<slug>.yaml`)
Every issue is one YAML file owned by a specific `<agent>/<convo_id>` conversation, with a globally unique, monotonically increasing `<id>`. **The directory bucket *is* the state machine:**

- `issues/` — proposed specs (`title`, `issue_summary`, `proposed_fix`, `ownership_history`). While a conversation has nothing in `staged/`, hooks block edits to project files so agents can investigate and write specs without mutating your codebase.
- `staged/` — work you've approved to implement. Moving an issue here unlocks edits for that conversation and tracks `files_touched`, the agent's `staging` summary, your `staging_comments`, and a `fixed` flag.
- `fixed/` — approved, completed issues (still reopenable back into `staged/` whenever something needs another pass).

Reassigning an issue (`:MunchkinTransfer`) moves its YAML into the target conversation's matching bucket and appends the previous owner to `ownership_history`. Agents mutate these files exclusively through Munchkin's MCP tools while everything stays human-readable on disk.

### 2. Conversation logs (`.munchkin/consults/<id>.convo.txt`)
A warm agent session often juggles multiple issues inside one long terminal chat, which turns into thread soup quickly. Each issue therefore keeps its own append-only transcript at `.munchkin/consults/<id>.convo.txt`.

Everything tied to that issue lands there in chronological order: the initial user prompt that triggered it, spec/staging updates, inline replies from the board (enforced via `munchkin_log_reply`), and async cross-agent consults (`munchkin_ask_agent` / `munchkin_reply_consult`). You get clean, issue-scoped context without paying cold-start tokens for a fresh session on every bug.

### 3. State JSON (`.munchkin/.state.json`)
A single JSON file—serialized under `.munchkin/.lock` (`fcntl.flock`)—handles the runtime coordination that doesn't belong inside individual issue YAMLs:

- **Counters & pause controls:** `next_issue_id`, repo-wide `paused`, and per-conversation `paused_sessions`.
- **Live session registry (`sessions`):** tracks each conversation's PID, terminal (`tmux`, `kitty`, `wezterm`), window/pane ID, and run state so pre-flight checks know whether to send input to a live idle pane, resume headlessly via `agy --resume`, or refuse safely with a transfer hint.
- **Hook gates & bookkeeping:** `pending_updates` and `pending_replies` drive the `Stop` hook so agents don't forget to summarize staged work or log replies (with `bg_task_awaits` so waiting on async background tasks doesn't false-trigger), `last_processed_comments_hash` skips unchanged comments, `consults` tracks cross-agent inboxes/rounds, and `mcp_reload_seq` / `mcp_pids` support in-place MCP hot-reloads.

### 4. The Neovim overlay
You never have to hand-edit `.munchkin/` files or hunt across terminal tabs. The Neovim plugin maps those three on-disk primitives directly into fast, keyboard-driven views next to your code:

- **`:MunchkinBoard` (`:MunchkinIssues`)** projects the `issues/`, `staged/`, and `fixed/` directories into a left-hand queue (`<Left>`/`<Right>` switches buckets, `<Space>` queues `Stage`/`Approve`/`Re-stage`) and renders the selected YAML as a clean framed card on the right—turning raw fields into readable sections and embedding `.munchkin/consults/<id>.convo.txt` as an inline expandable **Conversation** box where you can scroll history and reply directly (`<CR>` kicks the agent immediately; `c` flushes queued actions in a batch).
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
1. Run `:MunchkinInit` once (wires `.munchkin/`, `.agents/plugins/munchkin/`, and `.git/info/exclude`).
2. Chat with your agent or send a task with `:MunchkinIssue` — it proposes specs via `munchkin_create_issue`.
3. Open `:MunchkinBoard`, review cards, queue `<Space>`, submit with `c`, and inspect diffs with `d` (`:MunchkinDiff`).
4. Iterate inline via the card's `Conversation` box or `:MunchkinProcess`, then approve into `fixed/` (or hit `:MunchkinPause` anytime to disable hooks temporarily).

---

## Commands

- `:MunchkinInit` — Initialize `.munchkin/`, `.agents/plugins/munchkin/`, and `.git/info/exclude`.
- `:MunchkinRestart[!]` — Refresh `.agents/plugins/munchkin/`, hot-reload running MCP server(s) in-place (with `notifications/tools/list_changed`, or `SIGTERM` with `!`), and restart the Neovim watcher.
- `:MunchkinStage [-all | <id...>]` — Pre-flight check target convos, move `issues/` → `staged/`, and kick agents.
- `:MunchkinProcess [-all | <id...>]` — Kick `staged/` issues whose `staging_comments` changed since last run (flags `fixed: true` without moving).
- `:MunchkinApprove [-all | <id...>]` — Mark `fixed: true` and move `staged/` → `fixed/`.
- `:MunchkinReopen <id...>` — Mark `fixed: false` and move `fixed/` → `staged/`.
- `:MunchkinTransfer <id> <agent> <convo_prefix>` — Reassign issue ownership (supports unique conversation ID prefixes) and append `ownership_history`.
- `:MunchkinPause [convo_prefix]` / `:MunchkinResume [convo_prefix]` — Pause/resume hook enforcement repo-wide or for one conversation.
- `:MunchkinClear[!]` — Destroy Munchkin state and plugin bundle cleanly (without deleting user `AGENTS.md` or user hooks).
- `:MunchkinStatus` — Show environment state, live sessions, and issue counts.
- `:MunchkinIssue` — Open the interactive floating issue composer (select a known agent session with `<Space>`, write a description, and press `<CR>` to kick it to the agent to investigate and spec via `munchkin_create_issue`).
- `:MunchkinIssues [pending|staged|fixed]` — Open the two-pane interactive issue UI (LHS columns via `<Left>`/`<Right>`, `<Space>` shorthand to queue `Stage`/`Approve`/`Re-stage`, `<CR>` opens RHS card with an inline expandable `Conversation` section for scrolling issue history & sending messages via `<CR>`, `c` batched submit).
- `:MunchkinBoard` — Alias for `:MunchkinIssues`.
- `:MunchkinDiff [id]` — Open a working-tree `git diff` scratch buffer on the RHS scoped to an issue's `files_touched`.

Use `require("munchkin").statusline()` in your statusline/winbar for a zero-subprocess live indicator.

Run `:checkhealth munchkin` to verify Python, `agy`, and terminal adapter availability.

---

## Configuration

```lua
require("munchkin").setup({
  python_cmd = "python3",
  auto_init = false,
  watch = true,
  headless_skip_permissions = false, -- Pass --dangerously-skip-permissions on headless agy runs (hooks still enforce locks)
  color_pending = "#6366f1",         -- Indigo highlight for pending column entries
  color_staged = "#14b8a6",          -- Teal highlight for staged column entries
  color_fixed = "#22c55e",           -- Green highlight for fixed column entries
  color_cursor = "#eab308",          -- Yellow highlight for selected cursor row
})
```

---

## MCP Tools & Lifecycle Hooks

MCP tools exposed via `.agents/plugins/munchkin/mcp_config.json`:
- `munchkin_create_issue`, `munchkin_list_issues`, `munchkin_search_issues`, `munchkin_get_issue`, `munchkin_update_staging`, `munchkin_sync_comments`, `munchkin_mark_fixed`, `munchkin_drop_issue`, `munchkin_ask_agent`, `munchkin_reply_consult`, `munchkin_log_reply`.

Hook events enforced via `.agents/plugins/munchkin/hooks.json`:
- `SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation`, `Stop`.

---

## Verification

```sh
bash tests/run_ci_local.sh          # Full local CI parity gate
bash tests/run_ci_local.sh --audit  # Parity gate + Surface Scorecard + Python & Lua coverage
MUNCHKIN_FUZZ_SCALE=3 python3 tests/test_fuzz.py
MUNCHKIN_FUZZ_SCALE=3 nvim --headless -u NONE -i NONE --cmd "set rtp+=." -l tests/fuzz_lua.lua
```
