local cli = require("munchkin.cli")
local ui = require("munchkin.ui")
local windows = require("munchkin.windows")

local M = {}

local NS_LHS = vim.api.nvim_create_namespace("MunchkinAssessLhs")
local NS_RHS = vim.api.nvim_create_namespace("MunchkinAssessRhs")
local RESIZE_AUGROUP = "MunchkinAssessResize"
local LHS_CHROME = { wrap = false, cursorline = false }
local RHS_CHROME = { wrap = true, linebreak = true, cursorline = false }

local S = {
  repo = nil,
  target_arg = ".",
  view = nil,
  tree_init_key = nil,
  collapsed = {},
  flat_nodes = {},
  queued = {},
  selected_idx = 1,
  sticky_agent = nil,
  sticky_convo = nil,
  lhs_buf = nil,
  rhs_buf = nil,
  lhs_win = nil,
  rhs_win = nil,
  rhs_owned = false,
  first_row = nil,
  last_row = nil,
  line_map = {},
  suppress_sync = false,
  in_flight = false,
  req_gen = 0,
  resize_pending = false,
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
    ui.notify("munchkin assess error: " .. tostring(err), vim.log.levels.ERROR)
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

local function win_text_width(win, fallback)
  if not ui.valid_win(win) then
    return fallback or 52
  end
  local info = vim.fn.getwininfo(win)[1]
  local textoff = (info and tonumber(info.textoff)) or 0
  local usable = vim.api.nvim_win_get_width(win) - textoff
  return math.max(1, usable - 1)
end

local function set_cursor_silent(win, buf, row, col)
  if ui.buf_win_ok(win, buf) then
    with_suppress_sync(function()
      vim.api.nvim_win_set_cursor(win, { row, col or 0 })
    end)
  end
end

local function render_bar(score, stale, assessing)
  if assessing then
    return "░░░░░░░░░░", " ...", "MunchkinQueued"
  end
  if not is_present(score) then
    return "──────────", "  --", "MunchkinMuted"
  end
  local n_score = tonumber(score) or 0
  local filled = math.max(0, math.min(10, math.floor((n_score + 5) / 10)))
  local bar = string.rep("█", filled) .. string.rep("░", 10 - filled)
  local pct = string.format("%3d%%", n_score)
  if stale then
    return bar, pct, "MunchkinQueued"
  elseif n_score >= 80 then
    return bar, pct, "MunchkinFixedBold"
  elseif n_score >= 60 then
    return bar, pct, "MunchkinStagedBold"
  elseif n_score >= 40 then
    return bar, pct, "MunchkinQueued"
  end
  return bar, pct, "MunchkinDrop"
end

local function sync_sticky_session()
  local sessions = (S.view and S.view.sessions) or {}
  if #sessions == 0 then
    S.sticky_agent, S.sticky_convo = nil, nil
    return
  end
  if S.sticky_agent and S.sticky_convo then
    for _, sess in ipairs(sessions) do
      if sess.agent == S.sticky_agent and sess.convo_id == S.sticky_convo then
        return
      end
    end
  end
  S.sticky_agent = tostring(sessions[1].agent or "agy")
  S.sticky_convo = tostring(sessions[1].convo_id or "")
end

local function count_tree_nodes(nodes)
  local n = 0
  for _, node in ipairs(nodes or {}) do
    n = n + 1
    if type(node.children) == "table" then
      n = n + count_tree_nodes(node.children)
    end
  end
  return n
end

local function mark_deep_collapsed(nodes)
  for _, node in ipairs(nodes or {}) do
    if node.kind == "dir" and type(node.children) == "table" and #node.children > 0 then
      if (tonumber(node.depth) or 0) >= 2 then
        S.collapsed[node.path] = true
      end
      mark_deep_collapsed(node.children)
    end
  end
end

local function flatten_tree(nodes, out)
  for _, node in ipairs(nodes or {}) do
    table.insert(out, node)
    if node.kind == "dir" and type(node.children) == "table" and #node.children > 0 and not S.collapsed[node.path] then
      flatten_tree(node.children, out)
    end
  end
end

local function rebuild_flat_nodes(select_path)
  local tree = (S.view and S.view.tree) or (S.view and S.view.children) or {}
  local out = {}
  flatten_tree(tree, out)
  S.flat_nodes = out
  if #out == 0 then
    S.selected_idx = 1
    return
  end
  if select_path then
    for i, node in ipairs(out) do
      if node.path == select_path then
        S.selected_idx = i
        return
      end
    end
  end
  S.selected_idx = math.max(1, math.min(#out, S.selected_idx or 1))
end

local function selected_item()
  if not S.view then
    return nil
  end
  if #S.flat_nodes > 0 then
    local idx = math.max(1, math.min(#S.flat_nodes, S.selected_idx or 1))
    return S.flat_nodes[idx]
  end
  return S.view.dir_eval or S.view.target_eval
end

local function is_covered_by_queued_ancestor(rel_path)
  if not rel_path or rel_path == "" or rel_path == "." then
    return false
  end
  if S.queued["."] then
    return true
  end
  local cur = rel_path
  while true do
    local slash = cur:match("^(.*)/[^/]+$")
    if not slash or slash == "" then
      break
    end
    if S.queued[slash] then
      return true
    end
    cur = slash
  end
  return false
end

local function collect_queued_targets()
  local out = {}
  for p, flag in pairs(S.queued) do
    if flag then
      table.insert(out, p)
    end
  end
  table.sort(out)
  return out
end

local function sync_poll_timer()
  local has_pending = S.view and type(S.view.pending_assessments) == "table" and #S.view.pending_assessments > 0
  local has_buf = ui.valid_buf(S.lhs_buf) or ui.valid_buf(S.rhs_buf)
  local should_poll = has_buf and has_pending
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
  t:start(700, 700, vim.schedule_wrap(function()
    if S.poll_timer ~= t or gen ~= S.req_gen then
      return
    end
    if not ui.valid_buf(S.lhs_buf) and not ui.valid_buf(S.rhs_buf) then
      stop_timer("poll_timer")
      return
    end
    local visible = false
    for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
      local wb = vim.api.nvim_win_get_buf(w)
      if wb == S.lhs_buf or wb == S.rhs_buf then
        visible = true
        break
      end
    end
    if visible and not S.in_flight and vim.fn.getcmdwintype() == "" then
      M.refresh()
    end
  end))
end

local function add_clipped_segments(b, segs, max_w)
  local clipped, rem = {}, max_w
  for _, seg in ipairs(segs) do
    if rem <= 0 then
      break
    end
    local txt = tostring(seg.text or "")
    local w = vim.api.nvim_strwidth(txt)
    if w <= rem then
      table.insert(clipped, { text = txt, group = seg.group })
      rem = rem - w
    else
      table.insert(clipped, { text = ui.clip_display(txt, rem), group = seg.group })
      rem = 0
      break
    end
  end
  return b:add(clipped)
end

local function render_rhs()
  if not ui.valid_buf(S.rhs_buf) or not S.view then
    return
  end
  ui.apply_highlights("staged")

  local rhs_avail = win_text_width(S.rhs_win, 60)
  local card_w = math.max(6, math.min(86, rhs_avail - 2))
  local inner_w = math.max(2, card_w - 4)
  local border_h = string.rep("─", math.max(0, math.min(card_w - 2, rhs_avail - 4)))
  local item = selected_item()
  local b = ui.new_builder()

  if not item then
    b:blank()
    add_clipped_segments(b, { { text = "  ╭" .. border_h .. "╮", group = "MunchkinBorder" } }, rhs_avail)
    add_clipped_segments(b, { { text = "  │ ", group = "MunchkinBorder" }, { text = ui.pad_display("○ No assessable files found.", inner_w), group = "MunchkinMuted" }, { text = " │", group = "MunchkinBorder" } }, rhs_avail)
    add_clipped_segments(b, { { text = "  ╰" .. border_h .. "╯", group = "MunchkinBorder" } }, rhs_avail)
  else
    local is_dir = (item.kind == "dir")
    local kind_pill = is_dir and "● DIR" or "● FILE"
    local kind_hl = is_dir and "MunchkinStagedBold" or "MunchkinPendingBold"
    local path_lbl = (item.path == "." and "./ (repo root)" or s_str(item.path))
    local clip_p = ui.clip_display(path_lbl, math.max(2, inner_w - vim.api.nvim_strwidth(kind_pill) - 2))
    local pad_p = string.rep(" ", math.max(0, inner_w - vim.api.nvim_strwidth(kind_pill) - 2 - vim.api.nvim_strwidth(clip_p)))

    b:blank()
    add_clipped_segments(b, { { text = "  ╭" .. border_h .. "╮", group = "MunchkinBorder" } }, rhs_avail)
    add_clipped_segments(b, {
      { text = "  │ ", group = "MunchkinBorder" },
      { text = kind_pill, group = kind_hl },
      { text = "  ", group = nil },
      { text = clip_p .. pad_p, group = "MunchkinTitle" },
      { text = " │", group = "MunchkinBorder" },
    }, rhs_avail)

    local function add_meta_row(lbl, val, vhl)
      local clipped = ui.clip_display(s_str(val), math.max(2, inner_w - #lbl))
      local pad = string.rep(" ", math.max(0, inner_w - #lbl - vim.api.nvim_strwidth(clipped)))
      add_clipped_segments(b, {
        { text = "  │ ", group = "MunchkinBorder" },
        { text = lbl, group = "MunchkinMuted" },
        { text = clipped .. pad, group = vhl or "MunchkinMetaVal" },
        { text = " │", group = "MunchkinBorder" },
      }, rhs_avail)
    end

    if is_dir then
      local ig_f = tonumber(item.ignored_files) or 0
      local ig_s = (ig_f > 0) and string.format(", %d ignored", ig_f) or ""
      add_meta_row("Coverage: ", string.format("%d/%d files assessed (%d stale%s)", tonumber(item.assessed_files) or 0, tonumber(item.total_files) or 0, tonumber(item.stale_files) or 0, ig_s))
    end
    if is_present(item.agent) and item.agent ~= "" then
      local ts = (is_present(item.updated_at) and item.updated_at ~= "") and (" · " .. s_str(item.updated_at)) or ""
      add_meta_row("Assessed: ", string.format("%s/%s%s", s_str(item.agent), s_str(item.convo_id):sub(1, 8), ts))
    elseif not item.assessed and not item.ignored then
      add_meta_row("Status:   ", "Not yet assessed")
    end

    local scope_root = (S.view and S.view.view_dir) or S.target_arg or "."
    if item.ignored_direct then
      add_meta_row("Queue:    ", "[i] Ignored — skipped by assess & rollups ('o' to unignore)", "MunchkinMuted")
    elseif item.ignored_inherited then
      add_meta_row("Queue:    ", string.format("[i] Ignored via '%s/' ('o' on parent to unignore)", s_str(item.ignored_by)), "MunchkinMuted")
    elseif S.queued[scope_root] then
      add_meta_row("Queue:    ", "[x] Queued (all) — press c to submit (a to clear)", "MunchkinQueued")
    elseif S.queued[item.path] then
      add_meta_row("Queue:    ", "[x] Queued for batch (<Space> untoggle · c submit)", "MunchkinQueued")
    elseif is_covered_by_queued_ancestor(item.path) then
      add_meta_row("Queue:    ", "[·] Included via queued parent dir (<Space> exclude · c submit)", "MunchkinQueued")
    else
      add_meta_row("Queue:    ", "[ ] <Space> queue · o ignore · a all · c submit · m model", "MunchkinMuted")
    end

    if item.assessing then
      add_meta_row("Active:   ", "◌ Assessment in progress...", "MunchkinQueued")
    elseif item.stale then
      local rstr = table.concat(s_tbl(item.stale_reasons), ", ")
      add_meta_row("Stale:    ", "⚠ Needs re-assessment" .. (rstr ~= "" and (" (" .. rstr .. ")") or ""), "MunchkinQueued")
    end
    add_clipped_segments(b, { { text = "  ╰" .. border_h .. "╯", group = "MunchkinBorder" } }, rhs_avail)

    local function add_metric(label, score, stale_flag)
      local bar, pct, hl = render_bar(score, stale_flag, item.assessing)
      local fixed_w = 4 + 10 + 1 + 4 -- "  │ " + bar + " " + pct = 19
      local lbl_w = math.max(8, math.min(18, math.max(8, rhs_avail - fixed_w - 1)))
      local rem_stale = rhs_avail - (4 + lbl_w + 15)
      add_clipped_segments(b, {
        { text = "  │ ", group = "MunchkinBorder" },
        { text = ui.pad_display(label, lbl_w), group = "MunchkinBody" },
        { text = bar, group = hl },
        { text = " " .. pct, group = hl },
        { text = (stale_flag and rem_stale >= 8) and " (stale)" or "", group = "MunchkinMuted" },
      }, rhs_avail)
    end

    b:blank()
    add_clipped_segments(b, { { text = "  ┃ ", group = "MunchkinStaged" }, { text = "Health Breakdown", group = "MunchkinSection" } }, rhs_avail)
    add_metric("Overall Health", item.health_score, item.stale)
    add_metric("Intent Clarity", item.intent_score, item.stale)
    add_metric("Bug Confidence", item.bug_confidence, item.stale)

    local body_w = math.max(12, rhs_avail - 6)
    b:blank()
    add_clipped_segments(b, { { text = "  ┃ ", group = "MunchkinStaged" }, { text = "Assessment Summary", group = "MunchkinSection" } }, rhs_avail)
    local sum_clean = vim.trim(s_str(item.summary))
    if sum_clean == "" then
      add_clipped_segments(b, { { text = "  │ ", group = "MunchkinBorder" }, { text = "(none recorded)", group = "MunchkinMuted" } }, rhs_avail)
    else
      for _, wl in ipairs(ui.wrap_text(sum_clean, body_w)) do
        add_clipped_segments(b, { { text = "  │ ", group = "MunchkinBorder" }, { text = wl, group = "MunchkinBody" } }, rhs_avail)
      end
    end

    local gaps = s_tbl(item.intent_gaps)
    b:blank()
    add_clipped_segments(b, {
      { text = "  ┃ ", group = "MunchkinPending" },
      { text = string.format("Intent Gaps (%d)", #gaps), group = "MunchkinSection" },
      { text = (#gaps > 0 and rhs_avail >= 44) and "  (i interrogate)" or "", group = "MunchkinMuted" },
    }, rhs_avail)
    if #gaps == 0 then
      add_clipped_segments(b, { { text = "  │ ", group = "MunchkinBorder" }, { text = "(none recorded)", group = "MunchkinMuted" } }, rhs_avail)
    else
      for _, g in ipairs(gaps) do
        for j, wl in ipairs(ui.wrap_text(s_str(g), body_w)) do
          add_clipped_segments(b, {
            { text = "  │ ", group = "MunchkinBorder" },
            { text = (j == 1 and "• " or "  ") .. wl, group = "MunchkinBody" },
          }, rhs_avail)
        end
      end
    end

    local risks = s_tbl(item.bug_risks)
    b:blank()
    add_clipped_segments(b, { { text = "  ┃ ", group = "MunchkinDrop" }, { text = string.format("Bug Risks (%d)", #risks), group = "MunchkinSection" } }, rhs_avail)
    if #risks == 0 then
      add_clipped_segments(b, { { text = "  │ ", group = "MunchkinBorder" }, { text = "(none recorded)", group = "MunchkinMuted" } }, rhs_avail)
    else
      for _, rk in ipairs(risks) do
        for j, wl in ipairs(ui.wrap_text(s_str(rk), body_w)) do
          add_clipped_segments(b, {
            { text = "  │ ", group = "MunchkinBorder" },
            { text = (j == 1 and "• " or "  ") .. wl, group = "MunchkinBody" },
          }, rhs_avail)
        end
      end
    end
    b:blank()
  end

  with_suppress_sync(function()
    vim.bo[S.rhs_buf].modifiable = true
    vim.api.nvim_buf_set_lines(S.rhs_buf, 0, -1, false, b.lines)
    vim.bo[S.rhs_buf].modifiable = false
    b:flush(S.rhs_buf, NS_RHS)
  end)
end

local function render_lhs()
  if not ui.valid_buf(S.lhs_buf) or not S.view then
    return
  end
  ui.apply_highlights("staged")

  local avail = win_text_width(S.lhs_win, 54)
  local dir_eval = S.view.dir_eval or {}
  local bar, pct, bhl = render_bar(dir_eval.health_score, dir_eval.stale, dir_eval.assessing)
  local cwd_disp = (S.view.view_dir == "." and "./") or ("./" .. tostring(S.view.view_dir) .. "/")
  local count_tag = string.format(" (%d/%d)", tonumber(dir_eval.assessed_files) or 0, tonumber(dir_eval.total_files) or 0)
  local hdr_right_full = bar .. " " .. pct .. count_tag
  local hdr_right = (avail - vim.api.nvim_strwidth(hdr_right_full) - 2 >= 6) and hdr_right_full or (bar .. " " .. pct)
  local hdr_right_w = vim.api.nvim_strwidth(hdr_right)
  local cwd_max = math.max(3, avail - hdr_right_w - 3)
  local cwd_col = ui.pad_display(ui.clip_display(cwd_disp, cwd_max), math.max(3, math.min(cwd_max, vim.api.nvim_strwidth(cwd_disp) + 1)))

  local agent_disp = (S.sticky_agent and S.sticky_convo and S.sticky_convo ~= "")
    and string.format("%s/%s", tostring(S.sticky_agent), tostring(S.sticky_convo):sub(1, 8))
    or "none"
  local q_list = collect_queued_targets()

  local b = ui.new_builder()
  add_clipped_segments(b, {
    { text = " ", group = nil },
    { text = cwd_col, group = "MunchkinTabActive" },
    { text = " ", group = nil },
    { text = bar .. " " .. pct, group = bhl },
    { text = (hdr_right == hdr_right_full) and count_tag or "", group = "MunchkinMuted" },
  }, avail)

  local scope_root = (S.view and S.view.view_dir) or S.target_arg or "."
  local all_queued = (S.queued[scope_root] == true)

  local model_segs = {
    { text = " Model: ", group = "MunchkinMuted" },
    { text = agent_disp, group = "MunchkinMetaVal" },
  }
  if all_queued then
    table.insert(model_segs, { text = " · ALL queued [c] submit", group = "MunchkinQueued" })
  elseif #q_list > 0 then
    table.insert(model_segs, { text = string.format(" · Q:%d [c] submit", #q_list), group = "MunchkinQueued" })
  else
    table.insert(model_segs, { text = " · [m] switch", group = "MunchkinMuted" })
  end
  add_clipped_segments(b, model_segs, avail)

  add_clipped_segments(b, {
    { text = " Space queue · o ignore · a all · c submit · <CR> fold · \\ up · q", group = "MunchkinMuted" },
  }, avail)
  b:add({ { text = " " .. string.rep("─", math.max(4, avail - 1)), group = "MunchkinBorder" } })

  S.line_map, S.first_row, S.last_row = {}, nil, nil
  local sel_row = nil
  local nodes = S.flat_nodes or {}
  if #nodes == 0 then
    b:add({ { text = ui.clip_display("  ○ Directory is empty", avail), group = "MunchkinMuted" } })
  else
    local prefix_w = 6 -- "▸ " (2) + "[x] " (4)
    local bar_w = 15   -- 10 bar + 1 space + 4 pct
    local rows_spec = {}
    local longest_name = 0
    local min_max_name_w = math.max(4, avail - prefix_w - 1 - bar_w)

    for idx, ch in ipairs(nodes) do
      local is_sel = (idx == S.selected_idx)
      local is_dir = (ch.kind == "dir")
      local has_kids = is_dir and type(ch.children) == "table" and #ch.children > 0
      local is_ig = (ch.ignored == true)
      local is_q_row = (not is_ig) and ((S.queued[ch.path] == true) or all_queued)
      local is_q_cov = (not is_ig) and is_covered_by_queued_ancestor(ch.path)
      local qmark = is_ig and "[i] " or (is_q_row and "[x] " or (is_q_cov and "[·] " or "[ ] "))
      local prefix = (is_sel and "▸ " or "  ") .. qmark
      local indent = string.rep("  ", tonumber(ch.depth) or 0)
      local caret = has_kids and (S.collapsed[ch.path] and "▸ " or "▾ ") or (is_dir and "  " or "")
      local disp_name = indent .. caret .. tostring(ch.name) .. (is_dir and "/" or "")
      longest_name = math.max(longest_name, vim.api.nvim_strwidth(disp_name))

      local cb, cpct, chl = render_bar(is_ig and nil or ch.health_score, (not is_ig) and ch.stale, (not is_ig) and ch.assessing)
      local full_tag, short_tag, thl = "", "", "MunchkinMuted"
      if is_ig then
        full_tag, short_tag, thl = " [ignored]", " i", "MunchkinMuted"
      elseif ch.assessing then
        full_tag, short_tag, thl = " [run]", " *", "MunchkinQueued"
      elseif ch.stale then
        full_tag, short_tag, thl = " [stale]", " !", "MunchkinQueued"
      elseif is_dir then
        full_tag = string.format(" (%d/%d)", tonumber(ch.assessed_files) or 0, tonumber(ch.total_files) or 0)
      end

      local full_w = vim.api.nvim_strwidth(full_tag)
      local short_w = vim.api.nvim_strwidth(short_tag)
      local tag, tag_w = "", 0
      if avail - prefix_w - 1 - bar_w - full_w >= 10 then
        tag, tag_w = full_tag, full_w
      elseif short_w > 0 and (avail - prefix_w - 1 - bar_w - short_w >= 8) then
        tag, tag_w = short_tag, short_w
      end
      local row_max = math.max(4, avail - prefix_w - 1 - bar_w - tag_w)
      min_max_name_w = math.min(min_max_name_w, row_max)

      table.insert(rows_spec, {
        idx = idx,
        is_sel = is_sel,
        is_dir = is_dir,
        is_ig = is_ig,
        queued = is_q_row or is_q_cov,
        prefix = prefix,
        sel_hl = is_sel and "MunchkinCursor" or (is_q_row and "MunchkinQueued" or "MunchkinMuted"),
        disp_name = disp_name,
        cb = cb,
        cpct = cpct,
        chl = chl,
        tag = tag,
        thl = thl,
      })
    end

    local col_w = math.max(4, math.min(min_max_name_w, math.max(longest_name + 2, 12)))
    for _, spec in ipairs(rows_spec) do
      local name_col = ui.pad_display(ui.clip_display(spec.disp_name, col_w), col_w)
      local nhl = spec.is_sel and "MunchkinCursor" or (spec.is_ig and "MunchkinMuted" or (spec.is_dir and "MunchkinFile" or "MunchkinBody"))
      local r = add_clipped_segments(b, {
        { text = spec.prefix, group = spec.sel_hl },
        { text = name_col, group = nhl },
        { text = " ", group = nil },
        { text = spec.cb, group = spec.chl },
        { text = " " .. spec.cpct, group = spec.chl },
        { text = spec.tag, group = spec.thl },
      }, avail)
      S.line_map[r] = spec.idx
      S.first_row = S.first_row or r
      S.last_row = r
      if spec.is_sel then
        sel_row = r
      end
    end
  end

  with_suppress_sync(function()
    vim.bo[S.lhs_buf].modifiable = true
    vim.api.nvim_buf_set_lines(S.lhs_buf, 0, -1, false, b.lines)
    vim.bo[S.lhs_buf].modifiable = false
    b:flush(S.lhs_buf, NS_LHS)
  end)
  set_cursor_silent(S.lhs_win, S.lhs_buf, math.max(1, math.min(sel_row or 5, #b.lines)), 0)
end

local create_lhs_buf, create_rhs_buf

local function ensure_rhs_open(focus_after)
  if ui.buf_win_ok(S.rhs_win, S.rhs_buf) then
    ui.configure_win(S.rhs_win, RHS_CHROME)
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

local function focus_lhs()
  local had = ui.buf_win_ok(S.lhs_win, S.lhs_buf)
  ensure_lhs_open(true)
  if not had then
    render_lhs()
  end
end

local function focus_rhs()
  local had = ui.buf_win_ok(S.rhs_win, S.rhs_buf)
  ensure_rhs_open(true)
  if not had then
    render_rhs()
  end
end

local function setup_resize_autocmd()
  local group = vim.api.nvim_create_augroup(RESIZE_AUGROUP, { clear = true })
  vim.api.nvim_create_autocmd("WinResized", {
    group = group,
    callback = function()
      if S.resize_pending then return end
      S.resize_pending = true
      vim.schedule(function()
        S.resize_pending = false
        if ui.buf_win_ok(S.lhs_win, S.lhs_buf) then
          render_lhs()
        end
        if ui.buf_win_ok(S.rhs_win, S.rhs_buf) then
          render_rhs()
        end
      end)
    end,
  })
  vim.api.nvim_create_autocmd("WinClosed", {
    group = group,
    callback = function(ev)
      local wid = tonumber(ev.match)
      if wid == S.lhs_win then S.lhs_win = nil end
      if wid == S.rhs_win then S.rhs_win = nil end
      if not S.lhs_win and not S.rhs_win and not ui.valid_buf(S.lhs_buf) and not ui.valid_buf(S.rhs_buf) then
        stop_timer("poll_timer")
        stop_timer("fs_timer")
        pcall(vim.api.nvim_del_augroup_by_name, RESIZE_AUGROUP)
      end
    end,
  })
end

local function on_lhs_cursor_moved()
  if S.suppress_sync or not ui.buf_win_ok(S.lhs_win, S.lhs_buf) then
    return
  end
  local rhs_missing = not ui.buf_win_ok(S.rhs_win, S.rhs_buf)
  if not S.first_row or not S.last_row then
    if rhs_missing then ensure_rhs_open(false); render_rhs() end
    return
  end
  local row = vim.api.nvim_win_get_cursor(S.lhs_win)[1]
  local clamped = math.max(S.first_row, math.min(S.last_row, row))
  local idx = S.line_map[clamped]
  if not idx then
    return
  end
  if clamped ~= row then
    set_cursor_silent(S.lhs_win, S.lhs_buf, clamped, 0)
  end
  if idx ~= S.selected_idx then
    S.selected_idx = idx
    if rhs_missing then ensure_rhs_open(false) end
    render_lhs()
    render_rhs()
  elseif rhs_missing then
    ensure_rhs_open(false)
    render_rhs()
  end
end

local function launch_interrogate_on_selected()
  local item = selected_item()
  if not item then
    ui.notify("Nothing selected to interrogate.", vim.log.levels.ERROR)
    return
  end
  require("munchkin.interrogate").open(nil, {
    repo = S.repo,
    focus_path = item.path,
    agent = S.sticky_agent,
    convo_id = S.sticky_convo,
  })
end

local function open_selected_file()
  local item = selected_item()
  if not item or item.kind ~= "file" then
    ui.notify("Select a file to open in an edit window.", vim.log.levels.INFO)
    return
  end
  windows.open_file(S.repo .. "/" .. item.path, "right", {
    source_win = S.lhs_win,
    source_buf = S.lhs_buf,
  })
end

local function select_path_in_flat(path)
  if not path then
    return false
  end
  for i, node in ipairs(S.flat_nodes or {}) do
    if node.path == path then
      S.selected_idx = i
      render_lhs()
      render_rhs()
      return true
    end
  end
  return false
end

local function jump_to_parent()
  local item = selected_item()
  if not item then
    return M.parent()
  end
  local view_dir = (S.view and S.view.view_dir) or "."
  if item.parent_path and item.parent_path ~= view_dir then
    return select_path_in_flat(item.parent_path)
  end
  return M.parent()
end

local function step_into_or_expand()
  local item = selected_item()
  if not item then
    return
  end
  if item.kind == "dir" and type(item.children) == "table" and #item.children > 0 then
    if S.collapsed[item.path] then
      S.collapsed[item.path] = nil
      rebuild_flat_nodes(item.path)
      render_lhs()
      render_rhs()
    elseif S.selected_idx < #(S.flat_nodes or {}) then
      S.selected_idx = S.selected_idx + 1
      render_lhs()
      render_rhs()
    end
  end
end

local function collapse_or_parent()
  local item = selected_item()
  if item and item.kind == "dir" and type(item.children) == "table" and #item.children > 0 and not S.collapsed[item.path] then
    S.collapsed[item.path] = true
    rebuild_flat_nodes(item.path)
    render_lhs()
    render_rhs()
    return true
  end
  local view_dir = (S.view and S.view.view_dir) or "."
  if item and item.parent_path and item.parent_path ~= view_dir then
    S.collapsed[item.parent_path] = true
    rebuild_flat_nodes(item.parent_path)
    render_lhs()
    render_rhs()
    return true
  end
  return M.parent()
end

local function setup_lhs_keymaps(buf)
  ui.map_buf(buf, {
    { "n", "<CR>", function()
      local item = selected_item()
      if not item then return end
      if item.kind == "dir" then
        M.toggle_fold()
      else
        focus_rhs()
      end
    end },
    { "n", "<Right>", step_into_or_expand },
    { "n", "<Left>",  collapse_or_parent },
    { "n", "\\",      jump_to_parent },
    { "n", "<Space>", function() M.toggle_queue() end },
    { "n", "o",       function() M.toggle_ignore() end },
    { "n", "c",       function() M.submit_queued() end },
    { "n", "a",       function() M.assess_all() end },
    { "n", "m",       function() M.cycle_agent() end },
    { "n", "i",       launch_interrogate_on_selected },
    { "n", "e",       open_selected_file },
    { "n", "R",       function() M.refresh() end },
    { "n", "r",       function() M.refresh() end },
    { "n", "q",       function() M.close() end },
    { "n", "<Tab>",   focus_rhs },
    { "n", "<LeftRelease>", function() vim.schedule(on_lhs_cursor_moved) end },
  }, { nowait = true })

  vim.api.nvim_create_autocmd("CursorMoved", { buffer = buf, callback = on_lhs_cursor_moved })
  ui.guard_win_chrome(buf, function() return S.lhs_win end, LHS_CHROME)
end

local function setup_rhs_keymaps(buf)
  ui.map_buf(buf, {
    { "n", "<Space>", function() M.toggle_queue() end },
    { "n", "o",       function() M.toggle_ignore() end },
    { "n", "c",       function() M.submit_queued() end },
    { "n", "a",       function() M.assess_all() end },
    { "n", "m",       function() M.cycle_agent() end },
    { "n", "i",       launch_interrogate_on_selected },
    { "n", "e",       open_selected_file },
    { "n", "<Left>",  focus_lhs },
    { "n", "<Tab>",   focus_lhs },
    { "n", "<Esc>",   focus_lhs, { nowait = false } },
    { "n", "R",       function() M.refresh() end },
    { "n", "q",       function() M.close() end },
  }, { nowait = true })

  ui.guard_win_chrome(buf, function() return S.rhs_win end, RHS_CHROME)
end

create_lhs_buf = function()
  local buf = ui.create_scratch_buf("munchkin://assess", "munchkin-assess", setup_lhs_keymaps)
  if S.repo then vim.b[buf].munchkin_repo = S.repo end
  return buf
end
create_rhs_buf = function()
  local buf = ui.create_scratch_buf("munchkin://assess-detail", "munchkin-assess-detail", setup_rhs_keymaps)
  if S.repo then vim.b[buf].munchkin_repo = S.repo end
  return buf
end

local function apply_view(data, select_path)
  local prev_path = select_path
  if not prev_path and S.view and S.view.view_dir == data.view_dir then
    local cur = selected_item()
    prev_path = cur and cur.path or nil
  end
  local init_key = tostring(S.repo or "") .. "::" .. tostring(data.view_dir or ".")
  local is_new_scope = (S.tree_init_key ~= init_key)
  S.view = data
  S.target_arg = data.view_dir or "."
  sync_sticky_session()

  if is_new_scope then
    S.tree_init_key = init_key
    S.collapsed = {}
    if not prev_path then
      S.selected_idx = 1
    end
    local tree = data.tree or data.children or {}
    if count_tree_nodes(tree) > 120 then
      mark_deep_collapsed(tree)
    end
  end
  rebuild_flat_nodes(prev_path)
end

local function mark_nodes_assessing(nodes, tset)
  for _, ch in ipairs(nodes or {}) do
    if tset[ch.path] then
      ch.assessing = true
    end
    if type(ch.children) == "table" then
      mark_nodes_assessing(ch.children, tset)
    end
  end
end

local function validate_dispatch_ready()
  if not S.repo then
    return false
  end
  sync_sticky_session()
  if not S.sticky_agent or not S.sticky_convo or S.sticky_convo == "" then
    ui.notify("No known agent sessions in .munchkin/.state.json yet.", vim.log.levels.ERROR)
    return false
  end
  if S.in_flight then
    ui.notify("assessment dispatch already in progress...")
    return false
  end
  return true
end

local function kick_assess_targets(targets, restore_queued)
  local clean = {}
  for _, t in ipairs(targets or {}) do
    local s = vim.trim(tostring(t or ""))
    if s ~= "" then
      table.insert(clean, s)
    end
  end
  if #clean == 0 or not validate_dispatch_ready() then
    return false
  end

  local repo, gen = S.repo, S.req_gen
  S.in_flight = true
  local tset = {}
  for _, t in ipairs(clean) do
    tset[t] = true
  end
  if S.view then
    mark_nodes_assessing(S.view.tree or S.view.children or {}, tset)
    if S.view.dir_eval and tset[S.view.dir_eval.path] then
      S.view.dir_eval.assessing = true
    end
  end
  render_lhs()
  render_rhs()

  local label = (#clean == 1) and clean[1] or string.format("%d targets", #clean)
  ui.notify(string.format("assessing %s via %s/%s...", label, tostring(S.sticky_agent), tostring(S.sticky_convo):sub(1, 8)))
  local args = {
    "assess", "run", "--repo", repo, "--target", clean[1],
    "--agent", tostring(S.sticky_agent), "--convo", tostring(S.sticky_convo),
  }
  if #clean > 1 or clean[1] ~= "." then
    table.insert(args, "--targets")
    for _, t in ipairs(clean) do
      table.insert(args, t)
    end
  end

  cli.run_async(args, function(ok, res)
    if gen == S.req_gen then
      S.in_flight = false
    end
    if gen ~= S.req_gen or repo ~= S.repo then
      return
    end
    if ok and type(res) == "table" and res.ok then
      ui.notify(string.format("dispatched assessment (%d file(s))", tonumber(res.file_count) or 0))
    else
      if restore_queued and next(S.queued) == nil then
        S.queued = restore_queued
      end
      local err = (type(res) == "table" and res.error) or res or "assessment dispatch failed"
      ui.notify(err, vim.log.levels.ERROR)
    end
    if ui.valid_buf(S.lhs_buf) or ui.valid_buf(S.rhs_buf) then
      M.refresh()
    end
  end)
  return true
end

function M.cd(rel_path)
  if not S.repo then
    return false
  end
  local target = tostring(rel_path or ".")
  local ok, data = cli.run_sync({ "assess", "view", "--repo", S.repo, "--target", target })
  if not ok or type(data) ~= "table" or not data.ok then
    ui.notify(type(data) == "table" and data.error or data, vim.log.levels.ERROR)
    return false
  end
  apply_view(data, data.target_kind == "file" and data.target or nil)
  render_lhs()
  render_rhs()
  sync_poll_timer()
  return true
end

function M.parent()
  if not S.view or not is_present(S.view.parent_dir) then
    return false
  end
  local cur_dir = S.view.view_dir
  local ok = M.cd(S.view.parent_dir)
  if ok and cur_dir then
    select_path_in_flat(cur_dir)
  end
  return ok
end

function M.toggle_fold()
  local item = selected_item()
  if not item or item.kind ~= "dir" or type(item.children) ~= "table" or #item.children == 0 then
    return false
  end
  if S.collapsed[item.path] then
    S.collapsed[item.path] = nil
  else
    S.collapsed[item.path] = true
  end
  rebuild_flat_nodes(item.path)
  render_lhs()
  render_rhs()
  return true
end

local function expand_queued_path(nodes, anc_path)
  if anc_path == ((S.view and S.view.view_dir) or S.target_arg or ".") then
    local kids = (S.view and S.view.tree) or (S.view and S.view.children) or {}
    S.queued[anc_path] = nil
    for _, ch in ipairs(kids) do
      if not ch.ignored then
        S.queued[ch.path] = true
      end
    end
    return true
  end
  for _, ch in ipairs(nodes or {}) do
    if ch.path == anc_path then
      S.queued[anc_path] = nil
      for _, sub in ipairs(type(ch.children) == "table" and ch.children or {}) do
        if not sub.ignored then
          S.queued[sub.path] = true
        end
      end
      return true
    end
    if type(ch.children) == "table" and expand_queued_path(ch.children, anc_path) then
      return true
    end
  end
  return false
end

local function is_strict_ancestor(anc, desc)
  if anc == "." then
    return desc ~= "."
  end
  return desc:sub(1, #anc + 1) == (anc .. "/")
end

function M.toggle_queue()
  local item = selected_item()
  if not item then
    ui.notify("Nothing selected to queue.", vim.log.levels.ERROR)
    return false
  end
  if item.ignored then
    ui.notify("Target is ignored ([i]) — press 'o' to unignore first.", vim.log.levels.INFO)
    return false
  end
  local scope_root = (S.view and S.view.view_dir) or S.target_arg or "."
  local tree = (S.view and S.view.tree) or (S.view and S.view.children) or {}
  if S.queued[item.path] then
    S.queued[item.path] = nil
  elseif S.queued[scope_root] or is_covered_by_queued_ancestor(item.path) then
    -- Expand queued ancestor(s) along the path to item.path so siblings remain queued while item.path toggles off.
    for _ = 1, 64 do
      local expanded = false
      for qpath, active in pairs(vim.deepcopy(S.queued)) do
        if active and (qpath == scope_root or is_strict_ancestor(qpath, item.path)) then
          expand_queued_path(tree, qpath)
          expanded = true
          break
        end
      end
      if not expanded then
        break
      end
    end
    S.queued[item.path] = nil
  else
    -- Remove redundant descendants if queueing a parent folder.
    for qpath, _ in pairs(vim.deepcopy(S.queued)) do
      if is_strict_ancestor(item.path, qpath) then
        S.queued[qpath] = nil
      end
    end
    S.queued[item.path] = true
  end
  render_lhs()
  render_rhs()
  return true
end

function M.toggle_ignore()
  local item = selected_item()
  if not item or not S.repo then
    ui.notify("Nothing selected to ignore.", vim.log.levels.ERROR)
    return false
  end
  if item.ignored_inherited and not item.ignored_direct then
    ui.notify(string.format("Ignored via parent '%s/' — press 'o' on parent to unignore.", s_str(item.ignored_by)), vim.log.levels.INFO)
    return false
  end
  local ok, data = cli.run_sync({ "assess", "ignore", "--repo", S.repo, "--target", item.path })
  if not ok or type(data) ~= "table" or data.ok == false then
    local msg = (type(data) == "table" and data.error) or data or "Failed to toggle ignore flag."
    ui.notify(tostring(msg), vim.log.levels.ERROR)
    return false
  end
  if data.ignored == true then
    S.queued[item.path] = nil
    for qpath, _ in pairs(vim.deepcopy(S.queued)) do
      if is_strict_ancestor(item.path, qpath) then
        S.queued[qpath] = nil
      end
    end
  end
  return M.refresh()
end

function M.submit_queued()
  local targets = collect_queued_targets()
  if #targets == 0 then
    ui.notify("No targets queued — press <Space> to toggle queue, or 'a' to queue all.", vim.log.levels.INFO)
    return false
  end
  if not validate_dispatch_ready() then
    return false
  end
  local prev_queued = vim.deepcopy(S.queued)
  S.queued = {}
  local ok = kick_assess_targets(targets, prev_queued)
  if not ok then
    S.queued = prev_queued
    render_lhs()
    render_rhs()
  end
  return ok
end

function M.assess_all()
  local root_target = (S.view and S.view.view_dir) or S.target_arg or "."
  if S.queued[root_target] then
    S.queued = {}
  else
    S.queued = { [root_target] = true }
  end
  render_lhs()
  render_rhs()
  return true
end

function M.assess_selected()
  local item = selected_item()
  if not item then
    ui.notify("Nothing selected to assess.", vim.log.levels.ERROR)
    return false
  end
  return kick_assess_targets({ item.path })
end

function M.cycle_agent()
  local sessions = (S.view and S.view.sessions) or {}
  if #sessions == 0 then
    ui.notify("No known agent sessions in .munchkin/.state.json yet.", vim.log.levels.ERROR)
    return false
  end
  local cur_idx = 0
  for i, sess in ipairs(sessions) do
    if sess.agent == S.sticky_agent and sess.convo_id == S.sticky_convo then
      cur_idx = i
      break
    end
  end
  local nxt = sessions[(cur_idx % #sessions) + 1]
  S.sticky_agent = tostring(nxt.agent or "agy")
  S.sticky_convo = tostring(nxt.convo_id or "")
  render_lhs()
  render_rhs()
  return true
end

function M.refresh()
  if not S.repo or (not ui.valid_buf(S.lhs_buf) and not ui.valid_buf(S.rhs_buf)) then
    return false
  end
  local ok, data = cli.run_sync({ "assess", "view", "--repo", S.repo, "--target", S.target_arg or "." })
  if ok and type(data) == "table" and data.ok and data.initialized then
    if ui.valid_buf(S.lhs_buf) then vim.b[S.lhs_buf].munchkin_repo = S.repo end
    if ui.valid_buf(S.rhs_buf) then vim.b[S.rhs_buf].munchkin_repo = S.repo end
    apply_view(data)
    render_lhs()
    render_rhs()
    sync_poll_timer()
    return true
  end
  return false
end

function M._on_fs_change()
  if (not ui.valid_buf(S.lhs_buf) and not ui.valid_buf(S.rhs_buf)) or S.in_flight then
    return
  end
  stop_timer("fs_timer")
  local gen = S.req_gen
  local t = vim.uv.new_timer()
  if not t then
    return
  end
  S.fs_timer = t
  t:start(200, 0, vim.schedule_wrap(function()
    if S.fs_timer == t then
      stop_timer("fs_timer")
    end
    if gen ~= S.req_gen then
      return
    end
    if (ui.valid_buf(S.lhs_buf) or ui.valid_buf(S.rhs_buf)) and not S.in_flight and vim.fn.getcmdwintype() == "" then
      M.refresh()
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
  stop_timer("fs_timer")
  stop_timer("poll_timer")
  pcall(vim.api.nvim_del_augroup_by_name, RESIZE_AUGROUP)
  S.req_gen = S.req_gen + 1
  S.in_flight = false
  if ui.buf_win_ok(S.rhs_win, S.rhs_buf) then close_or_blank(S.rhs_win, S.rhs_owned) end
  if ui.buf_win_ok(S.lhs_win, S.lhs_buf) then close_or_blank(S.lhs_win, true) end
  if ui.valid_buf(S.rhs_buf) then pcall(vim.api.nvim_buf_delete, S.rhs_buf, { force = true }) end
  if ui.valid_buf(S.lhs_buf) then pcall(vim.api.nvim_buf_delete, S.lhs_buf, { force = true }) end
  S.lhs_win, S.rhs_win, S.lhs_buf, S.rhs_buf, S.rhs_owned = nil, nil, nil, nil, false
  S.line_map, S.flat_nodes, S.queued = {}, {}, {}
  S.view, S.selected_idx, S.tree_init_key = nil, 1, nil
end

function M.open(target, opts)
  opts = opts or {}
  local repo = cli.repo_root()
  local req_target = (target and vim.trim(tostring(target)) ~= "") and vim.trim(tostring(target)) or "."
  local ok, data = cli.run_sync({ "assess", "view", "--repo", repo, "--target", req_target })
  if not ok then
    ui.notify(data, vim.log.levels.ERROR)
    return nil
  end
  if not data.initialized then
    ui.notify("Munchkin is not initialized in " .. repo, vim.log.levels.ERROR)
    return nil
  end

  if S.repo ~= repo or ui.buf_win_ok(S.lhs_win, S.lhs_buf) or ui.buf_win_ok(S.rhs_win, S.rhs_buf) then
    if ui.valid_win(S.lhs_win) and vim.api.nvim_win_get_tabpage(S.lhs_win) ~= vim.api.nvim_get_current_tabpage() then
      M.close()
    end
  end
  S.req_gen = S.req_gen + 1
  S.in_flight = false
  S.repo = repo
  S.queued = {}
  S.selected_idx = 1
  S.view = nil
  S.tree_init_key = nil
  apply_view(data, data.target_kind == "file" and data.target or nil)

  local lhs_ok, rhs_ok = ui.buf_win_ok(S.lhs_win, S.lhs_buf), ui.buf_win_ok(S.rhs_win, S.rhs_buf)
  if lhs_ok or rhs_ok then
    ensure_lhs_open(true)
    ensure_rhs_open(false)
  else
    S.lhs_win, S.rhs_win, S.rhs_owned = nil, nil, false
    S.lhs_buf, S.rhs_buf = create_lhs_buf(), create_rhs_buf()
    ensure_lhs_open(true)
    ensure_rhs_open(false)
  end

  if ui.valid_buf(S.lhs_buf) then vim.b[S.lhs_buf].munchkin_repo = repo end
  if ui.valid_buf(S.rhs_buf) then vim.b[S.rhs_buf].munchkin_repo = repo end
  if ui.valid_win(S.lhs_win) and ui.valid_win(S.rhs_win) then
    local cols = vim.o.columns
    local normal_wins = 0
    for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
      local cfg = vim.api.nvim_win_get_config(w)
      if not (cfg and cfg.relative and cfg.relative ~= "") then
        normal_wins = normal_wins + 1
      end
    end
    if cols >= 100 then
      local want_lhs = math.min(60, math.max(52, math.floor(cols * 0.45)))
      local rem = math.max(24, cols - want_lhs - 1)
      local want_rhs = (normal_wins <= 2) and rem or math.max(40, math.floor(rem * 0.78))
      pcall(vim.api.nvim_win_set_width, S.lhs_win, want_lhs)
      pcall(vim.api.nvim_win_set_width, S.rhs_win, want_rhs)
    end
  end
  setup_resize_autocmd()
  render_lhs()
  render_rhs()
  if ui.buf_win_ok(S.lhs_win, S.lhs_buf) then
    pcall(vim.api.nvim_set_current_win, S.lhs_win)
  end
  sync_poll_timer()

  if opts.run_now == true then
    kick_assess_targets({ data.target })
  end
  return S.lhs_buf, S.rhs_buf
end

return M
