local cli = require("munchkin.cli")
local ui = require("munchkin.ui")
local windows = require("munchkin.windows")

local M = {}

local TABS = {
  { key = "issues", label = "Pending", badge = "STAGE",   action = "Stage",    batch_key = "stage",   hl = "MunchkinPending" },
  { key = "staged", label = "Staged",  badge = "APPROVE", action = "Approve",  batch_key = "approve", hl = "MunchkinStaged" },
  { key = "fixed",  label = "Fixed",   badge = "RESTAGE", action = "Re-stage", batch_key = "restage", hl = "MunchkinFixed" },
}
local TAB_BY_KEY = { issues = TABS[1], staged = TABS[2], fixed = TABS[3] }

local LHS_CHROME = { wrap = false, cursorline = false, scrolloff = 2 }
local RHS_CHROME = { wrap = true, linebreak = true, breakindent = true, cursorline = true, scrolloff = 3 }

local NS_LHS = vim.api.nvim_create_namespace("MunchkinIssuesLHS")
local NS_RHS = vim.api.nvim_create_namespace("MunchkinIssuesRHS")

local S = {
  repo = nil,
  data = nil,
  by_id = {},
  by_tab = { {}, {}, {} },
  tab_idx = 1,
  selected_id = nil,
  convo_expanded = false,
  rhs_in_history_scroll = false,
  lhs_buf = nil,
  rhs_buf = nil,
  lhs_win = nil,
  rhs_win = nil,
  rhs_owned = false,
  line_map = {},
  first_row = nil,
  last_row = nil,
  rhs_zones = nil,
  rhs_snapshot = nil,
  rhs_last_zone = 1,
  drafts = {},
  chat_drafts = {},
  chat_in_flight = false,
  submit_in_flight = false,
  req_gen = 0,
  suppress_sync = false,
  augroup = nil,
  fs_timer = nil,
}

local function s_str(v)
  if type(v) == "string" then return v end
  if v == nil or v == vim.NIL then return "" end
  return tostring(v)
end

local function s_tbl(v)
  return type(v) == "table" and v or {}
end

local function with_suppress_sync(fn)
  local prev = S.suppress_sync
  S.suppress_sync = true
  local ok, err = pcall(fn)
  S.suppress_sync = prev
  if not ok then
    ui.notify("munchkin board error: " .. tostring(err), vim.log.levels.ERROR)
  end
  return ok
end

local function set_data(data)
  S.data = data
  S.by_id = {}
  S.by_tab = { {}, {}, {} }
  for _, iss in ipairs(s_tbl(data and data.issues)) do
    if type(iss) == "table" and iss.id ~= nil then
      S.by_id[iss.id] = iss
      local t_idx = (iss.bucket == "staged" and 2) or (iss.bucket == "fixed" and 3) or 1
      table.insert(S.by_tab[t_idx], iss)
    end
  end
end

local function normalize_tab(tab_or_delta)
  if type(tab_or_delta) == "number" then
    return ((S.tab_idx - 1 + tab_or_delta) % #TABS) + 1
  end
  local s = tostring(tab_or_delta or ""):lower()
  return (s == "staged" and 2) or (s == "fixed" and 3) or 1
end

local function set_cursor_silent(win, buf, row, col)
  if ui.buf_win_ok(win, buf) then
    with_suppress_sync(function()
      vim.api.nvim_win_set_cursor(win, { row, col or 0 })
    end)
  end
end

local function set_rhs_focus(zone, row, in_scroll)
  S.rhs_last_zone = zone
  S.rhs_in_history_scroll = (in_scroll == true)
  if ui.valid_buf(S.rhs_buf) then
    vim.bo[S.rhs_buf].modifiable = (zone == 2 and not S.rhs_in_history_scroll)
  end
  if row then
    set_cursor_silent(S.rhs_win, S.rhs_buf, row, 0)
  end
end

local function stop_fs_timer()
  if S.fs_timer then
    pcall(function() S.fs_timer:stop() end)
    pcall(function() S.fs_timer:close() end)
    S.fs_timer = nil
  end
end

local function ensure_draft(iss)
  local d = S.drafts[iss.id]
  if not d then
    d = { primary = false, drop = false, bucket = iss.bucket }
    S.drafts[iss.id] = d
  elseif d.bucket ~= iss.bucket then
    d.primary = false
    d.bucket = iss.bucket
  end
  return d
end

local function prune_drafts()
  for iid, d in pairs(S.drafts) do
    local iss = S.by_id[iid]
    if not iss then
      S.drafts[iid] = nil
    elseif d.bucket ~= iss.bucket then
      d.primary = false
      d.bucket = iss.bucket
    end
  end
  for iid, _ in pairs(S.chat_drafts) do
    if not S.by_id[iid] then
      S.chat_drafts[iid] = nil
    end
  end
end

local function ensure_selected_in_tab()
  local list = S.by_tab[S.tab_idx] or {}
  if #list == 0 then
    S.selected_id = nil
    return nil
  end
  for _, iss in ipairs(list) do
    if iss.id == S.selected_id then
      return iss
    end
  end
  S.selected_id = list[1].id
  return list[1]
end

local function queued_count()
  local count = 0
  for iid, d in pairs(S.drafts) do
    local iss = S.by_id[iid]
    if iss and (d.drop or (d.primary and (not d.bucket or d.bucket == iss.bucket))) then
      count = count + 1
    end
  end
  return count
end

local function render_rhs(opts)
  if not ui.valid_buf(S.rhs_buf) then
    return
  end
  local active_tab = TABS[S.tab_idx] or TABS[1]
  ui.apply_highlights(active_tab.key)

  local prev_pos = (opts and opts.keep_cursor and ui.buf_win_ok(S.rhs_win, S.rhs_buf))
    and vim.api.nvim_win_get_cursor(S.rhs_win)
    or nil
  local prev_row = prev_pos and prev_pos[1] or nil

  local win_w = ui.valid_win(S.rhs_win) and vim.api.nvim_win_get_width(S.rhs_win) or 74
  local card_w = math.max(24, math.min(84, win_w - 4))
  local inner_w = math.max(18, card_w - 4)
  local border_h = string.rep("─", math.max(2, card_w - 2))
  local iss = S.selected_id and S.by_id[S.selected_id] or nil
  local b = ui.new_builder()

  with_suppress_sync(function()
    vim.bo[S.rhs_buf].modifiable = true

    if not iss then
      b:blank()
      b:add({ { text = "  ╭" .. border_h .. "╮", group = "MunchkinBorder" } })
      b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = ui.pad_display("○ No issues in " .. active_tab.label .. " column", inner_w), group = "MunchkinMuted" }, { text = " │", group = "MunchkinBorder" } })
      b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = ui.pad_display("Use ← / → in the left pane to switch columns.", inner_w), group = "MunchkinMuted" }, { text = " │", group = "MunchkinBorder" } })
      b:add({ { text = "  ╰" .. border_h .. "╯", group = "MunchkinBorder" } })

      vim.api.nvim_buf_set_lines(S.rhs_buf, 0, -1, false, b.lines)
      b:flush(S.rhs_buf, NS_RHS)
      ui.apply_box_rails(S.rhs_buf, nil, nil)
      vim.bo[S.rhs_buf].modifiable = false
      S.rhs_zones, S.rhs_snapshot = nil, nil
      return
    end

    local d = ensure_draft(iss)
    local tab = TAB_BY_KEY[iss.bucket] or TABS[1]
    local tab_hl_bold = tab.hl .. "Bold"
    local pill = "● " .. tab.label:upper()
    local id_str = string.format("#%d  ", iss.id)
    local prefix_w = vim.api.nvim_strwidth(pill) + 2 + #id_str
    local title_w = math.max(8, inner_w - prefix_w)
    local title_raw = vim.trim(s_str(iss.title))
    local title_lines = ui.wrap_text(title_raw ~= "" and title_raw or "(untitled)", title_w)
    if #title_lines == 0 then title_lines = { "(untitled)" } end

    b:blank()
    b:add({ { text = "  ╭" .. border_h .. "╮", group = "MunchkinBorder" } })
    for idx, tline in ipairs(title_lines) do
      local body_part = ui.pad_display(tline, title_w)
      local extra = string.rep(" ", math.max(0, inner_w - prefix_w - vim.api.nvim_strwidth(body_part)))
      if idx == 1 then
        b:add({
          { text = "  │ ", group = "MunchkinBorder" },
          { text = ui.clip_display(pill, inner_w), group = tab_hl_bold },
          { text = "  ", group = nil },
          { text = id_str, group = "MunchkinMuted" },
          { text = body_part .. extra, group = "MunchkinTitle" },
          { text = " │", group = "MunchkinBorder" },
        })
      else
        b:add({
          { text = "  │ ", group = "MunchkinBorder" },
          { text = string.rep(" ", math.max(0, inner_w - vim.api.nvim_strwidth(body_part))) .. body_part, group = "MunchkinTitle" },
          { text = " │", group = "MunchkinBorder" },
        })
      end
    end

    local function add_meta_row(lbl, val)
      local clipped = ui.clip_display(s_str(val), math.max(8, inner_w - #lbl))
      local pad = string.rep(" ", math.max(0, inner_w - #lbl - vim.api.nvim_strwidth(clipped)))
      b:add({
        { text = "  │ ", group = "MunchkinBorder" },
        { text = lbl, group = "MunchkinMuted" },
        { text = clipped .. pad, group = "MunchkinMetaVal" },
        { text = " │", group = "MunchkinBorder" },
      })
    end

    add_meta_row("Owner: ", s_str(iss.agent) .. "/" .. s_str(iss.convo_id))
    local ow_hist = s_tbl(iss.ownership_history)
    if #ow_hist > 0 then
      local hist = vim.tbl_map(function(h)
        return s_str(type(h) == "table" and h.agent) .. "/" .. s_str(type(h) == "table" and h.convo_id):sub(1, 8)
      end, ow_hist)
      add_meta_row("History: ", table.concat(hist, " → "))
    end
    b:add({ { text = "  ╰" .. border_h .. "╯", group = "MunchkinBorder" } })

    local body_w = math.max(50, card_w - 4)
    b:section(tab.hl, "Issue Summary", s_str(iss.issue_summary), body_w)
    b:section(tab.hl, "Proposed Fix", s_str(iss.proposed_fix), body_w)
    if vim.trim(s_str(iss.staging)) ~= "" then
      b:section(tab.hl, "Staging Summary", s_str(iss.staging), body_w)
    end

    local ftouched = s_tbl(iss.files_touched)
    if #ftouched > 0 then
      b:blank()
      b:add({ { text = "  ┃ ", group = tab.hl }, { text = "Files Touched", group = "MunchkinSection" } })
      for _, fp in ipairs(ftouched) do
        b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = "• ", group = tab.hl }, { text = s_str(fp), group = "MunchkinFile" } })
      end
    end

    b:blank()
    local act_trail = string.rep("─", math.max(2, card_w - vim.api.nvim_strwidth("── Actions ")))
    b:add({ { text = "  ── ", group = "MunchkinBorder" }, { text = "Actions", group = "MunchkinSection" }, { text = " " .. act_trail, group = "MunchkinBorder" } })
    b:add({ { text = "  ↑/↓ cycle · Space toggle · i message · c submit · Tab LHS", group = "MunchkinMuted" } })
    b:blank()

    local primary_line = b:checkbox(d.primary, tab.action, nil, tab_hl_bold)
    b:blank()

    local history = s_tbl(iss.history)
    local h_count = #history
    if not S.convo_expanded then
      local convo_line = b:add({
        { text = "  ▸ ", group = tab.hl },
        { text = string.format("Conversation (%d)", h_count), group = "MunchkinSection" },
        { text = "   (↓ to expand & message)", group = "MunchkinMuted" },
      })
      b:blank()
      local drop_line = b:checkbox(d.drop, "Drop issue", "(deletes file)", "MunchkinDrop")
      b:blank()

      vim.api.nvim_buf_set_lines(S.rhs_buf, 0, -1, false, b.lines)
      b:flush(S.rhs_buf, NS_RHS)
      ui.apply_box_rails(S.rhs_buf, nil, nil)

      S.rhs_zones = { issue_id = iss.id, expanded = false, primary_line = primary_line, convo_line = convo_line, drop_line = drop_line }
      S.rhs_snapshot = nil
      local tz = (S.rhs_last_zone == 3) and 3 or 1
      local target_row = (opts and opts.keep_above_row) or ((tz == 3) and drop_line or primary_line)
      set_rhs_focus(tz, math.max(1, math.min(#b.lines, target_row)), false)
      return
    end

    local convo_hdr = b:add({
      { text = "  ▾ ", group = tab.hl },
      { text = string.format("Conversation (%d)", h_count), group = "MunchkinSection" },
      { text = "   (↑/↓ scroll · ← collapse · i type · <CR> send · <C-j> newline)", group = "MunchkinMuted" },
    })
    local history_start = #b.lines + 1
    if h_count == 0 then
      b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = string.format("No messages for Issue #%d yet. Type below to start a thread.", iss.id), group = "MunchkinMuted" } })
    else
      for _, msg in ipairs(history) do
        if type(msg) == "table" then
          b:blank()
          local is_user = (msg.role == "user") or (s_str(msg.speaker) == "user")
          local ts = vim.trim(s_str(msg.timestamp))
          local spk = s_str(msg.speaker)
          local segs = {
            { text = "  ┃ ", group = is_user and "MunchkinCursor" or tab.hl },
            { text = is_user and "You" or (spk ~= "" and spk or s_str(iss.agent)), group = is_user and "MunchkinCursor" or tab_hl_bold },
          }
          if ts ~= "" then table.insert(segs, { text = "  " .. ts, group = "MunchkinMuted" }) end
          b:add(segs)
          for _, wline in ipairs(ui.wrap_text(s_str(msg.body), body_w)) do
            b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = wline, group = "MunchkinBody" } })
          end
        end
      end
    end
    local history_end = #b.lines

    b:blank()
    local ihdr_mid = " (i edit · <CR> send · <C-j> newline) "
    local ihdr_trail = string.rep("─", math.max(2, card_w - vim.api.nvim_strwidth(string.format("┌─ Message #%d", iss.id) .. ihdr_mid)))
    local input_hdr = b:add({
      { text = "  ┌─ ", group = "MunchkinBorder" },
      { text = string.format("Message #%d", iss.id), group = "MunchkinSection" },
      { text = ihdr_mid, group = "MunchkinMuted" },
      { text = ihdr_trail, group = "MunchkinBorder" },
    })

    local input_lines = vim.split(s_str(S.chat_drafts[iss.id]), "\n", { plain = true })
    if #input_lines == 0 then input_lines = { "" } end
    local input_start = #b.lines + 1
    for _, il in ipairs(input_lines) do
      table.insert(b.lines, il)
    end
    local input_end = #b.lines

    local input_footer = b:add({ { text = "  └" .. string.rep("─", math.max(2, card_w - 1)), group = "MunchkinBorder" } })
    b:blank()
    local drop_line = b:checkbox(d.drop, "Drop issue", "(deletes file)", "MunchkinDrop")
    b:blank()

    vim.api.nvim_buf_set_lines(S.rhs_buf, 0, -1, false, b.lines)
    b:flush(S.rhs_buf, NS_RHS, { suffix_from_row = input_footer - 1 })
    ui.apply_box_rails(S.rhs_buf, input_start, input_end)

    S.rhs_zones = {
      issue_id = iss.id,
      expanded = true,
      primary_line = primary_line,
      convo_header_line = convo_hdr,
      history_start_line = history_start,
      history_end_line = history_end,
      input_header_line = input_hdr,
      input_start_line = input_start,
      input_end_line = input_end,
      input_footer_line = input_footer,
      drop_line = drop_line,
    }
    S.rhs_snapshot = ui.capture_snapshot(b.lines, b.hls, input_hdr, input_footer)
    S.rhs_snapshot.drop_offset = drop_line - input_footer

    if opts and opts.keep_cursor and S.rhs_in_history_scroll and prev_row then
      set_rhs_focus(2, math.max(convo_hdr, math.min(history_end, prev_row)), true)
    elseif opts and opts.keep_cursor and prev_pos then
      set_rhs_focus(2, math.max(input_start, math.min(input_end, prev_pos[1])), false)
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { math.max(input_start, math.min(input_end, prev_pos[1])), prev_pos[2] })
    else
      local target_row = (opts and opts.cursor_at == "input_end") and input_end or input_start
      set_rhs_focus(2, target_row, false)
    end
  end)
end

local function render_lhs()
  if not ui.valid_buf(S.lhs_buf) or not S.data then
    return
  end
  local active_tab = TABS[S.tab_idx] or TABS[1]
  ui.apply_highlights(active_tab.key)
  ensure_selected_in_tab()

  local lhs_w = ui.valid_win(S.lhs_win) and math.max(36, vim.api.nvim_win_get_width(S.lhs_win) - 2) or 48
  local b = ui.new_builder()

  local tab_segs = { { text = " ", group = nil } }
  for idx, t in ipairs(TABS) do
    local txt = string.format("%s (%d)", t.label, #(S.by_tab[idx] or {}))
    table.insert(tab_segs, {
      text = (idx == S.tab_idx) and ("[" .. txt .. "]") or txt,
      group = (idx == S.tab_idx) and "MunchkinTabActive" or "MunchkinTabInactive",
    })
    if idx < #TABS then table.insert(tab_segs, { text = "   ", group = nil }) end
  end
  local qcount = queued_count()
  if qcount > 0 then
    table.insert(tab_segs, { text = "   ● " .. tostring(qcount) .. " queued", group = "MunchkinQueued" })
  end
  b:add(tab_segs)
  b:add({ { text = " ←/→ col · Space queue · <CR> open · c submit · d diff · i interrogate · R refresh · q quit", group = "MunchkinMuted" } })
  b:add({ { text = " " .. string.rep("─", lhs_w), group = "MunchkinBorder" } })

  local items = S.by_tab[S.tab_idx] or {}
  S.line_map, S.first_row, S.last_row = {}, nil, nil
  local sel_row = nil

  if #items == 0 then
    b:add({ { text = string.format("  ○ No %s issues", active_tab.label:lower()), group = "MunchkinMuted" } })
  else
    for _, iss in ipairs(items) do
      local is_sel = (iss.id == S.selected_id)
      local d = S.drafts[iss.id]
      local badge = d and (d.drop and "DROP" or (d.primary and (not d.bucket or d.bucket == iss.bucket) and (TAB_BY_KEY[iss.bucket] or TABS[1]).badge)) or nil
      local base_str = string.format("%s#%-3d (%s/%s) %s", is_sel and "▸ " or "  ", iss.id, s_str(iss.agent), s_str(iss.convo_id):sub(1, 8), s_str(iss.title))
      local base_hl = is_sel and "MunchkinCursor" or active_tab.hl
      local segs = { { text = base_str, group = base_hl } }
      if badge then
        local bhl = (d.drop and "MunchkinDrop") or (is_sel and "MunchkinCursor" or "MunchkinBadge")
        table.insert(segs, { text = " [" .. badge .. "]", group = bhl })
      end
      local r = b:add(segs)
      S.line_map[r] = iss
      S.first_row = S.first_row or r
      S.last_row = r
      if is_sel then sel_row = r end
    end
  end

  with_suppress_sync(function()
    vim.bo[S.lhs_buf].modifiable = true
    vim.api.nvim_buf_set_lines(S.lhs_buf, 0, -1, false, b.lines)
    vim.bo[S.lhs_buf].modifiable = false
    b:flush(S.lhs_buf, NS_LHS)
  end)
  set_cursor_silent(S.lhs_win, S.lhs_buf, math.max(1, math.min(sel_row or 4, #b.lines)), 0)
end

local create_lhs_buf, create_rhs_buf

local function ensure_rhs_open(focus_after)
  if ui.buf_win_ok(S.rhs_win, S.rhs_buf) then
    if focus_after then vim.api.nvim_set_current_win(S.rhs_win) end
    return S.rhs_win
  end
  if not ui.valid_buf(S.rhs_buf) then S.rhs_buf = create_rhs_buf() end
  local anchor = ui.buf_win_ok(S.lhs_win, S.lhs_buf) and S.lhs_win or vim.api.nvim_get_current_win()
  S.rhs_win = windows.open_rhs_vsplit(S.rhs_buf, false, anchor)
  S.rhs_owned = true
  ui.configure_win(S.rhs_win, RHS_CHROME)
  if not focus_after and ui.buf_win_ok(S.lhs_win, S.lhs_buf) then
    vim.api.nvim_set_current_win(S.lhs_win)
  end
  return S.rhs_win
end

local function ensure_lhs_open(focus_after)
  if ui.buf_win_ok(S.lhs_win, S.lhs_buf) then
    ui.configure_win(S.lhs_win, LHS_CHROME)
    if focus_after then vim.api.nvim_set_current_win(S.lhs_win) end
    return S.lhs_win
  end
  if not ui.valid_buf(S.lhs_buf) then S.lhs_buf = create_lhs_buf() end
  local anchor = ui.buf_win_ok(S.rhs_win, S.rhs_buf) and S.rhs_win or nil
  S.lhs_win = windows.open_lhs_vsplit(S.lhs_buf, nil, anchor)
  ui.configure_win(S.lhs_win, LHS_CHROME)
  if focus_after and ui.buf_win_ok(S.lhs_win, S.lhs_buf) then
    vim.api.nvim_set_current_win(S.lhs_win)
  end
  return S.lhs_win
end

local function sync_comment_from_rhs()
  if S.suppress_sync or not ui.valid_buf(S.rhs_buf) or not S.rhs_zones or not S.rhs_zones.expanded or not S.rhs_snapshot then
    return
  end
  local iss = S.selected_id and S.by_id[S.selected_id] or nil
  with_suppress_sync(function()
    ui.sync_editable(S.rhs_buf, NS_RHS, S.rhs_snapshot, "┌─ Message #", iss and S.chat_drafts[iss.id] or "", function(new_text, p_len, msg_end, repaired)
      if iss then S.chat_drafts[iss.id] = new_text end
      local z = S.rhs_zones
      z.input_header_line = p_len
      z.input_start_line = p_len + 1
      z.input_end_line = msg_end
      z.input_footer_line = msg_end + 1
      z.drop_line = z.input_footer_line + (S.rhs_snapshot.drop_offset or 2)
      if repaired and ui.buf_win_ok(S.rhs_win, S.rhs_buf) then
        local cur = vim.api.nvim_win_get_cursor(S.rhs_win)
        pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { math.max(z.input_start_line, math.min(z.input_end_line, cur[1])), cur[2] })
      end
    end)
  end)
end

local function on_lhs_cursor_moved()
  if S.suppress_sync or not ui.buf_win_ok(S.lhs_win, S.lhs_buf) then return end
  local rhs_missing = not ui.buf_win_ok(S.rhs_win, S.rhs_buf)
  if not S.first_row or not S.last_row then
    if rhs_missing then ensure_rhs_open(false); render_rhs() end
    return
  end
  local row = vim.api.nvim_win_get_cursor(S.lhs_win)[1]
  local clamped = math.max(S.first_row, math.min(S.last_row, row))
  local iss = S.line_map[clamped]
  if not iss then return end
  if clamped ~= row then set_cursor_silent(S.lhs_win, S.lhs_buf, clamped, 0) end

  if iss.id ~= S.selected_id then
    S.selected_id, S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = iss.id, false, 1, false
    if rhs_missing then ensure_rhs_open(false) end
    render_lhs()
    render_rhs()
  elseif rhs_missing then
    ensure_rhs_open(false)
    render_rhs()
  end
end

local function on_rhs_cursor_moved()
  if S.suppress_sync or not ui.buf_win_ok(S.rhs_win, S.rhs_buf) then return end
  local z = S.rhs_zones
  if not z then vim.bo[S.rhs_buf].modifiable = false; return end

  if vim.api.nvim_get_mode().mode:sub(1, 1) == "i" then
    if not z.expanded then return end
    sync_comment_from_rhs()
    z = S.rhs_zones
    if not z or not z.expanded then return end
    local pos = vim.api.nvim_win_get_cursor(S.rhs_win)
    local clamped = math.max(z.input_start_line, math.min(z.input_end_line, pos[1]))
    set_rhs_focus(2, nil, false)
    if clamped ~= pos[1] then set_cursor_silent(S.rhs_win, S.rhs_buf, clamped, pos[2]) end
    return
  end

  local row = vim.api.nvim_win_get_cursor(S.rhs_win)[1]
  if not z.expanded then
    local prev = S.rhs_last_zone or 1
    if row == z.primary_line then
      set_rhs_focus(1, nil, false)
    elseif prev == 1 and row == z.primary_line - 1 then
      set_rhs_focus(3, z.drop_line, false)
    elseif row < z.primary_line - 1 then
      set_rhs_focus(1, nil, false)
    elseif row > z.primary_line and row < z.drop_line then
      S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = true, 2, false
      render_rhs({ cursor_at = (prev == 3) and "input_end" or "input_start" })
    elseif row == z.drop_line then
      set_rhs_focus(3, nil, false)
    elseif prev == 3 and row > z.drop_line then
      set_rhs_focus(1, z.primary_line, false)
    else
      set_rhs_focus(3, z.drop_line, false)
    end
    return
  end

  if row < z.convo_header_line then
    local above = (row < z.primary_line) and row or nil
    S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = false, 1, false
    render_rhs(above and { keep_above_row = above } or nil)
    return
  elseif row > z.input_end_line then
    S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = false, 3, false
    render_rhs()
    return
  end

  local target_row, in_scroll = row, false
  if row > z.history_end_line and row < z.input_start_line then
    in_scroll = not S.rhs_in_history_scroll
    target_row = in_scroll and z.history_end_line or z.input_start_line
  elseif row < z.input_start_line or row > z.input_end_line then
    in_scroll = true
  end
  set_rhs_focus(2, (target_row ~= row) and target_row or nil, in_scroll)
end

local function focus_rhs()
  S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = false, 1, false
  ensure_rhs_open(true)
  render_rhs()
end

local function focus_lhs()
  local had_lhs = ui.buf_win_ok(S.lhs_win, S.lhs_buf)
  ensure_lhs_open(true)
  if not had_lhs then render_lhs() end
end

local function setup_lhs_keymaps(buf)
  ui.map_buf(buf, {
    { "n", "<Right>", function() M.switch_tab(1) end },
    { "n", "<Left>",  function() M.switch_tab(-1) end },
    { "n", "<Space>", function()
      if ui.buf_win_ok(S.lhs_win, S.lhs_buf) then
        local iss = S.line_map[vim.api.nvim_win_get_cursor(S.lhs_win)[1]]
        if iss then S.selected_id = iss.id; M.toggle_box("primary") end
      end
    end },
    { "n", "<Tab>", focus_rhs },
    { "n", "l",     focus_rhs },
    { "n", "R",     function() M.refresh() end },
    { "n", "r",     function() M.refresh() end },
    { "n", "q",     function() M.close() end },
    { "n", "<LeftRelease>", function() vim.schedule(on_lhs_cursor_moved) end },
    { "n", "<CR>",  function() if S.selected_id then focus_rhs() end end },
    { "n", "c",     function() M.submit() end },
    { "n", "d",     function()
      if S.selected_id then vim.cmd("MunchkinDiff " .. tostring(S.selected_id)) else ui.notify("No issue selected.", vim.log.levels.ERROR) end
    end },
    { "n", "i",     function()
      if S.selected_id then require("munchkin.interrogate").open(S.selected_id) else ui.notify("No issue selected.", vim.log.levels.ERROR) end
    end },
  }, { nowait = true })

  vim.api.nvim_create_autocmd("CursorMoved", { buffer = buf, callback = on_lhs_cursor_moved })
  ui.guard_win_chrome(buf, function() return S.lhs_win end, LHS_CHROME)
end

local function setup_rhs_keymaps(buf)
  ui.setup_editable_keymaps(buf, {
    can_submit_insert = function() return S.convo_expanded end,
    can_edit_direct = function() return S.convo_expanded end,
    jump_to_editable = function()
      if not ui.buf_win_ok(S.rhs_win, S.rhs_buf) or not S.rhs_zones then return false end
      if not S.convo_expanded then
        S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = true, 2, false
        render_rhs({ cursor_at = "input_start" })
        return true
      end
      if not S.rhs_zones.input_start_line then return false end
      set_rhs_focus(2, S.rhs_zones.input_start_line, false)
      return true
    end,
    on_submit = function() M.send_chat() end,
  })

  local function on_normal_cr()
    if S.convo_expanded then M.send_chat() end
  end

  local function on_normal_left()
    if S.convo_expanded then
      sync_comment_from_rhs()
      S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = false, 1, false
      render_rhs()
    else
      focus_lhs()
    end
  end

  ui.map_buf(buf, {
    { "n", "<Space>", function()
      if S.rhs_last_zone == 1 then M.toggle_box("primary")
      elseif S.rhs_last_zone == 3 then M.toggle_box("drop") end
    end },
    { "n", "<CR>",     on_normal_cr },
    { "n", "<kEnter>", on_normal_cr },
    { "n", "<Left>",   on_normal_left },
    { "n", "c", function()
      if not S.convo_expanded then
        vim.schedule(function() M.submit() end)
        return ""
      end
      return "c"
    end, { expr = true, nowait = false } },
    { "n", "<Tab>", focus_lhs },
    { "n", "<Esc>", focus_lhs, { nowait = false } },
    { "n", "R",     function() M.refresh() end },
    { "n", "q",     function() M.close() end },
    { "n", "<C-d>", function() vim.cmd("normal! 6\005") end },
    { "n", "<C-u>", function() vim.cmd("normal! 6\025") end },
  }, { nowait = true })

  vim.api.nvim_create_autocmd({ "TextChanged", "TextChangedI", "InsertLeave" }, { buffer = buf, callback = sync_comment_from_rhs })
  vim.api.nvim_create_autocmd({ "CursorMoved", "CursorMovedI" }, { buffer = buf, callback = on_rhs_cursor_moved })
  ui.guard_win_chrome(buf, function() return S.rhs_win end, RHS_CHROME, function()
    if S.rhs_zones then on_rhs_cursor_moved() end
  end)
end

create_lhs_buf = function()
  local buf = ui.create_scratch_buf("munchkin://issues", "munchkin-issues", setup_lhs_keymaps)
  if S.repo then vim.b[buf].munchkin_repo = S.repo end
  return buf
end
create_rhs_buf = function()
  local buf = ui.create_scratch_buf("munchkin://issue-detail", "munchkin-detail", setup_rhs_keymaps)
  if S.repo then vim.b[buf].munchkin_repo = S.repo end
  return buf
end

function M.switch_tab(tab_or_delta)
  S.tab_idx = normalize_tab(tab_or_delta)
  S.selected_id, S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = nil, false, 1, false
  if ui.buf_win_ok(S.lhs_win, S.lhs_buf) and not ui.buf_win_ok(S.rhs_win, S.rhs_buf) then
    ensure_rhs_open(false)
  end
  render_lhs()
  render_rhs()
  return TABS[S.tab_idx].key
end

function M.toggle_box(kind)
  local iss = S.selected_id and S.by_id[S.selected_id] or nil
  if not iss then return false end
  local d = ensure_draft(iss)
  if kind == "drop" then
    d.drop = not d.drop
    if d.drop then d.primary = false end
  else
    d.primary = not d.primary
    if d.primary then d.drop = false end
  end
  S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = false, (kind == "drop") and 3 or 1, false
  render_lhs()
  render_rhs()
  return true
end

function M.refresh(opts)
  local repo = S.repo or cli.repo_root()
  local ok, data = cli.run_sync({ "status", "--full", "--repo", repo })
  if not ok or type(data) ~= "table" or not data.initialized then
    ui.notify(type(data) == "table" and (data.error or "not initialized") or data, vim.log.levels.ERROR)
    return false
  end
  S.repo = repo
  if ui.valid_buf(S.lhs_buf) then vim.b[S.lhs_buf].munchkin_repo = repo end
  if ui.valid_buf(S.rhs_buf) then vim.b[S.rhs_buf].munchkin_repo = repo end
  set_data(data)
  prune_drafts()
  if not (opts and opts.bg) and ui.buf_win_ok(S.lhs_win, S.lhs_buf) and not ui.buf_win_ok(S.rhs_win, S.rhs_buf) then
    ensure_rhs_open(false)
  end
  render_lhs()
  render_rhs({ keep_cursor = S.convo_expanded })
  return true
end

function M.submit()
  sync_comment_from_rhs()
  if not S.repo or not S.data then return false end
  if S.submit_in_flight then
    ui.notify("batch submit already in progress...")
    return false
  end
  local batch = { drop = {}, approve = {}, stage = {}, restage = {}, comment = {} }
  local touched_ids, ids = {}, vim.tbl_keys(S.drafts)
  table.sort(ids)

  for _, iid in ipairs(ids) do
    local d, iss = S.drafts[iid], S.by_id[iid]
    if iss and d then
      if d.drop then
        table.insert(batch.drop, iid)
        touched_ids[iid] = true
      elseif d.primary and (not d.bucket or d.bucket == iss.bucket) then
        local t = TAB_BY_KEY[iss.bucket] or TABS[1]
        table.insert(batch[t.batch_key], (t.batch_key == "approve") and iid or { id = iid, comment = "" })
        touched_ids[iid] = true
      elseif d.primary then
        d.primary = false
        d.bucket = iss.bucket
      end
    end
  end

  if #batch.drop == 0 and #batch.approve == 0 and #batch.stage == 0 and #batch.restage == 0 then
    ui.notify("nothing queued to submit")
    return false
  end

  local repo, gen = S.repo, S.req_gen
  S.submit_in_flight = true
  ui.notify("submitting batch...")
  cli.run_async({ "apply", "--repo", repo, "--payload", vim.json.encode(batch) }, function(ok, res, decoded)
    if gen == S.req_gen then S.submit_in_flight = false end
    if gen ~= S.req_gen or repo ~= S.repo then return end
    local payload = type(res) == "table" and res or decoded
    if type(payload) == "table" then
      local aborted_ids = {}
      for _, ab in ipairs(s_tbl(payload.aborted)) do
        if type(ab) == "table" then
          for _, aid in ipairs(s_tbl(ab.issue_ids)) do aborted_ids[aid] = true end
          ui.notify(string.format("aborted %s/%s: %s", s_str(ab.agent), s_str(ab.convo_id), s_str(ab.error)), vim.log.levels.ERROR)
        end
      end
      local queued_n = 0
      for _, dp in ipairs(s_tbl(payload.dispatched)) do
        if type(dp) == "table" then
          if not dp.ok then
            ui.notify(string.format("dispatch failed for %s/%s: %s", s_str(dp.agent), s_str(dp.convo_id), s_str(dp.error)), vim.log.levels.ERROR)
          elseif dp.mode == "queued" then
            queued_n = queued_n + 1
          end
        end
      end
      for iid, _ in pairs(touched_ids) do
        if not aborted_ids[iid] then S.drafts[iid] = nil end
      end
      local parts = {}
      for _, k in ipairs({ "dropped", "approved", "staged", "restaged" }) do
        if #s_tbl(payload[k]) > 0 then table.insert(parts, string.format("%s=%d", k, #payload[k])) end
      end
      if queued_n > 0 then table.insert(parts, string.format("queued=%d (busy)", queued_n)) end
      if #parts > 0 then ui.notify("applied: " .. table.concat(parts, ", ")) end
      if ui.valid_buf(S.lhs_buf) or ui.valid_buf(S.rhs_buf) then M.refresh({ bg = true }) end
      if ok then return end
    end
    if not ok then
      local msg = (type(res) == "table" and (res.error or vim.json.encode(res))) or tostring(res or "batch apply failed")
      ui.notify(msg, vim.log.levels.WARN)
    end
  end)
  return true
end

function M.send_chat()
  sync_comment_from_rhs()
  if not S.repo or not S.data or not S.selected_id then return false end
  if S.chat_in_flight then ui.notify("chat send already in progress..."); return false end
  local iss = S.by_id[S.selected_id]
  if not iss then return false end

  local clean_msg = vim.trim(s_str(S.chat_drafts[iss.id]))
  if clean_msg == "" then
    ui.notify("Message must not be empty.", vim.log.levels.ERROR)
    if ui.buf_win_ok(S.rhs_win, S.rhs_buf) and S.rhs_zones and S.rhs_zones.expanded then
      set_rhs_focus(2, S.rhs_zones.input_start_line, false)
    end
    return false
  end

  local repo, iid, gen = S.repo, iss.id, S.req_gen
  S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll, S.chat_in_flight = true, 2, false, true
  S.chat_drafts[iid] = ""
  iss.history = s_tbl(iss.history)
  table.insert(iss.history, { timestamp = "now", speaker = "user", role = "user", body = clean_msg })
  render_lhs()
  render_rhs()

  ui.notify(string.format("sending message on Issue #%d to %s/%s...", iid, s_str(iss.agent), s_str(iss.convo_id):sub(1, 8)))
  cli.run_async({ "chat", "--repo", repo, "--id", tostring(iid), "--message=" .. clean_msg }, function(ok, res, decoded)
    if gen == S.req_gen then S.chat_in_flight = false end
    if gen ~= S.req_gen or repo ~= S.repo then return end
    local payload = type(res) == "table" and res or decoded
    if ok and type(payload) == "table" and payload.ok then
      if type(payload.history) == "table" and S.by_id[iid] then S.by_id[iid].history = payload.history end
      if payload.mode == "queued" then
        ui.notify(string.format("queued message on Issue #%d (will send when agent is idle)", iid))
      else
        ui.notify(string.format("sent message on Issue #%d (%s)", iid, s_str(payload.mode ~= nil and payload.mode or "dispatched")))
      end
    else
      if type(payload) ~= "table" or payload.rolled_back ~= false then S.chat_drafts[iid] = clean_msg end
      local err = (type(payload) == "table" and payload.error) or res or "chat dispatch failed"
      ui.notify(string.format("Issue #%d dispatch failed: %s", iid, tostring(err)), vim.log.levels.ERROR)
    end
    if ui.valid_buf(S.lhs_buf) or ui.valid_buf(S.rhs_buf) then M.refresh({ bg = true }) end
  end)
  return true
end

function M._on_fs_change()
  if (not ui.valid_buf(S.lhs_buf) and not ui.valid_buf(S.rhs_buf)) or S.chat_in_flight or S.submit_in_flight then return end
  stop_fs_timer()
  local gen = S.req_gen
  local t = vim.uv.new_timer()
  if not t then return end
  S.fs_timer = t
  t:start(250, 0, vim.schedule_wrap(function()
    pcall(function() t:stop() end)
    pcall(function() t:close() end)
    if S.fs_timer == t then S.fs_timer = nil end
    if gen ~= S.req_gen then return end
    if (ui.valid_buf(S.lhs_buf) or ui.valid_buf(S.rhs_buf)) and not S.chat_in_flight and not S.submit_in_flight and vim.api.nvim_get_mode().mode:sub(1, 1) ~= "i" and vim.fn.getcmdwintype() == "" then
      M.refresh({ bg = true })
    end
  end))
end

local function close_or_blank(win, allow_close)
  local normal_wins = 0
  for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
    local cfg = vim.api.nvim_win_get_config(w)
    if not (cfg and cfg.relative and cfg.relative ~= "") then
      normal_wins = normal_wins + 1
    end
  end
  if allow_close and normal_wins > 1 then
    pcall(vim.api.nvim_win_close, win, true)
  else
    pcall(vim.api.nvim_win_set_buf, win, vim.api.nvim_create_buf(false, true))
  end
end

function M.close()
  stop_fs_timer()
  S.req_gen = S.req_gen + 1
  S.chat_in_flight, S.submit_in_flight, S.convo_expanded, S.rhs_in_history_scroll = false, false, false, false
  if ui.buf_win_ok(S.rhs_win, S.rhs_buf) then close_or_blank(S.rhs_win, S.rhs_owned) end
  if ui.buf_win_ok(S.lhs_win, S.lhs_buf) then close_or_blank(S.lhs_win, true) end
  if ui.valid_buf(S.rhs_buf) then pcall(vim.api.nvim_buf_delete, S.rhs_buf, { force = true }) end
  if ui.valid_buf(S.lhs_buf) then pcall(vim.api.nvim_buf_delete, S.lhs_buf, { force = true }) end
  if S.augroup then pcall(vim.api.nvim_del_augroup_by_id, S.augroup); S.augroup = nil end
  S.lhs_win, S.rhs_win, S.lhs_buf, S.rhs_buf, S.rhs_owned, S.rhs_zones, S.rhs_snapshot = nil, nil, nil, nil, false, nil, nil
  S.line_map = {}
end

function M.open(initial_tab)
  local repo = cli.repo_root()
  local ok, data = cli.run_sync({ "status", "--full", "--repo", repo })
  if not ok then ui.notify(data, vim.log.levels.ERROR); return nil end
  if not data.initialized then ui.notify("not initialized in " .. repo); return nil end

  if S.repo ~= repo then
    S.drafts = {}
    S.chat_drafts = {}
    S.selected_id = nil
  end
  S.req_gen = S.req_gen + 1
  S.chat_in_flight, S.submit_in_flight = false, false
  S.repo = repo
  set_data(data)
  prune_drafts()
  S.tab_idx = normalize_tab(initial_tab or "pending")
  S.convo_expanded, S.rhs_last_zone, S.rhs_in_history_scroll = false, 1, false

  if not S.augroup then
    S.augroup = vim.api.nvim_create_augroup("MunchkinBoardEvents", { clear = true })
    vim.api.nvim_create_autocmd({ "VimResized", "WinResized" }, {
      group = S.augroup,
      callback = function()
        if vim.api.nvim_get_mode().mode:sub(1, 1) == "i" then return end
        if ui.buf_win_ok(S.lhs_win, S.lhs_buf) then render_lhs() end
        if ui.buf_win_ok(S.rhs_win, S.rhs_buf) then render_rhs({ keep_cursor = S.convo_expanded }) end
      end,
    })
    vim.api.nvim_create_autocmd("WinClosed", {
      group = S.augroup,
      callback = function(ev)
        local wid = tonumber(ev.match)
        if wid == S.lhs_win then S.lhs_win = nil end
        if wid == S.rhs_win then S.rhs_win = nil end
      end,
    })
  end

  local lhs_ok, rhs_ok = ui.buf_win_ok(S.lhs_win, S.lhs_buf), ui.buf_win_ok(S.rhs_win, S.rhs_buf)
  if lhs_ok or rhs_ok then
    if lhs_ok then ui.configure_win(S.lhs_win, LHS_CHROME) else ensure_lhs_open(true) end
    if rhs_ok then ui.configure_win(S.rhs_win, RHS_CHROME) else ensure_rhs_open(false) end
    if ui.valid_buf(S.lhs_buf) then vim.b[S.lhs_buf].munchkin_repo = repo end
    if ui.valid_buf(S.rhs_buf) then vim.b[S.rhs_buf].munchkin_repo = repo end
    vim.api.nvim_set_current_win(S.lhs_win)
    render_lhs()
    render_rhs()
    return S.lhs_buf, S.rhs_buf
  end

  local orig_win = vim.api.nvim_get_current_win()
  local orig_buf = vim.api.nvim_win_get_buf(orig_win)
  local orig_empty = (vim.api.nvim_buf_get_name(orig_buf) == "" and (vim.bo[orig_buf].buftype == "" or vim.bo[orig_buf].buftype == "nofile") and not vim.bo[orig_buf].modified and vim.api.nvim_buf_line_count(orig_buf) == 1 and (vim.api.nvim_buf_get_lines(orig_buf, 0, 1, false)[1] or "") == "")

  S.lhs_buf, S.rhs_buf = create_lhs_buf(), create_rhs_buf()
  S.lhs_win = windows.open_lhs_vsplit(S.lhs_buf)
  ui.configure_win(S.lhs_win, LHS_CHROME)

  if orig_empty and ui.valid_win(orig_win) then
    S.rhs_win, S.rhs_owned = orig_win, false
    vim.api.nvim_win_set_buf(S.rhs_win, S.rhs_buf)
    ui.configure_win(S.rhs_win, RHS_CHROME)
  else
    S.rhs_win = nil
    ensure_rhs_open(false)
  end

  render_lhs()
  render_rhs()
  if ui.buf_win_ok(S.lhs_win, S.lhs_buf) then vim.api.nvim_set_current_win(S.lhs_win) end
  return S.lhs_buf, S.rhs_buf
end

return M
