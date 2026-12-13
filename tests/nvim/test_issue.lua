return function(T)
  local h = T.helpers
  local issue = require("munchkin.issue")
  local cli = require("munchkin.cli")

  local function feed_key(seq, flags, fire_cursor_moved)
    local keys = vim.api.nvim_replace_termcodes(seq, true, false, true)
    vim.api.nvim_feedkeys(keys, flags or "nx", false)
    if fire_cursor_moved ~= false and (seq == "j" or seq == "k") then
      vim.api.nvim_exec_autocmds("CursorMoved", { buffer = vim.api.nvim_get_current_buf() })
    end
  end

  T.describe("MunchkinIssue floating composer", function(it)
    it("errors cleanly when no known agent sessions exist", function()
      local repo = h.mk_tmp_git_repo("issue_empty")
      vim.fn.chdir(repo)
      local msgs = h.capture_notify()

      vim.cmd("MunchkinInit")
      local res = issue.open()
      h.assert_eq(res, nil)
      h.assert_contains(msgs[#msgs].msg, "No known agent sessions")
      for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
        h.assert_false(vim.bo[vim.api.nvim_win_get_buf(w)].filetype == "munchkin-compose")
      end
    end)

    it("opens centered float, selects agent via <Space>, guards empty/tampered input, and kicks on <CR>", function()
      local repo = h.mk_tmp_git_repo("issue_compose")
      vim.fn.chdir(repo)
      local msgs = h.capture_notify()

      vim.cmd("MunchkinInit")
      local reg_py = string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.register_session(Path(%q), "agy", "11111111-aaaa-bbbb-cccc-000000000000", terminal="tmux", window_id="%%1", run_state="idle")
store.register_session(Path(%q), "claude", "22222222-dddd-eeee-ffff-000000000000", terminal="kitty", window_id="7", run_state="idle")
]], cli.plugin_root() .. "/python", repo, repo)
      local reg_out = vim.system({ "python3", "-c", reg_py }, { text = true }):wait()
      h.assert_eq(reg_out.code, 0)

      vim.cmd("MunchkinIssue")
      local win = vim.api.nvim_get_current_win()
      local buf = vim.api.nvim_get_current_buf()
      h.assert_eq(vim.bo[buf].filetype, "munchkin-compose")
      local cfg = vim.api.nvim_win_get_config(win)
      h.assert_eq(cfg.relative, "editor")
      h.assert_false(vim.wo[win].number)
      h.assert_false(vim.wo[win].relativenumber)
      h.assert_eq(vim.wo[win].signcolumn, "no")

      local init_txt = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
      h.assert_contains(init_txt, "┃ Select Agent")
      h.assert_contains(init_txt, "┌─ Issue Description")
      h.assert_contains(init_txt, "[ ]")
      h.assert_false(init_txt:find("[x]", 1, true) ~= nil, "With >1 sessions, none starts checked")

      -- Submitting via <CR> before selecting an agent fails cleanly and keeps float open
      feed_key("<CR>", "mx")
      h.assert_contains(msgs[#msgs].msg, "Select an agent")
      h.assert_true(vim.api.nvim_win_is_valid(win))

      -- Move to 2nd agent and select with <Space>, then switch back to 1st agent (radio toggle)
      feed_key("j")
      feed_key("<Space>", "mx")
      local after_pick2 = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
      h.assert_contains(after_pick2, "[x] ")
      h.assert_contains(after_pick2, "● selected")

      feed_key("k")
      feed_key("<Space>", "mx")
      local lines_pick1 = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
      local checked_agent_line = nil
      for _, ln in ipairs(lines_pick1) do
        if ln:find("[x]", 1, true) then
          checked_agent_line = ln
        end
      end
      h.assert_true(checked_agent_line ~= nil)

      -- Exercise direct toggle_agent API too
      h.assert_true(issue.toggle_agent(2))
      local picked_convo = nil
      for _, ln in ipairs(vim.api.nvim_buf_get_lines(buf, 0, -1, false)) do
        if ln:find("[x]", 1, true) then
          if ln:find("11111111", 1, true) then
            picked_convo = "11111111-aaaa-bbbb-cccc-000000000000"
          elseif ln:find("22222222", 1, true) then
            picked_convo = "22222222-dddd-eeee-ffff-000000000000"
          end
        end
      end
      h.assert_true(picked_convo ~= nil)

      -- Submitting via <CR> with empty message fails cleanly, keeps float open, and moves cursor into message box
      feed_key("<CR>", "mx")
      h.assert_contains(msgs[#msgs].msg, "must not be empty")
      h.assert_true(vim.api.nvim_win_is_valid(win))
      h.assert_true(vim.bo[buf].modifiable)

      -- <Tab> toggles cleanly back to agent list (modifiable=false) and back to message box (modifiable=true)
      feed_key("<Tab>", "mx")
      h.assert_false(vim.bo[buf].modifiable)
      feed_key("<Tab>", "mx")
      h.assert_true(vim.bo[buf].modifiable)
      vim.api.nvim_buf_set_lines(buf, 0, 2, false, { "CORRUPTED_LINE" })
      vim.api.nvim_exec_autocmds("TextChanged", { buffer = buf })
      local healed = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
      h.assert_false(healed:find("CORRUPTED_LINE", 1, true) ~= nil)
      h.assert_contains(healed, "┃ Select Agent")

      -- Verify plugin guards against nvim-cmp/autopairs InsertEnter hijack + direct Insert-mode <CR> submit
      h.assert_false(vim.b[buf].autopairs_enabled)
      h.assert_false(vim.b[buf].completion)
      local hijack_grp = vim.api.nvim_create_augroup("TestPluginHijackIssue", { clear = true })
      vim.api.nvim_create_autocmd("InsertEnter", {
        group = hijack_grp,
        buffer = buf,
        callback = function()
          if vim.b[buf].autopairs_enabled ~= false then
            vim.keymap.set("i", "<CR>", function() return "\r" end, { buffer = buf, expr = true })
          end
        end,
      })

      -- Type real Insert-mode text: Insert <Esc> exits Insert mode keeping float open; Normal <Esc> in zone 2 returns to zone 1 (still open); <Tab> returns to box; direct Insert-mode <CR> (with <C-j> newline) submits!
      feed_key("iFix off-by-one in token parser<Esc>", "mtx", false)
      h.assert_true(vim.api.nvim_win_is_valid(win), "Insert <Esc> inside message box must not discard user input")
      feed_key("<Esc>", "mx")
      h.assert_true(vim.api.nvim_win_is_valid(win), "First Normal <Esc> in message box jumps back to agent list instead of closing")
      h.assert_false(vim.bo[buf].modifiable, "First Normal <Esc> in zone 2 moved cursor back to zone 1")

      -- Pressing `i` from zone 1 (`Select Agent`) jumps cleanly back to Description box without E21
      local kicked_args = nil
      h.patch(cli, "run_async", function(args, cb)
        kicked_args = args
        cb(true, { ok = true, mode = "headless", agent = args[5], convo_id = args[7] })
      end)

      feed_key("A<C-j>Check empty input too<CR>", "mtx", false)
      h.wait_for(1000, function() return kicked_args ~= nil end, "Issue composer Insert-mode <CR> did not dispatch")
      pcall(vim.api.nvim_del_augroup_by_id, hijack_grp)
      h.assert_eq(vim.api.nvim_get_mode().mode, "n", "Insert-mode <CR> must exit Insert mode cleanly")
      h.assert_false(vim.api.nvim_win_is_valid(win), "Composer float must close on Insert-mode <CR> submit")
      h.assert_true(kicked_args ~= nil)
      h.assert_eq(kicked_args[1], "kick")
      h.assert_eq(kicked_args[6], "--convo")
      h.assert_eq(kicked_args[7], picked_convo)
      h.assert_eq(kicked_args[8], "--message=Fix off-by-one in token parser\nCheck empty input too")
      h.assert_contains(msgs[#msgs].msg, "sent issue to")

      -- Verify <Tab> back to agent selector + <Esc> closes float cleanly, as well as q and direct set_message/submit
      vim.cmd("MunchkinIssue")
      local win2 = vim.api.nvim_get_current_win()
      feed_key("<Esc>", "mx")
      h.assert_false(vim.api.nvim_win_is_valid(win2), "<Esc> in agent list (zone 1) closes float")
      h.assert_true(issue.set_message("smoke"))
      issue.close()
    end)
  end)
end
