local cli = require("munchkin.cli")

local M = {}

local _board_state = {}

local function notify_info(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.INFO)
end

local function notify_err(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.ERROR)
end

local function find_board_buf()
  for _, buf in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(buf) and vim.api.nvim_buf_get_name(buf):match("munchkin://board$") then
      return buf
    end
  end
  return nil
end

local function set_board_keymaps(buf)
  local map_opts = { buffer = buf, silent = true, nowait = true }
  vim.keymap.set("n", "<CR>", function() M.open_issue_at_cursor(buf) end, map_opts)
  vim.keymap.set("n", "R", function() M.refresh(buf) end, map_opts)
  vim.keymap.set("n", "q", function()
    if #vim.api.nvim_list_wins() > 1 then
      pcall(vim.api.nvim_win_close, 0, true)
    else
      pcall(vim.api.nvim_buf_delete, buf, { force = true })
    end
  end, map_opts)
  vim.keymap.set("n", "s", function() M.action(buf, "stage") end, map_opts)
  vim.keymap.set("n", "p", function() M.action(buf, "process") end, map_opts)
  vim.keymap.set("n", "a", function() M.action(buf, "approve") end, map_opts)
  vim.keymap.set("n", "r", function() M.action(buf, "reopen") end, map_opts)
  vim.keymap.set("n", "d", function() M.action(buf, "diff") end, map_opts)
  vim.keymap.set("n", "P", function() M.action(buf, "pause_toggle") end, map_opts)
  vim.keymap.set("n", "t", function()
    local row = vim.api.nvim_win_get_cursor(0)[1]
    local st = _board_state[buf]
    local iss = st and st.line_map and st.line_map[row] or nil
    if not iss then
      notify_err("Move cursor to an issue line before transferring.")
      return
    end
    vim.ui.input({ prompt = string.format("Transfer #%d to (<agent> <convo_prefix>): ", iss.id) }, function(input)
      if not input or vim.trim(input) == "" then
        return
      end
      local parts = vim.split(vim.trim(input), "%s+", { trimempty = true })
      if #parts ~= 2 then
        notify_err("Expected: <agent> <convo_prefix>")
        return
      end
      vim.cmd(string.format("MunchkinTransfer %d %s %s", iss.id, parts[1], parts[2]))
      M.refresh(buf)
    end)
  end, map_opts)
end

local function render_board(buf, repo, data)
  local c = data.counts or {}
  local lines = {}
  local line_map = {}

  local function push(text, iss)
    table.insert(lines, text)
    if iss then
      line_map[#lines] = iss
    end
  end

  push(string.format(
    "Munchkin Board — %s [paused=%s | next_id=%s]",
    vim.fn.fnamemodify(repo, ":t"),
    tostring(data.paused),
    tostring(data.next_issue_id)
  ))
  push("Keys: <CR> open  s stage  p process  a approve  r reopen  d diff  t transfer  P pause  R refresh  q quit")
  push("")

  local by_bucket = { staged = {}, issues = {}, fixed = {} }
  for _, iss in ipairs(data.issues or {}) do
    local b = by_bucket[iss.bucket]
    if b then
      table.insert(b, iss)
    end
  end

  local pending = data.pending_updates or {}
  local order = {
    { key = "staged", label = string.format("STAGED (%d)", c.staged or #by_bucket.staged) },
    { key = "issues", label = string.format("ISSUES (%d)", c.issues or #by_bucket.issues) },
    { key = "fixed", label = string.format("FIXED (%d)", c.fixed or #by_bucket.fixed) },
  }

  for _, sec in ipairs(order) do
    push("== " .. sec.label .. " ==")
    local items = by_bucket[sec.key]
    if #items == 0 then
      push("  (empty)")
    else
      for _, iss in ipairs(items) do
        local flags = {}
        if pending[tostring(iss.id)] then
          table.insert(flags, "pending")
        end
        if iss.files_touched and #iss.files_touched > 0 then
          table.insert(flags, table.concat(iss.files_touched, ", "))
        end
        local suffix = #flags > 0 and (" [" .. table.concat(flags, " | ") .. "]") or ""
        push(
          string.format("  #%-3d (%s/%s) %s%s", iss.id, iss.agent, tostring(iss.convo_id):sub(1, 8), iss.title, suffix),
          iss
        )
      end
    end
    push("")
  end

  local paused_set = {}
  for _, sk in ipairs(data.paused_sessions or {}) do
    paused_set[sk] = true
  end

  local sessions = data.sessions or {}
  push(string.format("== SESSIONS (%d) ==", #sessions))
  if #sessions == 0 then
    push("  (none)")
  else
    for _, sess in ipairs(sessions) do
      local sk = tostring(sess.agent) .. ":" .. tostring(sess.convo_id)
      local pmark = paused_set[sk] and " [PAUSED]" or ""
      push(string.format(
        "  %s/%s  state=%s  term=%s%s",
        tostring(sess.agent),
        tostring(sess.convo_id):sub(1, 8),
        tostring(sess.run_state or "idle"),
        tostring(sess.terminal or "unknown"),
        pmark
      ))
    end
  end

  vim.bo[buf].modifiable = true
  vim.api.nvim_buf_set_lines(buf, 0, -1, false, lines)
  vim.bo[buf].modifiable = false

  _board_state[buf] = {
    repo = repo,
    paused = (data.paused == true),
    line_map = line_map,
  }
end

function M.refresh(buf)
  if not buf or not vim.api.nvim_buf_is_valid(buf) then
    return false
  end
  local existing = _board_state[buf]
  local repo = (existing and existing.repo) or cli.repo_root()
  local ok, data = cli.run_sync({ "status", "--repo", repo })
  if not ok or type(data) ~= "table" or not data.initialized then
    notify_err(type(data) == "table" and (data.error or "not initialized") or data)
    return false
  end

  local cur_win = vim.api.nvim_get_current_win()
  local cur_pos = (vim.api.nvim_win_get_buf(cur_win) == buf) and vim.api.nvim_win_get_cursor(cur_win) or nil
  render_board(buf, repo, data)
  if cur_pos then
    local line_count = vim.api.nvim_buf_line_count(buf)
    local new_row = math.max(1, math.min(cur_pos[1], line_count))
    pcall(vim.api.nvim_win_set_cursor, cur_win, { new_row, 0 })
  end
  return true
end

function M.open()
  local repo = cli.repo_root()
  local ok, data = cli.run_sync({ "status", "--repo", repo })
  if not ok then
    notify_err(type(data) == "table" and vim.inspect(data) or data)
    return nil
  end
  if not data.initialized then
    notify_info("not initialized in " .. repo)
    return nil
  end

  local buf = find_board_buf()
  if not buf then
    buf = vim.api.nvim_create_buf(false, true)
    vim.bo[buf].buftype = "nofile"
    vim.bo[buf].bufhidden = "wipe"
    vim.bo[buf].swapfile = false
    vim.bo[buf].filetype = "munchkin-board"
    pcall(vim.api.nvim_buf_set_name, buf, "munchkin://board")
    set_board_keymaps(buf)
  end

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
    vim.api.nvim_win_set_buf(0, buf)
  end

  render_board(buf, repo, data)
  return buf
end

function M.open_issue_at_cursor(buf)
  local target_buf = buf or vim.api.nvim_get_current_buf()
  local st = _board_state[target_buf]
  if not st or not st.line_map then
    return nil
  end
  local row = vim.api.nvim_win_get_cursor(0)[1]
  local iss = st.line_map[row]
  if not iss or not iss.path then
    return nil
  end

  local edit_win = nil
  for _, win in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
    if vim.api.nvim_win_get_buf(win) ~= target_buf then
      edit_win = win
      break
    end
  end
  if edit_win then
    vim.api.nvim_set_current_win(edit_win)
  else
    vim.cmd("vsplit")
  end

  vim.cmd("edit " .. vim.fn.fnameescape(iss.path))
  local opened = vim.api.nvim_get_current_buf()
  local field = (iss.bucket == "issues") and "^proposed_fix:" or "^staging_comments:"
  local lines = vim.api.nvim_buf_get_lines(opened, 0, -1, false)
  for idx, ln in ipairs(lines) do
    if ln:match(field) then
      local jump = math.min(#lines, idx + 1)
      pcall(vim.api.nvim_win_set_cursor, 0, { jump, 0 })
      break
    end
  end
  return iss.path
end

function M.action(buf, kind)
  local target_buf = buf or vim.api.nvim_get_current_buf()
  local st = _board_state[target_buf]
  if not st then
    return false
  end
  if kind == "pause_toggle" then
    vim.cmd(st.paused and "MunchkinResume" or "MunchkinPause")
    M.refresh(target_buf)
    return true
  end

  local row = vim.api.nvim_win_get_cursor(0)[1]
  local iss = st.line_map and st.line_map[row] or nil
  if not iss then
    notify_err("Move cursor to an issue line first.")
    return false
  end

  local cmd_map = {
    stage = "MunchkinStage",
    process = "MunchkinProcess",
    approve = "MunchkinApprove",
    reopen = "MunchkinReopen",
    diff = "MunchkinDiff",
  }
  local cmd = cmd_map[kind]
  if not cmd then
    return false
  end
  vim.cmd(cmd .. " " .. tostring(iss.id))
  if kind == "approve" or kind == "reopen" then
    M.refresh(target_buf)
  end
  return true
end

return M
