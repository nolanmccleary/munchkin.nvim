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

      -- Async execution returns (true, data) on success and (false, err, decoded) on JSON error
      local done, async_ok, async_data = false, false, nil
      cli.run_async({ "status", "--repo", repo }, function(ok, data)
        async_ok = ok
        async_data = data
        done = true
      end)
      h.wait_for(3000, function() return done end, "run_async did not complete")
      h.assert_true(async_ok)
      h.assert_true(async_data.initialized)

      local err_done, aerr_ok, aerr_msg, aerr_decoded = false, true, nil, nil
      cli.run_async({ "reopen", "--repo", repo, "999" }, function(ok, err, decoded)
        aerr_ok = ok
        aerr_msg = err
        aerr_decoded = decoded
        err_done = true
      end)
      h.wait_for(3000, function() return err_done end, "run_async error did not complete")
      h.assert_false(aerr_ok)
      h.assert_contains(tostring(aerr_msg), "999")
      h.assert_true(type(aerr_decoded) == "table" and aerr_decoded.ok == false)

      -- _clear_root_cache picks up new repo after chdir on unnamed buffer
      local repo2 = h.mk_tmp_git_repo("cli_exec_2")
      cli.run_sync({ "init", "--repo", repo2 })
      vim.cmd("enew")
      vim.fn.chdir(repo2)
      cli._clear_root_cache()
      h.assert_eq(vim.fn.resolve(cli.repo_root()), vim.fn.resolve(repo2))

      -- Bad JSON / mutating worker failure must NOT auto-retry
      cli._stop_worker()
      local config = require("munchkin.config")
      local orig_py = config.options.python_cmd
      local stub_dir = repo .. "/_stub"
      vim.fn.mkdir(stub_dir, "p")
      local count_file = stub_dir .. "/count.txt"
      local stub_py = stub_dir .. "/fake_py.py"
      h.write_file(stub_py, string.format([[#!/usr/bin/env python3
import json, sys
cf = %q
with open(cf, "a", encoding="utf-8") as fh:
    fh.write("x\n")
if sys.argv[1:] == ["-m", "munchkin.cli", "--worker"]:
    for line in sys.stdin:
        if not line.strip():
            continue
        req = json.loads(line)
        args = req.get("args") or []
        if args and args[0] == "stage":
            sys.stdout.write(json.dumps({"code": 1, "data": {"ok": False, "error": "mutating failed"}}) + "\n")
        else:
            sys.stdout.write("not valid json\n")
        sys.stdout.flush()
]], count_file))
      vim.fn.setfperm(stub_py, "rwxr-xr-x")
      config.options.python_cmd = stub_py

      local ok_mut, err_mut = cli.run_sync({ "stage", "--repo", repo, "0" })
      h.assert_false(ok_mut)
      h.assert_contains(tostring(err_mut), "mutating failed")
      local cnt_lines = vim.fn.readfile(count_file)
      h.assert_eq(#cnt_lines, 1, "Mutating worker command must not auto-retry")

      -- Non-JSON line cleanly stops worker & reports error
      local ok_bad, err_bad = cli.run_sync({ "status", "--repo", repo })
      h.assert_false(ok_bad)
      h.assert_true(err_bad ~= nil)

      cli._stop_worker()
      config.options.python_cmd = orig_py
    end)
  end)
end
