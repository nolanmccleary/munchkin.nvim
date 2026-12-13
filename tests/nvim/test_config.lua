return function(T)
  local h = T.helpers
  local config = require("munchkin.config")

  T.describe("config", function(it)
    it("merges overrides without mutating defaults", function()
      local out = config.setup({ watch = false, python_cmd = "python3.11" })
      h.assert_eq(out.watch, false)
      h.assert_eq(out.python_cmd, "python3.11")
      h.assert_eq(out.auto_init, false)
      h.assert_eq(config.defaults.watch, true)
      h.assert_eq(config.defaults.python_cmd, "python3")

      config.setup({})
      h.assert_eq(config.options.watch, true)
    end)
  end)
end
