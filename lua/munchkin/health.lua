local cli = require("munchkin.cli")
local config = require("munchkin.config")

local M = {}

function M.check()
  vim.health.start("munchkin")

  if vim.fn.has("nvim-0.10") == 1 then
    vim.health.ok("Neovim >= 0.10")
  else
    vim.health.error("munchkin requires Neovim >= 0.10")
  end

  local py = config.options.python_cmd or "python3"
  if vim.fn.executable(py) == 1 then
    local res = vim.system({ py, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" }, { text = true }):wait()
    local ver = vim.trim(res.stdout or "")
    local maj, min = ver:match("^(%d+)%.(%d+)")
    if maj and min and (tonumber(maj) > 3 or (tonumber(maj) == 3 and tonumber(min) >= 10)) then
      vim.health.ok("Python " .. ver .. " (" .. py .. ")")
    else
      vim.health.error("Python >= 3.10 required; found " .. (ver ~= "" and ver or "unknown"))
    end
  else
    vim.health.error("Configured python_cmd not executable: " .. py)
  end

  if vim.fn.executable("agy") == 1 then
    vim.health.ok("Antigravity CLI (agy) found in PATH")
  else
    vim.health.warn("Antigravity CLI (agy) not found in PATH (headless dispatch unavailable)")
  end

  local adapters = {}
  for _, bin in ipairs({ "tmux", "kitten", "wezterm" }) do
    if vim.fn.executable(bin) == 1 then
      table.insert(adapters, bin)
    end
  end
  if #adapters > 0 then
    vim.health.ok("Terminal adapters available: " .. table.concat(adapters, ", "))
  else
    vim.health.warn("No controllable terminal adapter found in PATH (tmux, kitten, wezterm)")
  end

  local repo = cli.repo_root()
  local ok, data = cli.run_sync({ "status", "--repo", repo })
  if ok and type(data) == "table" and data.initialized then
    local c = data.counts or {}
    vim.health.ok(string.format(
      "Repo initialized (%s): paused=%s, issues=%d, staged=%d, fixed=%d",
      repo,
      tostring(data.paused),
      c.issues or 0,
      c.staged or 0,
      c.fixed or 0
    ))
  else
    vim.health.info("Munchkin not initialized in " .. repo .. " (run :MunchkinInit)")
  end
end

return M
