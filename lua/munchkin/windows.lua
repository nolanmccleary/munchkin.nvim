local M = {}

local SIDEBAR_FILETYPES = {
  oil = true,
  ["munchkin-board"] = true,
  ["munchkin-issues"] = true,
  ["munchkin-detail"] = true,
  ["munchkin-compose"] = true,
  ["munchkin-interrogate"] = true,
  ["munchkin-assess"] = true,
  ["munchkin-assess-detail"] = true,
  qf = true,
}

local function is_floating_win(win)
  if not vim.api.nvim_win_is_valid(win) then
    return false
  end
  local cfg = vim.api.nvim_win_get_config(win)
  return type(cfg) == "table" and cfg.relative ~= nil and cfg.relative ~= ""
end

local function is_sidebar_win(win)
  if not vim.api.nvim_win_is_valid(win) then
    return false
  end
  return SIDEBAR_FILETYPES[vim.bo[vim.api.nvim_win_get_buf(win)].filetype] == true
end

local function compute_width(win, explicit_width)
  if explicit_width and explicit_width > 0 then
    return explicit_width
  end
  return math.max(35, math.floor(vim.api.nvim_win_get_width(win or 0) / 2))
end

local function pick_target_window(candidates)
  table.sort(candidates, function(a, b)
    local pa, pb = vim.api.nvim_win_get_position(a), vim.api.nvim_win_get_position(b)
    return (pa[2] == pb[2]) and (pa[1] < pb[1]) or (pa[2] < pb[2])
  end)
  if #candidates == 0 then
    return nil
  end
  if #candidates == 1 then
    return candidates[1]
  end

  local letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
  local msg = {}
  for i, w in ipairs(candidates) do
    local name = vim.fn.fnamemodify(vim.api.nvim_buf_get_name(vim.api.nvim_win_get_buf(w)), ":t")
    table.insert(msg, string.format("%s:%s", letters:sub(i, i), name ~= "" and name or "[No Name]"))
  end
  vim.notify("Pick target → " .. table.concat(msg, "  |  "), vim.log.levels.INFO)
  pcall(vim.cmd, "redraw")

  local ok_ch, raw_ch = pcall(vim.fn.getcharstr)
  local ch = ok_ch and tostring(raw_ch or "") or ""
  if ch == "" or ch == "\27" or ch == "\3" then
    return nil
  end
  local idx = letters:find(ch:upper(), 1, true)
  return (idx and idx <= #candidates) and candidates[idx] or nil
end

local function first_nonfloating_win()
  local cur = vim.api.nvim_get_current_win()
  if vim.api.nvim_win_is_valid(cur) and not is_floating_win(cur) then
    return cur
  end
  for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
    if not is_floating_win(w) then
      return w
    end
  end
  return cur
end

local function open_side_vsplit(side, buf, width, anchor_win)
  local orig_win = (anchor_win and vim.api.nvim_win_is_valid(anchor_win) and not is_floating_win(anchor_win))
    and anchor_win
    or first_nonfloating_win()
  local tab = vim.api.nvim_win_get_tabpage(orig_win)
  if tab ~= vim.api.nvim_get_current_tabpage() then
    pcall(vim.api.nvim_set_current_tabpage, tab)
  end
  local target_buf = (buf and vim.api.nvim_buf_is_valid(buf)) and buf or vim.api.nvim_win_get_buf(orig_win)
  local new_win = vim.api.nvim_open_win(target_buf, true, { split = side, win = orig_win })
  if width ~= false then
    pcall(vim.api.nvim_win_set_width, new_win, compute_width(orig_win, width))
  end
  return new_win
end

function M.open_lhs_vsplit(buf, width, anchor_win)
  return open_side_vsplit("left", buf, width, anchor_win)
end

function M.open_rhs_vsplit(buf, width, anchor_win)
  return open_side_vsplit("right", buf, width, anchor_win)
end

function M.open_file(path, mode, opts)
  opts = opts or {}
  local normal, any = {}, {}
  for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
    if not is_floating_win(w) then
      local w_buf = vim.api.nvim_win_get_buf(w)
      if w ~= opts.source_win and w_buf ~= opts.source_buf and not is_sidebar_win(w) then
        table.insert(any, w)
        if vim.bo[w_buf].buftype == "" then
          table.insert(normal, w)
        end
      end
    end
  end
  local candidates = (#normal > 0) and normal or any

  local target
  local created_split = false
  if #candidates == 0 then
    local base_win = first_nonfloating_win()
    if vim.api.nvim_win_is_valid(base_win) then
      pcall(vim.api.nvim_set_current_win, base_win)
    end
    local ok_sp, sp_err = pcall(vim.cmd, "botright vsplit")
    if not ok_sp then
      vim.notify("munchkin: failed to open split: " .. tostring(sp_err), vim.log.levels.ERROR)
      return nil
    end
    target = vim.api.nvim_get_current_win()
    created_split = true
  else
    target = pick_target_window(candidates)
  end
  if not target or not vim.api.nvim_win_is_valid(target) then
    return nil
  end

  pcall(vim.api.nvim_set_current_win, target)
  local escaped = vim.fn.fnameescape(path)
  local prev_sr = vim.o.splitright
  local ok_open, open_err = pcall(function()
    if not created_split and (mode == "left" or mode == "right") then
      vim.o.splitright = (mode == "right")
      vim.cmd("vsplit " .. escaped)
    else
      vim.cmd("edit " .. escaped)
    end
  end)
  vim.o.splitright = prev_sr
  if not ok_open then
    vim.notify("munchkin: failed to open file: " .. tostring(open_err), vim.log.levels.ERROR)
    return nil
  end
  local opened_win = vim.api.nvim_get_current_win()
  if opts.keep_focus and opts.source_win and vim.api.nvim_win_is_valid(opts.source_win) then
    pcall(vim.api.nvim_set_current_win, opts.source_win)
  end
  return opened_win
end

return M
