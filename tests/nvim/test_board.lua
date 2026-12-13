return function(T)
  local h = T.helpers
  local munchkin = require("munchkin")
  local board = require("munchkin.board")
  local cli = require("munchkin.cli")
  local windows = require("munchkin.windows")

  local function feed_key(seq, flags, fire_cursor_moved)
    local keys = vim.api.nvim_replace_termcodes(seq, true, false, true)
    vim.api.nvim_feedkeys(keys, flags or "nx", false)
    if fire_cursor_moved ~= false and (seq == "j" or seq == "k" or seq == "gg" or seq == "G") then
      vim.api.nvim_exec_autocmds("CursorMoved", { buffer = vim.api.nvim_get_current_buf() })
    end
  end

  local function find_win_by_ft(ft)
    for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
      if vim.bo[vim.api.nvim_win_get_buf(w)].filetype == ft then
        return w
      end
    end
    return nil
  end

  T.describe("two-pane issues UI, state recovery, immutable RHS, colors, and diff", function(it)
    it("renders statusline cleanly across uninitialized, idle, paused, and active states", function()
      local repo = h.mk_tmp_git_repo("statusline")
      vim.fn.chdir(repo)
      h.assert_eq(munchkin.statusline(repo), "")

      vim.cmd("MunchkinInit")
      h.assert_eq(munchkin.statusline(repo), "Munchkin: idle")

      cli.run_sync({
        "create", "--repo", repo, "--agent", "agy", "--convo", "487abc85-fda0-43fc-afcb-7a7835c857ed",
        "--title", "Fix parser", "--summary", "S", "--fix", "F",
      })
      munchkin._status_cache = {}
      h.assert_contains(munchkin.statusline(repo), "1 issue")

      local msgs = h.capture_notify()
      vim.cmd("MunchkinPause 487abc")
      h.assert_contains(msgs[#msgs].msg, "487abc85")
      h.assert_contains(munchkin.statusline(repo), "1 paused")

      vim.cmd("MunchkinResume 487abc")
      h.assert_contains(msgs[#msgs].msg, "487abc85")

      vim.cmd("MunchkinPause")
      h.assert_eq(munchkin.statusline(repo), "Munchkin [PAUSED]")
      vim.cmd("MunchkinResume")
    end)

    it("opens two-pane UI, enforces colors & circular boxes, recovers closed panes, guards RHS, and submits", function()
      local repo = h.mk_tmp_git_repo("board_main")
      vim.fn.chdir(repo)
      h.capture_notify()

      vim.cmd("MunchkinInit")
      cli.run_sync({
        "create", "--repo", repo, "--agent", "agy", "--convo", "487abc85-1111-2222-3333-000000000000",
        "--title", "Pending stage",
        "--summary", "Summary 0 " .. string.rep("wrapped word ", 12),
        "--fix", "Fix 0",
      })
      cli.run_sync({
        "create", "--repo", repo, "--agent", "agy", "--convo", "487abc85-1111-2222-3333-000000000000",
        "--title", "Pending drop", "--summary", "Summary 1", "--fix", "Fix 1",
      })
      cli.run_sync({
        "create", "--repo", repo, "--agent", "agy", "--convo", "3d73d3f7-aaaa-bbbb-cccc-000000000000",
        "--title", "Staged approve", "--summary", "Summary 2", "--fix", "Fix 2",
      })
      cli.run_sync({
        "create", "--repo", repo, "--agent", "agy", "--convo", "487abc85-1111-2222-3333-000000000000",
        "--title", "Fixed restage", "--summary", "Summary 3", "--fix", "Fix 3",
      })

      local prep_py = string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.stage_issues(Path(%q), [2, 3], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True, "mode": "headless"})
store.approve_issues(Path(%q), [3], False)
]], cli.plugin_root() .. "/python", repo, repo)
      local prep_out = vim.system({ "python3", "-c", prep_py }, { text = true }):wait()
      h.assert_eq(prep_out.code, 0)

      local orig_win = vim.api.nvim_get_current_win()
      local lhs_buf, rhs_buf = board.open()
      local lhs_win = vim.api.nvim_get_current_win()
      h.assert_true(lhs_win ~= orig_win, "LHS issues window should split left of orig_win")
      h.assert_eq(vim.bo[lhs_buf].filetype, "munchkin-issues")
      h.assert_eq(vim.bo[rhs_buf].filetype, "munchkin-detail")
      h.assert_true(vim.api.nvim_win_get_position(lhs_win)[2] < vim.api.nvim_win_get_position(orig_win)[2])
      h.assert_true(vim.api.nvim_win_get_width(lhs_win) >= 35, "LHS pane should not be collapsed")

      -- Window chrome on LHS & RHS panes
      h.assert_false(vim.wo[lhs_win].number)
      h.assert_false(vim.wo[lhs_win].relativenumber)
      h.assert_eq(vim.wo[lhs_win].signcolumn, "no")
      h.assert_false(vim.wo[lhs_win].wrap)
      h.assert_false(vim.wo[orig_win].number)
      h.assert_false(vim.wo[orig_win].relativenumber)
      h.assert_eq(vim.wo[orig_win].signcolumn, "no")
      h.assert_true(vim.wo[orig_win].wrap)
      h.assert_true(vim.wo[orig_win].linebreak)

      -- Default highlight colors: indigo, teal, green, yellow
      h.assert_eq(vim.api.nvim_get_hl(0, { name = "MunchkinPending" }).fg, 0x6366f1)
      h.assert_eq(vim.api.nvim_get_hl(0, { name = "MunchkinStaged" }).fg,  0x14b8a6)
      h.assert_eq(vim.api.nvim_get_hl(0, { name = "MunchkinFixed" }).fg,   0x22c55e)
      h.assert_eq(vim.api.nvim_get_hl(0, { name = "MunchkinCursor" }).fg,  0xeab308)

      -- Custom color override works cleanly
      munchkin.setup({ watch = false, color_pending = "#7c3aed" })
      board.refresh()
      h.assert_eq(vim.api.nvim_get_hl(0, { name = "MunchkinPending" }).fg, 0x7c3aed)
      munchkin.setup({ watch = false })
      board.refresh()

      -- Entry column is Pending (only pending column entries visible)
      local lhs_txt = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_contains(lhs_txt, "[Pending (2)]")
      h.assert_contains(lhs_txt, "R refresh")
      h.assert_contains(lhs_txt, "Pending stage")
      h.assert_false(lhs_txt:find("Staged approve", 1, true) ~= nil)
      vim.api.nvim_set_current_win(lhs_win)
      feed_key("R", "mx")
      h.assert_eq(vim.api.nvim_get_current_win(), lhs_win)

      -- RHS renders framed readable card (not raw YAML) with wrapped body, [ ] Stage, Comments, and [ ] Drop
      local rhs_all = vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false)
      local rhs_txt = table.concat(rhs_all, "\n")
      h.assert_contains(rhs_txt, "╭─")
      h.assert_contains(rhs_txt, "╰─")
      h.assert_contains(rhs_txt, "● PENDING")
      h.assert_contains(rhs_txt, "┃ Issue Summary")
      h.assert_contains(rhs_txt, "│ Summary 0")
      h.assert_contains(rhs_txt, "[ ] Stage")
      h.assert_contains(rhs_txt, "┌─ Comments")
      h.assert_contains(rhs_txt, "[ ] Drop issue")
      h.assert_false(rhs_txt:find("issue_summary:", 1, true) ~= nil)
      local wrapped_summary_lines = 0
      local in_summary = false
      for _, ln in ipairs(rhs_all) do
        if ln:find("┃ Issue Summary", 1, true) then
          in_summary = true
        elseif in_summary and ln:find("  │ ", 1, true) == 1 then
          wrapped_summary_lines = wrapped_summary_lines + 1
        elseif in_summary then
          break
        end
      end
      h.assert_true(wrapped_summary_lines >= 2, "Long summary must wrap cleanly across multiple │ lines")

      -- State-space recovery 1: close RHS window, then hit <CR> on the SAME issue -> recreates RHS split!
      vim.api.nvim_win_close(orig_win, true)
      h.assert_eq(#vim.api.nvim_tabpage_list_wins(0), 1)
      vim.api.nvim_set_current_win(lhs_win)
      feed_key("<CR>", "mx")
      local new_rhs_win = find_win_by_ft("munchkin-detail")
      h.assert_true(new_rhs_win ~= nil and new_rhs_win ~= lhs_win, "Re-opening same issue after closing RHS must split a new RHS buffer")
      h.assert_eq(vim.api.nvim_get_current_win(), new_rhs_win)
      h.assert_true(vim.api.nvim_win_get_position(new_rhs_win)[2] > vim.api.nvim_win_get_position(lhs_win)[2])

      -- State-space recovery 2: switch RHS window to another buffer, then move in LHS -> user buffer untouched, fresh RHS split!
      vim.api.nvim_set_current_win(new_rhs_win)
      vim.cmd("enew")
      local bystander_win = vim.api.nvim_get_current_win()
      local bystander_buf = vim.api.nvim_get_current_buf()
      vim.api.nvim_set_current_win(lhs_win)
      feed_key("j")
      local recovered_rhs_win = find_win_by_ft("munchkin-detail")
      h.assert_true(recovered_rhs_win ~= nil and recovered_rhs_win ~= bystander_win, "Selecting issue after repurposing RHS must open fresh RHS")
      h.assert_eq(vim.api.nvim_win_get_buf(bystander_win), bystander_buf, "User buffer in former RHS window must remain untouched")
      pcall(vim.api.nvim_win_close, bystander_win, true)

      -- State-space recovery 3: close LHS while RHS is open, then call board.open() -> recreates LHS cleanly!
      vim.api.nvim_win_close(lhs_win, true)
      h.assert_eq(find_win_by_ft("munchkin-issues"), nil)
      lhs_buf, rhs_buf = board.open()
      lhs_win = find_win_by_ft("munchkin-issues")
      recovered_rhs_win = find_win_by_ft("munchkin-detail")
      h.assert_true(lhs_win ~= nil and recovered_rhs_win ~= nil)
      h.assert_true(vim.api.nvim_win_get_position(lhs_win)[2] < vim.api.nvim_win_get_position(recovered_rhs_win)[2])

      -- Circular cursor cycling in RHS via real feed_key("k") / ("j"): Zone 1 <-> Zone 2 <-> Zone 3
      vim.api.nvim_set_current_win(recovered_rhs_win)
      local rhs_lines = vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false)
      local p_row, c_row, d_row
      for i, ln in ipairs(rhs_lines) do
        if ln:find("[ ] Stage", 1, true) then p_row = i end
        if ln:find("┌─ Comments", 1, true) then c_row = i + 1 end
        if ln:find("[ ] Drop issue", 1, true) then d_row = i end
      end
      h.assert_eq(vim.api.nvim_win_get_cursor(recovered_rhs_win)[1], p_row)
      feed_key("k")
      h.assert_eq(vim.api.nvim_win_get_cursor(recovered_rhs_win)[1], d_row, "Up from Zone 1 wraps circularly to Zone 3")
      h.assert_false(vim.bo[rhs_buf].modifiable)
      feed_key("j")
      h.assert_eq(vim.api.nvim_win_get_cursor(recovered_rhs_win)[1], p_row, "Down from Zone 3 wraps circularly to Zone 1")
      feed_key("j")
      h.assert_eq(vim.api.nvim_win_get_cursor(recovered_rhs_win)[1], c_row, "Down from Zone 1 enters Comments Zone 2")
      h.assert_true(vim.bo[rhs_buf].modifiable)
      h.assert_false(vim.b[rhs_buf].autopairs_enabled)
      h.assert_false(vim.b[rhs_buf].completion)

      -- Simulate nvim-cmp / nvim-autopairs overwriting <CR> on InsertEnter unless disabled
      local hijack_grp = vim.api.nvim_create_augroup("TestPluginHijackBoard", { clear = true })
      vim.api.nvim_create_autocmd("InsertEnter", {
        group = hijack_grp,
        buffer = rhs_buf,
        callback = function()
          if vim.b[rhs_buf].autopairs_enabled ~= false then
            vim.keymap.set("i", "<CR>", function() return "\r" end, { buffer = rhs_buf, expr = true })
          end
        end,
      })

      -- <C-j> inserts a newline inside Issue Card Comments; direct Insert-mode <CR> kicks ONLY this issue
      feed_key("iCard line 1<C-j>Card line 2<Esc>", "mtx", false)
      local card_comment_txt = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_contains(card_comment_txt, "Card line 1\nCard line 2")
      board.set_comment(1, "")
      h.assert_eq(vim.api.nvim_win_get_cursor(recovered_rhs_win)[1], c_row)

      local empty_card_msgs = h.capture_notify()
      feed_key("<CR>", "mx")
      h.assert_contains(empty_card_msgs[#empty_card_msgs].msg, "Comment must not be empty")

      local card_kicked = nil
      h.patch(cli, "run_async", function(args, cb)
        card_kicked = args
        local msg_arg = nil
        for _, a in ipairs(args) do
          if a:sub(1, 10) == "--message=" then
            msg_arg = a:sub(11)
          end
        end
        local py = string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
res = store.chat_issue(Path(%q), 1, %q, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True, "mode": "headless"})
print(json.dumps(res))
]], cli.plugin_root() .. "/python", repo, msg_arg or "")
        local out = vim.system({ "python3", "-c", py }, { text = true }):wait()
        cb(out.code == 0, vim.json.decode(out.stdout))
      end)
      feed_key("iQuick card comment<CR>", "mtx", false)
      h.wait_for(1000, function() return card_kicked ~= nil end, "Card Insert-mode <CR> did not dispatch")
      pcall(vim.api.nvim_del_augroup_by_id, hijack_grp)
      h.assert_eq(vim.api.nvim_get_mode().mode, "n", "Card Insert-mode <CR> must exit Insert mode cleanly")
      h.assert_true(card_kicked ~= nil)
      h.assert_eq(card_kicked[1], "chat")
      h.assert_eq(card_kicked[5], "1")
      h.assert_eq(card_kicked[6], "--message=Quick card comment")
      h.assert_eq(vim.api.nvim_win_get_cursor(recovered_rhs_win)[1], c_row)

      -- Pressing `i` from read-only Zone 1 (`[ ] Stage`) jumps into Comments Zone 2 without E21
      feed_key("k") -- Zone 2 -> Zone 1
      h.assert_false(vim.bo[rhs_buf].modifiable)
      feed_key("ijumped<Esc>", "mtx", false)
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n"), "jumped")
      board.set_comment(1, "")

      -- Adversarial RHS guard 1: mutating random immutable lines / deleting borders self-heals immediately
      vim.api.nvim_buf_set_lines(rhs_buf, 0, 2, false, { "CORRUPTED", "HACKED" })
      vim.api.nvim_exec_autocmds("TextChanged", { buffer = rhs_buf })
      local healed_txt = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_false(healed_txt:find("CORRUPTED", 1, true) ~= nil, "Immutable RHS card must self-heal tampered header")
      h.assert_contains(healed_txt, "[ ] Stage")
      h.assert_contains(healed_txt, "┌─ Comments")

      -- Adversarial RHS guard 2: CursorMovedI outside Comments box clamps back into Comments box
      vim.api.nvim_win_set_cursor(recovered_rhs_win, { 1, 0 })
      local orig_mode = vim.api.nvim_get_mode
      h.patch(vim.api, "nvim_get_mode", function() return { mode = "i" } end)
      vim.api.nvim_exec_autocmds("CursorMovedI", { buffer = rhs_buf })
      vim.api.nvim_get_mode = orig_mode
      local clamped_row = vim.api.nvim_win_get_cursor(recovered_rhs_win)[1]
      h.assert_true(clamped_row >= c_row, "CursorMovedI outside Comments must clamp back into Comments box")

      -- Finish circular cycle down to Drop Zone 3
      feed_key("j")
      h.assert_eq(vim.api.nvim_win_get_cursor(recovered_rhs_win)[1], d_row, "Down from Zone 2 enters Drop Zone 3")

      -- Queue #0 via LHS <Space> 2-item dropdown, inspect Convo History & chat, and drop #1
      vim.api.nvim_set_current_win(lhs_win)
      h.assert_true(vim.api.nvim_win_get_cursor(lhs_win)[1] >= 4)
      feed_key("k") -- back to row 1 (#0)
      feed_key("<Space>", "mx")
      h.assert_eq(vim.api.nvim_get_current_win(), lhs_win, "Space on LHS must open dropdown without leaving LHS")
      local lhs_dropdown = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_contains(lhs_dropdown, "├─ [ ] Stage")
      h.assert_contains(lhs_dropdown, "└─ Convo history")

      -- Dropdown item 1: <CR> toggles [x] Stage
      feed_key("j")
      feed_key("<CR>", "mx")
      h.assert_eq(vim.api.nvim_get_current_win(), lhs_win)
      local lhs_after_space = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_contains(lhs_after_space, "[STAGE]")
      h.assert_contains(lhs_after_space, "● 1 queued")
      h.assert_contains(lhs_after_space, "├─ [x] Stage")
      local rhs_after_space = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_contains(rhs_after_space, "[x] Stage")
      h.assert_contains(rhs_after_space, "● queued")

      -- Pressing <CR> on top-level #0 with an action queued enters normal RHS issue card
      feed_key("k")
      feed_key("<CR>", "mx")
      h.assert_eq(vim.api.nvim_get_current_win(), recovered_rhs_win, "<CR> on top-level issue enters RHS card")
      vim.api.nvim_set_current_win(lhs_win)

      -- Dropdown item 2: Convo history -> <CR> renders scrollable chat thread in RHS
      feed_key("j")
      feed_key("j")
      feed_key("<CR>", "mx")
      h.assert_eq(vim.api.nvim_get_current_win(), recovered_rhs_win, "<CR> on Convo history must focus RHS chat pane")
      local hist_txt = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_contains(hist_txt, "[Convo History]")
      h.assert_contains(hist_txt, "┃ agy")
      h.assert_contains(hist_txt, "Summary 0")
      h.assert_contains(hist_txt, "┌─ Message #0")
      h.assert_true(vim.bo[rhs_buf].modifiable, "Cursor starts in editable chat input box")

      -- Free scrolling in history transcript (modifiable=false) & <Tab> back to input box
      feed_key("gg")
      h.assert_false(vim.bo[rhs_buf].modifiable, "Transcript history area is read-only & freely scrollable")
      h.assert_true(vim.api.nvim_win_get_cursor(recovered_rhs_win)[1] <= 3)
      feed_key("<Tab>", "mx")
      h.assert_true(vim.bo[rhs_buf].modifiable, "<Tab> returns to editable chat input box")

      -- Tamper guard heals corrupted header in Convo History mode
      vim.api.nvim_buf_set_lines(rhs_buf, 0, 2, false, { "CORRUPTED_HIST", "HACKED_HIST" })
      vim.api.nvim_exec_autocmds("TextChanged", { buffer = rhs_buf })
      local healed_hist = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_false(healed_hist:find("CORRUPTED_HIST", 1, true) ~= nil)
      h.assert_contains(healed_hist, "[Convo History]")

      -- Empty chat submit blocked cleanly
      local chat_msgs = h.capture_notify()
      feed_key("<CR>", "mx")
      h.assert_contains(chat_msgs[#chat_msgs].msg, "must not be empty")
      h.assert_true(vim.api.nvim_win_is_valid(recovered_rhs_win))

      -- Typing in REAL Insert mode (`i...<Esc>`): Insert <Esc> exits Insert mode staying in RHS; Normal <Esc> returns to LHS (<CR> back in!)
      feed_key("i- Check edge case on line 1<Esc>", "mtx", false)
      local typed_txt = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_contains(typed_txt, "- Check edge case on line 1")
      h.assert_eq(vim.api.nvim_get_current_win(), recovered_rhs_win, "Insert <Esc> stays in RHS")

      -- Normal-mode <Esc> returns to LHS cleanly; re-entering Convo History via <CR> preserves draft
      feed_key("<Esc>", "mx")
      h.assert_eq(vim.api.nvim_get_current_win(), lhs_win, "Normal-mode <Esc> returns to LHS")
      feed_key("<CR>", "mx")
      h.assert_eq(vim.api.nvim_get_current_win(), recovered_rhs_win)

      -- Real rollback on failed dispatch (uses actual store.chat_issue + real board.refresh, NOT mocked!)
      h.patch(cli, "run_async", function(args, cb)
        local msg_arg = nil
        for _, a in ipairs(args) do
          if a:sub(1, 10) == "--message=" then
            msg_arg = a:sub(11)
          end
        end
        local py = string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
res = store.chat_issue(Path(%q), 0, %q, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": False, "error": "temporary dispatch error"})
print(json.dumps(res))
]], cli.plugin_root() .. "/python", repo, msg_arg or "")
        local out = vim.system({ "python3", "-c", py }, { text = true }):wait()
        cb(false, vim.json.decode(out.stdout))
      end)
      feed_key("<CR>", "mx")
      local restored_txt = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_contains(restored_txt, "- Check edge case on line 1")
      h.assert_false(restored_txt:find("┃ You", 1, true) ~= nil, "Failed dispatch must roll back optimistic You block after real refresh")

      -- Real multi-line Insert mode via <C-j> and DIRECT Insert-mode <CR> send (WITHOUT pressing <Esc> first!):
      -- kicks ONLY chat for Issue #0 and must NOT flush/clear queued [STAGE] on LHS!
      feed_key("A<C-j>Second line detail", "mtx", false)
      local chat_kicked = nil
      h.patch(cli, "run_async", function(args, cb)
        chat_kicked = args
        local msg_arg = nil
        for _, a in ipairs(args) do
          if a:sub(1, 10) == "--message=" then
            msg_arg = a:sub(11)
          end
        end
        local py = string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
res = store.chat_issue(Path(%q), 0, %q, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True, "mode": "headless"})
print(json.dumps(res))
]], cli.plugin_root() .. "/python", repo, msg_arg or "")
        local out = vim.system({ "python3", "-c", py }, { text = true }):wait()
        cb(out.code == 0, vim.json.decode(out.stdout))
      end)
      feed_key("<CR>", "mtx", false)
      h.wait_for(1000, function() return chat_kicked ~= nil end, "Convo Insert-mode <CR> did not dispatch")
      h.assert_eq(vim.api.nvim_get_mode().mode, "n", "Insert-mode <CR> must exit Insert mode cleanly")
      h.assert_true(chat_kicked ~= nil)
      h.assert_eq(chat_kicked[1], "chat")
      h.assert_eq(chat_kicked[4], "--id")
      h.assert_eq(chat_kicked[5], "0")
      h.assert_eq(chat_kicked[6], "--message=- Check edge case on line 1\nSecond line detail")
      local lhs_still_queued = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_contains(lhs_still_queued, "[STAGE]", "Chat <CR> must NOT batch-submit queued board actions")
      h.assert_contains(lhs_still_queued, "● 1 queued")
      local hist_after_send = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_contains(hist_after_send, "┃ You")
      h.assert_contains(hist_after_send, "- Check edge case on line 1")
      h.assert_contains(hist_after_send, "Second line detail")

      -- Agent calls log_reply -> real board.refresh() keeps BOTH earlier You message and agent reply
      local rep_out = vim.system({
        "python3", "-c", string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.log_reply(Path(%q), 0, "agy", "c-board-1", "Verified edge case and fixed line 1.")
]], cli.plugin_root() .. "/python", repo),
      }, { text = true }):wait()
      h.assert_eq(rep_out.code, 0)
      board.refresh()
      local hist_after_reply = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_contains(hist_after_reply, "┃ You")
      h.assert_contains(hist_after_reply, "- Check edge case on line 1")
      h.assert_contains(hist_after_reply, "Verified edge case and fixed line 1.")

      -- <Tab> jumps to history area, then <Esc> returns to LHS; collapse #0 dropdown via <Space> before staging note & selecting #1
      feed_key("<Tab>", "mx")
      h.assert_false(vim.bo[rhs_buf].modifiable)
      feed_key("<Esc>", "mx")
      h.assert_eq(vim.api.nvim_get_current_win(), lhs_win)
      feed_key("k")
      feed_key("k")
      feed_key("<Space>", "mx")
      local lhs_collapsed = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_false(lhs_collapsed:find("Convo history", 1, true) ~= nil)

      board.set_comment(0, "Stage note for #0")
      local lhs_after_stage = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_contains(lhs_after_stage, "[STAGE +MSG]")

      feed_key("j") -- to row 2 (#1)
      board.toggle_box("drop")
      board.set_comment(1, "Ignored comment on dropped #1")

      -- Switch to Staged column -> verify label is [ ] Approve, test single staged comment <CR> kick WITHOUT submitting #0/#1 drafts, then queue #2 Approve
      h.assert_eq(board.switch_tab(1), "staged")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n"), "[ ] Approve")
      vim.api.nvim_set_current_win(recovered_rhs_win)
      feed_key("j")
      local staged_comment_payload = nil
      h.patch(cli, "run_async", function(args, cb)
        if args[1] == "apply" then
          staged_comment_payload = vim.json.decode(args[5])
        end
        cb(true, { ok = true, commented = { { id = 2 } }, dispatched = { { agent = "agy", convo_id = "c-board-2", ok = true } } })
      end)
      feed_key("iQuick staged note<CR>", "mtx", false)
      h.wait_for(1000, function() return staged_comment_payload ~= nil end, "Staged card <CR> did not dispatch")
      h.assert_true(staged_comment_payload ~= nil)
      h.assert_eq(#(staged_comment_payload.stage or {}), 0, "Staged card <CR> must NOT batch-submit #0 stage")
      h.assert_eq(#(staged_comment_payload.drop or {}), 0, "Staged card <CR> must NOT batch-submit #1 drop")
      h.assert_eq(staged_comment_payload.comment[1].id, 2)
      h.assert_eq(staged_comment_payload.comment[1].comment, "Quick staged note")
      local lhs_after_staged_cr = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_contains(lhs_after_staged_cr, "● 2 queued", "Queued #0 Stage and #1 Drop must stay queued after card <CR>")
      vim.api.nvim_set_current_win(lhs_win)
      board.toggle_box("primary")

      -- Switch to Fixed column -> verify label is [ ] Re-stage, queue #3 with comment
      h.assert_eq(board.switch_tab(1), "fixed")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n"), "[ ] Re-stage")
      board.toggle_box("primary")
      board.set_comment(3, "Fix regression in #3")

      local apply_done = false
      local captured_prompts = {}
      h.patch(cli, "run_async", function(args, cb)
        h.assert_eq(args[1], "apply")
        local payload_json = args[5]
        local py = string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
prompts = []
def disp(r, a, c, p, pf, recs):
    prompts.append(p)
    return {"ok": True, "mode": "headless"}
res = store.apply_batch(Path(%q), json.loads(%q), lambda *a: {"ok": True, "mode": "headless"}, disp)
res["_prompts"] = prompts
print(json.dumps(res))
]], cli.plugin_root() .. "/python", repo, payload_json)
        local out = vim.system({ "python3", "-c", py }, { text = true }):wait()
        local decoded = vim.json.decode(out.stdout)
        captured_prompts = decoded._prompts or {}
        decoded._prompts = nil
        cb(out.code == 0, decoded)
        apply_done = true
      end)

      vim.api.nvim_set_current_win(lhs_win)
      feed_key("c", "mx")
      h.wait_for(3000, function() return apply_done end)
      h.assert_eq(#captured_prompts, 1, "Both #0 and #3 for same convo should batch into 1 kick")
      h.assert_contains(captured_prompts[1], "Stage note for #0")
      h.assert_contains(captured_prompts[1], "Fix regression in #3")
      h.assert_false(captured_prompts[1]:find("Ignored comment", 1, true) ~= nil)

      local _, st_after = cli.run_sync({ "status", "--full", "--repo", repo })
      h.assert_eq(st_after.counts.issues, 0)
      h.assert_eq(st_after.counts.staged, 2)
      h.assert_eq(st_after.counts.fixed, 1)

      board.close()
      h.assert_eq(#vim.api.nvim_tabpage_list_wins(0), 1)
    end)

    it("exercises windows helper (LHS/RHS split & target picker) and MunchkinDiff", function()
      local repo = h.mk_tmp_git_repo("diff_main")
      vim.fn.chdir(repo)
      local msgs = h.capture_notify()

      vim.system({ "git", "-C", repo, "config", "user.email", "test@example.com" }):wait()
      vim.system({ "git", "-C", repo, "config", "user.name", "Test" }):wait()
      h.write_file(repo .. "/tracked.py", "def f():\n    return 1\n")
      vim.system({ "git", "-C", repo, "add", "tracked.py" }):wait()
      vim.system({ "git", "-C", repo, "commit", "-m", "init" }):wait()

      vim.cmd("MunchkinInit")
      cli.run_sync({
        "create", "--repo", repo, "--agent", "agy", "--convo", "c-diff",
        "--title", "Diff check", "--summary", "S", "--fix", "F",
      })
      vim.cmd("MunchkinDiff 0")
      h.assert_contains(msgs[#msgs].msg, "no files_touched")

      h.write_file(repo .. "/tracked.py", "def f():\n    return 42\n")
      h.write_file(repo .. "/new_mod.py", "X = 99\n")
      local py = string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.stage_issues(Path(%q), [0], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True, "mode": "headless"})
store.update_staging(Path(%q), 0, "Updated files", ["tracked.py", "new_mod.py"])
]], cli.plugin_root() .. "/python", repo, repo)
      local out = vim.system({ "python3", "-c", py }, { text = true }):wait()
      h.assert_eq(out.code, 0)

      local diff_orig_win = vim.api.nvim_get_current_win()
      vim.cmd("MunchkinDiff 0")
      local diff_win = vim.api.nvim_get_current_win()
      local diff_buf = vim.api.nvim_get_current_buf()
      h.assert_eq(vim.bo[diff_buf].filetype, "diff")
      h.assert_true(vim.api.nvim_win_get_position(diff_win)[2] > vim.api.nvim_win_get_position(diff_orig_win)[2], "MunchkinDiff should open on RHS")
      h.assert_true(vim.api.nvim_win_get_width(diff_win) >= 35)
      local diff_txt = table.concat(vim.api.nvim_buf_get_lines(diff_buf, 0, -1, false), "\n")
      h.assert_contains(diff_txt, "+    return 42")
      h.assert_contains(diff_txt, "+X = 99")

      -- Exercise windows.open_file edit, right, and multi-window picker left
      local win_a = windows.open_file(repo .. "/tracked.py", "edit", { source_win = diff_win, source_buf = diff_buf, keep_focus = false })
      local win_b = windows.open_file(repo .. "/new_mod.py", "right", { source_win = diff_win, source_buf = diff_buf, keep_focus = false })
      h.assert_true(vim.api.nvim_win_get_position(win_b)[2] > vim.api.nvim_win_get_position(win_a)[2])

      local orig_getchar = vim.fn.getcharstr
      h.patch(vim.fn, "getcharstr", function() return "b" end)
      local win_c = windows.open_file(repo .. "/tracked.py", "left", { source_win = diff_win, source_buf = diff_buf })
      h.assert_true(vim.api.nvim_win_get_position(win_c)[2] < vim.api.nvim_win_get_position(win_b)[2])
      vim.fn.getcharstr = orig_getchar
    end)
  end)
end
