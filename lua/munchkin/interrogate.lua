local cli = require("munchkin.cli")
local ui = require("munchkin.ui")

local M = {}

local NS = vim.api.nvim_create_namespace("MunchkinInterrogate")
local WIN_CHROME = { wrap = true, linebreak = true, cursorline = false }

local S = {
  repo = nil,
  mode = "session", -- "picker" | "session"
  sessions = {},
  selected_idx = nil,
  session_id = nil,
  session = nil,
  intent_by_id = {},
  editing_note = false,
  note_text = "",
  in_flight = false,
  in_refresh = false,
  req_gen = 0,
  buf = nil,
  win = nil,
  zones = nil,
  snapshot = nil,
  suppress_sync = false,
  fs_timer = nil,
  poll_timer = nil,
}

local function is_present(v)
  return v ~= nil and v ~= vim.NIL
end

local function s_str(v)
  if type(v) == "string" then return v end
  if not is_present(v) then return "" end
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
    ui.notify("munchkin interrogate error: " .. tostring(err), vim.log.levels.ERROR)
  end
  return ok
end

local function stop_timer(field)
  local t = S[field]
  if t then
    pcall(function() t:stop() end)
    pcall(function() t:close() end)
    S[field] = nil
  end
end

local function index_intents(list)
  local out = {}
  for _, ent in ipairs(s_tbl(list)) do
    if type(ent) == "table" and is_present(ent.id) then
      local nid = tonumber(ent.id)
      if nid then out[nid] = ent end
    end
  end
  S.intent_by_id = out
end

local function sync_poll_timer()
  local st = S.session and S.session.status or nil
  local should_poll = ui.valid_buf(S.buf)
    and S.mode == "session"
    and (st == "awaiting_agent" or st == "closing")
  if not should_poll then
    stop_timer("poll_timer")
    return
  end
  if S.poll_timer then
    return
  end
  local gen = S.req_gen
  local t = vim.uv.new_timer()
  if not t then
    return
  end
  S.poll_timer = t
  t:start(600, 600, vim.schedule_wrap(function()
    if S.poll_timer ~= t or gen ~= S.req_gen then
      return
    end
    if not ui.valid_buf(S.buf) then
      stop_timer("poll_timer")
      return
    end
    if ui.buf_win_ok(S.win, S.buf) and not S.in_flight and not S.in_refresh and vim.api.nvim_get_mode().mode:sub(1, 1) ~= "i" and vim.fn.getcmdwintype() == "" then
      M.refresh()
    end
  end))
end

local function set_cursor_silent(row, col)
  if ui.buf_win_ok(S.win, S.buf) then
    with_suppress_sync(function()
      vim.api.nvim_win_set_cursor(S.win, { row, col or 0 })
    end)
  end
end

local function resize_float_height(line_count)
  if not ui.buf_win_ok(S.win, S.buf) then
    return
  end
  local u = vim.api.nvim_list_uis()[1]
  local rows = (u and u.height) or vim.o.lines
  local max_h = math.max(12, rows - 4)
  local target_h = math.min(max_h, math.max(12, line_count + 1))
  local ok_cfg, cfg = pcall(vim.api.nvim_win_get_config, S.win)
  if ok_cfg and type(cfg) == "table" and cfg.relative and cfg.relative ~= "" then
    cfg.height = target_h
    cfg.row = math.max(1, math.floor((rows - target_h) / 2) - 1)
    pcall(vim.api.nvim_win_set_config, S.win, cfg)
  else
    pcall(vim.api.nvim_win_set_height, S.win, target_h)
  end
end

local function render_picker(b, bw)
  b:blank()
  b:add({ { text = "  ┃ ", group = "MunchkinPending" }, { text = "Repo Interrogation · Select Agent", group = "MunchkinSection" } })
  b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = "↑/↓ move · Space select · <CR> start · q quit", group = "MunchkinMuted" } })

  local start_line = #b.lines + 1
  for idx, sess in ipairs(s_tbl(S.sessions)) do
    local is_sel = (S.selected_idx == idx)
    local hl = is_sel and "MunchkinCursor" or "MunchkinBody"
    local segs = {
      { text = "  │ ", group = "MunchkinBorder" },
      { text = is_sel and "[x]" or "[ ]", group = is_sel and "MunchkinQueued" or "MunchkinBoxDim" },
      { text = string.format(" %s / %s", s_str(sess.agent), s_str(sess.convo_id):sub(1, 8)), group = hl },
      { text = string.format("   (%s · %s)", s_str(is_present(sess.terminal) and sess.terminal or "unknown"), s_str(is_present(sess.run_state) and sess.run_state or "idle")), group = "MunchkinMuted" },
    }
    if is_sel then
      table.insert(segs, { text = "   ● selected", group = "MunchkinQueued" })
    end
    b:add(segs)
  end
  local end_line = #b.lines
  b:blank()
  local _ = bw
  S.zones = { mode = "picker", agent_start_line = start_line, agent_end_line = end_line }
  S.snapshot = nil
  return start_line, false
end

local function render_session(b, bw)
  local sess = S.session or {}
  local is_issue = (sess.scope == "issue" and is_present(sess.issue_id))
  local accent = is_issue and "MunchkinStaged" or "MunchkinPending"
  local status = s_str(is_present(sess.status) and sess.status or "awaiting_agent")
  local qs = s_tbl(sess.questions)
  local max_q = tonumber(sess.max_questions) or 20
  local answered_n = 0
  for _, q in ipairs(qs) do
    if type(q) == "table" and is_present(q.answer) then
      answered_n = answered_n + 1
    end
  end

  local scope_label = is_issue
    and string.format("Issue #%s — %s", s_str(sess.issue_id), s_str(sess.issue_title))
    or (is_present(sess.focus_path) and sess.focus_path ~= "" and ("Repo Intent · " .. s_str(sess.focus_path)) or "Repo Intent (Codebase)")
  local owner_str = string.format("%s/%s", s_str(is_present(sess.agent) and sess.agent or "agy"), s_str(sess.convo_id):sub(1, 8))
  local pill = status:upper():gsub("_", " ")
  if S.in_flight and status == "awaiting_user" then
    pill = "SENDING..."
  end
  local pill_hl = (status == "done" and "MunchkinFixedBold")
    or (status == "awaiting_user" and "MunchkinCursor")
    or (status == "aborted" and "MunchkinDrop")
    or "MunchkinStagedBold"

  b:blank()
  b:add({
    { text = "  ┃ ", group = accent },
    { text = ui.clip_display(scope_label, math.max(20, bw - 22)), group = "MunchkinSection" },
    { text = "   [" .. pill .. "]", group = pill_hl },
  })
  b:add({
    { text = "  │ ", group = "MunchkinBorder" },
    { text = "Agent: ", group = "MunchkinMuted" },
    { text = owner_str, group = "MunchkinMetaVal" },
    { text = string.format("   Questions: %d/%d", answered_n, max_q), group = "MunchkinMuted" },
  })

  local past_end = #qs
  if status == "awaiting_user" and #qs > 0 and type(qs[#qs]) == "table" and not is_present(qs[#qs].answer) then
    past_end = #qs - 1
  end
  if past_end > 0 then
    b:blank()
    b:add({ { text = "  ┃ ", group = accent }, { text = "Answered History", group = "MunchkinSection" } })
    local first_show = math.max(1, past_end - 3)
    if first_show > 1 then
      b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = string.format("... (%d earlier answered)", first_show - 1), group = "MunchkinMuted" } })
    end
    for i = first_show, past_end do
      local q = qs[i]
      if type(q) == "table" then
        local ans = is_present(q.answer) and s_str(q.answer):upper() or ""
        local ans_hl = (ans == "YES" and "MunchkinFixed") or (ans == "NO" and "MunchkinDrop") or "MunchkinQueued"
        for j, wl in ipairs(ui.wrap_text(string.format("Q%d: %s", tonumber(q.index) or i, s_str(q.question)), bw - 4)) do
          b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = (j == 1 and "" or "    ") .. wl, group = "MunchkinMuted" } })
        end
        local aline = "A" .. tostring(tonumber(q.index) or i) .. ": " .. ans
        if is_present(q.note) and q.note ~= "" then
          aline = aline .. " — " .. s_str(q.note)
        end
        for _, wl in ipairs(ui.wrap_text(aline, bw - 4)) do
          b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = "  " .. wl, group = ans_hl } })
        end
      end
    end
  end

  local note_start = nil
  if status == "awaiting_user" and not S.in_flight and #qs > 0 then
    local cur = qs[#qs]
    local q_idx = tonumber(cur.index) or #qs
    b:blank()
    b:add({ { text = "  ┃ ", group = "MunchkinCursor" }, { text = string.format("Question %d/%d", q_idx, max_q), group = "MunchkinCursor" } })
    for _, wl in ipairs(ui.wrap_text(s_str(cur.question), bw - 4)) do
      b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = wl, group = "MunchkinTitle" } })
    end

    if is_present(cur.obsolete_intent_id) then
      local oid = tonumber(cur.obsolete_intent_id)
      local oent = oid and S.intent_by_id[oid] or nil
      b:blank()
      b:add({
        { text = "  ┃ ", group = "MunchkinDrop" },
        { text = string.format("Obsolete Intent Candidate #%s", tostring(oid)), group = "MunchkinDrop" },
      })
      if oent then
        b:add({
          { text = "  │ ", group = "MunchkinBorder" },
          { text = "[" .. s_str(is_present(oent.topic) and oent.topic or "general") .. "] ", group = "MunchkinMuted" },
          { text = "Answer YES to discard this entry.", group = "MunchkinMuted" },
        })
        for _, wl in ipairs(ui.wrap_text(s_str(oent.statement), bw - 4)) do
          b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = wl, group = "MunchkinBody" } })
        end
      end
    end

    b:blank()
    if S.editing_note then
      local hdr_mid = " (i edit · <CR> send · <Esc> cancel · <C-j> newline) "
      local hdr_w = vim.api.nvim_strwidth("┌─ Clarification Note" .. hdr_mid)
      local hdr_line = b:add({
        { text = "  ┌─ ", group = "MunchkinBorder" },
        { text = "Clarification Note", group = "MunchkinSection" },
        { text = hdr_mid, group = "MunchkinMuted" },
        { text = string.rep("─", math.max(4, bw - hdr_w)), group = "MunchkinBorder" },
      })
      local note_lines = vim.split(s_str(S.note_text), "\n", { plain = true })
      if #note_lines == 0 then note_lines = { "" } end
      note_start = #b.lines + 1
      for _, nl in ipairs(note_lines) do
        table.insert(b.lines, nl)
      end
      local note_end = #b.lines
      local hdr_footer = b:add({ { text = "  └" .. string.rep("─", math.max(8, bw - 1)), group = "MunchkinBorder" } })
      b:blank()
      S.zones = {
        mode = "session",
        status = status,
        editing_note = true,
        note_header_line = hdr_line,
        note_start_line = note_start,
        note_end_line = note_end,
        note_footer_line = hdr_footer,
      }
      S.snapshot = ui.capture_snapshot(b.lines, b.hls, hdr_line, hdr_footer)
      return note_start, true
    else
      b:add({
        { text = "  [y]", group = "MunchkinFixedBold" },
        { text = " Yes   ", group = "MunchkinBody" },
        { text = "[n]", group = "MunchkinDrop" },
        { text = " No   ", group = "MunchkinBody" },
        { text = "[e]", group = "MunchkinQueued" },
        { text = " Clarify / Note   ", group = "MunchkinBody" },
        { text = "[q]", group = "MunchkinMuted" },
        { text = " Stop & Save   ", group = "MunchkinMuted" },
        { text = "[X]", group = "MunchkinDrop" },
        { text = " Abort", group = "MunchkinMuted" },
      })
      b:blank()
      S.zones = { mode = "session", status = status, editing_note = false }
      S.snapshot = nil
      return #b.lines - 1, false
    end
  elseif status == "awaiting_agent" or S.in_flight or status == "closing" then
    b:blank()
    local msg = (status == "closing")
      and "Finalizing interrogation — agent is writing summary & updates..."
      or string.format("Waiting for %s to pose the next yes/no question (or finish)...", owner_str)
    for _, wl in ipairs(ui.wrap_text(msg, bw - 4)) do
      b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = wl, group = "MunchkinQueued" } })
    end
    b:blank()
    b:add({
      { text = "  [R]", group = "MunchkinSection" },
      { text = " Refresh   ", group = "MunchkinBody" },
      { text = (status == "closing" and "" or "[q] Stop & Save   "), group = "MunchkinMuted" },
      { text = "[X] Abort   ", group = "MunchkinDrop" },
      { text = "[<Esc>]", group = "MunchkinMuted" },
      { text = " Minimize (runs in background)", group = "MunchkinMuted" },
    })
    b:blank()
    S.zones = { mode = "session", status = status, editing_note = false }
    S.snapshot = nil
    return #b.lines - 1, false
  else
    b:section(accent, status == "aborted" and "Aborted" or "Summary", s_str(is_present(sess.summary) and sess.summary or "(done)"), bw - 4)
    local res = type(sess.result) == "table" and sess.result or nil
    if res then
      local changes = {}
      for _, e in ipairs(s_tbl(res.added)) do
        if type(e) == "table" then
          table.insert(changes, { "+ Intent #" .. s_str(e.id) .. " [" .. s_str(e.topic) .. "]: " .. s_str(e.statement), "MunchkinFixed" })
        end
      end
      for _, e in ipairs(s_tbl(res.updated)) do
        if type(e) == "table" then
          table.insert(changes, { "~ Updated Intent #" .. s_str(e.id) .. " [" .. s_str(e.topic) .. "]: " .. s_str(e.statement), "MunchkinQueued" })
        end
      end
      for _, d in ipairs(s_tbl(res.discarded)) do
        if type(d) == "table" then
          local reason = s_str(d.reason)
          table.insert(changes, { "- Discarded Intent #" .. s_str(d.id) .. (reason ~= "" and (" (" .. reason .. ")") or ""), "MunchkinDrop" })
        end
      end
      if res.issue_updated then
        table.insert(changes, { "✓ Updated issue YAML & consult transcript", "MunchkinFixed" })
      end
      if #changes > 0 then
        b:blank()
        b:add({ { text = "  ┃ ", group = accent }, { text = "Recorded Updates", group = "MunchkinSection" } })
        for _, ch in ipairs(changes) do
          for _, wl in ipairs(ui.wrap_text(ch[1], bw - 4)) do
            b:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = wl, group = ch[2] } })
          end
        end
      end
    end
    b:blank()
    b:add({ { text = "  [q / <CR> / <Esc>]", group = "MunchkinMuted" }, { text = " Close", group = "MunchkinMuted" } })
    b:blank()
    S.zones = { mode = "session", status = status, editing_note = false }
    S.snapshot = nil
    return #b.lines - 1, false
  end
end

local function render()
  if not ui.valid_buf(S.buf) then
    return
  end
  local scope_hl = (S.session and S.session.scope == "issue") and "staged" or "issues"
  ui.apply_highlights(scope_hl)

  local bw = ui.valid_win(S.win) and math.max(30, vim.api.nvim_win_get_width(S.win) - 4) or 70
  local b = ui.new_builder()

  local cursor_row = 1
  local line_count = 1
  with_suppress_sync(function()
    vim.bo[S.buf].modifiable = true

    local editable
    if S.mode == "picker" then
      cursor_row, editable = render_picker(b, bw)
    else
      cursor_row, editable = render_session(b, bw)
    end

    vim.api.nvim_buf_set_lines(S.buf, 0, -1, false, b.lines)
    if S.snapshot and S.zones and S.zones.note_footer_line then
      b:flush(S.buf, NS, { suffix_from_row = S.zones.note_footer_line - 1 })
      ui.apply_box_rails(S.buf, S.zones.note_start_line, S.zones.note_end_line)
    else
      b:flush(S.buf, NS)
      ui.apply_box_rails(S.buf, nil, nil)
    end
    vim.bo[S.buf].modifiable = (editable == true)
    line_count = #b.lines
  end)

  resize_float_height(line_count)
  set_cursor_silent(math.max(1, math.min(cursor_row or 1, line_count)), 0)
  sync_poll_timer()
end

local function sync_note()
  if S.suppress_sync or not ui.valid_buf(S.buf) or not S.zones or not S.zones.editing_note or not S.snapshot then
    return
  end
  with_suppress_sync(function()
    ui.sync_editable(S.buf, NS, S.snapshot, "┌─ Clarification Note", S.note_text, function(new_text, p_len, msg_end, repaired)
      S.note_text = new_text
      S.zones.note_header_line = p_len
      S.zones.note_start_line = p_len + 1
      S.zones.note_end_line = msg_end
      S.zones.note_footer_line = msg_end + 1
      if repaired and ui.buf_win_ok(S.win, S.buf) then
        local cur = vim.api.nvim_win_get_cursor(S.win)
        pcall(vim.api.nvim_win_set_cursor, S.win, { math.max(p_len + 1, math.min(msg_end, cur[1])), cur[2] })
      end
    end)
  end)
end

local function on_cursor_moved()
  if S.suppress_sync or not ui.buf_win_ok(S.win, S.buf) or not S.zones then
    return
  end
  if S.zones.mode == "picker" then
    local row = vim.api.nvim_win_get_cursor(S.win)[1]
    local clamped = math.max(S.zones.agent_start_line, math.min(S.zones.agent_end_line, row))
    if clamped ~= row then
      set_cursor_silent(clamped, 0)
    end
  elseif S.zones.editing_note and vim.api.nvim_get_mode().mode:sub(1, 1) == "i" then
    sync_note()
    local pos = vim.api.nvim_win_get_cursor(S.win)
    local clamped = math.max(S.zones.note_start_line, math.min(S.zones.note_end_line, pos[1]))
    if clamped ~= pos[1] then
      set_cursor_silent(clamped, pos[2])
    end
  end
end

local function setup_keymaps(buf)
  ui.setup_editable_keymaps(buf, {
    can_submit_insert = function() return S.mode == "session" and S.editing_note end,
    can_edit_direct = function() return S.mode == "session" and S.editing_note end,
    jump_to_editable = function()
      if S.mode ~= "session" or not S.session or S.session.status ~= "awaiting_user" then
        return false
      end
      if not S.editing_note then
        S.editing_note = true
        S.note_text = ""
        render()
      end
      if S.zones and S.zones.note_start_line then
        set_cursor_silent(S.zones.note_start_line, 0)
        return true
      end
      return false
    end,
    on_submit = function()
      if S.mode == "session" and S.editing_note then
        sync_note()
        M.answer("note", S.note_text)
      end
    end,
  })

  ui.map_buf(buf, {
    { "n", "<Space>", function()
      if S.mode == "picker" and ui.buf_win_ok(S.win, S.buf) and S.zones then
        local idx = vim.api.nvim_win_get_cursor(S.win)[1] - S.zones.agent_start_line + 1
        if idx >= 1 and idx <= #S.sessions then
          S.selected_idx = (S.selected_idx == idx) and nil or idx
          render()
          if S.zones and S.zones.agent_start_line then
            set_cursor_silent(S.zones.agent_start_line + idx - 1, 0)
          end
        end
      end
    end },
    { "n", "<CR>", function()
      if S.mode == "picker" then
        local sess = S.selected_idx and S.sessions[S.selected_idx] or nil
        if not sess then
          ui.notify("Select an agent with <Space> before starting.", vim.log.levels.ERROR)
          return
        end
        M.start_repo(sess.agent, sess.convo_id)
      elseif S.editing_note then
        sync_note()
        M.answer("note", S.note_text)
      elseif S.session and (S.session.status == "done" or S.session.status == "aborted") then
        M.close()
      end
    end },
    { "n", "y", function()
      if S.mode == "session" and not S.editing_note and S.session and S.session.status == "awaiting_user" then
        M.answer("yes")
      end
    end },
    { "n", "n", function()
      if S.mode == "session" and not S.editing_note and S.session and S.session.status == "awaiting_user" then
        M.answer("no")
      end
    end },
    { "n", "e", function()
      if S.mode == "session" and not S.editing_note and S.session and S.session.status == "awaiting_user" then
        S.editing_note = true
        S.note_text = ""
        render()
      end
    end },
    { "n", "X", function()
      if S.mode == "session" and not S.editing_note and S.session then
        local st = S.session.status
        if st == "awaiting_user" or st == "awaiting_agent" or st == "closing" then
          M.stop(true)
        end
      end
    end },
    { "n", "R", function()
      if S.editing_note then return "R" end
      if S.mode == "session" then vim.schedule(function() M.refresh() end) end
      return ""
    end, { expr = true, nowait = false } },
    { "n", "r", function()
      if S.editing_note then return "r" end
      if S.mode == "session" then vim.schedule(function() M.refresh() end) end
      return ""
    end, { expr = true, nowait = false } },
    { "n", "q", function()
      if S.editing_note then return "q" end
      vim.schedule(function()
        if S.mode == "session" and S.session and (S.session.status == "awaiting_user" or S.session.status == "awaiting_agent") then
          M.stop(false)
        else
          M.close()
        end
      end)
      return ""
    end, { expr = true, nowait = false } },
    { "n", "<Esc>", function()
      if S.mode == "session" and S.editing_note then
        S.editing_note = false
        S.note_text = ""
        render()
      else
        M.close()
      end
    end, { nowait = false } },
  }, { nowait = true })

  vim.api.nvim_create_autocmd({ "TextChanged", "TextChangedI", "InsertLeave" }, { buffer = buf, callback = sync_note })
  vim.api.nvim_create_autocmd({ "CursorMoved", "CursorMovedI" }, { buffer = buf, callback = on_cursor_moved })
  vim.api.nvim_create_autocmd("BufWipeout", {
    buffer = buf,
    callback = function()
      if S.buf == buf then
        stop_timer("fs_timer")
        stop_timer("poll_timer")
        S.req_gen = S.req_gen + 1
        S.win, S.buf, S.zones, S.snapshot = nil, nil, nil, nil
        S.in_flight, S.editing_note = false, false
      end
    end,
  })
  ui.guard_win_chrome(buf, function() return S.win end, WIN_CHROME)
end

local function ensure_window()
  if ui.buf_win_ok(S.win, S.buf) then
    return S.buf, S.win
  end
  M.close()
  local buf = ui.create_scratch_buf("munchkin://interrogate", "munchkin-interrogate", setup_keymaps)
  if S.repo then vim.b[buf].munchkin_repo = S.repo end
  local u = vim.api.nvim_list_uis()[1]
  local cols, rows = (u and u.width) or vim.o.columns, (u and u.height) or vim.o.lines
  local width = math.min(math.min(88, math.max(60, math.floor(cols * 0.72))), math.max(44, cols - 4))
  local height = math.min(20, math.max(12, rows - 4))
  local win = vim.api.nvim_open_win(buf, true, {
    relative = "editor",
    row = math.max(1, math.floor((rows - height) / 2) - 1),
    col = math.max(0, math.floor((cols - width) / 2)),
    width = width,
    height = height,
    style = "minimal",
    border = "rounded",
    title = " Munchkin · Interrogate ",
    title_pos = "center",
  })
  S.buf, S.win = buf, win
  ui.configure_win(win, WIN_CHROME)
  return buf, win
end

local function apply_session_payload(res)
  if type(res) ~= "table" then
    return
  end
  if type(res.intent_entries) == "table" then
    index_intents(res.intent_entries)
  end
  if type(res.session) == "table" then
    S.mode = "session"
    S.session = res.session
    S.session_id = is_present(res.session.session_id) and s_str(res.session.session_id) or nil
    if res.session.status ~= "awaiting_user" then
      S.editing_note = false
      S.note_text = ""
    end
  end
end

local function dispatch_start(args)
  ensure_window()
  S.mode = "session"
  S.in_flight = true
  S.editing_note = false
  S.note_text = ""
  local repo, gen = S.repo, S.req_gen
  render()

  cli.run_async(args, function(ok, res)
    if gen == S.req_gen then
      S.in_flight = false
    end
    if gen ~= S.req_gen or repo ~= S.repo then
      return
    end
    if ok and type(res) == "table" and res.ok then
      apply_session_payload(res)
      if ui.valid_buf(S.buf) then
        render()
      end
      if res.reattached then
        ui.notify("reattached to interrogation " .. tostring(S.session_id))
      end
    else
      local err = (type(res) == "table" and res.error) or res or "failed to start interrogation"
      ui.notify(err, vim.log.levels.ERROR)
      S.session = nil
      stop_timer("poll_timer")
      M.close()
    end
  end)
end

function M.start_repo(agent, convo_id, focus_path)
  if not S.repo or not agent or not convo_id then
    return false
  end
  S.session = {
    scope = "repo",
    focus_path = is_present(focus_path) and s_str(focus_path) or nil,
    agent = s_str(agent),
    convo_id = s_str(convo_id),
    status = "awaiting_agent",
    max_questions = 20,
    questions = {},
  }
  local args = {
    "interrogate", "start", "--repo", S.repo, "--agent", s_str(agent), "--convo", s_str(convo_id),
  }
  if is_present(focus_path) and s_str(focus_path) ~= "" then
    table.insert(args, "--focus")
    table.insert(args, s_str(focus_path))
  end
  dispatch_start(args)
  return true
end

function M.answer(kind, note)
  if not S.repo or not S.session_id or not S.session or S.session.status ~= "awaiting_user" then
    return false
  end
  if S.in_flight then
    ui.notify("answer already in progress...")
    return false
  end
  local ans = tostring(kind or ""):lower()
  local clean_note = vim.trim(s_str(note))
  if ans == "note" and clean_note == "" then
    ui.notify("Clarification note must not be empty.", vim.log.levels.ERROR)
    if S.zones and S.zones.note_start_line then
      set_cursor_silent(S.zones.note_start_line, 0)
    end
    return false
  end

  local repo, gen = S.repo, S.req_gen
  S.in_flight = true
  S.editing_note = false
  S.note_text = ""
  render()

  local args = {
    "interrogate", "answer", "--repo", repo, "--session", S.session_id, "--answer", ans,
  }
  if clean_note ~= "" then
    table.insert(args, "--note=" .. clean_note)
  end
  cli.run_async(args, function(ok, res)
    if gen == S.req_gen then
      S.in_flight = false
    end
    if gen ~= S.req_gen or repo ~= S.repo then
      return
    end
    if ok and type(res) == "table" and res.ok then
      apply_session_payload(res)
    else
      local err = (type(res) == "table" and res.error) or res or "answer dispatch failed"
      ui.notify(err, vim.log.levels.ERROR)
      if M.refresh() then
        return
      end
    end
    if ui.valid_buf(S.buf) then
      render()
    end
  end)
  return true
end

function M.stop(force)
  if not S.repo or not S.session_id then
    M.close()
    return false
  end
  if S.in_flight and not force then
    ui.notify("request in progress... (press X to force abort)")
    return false
  end
  if force then
    S.req_gen = S.req_gen + 1
  end
  local repo, gen = S.repo, S.req_gen
  S.in_flight = true
  S.editing_note = false
  render()

  local args = { "interrogate", "stop", "--repo", repo, "--session", S.session_id }
  if force then
    table.insert(args, "--force")
  end
  cli.run_async(args, function(ok, res)
    if gen == S.req_gen then
      S.in_flight = false
    end
    if gen ~= S.req_gen or repo ~= S.repo then
      return
    end
    if ok and type(res) == "table" and res.ok then
      apply_session_payload(res)
    else
      local err = (type(res) == "table" and res.error) or res or "stop interrogation failed"
      ui.notify(err, vim.log.levels.ERROR)
    end
    if ui.valid_buf(S.buf) then
      render()
    end
  end)
  return true
end

function M.refresh()
  if S.in_refresh or not S.repo or not ui.valid_buf(S.buf) or S.mode ~= "session" then
    return false
  end
  S.in_refresh = true
  local args = { "interrogate", "status", "--repo", S.repo }
  if S.session_id then
    table.insert(args, "--session")
    table.insert(args, S.session_id)
  end
  local ok_call, ok, data = pcall(cli.run_sync, args)
  S.in_refresh = false
  if ok_call and ok and type(data) == "table" and data.ok then
    apply_session_payload(data)
    if not S.in_flight and vim.api.nvim_get_mode().mode:sub(1, 1) ~= "i" then
      render()
    end
    return true
  end
  return false
end

function M._on_fs_change()
  if not ui.valid_buf(S.buf) or S.mode ~= "session" or S.in_flight then
    return
  end
  stop_timer("fs_timer")
  local gen = S.req_gen
  local t = vim.uv.new_timer()
  if not t then
    return
  end
  S.fs_timer = t
  t:start(120, 0, vim.schedule_wrap(function()
    if S.fs_timer == t then
      stop_timer("fs_timer")
    end
    if gen ~= S.req_gen then
      return
    end
    if ui.valid_buf(S.buf) and not S.in_flight and not S.in_refresh and vim.api.nvim_get_mode().mode:sub(1, 1) ~= "i" and vim.fn.getcmdwintype() == "" then
      M.refresh()
    end
  end))
end

function M.close()
  stop_timer("fs_timer")
  stop_timer("poll_timer")
  S.req_gen = S.req_gen + 1
  S.editing_note, S.note_text, S.in_flight, S.in_refresh = false, "", false, false
  if ui.buf_win_ok(S.win, S.buf) then pcall(vim.api.nvim_win_close, S.win, true) end
  if ui.valid_buf(S.buf) then pcall(vim.api.nvim_buf_delete, S.buf, { force = true }) end
  S.win, S.buf, S.zones, S.snapshot = nil, nil, nil, nil
end

function M.open(issue_id, opts)
  opts = opts or {}
  local repo = (type(opts.repo) == "string" and opts.repo ~= "") and opts.repo or cli.repo_root()
  local ok_st, st_data = cli.run_sync({ "status", "--repo", repo })
  if not ok_st then ui.notify(st_data, vim.log.levels.ERROR); return nil end
  if not st_data.initialized then ui.notify("Munchkin is not initialized in " .. repo, vim.log.levels.ERROR); return nil end

  M.close()
  S.repo = repo
  S.session_id = nil
  S.session = nil
  S.intent_by_id = {}

  if issue_id ~= nil then
    local iid = tonumber(issue_id)
    if not iid then
      ui.notify("Invalid issue ID '" .. tostring(issue_id) .. "': expected integer.", vim.log.levels.ERROR)
      return nil
    end
    local ok_cur, cur_data = cli.run_sync({ "interrogate", "status", "--repo", repo, "--id", tostring(iid) })
    if ok_cur and type(cur_data) == "table" and cur_data.ok and type(cur_data.session) == "table" then
      apply_session_payload(cur_data)
      local buf, win = ensure_window()
      render()
      return buf, win
    end
    S.session = { scope = "issue", issue_id = iid, status = "awaiting_agent", max_questions = 20, questions = {} }
    dispatch_start({ "interrogate", "start", "--repo", repo, "--id", tostring(iid) })
    return S.buf, S.win
  end

  if is_present(opts.focus_path) and opts.focus_path ~= "" then
    if is_present(opts.agent) and is_present(opts.convo_id) and opts.convo_id ~= "" then
      M.start_repo(opts.agent, opts.convo_id, opts.focus_path)
      return S.buf, S.win
    end
    local sessions = s_tbl(st_data.sessions)
    if #sessions == 0 then
      ui.notify("No known agent sessions in .munchkin/.state.json yet.", vim.log.levels.ERROR)
      return nil
    end
    M.start_repo(sessions[1].agent, sessions[1].convo_id, opts.focus_path)
    return S.buf, S.win
  end

  local ok_repo, repo_data = cli.run_sync({ "interrogate", "status", "--repo", repo })
  if ok_repo and type(repo_data) == "table" and repo_data.ok and type(repo_data.repo_session) == "table" then
    apply_session_payload({ session = repo_data.repo_session, intent_entries = repo_data.intent_entries })
    local buf, win = ensure_window()
    render()
    return buf, win
  end

  local sessions = s_tbl(st_data.sessions)
  if #sessions == 0 then
    ui.notify("No known agent sessions in .munchkin/.state.json yet.", vim.log.levels.ERROR)
    return nil
  end

  S.mode = "picker"
  S.sessions = sessions
  S.selected_idx = (#sessions == 1) and 1 or nil
  local buf, win = ensure_window()
  render()
  return buf, win
end

return M
