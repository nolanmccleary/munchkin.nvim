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
    local ok_sys, res = pcall(function()
      return vim.system({ py, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" }, { text = true, timeout = 5000 }):wait()
    end)
    local ver = (ok_sys and res and vim.trim(res.stdout or "")) or ""
    local maj, min = ver:match("^(%d+)%.(%d+)")
    if maj and min and (tonumber(maj) > 3 or (tonumber(maj) == 3 and tonumber(min) >= 10)) then
      vim.health.ok("Python " .. ver .. " (" .. py .. ")")
    else
      vim.health.error("Python >= 3.10 required; found " .. (ver ~= "" and ver or "unknown"))
    end
  else
    vim.health.error("Configured python_cmd not executable: " .. tostring(py))
  end

  local has_agy = vim.fn.executable("agy") == 1
  local has_claude = vim.fn.executable("claude") == 1
  if has_agy then
    vim.health.ok("Antigravity CLI (agy) found in PATH")
  elseif has_claude then
    vim.health.info("Antigravity CLI (agy) not found in PATH (optional; Claude Code available)")
  end
  if has_claude then
    vim.health.ok("Claude Code CLI (claude) found in PATH")
  elseif has_agy then
    vim.health.info("Claude Code CLI (claude) not found in PATH (optional; agy available)")
  end
  if not has_agy and not has_claude then
    vim.health.warn("Neither Antigravity (agy) nor Claude Code (claude) CLI found in PATH (headless dispatch unavailable)")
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
  if not ok then
    vim.health.error("Munchkin CLI status check failed in " .. repo .. ": " .. tostring(type(data) == "table" and (data.error or vim.json.encode(data)) or data))
  elseif type(data) == "table" and data.initialized then
    local c = type(data.counts) == "table" and data.counts or {}
    vim.health.ok(string.format(
      "Repo initialized (%s): paused=%s, issues=%d, staged=%d, fixed=%d",
      repo,
      tostring(data.paused == true),
      tonumber(c.issues) or 0,
      tonumber(c.staged) or 0,
      tonumber(c.fixed) or 0
    ))
  else
    vim.health.info("Munchkin not initialized in " .. repo .. " (run :MunchkinInit)")
  end
end

return M
