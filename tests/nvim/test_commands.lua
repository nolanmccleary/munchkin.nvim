return function(T)
  local h = T.helpers
  local cli = require("munchkin.cli")

  T.describe("commands", function(it)
    it("exercises Init, Pause, Resume, Status, Issues, Approve, Reopen, Transfer, and Clear!", function()
      local repo = h.mk_tmp_git_repo("cmds_main")
      vim.fn.chdir(repo)
      local msgs = h.capture_notify()

      vim.cmd("MunchkinInit")
      h.assert_true(vim.uv.fs_stat(repo .. "/.munchkin/.state.json") ~= nil)

      vim.cmd("MunchkinPause")
      local _, st_p = cli.run_sync({ "status", "--repo", repo })
      h.assert_true(st_p.paused)

      vim.cmd("MunchkinResume")
      local _, st_r = cli.run_sync({ "status", "--repo", repo })
      h.assert_false(st_r.paused)

      local ok_c, res_c = cli.run_sync({
        "create", "--repo", repo, "--convo", "c-nvim-1",
        "--title", "Fix buffer sync", "--summary", "Summary", "--fix", "Fix",
      })
      h.assert_true(ok_c, vim.inspect(res_c))

      vim.cmd("MunchkinStatus")
      h.assert_contains(msgs[#msgs].msg, "issues=1")

      local orig_win = vim.api.nvim_get_current_win()
      vim.cmd("MunchkinIssues")
      local lhs_win = vim.api.nvim_get_current_win()
      local lhs_buf = vim.api.nvim_get_current_buf()
      h.assert_true(lhs_win ~= orig_win, "MunchkinIssues should open LHS pane")
      h.assert_eq(vim.bo[lhs_buf].filetype, "munchkin-issues")
      h.assert_eq(vim.bo[vim.api.nvim_win_get_buf(orig_win)].filetype, "munchkin-detail")
      local lhs_txt = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_contains(lhs_txt, "Fix buffer sync")
      require("munchkin.board").close()
      vim.api.nvim_set_current_win(orig_win)

      -- Stage with async mocked agy pre-flight/dispatch via headless fallback check or cli.run_async patch
      local staged_done = false
      h.patch(cli, "run_async", function(args, cb)
        if args[1] == "stage" then
          -- Simulate moving to staged directly via transfer+approve test or patch transport via python -c
          local py = string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
res = store.stage_issues(Path(%q), [0], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True, "mode": "headless"})
print(__import__("json").dumps(res))
]], cli.plugin_root() .. "/python", repo)
          local out = vim.system({ "python3", "-c", py }, { text = true }):wait()
          cb(out.code == 0, vim.json.decode(out.stdout))
        else
          cb(true, { processed = {}, skipped_unchanged = { 0 }, flagged_fixed = {} })
        end
        staged_done = true
      end)

      vim.cmd("MunchkinStage 0")
      h.wait_for(2000, function() return staged_done end)

      vim.cmd("MunchkinProcess 0")
      vim.cmd("MunchkinTransfer 0 claude cl-77")
      local _, st_t = cli.run_sync({ "status", "--repo", repo })
      h.assert_eq(st_t.issues[1].agent, "claude")
      h.assert_eq(st_t.issues[1].convo_id, "cl-77")

      -- Buffer issue-ID inference when editing the staged YAML directly
      vim.cmd("edit " .. vim.fn.fnameescape(st_t.issues[1].path))
      vim.cmd("MunchkinApprove")
      local _, st_a = cli.run_sync({ "status", "--repo", repo })
      h.assert_eq(st_a.counts.fixed, 1)

      vim.cmd("MunchkinReopen 0")
      local _, st_ro = cli.run_sync({ "status", "--repo", repo })
      h.assert_eq(st_ro.counts.staged, 1)

      vim.cmd("MunchkinClear!")
      h.assert_true(vim.uv.fs_stat(repo .. "/.munchkin") == nil)
    end)

    it("handles invalid arguments cleanly without throwing", function()
      local repo = h.mk_tmp_git_repo("cmds_err")
      vim.fn.chdir(repo)
      local msgs = h.capture_notify()

      vim.cmd("MunchkinStage")
      h.assert_eq(msgs[#msgs].level, vim.log.levels.ERROR)

      vim.cmd("MunchkinProcess")
      h.assert_eq(msgs[#msgs].level, vim.log.levels.ERROR)

      vim.cmd("MunchkinApprove")
      h.assert_eq(msgs[#msgs].level, vim.log.levels.ERROR)

      vim.cmd("MunchkinReopen")
      h.assert_eq(msgs[#msgs].level, vim.log.levels.ERROR)

      vim.cmd("MunchkinTransfer bad args")
      h.assert_eq(msgs[#msgs].level, vim.log.levels.ERROR)
    end)
  end)
end
