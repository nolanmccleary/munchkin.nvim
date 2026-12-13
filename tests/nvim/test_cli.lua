return function(T)
  local h = T.helpers
  local cli = require("munchkin.cli")

  T.describe("cli", function(it)
    it("resolves plugin_root and repo_root from git or .munchkin", function()
      local root = cli.plugin_root()
      h.assert_true(vim.uv.fs_stat(root .. "/python/munchkin/cli.py") ~= nil, "plugin_root missing cli.py")

      local repo = h.mk_tmp_git_repo("cli_root")
      local sub = repo .. "/a/b"
      vim.fn.mkdir(sub, "p")
      local f = h.write_file(sub .. "/file.txt", "hi\n")
      vim.cmd("edit " .. vim.fn.fnameescape(f))
      h.assert_eq(vim.fn.resolve(cli.repo_root()), vim.fn.resolve(repo))
    end)

    it("executes run_sync and run_async cleanly", function()
      local repo = h.mk_tmp_git_repo("cli_exec")
      vim.fn.chdir(repo)

      local ok1, res1 = cli.run_sync({ "init", "--repo", repo })
      h.assert_true(ok1, vim.inspect(res1))
      h.assert_true(res1.initialized)

      -- Error propagation on bad command args
      local ok_err, err_msg = cli.run_sync({ "reopen", "--repo", repo, "999" })
      h.assert_false(ok_err)
      h.assert_contains(tostring(err_msg), "999")

      -- Async execution
      local done, async_ok, async_data = false, false, nil
      cli.run_async({ "status", "--repo", repo }, function(ok, data)
        async_ok = ok
        async_data = data
        done = true
      end)
      h.wait_for(3000, function() return done end, "run_async did not complete")
      h.assert_true(async_ok)
      h.assert_true(async_data.initialized)
    end)
  end)
end
