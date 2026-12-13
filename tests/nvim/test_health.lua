return function(T)
  local h = T.helpers
  local health = require("munchkin.health")

  T.describe("health", function(it)
    it("runs munchkin.health.check() cleanly and reports status", function()
      local events = {}
      h.patch(vim, "health", {
        start = function(msg) table.insert(events, { kind = "start", msg = msg }) end,
        ok    = function(msg) table.insert(events, { kind = "ok", msg = msg }) end,
        warn  = function(msg) table.insert(events, { kind = "warn", msg = msg }) end,
        info  = function(msg) table.insert(events, { kind = "info", msg = msg }) end,
        error = function(msg) table.insert(events, { kind = "error", msg = msg }) end,
      })

      health.check()
      h.assert_true(#events >= 4, "Expected health check to emit at least 4 reports")
      h.assert_eq(events[1].kind, "start")
      h.assert_eq(events[1].msg, "munchkin")
      for _, ev in ipairs(events) do
        h.assert_neq(ev.kind, "error", "Unexpected health error: " .. tostring(ev.msg))
      end
    end)
  end)
end
