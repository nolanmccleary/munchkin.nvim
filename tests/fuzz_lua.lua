-- Seed-reproducible headless Lua fuzz suite for munchkin.

local SEED = tonumber(vim.env.MUNCHKIN_FUZZ_SEED) or 42
local SCALE = math.max(1, tonumber(vim.env.MUNCHKIN_FUZZ_SCALE) or 1)
math.randomseed(SEED)

local munchkin = require("munchkin")
if not munchkin._did_setup then
  munchkin.setup({ watch = false })
end
local config = require("munchkin.config")
local cli = require("munchkin.cli")
local ui = require("munchkin.ui")
local board = require("munchkin.board")
local assess = require("munchkin.assess")
local interrogate = require("munchkin.interrogate")
local issue = require("munchkin.issue")

local orig_notify = vim.notify
vim.notify = function() end

local failures = {}
local buckets = {}
local function fail(surface, idx, msg)
  buckets[surface] = (buckets[surface] or 0) + 1
  table.insert(failures, string.format("[%s #%s] %s", surface, tostring(idx), tostring(msg)))
end

local function pick(arr)
  return arr[math.random(1, #arr)]
end

local BAD_ARGS = {
  "",
  "abc",
  "-999",
  "0 1 -all",
  "nonexistent",
  "--bad-flag",
  "1 2 3 4",
  "onlyone",
}

local FUZZ_STRINGS = {
  "",
  "simple ascii text with spaces and punctuation!",
  "tabs\tand\nnewlines\nand   trailing   spaces  ",
  "日本語テスト文字列とASCII混在",
  "e\204\129co\204\136le\204\130 NFD combining marks",
  "\240\159\145\168\226\128\141\240\159\146\187 ZWJ emoji sequence \240\159\154\128",
  "box └─ prefix and ─ border inside text │ bar",
  "superlongunbrokenword_" .. string.rep("x", 90),
  "- bullet item one\n2) numbered item with UTF-8 café naïve résumé",
  string.rep(" ", 40),
}

local tmp = vim.fn.tempname() .. "_lua_fuzz"
vim.fn.mkdir(tmp, "p")
vim.system({ "git", "init", tmp }, { text = true }):wait()
local orig_cwd = vim.fn.getcwd()
vim.fn.chdir(tmp)
cli.run_sync({ "init", "--repo", tmp })

-- 1. Fuzz ui width/clipping/padding/wrapping/builder helpers
for i = 1, 150 * SCALE do
  local s = pick(FUZZ_STRINGS)
  local w_clip = math.random(0, 25)
  local ok_c, clipped = pcall(ui.clip_display, s, w_clip)
  if not ok_c or type(clipped) ~= "string" then
    fail("ui.clip_display", i, clipped)
  elseif w_clip == 0 and clipped ~= "" then
    fail("ui.clip_display", i, "width 0 should return empty")
  elseif w_clip >= 1 then
    local dw = vim.api.nvim_strwidth(clipped)
    if dw > w_clip then
      fail("ui.clip_display", i, string.format("width exceeded: %d > %d for %q", dw, w_clip, s))
    end
    if clipped:find("[\r\n]") then
      fail("ui.clip_display", i, "clipped string contains newline")
    end
  end

  local w_pad = math.random(1, 25)
  local ok_p, padded = pcall(ui.pad_display, s, w_pad)
  if not ok_p or type(padded) ~= "string" then
    fail("ui.pad_display", i, padded)
  else
    local dw = vim.api.nvim_strwidth(padded)
    if dw ~= w_pad then
      fail("ui.pad_display", i, string.format("pad width mismatch: %d ~= %d", dw, w_pad))
    end
  end

  local w_wrap = math.random(16, 42)
  local ok_w, wrapped = pcall(ui.wrap_text, s, w_wrap)
  if not ok_w or type(wrapped) ~= "table" then
    fail("ui.wrap_text", i, wrapped)
  end

  local ok_b, err_b = pcall(function()
    local B = ui.new_builder()
    B:add({ { text = "  ┃ ", group = "MunchkinSection" }, { text = s, group = "MunchkinBody" } })
    B:blank()
    B:section("MunchkinBorder", "Hdr", s, w_wrap)
    B:checkbox((i % 2 == 0), s, s, "MunchkinQueued")
  end)
  if not ok_b then
    fail("ui.new_builder", i, err_b)
  end
end

-- 2. Fuzz ui.sync_editable with box-drawing "└─" inside body text and header mutations
do
  local ns = vim.api.nvim_create_namespace("MunchkinFuzzSync")
  local buf = vim.api.nvim_create_buf(false, true)
  local hls = {
    { row = 0, col_start = 2, col_end = 15, group = "MunchkinSection" },
    { row = 2, col_start = 2, col_end = 10, group = "MunchkinBorder" },
  }
  local header = "  ┌── Your Message ──"
  local footer = "  └──────────────────"
  for i = 1, 60 * SCALE do
    local body_line = pick({
      "hello └─ inline box chars",
      "e\204\129 \240\159\145\168\226\128\141\240\159\146\187 edit",
      "multi\n└─ nested line",
      "plain message " .. tostring(i),
    })
    local body_lines = vim.split(body_line, "\n", { plain = true })
    local init_lines = { header }
    for _, l in ipairs(body_lines) do table.insert(init_lines, l) end
    table.insert(init_lines, footer)
    local snap = ui.capture_snapshot(init_lines, {
      { row = 0, col_start = 2, col_end = 15, group = "MunchkinSection" },
      { row = #init_lines - 1, col_start = 2, col_end = 10, group = "MunchkinBorder" },
    }, 1, #init_lines)

    -- Mutate either body or simulate accidental header/footer trim
    local mutated = vim.deepcopy(init_lines)
    if i % 3 == 0 then
      mutated[1] = "  ┌── Your Message !!"
    elseif i % 3 == 1 and #mutated >= 3 then
      mutated[2] = "edited └─ " .. tostring(i)
    end
    vim.api.nvim_buf_set_lines(buf, 0, -1, false, mutated)
    local captured = nil
    local ok_s, err_s = pcall(ui.sync_editable, buf, ns, snap, "── Your Message", "fallback", function(txt)
      captured = txt
    end)
    if not ok_s or type(captured) ~= "string" then
      fail("ui.sync_editable", i, err_s or "captured not string")
    end
  end
  pcall(vim.api.nvim_buf_delete, buf, { force = true })
end

-- 3. Fuzz vim.NIL resilience across board, assess, interrogate, and issue views
do
  local orig_run_sync = cli.run_sync
  local orig_repo_root = cli.repo_root
  cli.repo_root = function() return tmp end

  local nil_status_full = {
    ok = true,
    initialized = true,
    paused = false,
    sessions = {
      {
        agent = "agy",
        convo_id = "c1",
        run_state = vim.NIL,
        model = vim.NIL,
        cwd = vim.NIL,
        paused = vim.NIL,
        window_id = vim.NIL,
      },
    },
    issues = {
      {
        id = 0,
        bucket = "issues",
        title = vim.NIL,
        summary = vim.NIL,
        fix = vim.NIL,
        staging = vim.NIL,
        staging_comments = vim.NIL,
        files_touched = vim.NIL,
        agent = "agy",
        convo_id = "c1",
        assignee_agent = vim.NIL,
        assignee_convo_id = vim.NIL,
        history = vim.NIL,
        convo_log = vim.NIL,
      },
    },
  }

  local nil_assess_view = {
    ok = true,
    target = ".",
    target_kind = "dir",
    entries = {
      {
        path = ".",
        kind = "dir",
        intent_score = vim.NIL,
        bug_confidence = vim.NIL,
        combined_health = vim.NIL,
        summary = vim.NIL,
        stale = vim.NIL,
        missing_understanding = vim.NIL,
      },
    },
    tree = {
      {
        path = "a.py",
        name = "a.py",
        kind = "file",
        intent_score = vim.NIL,
        bug_confidence = vim.NIL,
        combined_health = vim.NIL,
        stale = vim.NIL,
        children = {},
      },
    },
    agents = { { agent = "agy", convo_id = "c1", model = vim.NIL } },
    pending = vim.NIL,
  }

  for i = 1, 15 * SCALE do
    cli.run_sync = function(args)
      local sub = args and args[1]
      if sub == "status" then
        return true, vim.deepcopy(nil_status_full), nil_status_full
      elseif sub == "assess" then
        return true, vim.deepcopy(nil_assess_view), nil_assess_view
      elseif sub == "interrogate" then
        local st = {
          ok = true,
          session = (i % 2 == 0) and vim.NIL or {
            session_id = "s-nil",
            scope = "repo",
            status = "awaiting_user",
            round = 1,
            max_rounds = 20,
            current_question = vim.NIL,
            note = vim.NIL,
            summary = vim.NIL,
            target = vim.NIL,
          },
          intent = vim.NIL,
        }
        return true, st, st
      end
      return true, { ok = true }, { ok = true }
    end

    local ok1, e1 = pcall(board.open, pick({ "issues", "staged", "fixed" }))
    if not ok1 then fail("vim.NIL.board", i, e1) end
    pcall(board.close)

    local ok2, e2 = pcall(issue.open)
    if not ok2 then fail("vim.NIL.issue", i, e2) end
    pcall(issue.close)

    local ok3, e3 = pcall(assess.open, ".", { interactive = (i % 2 == 0) })
    if not ok3 then fail("vim.NIL.assess", i, e3) end
    pcall(assess.close)

    local ok4, e4 = pcall(interrogate.open, 0)
    if not ok4 then fail("vim.NIL.interrogate", i, e4) end
    pcall(interrogate.close)
  end

  cli.run_sync = orig_run_sync
  cli.repo_root = orig_repo_root
end

-- 4. Fuzz config.setup with PRNG choices
for i = 1, 50 * SCALE do
  local ok, err = pcall(config.setup, {
    watch = (math.random() < 0.5),
    auto_init = false,
    headless_skip_permissions = (math.random() < 0.5),
    color_pending = "#6366f1",
    color_staged = "#14b8a6",
    color_fixed = "#22c55e",
    color_cursor = "#eab308",
    python_cmd = (math.random() < 0.34) and "python3" or nil,
  })
  if not ok then
    fail("config.setup", i, err)
  end
end

-- 5. Fuzz buffer path inference and malformed command arguments
local cmds = { "MunchkinStage", "MunchkinProcess", "MunchkinApprove", "MunchkinReopen", "MunchkinTransfer", "MunchkinDiff" }
for i = 1, 40 * SCALE do
  local cmd = pick(cmds)
  local arg = pick(BAD_ARGS)
  if cmd == "MunchkinStage" or cmd == "MunchkinProcess" then
    arg = (math.random() < 0.5) and "" or "nonexistent_id"
  end
  local ok, err = pcall(vim.cmd, cmd .. (arg ~= "" and (" " .. arg) or ""))
  if not ok then
    fail(cmd, i, err)
  end
end

-- 6. Fuzz watcher start/stop cycles
for i = 1, 20 * SCALE do
  local ok1, e1 = pcall(munchkin.ensure_watcher, tmp)
  local ok2, e2 = pcall(munchkin.stop_watcher)
  if not ok1 then fail("ensure_watcher", i, e1) end
  if not ok2 then fail("stop_watcher", i, e2) end
end

vim.fn.chdir(orig_cwd)
vim.fn.delete(tmp, "rf")
vim.notify = orig_notify

if #failures > 0 then
  io.stderr:write("LUA_FUZZ_BUCKET_SUMMARY:\n")
  for k, v in pairs(buckets) do
    io.stderr:write(string.format("  %s: %d\n", k, v))
  end
  io.stderr:write(table.concat(failures, "\n") .. "\n")
  vim.cmd("cquit 1")
end

print(string.format("LUA_FUZZ_OK seed=%d scale=%d", SEED, SCALE))
