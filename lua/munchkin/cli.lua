local config = require("munchkin.config")

local M = {}

local PLUGIN_ROOT = vim.fn.fnamemodify(debug.getinfo(1, "S").source:sub(2), ":p:h:h:h")
local root_cache = {}
local root_au_ready = false
local worker = nil
local leave_au_ready = false

function M.plugin_root()
  return PLUGIN_ROOT
end

function M.repo_root()
  if not root_au_ready then
    root_au_ready = true
    local grp = vim.api.nvim_create_augroup("MunchkinRepoCache", { clear = true })
    vim.api.nvim_create_autocmd({ "BufEnter", "DirChanged" }, {
      group = grp,
      callback = function()
        root_cache = {}
      end,
    })
  end
  local buf_name = vim.api.nvim_buf_get_name(0)
  local start = (buf_name ~= "" and vim.uv.fs_stat(buf_name)) and vim.fs.dirname(buf_name) or vim.fn.getcwd()
  local cwd = vim.fn.getcwd()
  local key = cwd .. "\0" .. start
  if root_cache[key] then
    return root_cache[key]
  end
  local found = vim.fs.find({ ".munchkin", ".git" }, { path = start, upward = true })
  if found and #found > 0 then
    local root = vim.fs.dirname(found[1])
    root_cache[key] = root
    return root
  end
  return cwd
end

local function python_env()
  local cur_pp = vim.env.PYTHONPATH
  local py_dir = PLUGIN_ROOT .. "/python"
  local pp = (cur_pp and cur_pp ~= "") and (py_dir .. ":" .. cur_pp) or py_dir
  local env = { PYTHONPATH = pp }
  local skip = config.options.headless_skip_permissions
  if skip then
    env.MUNCHKIN_HEADLESS_SKIP_PERMISSIONS = "1"
  end
  local py = config.options.python_cmd or "python3"
  return py, env, py .. "|" .. tostring(skip) .. "|" .. pp
end

local function build_cmd(args)
  local py, env = python_env()
  local cmd = { py, "-m", "munchkin.cli" }
  vim.list_extend(cmd, args)
  return cmd, { cwd = M.repo_root(), env = env, text = true }
end

local function decode_payload(code, decoded, raw_fallback, stderr)
  if type(decoded) == "table" then
    if code == 0 and decoded.ok ~= false then
      return true, decoded
    end
    return false, decoded.error or decoded
  end
  if code == 0 then
    return true, { ok = true, raw = raw_fallback or "" }
  end
  return false, (stderr and stderr ~= "" and stderr) or ("munchkin exited with code " .. tostring(code))
end

local function parse_result(res)
  local stdout = vim.trim(res.stdout or "")
  local stderr = vim.trim(res.stderr or "")
  if stdout ~= "" then
    local ok_json, decoded = pcall(vim.json.decode, stdout)
    if ok_json and type(decoded) == "table" then
      return decode_payload(res.code, decoded, stdout, stderr)
    end
  end
  return decode_payload(res.code, nil, stdout, stderr)
end

function M._stop_worker()
  local w = worker
  worker = nil
  if w and w.proc then
    w.dead = true
    pcall(function() w.proc:write(nil) end)
    pcall(function() w.proc:kill("sigterm") end)
  end
end

local function ensure_worker()
  local py, env, key = python_env()
  if worker and (worker.dead or worker.key ~= key or (worker.proc and worker.proc:is_closing())) then
    M._stop_worker()
  end
  if worker then
    return worker
  end

  if not leave_au_ready then
    leave_au_ready = true
    vim.api.nvim_create_autocmd("VimLeavePre", {
      group = vim.api.nvim_create_augroup("MunchkinWorkerExit", { clear = true }),
      callback = function()
        M._stop_worker()
      end,
    })
  end

  local w = { key = key, buf = "", line = nil, busy = false, dead = false }
  local ok_spawn, proc = pcall(
    vim.system,
    { py, "-m", "munchkin.cli", "--worker" },
    {
      stdin = true,
      text = true,
      cwd = PLUGIN_ROOT,
      env = env,
      stdout = function(err, data)
        if err or not data then
          w.dead = true
          return
        end
        w.buf = w.buf .. data
        local nl = w.buf:find("\n", 1, true)
        if nl then
          w.line = w.buf:sub(1, nl - 1)
          w.buf = w.buf:sub(nl + 1)
        end
      end,
    },
    function()
      w.dead = true
    end
  )
  if not ok_spawn or not proc then
    return nil
  end
  w.proc = proc
  worker = w
  return w
end

local function run_sync_oneshot(args)
  local cmd, sys_opts = build_cmd(args)
  return parse_result(vim.system(cmd, sys_opts):wait())
end

function M.run_sync(args)
  local w = ensure_worker()
  if not w or w.busy then
    return run_sync_oneshot(args)
  end

  w.busy = true
  w.line = nil
  w.buf = ""
  local req_ok = pcall(function()
    w.proc:write(vim.json.encode({ args = args, cwd = M.repo_root() }) .. "\n")
  end)
  if not req_ok or w.dead then
    w.busy = false
    M._stop_worker()
    return run_sync_oneshot(args)
  end

  local done = vim.wait(10000, function()
    return w.line ~= nil or w.dead
  end, 1)
  local line = w.line
  w.line = nil
  w.busy = false

  if done and line and not w.dead then
    local ok_json, wrap = pcall(vim.json.decode, line)
    if ok_json and type(wrap) == "table" and wrap.code ~= nil then
      return decode_payload(wrap.code, wrap.data, line, nil)
    end
  end
  M._stop_worker()
  return run_sync_oneshot(args)
end

function M.run_async(args, on_done)
  local cmd, sys_opts = build_cmd(args)
  vim.system(cmd, sys_opts, vim.schedule_wrap(function(res)
    local ok, data_or_err = parse_result(res)
    on_done(ok, data_or_err)
  end))
end

return M
