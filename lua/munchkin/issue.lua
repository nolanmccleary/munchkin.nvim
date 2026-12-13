local cli = require("munchkin.cli")
local config = require("munchkin.config")

local M = {}

local NS = vim.api.nvim_create_namespace("MunchkinIssueCompose")

local S = {
  repo = nil,
  sessions = {},
  selected_idx = nil,
  message = "",
  buf = nil,
  win = nil,
  zones = nil,
  snapshot = nil,
  last_zone = 1,
  suppress_sync = false,
}

local function notify_info(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.INFO)
end

local function notify_err(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.ERROR)
end

local function trim(s)
  return (tostring(s or ""):gsub("^%s+", ""):gsub("%s+$", ""))
end

local function is_valid_buf(b)
  return b ~= nil and vim.api.nvim_buf_is_valid(b)
end

local function is_valid_win(w)
  return w ~= nil and vim.api.nvim_win_is_valid(w)
end

local function apply_highlights()
  local opts = config.options
  local pending_fg = opts.color_pending or "#6366f1"
  local staged_fg  = opts.color_staged  or "#14b8a6"
  local fixed_fg   = opts.color_fixed   or "#22c55e"
  local cursor_fg  = opts.color_cursor  or "#eab308"

  vim.api.nvim_set_hl(0, "MunchkinPending",     { fg = pending_fg })
  vim.api.nvim_set_hl(0, "MunchkinPendingBold", { fg = pending_fg, bold = true })
  vim.api.nvim_set_hl(0, "MunchkinStaged",      { fg = staged_fg })
  vim.api.nvim_set_hl(0, "MunchkinStagedBold",  { fg = staged_fg, bold = true })
  vim.api.nvim_set_hl(0, "MunchkinFixed",       { fg = fixed_fg })
  vim.api.nvim_set_hl(0, "MunchkinFixedBold",   { fg = fixed_fg, bold = true })
  vim.api.nvim_set_hl(0, "MunchkinCursor",      { fg = cursor_fg, bold = true })
  vim.api.nvim_set_hl(0, "MunchkinSection",     { fg = pending_fg, bold = true })
  vim.api.nvim_set_hl(0, "MunchkinQueued",      { fg = cursor_fg, bold = true })
  vim.api.nvim_set_hl(0, "MunchkinMuted",       { link = "Comment" })
  vim.api.nvim_set_hl(0, "MunchkinBorder",      { link = "FloatBorder" })
  vim.api.nvim_set_hl(0, "MunchkinMetaVal",     { link = "Identifier" })
  vim.api.nvim_set_hl(0, "MunchkinBody",        { link = "Normal" })
  vim.api.nvim_set_hl(0, "MunchkinBoxDim",      { link = "Comment" })
end

local function agent_hl(agent, selected)
  local a = tostring(agent or "")
  if a == "agy" then
    return selected and "MunchkinPendingBold" or "MunchkinPending"
  elseif a == "claude" then
    return selected and "MunchkinStagedBold" or "MunchkinStaged"
  elseif a == "codex" then
    return selected and "MunchkinFixedBold" or "MunchkinFixed"
  end
  return selected and "MunchkinQueued" or "MunchkinMetaVal"
end

local function configure_win(win)
  if not is_valid_win(win) then
    return
  end
  local wo = vim.wo[win]
  pcall(function()
    wo.number = false
    wo.relativenumber = false
    wo.signcolumn = "no"
    wo.foldcolumn = "0"
    wo.colorcolumn = ""
    wo.spell = false
    wo.list = false
    wo.wrap = true
    wo.linebreak = true
    wo.cursorline = true
    wo.fillchars = "eob: "
  end)
end

local function push_segments(lines, hl_list, segments)
  local buf_parts = {}
  local col = 0
  local row = #lines
  for _, seg in ipairs(segments) do
    local t = tostring(seg.text or "")
    if #t > 0 then
      table.insert(buf_parts, t)
      if seg.group then
        table.insert(hl_list, {
          row = row,
          col_start = col,
          col_end = col + #t,
          group = seg.group,
        })
      end
      col = col + #t
    end
  end
  table.insert(lines, table.concat(buf_parts))
  return #lines
end

local function box_width()
  if is_valid_win(S.win) then
    return math.max(50, vim.api.nvim_win_get_width(S.win) - 4)
  end
  return 68
end

local function reapply_highlights()
  if not is_valid_buf(S.buf) or not S.snapshot then
    return
  end
  vim.api.nvim_buf_clear_namespace(S.buf, NS, 0, -1)
  for _, item in ipairs(S.snapshot.hl_prefix or {}) do
    pcall(
      vim.api.nvim_buf_add_highlight,
      S.buf,
      NS,
      item.group,
      item.row,
      item.col_start or 0,
      item.col_end or -1
    )
  end
  if S.zones then
    pcall(vim.api.nvim_buf_add_highlight, S.buf, NS, "MunchkinBorder", S.zones.msg_footer_line - 1, 0, -1)
  end
end

local function render()
  if not is_valid_buf(S.buf) then
    return
  end
  apply_highlights()

  local bw = box_width()
  local lines = {}
  local hl_prefix = {}

  S.suppress_sync = true
  vim.bo[S.buf].modifiable = true

  table.insert(lines, "")
  push_segments(lines, hl_prefix, {
    { text = "  ┃ ", group = "MunchkinPending" },
    { text = "Select Agent", group = "MunchkinSection" },
  })
  push_segments(lines, hl_prefix, {
    { text = "  │ ", group = "MunchkinBorder" },
    { text = "↑/↓ move · Space select · Tab message · <CR> send · q quit", group = "MunchkinMuted" },
  })

  local agent_start_line = #lines + 1
  for idx, sess in ipairs(S.sessions) do
    local is_sel = (S.selected_idx == idx)
    local short_id = tostring(sess.convo_id or ""):sub(1, 8)
    local meta = string.format("(%s · %s)", tostring(sess.terminal or "unknown"), tostring(sess.run_state or "idle"))
    local box = is_sel and "[x]" or "[ ]"
    local hl_name = agent_hl(sess.agent, is_sel)
    local segs = {
      { text = "  │ ", group = "MunchkinBorder" },
      { text = box, group = is_sel and hl_name or "MunchkinBoxDim" },
      { text = string.format(" %s / %s", tostring(sess.agent), short_id), group = is_sel and hl_name or "MunchkinBody" },
      { text = "   " .. meta, group = "MunchkinMuted" },
    }
    if is_sel then
      table.insert(segs, { text = "   ● selected", group = "MunchkinQueued" })
    end
    push_segments(lines, hl_prefix, segs)
  end
  local agent_end_line = #lines

  table.insert(lines, "")
  local hdr_mid = " (i edit · <CR> send · <C-j> newline) "
  local hdr_trail = string.rep("─", math.max(4, bw - vim.fn.strdisplaywidth("┌─ Issue Description" .. hdr_mid)))
  local msg_header_line = push_segments(lines, hl_prefix, {
    { text = "  ┌─ ", group = "MunchkinBorder" },
    { text = "Issue Description", group = "MunchkinSection" },
    { text = hdr_mid, group = "MunchkinMuted" },
    { text = hdr_trail, group = "MunchkinBorder" },
  })

  local prefix = {}
  for i = 1, msg_header_line do
    prefix[i] = lines[i]
  end

  local msg_lines = vim.split(tostring(S.message or ""), "\n", { plain = true })
  if #msg_lines == 0 then
    msg_lines = { "" }
  end
  local msg_start_line = #lines + 1
  for _, ml in ipairs(msg_lines) do
    table.insert(lines, ml)
  end
  local msg_end_line = #lines

  table.insert(lines, "  └" .. string.rep("─", bw - 1))
  local msg_footer_line = #lines
  table.insert(lines, "")

  local suffix = {}
  for i = msg_footer_line, #lines do
    table.insert(suffix, lines[i])
  end

  vim.api.nvim_buf_set_lines(S.buf, 0, -1, false, lines)

  S.zones = {
    agent_start_line = agent_start_line,
    agent_end_line = agent_end_line,
    msg_header_line = msg_header_line,
    msg_start_line = msg_start_line,
    msg_end_line = msg_end_line,
    msg_footer_line = msg_footer_line,
  }
  S.snapshot = {
    prefix = prefix,
    suffix = suffix,
    hl_prefix = hl_prefix,
  }
  reapply_highlights()

  local target_zone = S.last_zone or 1
  local target_row = agent_start_line
  if target_zone == 2 then
    target_row = msg_start_line
  end
  S.last_zone = target_zone
  vim.bo[S.buf].modifiable = (target_zone == 2)

  if is_valid_win(S.win) and vim.api.nvim_win_get_buf(S.win) == S.buf then
    pcall(vim.api.nvim_win_set_cursor, S.win, { target_row, 0 })
  end
  S.suppress_sync = false
end

local function sync_message_from_buf()
  if S.suppress_sync or not is_valid_buf(S.buf) or not S.zones or not S.snapshot then
    return
  end
  local lines = vim.api.nvim_buf_get_lines(S.buf, 0, -1, false)
  local snap = S.snapshot
  local p_len = #snap.prefix
  local s_len = #snap.suffix

  local prefix_ok = (#lines >= p_len + s_len + 1)
  if prefix_ok then
    for i = 1, p_len do
      if lines[i] ~= snap.prefix[i] then
        prefix_ok = false
        break
      end
    end
  end

  local suffix_ok = prefix_ok
  if suffix_ok then
    local offset = #lines - s_len
    for i = 1, s_len do
      if lines[offset + i] ~= snap.suffix[i] then
        suffix_ok = false
        break
      end
    end
  end

  local msg_lines = {}
  if prefix_ok and suffix_ok then
    for i = p_len + 1, #lines - s_len do
      table.insert(msg_lines, lines[i])
    end
    S.message = table.concat(msg_lines, "\n")
    S.zones.msg_header_line = p_len
    S.zones.msg_start_line = p_len + 1
    S.zones.msg_end_line = #lines - s_len
    S.zones.msg_footer_line = #lines - s_len + 1
    reapply_highlights()
  else
    -- Immutable agent rows or box rails tampered with: recover message and restore buffer.
    local h_idx, f_idx = nil, nil
    for i, ln in ipairs(lines) do
      if not h_idx and ln:find("┌─ Issue Description", 1, true) then
        h_idx = i
      elseif h_idx and ln:find("└─", 1, true) then
        f_idx = i
        break
      end
    end
    if h_idx and f_idx then
      if f_idx > h_idx + 1 then
        for i = h_idx + 1, f_idx - 1 do
          table.insert(msg_lines, lines[i])
        end
      else
        msg_lines = { "" }
      end
      S.message = table.concat(msg_lines, "\n")
    else
      msg_lines = vim.split(tostring(S.message or ""), "\n", { plain = true })
      if #msg_lines == 0 then
        msg_lines = { "" }
      end
    end

    local rebuilt = {}
    for _, ln in ipairs(snap.prefix) do
      table.insert(rebuilt, ln)
    end
    for _, ln in ipairs(msg_lines) do
      table.insert(rebuilt, ln)
    end
    for _, ln in ipairs(snap.suffix) do
      table.insert(rebuilt, ln)
    end

    S.suppress_sync = true
    local was_mod = vim.bo[S.buf].modifiable
    vim.bo[S.buf].modifiable = true
    vim.api.nvim_buf_set_lines(S.buf, 0, -1, false, rebuilt)
    vim.bo[S.buf].modifiable = was_mod

    S.zones.msg_header_line = p_len
    S.zones.msg_start_line = p_len + 1
    S.zones.msg_end_line = p_len + #msg_lines
    S.zones.msg_footer_line = p_len + #msg_lines + 1
    reapply_highlights()

    if is_valid_win(S.win) and vim.api.nvim_win_get_buf(S.win) == S.buf then
      local cur = vim.api.nvim_win_get_cursor(S.win)
      local lo = (S.last_zone == 2) and S.zones.msg_start_line or S.zones.agent_start_line
      local hi = (S.last_zone == 2) and S.zones.msg_end_line or S.zones.agent_end_line
      local clamped = math.max(lo, math.min(hi, cur[1]))
      pcall(vim.api.nvim_win_set_cursor, S.win, { clamped, cur[2] })
    end
    S.suppress_sync = false
  end
end

local function on_cursor_moved()
  if S.suppress_sync or not is_valid_win(S.win) or not is_valid_buf(S.buf) or not S.zones then
    return
  end
  if vim.api.nvim_win_get_buf(S.win) ~= S.buf then
    return
  end
  local z = S.zones
  local mode = vim.api.nvim_get_mode().mode
  if mode:sub(1, 1) == "i" then
    sync_message_from_buf()
    z = S.zones
    if not z then
      return
    end
    local pos = vim.api.nvim_win_get_cursor(S.win)
    local clamped = math.max(z.msg_start_line, math.min(z.msg_end_line, pos[1]))
    S.last_zone = 2
    vim.bo[S.buf].modifiable = true
    if clamped ~= pos[1] then
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.win, { clamped, pos[2] })
      S.suppress_sync = false
    end
    return
  end

  local row = vim.api.nvim_win_get_cursor(S.win)[1]
  local prev = S.last_zone or 1
  local target_zone, target_row

  if row >= z.agent_start_line and row <= z.agent_end_line then
    target_zone, target_row = 1, row
  elseif row >= z.msg_start_line and row <= z.msg_end_line then
    target_zone, target_row = 2, row
  else
    if prev == 1 then
      if row < z.agent_start_line then
        target_zone, target_row = 2, z.msg_end_line
      else
        target_zone, target_row = 2, z.msg_start_line
      end
    else
      if row < z.msg_start_line then
        target_zone, target_row = 1, z.agent_end_line
      else
        target_zone, target_row = 1, z.agent_start_line
      end
    end
  end

  S.last_zone = target_zone
  vim.bo[S.buf].modifiable = (target_zone == 2)
  if target_row ~= row then
    S.suppress_sync = true
    pcall(vim.api.nvim_win_set_cursor, S.win, { target_row, 0 })
    S.suppress_sync = false
  end
end

local function jump_zone()
  if not is_valid_win(S.win) or not S.zones then
    return
  end
  local z = S.zones
  if S.last_zone == 2 then
    S.last_zone = 1
    vim.bo[S.buf].modifiable = false
    local row = S.selected_idx and (z.agent_start_line + S.selected_idx - 1) or z.agent_start_line
    S.suppress_sync = true
    pcall(vim.api.nvim_win_set_cursor, S.win, { row, 0 })
    S.suppress_sync = false
  else
    S.last_zone = 2
    vim.bo[S.buf].modifiable = true
    S.suppress_sync = true
    pcall(vim.api.nvim_win_set_cursor, S.win, { z.msg_start_line, 0 })
    S.suppress_sync = false
  end
end

local function disable_insert_plugins(buf)
  if not is_valid_buf(buf) then
    return
  end
  vim.b[buf].autopairs_enabled = false
  vim.b[buf].minipairs_disable = true
  vim.b[buf].completion = false
  local ok_cmp, cmp = pcall(require, "cmp")
  if ok_cmp and type(cmp) == "table" and type(cmp.setup) == "table" then
    if type(cmp.setup.filetype) == "function" then
      pcall(cmp.setup.filetype, { "munchkin-detail", "munchkin-compose", "munchkin-issues" }, { enabled = false })
    end
    if type(cmp.setup.buffer) == "function" then
      pcall(vim.api.nvim_buf_call, buf, function()
        pcall(cmp.setup.buffer, { enabled = false })
      end)
    end
    if type(cmp.abort) == "function" then
      pcall(cmp.abort)
    end
  end
end

local function install_insert_maps(buf)
  if not is_valid_buf(buf) then
    return
  end
  local function on_insert_cr()
    vim.schedule(function()
      M.submit()
    end)
    return vim.api.nvim_replace_termcodes("<Esc>", true, false, true)
  end
  vim.keymap.set("i", "<CR>", on_insert_cr, { buffer = buf, silent = true, expr = true })
  vim.keymap.set("i", "<kEnter>", on_insert_cr, { buffer = buf, silent = true, expr = true })
  vim.keymap.set("i", "<S-CR>", "<CR>", { buffer = buf, silent = true })
  vim.keymap.set("i", "<C-j>", "<CR>", { buffer = buf, silent = true })
end

local function setup_keymaps(buf)
  local opts = { buffer = buf, silent = true, nowait = true }
  disable_insert_plugins(buf)
  vim.keymap.set("n", "<Space>", function()
    if not is_valid_win(S.win) or not S.zones then
      return
    end
    local row = vim.api.nvim_win_get_cursor(S.win)[1]
    if row >= S.zones.agent_start_line and row <= S.zones.agent_end_line then
      M.toggle_agent(row - S.zones.agent_start_line + 1)
    end
  end, opts)
  vim.keymap.set("n", "<Tab>", jump_zone, opts)
  vim.keymap.set("n", "<CR>", function() M.submit() end, opts)
  vim.keymap.set("n", "<kEnter>", function() M.submit() end, opts)
  install_insert_maps(buf)
  for _, key in ipairs({ "i", "a", "A", "I", "o", "O" }) do
    vim.keymap.set("n", key, function()
      if vim.bo[S.buf].modifiable then
        vim.api.nvim_feedkeys(key, "ni", false)
        return
      end
      if S.zones and is_valid_win(S.win) then
        S.last_zone = 2
        vim.bo[S.buf].modifiable = true
        S.suppress_sync = true
        pcall(vim.api.nvim_win_set_cursor, S.win, { S.zones.msg_start_line, 0 })
        S.suppress_sync = false
        vim.api.nvim_feedkeys((key == "a" or key == "A") and "A" or "i", "ni", false)
      end
    end, opts)
  end
  vim.keymap.set("n", "q", function() M.close() end, opts)
  vim.keymap.set("n", "<Esc>", function()
    if S.last_zone == 2 and S.zones and is_valid_win(S.win) then
      S.last_zone = 1
      vim.bo[S.buf].modifiable = false
      local row = S.selected_idx and (S.zones.agent_start_line + S.selected_idx - 1) or S.zones.agent_start_line
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.win, { row, 0 })
      S.suppress_sync = false
      return
    end
    M.close()
  end, { buffer = buf, silent = true })

  vim.api.nvim_create_autocmd("InsertEnter", {
    buffer = buf,
    callback = function()
      disable_insert_plugins(buf)
      install_insert_maps(buf)
      vim.schedule(function()
        if is_valid_buf(buf) then
          disable_insert_plugins(buf)
          install_insert_maps(buf)
        end
      end)
    end,
  })
  vim.api.nvim_create_autocmd({ "TextChanged", "TextChangedI", "InsertLeave" }, {
    buffer = buf,
    callback = sync_message_from_buf,
  })
  vim.api.nvim_create_autocmd({ "CursorMoved", "CursorMovedI" }, {
    buffer = buf,
    callback = on_cursor_moved,
  })
  vim.api.nvim_create_autocmd("WinEnter", {
    buffer = buf,
    callback = function()
      local function enforce()
        if is_valid_win(S.win) and is_valid_buf(S.buf) and vim.api.nvim_win_get_buf(S.win) == S.buf then
          configure_win(S.win)
        end
      end
      enforce()
      vim.schedule(enforce)
    end,
  })
end

function M.close()
  if is_valid_win(S.win) then
    pcall(vim.api.nvim_win_close, S.win, true)
  end
  if is_valid_buf(S.buf) then
    pcall(vim.api.nvim_buf_delete, S.buf, { force = true })
  end
  S.win = nil
  S.buf = nil
  S.zones = nil
  S.snapshot = nil
end

function M.toggle_agent(idx)
  local n = tonumber(idx)
  if not n or n < 1 or n > #S.sessions then
    return false
  end
  if S.selected_idx == n then
    S.selected_idx = nil
  else
    S.selected_idx = n
  end
  S.last_zone = 1
  render()
  if is_valid_win(S.win) and S.zones then
    S.suppress_sync = true
    pcall(vim.api.nvim_win_set_cursor, S.win, { S.zones.agent_start_line + n - 1, 0 })
    S.suppress_sync = false
  end
  return true
end

function M.set_message(text)
  S.message = tostring(text or "")
  if is_valid_buf(S.buf) then
    render()
  end
  return true
end

function M.submit()
  sync_message_from_buf()
  if not S.repo or #S.sessions == 0 then
    return false
  end
  if not S.selected_idx or not S.sessions[S.selected_idx] then
    notify_err("Select an agent with <Space> before sending.")
    if is_valid_win(S.win) and S.zones then
      S.last_zone = 1
      vim.bo[S.buf].modifiable = false
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.win, { S.zones.agent_start_line, 0 })
      S.suppress_sync = false
    end
    return false
  end

  local clean_msg = trim(S.message)
  if clean_msg == "" then
    notify_err("Issue description must not be empty.")
    if is_valid_win(S.win) and S.zones then
      S.last_zone = 2
      vim.bo[S.buf].modifiable = true
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.win, { S.zones.msg_start_line, 0 })
      S.suppress_sync = false
    end
    return false
  end

  local repo = S.repo
  local sess = S.sessions[S.selected_idx]
  local short_id = tostring(sess.convo_id or ""):sub(1, 8)
  M.close()

  notify_info(string.format("sending issue to %s/%s...", tostring(sess.agent), short_id))
  cli.run_async({
    "kick",
    "--repo", repo,
    "--agent", tostring(sess.agent),
    "--convo", tostring(sess.convo_id),
    "--message=" .. clean_msg,
  }, function(ok, res)
    if ok and type(res) == "table" and res.ok then
      notify_info(string.format("sent issue to %s/%s (%s)", tostring(sess.agent), short_id, tostring(res.mode or "dispatched")))
    else
      local err = (type(res) == "table" and res.error) or res or "kick failed"
      notify_err(string.format("failed sending to %s/%s: %s", tostring(sess.agent), short_id, tostring(err)))
    end
  end)
  return true
end

function M.open()
  local repo = cli.repo_root()
  local ok, data = cli.run_sync({ "status", "--repo", repo })
  if not ok then
    notify_err(type(data) == "table" and vim.inspect(data) or tostring(data))
    return nil
  end
  if not data.initialized then
    notify_err("Munchkin is not initialized in " .. repo)
    return nil
  end
  local sessions = data.sessions or {}
  if #sessions == 0 then
    notify_err("No known agent sessions in .munchkin/.state.json yet.")
    return nil
  end

  M.close()
  S.repo = repo
  S.sessions = sessions
  S.selected_idx = (#sessions == 1) and 1 or nil
  S.message = ""
  S.last_zone = 1

  local buf = vim.api.nvim_create_buf(false, true)
  vim.bo[buf].buftype = "nofile"
  vim.bo[buf].bufhidden = "wipe"
  vim.bo[buf].swapfile = false
  vim.bo[buf].filetype = "munchkin-compose"
  pcall(vim.api.nvim_buf_set_name, buf, "munchkin://new-issue")
  setup_keymaps(buf)

  local ui = vim.api.nvim_list_uis()[1]
  local cols = (ui and ui.width) or vim.o.columns
  local rows = (ui and ui.height) or vim.o.lines
  local width = math.min(84, math.max(58, math.floor(cols * 0.7)))
  width = math.min(width, math.max(40, cols - 4))
  local height = math.min(math.max(12, 8 + #sessions + 4), math.max(10, rows - 4))
  local row_top = math.max(1, math.floor((rows - height) / 2) - 1)
  local col_left = math.max(0, math.floor((cols - width) / 2))

  local win = vim.api.nvim_open_win(buf, true, {
    relative = "editor",
    row = row_top,
    col = col_left,
    width = width,
    height = height,
    style = "minimal",
    border = "rounded",
    title = " Munchkin · New Issue ",
    title_pos = "center",
  })

  S.buf = buf
  S.win = win
  configure_win(win)
  render()
  return buf, win
end

return M
