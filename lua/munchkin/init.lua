local cli = require("munchkin.cli")
local commands = require("munchkin.commands")
local config = require("munchkin.config")

local M = {
  _did_setup = false,
  _watcher = nil,
}

function M.defaults()
  return vim.deepcopy(config.defaults)
end

function M.stop_watcher()
  if M._watcher then
    pcall(function() M._watcher:stop() end)
    pcall(function() M._watcher:close() end)
    M._watcher = nil
  end
end

function M.ensure_watcher(repo_root)
  if not config.options.watch then
    return
  end
  local m_dir = repo_root .. "/.munchkin"
  if not vim.uv.fs_stat(m_dir) then
    return
  end
  M.stop_watcher()
  local handle = vim.uv.new_fs_event()
  if not handle then
    return
  end
  local ok = pcall(function()
    handle:start(m_dir, { recursive = true }, vim.schedule_wrap(function()
      if vim.fn.getcmdwintype() == "" then
        pcall(vim.cmd, "checktime")
      end
    end))
  end)
  if ok then
    M._watcher = handle
  else
    pcall(function() handle:close() end)
  end
end

function M.setup(opts)
  config.setup(opts)
  commands.register()

  local repo = cli.repo_root()
  if config.options.auto_init and not vim.uv.fs_stat(repo .. "/.munchkin") then
    cli.run_sync({ "init", "--repo", repo })
  end
  M.ensure_watcher(repo)

  local group = vim.api.nvim_create_augroup("MunchkinWatch", { clear = true })
  vim.api.nvim_create_autocmd({ "BufEnter", "FocusGained" }, {
    group = group,
    pattern = { "*.yaml" },
    callback = function(args)
      if args.file:find("/.munchkin/", 1, true) then
        if vim.fn.getcmdwintype() == "" then
          pcall(vim.cmd, "checktime")
        end
      end
    end,
  })

  M._did_setup = true
end

return M
