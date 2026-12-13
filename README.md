# munchkin

Neovim + local AI coding agent issue staging & hook-enforced workflow plugin (v1 targeting Antigravity / `agy`, extensible to Claude Code and Codex).

See [PROTOCOL.md](PROTOCOL.md) for the complete specification and [AGENTS.md](AGENTS.md) for contributor/testing rules.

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

## MCP Tools & Lifecycle Hooks

MCP tools exposed via `.agents/plugins/munchkin/mcp_config.json`:
- `munchkin_create_issue`, `munchkin_list_issues`, `munchkin_search_issues`, `munchkin_get_issue`, `munchkin_update_staging`, `munchkin_sync_comments`, `munchkin_mark_fixed`, `munchkin_drop_issue`, `munchkin_ask_agent`, `munchkin_reply_consult`, `munchkin_log_reply`.

Hook events enforced via `.agents/plugins/munchkin/hooks.json`:
- `SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation`, `Stop`.

## Verification

```sh
bash tests/run_ci_local.sh          # Full local CI parity gate
bash tests/run_ci_local.sh --audit  # Parity gate + Surface Scorecard + Python & Lua coverage
MUNCHKIN_FUZZ_SCALE=3 python3 tests/test_fuzz.py
MUNCHKIN_FUZZ_SCALE=3 nvim --headless -u NONE -i NONE --cmd "set rtp+=." -l tests/fuzz_lua.lua
```
