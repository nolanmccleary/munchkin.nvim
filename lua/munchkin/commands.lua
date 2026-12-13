local cli = require("munchkin.cli")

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

  vim.api.nvim_create_user_command("MunchkinPause", function()
    local ok, data = cli.run_sync({ "pause", "--repo", repo() })
    if not ok then
      notify_err(format_err(data))
      return
    end
    notify_info("paused (hooks passing through)")
  end, { nargs = 0 })

  vim.api.nvim_create_user_command("MunchkinResume", function()
    local ok, data = cli.run_sync({ "resume", "--repo", repo() })
    if not ok then
      notify_err(format_err(data))
      return
    end
    notify_info("resumed (hooks active)")
  end, { nargs = 0 })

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
  end, { nargs = "*" })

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
    local lines = {
      string.format(
        "Munchkin [paused=%s, next_id=%s] | issues=%d staged=%d fixed=%d | sessions=%d",
        tostring(data.paused),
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
    local args = { "list", "--repo", repo() }
    if opts.args ~= "" then
      table.insert(args, "--bucket")
      table.insert(args, opts.args)
    end
    local ok, data = cli.run_sync(args)
    if not ok then
      notify_err(format_err(data))
      return
    end
    local qf = {}
    for _, iss in ipairs(data.issues or {}) do
      table.insert(qf, {
        filename = iss.path,
        lnum = 1,
        col = 1,
        text = string.format("#%d [%s] (%s/%s) %s", iss.id, iss.bucket, iss.agent, iss.convo_id:sub(1, 8), iss.title),
      })
    end
    vim.fn.setqflist({}, " ", { title = "Munchkin Issues", items = qf })
    if #qf == 0 then
      notify_info("no issues found")
    else
      vim.cmd("copen")
    end
  end, { nargs = "?" })
end

return M
