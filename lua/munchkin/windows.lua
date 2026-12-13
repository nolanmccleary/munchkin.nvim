local M = {}

local SIDEBAR_FILETYPES = {
  oil = true,
  ["munchkin-board"] = true,
  ["munchkin-issues"] = true,
  ["munchkin-detail"] = true,
  ["munchkin-compose"] = true,
  qf = true,
}

local function is_sidebar_win(win)
  if not vim.api.nvim_win_is_valid(win) then
    return false
  end
  local buf = vim.api.nvim_win_get_buf(win)
  return SIDEBAR_FILETYPES[vim.bo[buf].filetype] == true
end

local function compute_lhs_width(win, explicit_width)
  if explicit_width and explicit_width > 0 then
    return explicit_width
  end
  local cur_w = vim.api.nvim_win_get_width(win or 0)
  return math.max(35, math.floor(cur_w / 2))
end

local function sort_wins_lr(wins)
  table.sort(wins, function(a, b)
    local pa = vim.api.nvim_win_get_position(a)
    local pb = vim.api.nvim_win_get_position(b)
    if pa[2] == pb[2] then
      return pa[1] < pb[1]
    end
    return pa[2] < pb[2]
  end)
  return wins
end

local function pick_target_window(candidates)
  sort_wins_lr(candidates)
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

  local c = tostring(vim.fn.getcharstr() or ""):upper()
  local idx = letters:find(c, 1, true)
  if not idx or idx > #candidates then
    return nil
  end
  return candidates[idx]
end

local function open_side_vsplit(side, buf, width)
  local orig_win = vim.api.nvim_get_current_win()
  local target_w = compute_lhs_width(orig_win, width)
  local prev_sr = vim.o.splitright
  vim.o.splitright = (side == "right")
  vim.cmd((side == "right") and "rightbelow vsplit" or "leftabove vsplit")
  vim.o.splitright = prev_sr

  local new_win = vim.api.nvim_get_current_win()
  if buf and vim.api.nvim_buf_is_valid(buf) then
    vim.api.nvim_win_set_buf(new_win, buf)
  end
  pcall(vim.api.nvim_win_set_width, new_win, target_w)
  return new_win
end

function M.open_lhs_vsplit(buf, width)
  return open_side_vsplit("left", buf, width)
end

function M.open_rhs_vsplit(buf, width)
  return open_side_vsplit("right", buf, width)
end

function M.open_file(path, mode, opts)
  opts = opts or {}
  local normal, any = {}, {}
  for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
    local w_buf = vim.api.nvim_win_get_buf(w)
    if w ~= opts.source_win and w_buf ~= opts.source_buf and not is_sidebar_win(w) then
      table.insert(any, w)
      if vim.bo[w_buf].buftype == "" then
        table.insert(normal, w)
      end
    end
  end
  local candidates = (#normal > 0) and normal or any

  local target
  if #candidates == 0 then
    vim.cmd("botright vsplit")
    target = vim.api.nvim_get_current_win()
  else
    target = pick_target_window(candidates)
  end

  if not target then
    return nil
  end

  vim.api.nvim_set_current_win(target)
  local escaped = vim.fn.fnameescape(path)
  if mode == "left" or mode == "right" then
    local prev_sr = vim.o.splitright
    vim.o.splitright = (mode == "right")
    vim.cmd("vsplit " .. escaped)
    vim.o.splitright = prev_sr
  else
    vim.cmd("edit " .. escaped)
  end
  local opened_win = vim.api.nvim_get_current_win()
  if opts.keep_focus and opts.source_win and vim.api.nvim_win_is_valid(opts.source_win) then
    vim.api.nvim_set_current_win(opts.source_win)
  end
  return opened_win
end

return M
