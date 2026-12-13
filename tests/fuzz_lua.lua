-- Seed-reproducible headless Lua fuzz suite for munchkin.

local SEED = tonumber(vim.env.MUNCHKIN_FUZZ_SEED) or 42
local SCALE = math.max(1, tonumber(vim.env.MUNCHKIN_FUZZ_SCALE) or 1)
math.randomseed(SEED)

local munchkin = require("munchkin")
if not munchkin._did_setup then
  munchkin.setup({ watch = false })
end
local config = require("munchkin.config")
local cli = require("munchkin.cli")

local orig_notify = vim.notify
vim.notify = function() end

local failures = {}
local function fail(surface, idx, msg)
  table.insert(failures, string.format("[%s #%s] %s", surface, tostring(idx), tostring(msg)))
end

local BAD_ARGS = {
  "",
  "abc",
  "-999",
  "0 1 -all",
  "nonexistent",
  "--bad-flag",
  "1 2 3 4",
  "onlyone",
}

local tmp = vim.fn.tempname() .. "_lua_fuzz"
vim.fn.mkdir(tmp, "p")
vim.system({ "git", "init", tmp }, { text = true }):wait()
local orig_cwd = vim.fn.getcwd()
vim.fn.chdir(tmp)
cli.run_sync({ "init", "--repo", tmp })

-- 1. Fuzz config.setup
for i = 1, 50 * SCALE do
  local ok, err = pcall(config.setup, {
    watch = (i % 2 == 0),
    auto_init = false,
    headless_skip_permissions = (i % 2 == 1),
    color_pending = "#6366f1",
    color_staged = "#14b8a6",
    color_fixed = "#22c55e",
    color_cursor = "#eab308",
    python_cmd = (i % 3 == 0) and "python3" or nil,
  })
  if not ok then
    fail("config.setup", i, err)
  end
end

-- 2. Fuzz buffer path inference and malformed command arguments
local cmds = { "MunchkinStage", "MunchkinProcess", "MunchkinApprove", "MunchkinReopen", "MunchkinTransfer", "MunchkinDiff" }
for i = 1, 40 * SCALE do
  local cmd = cmds[((i - 1) % #cmds) + 1]
  local arg = BAD_ARGS[((i - 1) % #BAD_ARGS) + 1]
  if cmd == "MunchkinStage" or cmd == "MunchkinProcess" then
    -- Avoid triggering real headless agy; test malformed/uninitialized buffer paths & arg validation
    arg = (i % 2 == 0) and "" or "nonexistent_id"
  end
  local ok, err = pcall(vim.cmd, cmd .. (arg ~= "" and (" " .. arg) or ""))
  if not ok then
    fail(cmd, i, err)
  end
end

-- 3. Fuzz watcher start/stop cycles
for i = 1, 20 * SCALE do
  local ok1, e1 = pcall(munchkin.ensure_watcher, tmp)
  local ok2, e2 = pcall(munchkin.stop_watcher)
  if not ok1 then fail("ensure_watcher", i, e1) end
  if not ok2 then fail("stop_watcher", i, e2) end
end

vim.fn.chdir(orig_cwd)
vim.fn.delete(tmp, "rf")
vim.notify = orig_notify

if #failures > 0 then
  io.stderr:write(table.concat(failures, "\n") .. "\n")
  vim.cmd("cquit 1")
end

print(string.format("LUA_FUZZ_OK seed=%d scale=%d", SEED, SCALE))
