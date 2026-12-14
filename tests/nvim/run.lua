-- Pure-Lua headless test runner for munchkin (Neovim >= 0.10 compatible, zero external deps).

local uv = vim.uv
local helpers = dofile("tests/nvim/helpers.lua")

local T = {
  helpers = helpers,
  suites = {},
  _suite_order = {},
}

local LUA_MODULES = {
  "munchkin",
  "munchkin.assess",
  "munchkin.board",
  "munchkin.cli",
  "munchkin.commands",
  "munchkin.config",
  "munchkin.health",
  "munchkin.interrogate",
  "munchkin.issue",
  "munchkin.ui",
  "munchkin.windows",
}

local public_exports = {}
local called_exports = {}
local witness_active = false

local function install_call_witnesses()
  local listed_mods = {}
  for _, mod_name in ipairs(LUA_MODULES) do
    listed_mods[mod_name] = true
    local mod = require(mod_name)
    for key, val in pairs(mod) do
      if type(key) == "string" and not key:match("^_") and type(val) == "function" then
        local fq = mod_name .. "." .. key
        public_exports[fq] = true
        local orig = val
        mod[key] = function(...)
          if witness_active then
            called_exports[fq] = true
          end
          return orig(...)
        end
      end
    end
  end

  local lua_files = vim.fn.glob("lua/munchkin/*.lua", false, true)
  table.sort(lua_files)
  for _, lf in ipairs(lua_files) do
    local base = lf:match("lua/munchkin/([^/]+)%.lua$")
    if base then
      local mod_name = (base == "init") and "munchkin" or ("munchkin." .. base)
      if not listed_mods[mod_name] then
        error("New lua/munchkin module not listed in LUA_MODULES in tests/nvim/run.lua: " .. mod_name)
      end
    end
  end
end

function T.get_public_exports()
  return public_exports
end

function T.get_called_exports()
  return called_exports
end

function T.describe(suite_name, builder)
  if not T.suites[suite_name] then
    T.suites[suite_name] = {}
    table.insert(T._suite_order, suite_name)
  end
  local cases = T.suites[suite_name]
  local function it(case_name, fn)
    table.insert(cases, { name = case_name, fn = fn })
  end
  builder(it)
end

-- Optional zero-dep LuaJIT line coverage hook when MUNCHKIN_LUA_COV=1
local cov_enabled = (vim.env.MUNCHKIN_LUA_COV == "1")
local cov_hits = {}
local cov_source_map = {}
local cov_root_pat = nil

local function init_lua_cov()
  if not cov_enabled then
    return
  end
  local root = vim.fn.fnamemodify(vim.fn.getcwd(), ":p"):gsub("/+$", "")
  cov_root_pat = root .. "/lua/munchkin/"
  local function on_line(_ev, line)
    if not line or line <= 0 then
      return
    end
    local info = debug.getinfo(2, "S")
    local src = info and info.source or nil
    if not src then
      return
    end
    local rel = cov_source_map[src]
    if rel == nil then
      local clean = src:sub(1, 1) == "@" and src:sub(2) or src
      if not clean:match("^/") and not clean:match("^%a:[/\\]") and cov_root_pat then
        clean = cov_root_pat:gsub("/lua/munchkin/$", "/") .. clean
      end
      local norm = vim.fn.fnamemodify(clean, ":p")
      local idx = norm:find("/lua/munchkin/", 1, true)
      if idx and cov_root_pat and norm:find(cov_root_pat, 1, true) == 1 then
        rel = norm:sub(idx + 1)
      else
        rel = false
      end
      cov_source_map[src] = rel
    end
    if rel then
      cov_hits[rel] = cov_hits[rel] or {}
      cov_hits[rel][line] = (cov_hits[rel][line] or 0) + 1
    end
  end
  debug.sethook(on_line, "l")
end

local function report_lua_cov()
  if not cov_enabled then
    return
  end
  debug.sethook()
  local files = vim.fn.glob("lua/munchkin/*.lua", false, true)
  table.sort(files)
  local total_exec, total_hit = 0, 0
  print("== Lua Line Coverage (--audit) ==")
  for _, fp in ipairs(files) do
    local lines = vim.fn.readfile(fp)
    local exec_lines = 0
    local hit_lines = 0
    local hits = cov_hits[fp] or {}
    local in_ml_comment = false
    for lno, ln in ipairs(lines) do
      local t = vim.trim(ln)
      if in_ml_comment then
        if t:find("]]", 1, true) then
          in_ml_comment = false
        end
      elseif t:match("^%-%-%[%[") then
        if not t:find("]]", 1, true) then
          in_ml_comment = true
        end
      elseif t ~= "" and not t:match("^%-%-") and t ~= "end" and t ~= "end)" and t ~= "}" and t ~= "}," and t ~= "else" then
        exec_lines = exec_lines + 1
        if (hits[lno] or 0) > 0 then
          hit_lines = hit_lines + 1
        end
      end
    end
    total_exec = total_exec + exec_lines
    total_hit = total_hit + hit_lines
    local pct = exec_lines > 0 and (hit_lines * 100.0 / exec_lines) or 100.0
    print(string.format("  %-24s %4d / %4d (%5.1f%%)", fp:gsub("^lua/munchkin/", ""), hit_lines, exec_lines, pct))
  end
  local tot_pct = total_exec > 0 and (total_hit * 100.0 / total_exec) or 100.0
  print(string.format("  TOTAL                    %4d / %4d (%5.1f%%)", total_hit, total_exec, tot_pct))
end

local DOMAIN_FILES = {
  "tests/nvim/test_plugin.lua",
  "tests/nvim/test_config.lua",
  "tests/nvim/test_cli.lua",
  "tests/nvim/test_commands.lua",
  "tests/nvim/test_board.lua",
  "tests/nvim/test_issue.lua",
  "tests/nvim/test_interrogate.lua",
  "tests/nvim/test_assess.lua",
  "tests/nvim/test_watcher.lua",
  "tests/nvim/test_health.lua",
  "tests/nvim/test_contract.lua", -- Must run last so call witnesses observe all prior suites
}

install_call_witnesses()
require("munchkin").setup({ watch = false })
init_lua_cov()

local listed_files = {}
for _, path in ipairs(DOMAIN_FILES) do
  listed_files[path] = true
  assert(uv.fs_stat(path), "Missing Lua test file listed in DOMAIN_FILES: " .. path)
  local loader = assert(loadfile(path))
  local register = loader()
  assert(type(register) == "function", "Expected `return function(T)` from " .. path)
  register(T)
end

local disk_files = vim.fn.glob("tests/nvim/test_*.lua", false, true)
table.sort(disk_files)
for _, df in ipairs(disk_files) do
  local norm = df:gsub("\\", "/")
  if not listed_files[norm] then
    error("Orphan Lua test file not listed in DOMAIN_FILES in tests/nvim/run.lua: " .. norm)
  end
end

local filter = vim.env.MUNCHKIN_TEST_FILTER
T.is_filtered = (filter ~= nil and filter ~= "")
local fail_fast = (vim.env.MUNCHKIN_FAIL_FAST == "1")
local passed, failed = 0, 0
local failures = {}
local t_all0 = uv.hrtime()

for _, sname in ipairs(T._suite_order) do
  for _, case in ipairs(T.suites[sname]) do
    local full_name = sname .. "::" .. case.name
    if not T.is_filtered or full_name:find(filter) then
      local t0 = uv.hrtime()
      witness_active = true
      local ok, err = xpcall(case.fn, debug.traceback)
      witness_active = false
      local ok_clean, err_clean = xpcall(helpers.cleanup_case, debug.traceback)
      local ms = (uv.hrtime() - t0) / 1e6
      if ok and ok_clean then
        passed = passed + 1
      else
        failed = failed + 1
        local msg = ok and ("cleanup error: " .. tostring(err_clean)) or tostring(err)
        table.insert(failures, { name = full_name, err = msg })
        print(string.format("[FAIL] %s (%.1fms)", full_name, ms))
        if fail_fast then
          break
        end
      end
    end
  end
  if fail_fast and failed > 0 then
    break
  end
end

if not T.is_filtered and passed == 0 then
  failed = failed + 1
  table.insert(failures, { name = "runner::nonempty", err = "Zero Lua test cases executed!" })
end

report_lua_cov()

local total_ms = (uv.hrtime() - t_all0) / 1e6
print(string.format("LUA_SUITE_SUMMARY passed=%d failed=%d elapsed_ms=%.1f", passed, failed, total_ms))

if failed > 0 then
  for _, f in ipairs(failures) do
    if vim.env.GITHUB_ACTIONS == "true" then
      io.stderr:write(string.format("::error title=%s::%s\n", f.name, f.err:gsub("\n", " | ")))
    end
    io.stderr:write(string.format("\n--- FAILURE: %s ---\n%s\n", f.name, f.err))
  end
  vim.cmd("cquit 1")
end

print("ALL_MUNCHKIN_NVIM_HEADLESS_TESTS_OK")
