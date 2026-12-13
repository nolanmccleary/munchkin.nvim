return function(T)
  local h = T.helpers
  local munchkin = require("munchkin")
  local board = require("munchkin.board")
  local cli = require("munchkin.cli")

  T.describe("board, diff, statusline, and prefixes", function(it)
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

      -- Per-conversation pause + prefix transfer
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

    it("opens MunchkinBoard, navigates to YAML fields, and runs board actions", function()
      local repo = h.mk_tmp_git_repo("board_main")
      vim.fn.chdir(repo)
      local msgs = h.capture_notify()

      vim.cmd("MunchkinInit")
      cli.run_sync({
        "create", "--repo", repo, "--agent", "agy", "--convo", "487abc85-1111-2222-3333-000000000000",
        "--title", "Board issue", "--summary", "Summary", "--fix", "Fix body",
      })
      cli.run_sync({
        "create", "--repo", repo, "--agent", "agy", "--convo", "3d73d3f7-aaaa-bbbb-cccc-000000000000",
        "--title", "Secondary issue", "--summary", "S2", "--fix", "F2",
      })

      -- Prefix transfer
      vim.cmd("MunchkinTransfer 1 agy 487abc85")
      local _, st_tr = cli.run_sync({ "status", "--repo", repo })
      h.assert_eq(st_tr.issues[2].convo_id, "487abc85-1111-2222-3333-000000000000")

      -- Stage #0 via Python helper so staged/ has an entry
      local py = string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.stage_issues(Path(%q), [0], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True, "mode": "headless"})
]], cli.plugin_root() .. "/python", repo)
      local out = vim.system({ "python3", "-c", py }, { text = true }):wait()
      h.assert_eq(out.code, 0)

      vim.cmd("MunchkinBoard")
      local buf = vim.api.nvim_get_current_buf()
      h.assert_eq(vim.bo[buf].filetype, "munchkin-board")
      local blines = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
      local txt = table.concat(blines, "\n")
      h.assert_contains(txt, "STAGED (1)")
      h.assert_contains(txt, "Board issue")
      h.assert_contains(txt, "ISSUES (1)")
      h.assert_contains(txt, "Secondary issue")

      -- Find line for #0 and open it -> lands on staging_comments:
      local row0 = nil
      for idx, ln in ipairs(blines) do
        if ln:find("#0", 1, true) then
          row0 = idx
          break
        end
      end
      h.assert_true(row0 ~= nil, "Missing #0 line in board")
      vim.api.nvim_win_set_cursor(0, { row0, 0 })
      local opened_path = board.open_issue_at_cursor(buf)
      h.assert_true(opened_path ~= nil and opened_path:find("0%-board%-issue%.yaml$") ~= nil)
      local cur_line = vim.api.nvim_get_current_line()
      local prev_line = vim.api.nvim_buf_get_lines(0, vim.api.nvim_win_get_cursor(0)[1] - 2, vim.api.nvim_win_get_cursor(0)[1] - 1, false)[1] or ""
      h.assert_true(cur_line:match("^staging_comments:") ~= nil or prev_line:match("^staging_comments:") ~= nil)

      -- Return to board window, refresh, approve #0, then reopen #0 via board.action
      local board_win = nil
      for _, w in ipairs(vim.api.nvim_list_wins()) do
        if vim.api.nvim_win_get_buf(w) == buf then
          board_win = w
          break
        end
      end
      vim.api.nvim_set_current_win(board_win)
      h.assert_true(board.refresh(buf))
      vim.api.nvim_win_set_cursor(0, { row0, 0 })
      h.assert_true(board.action(buf, "approve"))
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n"), "FIXED (1)")

      local blines2 = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
      local row0_fixed = nil
      for idx, ln in ipairs(blines2) do
        if ln:find("#0", 1, true) then
          row0_fixed = idx
          break
        end
      end
      vim.api.nvim_win_set_cursor(0, { row0_fixed, 0 })
      h.assert_true(board.action(buf, "reopen"))
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n"), "STAGED (1)")

      h.assert_true(board.action(buf, "pause_toggle"))
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n"), "paused=true")
      h.assert_true(board.action(buf, "pause_toggle"))
      h.assert_contains(msgs[#msgs].msg, "resumed")
    end)

    it("opens scoped working-tree diff for :MunchkinDiff including untracked touched files", function()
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

      -- Stage, touch both tracked and untracked files, verify diff buffer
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

      vim.cmd("MunchkinDiff 0")
      local diff_buf = vim.api.nvim_get_current_buf()
      h.assert_eq(vim.bo[diff_buf].filetype, "diff")
      local diff_txt = table.concat(vim.api.nvim_buf_get_lines(diff_buf, 0, -1, false), "\n")
      h.assert_contains(diff_txt, "+    return 42")
      h.assert_contains(diff_txt, "+X = 99")

      -- Test board.action diff path as well
      vim.cmd("MunchkinBoard")
      local b_buf = vim.api.nvim_get_current_buf()
      local blines = vim.api.nvim_buf_get_lines(b_buf, 0, -1, false)
      for idx, ln in ipairs(blines) do
        if ln:find("#0", 1, true) then
          vim.api.nvim_win_set_cursor(0, { idx, 0 })
          break
        end
      end
      h.assert_true(board.action(b_buf, "diff"))
    end)
  end)
end
