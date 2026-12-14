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

      vim.cmd("MunchkinRestart")
      h.assert_contains(msgs[#msgs].msg, "restarted (reload")

      vim.cmd("MunchkinRestart!")
      h.assert_contains(msgs[#msgs].msg, "restarted (hard")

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

      vim.cmd("MunchkinRestart")
      h.assert_eq(msgs[#msgs].level, vim.log.levels.ERROR)
    end)

    it("exercises MunchkinRestart and MunchkinRestart! against a live MCP server subprocess", function()
      local repo = h.mk_tmp_git_repo("cmds_restart_live")
      vim.fn.chdir(repo)
      local msgs = h.capture_notify()

      vim.cmd("MunchkinInit")
      local stdin_pipe = vim.uv.new_pipe(false)
      local stdout_pipe = vim.uv.new_pipe(false)
      local stderr_pipe = vim.uv.new_pipe(false)
      local stdout_buf = ""
      local exited = false
      local exit_code = nil

      local handle, pid = vim.uv.spawn("python3", {
        args = { "-m", "munchkin.cli", "mcp", "--repo", repo },
        env = {
          "PATH=" .. tostring(vim.env.PATH or "/usr/bin:/bin"),
          "PYTHONPATH=" .. cli.plugin_root() .. "/python",
          "ANTIGRAVITY_CONVERSATION_ID=c-nvim-restart",
        },
        stdio = { stdin_pipe, stdout_pipe, stderr_pipe },
      }, function(code)
        exit_code = code
        exited = true
      end)
      h.assert_true(handle ~= nil and pid ~= nil, "failed to spawn MCP server process")

      stdout_pipe:read_start(function(err, data)
        if not err and data then
          stdout_buf = stdout_buf .. data
        end
      end)

      local function cleanup_proc()
        pcall(function() stdout_pipe:read_stop() end)
        pcall(function() stderr_pipe:read_stop() end)
        pcall(function() if not stdin_pipe:is_closing() then stdin_pipe:close() end end)
        pcall(function() if not stdout_pipe:is_closing() then stdout_pipe:close() end end)
        pcall(function() if not stderr_pipe:is_closing() then stderr_pipe:close() end end)
        if handle and not handle:is_closing() and not exited then
          pcall(function() handle:kill("sigkill") end)
        end
        vim.wait(1000, function() return exited end, 10)
        if handle and not handle:is_closing() then
          pcall(function() handle:close() end)
        end
      end

      local ok_test, test_err = pcall(function()
        h.wait_for(3000, function()
          local ok_s, st = cli.run_sync({ "status", "--repo", repo })
          if not ok_s or type(st) ~= "table" then
            return false
          end
          local ok_json, dec = pcall(vim.json.decode, h.read_file(repo .. "/.munchkin/.state.json"))
          if not ok_json or type(dec) ~= "table" then
            return false
          end
          for _, p in ipairs(dec.mcp_pids or {}) do
            if p == pid then
              return true
            end
          end
          return false
        end, "MCP subprocess never registered PID in .state.json")

        stdin_pipe:write('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n')
        h.wait_for(3000, function()
          return stdout_buf:find('"serverInfo"', 1, true) ~= nil
        end, "MCP subprocess did not respond to initialize")
        stdin_pipe:write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')

        vim.cmd("MunchkinRestart")
        h.assert_contains(msgs[#msgs].msg, "signaled=1 MCP process")
        h.wait_for(3000, function()
          return stdout_buf:find("notifications/tools/list_changed", 1, true) ~= nil
        end, "Live MCP server did not emit notifications/tools/list_changed after :MunchkinRestart")
        h.assert_false(exited, ":MunchkinRestart reload should keep MCP process running")

        -- Verify reloaded process still answers RPCs with full tools list
        stdin_pipe:write('{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n')
        h.wait_for(3000, function()
          return stdout_buf:find('"munchkin_record_assessment"', 1, true) ~= nil
        end, "Reloaded MCP process did not respond to tools/list")

        vim.cmd("MunchkinRestart!")
        h.assert_contains(msgs[#msgs].msg, "restarted (hard")
        h.assert_contains(msgs[#msgs].msg, "signaled=1 MCP process")
        h.assert_eq(msgs[#msgs].level, vim.log.levels.WARN)
        h.wait_for(3000, function() return exited end, ":MunchkinRestart! must terminate MCP server process")
        h.assert_true(exit_code ~= nil)
      end)
      cleanup_proc()
      h.assert_true(ok_test, test_err)
    end)
  end)
end
