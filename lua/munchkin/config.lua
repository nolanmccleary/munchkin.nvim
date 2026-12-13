local M = {}

M.defaults = {
  python_cmd = "python3",
  auto_init = false,
  watch = true,
  headless_skip_permissions = false,
  color_pending = "#6366f1",
  color_staged = "#14b8a6",
  color_fixed = "#22c55e",
  color_cursor = "#eab308",
}

M.options = vim.deepcopy(M.defaults)

function M.setup(opts)
  M.options = vim.tbl_deep_extend("force", vim.deepcopy(M.defaults), opts or {})
  return M.options
end

return M
