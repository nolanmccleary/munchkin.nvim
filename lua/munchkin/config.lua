local M = {}

M.defaults = {
  python_cmd = "python3",
  auto_init = false,
  watch = true,
  headless_skip_permissions = false,
}

M.options = vim.deepcopy(M.defaults)

function M.setup(opts)
  M.options = vim.tbl_deep_extend("force", vim.deepcopy(M.defaults), opts or {})
  return M.options
end

return M
