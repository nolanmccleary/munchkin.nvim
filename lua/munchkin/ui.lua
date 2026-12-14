local config = require("munchkin.config")

local M = {}

local hl_cache_key = nil
local hl_au_ready = false
local cmp_ft_done = false
local NS_RAIL = vim.api.nvim_create_namespace("MunchkinBoxRail")

local TAB_COLORS = {
  issues = function(o) return o.color_pending or "#6366f1" end,
  staged = function(o) return o.color_staged or "#14b8a6" end,
  fixed  = function(o) return o.color_fixed  or "#22c55e" end,
}

function M.notify(msg, level)
  vim.notify("munchkin: " .. (type(msg) == "table" and vim.inspect(msg) or tostring(msg)), level or vim.log.levels.INFO)
end

function M.valid_buf(b)
  return b ~= nil and vim.api.nvim_buf_is_valid(b)
end

function M.valid_win(w)
  return w ~= nil and vim.api.nvim_win_is_valid(w)
end

function M.buf_win_ok(win, buf)
  return M.valid_win(win)
    and M.valid_buf(buf)
    and vim.api.nvim_win_get_tabpage(win) == vim.api.nvim_get_current_tabpage()
    and vim.api.nvim_win_get_buf(win) == buf
end

function M.apply_highlights(active_key)
  if not hl_au_ready then
    hl_au_ready = true
    vim.api.nvim_create_autocmd("ColorScheme", {
      group = vim.api.nvim_create_augroup("MunchkinUiHl", { clear = true }),
      callback = function() hl_cache_key = nil end,
    })
  end

  local o = config.options
  local pending_fg = o.color_pending or "#6366f1"
  local staged_fg  = o.color_staged  or "#14b8a6"
  local fixed_fg   = o.color_fixed   or "#22c55e"
  local cursor_fg  = o.color_cursor  or "#eab308"
  local key = active_key or "issues"
  local sig = table.concat({ pending_fg, staged_fg, fixed_fg, cursor_fg, key }, "|")
  if hl_cache_key == sig then
    return
  end
  hl_cache_key = sig

  local active_fg = (TAB_COLORS[key] or TAB_COLORS.issues)(o)
  local defs = {
    MunchkinPending     = { fg = pending_fg },
    MunchkinPendingBold = { fg = pending_fg, bold = true },
    MunchkinStaged      = { fg = staged_fg },
    MunchkinStagedBold  = { fg = staged_fg, bold = true },
    MunchkinFixed       = { fg = fixed_fg },
    MunchkinFixedBold   = { fg = fixed_fg, bold = true },
    MunchkinCursor      = { fg = cursor_fg, bold = true },
    MunchkinDrop        = { fg = "#ef4444", bold = true },
    MunchkinTabInactive = { link = "Comment" },
    MunchkinTitle       = { link = "Title" },
    MunchkinMuted       = { link = "Comment" },
    MunchkinBorder      = { link = "FloatBorder" },
    MunchkinMetaVal     = { link = "Identifier" },
    MunchkinFile        = { link = "Directory" },
    MunchkinBody        = { link = "Normal" },
    MunchkinBoxDim      = { link = "Comment" },
    MunchkinSection     = { fg = active_fg, bold = true },
    MunchkinBadge       = { fg = active_fg, bold = true },
    MunchkinQueued      = { fg = cursor_fg, bold = true },
    MunchkinTabActive   = { fg = active_fg, bold = true, underline = true },
  }
  for name, spec in pairs(defs) do
    vim.api.nvim_set_hl(0, name, spec)
  end
end

function M.configure_win(win, overrides)
  if not M.valid_win(win) then
    return
  end
  local base_opts = {
    number = false,
    relativenumber = false,
    signcolumn = "no",
    foldcolumn = "0",
    colorcolumn = "",
    spell = false,
    list = false,
    fillchars = "eob: ",
  }
  for k, v in pairs(overrides or {}) do
    base_opts[k] = v
  end
  for k, v in pairs(base_opts) do
    pcall(vim.api.nvim_set_option_value, k, v, { scope = "local", win = win })
  end
end

function M.guard_win_chrome(buf, get_win, overrides, on_enter)
  vim.api.nvim_create_autocmd("WinEnter", {
    buffer = buf,
    callback = function()
      local function enforce()
        local w = get_win()
        if M.buf_win_ok(w, buf) then
          M.configure_win(w, overrides)
          if on_enter then
            on_enter()
          end
        end
      end
      enforce()
      vim.schedule(enforce)
    end,
  })
end

function M.create_scratch_buf(name, ft, on_setup)
  for _, b in ipairs(vim.api.nvim_list_bufs()) do
    if M.valid_buf(b) then
      local bname = vim.api.nvim_buf_get_name(b)
      if bname == name or (not name:find("://", 1, true) and bname:sub(-#name - 1) == "/" .. name) then
        pcall(vim.api.nvim_buf_delete, b, { force = true })
      end
    end
  end
  local buf = vim.api.nvim_create_buf(false, true)
  vim.bo[buf].buftype = "nofile"
  vim.bo[buf].bufhidden = "wipe"
  vim.bo[buf].swapfile = false
  vim.bo[buf].filetype = ft
  pcall(vim.api.nvim_buf_set_name, buf, name)
  if on_setup then
    on_setup(buf)
  end
  return buf
end

local function str_w(s)
  return vim.api.nvim_strwidth(s:find("\t", 1, true) and s:gsub("\t", "  ") or s)
end

function M.clip_display(str, max_w)
  local s = tostring(str or ""):gsub("\r?\n", " "):gsub("\r", " "):gsub("\t", "  ")
  if max_w <= 0 then
    return ""
  end
  local sw = str_w(s)
  if sw <= max_w then
    return s
  end
  if max_w == 1 then
    return "…"
  end
  local limit = max_w - 1
  if s:match("^[ -~]*$") then
    return s:sub(1, limit) .. "…"
  end
  local pos = vim.str_utf_pos(s)
  local cut = 0
  for i = 1, #pos do
    local b1 = pos[i + 1] and (pos[i + 1] - 1) or #s
    local w = str_w(s:sub(1, b1))
    if w > limit then
      break
    end
    cut = b1
  end
  local head = cut > 0 and s:sub(1, cut) or ""
  -- Do not leave a dangling trailing ZWJ (U+200D) if a ZWJ sequence was clipped mid-join.
  if head:sub(-3) == "\226\128\141" then
    head = head:sub(1, -4)
  end
  return head .. "…"
end

function M.pad_display(str, target_w)
  local clipped = M.clip_display(str, target_w)
  return clipped .. string.rep(" ", math.max(0, target_w - str_w(clipped)))
end

function M.wrap_text(text, max_w)
  local width = math.max(16, max_w or 64)
  local out = {}
  for _, raw in ipairs(vim.split(tostring(text or ""), "\n", { plain = true })) do
    local clean = raw:gsub("%s+$", "")
    if clean == "" then
      table.insert(out, "")
    elseif str_w(clean) <= width then
      table.insert(out, clean)
    else
      local indent = clean:match("^(%s*)") or ""
      local rest = clean:sub(#indent + 1)
      local bullet = rest:match("^([-*•]%s+)") or rest:match("^(%d+[.)]%s+)") or ""
      local first_prefix = indent .. bullet
      local cont_prefix = indent .. string.rep(" ", str_w(bullet))
      local body_text = rest:sub(#bullet + 1)
      if bullet ~= "" and str_w(first_prefix) >= width - 4 then
        first_prefix, cont_prefix, body_text = "", "  ", clean:gsub("^%s+", "")
      elseif str_w(cont_prefix) >= width - 8 then
        cont_prefix = "  "
      end
      local cur = first_prefix
      local has_word = false
      for w in body_text:gmatch("%S+") do
        has_word = true
        local empty_line = (cur == first_prefix or cur == cont_prefix or cur == "")
        local sep = empty_line and "" or " "
        local candidate = cur .. sep .. w
        if str_w(candidate) <= width then
          cur = candidate
        else
          if not empty_line then
            table.insert(out, cur)
            cur = cont_prefix
          end
          if str_w(cur .. w) <= width then
            cur = cur .. w
          else
            local pos = vim.str_utf_pos(w)
            for i = 1, #pos do
              local ch = w:sub(pos[i], pos[i + 1] and (pos[i + 1] - 1) or #w)
              local joined = cur .. ch
              if str_w(joined) > width and cur ~= "" and cur ~= cont_prefix then
                table.insert(out, cur)
                cur = cont_prefix .. ch
              else
                cur = joined
              end
            end
          end
        end
      end
      if has_word and cur ~= "" then
        table.insert(out, cur)
      elseif not has_word then
        table.insert(out, M.clip_display(clean, width))
      end
    end
  end
  return out
end

function M.new_builder()
  local lines, hls = {}, {}
  local B = { lines = lines, hls = hls }

  function B:add(segs)
    local parts, col, row = {}, 0, #lines
    for _, seg in ipairs(segs) do
      local t = tostring(seg.text or "")
      if #t > 0 then
        table.insert(parts, t)
        if seg.group then
          table.insert(hls, { row = row, col_start = col, col_end = col + #t, group = seg.group })
        end
        col = col + #t
      end
    end
    table.insert(lines, table.concat(parts))
    return #lines
  end

  function B:blank()
    table.insert(lines, "")
    return #lines
  end

  function B:section(bar_hl, heading, text, max_w)
    self:blank()
    self:add({ { text = "  ┃ ", group = bar_hl }, { text = heading, group = "MunchkinSection" } })
    local s = vim.trim(tostring(text or ""))
    if s == "" then
      self:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = "(none)", group = "MunchkinMuted" } })
      return
    end
    for _, wl in ipairs(M.wrap_text(s, max_w)) do
      self:add({ { text = "  │ ", group = "MunchkinBorder" }, { text = wl, group = "MunchkinBody" } })
    end
  end

  function B:checkbox(checked, label, note, checked_hl)
    if checked then
      return self:add({ { text = string.format("  [x] %s   ● queued", label), group = checked_hl } })
    end
    local segs = {
      { text = "  [ ]", group = "MunchkinBoxDim" },
      { text = " " .. label, group = "MunchkinBody" },
    }
    if note and note ~= "" then
      table.insert(segs, { text = "   " .. note, group = "MunchkinMuted" })
    end
    return self:add(segs)
  end

  function B:flush(buf, ns, opts)
    opts = opts or {}
    local marks = M._apply_extmarks(buf, ns, lines, hls, opts)
    return lines, marks
  end

  return B
end

function M._apply_extmarks(buf, ns, lines, hls, opts)
  vim.api.nvim_buf_clear_namespace(buf, ns, 0, -1)
  local suffix_from = opts.suffix_from_row
  for _, h in ipairs(hls) do
    local line = lines[h.row + 1] or ""
    local cend = (h.col_end == nil or h.col_end == -1) and #line or math.min(h.col_end, #line)
    local is_sfx = suffix_from ~= nil and h.row >= suffix_from
    if h.col_start < cend then
      pcall(vim.api.nvim_buf_set_extmark, buf, ns, h.row, h.col_start, {
        end_col = cend,
        hl_group = h.group,
        right_gravity = is_sfx,
        end_right_gravity = false,
      })
    end
  end
end

function M.capture_snapshot(lines, hls, header_line, footer_line)
  local prefix, suffix, p_hls, s_hls = {}, {}, {}, {}
  for i = 1, header_line do
    prefix[i] = lines[i]
  end
  for i = footer_line, #lines do
    table.insert(suffix, lines[i])
  end
  for _, h in ipairs(hls) do
    if h.row + 1 <= header_line then
      table.insert(p_hls, h)
    elseif h.row + 1 >= footer_line then
      table.insert(s_hls, {
        offset = (h.row + 1) - footer_line,
        col_start = h.col_start,
        col_end = h.col_end,
        group = h.group,
      })
    end
  end
  return {
    prefix = prefix,
    suffix = suffix,
    p_hls = p_hls,
    s_hls = s_hls,
  }
end

function M.apply_box_rails(buf, start_line, end_line)
  if not M.valid_buf(buf) then
    return
  end
  vim.api.nvim_buf_clear_namespace(buf, NS_RAIL, 0, -1)
  if not start_line or not end_line or start_line > end_line then
    return
  end
  for r = start_line - 1, end_line - 1 do
    pcall(vim.api.nvim_buf_set_extmark, buf, NS_RAIL, r, 0, {
      virt_text = { { "  │ ", "MunchkinBorder" } },
      virt_text_pos = "inline",
      right_gravity = false,
    })
  end
end

function M.sync_editable(buf, ns, snap, needle, fallback_text, on_update)
  local lines = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
  local p_len, s_len = #snap.prefix, #snap.suffix
  local ok = (#lines >= p_len + s_len + 1)
  if ok then
    for i = 1, p_len do
      if lines[i] ~= snap.prefix[i] then ok = false; break end
    end
  end
  if ok then
    local off = #lines - s_len
    for i = 1, s_len do
      if lines[off + i] ~= snap.suffix[i] then ok = false; break end
    end
  end

  if ok then
    local body = {}
    for i = p_len + 1, #lines - s_len do
      table.insert(body, lines[i])
    end
    local msg_end = #lines - s_len
    M.apply_box_rails(buf, p_len + 1, msg_end)
    on_update(table.concat(body, "\n"), p_len, msg_end, false)
    return
  end

  local h_idx, f_idx
  local start_search = math.max(1, math.min(#lines, p_len))
  for i = start_search, #lines do
    if lines[i]:find(needle, 1, true) then
      h_idx = i
      break
    end
  end
  if not h_idx then
    for i = 1, start_search - 1 do
      if lines[i]:find(needle, 1, true) then
        h_idx = i
        break
      end
    end
  end
  local end_search = math.max(1, #lines - math.max(0, s_len - 1))
  local min_foot = (h_idx and h_idx + 1) or 1
  for i = end_search, min_foot, -1 do
    if lines[i]:find("└─", 1, true) then
      f_idx = i
      break
    end
  end
  local body = {}
  if h_idx and f_idx then
    local expected_hdr = snap.prefix[p_len] or ""
    if expected_hdr ~= "" and #lines[h_idx] > #expected_hdr and lines[h_idx]:sub(1, #expected_hdr) == expected_hdr then
      table.insert(body, lines[h_idx]:sub(#expected_hdr + 1))
    end
    for i = h_idx + 1, f_idx - 1 do
      table.insert(body, lines[i])
    end
    local foot_line = lines[f_idx]
    local fp = foot_line:find("  └─", 1, true) or foot_line:find("└─", 1, true)
    if fp and fp > 1 then
      local tail_frag = foot_line:sub(1, fp - 1)
      if #body > 0 then
        body[#body] = body[#body] .. tail_frag
      else
        table.insert(body, tail_frag)
      end
    end
    if #body == 0 then body = { "" } end
  else
    body = vim.split(tostring(fallback_text or ""), "\n", { plain = true })
    if #body == 0 then body = { "" } end
  end

  local rebuilt = {}
  vim.list_extend(rebuilt, snap.prefix)
  vim.list_extend(rebuilt, body)
  vim.list_extend(rebuilt, snap.suffix)

  local footer_row = p_len + #body + 1
  local was_mod = vim.bo[buf].modifiable
  vim.bo[buf].modifiable = true
  vim.api.nvim_buf_set_lines(buf, 0, -1, false, rebuilt)
  vim.bo[buf].modifiable = was_mod

  local all_hls = {}
  vim.list_extend(all_hls, snap.p_hls)
  for _, sh in ipairs(snap.s_hls) do
    table.insert(all_hls, {
      row = footer_row - 1 + sh.offset,
      col_start = sh.col_start,
      col_end = sh.col_end,
      group = sh.group,
    })
  end
  M._apply_extmarks(buf, ns, rebuilt, all_hls, { suffix_from_row = footer_row - 1 })
  M.apply_box_rails(buf, p_len + 1, p_len + #body)
  on_update(table.concat(body, "\n"), p_len, p_len + #body, true)
end

function M.disable_insert_plugins(buf)
  if not M.valid_buf(buf) then
    return
  end
  vim.b[buf].autopairs_enabled = false
  vim.b[buf].minipairs_disable = true
  vim.b[buf].completion = false
  local ok_cmp, cmp = pcall(require, "cmp")
  if ok_cmp and type(cmp) == "table" and type(cmp.setup) == "table" then
    if not cmp_ft_done and type(cmp.setup.filetype) == "function" then
      cmp_ft_done = true
      pcall(cmp.setup.filetype, { "munchkin-detail", "munchkin-compose", "munchkin-issues", "munchkin-interrogate", "munchkin-assess", "munchkin-assess-detail" }, { enabled = false })
    end
    if type(cmp.setup.buffer) == "function" then
      pcall(vim.api.nvim_buf_call, buf, function() pcall(cmp.setup.buffer, { enabled = false }) end)
    end
    if type(cmp.abort) == "function" then
      pcall(cmp.abort)
    end
  end
end

function M.setup_editable_keymaps(buf, opts)
  M.disable_insert_plugins(buf)
  local function install_insert()
    if not M.valid_buf(buf) then return end
    local function on_cr()
      if opts.can_submit_insert() then
        vim.schedule(opts.on_submit)
        return vim.api.nvim_replace_termcodes("<Esc>", true, false, true)
      end
      return "\r"
    end
    vim.keymap.set("i", "<CR>", on_cr, { buffer = buf, silent = true, expr = true })
    vim.keymap.set("i", "<kEnter>", on_cr, { buffer = buf, silent = true, expr = true })
    vim.keymap.set("i", "<S-CR>", "<CR>", { buffer = buf, silent = true })
    vim.keymap.set("i", "<C-j>", "<CR>", { buffer = buf, silent = true })
  end

  install_insert()
  for _, key in ipairs({ "i", "a", "A", "I", "o", "O" }) do
    vim.keymap.set("n", key, function()
      if opts.can_edit_direct() and vim.bo[buf].modifiable then
        vim.api.nvim_feedkeys(key, "ni", false)
      elseif opts.jump_to_editable() then
        vim.api.nvim_feedkeys((key == "a" or key == "A") and "A" or "i", "ni", false)
      end
    end, { buffer = buf, silent = true, nowait = true })
  end

  vim.api.nvim_create_autocmd("InsertEnter", {
    buffer = buf,
    callback = function()
      M.disable_insert_plugins(buf)
      install_insert()
      vim.schedule(function()
        if M.valid_buf(buf) then
          M.disable_insert_plugins(buf)
          install_insert()
        end
      end)
    end,
  })
end

function M.map_buf(buf, maps, base_opts)
  for _, entry in ipairs(maps) do
    local o = vim.tbl_extend("force", { buffer = buf, silent = true }, base_opts or {}, entry[4] or {})
    vim.keymap.set(entry[1], entry[2], entry[3], o)
  end
end

return M
