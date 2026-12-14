return function(T)
  local h = T.helpers
  local munchkin = require("munchkin")
  local cli = require("munchkin.cli")

  T.describe("watcher", function(it)
    it("starts and stops fs watcher and reloads modified YAML buffers", function()
      local repo = h.mk_tmp_git_repo("watcher")
      vim.fn.chdir(repo)
      local ok, _ = cli.run_sync({ "init", "--repo", repo })
      h.assert_true(ok)

      local _, created = cli.run_sync({
        "create", "--repo", repo, "--convo", "cw1",
        "--title", "Watch test", "--summary", "Old summary", "--fix", "Fix",
      })
      local ypath = created.issue.path

      munchkin.setup({ watch = true })
      h.assert_true(munchkin._watcher ~= nil, "fs watcher should be active")

      vim.cmd("edit " .. vim.fn.fnameescape(ypath))
      local buf = vim.api.nvim_get_current_buf()
      local before = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
      h.assert_contains(before, "Old summary")

      -- Modify YAML externally on disk and verify fs_event watcher reloads it without manual checktime
      local updated = before:gsub("Old summary", "Updated externally")
      h.write_file(ypath, updated .. "\n")

      h.wait_for(2000, function()
        local cur = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
        return cur:find("Updated externally", 1, true) ~= nil
      end, "Buffer did not reload external YAML edit via fs_event watcher")

      munchkin.stop_watcher()
      h.assert_true(munchkin._watcher == nil)
    end)
  end)
end
