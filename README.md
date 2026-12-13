# munchkin

Neovim + local AI coding agent issue staging & hook-enforced workflow plugin (v1 targeting Antigravity / `agy`, extensible to Claude Code and Codex).

See [PROTOCOL.md](PROTOCOL.md) for the complete specification and [AGENTS.md](AGENTS.md) for contributor/testing rules.

## Commands

- `:MunchkinInit` (`minit`) — Initialize `.munchkin/`, `.agents/plugins/munchkin/`, and `.git/info/exclude`.
- `:MunchkinStage [-all | <id...>]` (`stage`) — Pre-flight check target convos, move `issues/` → `staged/`, and kick agents.
- `:MunchkinProcess [-all | <id...>]` (`process`) — Kick `staged/` issues whose `staging_comments` changed since last run (flags `fixed: true` without moving).
- `:MunchkinApprove [-all | <id...>]` (`approve`) — Mark `fixed: true` and move `staged/` → `fixed/`.
- `:MunchkinReopen <id...>` (`reopen`) — Mark `fixed: false` and move `fixed/` → `staged/`.
- `:MunchkinTransfer <id> <agent> <convo_id>` (`transfer`) — Reassign issue ownership and append `ownership_history`.
- `:MunchkinPause` / `:MunchkinResume` (`pause` / `resume`) — Pause/resume hook enforcement.
- `:MunchkinClear[!]` (`clear`) — Destroy Munchkin state and plugin bundle cleanly (without deleting user `AGENTS.md` or user hooks).
- `:MunchkinStatus` (`mstatus`) — Show environment state, live sessions, and issue counts.
- `:MunchkinIssues` (`missues`) — Populate quickfix list with `.munchkin/` issue YAMLs.

Run `:checkhealth munchkin` to verify Python, `agy`, and terminal adapter availability.

## Configuration

```lua
require("munchkin").setup({
  python_cmd = "python3",
  auto_init = false,
  watch = true,
})
```

## MCP Tools & Lifecycle Hooks

MCP tools exposed via `.agents/plugins/munchkin/mcp_config.json`:
- `munchkin_create_issue`, `munchkin_list_issues`, `munchkin_search_issues`, `munchkin_get_issue`, `munchkin_update_staging`, `munchkin_sync_comments`, `munchkin_mark_fixed`, `munchkin_ask_agent`, `munchkin_reply_consult`.

Hook events enforced via `.agents/plugins/munchkin/hooks.json`:
- `SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation`, `Stop`.

## Verification

```sh
bash tests/run_ci_local.sh          # Full local CI parity gate
bash tests/run_ci_local.sh --audit  # Parity gate + Surface Scorecard + Python & Lua coverage
MUNCHKIN_FUZZ_SCALE=3 python3 tests/test_fuzz.py
MUNCHKIN_FUZZ_SCALE=3 nvim --headless -u NONE -i NONE --cmd "set rtp+=." -l tests/fuzz_lua.lua
```
