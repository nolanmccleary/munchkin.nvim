local cli = require("munchkin.cli")
local commands = require("munchkin.commands")
local config = require("munchkin.config")

local M = {
  _did_setup = false,
  _watcher = nil,
  _watch_timer = nil,
  _watch_gen = 0,
  _status_cache = {},
}

function M._read_json(path)
  local fd = vim.uv.fs_open(path, "r", 438)
  if not fd then
    return nil
  end
  local stat = vim.uv.fs_fstat(fd)
  local raw = stat and vim.uv.fs_read(fd, stat.size, 0) or nil
  vim.uv.fs_close(fd)
  if not raw then
    return nil
  end
  local ok, dec = pcall(vim.json.decode, raw)
  return (ok and type(dec) == "table") and dec or nil
end

function M._walk_issue_yamls(m_dir, buckets, fn)
  local ad = vim.uv.fs_scandir(m_dir)
  if not ad then
    return
  end
  while true do
    local agent_name, atype = vim.uv.fs_scandir_next(ad)
    if not agent_name then
      break
    end
    if atype == "directory" and agent_name ~= "consults" and not agent_name:match("^%.") then
      local cd = vim.uv.fs_scandir(m_dir .. "/" .. agent_name)
      if cd then
        while true do
          local convo_name, ctype = vim.uv.fs_scandir_next(cd)
          if not convo_name then
            break
          end
          if ctype == "directory" and not convo_name:match("^%.") then
            for _, bucket in ipairs(buckets) do
              local bd = vim.uv.fs_scandir(m_dir .. "/" .. agent_name .. "/" .. convo_name .. "/" .. bucket)
              if bd then
                while true do
                  local fname, ftype = vim.uv.fs_scandir_next(bd)
                  if not fname then
                    break
                  end
                  if ftype == "file" and fname:match("%.yaml$") then
                    fn(bucket, fname)
                  end
                end
              end
            end
          end
        end
      end
    end
  end
end

function M.statusline(repo_root)
  local repo = repo_root or cli.repo_root()
  local state_file = repo .. "/.munchkin/.state.json"
  local st_stat = vim.uv.fs_stat(state_file)
  if not st_stat then
    M._status_cache[repo] = nil
    return ""
  end

  local now = vim.uv.hrtime()
  local cached = M._status_cache[repo]
  local mtime_key = tostring(st_stat.mtime.sec) .. ":" .. tostring(st_stat.mtime.nsec)
  if cached and cached.mtime == mtime_key and (now - cached.ts) < 1000000000 then
    return cached.text
  end

  local st = M._read_json(state_file)
  if not st then
    return ""
  end

  local text
  if st.paused == true then
    text = "Munchkin [PAUSED]"
  else
    local running = 0
    if type(st.sessions) == "table" then
      for _, sess in pairs(st.sessions) do
        if type(sess) == "table" and sess.run_state == "running" then
          running = running + 1
        end
      end
    end
    local paused_n = type(st.paused_sessions) == "table" and #st.paused_sessions or 0
    local queued_n = 0
    if type(st.dispatch_queue) == "table" then
      for _, qitems in pairs(st.dispatch_queue) do
        if type(qitems) == "table" then
          queued_n = queued_n + #qitems
        end
      end
    end
    local counts = { issues = 0, staged = 0 }
    M._walk_issue_yamls(repo .. "/.munchkin", { "issues", "staged" }, function(bucket)
      counts[bucket] = counts[bucket] + 1
    end)

    local parts = {}
    if running > 0 then
      table.insert(parts, string.format("%d running", running))
    end
    if queued_n > 0 then
      table.insert(parts, string.format("%d queued", queued_n))
    end
    if paused_n > 0 then
      table.insert(parts, string.format("%d paused", paused_n))
    end
    if counts.staged > 0 then
      table.insert(parts, string.format("%d staged", counts.staged))
    end
    if counts.issues > 0 then
      table.insert(parts, string.format("%d %s", counts.issues, counts.issues == 1 and "issue" or "issues"))
    end
    text = (#parts == 0) and "Munchkin: idle" or ("Munchkin: " .. table.concat(parts, " · "))
  end

  M._status_cache[repo] = { ts = now, mtime = mtime_key, text = text }
  return text
end

function M.defaults()
  return vim.deepcopy(config.defaults)
end

function M.stop_watcher()
  M._watch_gen = (M._watch_gen or 0) + 1
  if M._watch_timer then
    pcall(function() M._watch_timer:stop() end)
    pcall(function() M._watch_timer:close() end)
    M._watch_timer = nil
  end
  if M._watcher then
    pcall(function() M._watcher:stop() end)
    pcall(function() M._watcher:close() end)
    M._watcher = nil
  end
end

function M.ensure_watcher(repo_root)
  M.stop_watcher()
  if not config.options.watch or type(repo_root) ~= "string" or repo_root == "" then
    return
  end
  local m_dir = repo_root .. "/.munchkin"
  if not vim.uv.fs_stat(m_dir) then
    return
  end
  local gen = M._watch_gen
  local handle = vim.uv.new_fs_event()
  if not handle then
    return
  end
  local ok_start, started = pcall(function()
    return handle:start(m_dir, { recursive = true }, vim.schedule_wrap(function()
      if gen ~= M._watch_gen then
        return
      end
      if M._watch_timer then
        pcall(function() M._watch_timer:stop() end)
        pcall(function() M._watch_timer:close() end)
        M._watch_timer = nil
      end
      local timer = vim.uv.new_timer()
      M._watch_timer = timer
      if timer then
        timer:start(50, 0, vim.schedule_wrap(function()
          if M._watch_timer == timer then
            pcall(function() timer:stop() end)
            pcall(function() timer:close() end)
            M._watch_timer = nil
          end
          if gen ~= M._watch_gen then
            return
          end
          M._status_cache = {}
          if vim.fn.getcmdwintype() == "" then
            pcall(vim.cmd, "checktime")
          end
          local ok_b, board_mod = pcall(require, "munchkin.board")
          if ok_b and type(board_mod._on_fs_change) == "function" then
            board_mod._on_fs_change()
          end
          local ok_i, int_mod = pcall(require, "munchkin.interrogate")
          if ok_i and type(int_mod._on_fs_change) == "function" then
            int_mod._on_fs_change()
          end
          local ok_a, assess_mod = pcall(require, "munchkin.assess")
          if ok_a and type(assess_mod._on_fs_change) == "function" then
            assess_mod._on_fs_change()
          end
        end))
      end
    end))
  end)
  if ok_start and started ~= false then
    M._watcher = handle
  else
    pcall(function() handle:close() end)
  end
end

function M.setup(opts)
  config.setup(opts)
  commands.register()

  local repo = cli.repo_root()
  if config.options.auto_init and not vim.uv.fs_stat(repo .. "/.munchkin") then
    cli.run_sync({ "init", "--repo", repo })
  end
  M.ensure_watcher(repo)

  local group = vim.api.nvim_create_augroup("MunchkinWatch", { clear = true })
  vim.api.nvim_create_autocmd({ "BufEnter", "FocusGained" }, {
    group = group,
    pattern = { "*.yaml" },
    callback = function(args)
      if args.file:find("/.munchkin/", 1, true) and vim.fn.getcmdwintype() == "" then
        pcall(vim.cmd, "checktime")
      end
    end,
  })

  M._did_setup = true
end

return M
