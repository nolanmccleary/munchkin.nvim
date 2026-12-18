local cli = require("munchkin.cli")
local windows = require("munchkin.windows")

local M = {}

local function notify(msg, level)
  vim.notify("munchkin: " .. (type(msg) == "table" and vim.inspect(msg) or tostring(msg)), level or vim.log.levels.INFO)
end

local function infer_buffer_issue_id()
  local name = vim.api.nvim_buf_get_name(0)
  return name ~= "" and name:match("[/\\]%.munchkin[/\\][^/\\]+[/\\][^/\\]+[/\\][a-z]+[/\\](%d+)%-[^/\\]+%.yaml$") or nil
end

local function resolve_targets(fargs, allow_all)
  if #fargs > 0 then
    return fargs
  end
  local inferred = infer_buffer_issue_id()
  if inferred then
    return { inferred }
  end
  return nil, allow_all
    and "Specify -all or one or more issue IDs (or run inside an issue YAML buffer)."
    or "Specify one or more issue IDs (or run inside an issue YAML buffer)."
end

local function reload_buffers()
  if vim.fn.getcmdwintype() == "" then
    pcall(vim.cmd, "checktime")
  end
end

local function run_sync_checked(args, do_reload)
  local ok, data = cli.run_sync(args)
  if do_reload then
    reload_buffers()
  end
  if not ok then
    notify(data, vim.log.levels.ERROR)
    return nil
  end
  return data
end

local function filter_prefix(candidates, lead)
  if not lead or lead == "" then
    return candidates
  end
  return vim.tbl_filter(function(c) return vim.startswith(c, lead) end, candidates)
end

local function read_session_prefixes(repo_path, include_qualified)
  local st = require("munchkin")._read_json(repo_path .. "/.munchkin/.state.json")
  if not st or type(st.sessions) ~= "table" then
    return {}
  end
  local seen, out = {}, {}
  for _, sess in pairs(st.sessions) do
    if type(sess) == "table" and type(sess.convo_id) == "string" then
      local pfx = sess.convo_id:sub(1, 8)
      if pfx ~= "" then
        if not seen[pfx] then
          seen[pfx] = true
          table.insert(out, pfx)
        end
        if include_qualified and type(sess.agent) == "string" and sess.agent ~= "" then
          local q = sess.agent .. "/" .. pfx
          if not seen[q] then
            seen[q] = true
            table.insert(out, q)
          end
        end
      end
    end
  end
  table.sort(out)
  return out
end

local function read_issue_ids(repo_path)
  local seen, ids = {}, {}
  require("munchkin")._walk_issue_yamls(repo_path .. "/.munchkin", { "issues", "staged", "fixed" }, function(_, fname)
    local id = fname:match("^(%d+)%-.*%.yaml$")
    if id and not seen[id] then
      seen[id] = true
      table.insert(ids, id)
    end
  end)
  table.sort(ids, function(a, b) return tonumber(a) < tonumber(b) end)
  return ids
end

local function find_exact_buf(name)
  for _, b in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(b) and vim.api.nvim_buf_get_name(b) == name then
      return b
    end
  end
  return nil
end

local function count_normal_wins()
  local n = 0
  for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
    local cfg = vim.api.nvim_win_get_config(w)
    if not (cfg and cfg.relative and cfg.relative ~= "") then
      n = n + 1
    end
  end
  return n
end

local function open_diff_scratch(repo_path, iss, diff_lines)
  local title = string.format("munchkin://diff/%d", iss.id)
  local buf = find_exact_buf(title)
  if not buf then
    buf = vim.api.nvim_create_buf(false, true)
    vim.bo[buf].buftype = "nofile"
    vim.bo[buf].bufhidden = "wipe"
    vim.bo[buf].swapfile = false
    vim.bo[buf].filetype = "diff"
    pcall(vim.api.nvim_buf_set_name, buf, title)
    vim.keymap.set("n", "q", function()
      local cfg = vim.api.nvim_win_get_config(0)
      local is_float = type(cfg) == "table" and cfg.relative ~= nil and cfg.relative ~= ""
      if is_float or count_normal_wins() > 1 then
        pcall(vim.api.nvim_win_close, 0, true)
      else
        pcall(vim.api.nvim_buf_delete, buf, { force = true })
      end
    end, { buffer = buf, silent = true, nowait = true })
  end

  vim.bo[buf].modifiable = true
  vim.api.nvim_buf_set_lines(buf, 0, -1, false, diff_lines)
  vim.bo[buf].modifiable = false

  local win = vim.fn.bufwinid(buf)
  if win ~= -1 then
    vim.api.nvim_set_current_win(win)
  else
    windows.open_rhs_vsplit(buf)
  end
  vim.b[buf].munchkin_diff_repo = repo_path
  vim.b[buf].munchkin_repo = repo_path
  return buf
end

function M.register()
  local repo = function() return cli.repo_root() end

  local function session_cmd(subcmd, key, fallback_msg)
    return function(opts)
      local args = { subcmd, "--repo", repo() }
      if opts.fargs[1] and opts.fargs[1] ~= "" then
        table.insert(args, opts.fargs[1])
      end
      local data = run_sync_checked(args)
      if data then
        notify(data[key] and (subcmd .. "d session " .. tostring(data[key])) or fallback_msg)
      end
    end
  end

  local session_opts = {
    nargs = "?",
    complete = function(arg_lead)
      return filter_prefix(read_session_prefixes(repo(), true), arg_lead)
    end,
  }

  local function target_sync_cmd(subcmd, allow_all, res_key, label, empty_fallback)
    return function(opts)
      local targets, err = resolve_targets(opts.fargs, allow_all)
      if not targets then
        notify(err, vim.log.levels.ERROR)
        return
      end
      local args = { subcmd, "--repo", repo() }
      vim.list_extend(args, targets)
      local data = run_sync_checked(args, true)
      if not data then
        return
      end
      local ids = vim.tbl_map(function(x) return "#" .. tostring(x.id) end, data[res_key] or {})
      notify(label .. (#ids > 0 and table.concat(ids, ", ") or (empty_fallback or "")))
    end
  end

  local function target_async_cmd(subcmd, verb_ing, on_table)
    return function(opts)
      local targets, err = resolve_targets(opts.fargs, true)
      if not targets then
        notify(err, vim.log.levels.ERROR)
        return
      end
      local args = { subcmd, "--repo", repo() }
      vim.list_extend(args, targets)
      notify(verb_ing .. "...")
      cli.run_async(args, function(ok, data)
        reload_buffers()
        if type(data) == "table" then
          on_table(data)
          for _, ab in ipairs(data.aborted or {}) do
            notify(string.format("aborted %s/%s (%s): %s", ab.agent, ab.convo_id, table.concat(ab.issue_ids or {}, ","), ab.error), vim.log.levels.ERROR)
          end
          for _, d in ipairs(data.dispatched or {}) do
            if not d.ok then
              notify(string.format("dispatch failed for %s/%s: %s", d.agent, d.convo_id, tostring(d.error)), vim.log.levels.ERROR)
            elseif d.mode == "queued" then
              notify(string.format("queued dispatch for %s/%s (will send when idle)", tostring(d.agent), tostring(d.convo_id):sub(1, 8)))
            end
          end
          if ok then return end
        end
        if not ok then
          notify(data, vim.log.levels.ERROR)
        end
      end)
    end
  end

  vim.api.nvim_create_user_command("MunchkinInit", function()
    cli._clear_root_cache()
    local r = repo()
    local ok, data = cli.run_sync({ "init", "--repo", r })
    if not ok then
      notify(data, vim.log.levels.ERROR)
      return
    end
    cli._clear_root_cache()
    notify("initialized in " .. data.munchkin_dir)
    require("munchkin").ensure_watcher(r)
  end, { nargs = 0 })

  vim.api.nvim_create_user_command("MunchkinRestart", function(opts)
    local r = repo()
    local args = { "restart", "--repo", r }
    if opts.bang then
      table.insert(args, "--hard")
    end
    local data = run_sync_checked(args)
    if not data then
      return
    end
    cli._stop_worker()
    require("munchkin").ensure_watcher(r)
    pcall(function() require("munchkin.board")._on_fs_change() end)
    local n = type(data.signaled_pids) == "table" and #data.signaled_pids or 0
    local u = type(data.untracked_pids) == "table" and #data.untracked_pids or 0
    local msg = string.format("restarted (%s, seq=%s, signaled=%d MCP %s)", tostring(data.mode or "reload"), tostring(data.reload_seq or 1), n, n == 1 and "process" or "processes")
    if opts.bang and n > 0 then
      msg = msg .. " — hard-stopped via SIGTERM; restart active agent session(s) to reconnect munchkin"
      notify(msg, vim.log.levels.WARN)
      return
    end
    if not opts.bang and u > 0 then
      msg = msg .. string.format("; found %d legacy untracked MCP %s — restart your agent session cleanly (do NOT run :MunchkinRestart! during a live session)", u, u == 1 and "process" or "processes")
      notify(msg, vim.log.levels.WARN)
      return
    end
    notify(msg)
  end, { nargs = 0, bang = true })

  vim.api.nvim_create_user_command("MunchkinPause", session_cmd("pause", "paused_session", "paused (hooks passing through)"), session_opts)
  vim.api.nvim_create_user_command("MunchkinResume", session_cmd("resume", "resumed_session", "resumed (hooks active)"), session_opts)

  vim.api.nvim_create_user_command("MunchkinClear", function(opts)
    if not opts.bang then
      if vim.fn.confirm("Destroy .munchkin/ and Munchkin plugin files in this repo?", "&Yes\n&No", 2) ~= 1 then
        return
      end
    end
    local ok, data = cli.run_sync({ "clear", "--repo", repo() })
    if not ok then
      notify(data, vim.log.levels.ERROR)
      return
    end
    require("munchkin").stop_watcher()
    cli._clear_root_cache()
    notify("cleared environment cleanly")
  end, { nargs = 0, bang = true })

  vim.api.nvim_create_user_command("MunchkinStage", target_async_cmd("stage", "staging", function(data)
    local staged_ids = vim.tbl_map(function(x) return "#" .. tostring(x.id) end, data.staged or {})
    if #staged_ids > 0 then
      notify("staged " .. table.concat(staged_ids, ", "))
    elseif data.message then
      notify(data.message)
    end
  end), { nargs = "*" })

  vim.api.nvim_create_user_command("MunchkinProcess", target_async_cmd("process", "processing", function(data)
    if data.flagged_fixed and #data.flagged_fixed > 0 then
      local ids = vim.tbl_map(function(i) return "#" .. tostring(i) end, data.flagged_fixed)
      notify("flagged fixed:true (use :MunchkinApprove instead): " .. table.concat(ids, ", "), vim.log.levels.WARN)
    end
    if data.processed and #data.processed > 0 then
      local ids = vim.tbl_map(function(i) return "#" .. tostring(i) end, data.processed)
      notify("processed " .. table.concat(ids, ", "))
    elseif data.message then
      notify(data.message)
    elseif data.skipped_unchanged and #data.skipped_unchanged > 0 then
      notify("skipped unchanged staged issue(s)")
    end
  end), { nargs = "*" })

  vim.api.nvim_create_user_command("MunchkinApprove", target_sync_cmd("approve", true, "approved", "approved -> fixed/: ", "none"), { nargs = "*" })
  vim.api.nvim_create_user_command("MunchkinReopen", target_sync_cmd("reopen", false, "reopened", "reopened -> staged/: "), { nargs = "*" })

  vim.api.nvim_create_user_command("MunchkinTransfer", function(opts)
    if #opts.fargs ~= 3 then
      notify("Usage: :MunchkinTransfer <id> <agent> <convo_id>", vim.log.levels.ERROR)
      return
    end
    local data = run_sync_checked({ "transfer", "--repo", repo(), opts.fargs[1], opts.fargs[2], opts.fargs[3] }, true)
    if data then
      local tr = data.transferred or {}
      notify(string.format("transferred #%s -> %s/%s", tostring(tr.id), tostring(tr.agent), tostring(tr.convo_id)))
    end
  end, {
    nargs = "*",
    complete = function(arg_lead, cmd_line, cursor_pos)
      local before = cmd_line:sub(1, cursor_pos)
      local tokens = vim.split(before, "%s+", { trimempty = true })
      local arg_idx = before:match("%s$") and #tokens or math.max(1, #tokens - 1)
      if arg_idx == 1 then
        return filter_prefix(read_issue_ids(repo()), arg_lead)
      elseif arg_idx == 2 then
        return filter_prefix({ "agy", "claude", "codex" }, arg_lead)
      elseif arg_idx == 3 then
        return filter_prefix(read_session_prefixes(repo(), false), arg_lead)
      end
      return {}
    end,
  })

  vim.api.nvim_create_user_command("MunchkinStatus", function()
    local ok, data = cli.run_sync({ "status", "--repo", repo() })
    if not ok then
      notify(data, vim.log.levels.ERROR)
      return
    end
    if not data.initialized then
      notify("not initialized in " .. repo())
      return
    end
    local c = data.counts or {}
    local ps = data.paused_sessions or {}
    local paused_info = #ps > 0 and string.format("%s (+%d session)", tostring(data.paused), #ps) or tostring(data.paused)
    local lines = {
      string.format("Munchkin [paused=%s, next_id=%s] | issues=%d staged=%d fixed=%d | sessions=%d", paused_info, tostring(data.next_issue_id), c.issues or 0, c.staged or 0, c.fixed or 0, #(data.sessions or {})),
    }
    for _, iss in ipairs(data.issues or {}) do
      table.insert(lines, string.format("  #%d [%s] (%s/%s) %s", iss.id, iss.bucket, iss.agent, iss.convo_id:sub(1, 8), iss.title))
    end
    vim.notify(table.concat(lines, "\n"), vim.log.levels.INFO)
  end, { nargs = 0 })

  vim.api.nvim_create_user_command("MunchkinIssues", function(opts)
    require("munchkin.board").open((opts.args ~= "" and opts.args) or nil)
  end, {
    nargs = "?",
    complete = function(arg_lead) return filter_prefix({ "pending", "staged", "fixed" }, arg_lead) end,
  })

  vim.api.nvim_create_user_command("MunchkinBoard", function()
    require("munchkin.board").open()
  end, { nargs = 0 })

  vim.api.nvim_create_user_command("MunchkinIssue", function()
    require("munchkin.issue").open()
  end, { nargs = 0 })

  vim.api.nvim_create_user_command("MunchkinInterrogate", function(opts)
    local raw = opts.fargs and opts.fargs[1] or nil
    if not raw or raw == "" then
      require("munchkin.interrogate").open(nil)
      return
    end
    if not tostring(raw):match("^%d+$") then
      notify("Invalid issue ID '" .. tostring(raw) .. "': expected integer.", vim.log.levels.ERROR)
      return
    end
    require("munchkin.interrogate").open(tonumber(raw))
  end, {
    nargs = "?",
    complete = function(arg_lead) return filter_prefix(read_issue_ids(repo()), arg_lead) end,
  })

  vim.api.nvim_create_user_command("MunchkinAssess", function(opts)
    local interactive = false
    local target = nil
    for _, tok in ipairs(opts.fargs or {}) do
      if tok == "-i" then
        interactive = true
      elseif not target then
        target = (tok == "%") and vim.api.nvim_buf_get_name(0) or tok
      else
        notify("Usage: :MunchkinAssess [-i] [path]", vim.log.levels.ERROR)
        return
      end
    end
    require("munchkin.assess").open(target, { interactive = true, run_now = not interactive })
  end, {
    nargs = "*",
    complete = function(arg_lead)
      local matches = { "-i" }
      for _, p in ipairs(vim.fn.getcompletion(arg_lead, "file")) do
        table.insert(matches, p)
      end
      return filter_prefix(matches, arg_lead)
    end,
  })

  vim.api.nvim_create_user_command("MunchkinDiff", function(opts)
    local id_str = (opts.fargs and opts.fargs[1]) or infer_buffer_issue_id()
    if not id_str or id_str == "" then
      notify("Specify an issue ID (or run inside an issue YAML buffer).", vim.log.levels.ERROR)
      return
    end
    if not tostring(id_str):match("^%d+$") then
      notify("Invalid issue ID '" .. tostring(id_str) .. "': expected integer.", vim.log.levels.ERROR)
      return
    end
    local r = repo()
    local ok, data = cli.run_sync({ "list", "--repo", r })
    if not ok then
      notify(data, vim.log.levels.ERROR)
      return
    end
    local target_iss = nil
    for _, iss in ipairs(data.issues or {}) do
      if tostring(iss.id) == tostring(id_str) then
        target_iss = iss
        break
      end
    end
    if not target_iss then
      notify("Issue #" .. tostring(id_str) .. " not found.", vim.log.levels.ERROR)
      return
    end
    local files = type(target_iss.files_touched) == "table" and target_iss.files_touched or {}
    if #files == 0 then
      notify(string.format("Issue #%d has no files_touched recorded yet.", target_iss.id))
      return
    end
    if vim.fn.executable("git") ~= 1 then
      notify("git executable not found in PATH.", vim.log.levels.ERROR)
      return
    end

    local function run_git(git_args)
      local full_cmd = { "git", "-C", r, "-c", "core.quotepath=false" }
      vim.list_extend(full_cmd, git_args)
      local ok_g, res = pcall(function()
        return vim.system(full_cmd, { text = true, timeout = 5000 }):wait()
      end)
      return ok_g and res or nil
    end

    local diff_lines = {}
    local head_cmd = { "diff", "HEAD", "--" }
    vim.list_extend(head_cmd, files)
    local d_res = run_git(head_cmd)
    if d_res and d_res.code == 0 then
      if d_res.stdout and vim.trim(d_res.stdout) ~= "" then
        diff_lines = vim.split(d_res.stdout, "\n", { plain = true })
      end
    else
      -- Unborn HEAD or git diff HEAD error: collect staged + unstaged separately
      local c_cmd = { "diff", "--cached", "--" }
      vim.list_extend(c_cmd, files)
      local c_res = run_git(c_cmd)
      if c_res and c_res.code == 0 and c_res.stdout and vim.trim(c_res.stdout) ~= "" then
        vim.list_extend(diff_lines, vim.split(c_res.stdout, "\n", { plain = true }))
      end
      local w_cmd = { "diff", "--" }
      vim.list_extend(w_cmd, files)
      local w_res = run_git(w_cmd)
      if w_res and w_res.code == 0 and w_res.stdout and vim.trim(w_res.stdout) ~= "" then
        vim.list_extend(diff_lines, vim.split(w_res.stdout, "\n", { plain = true }))
      end
    end

    local u_cmd = { "ls-files", "--others", "--exclude-standard", "--" }
    vim.list_extend(u_cmd, files)
    local u_res = run_git(u_cmd)
    if u_res and u_res.code == 0 and u_res.stdout and vim.trim(u_res.stdout) ~= "" then
      for _, rel in ipairs(vim.split(vim.trim(u_res.stdout), "\n", { trimempty = true })) do
        local full = r .. "/" .. rel
        local st = vim.uv.fs_stat(full)
        if st and st.type == "file" then
          local fd = vim.uv.fs_open(full, "r", 438)
          local raw = fd and vim.uv.fs_read(fd, math.min(st.size or 0, 524288), 0) or nil
          if fd then vim.uv.fs_close(fd) end
          if raw and raw:find("\0", 1, true) then
            table.insert(diff_lines, "Binary untracked file " .. rel .. " differs")
          elseif raw then
            local f_lines = vim.split(raw, "\n", { plain = true })
            if #f_lines > 0 and f_lines[#f_lines] == "" then
              table.remove(f_lines, #f_lines)
            end
            table.insert(diff_lines, "--- /dev/null")
            table.insert(diff_lines, "+++ b/" .. rel .. " (new untracked file)")
            table.insert(diff_lines, string.format("@@ -0,0 +1,%d @@", #f_lines))
            for _, fl in ipairs(f_lines) do
              table.insert(diff_lines, "+" .. fl)
            end
          else
            table.insert(diff_lines, "Unreadable untracked file " .. rel)
          end
        end
      end
    end

    if #diff_lines == 0 then
      notify(string.format("No working-tree diff for Issue #%d (%s).", target_iss.id, table.concat(files, ", ")))
      return
    end
    open_diff_scratch(r, target_iss, diff_lines)
  end, {
    nargs = "?",
    complete = function(arg_lead) return filter_prefix(read_issue_ids(repo()), arg_lead) end,
  })
end

return M
