return function(T)
  local h = T.helpers
  local munchkin = require("munchkin")

  T.describe("plugin", function(it)
    it("loads plugin/munchkin.lua guard cleanly and supports auto_init", function()
      vim.g.loaded_munchkin = nil
      dofile("plugin/munchkin.lua")
      h.assert_eq(vim.g.loaded_munchkin, 1)

      -- Second load hits guard early
      dofile("plugin/munchkin.lua")
      h.assert_eq(vim.g.loaded_munchkin, 1)

      local repo = h.mk_tmp_git_repo("auto_init")
      vim.fn.chdir(repo)
      munchkin.setup({ auto_init = true, watch = false })
      h.assert_true(vim.uv.fs_stat(repo .. "/.munchkin/.state.json") ~= nil, "auto_init should create .munchkin")
    end)

    it("returns independent defaults copy from munchkin.defaults()", function()
      local d = munchkin.defaults()
      d.python_cmd = "mutated"
      h.assert_eq(munchkin.defaults().python_cmd, "python3")
    end)
  end)
end
