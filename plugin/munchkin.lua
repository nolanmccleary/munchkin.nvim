if vim.fn.has("nvim-0.10") ~= 1 then
  vim.notify("munchkin requires Neovim >= 0.10", vim.log.levels.ERROR)
  return
end

if vim.g.loaded_munchkin then
  return
end
vim.g.loaded_munchkin = 1

local munchkin = require("munchkin")
if not munchkin._did_setup then
  munchkin.setup()
end
