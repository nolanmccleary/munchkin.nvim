if vim.fn.has("nvim-0.10") ~= 1 then
  vim.notify("munchkin requires Neovim >= 0.10", vim.log.levels.ERROR)
  return
end

if vim.g.loaded_munchkin then
  return
end
vim.g.loaded_munchkin = 1

local function _ensure_default_setup()
  local munchkin = require("munchkin")
  if not munchkin._did_setup then
    munchkin.setup()
  end
end

if vim.v.vim_did_enter == 0 then
  vim.api.nvim_create_autocmd("VimEnter", {
    group = vim.api.nvim_create_augroup("MunchkinPluginAutoSetup", { clear = true }),
    once = true,
    callback = _ensure_default_setup,
  })
else
  _ensure_default_setup()
end
