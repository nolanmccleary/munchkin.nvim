local cli = require("munchkin.cli")
local ui = require("munchkin.ui")

local M = {}

local NS = vim.api.nvim_create_namespace("MunchkinIssueCompose")
local WIN_CHROME = { wrap = true, linebreak = true, cursorline = true }

local S = {
  repo = nil,
  sessions = {},
  selected_idx = nil,
  message = "",
  submitting = false,
  buf = nil,
  win = nil,
  zones = nil,
  snapshot = nil,
  last_zone = 1,
  suppress_sync = false,
}

local function s_str(v)
  if type(v) == "string" then return v end
  if v == nil or v == vim.NIL then return "" end
  return tostring(v)
end

local function with_suppress_sync(fn)
  local prev = S.suppress_sync
  S.suppress_sync = true
  local ok, err = pcall(fn)
  S.suppress_sync = prev
  if not ok then
    ui.notify("munchkin issue error: " .. tostring(err), vim.log.levels.ERROR)
  end
  return ok
end

local function set_cursor_silent(win, row, col)
  if ui.buf_win_ok(win, S.buf) then
    with_suppress_sync(function()
      vim.api.nvim_win_set_cursor(win, { row, col or 0 })
    end)
  end
end

local function focus_zone(zone, row)
  S.last_zone = zone
  if ui.valid_buf(S.buf) then
    vim.bo[S.buf].modifiable = (zone == 2)
  end
  if row then
    set_cursor_silent(S.win, row, 0)
  end
end

local function agent_hl(agent, selected)
  local map = { agy = "MunchkinPending", claude = "MunchkinStaged", codex = "MunchkinFixed" }
  local base = map[tostring(agent or "")]
  if base then
    return selected and (base .. "Bold") or base
  end
  return selected and "MunchkinQueued" or "MunchkinMetaVal"
end

local function render()
  if not ui.valid_buf(S.buf) then
    return
  end
  ui.apply_highlights("issues")

  local bw = ui.valid_win(S.win) and math.max(50, vim.api.nvim_win_get_width(S.win) - 4) or 68
  local b = ui.new_builder()

  local tz = S.last_zone or 1
  local agent_start, msg_start = 4, 8
  with_suppress_sync(function()
    vim.bo[S.buf].modifiable = true

    b:blank()
    b:add({ { text = "  ┃ ", group = "MunchkinPending" }, { text = "Select Agent", group = "MunchkinSection" } })
    b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = "↑/↓ move · Space select · Tab message · <CR> send · q quit", group = "MunchkinMuted" } })

    agent_start = #b.lines + 1
    for idx, sess in ipairs(S.sessions) do
      local is_sel = (S.selected_idx == idx)
      local hl = agent_hl(sess.agent, is_sel)
      local segs = {
        { text = "  │ ", group = "MunchkinBorder" },
        { text = is_sel and "[x]" or "[ ]", group = is_sel and hl or "MunchkinBoxDim" },
        { text = string.format(" %s / %s", s_str(sess.agent), s_str(sess.convo_id):sub(1, 8)), group = is_sel and hl or "MunchkinBody" },
        { text = string.format("   (%s · %s)", s_str(sess.terminal ~= nil and sess.terminal ~= vim.NIL and sess.terminal or "unknown"), s_str(sess.run_state ~= nil and sess.run_state ~= vim.NIL and sess.run_state or "idle")), group = "MunchkinMuted" },
      }
      if is_sel then
        table.insert(segs, { text = "   ● selected", group = "MunchkinQueued" })
      end
      b:add(segs)
    end
    local agent_end = #b.lines

    b:blank()
    local hdr_mid = " (i edit · <CR> send · <C-j> newline) "
    local hdr_trail = string.rep("─", math.max(4, bw - vim.api.nvim_strwidth("┌─ Issue Description" .. hdr_mid)))
    local msg_hdr = b:add({
      { text = "  ┌─ ", group = "MunchkinBorder" },
      { text = "Issue Description", group = "MunchkinSection" },
      { text = hdr_mid, group = "MunchkinMuted" },
      { text = hdr_trail, group = "MunchkinBorder" },
    })

    local msg_lines = vim.split(s_str(S.message), "\n", { plain = true })
    if #msg_lines == 0 then msg_lines = { "" } end
    msg_start = #b.lines + 1
    for _, ml in ipairs(msg_lines) do
      table.insert(b.lines, ml)
    end
    local msg_end = #b.lines

    local msg_footer = b:add({ { text = "  └" .. string.rep("─", bw - 1), group = "MunchkinBorder" } })
    b:blank()

    vim.api.nvim_buf_set_lines(S.buf, 0, -1, false, b.lines)
    b:flush(S.buf, NS, { suffix_from_row = msg_footer - 1 })
    ui.apply_box_rails(S.buf, msg_start, msg_end)

    S.zones = {
      agent_start_line = agent_start,
      agent_end_line = agent_end,
      msg_header_line = msg_hdr,
      msg_start_line = msg_start,
      msg_end_line = msg_end,
      msg_footer_line = msg_footer,
    }
    S.snapshot = ui.capture_snapshot(b.lines, b.hls, msg_hdr, msg_footer)
  end)
  focus_zone(tz, (tz == 2) and msg_start or agent_start)
end

local function sync_message()
  if S.suppress_sync or not ui.valid_buf(S.buf) or not S.zones or not S.snapshot then
    return
  end
  with_suppress_sync(function()
    ui.sync_editable(S.buf, NS, S.snapshot, "┌─ Issue Description", S.message, function(new_text, p_len, msg_end, repaired)
      S.message = new_text
      S.zones.msg_header_line = p_len
      S.zones.msg_start_line = p_len + 1
      S.zones.msg_end_line = msg_end
      S.zones.msg_footer_line = msg_end + 1
      if repaired and ui.buf_win_ok(S.win, S.buf) then
        local cur = vim.api.nvim_win_get_cursor(S.win)
        local lo = (S.last_zone == 2) and S.zones.msg_start_line or S.zones.agent_start_line
        local hi = (S.last_zone == 2) and S.zones.msg_end_line or S.zones.agent_end_line
        pcall(vim.api.nvim_win_set_cursor, S.win, { math.max(lo, math.min(hi, cur[1])), cur[2] })
      end
    end)
  end)
end

local function on_cursor_moved()
  if S.suppress_sync or not ui.buf_win_ok(S.win, S.buf) or not S.zones then
    return
  end
  local z = S.zones
  if vim.api.nvim_get_mode().mode:sub(1, 1) == "i" then
    sync_message()
    local pos = vim.api.nvim_win_get_cursor(S.win)
    local clamped = math.max(z.msg_start_line, math.min(z.msg_end_line, pos[1]))
    focus_zone(2)
    if clamped ~= pos[1] then
      set_cursor_silent(S.win, clamped, pos[2])
    end
    return
  end

  local row = vim.api.nvim_win_get_cursor(S.win)[1]
  if row >= z.agent_start_line and row <= z.agent_end_line then
    focus_zone(1)
  elseif row >= z.msg_start_line and row <= z.msg_end_line then
    focus_zone(2)
  elseif row > z.agent_end_line and row < z.msg_start_line then
    if S.last_zone == 1 then
      focus_zone(2, z.msg_start_line)
    else
      focus_zone(1, z.agent_end_line)
    end
  elseif S.last_zone == 2 and row < z.msg_start_line then
    focus_zone(1, z.agent_end_line)
  elseif S.last_zone == 1 and row < z.agent_start_line then
    focus_zone(2, z.msg_end_line)
  elseif S.last_zone == 2 and row > z.msg_end_line then
    focus_zone(1, z.agent_start_line)
  else
    focus_zone(1, z.agent_start_line)
  end
end

local function setup_keymaps(buf)
  ui.setup_editable_keymaps(buf, {
    can_submit_insert = function() return true end,
    can_edit_direct = function() return S.last_zone == 2 end,
    jump_to_editable = function()
      if not ui.buf_win_ok(S.win, S.buf) or not S.zones then return false end
      focus_zone(2, S.zones.msg_start_line)
      return true
    end,
    on_submit = function() M.submit() end,
  })

  ui.map_buf(buf, {
    { "n", "<Space>", function()
      if S.last_zone ~= 1 or not ui.buf_win_ok(S.win, S.buf) or not S.zones then return end
      local idx = vim.api.nvim_win_get_cursor(S.win)[1] - S.zones.agent_start_line + 1
      if idx >= 1 and idx <= #S.sessions then M.toggle_agent(idx) end
    end },
    { "n", "<Tab>", function()
      if not ui.buf_win_ok(S.win, S.buf) or not S.zones then return end
      if S.last_zone == 1 then focus_zone(2, S.zones.msg_start_line) else focus_zone(1, S.zones.agent_start_line) end
    end },
    { "n", "<CR>", function() M.submit() end },
    { "n", "<kEnter>", function() M.submit() end },
    { "n", "q", function()
      if S.last_zone ~= 2 then M.close() end
    end },
    { "n", "<Esc>", function()
      if S.last_zone == 2 and ui.buf_win_ok(S.win, S.buf) and S.zones then
        focus_zone(1, S.zones.agent_start_line)
      else
        M.close()
      end
    end, { nowait = false } },
  }, { nowait = true })

  vim.api.nvim_create_autocmd({ "TextChanged", "TextChangedI", "InsertLeave" }, { buffer = buf, callback = sync_message })
  vim.api.nvim_create_autocmd({ "CursorMoved", "CursorMovedI" }, { buffer = buf, callback = on_cursor_moved })
  vim.api.nvim_create_autocmd("BufWipeout", {
    buffer = buf,
    callback = function()
      if S.buf == buf then
        S.win, S.buf, S.zones, S.snapshot = nil, nil, nil, nil
      end
    end,
  })
  ui.guard_win_chrome(buf, function() return S.win end, WIN_CHROME)
end

function M.close()
  if ui.buf_win_ok(S.win, S.buf) then pcall(vim.api.nvim_win_close, S.win, true) end
  if ui.valid_buf(S.buf) then pcall(vim.api.nvim_buf_delete, S.buf, { force = true }) end
  S.win, S.buf, S.zones, S.snapshot = nil, nil, nil, nil
end

function M.toggle_agent(idx)
  local n = tonumber(idx)
  if not n or n < 1 or n > #S.sessions then return false end
  S.selected_idx = (S.selected_idx == n) and nil or n
  S.last_zone = 1
  render()
  if S.zones then set_cursor_silent(S.win, S.zones.agent_start_line + n - 1, 0) end
  return true
end

function M.set_message(text)
  S.message = tostring(text or "")
  if ui.valid_buf(S.buf) then render() end
  return true
end

function M.submit()
  if S.submitting or not ui.valid_buf(S.buf) then return false end
  sync_message()
  if not S.repo or #S.sessions == 0 then return false end
  if not S.selected_idx or not S.sessions[S.selected_idx] then
    ui.notify("Select an agent with <Space> before sending.", vim.log.levels.ERROR)
    if S.zones then focus_zone(1, S.zones.agent_start_line) end
    return false
  end
  local clean_msg = vim.trim(s_str(S.message))
  if clean_msg == "" then
    ui.notify("Issue description must not be empty.", vim.log.levels.ERROR)
    if S.zones then focus_zone(2, S.zones.msg_start_line) end
    return false
  end

  S.submitting = true
  local repo, sess = S.repo, S.sessions[S.selected_idx]
  local short_id = s_str(sess.convo_id):sub(1, 8)
  M.close()

  ui.notify(string.format("sending issue to %s/%s...", s_str(sess.agent), short_id))
  cli.run_async({
    "kick", "--repo", repo, "--agent", s_str(sess.agent), "--convo", s_str(sess.convo_id), "--message=" .. clean_msg,
  }, function(ok, res)
    S.submitting = false
    if ok and type(res) == "table" and res.ok then
      if res.mode == "queued" then
        ui.notify(string.format("queued issue for %s/%s (will send when idle)", s_str(sess.agent), short_id))
      else
        ui.notify(string.format("sent issue to %s/%s (%s)", s_str(sess.agent), short_id, s_str(res.mode ~= nil and res.mode ~= vim.NIL and res.mode or "dispatched")))
      end
    else
      local err = (type(res) == "table" and res.error) or res or "kick failed"
      ui.notify(string.format("failed sending to %s/%s: %s", s_str(sess.agent), short_id, tostring(err)), vim.log.levels.ERROR)
    end
  end)
  return true
end

function M.open()
  local repo = cli.repo_root()
  local ok, data = cli.run_sync({ "status", "--repo", repo })
  if not ok then ui.notify(data, vim.log.levels.ERROR); return nil end
  if not data.initialized then ui.notify("Munchkin is not initialized in " .. repo, vim.log.levels.ERROR); return nil end
  local sessions = type(data.sessions) == "table" and data.sessions or {}
  if #sessions == 0 then ui.notify("No known agent sessions in .munchkin/.state.json yet.", vim.log.levels.ERROR); return nil end

  M.close()
  S.submitting = false
  S.repo, S.sessions, S.message, S.last_zone = repo, sessions, "", 1
  S.selected_idx = (#sessions == 1) and 1 or nil

  local buf = ui.create_scratch_buf("munchkin://new-issue", "munchkin-compose", setup_keymaps)
  vim.b[buf].munchkin_repo = repo
  local u = vim.api.nvim_list_uis()[1]
  local cols, rows = (u and u.width) or vim.o.columns, (u and u.height) or vim.o.lines
  local width = math.min(math.min(84, math.max(58, math.floor(cols * 0.7))), math.max(40, cols - 4))
  local height = math.min(math.max(12, 8 + #sessions + 4), math.max(10, rows - 4))
  local win = vim.api.nvim_open_win(buf, true, {
    relative = "editor",
    row = math.max(1, math.floor((rows - height) / 2) - 1),
    col = math.max(0, math.floor((cols - width) / 2)),
    width = width,
    height = height,
    style = "minimal",
    border = "rounded",
    title = " Munchkin · New Issue ",
    title_pos = "center",
  })

  S.buf, S.win = buf, win
  ui.configure_win(win, WIN_CHROME)
  render()
  return buf, win
end

return M
