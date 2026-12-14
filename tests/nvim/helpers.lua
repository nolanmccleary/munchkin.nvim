-- Shared test helpers, assertions, fixtures, tracked monkey-patching, and isolation teardown.

local M = {}

local ORIG_CWD = vim.fn.getcwd()
local case_patches = {}
local case_envs = {}
local case_tmp_dirs = {}

function M.assert_true(cond, msg)
  if not cond then
    error(msg or "Assertion failed (expected truthy)", 2)
  end
end

function M.assert_false(cond, msg)
  if cond then
    error(msg or ("Assertion failed (expected falsy, got " .. vim.inspect(cond) .. ")"), 2)
  end
end

function M.assert_eq(got, exp, msg)
  if got ~= exp then
    error(string.format("%s: expected %s, got %s", msg or "assert_eq", vim.inspect(exp), vim.inspect(got)), 2)
  end
end

function M.assert_neq(got, unexpected, msg)
  if got == unexpected then
    error(string.format("%s: did not expect %s", msg or "assert_neq", vim.inspect(unexpected)), 2)
  end
end

function M.assert_match(got, pattern, msg)
  local s = tostring(got or "")
  if not s:match(pattern) then
    error(string.format("%s: %s did not match %s", msg or "assert_match", vim.inspect(s), vim.inspect(pattern)), 2)
  end
end

function M.assert_contains(got, substr, msg)
  local s = tostring(got or "")
  if not s:find(substr, 1, true) then
    error(string.format("%s: %s did not contain %s", msg or "assert_contains", vim.inspect(s), vim.inspect(substr)), 2)
  end
end

function M.assert_tbl_eq(got, exp, msg)
  if not vim.deep_equal(got, exp) then
    error(string.format("%s: expected %s, got %s", msg or "assert_tbl_eq", vim.inspect(exp), vim.inspect(got)), 2)
  end
end

function M.wait_for(ms, pred, msg, interval)
  local ok = vim.wait(ms, pred, interval or 10)
  if not ok then
    error(msg or string.format("Timed out after %dms waiting for condition", ms), 2)
  end
  return true
end

function M.patch(tbl, key, val)
  table.insert(case_patches, { tbl = tbl, key = key, orig = tbl[key] })
  tbl[key] = val
end

function M.set_env(name, val)
  table.insert(case_envs, { name = name, orig = vim.env[name] })
  vim.env[name] = val
end

function M.mk_tmp_dir(prefix)
  local d = vim.fn.tempname() .. (prefix and ("_" .. prefix) or "")
  vim.fn.mkdir(d, "p")
  table.insert(case_tmp_dirs, d)
  return d
end

function M.mk_tmp_git_repo(prefix)
  local d = M.mk_tmp_dir(prefix or "repo")
  local res = vim.system({ "git", "init", d }, { text = true }):wait()
  M.assert_eq(res.code, 0, "git init failed")
  return d
end

function M.write_file(path, text)
  local parent = vim.fn.fnamemodify(path, ":h")
  if parent and parent ~= "" then
    vim.fn.mkdir(parent, "p")
  end
  local f = assert(io.open(path, "wb"))
  f:write(text)
  f:close()
  return path
end

function M.read_file(path)
  local f = assert(io.open(path, "rb"))
  local s = f:read("*a")
  f:close()
  return s
end

function M.capture_notify()
  local msgs = {}
  M.patch(vim, "notify", function(msg, level)
    table.insert(msgs, { msg = tostring(msg), level = level })
  end)
  return msgs
end

function M.cleanup_case()
  for i = #case_patches, 1, -1 do
    local p = case_patches[i]
    p.tbl[p.key] = p.orig
  end
  case_patches = {}

  for i = #case_envs, 1, -1 do
    local e = case_envs[i]
    vim.env[e.name] = e.orig
  end
  case_envs = {}

  local munchkin = require("munchkin")
  pcall(munchkin.stop_watcher)
  pcall(munchkin.setup, { watch = false })
  pcall(require("munchkin.cli")._clear_root_cache)
  pcall(vim.fn.chdir, ORIG_CWD)

  pcall(vim.cmd, "silent! only!")
  local scratch = vim.api.nvim_create_buf(false, true)
  pcall(vim.api.nvim_win_set_buf, 0, scratch)
  for _, b in ipairs(vim.api.nvim_list_bufs()) do
    if b ~= scratch and vim.api.nvim_buf_is_valid(b) then
      pcall(vim.api.nvim_buf_delete, b, { force = true })
    end
  end

  for _, d in ipairs(case_tmp_dirs) do
    pcall(vim.fn.delete, d, "rf")
  end
  case_tmp_dirs = {}
end

return M
