local config = require("munchkin.config")

local M = {}

local PLUGIN_ROOT = vim.fn.fnamemodify(debug.getinfo(1, "S").source:sub(2), ":p:h:h:h")

function M.plugin_root()
  return PLUGIN_ROOT
end

function M.repo_root()
  local buf_name = vim.api.nvim_buf_get_name(0)
  local start = (buf_name ~= "" and vim.uv.fs_stat(buf_name)) and vim.fs.dirname(buf_name) or vim.fn.getcwd()
  local found = vim.fs.find({ ".munchkin", ".git" }, { path = start, upward = true })
  if found and #found > 0 then
    return vim.fs.dirname(found[1])
  end
  return vim.fn.getcwd()
end

local function build_cmd(args)
  local root = M.plugin_root()
  local cmd = { config.options.python_cmd or "python3", "-m", "munchkin.cli" }
  vim.list_extend(cmd, args)
  local cur_pp = vim.env.PYTHONPATH
  local py_dir = root .. "/python"
  local pp = (cur_pp and cur_pp ~= "") and (py_dir .. ":" .. cur_pp) or py_dir
  local env = { PYTHONPATH = pp }
  if config.options.headless_skip_permissions then
    env.MUNCHKIN_HEADLESS_SKIP_PERMISSIONS = "1"
  end
  return cmd, {
    cwd = M.repo_root(),
    env = env,
    text = true,
  }
end

local function parse_result(res)
  local stdout = vim.trim(res.stdout or "")
  local stderr = vim.trim(res.stderr or "")
  if stdout ~= "" then
    local ok_json, decoded = pcall(vim.json.decode, stdout)
    if ok_json and type(decoded) == "table" then
      if res.code == 0 and decoded.ok ~= false then
        return true, decoded
      end
      return false, decoded.error or decoded
    end
  end
  if res.code == 0 then
    return true, { ok = true, raw = stdout }
  end
  return false, (stderr ~= "" and stderr or ("munchkin exited with code " .. tostring(res.code)))
end

function M.run_sync(args)
  local cmd, sys_opts = build_cmd(args)
  local res = vim.system(cmd, sys_opts):wait()
  return parse_result(res)
end

function M.run_async(args, on_done)
  local cmd, sys_opts = build_cmd(args)
  vim.system(cmd, sys_opts, vim.schedule_wrap(function(res)
    local ok, data_or_err = parse_result(res)
    on_done(ok, data_or_err)
  end))
end

return M
