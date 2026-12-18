return function(T)
  local h = T.helpers
  local assess = require("munchkin.assess")
  local interrogate = require("munchkin.interrogate")
  local cli = require("munchkin.cli")

  local function feed_key(seq, flags, fire_cursor_moved)
    local keys = vim.api.nvim_replace_termcodes(seq, true, false, true)
    vim.api.nvim_feedkeys(keys, flags or "nx", false)
    if fire_cursor_moved ~= false and (seq == "j" or seq == "k") then
      vim.api.nvim_exec_autocmds("CursorMoved", { buffer = vim.api.nvim_get_current_buf() })
    end
  end

  local function run_py(code)
    local out = vim.system({ "python3", "-c", code }, { text = true }):wait()
    h.assert_eq(out.code, 0, "python helper failed: " .. tostring(out.stderr))
    return vim.trim(out.stdout or "")
  end

  local function usable_win_width(win)
    local info = vim.fn.getwininfo(win)[1]
    local textoff = (info and tonumber(info.textoff)) or 0
    return vim.api.nvim_win_get_width(win) - textoff
  end

  local function assert_no_line_overflow(win, buf, label)
    local w = usable_win_width(win)
    local lines = vim.api.nvim_buf_get_lines(buf, 0, -1, false)
    for i, ln in ipairs(lines) do
      local sw = vim.api.nvim_strwidth(ln)
      h.assert_true(
        sw <= w,
        string.format("%s line %d overflowed usable width %d (got %d): %s", label, i, w, sw, ln)
      )
    end
  end

  local function assert_all_tree_bars_unclipped(buf)
    local lines = vim.api.nvim_buf_get_lines(buf, 4, -1, false)
    local saw_row = false
    for _, ln in ipairs(lines) do
      if ln:find("[", 1, true) then
        saw_row = true
        local has_bar = (ln:find("[█░─]+%s+%d+%%") ~= nil)
          or (ln:find("──────────%s+%-%-") ~= nil)
          or (ln:find("░░░░░░░░░░%s+%.%.%.") ~= nil)
        h.assert_true(has_bar, "LHS tree row clipped bar/pct: " .. ln)
      end
    end
    h.assert_true(saw_row, "Expected at least one tree row in LHS buffer")
  end

  local function move_cursor_to_match(lhs_buf, lhs_win, pattern)
    for r, ln in ipairs(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false)) do
      if ln:find(pattern, 1, true) then
        vim.api.nvim_win_set_cursor(lhs_win, { r, 0 })
        vim.api.nvim_exec_autocmds("CursorMoved", { buffer = lhs_buf })
        return r
      end
    end
    error("Could not find row matching: " .. pattern)
  end

  T.describe("MunchkinAssess recursive tree explorer", function(it)
    it("preserves tree hierarchy, never auto-dispatches on -i, never clips bars on resize, and handles RHS Space/c/a/m", function()
      local repo = h.mk_tmp_git_repo("assess_ui")
      vim.fn.mkdir(repo .. "/Sources/Drawer", "p")
      vim.fn.mkdir(repo .. "/Sources/DrawerCore", "p")
      vim.fn.writefile({ "struct CanvasView {}" }, repo .. "/Sources/Drawer/CanvasView.swift")
      vim.fn.writefile({ "struct VeryLongToolbarControllerNameForResizeTest {}" }, repo .. "/Sources/Drawer/VeryLongToolbarControllerNameForResizeTest.swift")
      vim.fn.writefile({ "enum Palette {}" }, repo .. "/Sources/DrawerCore/Palette.swift")
      vim.fn.writefile({ "# Drawer Repo" }, repo .. "/README.md")
      vim.fn.chdir(repo)
      local msgs = h.capture_notify()

      vim.cmd("MunchkinInit")
      run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.register_session(Path(%q), "agy", "aaaa1111-bbbb-cccc-dddd-000000000000", terminal="tmux", window_id="%%1", run_state="idle")
store.register_session(Path(%q), "claude", "eeee2222-ffff-0000-1111-000000000000", terminal="kitty", window_id="7", run_state="idle")
store.record_assessment(Path(%q), entries=[
    {"path": "Sources/Drawer/CanvasView.swift", "intent_score": 50, "bug_confidence": 90, "summary": "Needs intent clarity", "intent_gaps": ["Why canvas zoom capped?"], "bug_risks": ["Unclamped scale"]},
    {"path": "README.md", "intent_score": 90, "bug_confidence": 90, "summary": "Clear README"},
], target=".", agent="agy", convo_id="aaaa1111-bbbb-cccc-dddd-000000000000")
]], cli.plugin_root() .. "/python", repo, repo, repo))

      -- Patch cli.run_async BEFORE opening `-i` so any accidental auto-dispatch fails immediately
      local async_calls = {}
      h.patch(cli, "run_async", function(args, cb)
        table.insert(async_calls, args)
        if args[1] == "assess" and args[2] == "run" then
          local targets_arg = {}
          local target_val = "."
          local ag_val, cv_val = "claude", "eeee2222-ffff-0000-1111-000000000000"
          local i = 3
          while i <= #args do
            if args[i] == "--target" then
              target_val = args[i + 1]
              i = i + 2
            elseif args[i] == "--agent" then
              ag_val = args[i + 1]
              i = i + 2
            elseif args[i] == "--convo" then
              cv_val = args[i + 1]
              i = i + 2
            elseif args[i] == "--targets" then
              i = i + 1
              while i <= #args and not vim.startswith(args[i], "--") do
                table.insert(targets_arg, args[i])
                i = i + 1
              end
            else
              i = i + 1
            end
          end
          local py_out = run_py(string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
t_list = %s
res = store.start_assessment(Path(%q), target=%q, targets=(t_list or None), agent=%q, convo_id=%q, preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"})
print(json.dumps(res))
]], cli.plugin_root() .. "/python", vim.json.encode(targets_arg), repo, target_val, ag_val, cv_val))
          cb(true, vim.json.decode(py_out))
        elseif args[1] == "interrogate" and args[2] == "start" then
          local py_out = run_py(string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
res = store.start_interrogation(Path(%q), agent=%q, convo_id=%q, focus_path=%q, preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"})
print(json.dumps({"ok": True, "session": res["session"], "intent_entries": res["intent_entries"]}))
]], cli.plugin_root() .. "/python", repo, args[6], args[8], args[10]))
          cb(true, vim.json.decode(py_out))
        end
      end)

      local prev_cols = vim.o.columns
      vim.o.columns = 120

      vim.cmd("MunchkinAssess -i")
      h.assert_eq(#async_calls, 0, ":MunchkinAssess -i must NEVER dispatch an assessment on open")

      local lhs_buf = vim.api.nvim_get_current_buf()
      local lhs_win = vim.api.nvim_get_current_win()
      h.assert_eq(vim.bo[lhs_buf].filetype, "munchkin-assess")
      local rhs_win, rhs_buf = nil, nil
      for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
        local b = vim.api.nvim_win_get_buf(w)
        if vim.bo[b].filetype == "munchkin-assess-detail" then
          rhs_win, rhs_buf = w, b
        end
      end
      h.assert_true(rhs_win ~= nil and rhs_buf ~= nil, "Expected RHS munchkin-assess-detail pane")

      -- Preserves nested file hierarchy simultaneously in the LHS tree
      local lhs_txt = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_contains(lhs_txt, "Sources/")
      h.assert_contains(lhs_txt, "Drawer/")
      h.assert_contains(lhs_txt, "CanvasView.swift")
      h.assert_contains(lhs_txt, "DrawerCore/")
      h.assert_contains(lhs_txt, "Palette.swift")
      h.assert_contains(lhs_txt, "README.md")
      h.assert_contains(lhs_txt, "claude/eeee2222")

      -- Strict non-clipping check initially AND after sliding divider narrow (36) and wide (72)
      assert_no_line_overflow(lhs_win, lhs_buf, "initial LHS")
      assert_no_line_overflow(rhs_win, rhs_buf, "initial RHS")
      assert_all_tree_bars_unclipped(lhs_buf)

      vim.api.nvim_win_set_width(lhs_win, 36)
      vim.api.nvim_exec_autocmds("WinResized", {})
      vim.wait(60, function() return false end, 20)
      assert_no_line_overflow(lhs_win, lhs_buf, "narrowed LHS (36)")
      assert_no_line_overflow(rhs_win, rhs_buf, "narrowed RHS")
      assert_all_tree_bars_unclipped(lhs_buf)

      vim.api.nvim_win_set_width(lhs_win, 72)
      vim.api.nvim_exec_autocmds("WinResized", {})
      vim.wait(60, function() return false end, 20)
      assert_no_line_overflow(lhs_win, lhs_buf, "widened LHS (72)")
      assert_no_line_overflow(rhs_win, rhs_buf, "widened RHS")
      assert_all_tree_bars_unclipped(lhs_buf)

      vim.api.nvim_win_set_width(lhs_win, 54)
      vim.api.nvim_exec_autocmds("WinResized", {})
      vim.wait(60, function() return false end, 20)

      -- <CR> on Sources/ collapses in place (preserving README.md & tree), then <CR> expands back
      move_cursor_to_match(lhs_buf, lhs_win, "Sources/")
      feed_key("<CR>", "mx")
      local folded_txt = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_true(folded_txt:find("CanvasView.swift", 1, true) == nil, "Expected collapsed Sources/ to hide descendants")
      h.assert_contains(folded_txt, "README.md")
      feed_key("<CR>", "mx")
      local unfolded_txt = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
      h.assert_contains(unfolded_txt, "CanvasView.swift")

      -- Inspect CanvasView.swift on RHS, and test `\` jumping up to parent dir `Drawer/`
      move_cursor_to_match(lhs_buf, lhs_win, "CanvasView.swift")
      local rhs_txt = table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n")
      h.assert_contains(rhs_txt, "Why canvas zoom capped?")
      h.assert_contains(rhs_txt, "Unclamped scale")

      feed_key("\\", "mx")
      local cur_line = vim.api.nvim_get_current_line()
      h.assert_contains(cur_line, "Drawer/")

      -- Interactive RHS: <Tab> focuses RHS; <Space> queues WITHOUT dispatching; `c` submits batch; `m` cycles model; `a` assesses all
      feed_key("<Tab>", "mx")
      h.assert_eq(vim.api.nvim_get_current_buf(), rhs_buf)
      feed_key("<Space>", "mx")
      h.assert_eq(#async_calls, 0, "<Space> must queue without immediately dispatching")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n"), "[x] Queued for batch")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n"), "[x]")

      feed_key("<Tab>", "mx")
      h.assert_eq(vim.api.nvim_get_current_buf(), lhs_buf)
      move_cursor_to_match(lhs_buf, lhs_win, "README.md")
      feed_key("<Tab>", "mx")
      h.assert_eq(vim.api.nvim_get_current_buf(), rhs_buf)
      feed_key("<Space>", "mx")
      feed_key("c", "mx")
      h.wait_for(1000, function() return #async_calls >= 1 end, "`c` from RHS did not submit queued assessment")
      h.assert_true(vim.tbl_contains(async_calls[1], "Sources/Drawer"))
      h.assert_true(vim.tbl_contains(async_calls[1], "README.md"))

      -- Switch model with `m` from RHS; `a` toggle-queues all WITHOUT dispatching until `c`
      feed_key("m", "mx")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n"), "agy/aaaa1111")
      feed_key("a", "mx")
      h.assert_eq(#async_calls, 1, "`a` must only queue all without dispatching")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n"), "ALL queued")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(rhs_buf, 0, -1, false), "\n"), "Queued (all)")
      -- Second `a` untoggles queue cleanly, then `a` + `c` submits batch for `.`
      feed_key("a", "mx")
      h.assert_true(table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n"):find("ALL queued", 1, true) == nil)
      feed_key("a", "mx")
      feed_key("c", "mx")
      h.wait_for(1000, function() return #async_calls >= 2 end, "`a` + `c` from RHS did not dispatch queued all")
      h.assert_eq(async_calls[2][6], ".")

      -- Complete assessment on disk & verify watcher refresh clears stale/pending cleanly
      run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.record_assessment(Path(%q), entries=[
    {"path": "Sources/Drawer/CanvasView.swift", "intent_score": 95, "bug_confidence": 95, "summary": "Verified"},
    {"path": "Sources/Drawer/VeryLongToolbarControllerNameForResizeTest.swift", "intent_score": 88, "bug_confidence": 90, "summary": "Verified"},
    {"path": "Sources/DrawerCore/Palette.swift", "intent_score": 90, "bug_confidence": 90, "summary": "Verified"},
    {"path": "README.md", "intent_score": 95, "bug_confidence": 95, "summary": "Verified"},
], target=".", agent="agy", convo_id="aaaa1111-bbbb-cccc-dddd-000000000000")
]], cli.plugin_root() .. "/python", repo))
      assess._on_fs_change()
      h.wait_for(1000, function()
        local t = table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n")
        return t:find("(4/4)", 1, true) ~= nil
      end, "Assess watcher did not refresh completed tree")

      -- Modify CanvasView.swift -> refresh flags `[stale]`
      vim.fn.writefile({ "struct CanvasView { let scale = 1 }" }, repo .. "/Sources/Drawer/CanvasView.swift")
      h.assert_true(assess.refresh())
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(lhs_buf, 0, -1, false), "\n"), "[stale]")

      -- `i` launches focused :MunchkinInterrogate on selected item
      feed_key("i", "mx")
      h.wait_for(1000, function() return vim.bo[vim.api.nvim_get_current_buf()].filetype == "munchkin-interrogate" end, "`i` in assess did not launch interrogate")
      interrogate.close()

      -- Scope cd/parent & assess_selected work cleanly too, and immediate `:MunchkinAssess README.md` dispatches right away
      h.assert_true(assess.cd("Sources"))
      h.assert_true(assess.parent())
      h.assert_true(assess.assess_selected())
      assess.close()

      vim.cmd("MunchkinAssess README.md")
      h.wait_for(1000, function() return #async_calls >= 4 end, ":MunchkinAssess README.md did not dispatch immediately")
      assess.close()

      -- Resolve pending_assessments from assess_selected() / :MunchkinAssess README.md before testing [i] ignore & cache restore
      run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.record_assessment(Path(%q), entries=[
    {"path": "Sources/Drawer/CanvasView.swift", "intent_score": 95, "bug_confidence": 95, "summary": "Verified"},
    {"path": "Sources/Drawer/VeryLongToolbarControllerNameForResizeTest.swift", "intent_score": 90, "bug_confidence": 90, "summary": "Verified"},
    {"path": "Sources/DrawerCore/Palette.swift", "intent_score": 90, "bug_confidence": 90, "summary": "Verified"},
    {"path": "README.md", "intent_score": 95, "bug_confidence": 95, "summary": "Verified"},
], target=".", agent="agy", convo_id="aaaa1111-bbbb-cccc-dddd-000000000000")
]], cli.plugin_root() .. "/python", repo))

      -- toggle_queue after assess_all excludes single item cleanly; submit_queued restores queue on failure
      local l2, r2 = assess.open(".", { interactive = true })
      h.assert_true(l2 ~= nil and r2 ~= nil)
      feed_key("<Tab>", "mx")
      feed_key("a", "mx")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(l2, 0, -1, false), "\n"), "ALL queued")
      -- Excluding README.md via toggle_queue drops ALL mode cleanly or removes README.md from queued items
      feed_key("<Tab>", "mx")
      move_cursor_to_match(l2, vim.api.nvim_get_current_win(), "README.md")
      feed_key("<Tab>", "mx")
      feed_key("<Space>", "mx")
      local lhs_after_excl = table.concat(vim.api.nvim_buf_get_lines(l2, 0, -1, false), "\n")
      h.assert_true(lhs_after_excl:find("ALL queued", 1, true) == nil, "Excluding an item after assess_all must drop ALL queued")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(r2, 0, -1, false), "\n"), "[ ] <Space> queue")

      -- Queue README.md again and fail dispatch -> queue is restored cleanly
      feed_key("<Space>", "mx")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(r2, 0, -1, false), "\n"), "[x] Queued for batch")
      local fail_done = false
      h.patch(cli, "run_async", function(_, cb)
        cb(false, "dispatch failure")
        fail_done = true
      end)
      feed_key("c", "mx")
      h.wait_for(1000, function() return fail_done end, "Failed submit_queued did not invoke callback")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(r2, 0, -1, false), "\n"), "[x] Queued for batch")

      -- Restore cli.run_async mock for persistent [i] ignore, a+c exclude-and-repeat, unignore, and 'e' edit
      local run_results = {}
      h.patch(cli, "run_async", function(args, cb)
        if args[1] == "assess" and args[2] == "run" then
          local targets_arg = {}
          local target_val = "."
          local ag_val, cv_val = "claude", "eeee2222-ffff-0000-1111-000000000000"
          local i = 3
          while i <= #args do
            if args[i] == "--target" then
              target_val = args[i + 1]
              i = i + 2
            elseif args[i] == "--agent" then
              ag_val = args[i + 1]
              i = i + 2
            elseif args[i] == "--convo" then
              cv_val = args[i + 1]
              i = i + 2
            elseif args[i] == "--targets" then
              i = i + 1
              while i <= #args and not vim.startswith(args[i], "--") do
                table.insert(targets_arg, args[i])
                i = i + 1
              end
            else
              i = i + 1
            end
          end
          local py_out = run_py(string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
t_list = %s
res = store.start_assessment(Path(%q), target=%q, targets=(t_list or None), agent=%q, convo_id=%q, preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"})
print(json.dumps(res))
]], cli.plugin_root() .. "/python", vim.json.encode(targets_arg), repo, target_val, ag_val, cv_val))
          local parsed = vim.json.decode(py_out)
          table.insert(run_results, parsed)
          cb(true, parsed)
        elseif args[1] == "assess" and args[2] == "ignore" then
          local target_val = ""
          local i = 3
          while i <= #args do
            if args[i] == "--target" then
              target_val = args[i + 1]
              i = i + 2
            else
              i = i + 1
            end
          end
          local py_out = run_py(string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
print(json.dumps(store.toggle_assess_ignore(Path(%q), %q)))
]], cli.plugin_root() .. "/python", repo, target_val))
          cb(true, vim.json.decode(py_out))
        end
      end)

      local function find_assess_panes()
        local lw, lb, rw, rb = nil, nil, nil, nil
        for _, w in ipairs(vim.api.nvim_tabpage_list_wins(0)) do
          local b = vim.api.nvim_win_get_buf(w)
          if vim.bo[b].filetype == "munchkin-assess" then
            lw, lb = w, b
          elseif vim.bo[b].filetype == "munchkin-assess-detail" then
            rw, rb = w, b
          end
        end
        return lw, lb, rw, rb
      end

      -- Press 'o' on README.md -> sets [i] in checkbox column, clears queue on README.md, updates RHS [ignored]
      local lw2, lb2, _, rb2 = find_assess_panes()
      h.assert_true(lw2 ~= nil and lb2 ~= nil and rb2 ~= nil, "Expected reopened assess panes")
      move_cursor_to_match(lb2, lw2, "README.md")
      feed_key("o", "mx")
      h.wait_for(1000, function()
        return table.concat(vim.api.nvim_buf_get_lines(lb2, 0, -1, false), "\n"):find("[i] README.md", 1, true) ~= nil
      end, "Expected [i] ignore flag on README.md row")
      local lhs_ign_txt = table.concat(vim.api.nvim_buf_get_lines(lb2, 0, -1, false), "\n")
      h.assert_contains(lhs_ign_txt, "[i] README.md")
      local rhs_ign_txt = table.concat(vim.api.nvim_buf_get_lines(rb2, 0, -1, false), "\n")
      h.assert_contains(rhs_ign_txt, "[i] Ignored")
      h.assert_true(rhs_ign_txt:find("[x] Queued for batch", 1, true) == nil, "Ignoring README.md must clear its queue marker")

      -- <Space> on an [i] row must NOT queue it
      feed_key("<Space>", "mx")
      local rhs_after_space = table.concat(vim.api.nvim_buf_get_lines(rb2, 0, -1, false), "\n")
      h.assert_true(rhs_after_space:find("[x] Queued for batch", 1, true) == nil, "<Space> must refuse queueing an [i] node")

      -- Close & reopen -> [i] flag persists across sessions; 'a' + 'c' skips ignored README.md while keeping [i]
      assess.close()
      assess.open(".", { interactive = true })
      local lw3, lb3, _, rb3 = find_assess_panes()
      h.assert_true(lw3 ~= nil and lb3 ~= nil and rb3 ~= nil, "Expected assess panes after reopen")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(lb3, 0, -1, false), "\n"), "[i] README.md")

      local before_runs = #run_results
      feed_key("a", "mx")
      feed_key("c", "mx")
      h.wait_for(1000, function() return #run_results > before_runs end, "Expected a+c to dispatch assess run")
      h.assert_true(run_results[#run_results].skipped_ignored >= 1, "Expected start_assessment to skip [i] README.md")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(lb3, 0, -1, false), "\n"), "[i] README.md")

      -- Complete the dispatched run (for the 3 active files only); ignored README.md retains [i]
      run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.record_assessment(Path(%q), entries=[
    {"path": "Sources/Drawer/CanvasView.swift", "intent_score": 95, "bug_confidence": 95, "summary": "Verified"},
    {"path": "Sources/Drawer/VeryLongToolbarControllerNameForResizeTest.swift", "intent_score": 90, "bug_confidence": 90, "summary": "Verified"},
    {"path": "Sources/DrawerCore/Palette.swift", "intent_score": 90, "bug_confidence": 90, "summary": "Verified"},
], target=".", agent="agy", convo_id="aaaa1111-bbbb-cccc-dddd-000000000000")
]], cli.plugin_root() .. "/python", repo))
      assess.refresh()

      -- Press 'o' again on README.md -> unignores and restores cached 95% score immediately
      move_cursor_to_match(lb3, lw3, "README.md")
      feed_key("o", "mx")
      h.wait_for(1000, function()
        local txt = table.concat(vim.api.nvim_buf_get_lines(lb3, 0, -1, false), "\n")
        return txt:find("[ ] README.md", 1, true) ~= nil and txt:find("[i] README.md", 1, true) == nil
      end, "Expected 'o' to clear [i] flag on README.md")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(rb3, 0, -1, false), "\n"), "95%")

      -- <Left> inside an unrolled section collapses its enclosing parent dir cleanly
      move_cursor_to_match(lb3, lw3, "CanvasView.swift")
      feed_key("<Left>", "mx")
      local lhs_collapsed_drawer = table.concat(vim.api.nvim_buf_get_lines(lb3, 0, -1, false), "\n")
      h.assert_true(lhs_collapsed_drawer:find("CanvasView.swift", 1, true) == nil, "<Left> inside CanvasView.swift should collapse Drawer/")
      h.assert_contains(vim.api.nvim_get_current_line(), "Drawer/")

      -- <Left> again on collapsed Drawer/ collapses enclosing Sources/
      feed_key("<Left>", "mx")
      local lhs_collapsed_sources = table.concat(vim.api.nvim_buf_get_lines(lb3, 0, -1, false), "\n")
      h.assert_true(lhs_collapsed_sources:find("Drawer/", 1, true) == nil, "<Left> on collapsed Drawer/ should collapse Sources/")
      h.assert_true(lhs_collapsed_sources:find("DrawerCore/", 1, true) == nil)
      h.assert_contains(vim.api.nvim_get_current_line(), "Sources/")

      -- <Right> re-expands Sources/, and <Left> in RHS returns focus to LHS
      feed_key("<Right>", "mx")
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(lb3, 0, -1, false), "\n"), "Drawer/")
      feed_key("<Tab>", "mx")
      h.assert_eq(vim.api.nvim_get_current_buf(), rb3)
      feed_key("<Left>", "mx")
      h.assert_eq(vim.api.nvim_get_current_buf(), lb3)

      -- 'e' opens the selected file cleanly
      move_cursor_to_match(lb3, lw3, "README.md")
      feed_key("e", "mx")
      h.assert_contains(vim.api.nvim_buf_get_name(0), "README.md")

      assess.close()
      vim.o.columns = prev_cols
      local _ = msgs
    end)
  end)
end
