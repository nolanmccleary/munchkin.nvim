local cli = require("munchkin.cli")
local windows = require("munchkin.windows")

local M = {}

local function notify_err(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.ERROR)
end

local function notify_info(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.INFO)
end

local function notify_warn(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.WARN)
end

local function infer_buffer_issue_id()
  local name = vim.api.nvim_buf_get_name(0)
  if name == "" then
    return nil
  end
  local id = name:match("[/\\]%.munchkin[/\\][^/\\]+[/\\][^/\\]+[/\\][a-z]+[/\\](%d+)%-[^/\\]+%.yaml$")
  return id
end

local function resolve_targets(fargs, allow_all)
  if #fargs > 0 then
    return fargs
  end
  local inferred = infer_buffer_issue_id()
  if inferred then
    return { inferred }
  end
  if allow_all then
    return nil, "Specify -all or one or more issue IDs (or run inside an issue YAML buffer)."
  end
  return nil, "Specify one or more issue IDs (or run inside an issue YAML buffer)."
end

local function reload_open_munchkin_buffers()
  if vim.fn.getcmdwintype() == "" then
    pcall(vim.cmd, "checktime")
  end
end

local function format_err(err)
  if type(err) == "table" then
    return vim.inspect(err)
  end
  return tostring(err)
end

local function read_state_tbl(repo_path)
  local state_file = repo_path .. "/.munchkin/.state.json"
  local fd = vim.uv.fs_open(state_file, "r", 438)
  if not fd then
    return nil
  end
  local st_stat = vim.uv.fs_fstat(fd)
  local raw = st_stat and vim.uv.fs_read(fd, st_stat.size, 0) or nil
  vim.uv.fs_close(fd)
  if not raw then
    return nil
  end
  local ok, dec = pcall(vim.json.decode, raw)
  if ok and type(dec) == "table" then
    return dec
  end
  return nil
end

local function read_session_prefixes(repo_path, include_qualified)
  local st = read_state_tbl(repo_path)
  if not st then
    return {}
  end
  local seen = {}
  local out = {}
  for _, sess in pairs(st.sessions or {}) do
    if type(sess) == "table" and sess.convo_id then
      local pfx = tostring(sess.convo_id):sub(1, 8)
      if pfx ~= "" and not seen[pfx] then
        seen[pfx] = true
        table.insert(out, pfx)
      end
      if include_qualified and sess.agent and pfx ~= "" then
        local q = tostring(sess.agent) .. "/" .. pfx
        if not seen[q] then
          seen[q] = true
          table.insert(out, q)
        end
      end
    end
  end
  table.sort(out)
  return out
end

local function read_issue_ids(repo_path)
  local m_dir = repo_path .. "/.munchkin"
  local ids = {}
  local seen = {}
  local ad = vim.uv.fs_scandir(m_dir)
  if not ad then
    return ids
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
            for _, bucket in ipairs({ "issues", "staged", "fixed" }) do
              local bd = vim.uv.fs_scandir(m_dir .. "/" .. agent_name .. "/" .. convo_name .. "/" .. bucket)
              if bd then
                while true do
                  local fname, ftype = vim.uv.fs_scandir_next(bd)
                  if not fname then
                    break
                  end
                  local id = ftype == "file" and fname:match("^(%d+)%-.*%.yaml$") or nil
                  if id and not seen[id] then
                    seen[id] = true
                    table.insert(ids, id)
                  end
                end
              end
            end
          end
        end
      end
    end
  end
  table.sort(ids, function(a, b) return tonumber(a) < tonumber(b) end)
  return ids
end

local function filter_prefix(candidates, lead)
  if not lead or lead == "" then
    return candidates
  end
  local out = {}
  for _, c in ipairs(candidates) do
    if c:sub(1, #lead) == lead then
      table.insert(out, c)
    end
  end
  return out
end

local function open_diff_scratch(repo_path, iss, diff_lines)
  local title = string.format("munchkin://diff/%d", iss.id)
  local buf = nil
  for _, b in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(b) and vim.api.nvim_buf_get_name(b):match("munchkin://diff/" .. tostring(iss.id) .. "$") then
      buf = b
      break
    end
  end
  if not buf then
    buf = vim.api.nvim_create_buf(false, true)
    vim.bo[buf].buftype = "nofile"
    vim.bo[buf].bufhidden = "wipe"
    vim.bo[buf].swapfile = false
    vim.bo[buf].filetype = "diff"
    pcall(vim.api.nvim_buf_set_name, buf, title)
    vim.keymap.set("n", "q", function()
      if #vim.api.nvim_list_wins() > 1 then
        pcall(vim.api.nvim_win_close, 0, true)
      else
        pcall(vim.api.nvim_buf_delete, buf, { force = true })
      end
    end, { buffer = buf, silent = true, nowait = true })
  end

  vim.bo[buf].modifiable = true
  vim.api.nvim_buf_set_lines(buf, 0, -1, false, diff_lines)
  vim.bo[buf].modifiable = false

  local target_win = nil
  for _, win in ipairs(vim.api.nvim_list_wins()) do
    if vim.api.nvim_win_get_buf(win) == buf then
      target_win = win
      break
    end
  end
  if target_win then
    vim.api.nvim_set_current_win(target_win)
  else
    windows.open_rhs_vsplit(buf)
  end
  vim.b[buf].munchkin_diff_repo = repo_path
  return buf
end

function M.register()
  local repo = function() return cli.repo_root() end

  vim.api.nvim_create_user_command("MunchkinInit", function()
    local ok, data = cli.run_sync({ "init", "--repo", repo() })
    if not ok then
      notify_err(format_err(data))
      return
    end
    notify_info("initialized in " .. data.munchkin_dir)
    require("munchkin").ensure_watcher(repo())
  end, { nargs = 0 })

  vim.api.nvim_create_user_command("MunchkinRestart", function(opts)
    local r = repo()
    local args = { "restart", "--repo", r }
    if opts.bang then
      table.insert(args, "--hard")
    end
    local ok, data = cli.run_sync(args)
    if not ok then
      notify_err(format_err(data))
      return
    end
    require("munchkin").ensure_watcher(r)
    pcall(function()
      require("munchkin.board")._on_fs_change()
    end)
    local n = #(data.signaled_pids or {})
    local msg = string.format(
      "restarted (%s, seq=%s, signaled=%d MCP %s)",
      tostring(data.mode or "reload"),
      tostring(data.reload_seq or 1),
      n,
      n == 1 and "process" or "processes"
    )
    local u = #(data.untracked_pids or {})
    if not opts.bang and u > 0 then
      msg = msg .. string.format("; found %d untracked MCP %s — run :MunchkinRestart! to hard-stop", u, u == 1 and "process" or "processes")
    end
    notify_info(msg)
  end, { nargs = 0, bang = true })

  vim.api.nvim_create_user_command("MunchkinPause", function(opts)
    local args = { "pause", "--repo", repo() }
    if opts.fargs[1] and opts.fargs[1] ~= "" then
      table.insert(args, opts.fargs[1])
    end
    local ok, data = cli.run_sync(args)
    if not ok then
      notify_err(format_err(data))
      return
    end
    if data.paused_session then
      notify_info("paused session " .. tostring(data.paused_session))
    else
      notify_info("paused (hooks passing through)")
    end
  end, {
    nargs = "?",
    complete = function(arg_lead)
      return filter_prefix(read_session_prefixes(repo(), true), arg_lead)
    end,
  })

  vim.api.nvim_create_user_command("MunchkinResume", function(opts)
    local args = { "resume", "--repo", repo() }
    if opts.fargs[1] and opts.fargs[1] ~= "" then
      table.insert(args, opts.fargs[1])
    end
    local ok, data = cli.run_sync(args)
    if not ok then
      notify_err(format_err(data))
      return
    end
    if data.resumed_session then
      notify_info("resumed session " .. tostring(data.resumed_session))
    else
      notify_info("resumed (hooks active)")
    end
  end, {
    nargs = "?",
    complete = function(arg_lead)
      return filter_prefix(read_session_prefixes(repo(), true), arg_lead)
    end,
  })

  vim.api.nvim_create_user_command("MunchkinClear", function(opts)
    if not opts.bang then
      local choice = vim.fn.confirm(
        "Destroy .munchkin/ and Munchkin plugin files in this repo?",
        "&Yes\n&No",
        2
      )
      if choice ~= 1 then
        return
      end
    end
    local r = repo()
    local ok, data = cli.run_sync({ "clear", "--repo", r })
    if not ok then
      notify_err(format_err(data))
      return
    end
    require("munchkin").stop_watcher()
    notify_info("cleared environment cleanly")
  end, { nargs = 0, bang = true })

  vim.api.nvim_create_user_command("MunchkinStage", function(opts)
    local targets, err = resolve_targets(opts.fargs, true)
    if not targets then
      notify_err(err)
      return
    end
    local args = { "stage", "--repo", repo() }
    vim.list_extend(args, targets)
    notify_info("staging...")
    cli.run_async(args, function(ok, data)
      reload_open_munchkin_buffers()
      if type(data) == "table" then
        local staged_ids = vim.tbl_map(function(x) return "#" .. tostring(x.id) end, data.staged or {})
        if #staged_ids > 0 then
          notify_info("staged " .. table.concat(staged_ids, ", "))
        elseif data.message then
          notify_info(data.message)
        end
        for _, ab in ipairs(data.aborted or {}) do
          notify_err(string.format("aborted %s/%s (%s): %s", ab.agent, ab.convo_id, table.concat(ab.issue_ids or {}, ","), ab.error))
        end
        for _, d in ipairs(data.dispatched or {}) do
          if not d.ok then
            notify_err(string.format("dispatch failed for %s/%s: %s", d.agent, d.convo_id, tostring(d.error)))
          end
        end
        if ok then return end
      end
      if not ok then
        notify_err(format_err(data))
      end
    end)
  end, { nargs = "*" })

  vim.api.nvim_create_user_command("MunchkinProcess", function(opts)
    local targets, err = resolve_targets(opts.fargs, true)
    if not targets then
      notify_err(err)
      return
    end
    local args = { "process", "--repo", repo() }
    vim.list_extend(args, targets)
    notify_info("processing...")
    cli.run_async(args, function(ok, data)
      reload_open_munchkin_buffers()
      if type(data) == "table" then
        if data.flagged_fixed and #data.flagged_fixed > 0 then
          local ids = vim.tbl_map(function(i) return "#" .. tostring(i) end, data.flagged_fixed)
          notify_warn("flagged fixed:true (use :MunchkinApprove instead): " .. table.concat(ids, ", "))
        end
        if data.processed and #data.processed > 0 then
          local ids = vim.tbl_map(function(i) return "#" .. tostring(i) end, data.processed)
          notify_info("processed " .. table.concat(ids, ", "))
        elseif data.message then
          notify_info(data.message)
        elseif data.skipped_unchanged and #data.skipped_unchanged > 0 then
          notify_info("skipped unchanged staged issue(s)")
        end
        for _, ab in ipairs(data.aborted or {}) do
          notify_err(string.format("aborted %s/%s: %s", ab.agent, ab.convo_id, ab.error))
        end
        if ok then return end
      end
      if not ok then
        notify_err(format_err(data))
      end
    end)
  end, { nargs = "*" })

  vim.api.nvim_create_user_command("MunchkinApprove", function(opts)
    local targets, err = resolve_targets(opts.fargs, true)
    if not targets then
      notify_err(err)
      return
    end
    local args = { "approve", "--repo", repo() }
    vim.list_extend(args, targets)
    local ok, data = cli.run_sync(args)
    reload_open_munchkin_buffers()
    if not ok then
      notify_err(format_err(data))
      return
    end
    local ids = vim.tbl_map(function(x) return "#" .. tostring(x.id) end, data.approved or {})
    notify_info("approved -> fixed/: " .. (#ids > 0 and table.concat(ids, ", ") or "none"))
  end, { nargs = "*" })

  vim.api.nvim_create_user_command("MunchkinReopen", function(opts)
    local targets, err = resolve_targets(opts.fargs, false)
    if not targets then
      notify_err(err)
      return
    end
    local args = { "reopen", "--repo", repo() }
    vim.list_extend(args, targets)
    local ok, data = cli.run_sync(args)
    reload_open_munchkin_buffers()
    if not ok then
      notify_err(format_err(data))
      return
    end
    local ids = vim.tbl_map(function(x) return "#" .. tostring(x.id) end, data.reopened or {})
    notify_info("reopened -> staged/: " .. table.concat(ids, ", "))
  end, { nargs = "*" })

  vim.api.nvim_create_user_command("MunchkinTransfer", function(opts)
    if #opts.fargs ~= 3 then
      notify_err("Usage: :MunchkinTransfer <id> <agent> <convo_id>")
      return
    end
    local ok, data = cli.run_sync({
      "transfer", "--repo", repo(), opts.fargs[1], opts.fargs[2], opts.fargs[3],
    })
    reload_open_munchkin_buffers()
    if not ok then
      notify_err(format_err(data))
      return
    end
    local tr = data.transferred or {}
    notify_info(string.format("transferred #%s -> %s/%s", tostring(tr.id), tostring(tr.agent), tostring(tr.convo_id)))
  end, {
    nargs = "*",
    complete = function(arg_lead, cmd_line, cursor_pos)
      local before = cmd_line:sub(1, cursor_pos)
      local tokens = vim.split(before, "%s+", { trimempty = true })
      local trailing_ws = before:match("%s$") ~= nil
      local arg_idx = trailing_ws and #tokens or math.max(1, #tokens - 1)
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
      notify_err(format_err(data))
      return
    end
    if not data.initialized then
      notify_info("not initialized in " .. repo())
      return
    end
    local c = data.counts or {}
    local ps = data.paused_sessions or {}
    local paused_info = #ps > 0 and string.format("%s (+%d session)", tostring(data.paused), #ps) or tostring(data.paused)
    local lines = {
      string.format(
        "Munchkin [paused=%s, next_id=%s] | issues=%d staged=%d fixed=%d | sessions=%d",
        paused_info,
        tostring(data.next_issue_id),
        c.issues or 0,
        c.staged or 0,
        c.fixed or 0,
        #(data.sessions or {})
      ),
    }
    for _, iss in ipairs(data.issues or {}) do
      table.insert(lines, string.format("  #%d [%s] (%s/%s) %s", iss.id, iss.bucket, iss.agent, iss.convo_id:sub(1, 8), iss.title))
    end
    vim.notify(table.concat(lines, "\n"), vim.log.levels.INFO)
  end, { nargs = 0 })

  vim.api.nvim_create_user_command("MunchkinIssues", function(opts)
    local tab = (opts.args ~= "" and opts.args) or nil
    require("munchkin.board").open(tab)
  end, {
    nargs = "?",
    complete = function(arg_lead)
      return filter_prefix({ "pending", "staged", "fixed" }, arg_lead)
    end,
  })

  vim.api.nvim_create_user_command("MunchkinBoard", function()
    require("munchkin.board").open()
  end, { nargs = 0 })

  vim.api.nvim_create_user_command("MunchkinIssue", function()
    require("munchkin.issue").open()
  end, { nargs = 0 })

  vim.api.nvim_create_user_command("MunchkinDiff", function(opts)
    local id_str = (opts.fargs and opts.fargs[1]) or infer_buffer_issue_id()
    if not id_str or id_str == "" then
      notify_err("Specify an issue ID (or run inside an issue YAML buffer).")
      return
    end
    if not tostring(id_str):match("^%d+$") then
      notify_err("Invalid issue ID '" .. tostring(id_str) .. "': expected integer.")
      return
    end
    local r = repo()
    local ok, data = cli.run_sync({ "list", "--repo", r })
    if not ok then
      notify_err(format_err(data))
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
      notify_err("Issue #" .. tostring(id_str) .. " not found.")
      return
    end
    local files = target_iss.files_touched or {}
    if #files == 0 then
      notify_info(string.format("Issue #%d has no files_touched recorded yet.", target_iss.id))
      return
    end

    local diff_cmd = { "git", "-C", r, "diff", "--" }
    vim.list_extend(diff_cmd, files)
    local d_res = vim.system(diff_cmd, { text = true }):wait()
    local diff_lines = {}
    if d_res.stdout and vim.trim(d_res.stdout) ~= "" then
      vim.list_extend(diff_lines, vim.split(d_res.stdout, "\n", { plain = true }))
    end

    local untracked_cmd = { "git", "-C", r, "ls-files", "--others", "--exclude-standard", "--" }
    vim.list_extend(untracked_cmd, files)
    local u_res = vim.system(untracked_cmd, { text = true }):wait()
    if u_res.code == 0 and u_res.stdout and vim.trim(u_res.stdout) ~= "" then
      for _, rel in ipairs(vim.split(vim.trim(u_res.stdout), "\n", { trimempty = true })) do
        local full = r .. "/" .. rel
        if vim.uv.fs_stat(full) then
          local f_lines = vim.fn.readfile(full)
          table.insert(diff_lines, "--- /dev/null")
          table.insert(diff_lines, "+++ b/" .. rel .. " (new untracked file)")
          table.insert(diff_lines, string.format("@@ -0,0 +1,%d @@", #f_lines))
          for _, fl in ipairs(f_lines) do
            table.insert(diff_lines, "+" .. fl)
          end
        end
      end
    end

    if #diff_lines == 0 then
      notify_info(string.format("No working-tree diff for Issue #%d (%s).", target_iss.id, table.concat(files, ", ")))
      return
    end
    open_diff_scratch(r, target_iss, diff_lines)
  end, {
    nargs = "?",
    complete = function(arg_lead)
      return filter_prefix(read_issue_ids(repo()), arg_lead)
    end,
  })
end

return M
