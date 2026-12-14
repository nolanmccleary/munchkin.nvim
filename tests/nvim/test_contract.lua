return function(T)
  local h = T.helpers
  local munchkin = require("munchkin")

  local EXPECTED_USER_CMDS = {
    MunchkinApprove = true,
    MunchkinAssess = true,
    MunchkinBoard = true,
    MunchkinClear = true,
    MunchkinDiff = true,
    MunchkinInit = true,
    MunchkinInterrogate = true,
    MunchkinIssue = true,
    MunchkinIssues = true,
    MunchkinPause = true,
    MunchkinProcess = true,
    MunchkinReopen = true,
    MunchkinRestart = true,
    MunchkinResume = true,
    MunchkinStage = true,
    MunchkinStatus = true,
    MunchkinTransfer = true,
  }

  local EXPECTED_CONFIG_LEAVES = {
    ["auto_init"] = true,
    ["color_cursor"] = true,
    ["color_fixed"] = true,
    ["color_pending"] = true,
    ["color_staged"] = true,
    ["headless_skip_permissions"] = true,
    ["python_cmd"] = true,
    ["watch"] = true,
  }

  local UNEXECUTABLE_HEADLESS = {}

  T.describe("contract", function(it)
    it("enforces live :Munchkin* user command parity and zero lowercase leaks", function()
      local cmds = vim.api.nvim_get_commands({ builtin = false })
      local actual = {}
      for name, _ in pairs(cmds) do
        if name:match("^Munchkin") then
          actual[name] = true
        elseif name:match("^munchkin") then
          error("Lowercase user command leak ':" .. name .. "' detected!")
        end
      end
      for name, _ in pairs(EXPECTED_USER_CMDS) do
        h.assert_true(actual[name] == true, "Missing live user command ':" .. name .. "'")
      end
      for name, _ in pairs(actual) do
        h.assert_true(EXPECTED_USER_CMDS[name] == true, "Undocumented live user command ':" .. name .. "'")
      end
    end)

    it("enforces config leaf-key parity against munchkin.defaults() and lua/munchkin/config.lua", function()
      local defs = munchkin.defaults()
      local cfg_src = h.read_file("lua/munchkin/config.lua")
      local def_block = assert(cfg_src:match("M%.defaults%s*=%s*(%b{})"), "Failed to parse M.defaults")
      local source_leaves = {}
      for line in def_block:gmatch("[^\r\n]+") do
        local stripped = line:gsub("%-%-.*$", "")
        local k = stripped:match("^%s*([%w_]+)%s*=")
        if k then
          source_leaves[k] = true
        end
      end

      for k, _ in pairs(defs) do
        h.assert_true(source_leaves[k] == true, "Runtime leaf missing in source: " .. k)
      end
      for k, _ in pairs(source_leaves) do
        h.assert_true(EXPECTED_CONFIG_LEAVES[k] == true, "New config leaf missing in EXPECTED_CONFIG_LEAVES: " .. k)
      end
      for k, _ in pairs(EXPECTED_CONFIG_LEAVES) do
        h.assert_true(source_leaves[k] == true, "Documented config leaf removed from config.lua: " .. k)
      end
    end)

    it("verifies Lua public export call-witnessing gate (anti-checkbox-gaming)", function()
      if T.is_filtered then
        return
      end

      local allow_count = vim.tbl_count(UNEXECUTABLE_HEADLESS)
      h.assert_true(allow_count <= 5, "UNEXECUTABLE_HEADLESS exceeded strict cap of 5")

      local pub = T.get_public_exports()
      local called = T.get_called_exports()
      local uncalled = {}
      for fq, _ in pairs(pub) do
        if not called[fq] and not UNEXECUTABLE_HEADLESS[fq] then
          table.insert(uncalled, fq)
        end
      end
      table.sort(uncalled)
      h.assert_eq(
        #uncalled,
        0,
        "Untested public Lua export(s):\n  - " .. table.concat(uncalled, "\n  - ")
      )
    end)
  end)
end
