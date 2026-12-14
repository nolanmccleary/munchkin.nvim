return function(T)
  local h = T.helpers
  local interrogate = require("munchkin.interrogate")
  local board = require("munchkin.board")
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

  T.describe("MunchkinInterrogate modal and intent corpus", function(it)
    it("runs repo picker -> active y/n/note/obsolete callout -> early stop -> done card", function()
      local repo = h.mk_tmp_git_repo("interrogate_repo")
      vim.fn.chdir(repo)
      local msgs = h.capture_notify()

      vim.cmd("MunchkinInit")
      run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
from munchkin.yaml_io import atomic_write_text, dumps_intent_yaml
store.register_session(Path(%q), "agy", "aaaa1111-bbbb-cccc-dddd-000000000000", terminal="tmux", window_id="%%1", run_state="idle")
store.register_session(Path(%q), "claude", "eeee2222-ffff-0000-1111-000000000000", terminal="kitty", window_id="9", run_state="idle")
atomic_write_text(store.intent_path(Path(%q)), dumps_intent_yaml({
    "next_intent_id": 2,
    "entries": [{"id": 1, "topic": "storage", "statement": "Legacy cache file used before YAML.", "source_convo": "agy:old", "updated_at": "2026-12-13 10:00"}],
}))
]], cli.plugin_root() .. "/python", repo, repo, repo))

      -- Invalid arg rejects cleanly
      vim.cmd("MunchkinInterrogate notanumber")
      h.assert_contains(msgs[#msgs].msg, "Invalid issue ID")

      -- No-arg opens agent picker
      vim.cmd("MunchkinInterrogate")
      local win = vim.api.nvim_get_current_win()
      local buf = vim.api.nvim_get_current_buf()
      h.assert_eq(vim.bo[buf].filetype, "munchkin-interrogate")
      local txt0 = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
      h.assert_contains(txt0, "Repo Interrogation · Select Agent")

      -- Submitting without picking errors cleanly
      feed_key("<CR>", "mx")
      h.assert_contains(msgs[#msgs].msg, "Select an agent")

      -- Select 1st agent with <Space> and start with <CR> (patched run_async -> real store state)
      local started_args = nil
      local sid = nil
      h.patch(cli, "run_async", function(args, cb)
        started_args = args
        if args[2] == "start" then
          local start_call = (args[5] == "--id")
            and string.format("issue_id=%d", tonumber(args[6]))
            or string.format("agent=%q, convo_id=%q", args[6], args[8])
          sid = run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
res = store.start_interrogation(Path(%q), %s, preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"})
obs_id = 1 if any(e["id"] == 1 for e in store.get_intent_corpus(Path(%q))["entries"]) else None
store.interrogate_ask(Path(%q), session_id=res["session"]["session_id"], question="Discard legacy cache intent #1?", obsolete_intent_id=obs_id)
print(res["session"]["session_id"])
]], cli.plugin_root() .. "/python", repo, start_call, repo, repo))
          local ok_s, data_s = cli.run_sync({ "interrogate", "status", "--repo", repo, "--session", sid })
          h.assert_true(ok_s)
          cb(true, data_s)
        elseif args[2] == "answer" then
          local note_val = ""
          for _, a in ipairs(args) do
            if a:match("^%-%-note=") then
              note_val = a:sub(8)
            end
          end
          local ok_a, res_a = pcall(function()
            local py_res = run_py(string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
res = store.answer_interrogation(Path(%q), session_id=%q, answer=%q, note=%q, preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"})
print(json.dumps({"ok": True, "session": res["session"], "intent_entries": res["intent_entries"]}))
]], cli.plugin_root() .. "/python", repo, sid, args[8], note_val))
            return vim.json.decode(py_res)
          end)
          cb(ok_a, res_a)
        elseif args[2] == "stop" then
          local py_res = run_py(string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
res = store.stop_interrogation(Path(%q), session_id=%q, preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"})
print(json.dumps({"ok": True, "session": res["session"], "intent_entries": res["intent_entries"]}))
]], cli.plugin_root() .. "/python", repo, sid))
          cb(true, vim.json.decode(py_res))
        end
      end)

      feed_key("<Space>", "mx")
      feed_key("<CR>", "mx")
      h.wait_for(1000, function() return started_args ~= nil and sid ~= nil end, "Failed starting repo interrogation")

      -- Obsolete intent callout & question rendered
      local txt1 = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
      h.assert_contains(txt1, "Question 1/20")
      h.assert_contains(txt1, "Obsolete Intent Candidate #1")
      h.assert_contains(txt1, "Legacy cache file used before YAML.")

      -- Answer YES via `y`
      feed_key("y", "mx")
      -- Agent poses Q2
      run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.interrogate_ask(Path(%q), session_id=%q, question="Enforce strict edit lock on issues/ ?")
]], cli.plugin_root() .. "/python", repo, sid))
      h.assert_true(interrogate.refresh())
      local txt2 = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
      h.assert_contains(txt2, "Question 2/20")
      h.assert_contains(txt2, "Answered History")

      -- Press `e` to clarify inline -> <Esc> cancels -> press `e` again -> type note + Insert <CR> submits
      feed_key("e", "mx")
      h.assert_true(vim.bo[buf].modifiable)
      feed_key("<Esc>", "mx")
      h.assert_false(vim.bo[buf].modifiable)
      feed_key("e", "mx")
      feed_key("iOnly lock project files<CR>", "mtx", false)
      h.wait_for(1000, function()
        local joined = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
        return joined:find("Waiting for", 1, true) ~= nil
      end, "Insert-mode <CR> in clarification box did not submit")
      local txt3 = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
      h.assert_contains(txt3, "Waiting for")

      -- Agent poses Q3 -> test direct M.answer("no") + M.stop() + finish + _on_fs_change
      run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.interrogate_ask(Path(%q), session_id=%q, question="Use JSON instead of YAML?")
]], cli.plugin_root() .. "/python", repo, sid))
      interrogate.refresh()
      h.assert_true(interrogate.answer("no"))
      h.assert_true(interrogate.stop())

      run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.interrogate_finish(Path(%q), session_id=%q, summary="Dropped #1 and kept YAML locks.", discard_intents=[{"id": 1, "reason": "obsolete"}])
]], cli.plugin_root() .. "/python", repo, sid))
      interrogate._on_fs_change()
      h.wait_for(1000, function()
        local joined = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
        return joined:find("Dropped #1 and kept YAML locks.", 1, true) ~= nil
      end, "Interrogate modal did not refresh to final summary")

      local done_txt = table.concat(vim.api.nvim_buf_get_lines(buf, 0, -1, false), "\n")
      h.assert_contains(done_txt, "Discarded Intent #1")
      interrogate.close()
      h.assert_false(vim.api.nvim_win_is_valid(win))

      -- Also exercise direct public start_repo and issue-scoped board `i` shortcut
      local i_win = select(2, interrogate.open())
      h.assert_true(vim.api.nvim_win_is_valid(i_win))
      h.assert_true(interrogate.start_repo("agy", "aaaa1111-bbbb-cccc-dddd-000000000000"))
      interrogate.close()

      run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
store.create_issue(Path(%q), "agy", "aaaa1111-bbbb-cccc-dddd-000000000000", "Check timeout", "S", "F")
]], cli.plugin_root() .. "/python", repo))
      board.open()
      local board_win = vim.api.nvim_get_current_win()
      feed_key("i", "mx")
      h.wait_for(1000, function() return vim.bo[vim.api.nvim_get_current_buf()].filetype == "munchkin-interrogate" end, "Board `i` did not launch interrogate")
      interrogate.close()
      if vim.api.nvim_win_is_valid(board_win) then
        board.close()
      end

      -- X force-abort on closing session sends --force, and failed start cleans up cleanly
      local force_args = nil
      h.patch(cli, "run_async", function(args, cb)
        if args[2] == "stop" then
          force_args = args
          local py_res = run_py(string.format([[
import json, sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
res = store.stop_interrogation(Path(%q), session_id=%q, preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"}, force=True)
print(json.dumps({"ok": True, "session": res["session"], "intent_entries": res["intent_entries"]}))
]], cli.plugin_root() .. "/python", repo, sid))
          cb(true, vim.json.decode(py_res))
        else
          cb(false, "start failed boom")
        end
      end)

      local s_stuck = run_py(string.format([[
import sys; sys.path.insert(0, %q)
from pathlib import Path
from munchkin import store
repo = Path(%q)
for existing_sid, sdata in list((store.read_state(repo).get("interrogations") or {}).items()):
    if isinstance(sdata, dict) and sdata.get("status") not in {"done", "aborted"}:
        store.stop_interrogation(repo, session_id=existing_sid, preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"}, force=True)
res = store.start_interrogation(repo, agent="agy", convo_id="aaaa1111-bbbb-cccc-dddd-000000000000", preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"})
s2 = res["session"]["session_id"]
store.interrogate_ask(repo, session_id=s2, question="Stuck Q?")
store.answer_interrogation(repo, session_id=s2, answer="yes", preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"})
store.stop_interrogation(repo, session_id=s2, preflight_fn=lambda *a: {"ok": True, "mode": "tmux"}, dispatch_fn=lambda *a: {"ok": True, "mode": "tmux"})
print(s2)
]], cli.plugin_root() .. "/python", repo))
      sid = vim.trim(s_stuck)

      local ibuf, iwin2 = interrogate.open()
      h.assert_true(vim.api.nvim_win_is_valid(iwin2))
      feed_key("X", "mx")
      h.wait_for(1000, function() return force_args ~= nil end, "X did not dispatch force stop")
      h.assert_true(vim.tbl_contains(force_args, "--force"))
      h.assert_contains(table.concat(vim.api.nvim_buf_get_lines(ibuf, 0, -1, false), "\n"), "[ABORTED]")
      interrogate.close()

      -- Failed start notifies error and closes/cleans cleanly without leaving stuck awaiting_agent
      local _, iwin3 = interrogate.open()
      h.assert_true(vim.api.nvim_win_is_valid(iwin3))
      feed_key("<Space>", "mx")
      feed_key("<CR>", "mx")
      h.wait_for(1000, function() return msgs[#msgs] and msgs[#msgs].msg:find("start failed boom", 1, true) ~= nil end, "Failed start did not notify error")
      interrogate.close()
    end)
  end)
end
