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

function M._clear_root_cache()
  root_cache = {}
end

function M.repo_root()
  local buf_repo = vim.b[0].munchkin_repo
  if type(buf_repo) == "string" and buf_repo ~= "" then
    return buf_repo
  end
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
  local cwd = vim.fn.getcwd()
  local start = cwd
  if buf_name ~= "" then
    local st = vim.uv.fs_stat(buf_name)
    if st then
      start = (st.type == "directory") and buf_name or vim.fs.dirname(buf_name)
    end
  end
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

local function decode_payload(code, decoded, raw_fallback, stderr, signal)
  local tbl = type(decoded) == "table" and decoded or nil
  if signal and signal ~= 0 then
    return false, (tbl and tbl.error) or ("munchkin killed by signal " .. tostring(signal)), tbl
  end
  if tbl then
    if code == 0 and tbl.ok ~= false then
      return true, tbl
    end
    return false, tbl.error or tbl, tbl
  end
  local msg = (stderr and stderr ~= "" and stderr)
    or (raw_fallback and raw_fallback ~= "" and ("invalid JSON from munchkin: " .. raw_fallback))
    or ("munchkin exited with code " .. tostring(code))
  return false, msg, nil
end

local function parse_result(res)
  if type(res) ~= "table" then
    return false, "munchkin process failed to execute", nil
  end
  local stdout = vim.trim(res.stdout or "")
  local stderr = vim.trim(res.stderr or "")
  if stdout ~= "" then
    local ok_json, decoded = pcall(vim.json.decode, stdout)
    if ok_json and type(decoded) == "table" then
      return decode_payload(res.code, decoded, stdout, stderr, res.signal)
    end
  end
  return decode_payload(res.code, nil, stdout, stderr, res.signal)
end

function M._stop_worker(target)
  local w = target or worker
  if not w then
    return
  end
  if worker == w then
    worker = nil
  end
  w.dead = true
  if w.proc then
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

local function is_readonly_args(args)
  local cmd = args and args[1]
  if cmd == "status" or cmd == "list" then
    return true
  end
  if cmd == "assess" then
    return args[2] == nil or args[2] == "view"
  end
  if cmd == "interrogate" then
    return args[2] == "status" or args[2] == "intent"
  end
  return false
end

local function run_sync_oneshot(args)
  local cmd, sys_opts = build_cmd(args)
  sys_opts.timeout = 15000
  local ok_spawn, proc = pcall(vim.system, cmd, sys_opts)
  if not ok_spawn or not proc then
    return false, "failed to spawn munchkin: " .. tostring(proc), nil
  end
  local ok_wait, res = pcall(function()
    return proc:wait(15000)
  end)
  if not ok_wait or not res then
    pcall(function() proc:kill("sigterm") end)
    return false, "munchkin command timed out or wait failed", nil
  end
  return parse_result(res)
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
    M._stop_worker(w)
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
      return decode_payload(wrap.code, wrap.data, line, nil, 0)
    end
  end
  M._stop_worker(w)
  if is_readonly_args(args) then
    return run_sync_oneshot(args)
  end
  return false, "munchkin worker timed out or failed on mutating command; refresh state before retrying", nil
end

function M.run_async(args, on_done)
  local cmd, sys_opts = build_cmd(args)
  sys_opts.timeout = 330000
  local ok_spawn, err_or_proc = pcall(vim.system, cmd, sys_opts, vim.schedule_wrap(function(res)
    local ok, data_or_err, decoded = parse_result(res)
    on_done(ok, data_or_err, decoded)
  end))
  if not ok_spawn or not err_or_proc then
    vim.schedule(function()
      on_done(false, "failed to spawn munchkin: " .. tostring(err_or_proc), nil)
    end)
  end
end

return M
