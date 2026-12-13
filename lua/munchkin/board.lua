local cli = require("munchkin.cli")
local config = require("munchkin.config")
local windows = require("munchkin.windows")

local M = {}

local TABS = {
  { key = "issues", label = "Pending", hl = "MunchkinPending" },
  { key = "staged", label = "Staged",  hl = "MunchkinStaged"  },
  { key = "fixed",  label = "Fixed",   hl = "MunchkinFixed"   },
}

local NS_LHS = vim.api.nvim_create_namespace("MunchkinIssuesLHS")
local NS_RHS = vim.api.nvim_create_namespace("MunchkinIssuesRHS")

local S = {
  repo = nil,
  data = nil,
  tab_idx = 1,
  selected_id = nil,
  expanded_id = nil,
  lhs_cursor_kind = "issue",
  rhs_mode = "card",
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
  suppress_sync = false,
  augroup = nil,
  fs_timer = nil,
}

local function notify_info(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.INFO)
end

local function notify_warn(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.WARN)
end

local function notify_err(msg)
  vim.notify("munchkin: " .. tostring(msg), vim.log.levels.ERROR)
end

local function trim(s)
  return (tostring(s or ""):gsub("^%s+", ""):gsub("%s+$", ""))
end

local function normalize_tab(tab_or_delta)
  if type(tab_or_delta) == "number" then
    return ((S.tab_idx - 1 + tab_or_delta) % #TABS) + 1
  end
  local s = tostring(tab_or_delta or ""):lower()
  if s == "staged" then
    return 2
  elseif s == "fixed" then
    return 3
  end
  return 1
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
  vim.api.nvim_set_hl(0, "MunchkinDrop",        { fg = "#ef4444", bold = true })
  vim.api.nvim_set_hl(0, "MunchkinTabInactive", { link = "Comment" })
  vim.api.nvim_set_hl(0, "MunchkinTitle",       { link = "Title" })
  vim.api.nvim_set_hl(0, "MunchkinMuted",       { link = "Comment" })
  vim.api.nvim_set_hl(0, "MunchkinBorder",      { link = "FloatBorder" })
  vim.api.nvim_set_hl(0, "MunchkinMetaVal",     { link = "Identifier" })
  vim.api.nvim_set_hl(0, "MunchkinFile",        { link = "Directory" })
  vim.api.nvim_set_hl(0, "MunchkinBody",        { link = "Normal" })
  vim.api.nvim_set_hl(0, "MunchkinBoxDim",      { link = "Comment" })

  local active_tab = TABS[S.tab_idx] or TABS[1]
  local active_fg = pending_fg
  if active_tab.key == "staged" then
    active_fg = staged_fg
  elseif active_tab.key == "fixed" then
    active_fg = fixed_fg
  end
  vim.api.nvim_set_hl(0, "MunchkinSection",   { fg = active_fg, bold = true })
  vim.api.nvim_set_hl(0, "MunchkinBadge",     { fg = active_fg, bold = true })
  vim.api.nvim_set_hl(0, "MunchkinQueued",    { fg = cursor_fg, bold = true })
  vim.api.nvim_set_hl(0, "MunchkinTabActive", { fg = active_fg, bold = true, underline = true })
end

local function is_valid_buf(b)
  return b ~= nil and vim.api.nvim_buf_is_valid(b)
end

local function is_valid_win(w)
  return w ~= nil and vim.api.nvim_win_is_valid(w)
end

local function configure_ui_win(win, is_rhs)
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
    wo.fillchars = "eob: "
    if is_rhs then
      wo.wrap = true
      wo.linebreak = true
      wo.breakindent = true
      wo.cursorline = true
      wo.scrolloff = 3
    else
      wo.wrap = false
      wo.cursorline = false
      wo.scrolloff = 2
    end
  end)
end

local function is_our_win(win, buf)
  if not is_valid_win(win) or not is_valid_buf(buf) then
    return false
  end
  if vim.api.nvim_win_get_tabpage(win) ~= vim.api.nvim_get_current_tabpage() then
    return false
  end
  return vim.api.nvim_win_get_buf(win) == buf
end

local function delete_named_buf(name)
  for _, b in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_valid(b) and vim.api.nvim_buf_get_name(b):sub(-#name) == name then
      pcall(vim.api.nvim_buf_delete, b, { force = true })
    end
  end
end

local function issues_by_id()
  local map = {}
  for _, iss in ipairs((S.data and S.data.issues) or {}) do
    map[iss.id] = iss
  end
  return map
end

local function issues_for_tab(tab_idx)
  local key = (TABS[tab_idx] or TABS[1]).key
  local list = {}
  for _, iss in ipairs((S.data and S.data.issues) or {}) do
    if iss.bucket == key then
      table.insert(list, iss)
    end
  end
  return list
end

local function ensure_draft(iss)
  local d = S.drafts[iss.id]
  if not d then
    d = {
      primary = false,
      drop = false,
      comment = tostring(iss.staging_comments or ""),
      orig_comment = tostring(iss.staging_comments or ""),
    }
    S.drafts[iss.id] = d
  else
    d.orig_comment = tostring(iss.staging_comments or "")
  end
  return d
end

local function draft_badges(iss)
  local d = S.drafts[iss.id]
  if not d then
    return {}
  end
  local badges = {}
  if d.drop then
    table.insert(badges, "DROP")
    return badges
  end
  if d.primary then
    if iss.bucket == "issues" then
      table.insert(badges, "STAGE")
    elseif iss.bucket == "staged" then
      table.insert(badges, "APPROVE")
    else
      table.insert(badges, "RESTAGE")
    end
  end
  if trim(d.comment) ~= "" and trim(d.comment) ~= trim(d.orig_comment) then
    table.insert(badges, "+MSG")
  end
  return badges
end

local function ensure_selected_in_tab()
  local list = issues_for_tab(S.tab_idx)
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

local function rhs_card_width()
  if is_valid_win(S.rhs_win) then
    return math.max(54, math.min(84, vim.api.nvim_win_get_width(S.rhs_win) - 4))
  end
  return 70
end

local function lhs_panel_width()
  if is_valid_win(S.lhs_win) then
    return math.max(36, vim.api.nvim_win_get_width(S.lhs_win) - 2)
  end
  return 48
end

local function clip_display(str, max_w)
  local s = tostring(str or "")
  if max_w <= 0 then
    return ""
  end
  if vim.fn.strdisplaywidth(s) <= max_w then
    return s
  end
  if max_w == 1 then
    return "…"
  end
  local n = vim.fn.strchars(s)
  local acc = ""
  for i = 0, n - 1 do
    local ch = vim.fn.strcharpart(s, i, 1)
    if vim.fn.strdisplaywidth(acc .. ch .. "…") > max_w then
      break
    end
    acc = acc .. ch
  end
  return acc .. "…"
end

local function pad_display(str, target_w)
  local clipped = clip_display(str, target_w)
  local pad = math.max(0, target_w - vim.fn.strdisplaywidth(clipped))
  return clipped .. string.rep(" ", pad)
end

local function wrap_text(text, max_w)
  local width = math.max(16, max_w or 64)
  local out = {}
  local raw_lines = vim.split(tostring(text or ""), "\n", { plain = true })
  for _, raw in ipairs(raw_lines) do
    local clean = raw:gsub("%s+$", "")
    if clean == "" then
      table.insert(out, "")
    elseif vim.fn.strdisplaywidth(clean) <= width then
      table.insert(out, clean)
    else
      local indent = clean:match("^(%s*)") or ""
      local rest = clean:sub(#indent + 1)
      local bullet = rest:match("^([-*•]%s+)") or rest:match("^(%d+[.)]%s+)") or ""
      local first_prefix = indent .. bullet
      local cont_prefix = indent .. string.rep(" ", vim.fn.strdisplaywidth(bullet))
      if vim.fn.strdisplaywidth(cont_prefix) >= width - 8 then
        first_prefix = ""
        cont_prefix = "  "
      end
      local body = rest:sub(#bullet + 1)
      local cur = first_prefix
      local has_word = false
      for w in body:gmatch("%S+") do
        has_word = true
        local candidate = (cur == first_prefix or cur == cont_prefix or cur == "") and (cur .. w) or (cur .. " " .. w)
        if vim.fn.strdisplaywidth(candidate) <= width then
          cur = candidate
        else
          if cur ~= "" and cur ~= first_prefix and cur ~= cont_prefix then
            table.insert(out, cur)
            cur = cont_prefix
          end
          if vim.fn.strdisplaywidth(cur .. w) <= width then
            cur = cur .. w
          else
            -- Hard-break tokens wider than available width (e.g. long URLs/paths).
            local n = vim.fn.strchars(w)
            for i = 0, n - 1 do
              local ch = vim.fn.strcharpart(w, i, 1)
              if vim.fn.strdisplaywidth(cur .. ch) > width and cur ~= "" and cur ~= cont_prefix then
                table.insert(out, cur)
                cur = cont_prefix .. ch
              else
                cur = cur .. ch
              end
            end
          end
        end
      end
      if has_word and cur ~= "" then
        table.insert(out, cur)
      elseif not has_word then
        table.insert(out, clip_display(clean, width))
      end
    end
  end
  return out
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

local function queued_count()
  local by_id = issues_by_id()
  local count = 0
  for iid, d in pairs(S.drafts) do
    local iss = by_id[iid]
    if iss then
      if d.drop or d.primary or (iss.bucket == "staged" and trim(d.comment) ~= "" and trim(d.comment) ~= trim(d.orig_comment)) then
        count = count + 1
      end
    end
  end
  return count
end

local function reapply_rhs_highlights()
  if not is_valid_buf(S.rhs_buf) or not S.rhs_snapshot then
    return
  end
  vim.api.nvim_buf_clear_namespace(S.rhs_buf, NS_RHS, 0, -1)
  for _, item in ipairs(S.rhs_snapshot.hl_prefix or {}) do
    pcall(
      vim.api.nvim_buf_add_highlight,
      S.rhs_buf,
      NS_RHS,
      item.group,
      item.row,
      item.col_start or 0,
      item.col_end or -1
    )
  end
  local z = S.rhs_zones
  if z then
    if z.mode == "history" then
      pcall(vim.api.nvim_buf_add_highlight, S.rhs_buf, NS_RHS, "MunchkinBorder", z.input_footer_line - 1, 0, -1)
    else
      pcall(vim.api.nvim_buf_add_highlight, S.rhs_buf, NS_RHS, "MunchkinBorder", z.comment_footer_line - 1, 0, -1)
      local drow = z.drop_line - 1
      if S.rhs_snapshot.drop_hl then
        pcall(vim.api.nvim_buf_add_highlight, S.rhs_buf, NS_RHS, "MunchkinDrop", drow, 0, -1)
      else
        pcall(vim.api.nvim_buf_add_highlight, S.rhs_buf, NS_RHS, "MunchkinBoxDim", drow, 2, 5)
        pcall(vim.api.nvim_buf_add_highlight, S.rhs_buf, NS_RHS, "MunchkinBody", drow, 5, 16)
        pcall(vim.api.nvim_buf_add_highlight, S.rhs_buf, NS_RHS, "MunchkinMuted", drow, 16, -1)
      end
    end
  end
end

local function append_card_section(lines, hl_prefix, tab_hl, heading, text, max_w)
  table.insert(lines, "")
  push_segments(lines, hl_prefix, {
    { text = "  ┃ ", group = tab_hl },
    { text = heading, group = "MunchkinSection" },
  })
  local s = trim(text)
  if s == "" then
    push_segments(lines, hl_prefix, {
      { text = "  │ ", group = "MunchkinBorder" },
      { text = "(none)", group = "MunchkinMuted" },
    })
    return
  end
  for _, wline in ipairs(wrap_text(s, max_w)) do
    push_segments(lines, hl_prefix, {
      { text = "  │ ", group = "MunchkinBorder" },
      { text = wline, group = "MunchkinBody" },
    })
  end
end

local function render_rhs_history(iss, opts)
  local keep_cursor = opts and opts.keep_cursor
  local prev_row = nil
  if keep_cursor and S.rhs_last_zone == 1 and is_our_win(S.rhs_win, S.rhs_buf) then
    prev_row = vim.api.nvim_win_get_cursor(S.rhs_win)[1]
  end
  local card_w = rhs_card_width()
  local inner_w = card_w - 4
  local lines = {}
  local hl_prefix = {}

  local bucket_label = (iss.bucket == "issues" and "pending") or iss.bucket
  local tab_hl = (iss.bucket == "issues" and "MunchkinPending")
    or (iss.bucket == "staged" and "MunchkinStaged")
    or "MunchkinFixed"
  local tab_hl_bold = tab_hl .. "Bold"

  local border_h = string.rep("─", card_w - 2)
  local pill = "● " .. bucket_label:upper()
  local id_str = string.format("#%d  ", iss.id)
  local mode_tag = "[Convo History]  "
  local prefix_w = vim.fn.strdisplaywidth(pill) + 2 + #id_str + #mode_tag
  local title_w = math.max(12, inner_w - prefix_w)
  local title_text = trim(iss.title or "") ~= "" and trim(iss.title) or "(untitled)"
  local title_part = pad_display(title_text, title_w)
  local extra = math.max(0, inner_w - prefix_w - vim.fn.strdisplaywidth(title_part))

  table.insert(lines, "")
  push_segments(lines, hl_prefix, { { text = "  ╭" .. border_h .. "╮", group = "MunchkinBorder" } })
  push_segments(lines, hl_prefix, {
    { text = "  │ ", group = "MunchkinBorder" },
    { text = pill, group = tab_hl_bold },
    { text = "  ", group = nil },
    { text = id_str, group = "MunchkinMuted" },
    { text = mode_tag, group = "MunchkinQueued" },
    { text = title_part .. string.rep(" ", extra), group = "MunchkinTitle" },
    { text = " │", group = "MunchkinBorder" },
  })
  local meta_label = "Owner: "
  local meta_info = tostring(iss.agent) .. "/" .. tostring(iss.convo_id):sub(1, 8) .. "  ·  Tab scroll/input · i type · <CR> send"
  local meta_val = clip_display(meta_info, math.max(12, inner_w - #meta_label))
  local meta_pad = string.rep(" ", math.max(0, inner_w - #meta_label - vim.fn.strdisplaywidth(meta_val)))
  push_segments(lines, hl_prefix, {
    { text = "  │ ", group = "MunchkinBorder" },
    { text = meta_label, group = "MunchkinMuted" },
    { text = meta_val .. meta_pad, group = "MunchkinMetaVal" },
    { text = " │", group = "MunchkinBorder" },
  })
  push_segments(lines, hl_prefix, { { text = "  ╰" .. border_h .. "╯", group = "MunchkinBorder" } })

  local history = iss.history or {}
  local history_start_line = #lines + 1
  if #history == 0 then
    table.insert(lines, "")
    push_segments(lines, hl_prefix, {
      { text = "  │ ", group = "MunchkinBorder" },
      { text = string.format("No messages for Issue #%d yet. Type below to start a thread.", iss.id), group = "MunchkinMuted" },
    })
  else
    local body_w = card_w - 4
    for _, msg in ipairs(history) do
      table.insert(lines, "")
      local is_user = (msg.role == "user") or (tostring(msg.speaker or "") == "user")
      local spk_label = is_user and "You" or tostring(msg.speaker or iss.agent)
      local spk_hl = is_user and "MunchkinCursor" or tab_hl_bold
      local bar_hl = is_user and "MunchkinCursor" or tab_hl
      local ts = trim(msg.timestamp or "")
      local segs = {
        { text = "  ┃ ", group = bar_hl },
        { text = spk_label, group = spk_hl },
      }
      if ts ~= "" then
        table.insert(segs, { text = "  " .. ts, group = "MunchkinMuted" })
      end
      push_segments(lines, hl_prefix, segs)
      for _, wline in ipairs(wrap_text(tostring(msg.body or ""), body_w)) do
        push_segments(lines, hl_prefix, {
          { text = "  │ ", group = "MunchkinBorder" },
          { text = wline, group = "MunchkinBody" },
        })
      end
    end
  end
  local history_end_line = #lines

  table.insert(lines, "")
  local ihdr_prefix = string.format("┌─ Message #%d", iss.id)
  local ihdr_mid = " (i edit · <CR> send · <C-j> newline · Tab history) "
  local ihdr_trail = string.rep("─", math.max(4, card_w - vim.fn.strdisplaywidth(ihdr_prefix .. ihdr_mid)))
  local input_header_line = push_segments(lines, hl_prefix, {
    { text = "  ┌─ ", group = "MunchkinBorder" },
    { text = string.format("Message #%d", iss.id), group = "MunchkinSection" },
    { text = ihdr_mid, group = "MunchkinMuted" },
    { text = ihdr_trail, group = "MunchkinBorder" },
  })

  local prefix = {}
  for i = 1, input_header_line do
    prefix[i] = lines[i]
  end

  local draft_txt = tostring(S.chat_drafts[iss.id] or "")
  local input_lines = vim.split(draft_txt, "\n", { plain = true })
  if #input_lines == 0 then
    input_lines = { "" }
  end
  local input_start_line = #lines + 1
  for _, il in ipairs(input_lines) do
    table.insert(lines, il)
  end
  local input_end_line = #lines

  table.insert(lines, "  └" .. string.rep("─", card_w - 1))
  local input_footer_line = #lines
  table.insert(lines, "")

  local suffix = {}
  for i = input_footer_line, #lines do
    table.insert(suffix, lines[i])
  end

  vim.api.nvim_buf_set_lines(S.rhs_buf, 0, -1, false, lines)

  S.rhs_zones = {
    mode = "history",
    issue_id = iss.id,
    history_start_line = history_start_line,
    history_end_line = history_end_line,
    input_header_line = input_header_line,
    input_start_line = input_start_line,
    input_end_line = input_end_line,
    input_footer_line = input_footer_line,
  }
  S.rhs_snapshot = {
    mode = "history",
    prefix = prefix,
    suffix = suffix,
    hl_prefix = hl_prefix,
  }
  reapply_rhs_highlights()

  if keep_cursor and prev_row then
    vim.bo[S.rhs_buf].modifiable = false
    S.rhs_last_zone = 1
    if is_our_win(S.rhs_win, S.rhs_buf) then
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { math.max(1, math.min(#lines, prev_row)), 0 })
    end
  else
    vim.bo[S.rhs_buf].modifiable = true
    S.rhs_last_zone = 2
    if is_our_win(S.rhs_win, S.rhs_buf) then
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { input_start_line, 0 })
    end
  end
  S.suppress_sync = false
end

local function render_rhs(opts)
  if not is_valid_buf(S.rhs_buf) then
    return
  end
  apply_highlights()

  local card_w = rhs_card_width()
  local inner_w = card_w - 4
  local iss = S.selected_id and issues_by_id()[S.selected_id] or nil
  local lines = {}
  local hl_prefix = {}

  S.suppress_sync = true
  vim.bo[S.rhs_buf].modifiable = true

  if not iss then
    local tab_label = (TABS[S.tab_idx] or TABS[1]).label
    local border_h = string.rep("─", card_w - 2)
    table.insert(lines, "")
    push_segments(lines, hl_prefix, { { text = "  ╭" .. border_h .. "╮", group = "MunchkinBorder" } })
    push_segments(lines, hl_prefix, {
      { text = "  │ ", group = "MunchkinBorder" },
      { text = pad_display("○ No issues in " .. tab_label .. " column", inner_w), group = "MunchkinMuted" },
      { text = " │", group = "MunchkinBorder" },
    })
    push_segments(lines, hl_prefix, {
      { text = "  │ ", group = "MunchkinBorder" },
      { text = pad_display("Use ← / → in the left pane to switch columns.", inner_w), group = "MunchkinMuted" },
      { text = " │", group = "MunchkinBorder" },
    })
    push_segments(lines, hl_prefix, { { text = "  ╰" .. border_h .. "╯", group = "MunchkinBorder" } })

    vim.api.nvim_buf_set_lines(S.rhs_buf, 0, -1, false, lines)
    vim.api.nvim_buf_clear_namespace(S.rhs_buf, NS_RHS, 0, -1)
    for _, item in ipairs(hl_prefix) do
      pcall(vim.api.nvim_buf_add_highlight, S.rhs_buf, NS_RHS, item.group, item.row, item.col_start or 0, item.col_end or -1)
    end
    vim.bo[S.rhs_buf].modifiable = false
    S.rhs_zones = nil
    S.rhs_snapshot = nil
    S.suppress_sync = false
    return
  end

  if S.rhs_mode == "history" then
    render_rhs_history(iss, opts)
    return
  end

  local d = ensure_draft(iss)
  local bucket_label = (iss.bucket == "issues" and "pending") or iss.bucket
  local tab_hl = (iss.bucket == "issues" and "MunchkinPending")
    or (iss.bucket == "staged" and "MunchkinStaged")
    or "MunchkinFixed"
  local tab_hl_bold = tab_hl .. "Bold"

  local border_h = string.rep("─", card_w - 2)
  local pill = "● " .. bucket_label:upper()
  local id_str = string.format("#%d  ", iss.id)
  local prefix_w = vim.fn.strdisplaywidth(pill) + 2 + #id_str
  local title_w = math.max(16, inner_w - prefix_w)
  local title_lines = wrap_text(trim(iss.title or "") ~= "" and trim(iss.title) or "(untitled)", title_w)
  if #title_lines == 0 then
    title_lines = { "(untitled)" }
  end

  table.insert(lines, "")
  push_segments(lines, hl_prefix, { { text = "  ╭" .. border_h .. "╮", group = "MunchkinBorder" } })
  for idx, tline in ipairs(title_lines) do
    local body_part = pad_display(tline, title_w)
    if idx == 1 then
      local extra = math.max(0, inner_w - prefix_w - vim.fn.strdisplaywidth(body_part))
      push_segments(lines, hl_prefix, {
        { text = "  │ ", group = "MunchkinBorder" },
        { text = pill, group = tab_hl_bold },
        { text = "  ", group = nil },
        { text = id_str, group = "MunchkinMuted" },
        { text = body_part .. string.rep(" ", extra), group = "MunchkinTitle" },
        { text = " │", group = "MunchkinBorder" },
      })
    else
      local indent = string.rep(" ", prefix_w)
      local extra = math.max(0, inner_w - prefix_w - vim.fn.strdisplaywidth(body_part))
      push_segments(lines, hl_prefix, {
        { text = "  │ ", group = "MunchkinBorder" },
        { text = indent .. body_part .. string.rep(" ", extra), group = "MunchkinTitle" },
        { text = " │", group = "MunchkinBorder" },
      })
    end
  end

  local owner_label = "Owner: "
  local owner_val = clip_display(tostring(iss.agent) .. "/" .. tostring(iss.convo_id), math.max(12, inner_w - #owner_label))
  local owner_pad = string.rep(" ", math.max(0, inner_w - #owner_label - vim.fn.strdisplaywidth(owner_val)))
  push_segments(lines, hl_prefix, {
    { text = "  │ ", group = "MunchkinBorder" },
    { text = owner_label, group = "MunchkinMuted" },
    { text = owner_val .. owner_pad, group = "MunchkinMetaVal" },
    { text = " │", group = "MunchkinBorder" },
  })

  if iss.ownership_history and #iss.ownership_history > 0 then
    local hist = {}
    for _, hitem in ipairs(iss.ownership_history) do
      table.insert(hist, tostring(hitem.agent) .. "/" .. tostring(hitem.convo_id):sub(1, 8))
    end
    local hist_label = "History: "
    local hist_val = clip_display(table.concat(hist, " → "), math.max(12, inner_w - #hist_label))
    local hist_pad = string.rep(" ", math.max(0, inner_w - #hist_label - vim.fn.strdisplaywidth(hist_val)))
    push_segments(lines, hl_prefix, {
      { text = "  │ ", group = "MunchkinBorder" },
      { text = hist_label, group = "MunchkinMuted" },
      { text = hist_val .. hist_pad, group = "MunchkinMetaVal" },
      { text = " │", group = "MunchkinBorder" },
    })
  end

  push_segments(lines, hl_prefix, { { text = "  ╰" .. border_h .. "╯", group = "MunchkinBorder" } })

  local body_w = card_w - 4
  append_card_section(lines, hl_prefix, tab_hl, "Issue Summary", iss.issue_summary, body_w)
  append_card_section(lines, hl_prefix, tab_hl, "Proposed Fix", iss.proposed_fix, body_w)
  if trim(iss.staging) ~= "" then
    append_card_section(lines, hl_prefix, tab_hl, "Staging Summary", iss.staging, body_w)
  end

  if iss.files_touched and #iss.files_touched > 0 then
    table.insert(lines, "")
    push_segments(lines, hl_prefix, {
      { text = "  ┃ ", group = tab_hl },
      { text = "Files Touched", group = "MunchkinSection" },
    })
    for _, fp in ipairs(iss.files_touched) do
      push_segments(lines, hl_prefix, {
        { text = "  │ ", group = "MunchkinBorder" },
        { text = "• ", group = tab_hl },
        { text = tostring(fp), group = "MunchkinFile" },
      })
    end
  end

  table.insert(lines, "")
  local act_trail = string.rep("─", math.max(4, card_w - vim.fn.strdisplaywidth("── Actions ")))
  push_segments(lines, hl_prefix, {
    { text = "  ── ", group = "MunchkinBorder" },
    { text = "Actions", group = "MunchkinSection" },
    { text = " " .. act_trail, group = "MunchkinBorder" },
  })
  push_segments(lines, hl_prefix, {
    { text = "  ↑/↓ cycle · Space toggle · i comment · c submit · Tab LHS", group = "MunchkinMuted" },
  })
  table.insert(lines, "")

  local primary_label = (iss.bucket == "issues" and "Stage")
    or (iss.bucket == "staged" and "Approve")
    or "Re-stage"
  local primary_line
  if d.primary then
    primary_line = push_segments(lines, hl_prefix, {
      { text = string.format("  [x] %s   ● queued", primary_label), group = tab_hl_bold },
    })
  else
    primary_line = push_segments(lines, hl_prefix, {
      { text = "  [ ]", group = "MunchkinBoxDim" },
      { text = " " .. primary_label, group = "MunchkinBody" },
    })
  end
  table.insert(lines, "")

  local chdr_mid = " (i edit · <CR> send · <C-j> newline · c batch) "
  local chdr_trail = string.rep("─", math.max(4, card_w - vim.fn.strdisplaywidth("┌─ Comments" .. chdr_mid)))
  local comment_header_line = push_segments(lines, hl_prefix, {
    { text = "  ┌─ ", group = "MunchkinBorder" },
    { text = "Comments", group = "MunchkinSection" },
    { text = chdr_mid, group = "MunchkinMuted" },
    { text = chdr_trail, group = "MunchkinBorder" },
  })

  local prefix = {}
  for i = 1, comment_header_line do
    prefix[i] = lines[i]
  end

  local c_lines = vim.split(tostring(d.comment or ""), "\n", { plain = true })
  if #c_lines == 0 then
    c_lines = { "" }
  end
  local comment_start_line = #lines + 1
  for _, cl in ipairs(c_lines) do
    table.insert(lines, cl)
  end
  local comment_end_line = #lines

  table.insert(lines, "  └" .. string.rep("─", card_w - 1))
  local comment_footer_line = #lines
  table.insert(lines, "")

  local drop_txt = d.drop
    and "  [x] Drop issue   ● queued"
    or "  [ ] Drop issue   (deletes file; ignores comments)"
  table.insert(lines, drop_txt)
  local drop_line = #lines
  table.insert(lines, "")

  local suffix = {}
  for i = comment_footer_line, #lines do
    table.insert(suffix, lines[i])
  end

  vim.api.nvim_buf_set_lines(S.rhs_buf, 0, -1, false, lines)

  S.rhs_zones = {
    issue_id = iss.id,
    primary_line = primary_line,
    comment_header_line = comment_header_line,
    comment_start_line = comment_start_line,
    comment_end_line = comment_end_line,
    comment_footer_line = comment_footer_line,
    drop_line = drop_line,
  }
  S.rhs_snapshot = {
    prefix = prefix,
    suffix = suffix,
    hl_prefix = hl_prefix,
    drop_hl = d.drop,
    drop_offset = drop_line - comment_footer_line,
  }
  reapply_rhs_highlights()

  local target_zone = S.rhs_last_zone or 1
  local target_row = primary_line
  if target_zone == 2 then
    target_row = comment_start_line
  elseif target_zone == 3 then
    target_row = drop_line
  end
  S.rhs_last_zone = target_zone
  vim.bo[S.rhs_buf].modifiable = (target_zone == 2)

  if is_our_win(S.rhs_win, S.rhs_buf) then
    pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { target_row, 0 })
  end
  S.suppress_sync = false
end

local function render_lhs()
  if not is_valid_buf(S.lhs_buf) or not S.data then
    return
  end
  apply_highlights()
  ensure_selected_in_tab()

  local counts = {
    issues = #issues_for_tab(1),
    staged = #issues_for_tab(2),
    fixed = #issues_for_tab(3),
  }

  local lines = {}
  local hl_calls = {}

  local tab_segs = { { text = " ", group = nil } }
  for idx, t in ipairs(TABS) do
    local txt = string.format("%s (%d)", t.label, counts[t.key] or 0)
    if idx == S.tab_idx then
      txt = "[" .. txt .. "]"
    end
    table.insert(tab_segs, {
      text = txt,
      group = (idx == S.tab_idx) and "MunchkinTabActive" or "MunchkinTabInactive",
    })
    if idx < #TABS then
      table.insert(tab_segs, { text = "   ", group = nil })
    end
  end
  local qcount = queued_count()
  if qcount > 0 then
    table.insert(tab_segs, { text = "   ● " .. tostring(qcount) .. " queued", group = "MunchkinQueued" })
  end
  push_segments(lines, hl_calls, tab_segs)

  push_segments(lines, hl_calls, {
    { text = " ←/→ col · Space menu · <CR> open · c submit · d diff · R refresh · q quit", group = "MunchkinMuted" },
  })
  push_segments(lines, hl_calls, {
    { text = " " .. string.rep("─", lhs_panel_width()), group = "MunchkinBorder" },
  })

  local items = issues_for_tab(S.tab_idx)
  local tab_hl = (TABS[S.tab_idx] or TABS[1]).hl
  local tab_hl_bold = tab_hl .. "Bold"
  S.line_map = {}
  S.first_row = nil
  S.last_row = nil
  local sel_row = nil

  if #items == 0 then
    push_segments(lines, hl_calls, {
      { text = string.format("  ○ No %s issues", (TABS[S.tab_idx] or TABS[1]).label:lower()), group = "MunchkinMuted" },
    })
  else
    for _, iss in ipairs(items) do
      local is_sel = (iss.id == S.selected_id)
      local is_expanded = (S.expanded_id == iss.id)
      if is_sel and not is_expanded then
        S.lhs_cursor_kind = "issue"
      end
      local is_issue_cursor = is_sel and (S.lhs_cursor_kind == "issue")
      local prefix = is_sel and "▸ " or "  "
      local badges = draft_badges(iss)
      local base_str = string.format(
        "%s#%-3d (%s/%s) %s",
        prefix,
        iss.id,
        tostring(iss.agent),
        tostring(iss.convo_id):sub(1, 8),
        tostring(iss.title or "")
      )
      local badge_str = (#badges > 0) and (" [" .. table.concat(badges, " ") .. "]") or ""
      local line_str = base_str .. badge_str
      table.insert(lines, line_str)
      local r = #lines
      S.line_map[r] = { kind = "issue", issue = iss }
      if not S.first_row then
        S.first_row = r
      end
      S.last_row = r
      if is_issue_cursor then
        sel_row = r
      end
      local base_row_hl = is_issue_cursor and "MunchkinCursor" or (is_sel and tab_hl_bold or tab_hl)
      table.insert(hl_calls, { row = r - 1, col_start = 0, col_end = -1, group = base_row_hl })
      if #badges > 0 then
        local d = S.drafts[iss.id]
        if d and d.drop then
          table.insert(hl_calls, { row = r - 1, col_start = #base_str, col_end = -1, group = "MunchkinDrop" })
        elseif not is_issue_cursor then
          table.insert(hl_calls, { row = r - 1, col_start = #base_str, col_end = -1, group = "MunchkinBadge" })
        end
      end

      if is_expanded then
        local d = ensure_draft(iss)
        local primary_label = (iss.bucket == "issues" and "Stage")
          or (iss.bucket == "staged" and "Approve")
          or "Re-stage"
        local primary_box = d.primary and "[x]" or "[ ]"
        local cur_toggle = is_sel and (S.lhs_cursor_kind == "toggle_primary")
        local r1
        if cur_toggle then
          r1 = push_segments(lines, hl_calls, {
            { text = string.format("    ├─ %s %s", primary_box, primary_label), group = "MunchkinCursor" },
          })
          sel_row = r1
        else
          r1 = push_segments(lines, hl_calls, {
            { text = "    ├─ ", group = "MunchkinBorder" },
            { text = primary_box, group = d.primary and tab_hl_bold or "MunchkinBoxDim" },
            { text = " " .. primary_label, group = d.primary and tab_hl_bold or "MunchkinMuted" },
          })
        end
        S.line_map[r1] = { kind = "toggle_primary", issue = iss }
        S.last_row = r1

        local h_count = #(iss.history or {})
        local hist_label = string.format("Convo history (%d)", h_count)
        local cur_hist = is_sel and (S.lhs_cursor_kind == "open_history")
        local r2
        if cur_hist then
          r2 = push_segments(lines, hl_calls, {
            { text = "    └─ " .. hist_label, group = "MunchkinCursor" },
          })
          sel_row = r2
        else
          r2 = push_segments(lines, hl_calls, {
            { text = "    └─ ", group = "MunchkinBorder" },
            { text = hist_label, group = (S.rhs_mode == "history" and is_sel) and tab_hl_bold or "MunchkinBody" },
          })
        end
        S.line_map[r2] = { kind = "open_history", issue = iss }
        S.last_row = r2
      end
    end
  end

  S.suppress_sync = true
  vim.bo[S.lhs_buf].modifiable = true
  vim.api.nvim_buf_set_lines(S.lhs_buf, 0, -1, false, lines)
  vim.bo[S.lhs_buf].modifiable = false

  vim.api.nvim_buf_clear_namespace(S.lhs_buf, NS_LHS, 0, -1)
  for _, hitem in ipairs(hl_calls) do
    pcall(
      vim.api.nvim_buf_add_highlight,
      S.lhs_buf,
      NS_LHS,
      hitem.group,
      hitem.row,
      hitem.col_start or 0,
      hitem.col_end or -1
    )
  end

  if is_our_win(S.lhs_win, S.lhs_buf) then
    local r = sel_row or 4
    r = math.max(1, math.min(r, #lines))
    pcall(vim.api.nvim_win_set_cursor, S.lhs_win, { r, 0 })
  end
  S.suppress_sync = false
end

local create_lhs_buf
local create_rhs_buf

local function ensure_rhs_open(focus_after)
  if is_our_win(S.rhs_win, S.rhs_buf) then
    if focus_after then
      vim.api.nvim_set_current_win(S.rhs_win)
    end
    return S.rhs_win
  end
  if not is_valid_buf(S.rhs_buf) then
    S.rhs_buf = create_rhs_buf()
  end

  local anchor = is_our_win(S.lhs_win, S.lhs_buf) and S.lhs_win or vim.api.nvim_get_current_win()
  vim.api.nvim_set_current_win(anchor)
  local prev_sr = vim.o.splitright
  vim.o.splitright = true
  vim.cmd("rightbelow vsplit")
  vim.o.splitright = prev_sr

  S.rhs_win = vim.api.nvim_get_current_win()
  S.rhs_owned = true
  vim.api.nvim_win_set_buf(S.rhs_win, S.rhs_buf)
  configure_ui_win(S.rhs_win, true)
  if not focus_after and is_our_win(S.lhs_win, S.lhs_buf) then
    vim.api.nvim_set_current_win(S.lhs_win)
  end
  return S.rhs_win
end

local function ensure_lhs_open(focus_after)
  if is_our_win(S.lhs_win, S.lhs_buf) then
    configure_ui_win(S.lhs_win, false)
    if focus_after then
      vim.api.nvim_set_current_win(S.lhs_win)
    end
    return S.lhs_win
  end
  if not is_valid_buf(S.lhs_buf) then
    S.lhs_buf = create_lhs_buf()
  end
  if is_our_win(S.rhs_win, S.rhs_buf) then
    vim.api.nvim_set_current_win(S.rhs_win)
  end
  S.lhs_win = windows.open_lhs_vsplit(S.lhs_buf)
  configure_ui_win(S.lhs_win, false)
  if focus_after and is_our_win(S.lhs_win, S.lhs_buf) then
    vim.api.nvim_set_current_win(S.lhs_win)
  end
  return S.lhs_win
end

local function sync_comment_from_rhs()
  if S.suppress_sync or not is_valid_buf(S.rhs_buf) or not S.rhs_zones or not S.rhs_snapshot then
    return
  end

  local lines = vim.api.nvim_buf_get_lines(S.rhs_buf, 0, -1, false)
  local snap = S.rhs_snapshot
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

  local iss = S.selected_id and issues_by_id()[S.selected_id] or nil
  local is_hist = (S.rhs_zones.mode == "history")
  local comment_lines = {}

  if prefix_ok and suffix_ok then
    for i = p_len + 1, #lines - s_len do
      table.insert(comment_lines, lines[i])
    end
    if iss then
      if is_hist then
        S.chat_drafts[iss.id] = table.concat(comment_lines, "\n")
      else
        ensure_draft(iss).comment = table.concat(comment_lines, "\n")
      end
    end
    if is_hist then
      S.rhs_zones.input_header_line = p_len
      S.rhs_zones.input_start_line = p_len + 1
      S.rhs_zones.input_end_line = #lines - s_len
      S.rhs_zones.input_footer_line = #lines - s_len + 1
    else
      S.rhs_zones.comment_header_line = p_len
      S.rhs_zones.comment_start_line = p_len + 1
      S.rhs_zones.comment_end_line = #lines - s_len
      S.rhs_zones.comment_footer_line = #lines - s_len + 1
      S.rhs_zones.drop_line = S.rhs_zones.comment_footer_line + (snap.drop_offset or 1)
    end
    reapply_rhs_highlights()
  else
    -- Immutable header/rails were tampered with: recover editable box and restore RHS cleanly.
    local needle = is_hist and "┌─ Message #" or "┌─ Comments"
    local h_idx, f_idx = nil, nil
    for i, ln in ipairs(lines) do
      if not h_idx and ln:find(needle, 1, true) then
        h_idx = i
      elseif h_idx and ln:find("└─", 1, true) then
        f_idx = i
        break
      end
    end
    if h_idx and f_idx then
      if f_idx > h_idx + 1 then
        for i = h_idx + 1, f_idx - 1 do
          table.insert(comment_lines, lines[i])
        end
      else
        comment_lines = { "" }
      end
      if iss then
        if is_hist then
          S.chat_drafts[iss.id] = table.concat(comment_lines, "\n")
        else
          ensure_draft(iss).comment = table.concat(comment_lines, "\n")
        end
      end
    else
      local fallback = is_hist and (iss and S.chat_drafts[iss.id] or "") or (iss and ensure_draft(iss).comment or "")
      comment_lines = vim.split(fallback, "\n", { plain = true })
      if #comment_lines == 0 then
        comment_lines = { "" }
      end
    end

    local rebuilt = {}
    for _, ln in ipairs(snap.prefix) do
      table.insert(rebuilt, ln)
    end
    for _, ln in ipairs(comment_lines) do
      table.insert(rebuilt, ln)
    end
    for _, ln in ipairs(snap.suffix) do
      table.insert(rebuilt, ln)
    end

    S.suppress_sync = true
    local was_mod = vim.bo[S.rhs_buf].modifiable
    vim.bo[S.rhs_buf].modifiable = true
    vim.api.nvim_buf_set_lines(S.rhs_buf, 0, -1, false, rebuilt)
    vim.bo[S.rhs_buf].modifiable = was_mod

    if is_hist then
      S.rhs_zones.input_header_line = p_len
      S.rhs_zones.input_start_line = p_len + 1
      S.rhs_zones.input_end_line = p_len + #comment_lines
      S.rhs_zones.input_footer_line = p_len + #comment_lines + 1
    else
      S.rhs_zones.comment_header_line = p_len
      S.rhs_zones.comment_start_line = p_len + 1
      S.rhs_zones.comment_end_line = p_len + #comment_lines
      S.rhs_zones.comment_footer_line = p_len + #comment_lines + 1
      S.rhs_zones.drop_line = S.rhs_zones.comment_footer_line + (snap.drop_offset or 1)
    end
    reapply_rhs_highlights()

    if is_our_win(S.rhs_win, S.rhs_buf) then
      local lo = is_hist and S.rhs_zones.input_start_line or S.rhs_zones.comment_start_line
      local hi = is_hist and S.rhs_zones.input_end_line or S.rhs_zones.comment_end_line
      local cur = vim.api.nvim_win_get_cursor(S.rhs_win)
      local clamped = math.max(lo, math.min(hi, cur[1]))
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { clamped, cur[2] })
    end
    S.suppress_sync = false
  end

  if not is_hist and S.rhs_last_zone == 2 and is_valid_buf(S.lhs_buf) then
    render_lhs()
  end
end

local function on_lhs_cursor_moved()
  if S.suppress_sync or not is_our_win(S.lhs_win, S.lhs_buf) then
    return
  end
  local rhs_missing = not is_our_win(S.rhs_win, S.rhs_buf)
  if not S.first_row or not S.last_row then
    if rhs_missing then
      ensure_rhs_open(false)
      render_rhs()
    end
    return
  end

  local row = vim.api.nvim_win_get_cursor(S.lhs_win)[1]
  local clamped = math.max(S.first_row, math.min(S.last_row, row))
  local entry = S.line_map[clamped]
  if not entry or not entry.issue then
    return
  end
  if clamped ~= row then
    S.suppress_sync = true
    pcall(vim.api.nvim_win_set_cursor, S.lhs_win, { clamped, 0 })
    S.suppress_sync = false
  end

  local iss = entry.issue
  local prev_kind = S.lhs_cursor_kind
  if iss.id ~= S.selected_id then
    S.selected_id = iss.id
    S.expanded_id = nil
    S.lhs_cursor_kind = "issue"
    S.rhs_mode = "card"
    S.rhs_last_zone = 1
    if rhs_missing then
      ensure_rhs_open(false)
    end
    render_lhs()
    render_rhs()
  elseif entry.kind ~= prev_kind then
    S.lhs_cursor_kind = entry.kind
    if rhs_missing then
      ensure_rhs_open(false)
      render_rhs()
    end
    render_lhs()
  elseif rhs_missing then
    ensure_rhs_open(false)
    render_rhs()
  end
end

local function on_rhs_cursor_moved()
  if S.suppress_sync or not is_our_win(S.rhs_win, S.rhs_buf) then
    return
  end
  local z = S.rhs_zones
  if not z then
    vim.bo[S.rhs_buf].modifiable = false
    return
  end

  local mode = vim.api.nvim_get_mode().mode
  if z.mode == "history" then
    if mode:sub(1, 1) == "i" then
      sync_comment_from_rhs()
      z = S.rhs_zones
      if not z or z.mode ~= "history" then
        return
      end
      local pos = vim.api.nvim_win_get_cursor(S.rhs_win)
      local clamped = math.max(z.input_start_line, math.min(z.input_end_line, pos[1]))
      S.rhs_last_zone = 2
      vim.bo[S.rhs_buf].modifiable = true
      if clamped ~= pos[1] then
        S.suppress_sync = true
        pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { clamped, pos[2] })
        S.suppress_sync = false
      end
      return
    end
    local row = vim.api.nvim_win_get_cursor(S.rhs_win)[1]
    local target_zone, target_row = 1, row
    if row > z.input_end_line then
      target_zone, target_row = 2, z.input_end_line
    elseif row == z.input_header_line then
      if S.rhs_last_zone == 1 then
        target_zone, target_row = 2, z.input_start_line
      else
        target_zone, target_row = 1, z.history_end_line
      end
    elseif row >= z.input_start_line and row <= z.input_end_line then
      target_zone, target_row = 2, row
    else
      target_zone, target_row = 1, row
    end
    S.rhs_last_zone = target_zone
    vim.bo[S.rhs_buf].modifiable = (target_zone == 2)
    if target_row ~= row then
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { target_row, 0 })
      S.suppress_sync = false
    end
    return
  end

  if mode:sub(1, 1) == "i" then
    sync_comment_from_rhs()
    z = S.rhs_zones
    if not z or z.mode == "history" then
      return
    end
    local pos = vim.api.nvim_win_get_cursor(S.rhs_win)
    local clamped = math.max(z.comment_start_line, math.min(z.comment_end_line, pos[1]))
    S.rhs_last_zone = 2
    vim.bo[S.rhs_buf].modifiable = true
    if clamped ~= pos[1] then
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { clamped, pos[2] })
      S.suppress_sync = false
    end
    return
  end

  local row = vim.api.nvim_win_get_cursor(S.rhs_win)[1]
  local prev = S.rhs_last_zone or 1
  local target_zone, target_row

  if row == z.primary_line then
    target_zone, target_row = 1, z.primary_line
  elseif row >= z.comment_start_line and row <= z.comment_end_line then
    target_zone, target_row = 2, row
  elseif row == z.drop_line then
    target_zone, target_row = 3, z.drop_line
  else
    if prev == 1 then
      if row < z.primary_line then
        target_zone, target_row = 3, z.drop_line
      else
        target_zone, target_row = 2, z.comment_start_line
      end
    elseif prev == 2 then
      if row < z.comment_start_line then
        target_zone, target_row = 1, z.primary_line
      else
        target_zone, target_row = 3, z.drop_line
      end
    else
      if row < z.drop_line then
        target_zone, target_row = 2, z.comment_end_line
      else
        target_zone, target_row = 1, z.primary_line
      end
    end
  end

  S.rhs_last_zone = target_zone
  vim.bo[S.rhs_buf].modifiable = (target_zone == 2)
  if target_row ~= row then
    S.suppress_sync = true
    pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { target_row, 0 })
    S.suppress_sync = false
  end
end

local function focus_rhs()
  local had_rhs = is_our_win(S.rhs_win, S.rhs_buf)
  ensure_rhs_open(true)
  if not had_rhs or not S.rhs_zones or (S.rhs_zones.mode == "history") ~= (S.rhs_mode == "history") then
    render_rhs()
  end
  if is_our_win(S.rhs_win, S.rhs_buf) and S.rhs_zones then
    if S.rhs_zones.mode == "history" then
      S.rhs_last_zone = 2
      vim.bo[S.rhs_buf].modifiable = true
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { S.rhs_zones.input_start_line, 0 })
      S.suppress_sync = false
    else
      S.rhs_last_zone = 1
      vim.bo[S.rhs_buf].modifiable = false
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { S.rhs_zones.primary_line, 0 })
      S.suppress_sync = false
    end
  end
end

local function focus_lhs()
  local had_lhs = is_our_win(S.lhs_win, S.lhs_buf)
  ensure_lhs_open(true)
  if not had_lhs then
    render_lhs()
  end
end

local function open_history_rhs()
  if not S.selected_id then
    return
  end
  S.rhs_mode = "history"
  render_rhs()
  focus_rhs()
end

local function setup_lhs_keymaps(buf)
  local opts = { buffer = buf, silent = true, nowait = true }
  local function cur_entry()
    if is_our_win(S.lhs_win, S.lhs_buf) then
      local row = vim.api.nvim_win_get_cursor(S.lhs_win)[1]
      if S.line_map[row] then
        return S.line_map[row]
      end
    end
    return nil
  end

  vim.keymap.set("n", "<Right>", function() M.switch_tab(1) end, opts)
  vim.keymap.set("n", "<Left>",  function() M.switch_tab(-1) end, opts)
  vim.keymap.set("n", "<Space>", function()
    local e = cur_entry()
    if not e or not e.issue then
      return
    end
    if e.kind == "issue" then
      S.selected_id = e.issue.id
      S.lhs_cursor_kind = "issue"
      if S.expanded_id == e.issue.id then
        S.expanded_id = nil
      else
        S.expanded_id = e.issue.id
      end
      render_lhs()
    elseif e.kind == "toggle_primary" then
      M.toggle_box("primary")
    elseif e.kind == "open_history" then
      open_history_rhs()
    end
  end, opts)
  vim.keymap.set("n", "<Tab>",   focus_rhs, opts)
  vim.keymap.set("n", "l",       focus_rhs, opts)
  vim.keymap.set("n", "R",       function() M.refresh() end, opts)
  vim.keymap.set("n", "r",       function() M.refresh() end, opts)
  vim.keymap.set("n", "q",       function() M.close() end, opts)
  vim.keymap.set("n", "<LeftRelease>", function()
    vim.schedule(on_lhs_cursor_moved)
  end, opts)
  vim.keymap.set("n", "<CR>", function()
    local e = cur_entry()
    if e and e.kind == "toggle_primary" then
      M.toggle_box("primary")
    elseif e and e.kind == "open_history" then
      open_history_rhs()
    elseif S.selected_id then
      S.rhs_mode = "card"
      render_rhs()
      focus_rhs()
    end
  end, opts)
  vim.keymap.set("n", "c", function() M.submit() end, opts)
  vim.keymap.set("n", "d", function()
    if S.selected_id then
      vim.cmd("MunchkinDiff " .. tostring(S.selected_id))
    else
      notify_err("No issue selected.")
    end
  end, opts)

  vim.api.nvim_create_autocmd("CursorMoved", {
    buffer = buf,
    callback = on_lhs_cursor_moved,
  })
  vim.api.nvim_create_autocmd("WinEnter", {
    buffer = buf,
    callback = function()
      local function enforce()
        if is_our_win(S.lhs_win, S.lhs_buf) then
          configure_ui_win(S.lhs_win, false)
        end
      end
      enforce()
      vim.schedule(enforce)
    end,
  })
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

local function install_rhs_insert_maps(buf)
  if not is_valid_buf(buf) then
    return
  end
  local function on_insert_enter_cr()
    if S.rhs_mode == "history" then
      vim.schedule(function()
        M.send_chat()
      end)
      return vim.api.nvim_replace_termcodes("<Esc>", true, false, true)
    elseif S.rhs_mode == "card" and S.rhs_last_zone == 2 then
      vim.schedule(function()
        M.send_card_comment()
      end)
      return vim.api.nvim_replace_termcodes("<Esc>", true, false, true)
    end
    return "\r"
  end
  vim.keymap.set("i", "<CR>", on_insert_enter_cr, { buffer = buf, silent = true, expr = true })
  vim.keymap.set("i", "<kEnter>", on_insert_enter_cr, { buffer = buf, silent = true, expr = true })
  vim.keymap.set("i", "<S-CR>", "<CR>", { buffer = buf, silent = true })
  vim.keymap.set("i", "<C-j>", "<CR>", { buffer = buf, silent = true })
end

local function jump_to_rhs_editable()
  local z = S.rhs_zones
  if not z or not is_our_win(S.rhs_win, S.rhs_buf) then
    return false
  end
  local row = (z.mode == "history") and z.input_start_line or z.comment_start_line
  if not row then
    return false
  end
  S.rhs_last_zone = 2
  vim.bo[S.rhs_buf].modifiable = true
  S.suppress_sync = true
  pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { row, 0 })
  S.suppress_sync = false
  return true
end

local function setup_rhs_keymaps(buf)
  local opts = { buffer = buf, silent = true, nowait = true }
  disable_insert_plugins(buf)
  vim.keymap.set("n", "<Space>", function()
    if S.rhs_mode == "card" then
      if S.rhs_last_zone == 1 then
        M.toggle_box("primary")
      elseif S.rhs_last_zone == 3 then
        M.toggle_box("drop")
      end
    end
  end, opts)
  local function on_normal_cr()
    if S.rhs_mode == "history" then
      M.send_chat()
    elseif S.rhs_mode == "card" and S.rhs_last_zone == 2 then
      M.send_card_comment()
    end
  end
  vim.keymap.set("n", "<CR>", on_normal_cr, opts)
  vim.keymap.set("n", "<kEnter>", on_normal_cr, opts)
  install_rhs_insert_maps(buf)
  for _, key in ipairs({ "i", "a", "A", "I", "o", "O" }) do
    vim.keymap.set("n", key, function()
      if vim.bo[S.rhs_buf].modifiable then
        vim.api.nvim_feedkeys(key, "ni", false)
        return
      end
      if jump_to_rhs_editable() then
        vim.api.nvim_feedkeys((key == "a" or key == "A") and "A" or "i", "ni", false)
      end
    end, opts)
  end
  vim.keymap.set("n", "c", function()
    if S.rhs_mode == "card" and S.rhs_last_zone ~= 2 then
      vim.schedule(function()
        M.submit()
      end)
      return ""
    end
    return "c"
  end, { buffer = buf, silent = true, expr = true })
  vim.keymap.set("n", "<Tab>", function()
    local z = S.rhs_zones
    if S.rhs_mode == "history" and z and is_our_win(S.rhs_win, S.rhs_buf) then
      local row = vim.api.nvim_win_get_cursor(S.rhs_win)[1]
      S.suppress_sync = true
      if row >= z.input_start_line and row <= z.input_end_line then
        S.rhs_last_zone = 1
        vim.bo[S.rhs_buf].modifiable = false
        pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { z.history_end_line, 0 })
      else
        S.rhs_last_zone = 2
        vim.bo[S.rhs_buf].modifiable = true
        pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { z.input_start_line, 0 })
      end
      S.suppress_sync = false
    else
      focus_lhs()
    end
  end, opts)
  vim.keymap.set("n", "<Esc>", function()
    focus_lhs()
  end, { buffer = buf, silent = true })
  vim.keymap.set("n", "R",     function() M.refresh() end, opts)
  vim.keymap.set("n", "q",     function() M.close() end, opts)
  vim.keymap.set("n", "<C-d>", function() vim.cmd("normal! 6\005") end, opts)
  vim.keymap.set("n", "<C-u>", function() vim.cmd("normal! 6\025") end, opts)

  vim.api.nvim_create_autocmd("InsertEnter", {
    buffer = buf,
    callback = function()
      disable_insert_plugins(buf)
      install_rhs_insert_maps(buf)
      vim.schedule(function()
        if is_valid_buf(buf) then
          disable_insert_plugins(buf)
          install_rhs_insert_maps(buf)
        end
      end)
    end,
  })
  vim.api.nvim_create_autocmd({ "TextChanged", "TextChangedI", "InsertLeave" }, {
    buffer = buf,
    callback = sync_comment_from_rhs,
  })
  vim.api.nvim_create_autocmd({ "CursorMoved", "CursorMovedI" }, {
    buffer = buf,
    callback = on_rhs_cursor_moved,
  })
  vim.api.nvim_create_autocmd("WinEnter", {
    buffer = buf,
    callback = function()
      local function enforce()
        if is_our_win(S.rhs_win, S.rhs_buf) then
          configure_ui_win(S.rhs_win, true)
          if S.rhs_zones then
            on_rhs_cursor_moved()
          end
        end
      end
      enforce()
      vim.schedule(enforce)
    end,
  })
end

create_lhs_buf = function()
  delete_named_buf("munchkin://issues")
  local buf = vim.api.nvim_create_buf(false, true)
  vim.bo[buf].buftype = "nofile"
  vim.bo[buf].bufhidden = "wipe"
  vim.bo[buf].swapfile = false
  vim.bo[buf].filetype = "munchkin-issues"
  pcall(vim.api.nvim_buf_set_name, buf, "munchkin://issues")
  setup_lhs_keymaps(buf)
  return buf
end

create_rhs_buf = function()
  delete_named_buf("munchkin://issue-detail")
  local buf = vim.api.nvim_create_buf(false, true)
  vim.bo[buf].buftype = "nofile"
  vim.bo[buf].bufhidden = "wipe"
  vim.bo[buf].swapfile = false
  vim.bo[buf].filetype = "munchkin-detail"
  pcall(vim.api.nvim_buf_set_name, buf, "munchkin://issue-detail")
  setup_rhs_keymaps(buf)
  return buf
end

function M.switch_tab(tab_or_delta)
  S.tab_idx = normalize_tab(tab_or_delta)
  S.selected_id = nil
  S.expanded_id = nil
  S.lhs_cursor_kind = "issue"
  S.rhs_mode = "card"
  S.rhs_last_zone = 1
  if is_our_win(S.lhs_win, S.lhs_buf) and not is_our_win(S.rhs_win, S.rhs_buf) then
    ensure_rhs_open(false)
  end
  render_lhs()
  render_rhs()
  return TABS[S.tab_idx].key
end

function M.toggle_box(kind)
  local iss = S.selected_id and issues_by_id()[S.selected_id] or nil
  if not iss then
    return false
  end
  local d = ensure_draft(iss)
  if kind == "drop" then
    d.drop = not d.drop
    if d.drop then
      d.primary = false
    end
  else
    d.primary = not d.primary
    if d.primary then
      d.drop = false
    end
  end
  S.rhs_last_zone = (kind == "drop") and 3 or 1
  render_lhs()
  render_rhs()
  return true
end

function M.set_comment(issue_id, text)
  local iss = issues_by_id()[tonumber(issue_id)]
  if not iss then
    return false
  end
  local d = ensure_draft(iss)
  d.comment = tostring(text or "")
  render_lhs()
  if S.selected_id == iss.id then
    render_rhs()
  end
  return true
end

function M.refresh()
  local repo = S.repo or cli.repo_root()
  local ok, data = cli.run_sync({ "status", "--full", "--repo", repo })
  if not ok or type(data) ~= "table" or not data.initialized then
    notify_err(type(data) == "table" and (data.error or "not initialized") or data)
    return false
  end
  S.repo = repo
  S.data = data

  local live = issues_by_id()
  for iid, _ in pairs(S.drafts) do
    if not live[iid] then
      S.drafts[iid] = nil
    end
  end

  if is_our_win(S.lhs_win, S.lhs_buf) and not is_our_win(S.rhs_win, S.rhs_buf) then
    ensure_rhs_open(false)
  end
  render_lhs()
  render_rhs({ keep_cursor = (S.rhs_mode == "history") })
  return true
end

function M.submit()
  sync_comment_from_rhs()
  if not S.repo or not S.data then
    return false
  end
  local by_id = issues_by_id()
  local batch = {
    drop = {},
    approve = {},
    stage = {},
    restage = {},
    comment = {},
  }
  local touched_ids = {}

  local ids = {}
  for iid, _ in pairs(S.drafts) do
    table.insert(ids, iid)
  end
  table.sort(ids)

  for _, iid in ipairs(ids) do
    local d = S.drafts[iid]
    local iss = by_id[iid]
    if iss and d then
      if d.drop then
        table.insert(batch.drop, iid)
        touched_ids[iid] = true
      elseif iss.bucket == "issues" and d.primary then
        table.insert(batch.stage, { id = iid, comment = d.comment or "" })
        touched_ids[iid] = true
      elseif iss.bucket == "fixed" and d.primary then
        table.insert(batch.restage, { id = iid, comment = d.comment or "" })
        touched_ids[iid] = true
      elseif iss.bucket == "staged" then
        if d.primary then
          table.insert(batch.approve, iid)
          touched_ids[iid] = true
        elseif trim(d.comment) ~= "" and trim(d.comment) ~= trim(d.orig_comment) then
          table.insert(batch.comment, { id = iid, comment = d.comment or "" })
          touched_ids[iid] = true
        end
      end
    end
  end

  if #batch.drop == 0 and #batch.approve == 0 and #batch.stage == 0 and #batch.restage == 0 and #batch.comment == 0 then
    notify_info("nothing queued to submit")
    return false
  end

  notify_info("submitting batch...")
  local repo = S.repo
  cli.run_async({ "apply", "--repo", repo, "--payload", vim.json.encode(batch) }, function(ok, res)
    if type(res) == "table" then
      local aborted_ids = {}
      for _, ab in ipairs(res.aborted or {}) do
        for _, aid in ipairs(ab.issue_ids or {}) do
          aborted_ids[aid] = true
        end
        notify_err(string.format("aborted %s/%s: %s", tostring(ab.agent), tostring(ab.convo_id), tostring(ab.error)))
      end
      for _, dp in ipairs(res.dispatched or {}) do
        if not dp.ok then
          notify_err(string.format("dispatch failed for %s/%s: %s", tostring(dp.agent), tostring(dp.convo_id), tostring(dp.error)))
        end
      end
      for iid, _ in pairs(touched_ids) do
        if not aborted_ids[iid] then
          S.drafts[iid] = nil
        end
      end
      local parts = {}
      if #(res.dropped or {}) > 0 then table.insert(parts, string.format("dropped=%d", #res.dropped)) end
      if #(res.approved or {}) > 0 then table.insert(parts, string.format("approved=%d", #res.approved)) end
      if #(res.staged or {}) > 0 then table.insert(parts, string.format("staged=%d", #res.staged)) end
      if #(res.restaged or {}) > 0 then table.insert(parts, string.format("restaged=%d", #res.restaged)) end
      if #(res.commented or {}) > 0 then table.insert(parts, string.format("commented=%d", #res.commented)) end
      if #parts > 0 then
        notify_info("applied: " .. table.concat(parts, ", "))
      end
      if is_valid_buf(S.lhs_buf) then
        M.refresh()
      end
      if ok then
        return
      end
    end
    if not ok then
      notify_warn(type(res) == "table" and vim.inspect(res) or tostring(res))
    end
  end)
  return true
end

function M.send_chat()
  sync_comment_from_rhs()
  if not S.repo or not S.data or not S.selected_id then
    return false
  end
  if S.chat_in_flight then
    notify_info("chat send already in progress...")
    return false
  end
  local iss = issues_by_id()[S.selected_id]
  if not iss then
    return false
  end
  local raw = tostring(S.chat_drafts[iss.id] or "")
  local clean_msg = trim(raw)
  if clean_msg == "" then
    notify_err("Message must not be empty.")
    if is_our_win(S.rhs_win, S.rhs_buf) and S.rhs_zones and S.rhs_zones.mode == "history" then
      S.rhs_last_zone = 2
      vim.bo[S.rhs_buf].modifiable = true
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { S.rhs_zones.input_start_line, 0 })
      S.suppress_sync = false
    end
    return false
  end

  local repo = S.repo
  local iid = iss.id
  S.chat_in_flight = true
  S.chat_drafts[iid] = ""
  iss.history = iss.history or {}
  table.insert(iss.history, {
    timestamp = "now",
    speaker = "user",
    role = "user",
    body = clean_msg,
  })
  render_lhs()
  render_rhs()

  notify_info(string.format("sending message on Issue #%d to %s/%s...", iid, tostring(iss.agent), tostring(iss.convo_id):sub(1, 8)))
  cli.run_async({
    "chat",
    "--repo", repo,
    "--id", tostring(iid),
    "--message=" .. clean_msg,
  }, function(ok, res)
    S.chat_in_flight = false
    if ok and type(res) == "table" and res.ok then
      if type(res.history) == "table" then
        local cur_iss = issues_by_id()[iid]
        if cur_iss then
          cur_iss.history = res.history
        end
      end
      notify_info(string.format("sent message on Issue #%d (%s)", iid, tostring(res.mode or "dispatched")))
    else
      if type(res) ~= "table" or res.rolled_back ~= false then
        S.chat_drafts[iid] = clean_msg
      end
      local err = (type(res) == "table" and res.error) or res or "chat dispatch failed"
      notify_err(string.format("Issue #%d dispatch failed: %s", iid, tostring(err)))
    end
    if is_valid_buf(S.lhs_buf) then
      M.refresh()
    end
  end)
  return true
end

function M.send_card_comment()
  sync_comment_from_rhs()
  if not S.repo or not S.data or not S.selected_id then
    return false
  end
  if S.rhs_mode ~= "card" or S.rhs_last_zone ~= 2 then
    return false
  end
  if S.chat_in_flight then
    notify_info("comment send already in progress...")
    return false
  end
  local iss = issues_by_id()[S.selected_id]
  if not iss then
    return false
  end
  local d = ensure_draft(iss)
  local prev_comment = tostring(d.comment or "")
  local clean_msg = trim(prev_comment)
  if clean_msg == "" then
    notify_err("Comment must not be empty.")
    if is_our_win(S.rhs_win, S.rhs_buf) and S.rhs_zones then
      S.rhs_last_zone = 2
      vim.bo[S.rhs_buf].modifiable = true
      S.suppress_sync = true
      pcall(vim.api.nvim_win_set_cursor, S.rhs_win, { S.rhs_zones.comment_start_line, 0 })
      S.suppress_sync = false
    end
    return false
  end

  local repo = S.repo
  local iid = iss.id
  S.chat_in_flight = true
  d.comment = ""
  render_lhs()
  render_rhs()

  notify_info(string.format("sending comment on Issue #%d to %s/%s...", iid, tostring(iss.agent), tostring(iss.convo_id):sub(1, 8)))
  if iss.bucket == "staged" then
    local single_payload = {
      drop = {},
      approve = {},
      stage = {},
      restage = {},
      comment = { { id = iid, comment = clean_msg } },
    }
    cli.run_async({ "apply", "--repo", repo, "--payload", vim.json.encode(single_payload) }, function(ok, res)
      S.chat_in_flight = false
      local ab_err = nil
      if type(res) == "table" and #(res.aborted or {}) > 0 then
        ab_err = tostring(res.aborted[1].error or "aborted")
      elseif type(res) == "table" and #(res.dispatched or {}) > 0 and not res.dispatched[1].ok then
        ab_err = tostring(res.dispatched[1].error or "dispatch failed")
      end
      if ok and type(res) == "table" and res.ok and not ab_err then
        d.orig_comment = clean_msg
        notify_info(string.format("sent comment on Issue #%d", iid))
      else
        d.comment = prev_comment
        local err = ab_err or (type(res) == "table" and res.error) or res or "comment dispatch failed"
        notify_err(string.format("Issue #%d comment failed: %s", iid, tostring(err)))
      end
      if is_valid_buf(S.lhs_buf) then
        M.refresh()
      end
    end)
  else
    cli.run_async({
      "chat",
      "--repo", repo,
      "--id", tostring(iid),
      "--message=" .. clean_msg,
    }, function(ok, res)
      S.chat_in_flight = false
      if ok and type(res) == "table" and res.ok then
        notify_info(string.format("sent comment on Issue #%d (%s)", iid, tostring(res.mode or "dispatched")))
      else
        if type(res) ~= "table" or res.rolled_back ~= false then
          d.comment = prev_comment
        end
        local err = (type(res) == "table" and res.error) or res or "comment dispatch failed"
        notify_err(string.format("Issue #%d comment failed: %s", iid, tostring(err)))
      end
      if is_valid_buf(S.lhs_buf) then
        M.refresh()
      end
    end)
  end
  return true
end

function M._on_fs_change()
  if not is_valid_buf(S.lhs_buf) or S.chat_in_flight then
    return
  end
  if S.fs_timer then
    pcall(function() S.fs_timer:stop() end)
    pcall(function() S.fs_timer:close() end)
    S.fs_timer = nil
  end
  local t = vim.uv.new_timer()
  if not t then
    return
  end
  S.fs_timer = t
  t:start(250, 0, vim.schedule_wrap(function()
    pcall(function() t:stop() end)
    pcall(function() t:close() end)
    if S.fs_timer == t then
      S.fs_timer = nil
    end
    if not is_valid_buf(S.lhs_buf) or S.chat_in_flight then
      return
    end
    if vim.api.nvim_get_mode().mode:sub(1, 1) == "i" or vim.fn.getcmdwintype() ~= "" then
      return
    end
    M.refresh()
  end))
end

function M.close()
  if S.fs_timer then
    pcall(function() S.fs_timer:stop() end)
    pcall(function() S.fs_timer:close() end)
    S.fs_timer = nil
  end
  S.chat_in_flight = false
  S.expanded_id = nil
  S.lhs_cursor_kind = "issue"
  S.rhs_mode = "card"
  local rhs_ok = is_our_win(S.rhs_win, S.rhs_buf)
  local lhs_ok = is_our_win(S.lhs_win, S.lhs_buf)

  if rhs_ok then
    if S.rhs_owned and #vim.api.nvim_tabpage_list_wins(0) > 1 then
      pcall(vim.api.nvim_win_close, S.rhs_win, true)
    else
      local blank = vim.api.nvim_create_buf(false, true)
      pcall(vim.api.nvim_win_set_buf, S.rhs_win, blank)
    end
  end
  if lhs_ok then
    if #vim.api.nvim_tabpage_list_wins(0) > 1 then
      pcall(vim.api.nvim_win_close, S.lhs_win, true)
    else
      local blank = vim.api.nvim_create_buf(false, true)
      pcall(vim.api.nvim_win_set_buf, S.lhs_win, blank)
    end
  end

  if is_valid_buf(S.rhs_buf) then
    pcall(vim.api.nvim_buf_delete, S.rhs_buf, { force = true })
  end
  if is_valid_buf(S.lhs_buf) then
    pcall(vim.api.nvim_buf_delete, S.lhs_buf, { force = true })
  end

  S.lhs_win = nil
  S.rhs_win = nil
  S.lhs_buf = nil
  S.rhs_buf = nil
  S.rhs_owned = false
  S.rhs_zones = nil
  S.rhs_snapshot = nil
  S.line_map = {}
end

function M.open(initial_tab)
  local repo = cli.repo_root()
  local ok, data = cli.run_sync({ "status", "--full", "--repo", repo })
  if not ok then
    notify_err(type(data) == "table" and vim.inspect(data) or data)
    return nil
  end
  if not data.initialized then
    notify_info("not initialized in " .. repo)
    return nil
  end

  S.repo = repo
  S.data = data
  S.tab_idx = normalize_tab(initial_tab or "pending")
  S.rhs_last_zone = 1

  if not S.augroup then
    S.augroup = vim.api.nvim_create_augroup("MunchkinBoardHLGroup", { clear = true })
    vim.api.nvim_create_autocmd("ColorScheme", {
      group = S.augroup,
      callback = apply_highlights,
    })
    vim.api.nvim_create_autocmd("VimResized", {
      group = S.augroup,
      callback = function()
        if vim.api.nvim_get_mode().mode:sub(1, 1) == "i" then
          return
        end
        if is_our_win(S.lhs_win, S.lhs_buf) then
          render_lhs()
        end
        if is_our_win(S.rhs_win, S.rhs_buf) then
          render_rhs()
        end
      end,
    })
  end

  local lhs_ok = is_our_win(S.lhs_win, S.lhs_buf)
  local rhs_ok = is_our_win(S.rhs_win, S.rhs_buf)

  if lhs_ok and rhs_ok then
    configure_ui_win(S.lhs_win, false)
    configure_ui_win(S.rhs_win, true)
    vim.api.nvim_set_current_win(S.lhs_win)
    render_lhs()
    render_rhs()
    return S.lhs_buf, S.rhs_buf
  elseif lhs_ok then
    configure_ui_win(S.lhs_win, false)
    ensure_rhs_open(false)
    vim.api.nvim_set_current_win(S.lhs_win)
    render_lhs()
    render_rhs()
    return S.lhs_buf, S.rhs_buf
  elseif rhs_ok then
    configure_ui_win(S.rhs_win, true)
    ensure_lhs_open(true)
    render_lhs()
    render_rhs()
    return S.lhs_buf, S.rhs_buf
  end

  local orig_win = vim.api.nvim_get_current_win()
  local orig_buf = vim.api.nvim_win_get_buf(orig_win)
  local orig_empty_scratch = (
    vim.api.nvim_buf_get_name(orig_buf) == ""
    and (vim.bo[orig_buf].buftype == "" or vim.bo[orig_buf].buftype == "nofile")
    and not vim.bo[orig_buf].modified
    and vim.api.nvim_buf_line_count(orig_buf) == 1
    and (vim.api.nvim_buf_get_lines(orig_buf, 0, 1, false)[1] or "") == ""
  )

  S.lhs_buf = create_lhs_buf()
  S.rhs_buf = create_rhs_buf()
  S.lhs_win = windows.open_lhs_vsplit(S.lhs_buf)
  configure_ui_win(S.lhs_win, false)

  if orig_empty_scratch and is_valid_win(orig_win) then
    S.rhs_win = orig_win
    S.rhs_owned = false
    vim.api.nvim_win_set_buf(S.rhs_win, S.rhs_buf)
    configure_ui_win(S.rhs_win, true)
  else
    S.rhs_win = nil
    ensure_rhs_open(false)
  end

  render_lhs()
  render_rhs()
  if is_our_win(S.lhs_win, S.lhs_buf) then
    vim.api.nvim_set_current_win(S.lhs_win)
  end
  return S.lhs_buf, S.rhs_buf
end

return M
