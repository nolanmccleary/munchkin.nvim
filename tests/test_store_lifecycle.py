import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from munchkin import cli, plugin_gen, store
from munchkin.yaml_io import dumps_issue_yaml, loads_issue_yaml


class TestStoreLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        subprocess.run(["git", "init", str(self.repo)], check=True, capture_output=True)
        self.munchkin_root = Path(__file__).resolve().parents[1]
        store.init_env(self.repo, self.munchkin_root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_no_issues_json_and_git_excludes(self):
        self.assertTrue((self.repo / ".munchkin" / ".state.json").is_file())
        self.assertFalse((self.repo / ".munchkin" / "issues.json").exists())
        self.assertTrue((self.repo / ".agents" / "plugins" / "munchkin" / "hooks.json").is_file())
        self.assertTrue((self.repo / ".agents" / "plugins" / "munchkin" / "mcp_config.json").is_file())
        self.assertTrue((self.repo / ".agents" / "plugins" / "munchkin" / "rules" / "AGENTS.md").is_file())
        exclude = (self.repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertIn(".munchkin/", exclude)
        self.assertIn(".agents/plugins/munchkin/", exclude)

    def test_monotonic_ids_stage_preflight_and_reassignment(self):
        r0 = store.create_issue(self.repo, "agy", "c1", "First bug", "Sum 0", "Fix 0")
        r1 = store.create_issue(
            self.repo,
            "agy",
            "c1",
            "Second bug",
            "Sum 1",
            "Fix 1",
            assignee={"agent": "claude", "convo_id": "cl-9"},
        )
        self.assertEqual(r0.id, 0)
        self.assertEqual(r1.id, 1)

        # Pre-flight failure leaves issues in issues/
        def fail_pf(repo, agent, convo, st):
            return {"ok": False, "error": "uncontrollable terminal"}

        aborted_res = store.stage_issues(self.repo, [0], False, fail_pf, lambda *a: {"ok": True})
        self.assertFalse(aborted_res["ok"])
        self.assertEqual(len(aborted_res["aborted"]), 1)
        self.assertEqual(store.get_issue(self.repo, 0).bucket, "issues")

        # Successful stage batches and reassigns #1 into claude/cl-9/staged/
        kicks = []

        def ok_pf(repo, agent, convo, st):
            return {"ok": True, "mode": "headless"}

        def rec_dispatch(repo, agent, convo, prompt, pf, recs):
            kicks.append((agent, convo, prompt, [r.id for r in recs]))
            return {"ok": True, "mode": "headless"}

        res = store.stage_issues(self.repo, [], True, ok_pf, rec_dispatch)
        self.assertTrue(res["ok"])
        self.assertEqual(len(kicks), 2)

        # Same-convo kick is compact; reassigned kick includes summary + proposed_fix
        by_owner = {(a, c): (p, ids) for a, c, p, ids in kicks}
        p0, ids0 = by_owner[("agy", "c1")]
        self.assertEqual(ids0, [0])
        self.assertNotIn("Sum 0", p0)

        p1, ids1 = by_owner[("claude", "cl-9")]
        self.assertEqual(ids1, [1])
        self.assertIn("Sum 1", p1)
        self.assertIn("Fix 1", p1)

        moved1 = store.get_issue(self.repo, 1)
        self.assertEqual(moved1.agent, "claude")
        self.assertEqual(moved1.convo_id, "cl-9")
        self.assertEqual(moved1.bucket, "staged")
        self.assertEqual(moved1.data["ownership_history"], [{"agent": "agy", "convo_id": "c1"}])

    def test_process_hash_dedup_fixed_flag_approve_reopen_transfer(self):
        store.create_issue(self.repo, "agy", "c1", "Leak", "S", "F")
        ok_pf = lambda *a: {"ok": True, "mode": "headless"}
        kicks = []
        disp = lambda repo, a, c, p, pf, recs: (kicks.append(p) or {"ok": True})

        store.stage_issues(self.repo, [0], False, ok_pf, disp)
        kicks.clear()

        # Unchanged staging_comments -> skipped
        p_skip = store.process_issues(self.repo, [], True, ok_pf, disp)
        self.assertEqual(p_skip["skipped_unchanged"], [0])
        self.assertEqual(len(kicks), 0)

        # User edits staging_comments directly on disk
        rec = store.get_issue(self.repo, 0)
        data = dict(rec.data)
        data["staging_comments"] = "Please add unit test"
        rec.path.write_text(dumps_issue_yaml(data), encoding="utf-8")

        p_run = store.process_issues(self.repo, [], True, ok_pf, disp)
        self.assertEqual(p_run["processed"], [0])
        self.assertEqual(len(kicks), 1)
        kicks.clear()

        # Second process without comment change -> skipped again
        p_skip2 = store.process_issues(self.repo, [], True, ok_pf, disp)
        self.assertEqual(p_skip2["skipped_unchanged"], [0])

        # sync_comments updates hash so :MunchkinProcess -all does not re-kick
        store.sync_comments(self.repo, 0, "Synced from terminal")
        p_skip3 = store.process_issues(self.repo, [], True, ok_pf, disp)
        self.assertEqual(p_skip3["skipped_unchanged"], [0])

        # Setting fixed: true manually makes :MunchkinProcess flag without moving
        rec = store.get_issue(self.repo, 0)
        data = loads_issue_yaml(rec.path.read_text(encoding="utf-8"))
        data["fixed"] = True
        data["staging_comments"] = "Changed again"
        rec.path.write_text(dumps_issue_yaml(data), encoding="utf-8")

        p_flag = store.process_issues(self.repo, [0], False, ok_pf, disp)
        self.assertEqual(p_flag["flagged_fixed"], [0])
        self.assertEqual(store.get_issue(self.repo, 0).bucket, "staged")

        # :MunchkinApprove moves staged -> fixed; :MunchkinReopen moves fixed -> staged
        store.approve_issues(self.repo, [0], False)
        rec_fixed = store.get_issue(self.repo, 0)
        self.assertEqual(rec_fixed.bucket, "fixed")
        self.assertTrue(rec_fixed.data["fixed"])

        store.reopen_issues(self.repo, [0])
        rec_reopened = store.get_issue(self.repo, 0)
        self.assertEqual(rec_reopened.bucket, "staged")
        self.assertFalse(rec_reopened.data["fixed"])

        # :MunchkinTransfer preserves bucket and records history
        store.transfer_issue(self.repo, 0, "codex", "cx-7")
        rec_xfer = store.get_issue(self.repo, 0)
        self.assertEqual(rec_xfer.agent, "codex")
        self.assertEqual(rec_xfer.convo_id, "cx-7")
        self.assertEqual(rec_xfer.bucket, "staged")
        self.assertEqual(rec_xfer.data["ownership_history"], [{"agent": "agy", "convo_id": "c1"}])

    def test_pause_resume_rm_reconcile_and_surgical_clear(self):
        # User-owned AGENTS.md & .agents/hooks.json with surgical markers
        (self.repo / "AGENTS.md").write_text(
            f"# Repo Rules\n{plugin_gen.AGENTS_MD_START}\nmunchkin line\n{plugin_gen.AGENTS_MD_END}\nKeep me\n",
            encoding="utf-8",
        )
        hooks_path = self.repo / ".agents" / "hooks.json"
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        hooks_path.write_text(json.dumps({"user-hook": {"Stop": []}, "munchkin": {"Stop": []}}), encoding="utf-8")

        store.pause_env(self.repo)
        self.assertTrue(store.read_state(self.repo)["paused"])
        store.resume_env(self.repo)
        self.assertFalse(store.read_state(self.repo)["paused"])

        rec = store.create_issue(self.repo, "agy", "c1", "Temp", "S", "F")
        store.stage_issues(self.repo, [rec.id], False, lambda *a: {"ok": True}, lambda *a: {"ok": True})
        self.assertIn("0", store.read_state(self.repo)["pending_updates"])

        # Direct rm by user + reconcile drops stale state
        rec_staged = store.get_issue(self.repo, 0)
        rec_staged.path.unlink()
        store.reconcile_state(self.repo)
        self.assertNotIn("0", store.read_state(self.repo)["pending_updates"])

        # Clear destroys .munchkin and plugin, preserves user AGENTS.md and user-hook
        store.clear_env(self.repo)
        self.assertFalse((self.repo / ".munchkin").exists())
        self.assertFalse((self.repo / ".agents" / "plugins" / "munchkin").exists())
        self.assertEqual((self.repo / "AGENTS.md").read_text(encoding="utf-8"), "# Repo Rules\nKeep me\n")
        hooks_after = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("user-hook", hooks_after)
        self.assertNotIn("munchkin", hooks_after)

        # Pausing uninitialized repo fails cleanly
        with self.assertRaises(store.MunchkinError):
            store.pause_env(self.repo)

    def test_transferred_issues_bucket_gets_context_on_stage_and_explicit_files_touched(self):
        rec = store.create_issue(self.repo, "agy", "c1", "Transferred issue", "Missing repr", "Add __repr__")
        store.transfer_issue(self.repo, rec.id, "agy", "c2")

        prompts = []
        ok_pf = lambda *a: {"ok": True, "mode": "headless"}
        disp = lambda repo, a, c, p, pf, recs: (prompts.append(p) or {"ok": True})

        res = store.stage_issues(self.repo, [rec.id], False, ok_pf, disp)
        self.assertTrue(res["ok"])
        self.assertEqual(len(prompts), 1)
        self.assertIn("[reassigned from agy/c1]", prompts[0])
        self.assertIn("Missing repr", prompts[0])
        self.assertIn("Add __repr__", prompts[0])

        # PostToolUse auto-tracking across batched files gets replaced cleanly by explicit files_touched
        store.record_touched_file(self.repo, "agy", "c2", "app/other.py")
        store.record_touched_file(self.repo, "agy", "c2", "app/store.py")
        updated = store.update_staging(self.repo, rec.id, "Implemented repr", ["app/store.py"])
        self.assertEqual(updated.data["files_touched"], ["app/store.py"])

    def test_prefix_resolution_per_session_pause_and_collisions(self):
        store.register_session(self.repo, "agy", "487abc85-fda0-43fc-afcb-7a7835c857ed")
        store.register_session(self.repo, "agy", "487xyz99-0000-0000-0000-000000000001")
        store.register_session(self.repo, "agy", "3d73d3f7-a11c-4945-92bb-8d94aef601d6")

        # Unique prefix resolves; ambiguous prefix fails cleanly; unknown allowed on transfer
        r0 = store.create_issue(self.repo, "agy", "3d73d3f7-a11c-4945-92bb-8d94aef601d6", "Pfx", "S", "F")
        tr = store.transfer_issue(self.repo, r0.id, "agy", "487abc")
        self.assertEqual(tr["transferred"]["convo_id"], "487abc85-fda0-43fc-afcb-7a7835c857ed")

        with self.assertRaises(store.MunchkinError):
            store.transfer_issue(self.repo, r0.id, "agy", "487")

        tr_new = store.transfer_issue(self.repo, r0.id, "claude", "brand-new-convo")
        self.assertEqual(tr_new["transferred"]["convo_id"], "brand-new-convo")

        # Per-conversation pause/resume + status_summary
        p_one = store.pause_env(self.repo, "3d73")
        self.assertEqual(p_one["paused_session"], "agy:3d73d3f7-a11c-4945-92bb-8d94aef601d6")
        self.assertFalse(p_one["paused"])
        self.assertTrue(store.is_paused(store.read_state(self.repo), "agy", "3d73d3f7-a11c-4945-92bb-8d94aef601d6"))
        self.assertFalse(store.is_paused(store.read_state(self.repo), "agy", "487abc85-fda0-43fc-afcb-7a7835c857ed"))

        summ = store.status_summary(self.repo)
        self.assertEqual(summ["paused_sessions"], ["agy:3d73d3f7-a11c-4945-92bb-8d94aef601d6"])

        with self.assertRaises(store.MunchkinError):
            store.pause_env(self.repo, "487")
        with self.assertRaises(store.MunchkinError):
            store.pause_env(self.repo, "does-not-exist")

        r_one = store.resume_env(self.repo, "agy/3d73")
        self.assertEqual(r_one["paused_sessions"], [])

        # Repo-wide resume clears per-session pauses too
        store.pause_env(self.repo, "3d73")
        store.pause_env(self.repo)
        r_all = store.resume_env(self.repo)
        self.assertEqual(r_all["paused_sessions"], [])
        self.assertFalse(r_all["paused"])

        # Cross-agent file collision detection
        r1 = store.create_issue(self.repo, "agy", "487abc85-fda0-43fc-afcb-7a7835c857ed", "Other", "S2", "F2")
        store.stage_issues(self.repo, [r1.id], False, lambda *a: {"ok": True, "mode": "headless"}, lambda *a: {"ok": True})
        store.record_touched_file(self.repo, "agy", "487abc85-fda0-43fc-afcb-7a7835c857ed", "app/shared.py")

        cols = store.find_file_collisions(self.repo, "agy", "3d73d3f7-a11c-4945-92bb-8d94aef601d6", "app/shared.py")
        self.assertEqual(len(cols), 1)
        self.assertEqual(cols[0]["id"], r1.id)
        self.assertEqual(store.find_file_collisions(self.repo, "agy", "487abc85-fda0-43fc-afcb-7a7835c857ed", "app/shared.py"), [])

    def test_drop_full_status_and_apply_batch(self):
        i0 = store.create_issue(self.repo, "agy", "c1", "Stage me", "Sum0", "Fix0")
        i1 = store.create_issue(self.repo, "agy", "c1", "Drop me", "Sum1", "Fix1")
        i2 = store.create_issue(self.repo, "agy", "c2", "Approve me", "Sum2", "Fix2")
        i3 = store.create_issue(self.repo, "agy", "c1", "Restage me", "Sum3", "Fix3")
        i4 = store.create_issue(self.repo, "claude", "cl-abort", "Abort me", "Sum4", "Fix4")

        ok_pf = lambda *a: {"ok": True, "mode": "headless"}
        store.stage_issues(self.repo, [i2.id, i3.id], False, ok_pf, lambda *a: {"ok": True})
        store.approve_issues(self.repo, [i3.id], False)

        # status_summary(full=True) exposes full text fields for UI rendering
        full = store.status_summary(self.repo, full=True)
        by_id = {x["id"]: x for x in full["issues"]}
        self.assertEqual(by_id[i0.id]["issue_summary"], "Sum0")
        self.assertEqual(by_id[i0.id]["proposed_fix"], "Fix0")

        # drop_issues removes direct IDs and reconciles
        store.drop_issues(self.repo, [i4.id])
        with self.assertRaises(store.MunchkinError):
            store.get_issue(self.repo, i4.id)

        # Batch: drop #1 (comment ignored), approve #2, stage #0 with comment, restage #3 with comment
        kicks = []

        def rec_disp(repo, a, c, prompt, pf, recs):
            kicks.append((a, c, prompt, [r.id for r in recs]))
            return {"ok": True, "mode": "headless"}

        res = store.apply_batch(
            self.repo,
            {
                "drop": [i1.id],
                "approve": [i2.id],
                "stage": [
                    {"id": i0.id, "comment": "Focus on edge case"},
                    {"id": i1.id, "comment": "Should be ignored because dropped"},
                ],
                "restage": [{"id": i3.id, "comment": "Regression still fails"}],
            },
            ok_pf,
            rec_disp,
        )
        self.assertTrue(res["ok"])
        self.assertEqual([d["id"] for d in res["dropped"]], [i1.id])
        self.assertEqual([a["id"] for a in res["approved"]], [i2.id])
        self.assertEqual([s["id"] for s in res["staged"]], [i0.id])
        self.assertEqual([r["id"] for r in res["restaged"]], [i3.id])

        # #0 and #3 share (agy, c1) -> combined single batched kick with both comments
        self.assertEqual(len(kicks), 1)
        self.assertEqual(sorted(kicks[0][3]), [i0.id, i3.id])
        self.assertIn("Focus on edge case", kicks[0][2])
        self.assertIn("Regression still fails", kicks[0][2])
        self.assertNotIn("Should be ignored", kicks[0][2])

        # Dropped issue gone; approved in fixed/; restaged & staged in staged/
        with self.assertRaises(store.MunchkinError):
            store.get_issue(self.repo, i1.id)
        self.assertEqual(store.get_issue(self.repo, i2.id).bucket, "fixed")
        r0 = store.get_issue(self.repo, i0.id)
        r3 = store.get_issue(self.repo, i3.id)
        self.assertEqual(r0.bucket, "staged")
        self.assertEqual(r3.bucket, "staged")
        self.assertFalse(r3.data["fixed"])

        # Pre-flight abort leaves staged/ fixed issue untouched
        i5 = store.create_issue(self.repo, "agy", "bad-term", "Locked", "S5", "F5")
        ab_res = store.apply_batch(
            self.repo,
            {"stage": [{"id": i5.id, "comment": "Hi"}]},
            lambda *a: {"ok": False, "error": "uncontrollable"},
            rec_disp,
        )
        self.assertFalse(ab_res["ok"])
        self.assertEqual(len(ab_res["aborted"]), 1)
        self.assertEqual(store.get_issue(self.repo, i5.id).bucket, "issues")

    def test_kick_message_validation_preflight_and_prompt(self):
        store.register_session(self.repo, "agy", "487abc85-1111-2222-3333-000000000000", terminal="tmux", window_id="%1")

        # Empty / whitespace message rejected
        with self.assertRaises(store.MunchkinError):
            store.kick_message(
                self.repo, "agy", "487abc85", "   \n  ",
                lambda *a: {"ok": True, "mode": "headless"},
                lambda *a: {"ok": True, "mode": "headless"},
            )

        # Unknown convo rejected
        with self.assertRaises(store.MunchkinError):
            store.kick_message(
                self.repo, "agy", "nonexistent", "Fix bug",
                lambda *a: {"ok": True, "mode": "headless"},
                lambda *a: {"ok": True, "mode": "headless"},
            )

        # Preflight failure returns structured error without dispatching
        dispatched = []
        res_fail = store.kick_message(
            self.repo,
            "agy",
            "487abc85",
            "Investigate crash in parser",
            lambda *a: {"ok": False, "error": "terminal unreachable"},
            lambda *a: dispatched.append(a) or {"ok": True},
        )
        self.assertFalse(res_fail["ok"])
        self.assertIn("unreachable", res_fail["error"])
        self.assertEqual(len(dispatched), 0)

        # Valid kick sends prompt instructing agent to spec via munchkin_create_issue
        res_ok = store.kick_message(
            self.repo,
            "agy",
            "487abc85",
            "  Investigate crash in parser when input is empty  ",
            lambda *a: {"ok": True, "mode": "headless"},
            lambda r, a, c, prompt, pf, recs: dispatched.append((a, c, prompt)) or {"ok": True, "mode": "headless"},
        )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["convo_id"], "487abc85-1111-2222-3333-000000000000")
        self.assertEqual(len(dispatched), 1)
        self.assertIn("Investigate crash in parser when input is empty", dispatched[0][2])
        self.assertIn("munchkin_create_issue", dispatched[0][2])

    def test_unified_issue_convo_history_and_chat(self):
        # Issue raised from :MunchkinIssue (kick_message) auto-attaches Entry #1 = user, Entry #2 = agent spec
        store.register_session(self.repo, "agy", "c-hist", terminal="tmux", window_id="%1")
        ok_pf = lambda *a: {"ok": True, "mode": "headless"}
        ok_dp = lambda *a: {"ok": True, "mode": "headless"}
        store.kick_message(self.repo, "agy", "c-hist", "App leaks handles on parse error", ok_pf, ok_dp)
        rec = store.create_issue(self.repo, "agy", "c-hist", "Parse leak", "Buffer leaks", "Close handle")
        h0 = store.read_history(self.repo, rec.id)
        self.assertEqual(len(h0), 2)
        self.assertEqual(h0[0]["role"], "user")
        self.assertIn("App leaks handles on parse error", h0[0]["body"])
        self.assertEqual(h0[1]["role"], "agent")
        self.assertIn("Parse leak", h0[1]["body"])

        # Explicit user_message on terminal-raised create_issue also records Entry #1 = user, Entry #2 = agent
        rec_term = store.create_issue(
            self.repo, "agy", "c-hist", "Slow query", "Full scan", "Add index",
            user_message="Why is /users slow?",
        )
        ht = store.read_history(self.repo, rec_term.id)
        self.assertEqual(len(ht), 2)
        self.assertEqual(ht[0]["role"], "user")
        self.assertEqual(ht[0]["body"], "Why is /users slow?")
        self.assertEqual(ht[1]["role"], "agent")
        store.drop_issues(self.repo, [rec_term.id])

        # Stage + comment via batch adds user comment entry
        store.apply_batch(self.repo, {"stage": [{"id": rec.id, "comment": "Focus on edge case"}]}, ok_pf, ok_dp)
        # Update staging adds agent entry
        store.update_staging(self.repo, rec.id, "Added finally block", ["src/pool.py"])
        # Terminal sync_comments adds user entry
        store.sync_comments(self.repo, rec.id, "Check windows too")

        # Multi-turn chat_issue -> log_reply preserves every earlier turn on disk
        dispatched = []
        chat_res = store.chat_issue(
            self.repo,
            rec.id,
            "Why not use a context manager?",
            ok_pf,
            lambda r, a, c, prompt, pf, recs: dispatched.append(prompt) or {"ok": True, "mode": "headless"},
        )
        self.assertTrue(chat_res["ok"])
        self.assertEqual(len(dispatched), 1)
        self.assertIn("Issue #0", dispatched[0])
        self.assertIn("Why not use a context manager?", dispatched[0])
        self.assertIn("munchkin_log_reply", dispatched[0])
        self.assertTrue(store.read_state(self.repo)["pending_replies"].get("0"))

        rep = store.log_reply(
            self.repo,
            rec.id,
            "agy",
            "c-hist",
            "Good point, switching to contextlib.closing.",
            user_message="Terminal follow-up note",
        )
        self.assertTrue(rep["ok"])
        self.assertNotIn("0", store.read_state(self.repo)["pending_replies"])

        # Turn 2: subsequent user chat & agent reply must preserve Turn 1 user message + earlier entries
        store.chat_issue(self.repo, rec.id, "Did you update callers too?", ok_pf, ok_dp)
        store.log_reply(self.repo, rec.id, "agy", "c-hist", "Yes, updated all 3 callers.")

        full = store.status_summary(self.repo, full=True)
        hist = full["issues"][0]["history"]
        bodies = "\n".join(e["body"] for e in hist)
        self.assertIn("App leaks handles on parse error", bodies)
        self.assertIn("Focus on edge case", bodies)
        self.assertIn("Added finally block", bodies)
        self.assertIn("Check windows too", bodies)
        self.assertIn("Why not use a context manager?", bodies)
        self.assertIn("Terminal follow-up note", bodies)
        self.assertIn("contextlib.closing", bodies)
        self.assertIn("Did you update callers too?", bodies)
        self.assertIn("Yes, updated all 3 callers.", bodies)

        # Dropping issue deletes its consult/convo history file
        self.assertTrue(store.consult_path(self.repo, rec.id).is_file())
        store.drop_issues(self.repo, [rec.id])
        self.assertFalse(store.consult_path(self.repo, rec.id).exists())

    def test_chat_issue_rollback_on_dispatch_failure(self):
        store.register_session(self.repo, "agy", "c-rb", terminal="tmux", window_id="%1")
        rec = store.create_issue(self.repo, "agy", "c-rb", "Rollback check", "S", "F")
        ok_pf = lambda *a: {"ok": True, "mode": "headless"}
        before_hist = store.read_history(self.repo, rec.id)
        self.assertEqual(len(before_hist), 1)

        # Dispatch failure rolls back user entry and pending_replies cleanly
        res_fail = store.chat_issue(
            self.repo,
            rec.id,
            "Should roll back if kick fails",
            ok_pf,
            lambda *a: {"ok": False, "error": "agy exited 1"},
        )
        self.assertFalse(res_fail["ok"])
        self.assertTrue(res_fail["rolled_back"])
        after_fail_hist = store.read_history(self.repo, rec.id)
        self.assertEqual(len(after_fail_hist), 1)
        self.assertNotIn("0", store.read_state(self.repo)["pending_replies"])

        # Retry succeeding leaves exactly one user entry (no duplicates)
        res_ok = store.chat_issue(
            self.repo,
            rec.id,
            "Should roll back if kick fails",
            ok_pf,
            lambda *a: {"ok": True, "mode": "headless"},
        )
        self.assertTrue(res_ok["ok"])
        after_ok_hist = store.read_history(self.repo, rec.id)
        self.assertEqual(len(after_ok_hist), 2)
        self.assertEqual(after_ok_hist[1]["body"], "Should roll back if kick fails")
        self.assertTrue(store.read_state(self.repo)["pending_replies"].get("0"))

    def test_corrupt_state_quarantine_resume_reset_clear_and_rollbacks(self):
        # 1. Corrupt .state.json is quarantined on recovery, then re-init cleanly
        st_path = store.state_path(self.repo)
        st_path.write_text("{corrupt json", encoding="utf-8")
        recovered = store.read_state(self.repo)
        self.assertEqual(recovered["version"], 1)
        quarantined = list(store.munchkin_dir(self.repo).glob(".state.json.corrupt.*"))
        self.assertTrue(len(quarantined) >= 1)
        store.init_env(self.repo, self.munchkin_root)

        # 2. Dispatch failure rollbacks for stage_issues, apply_batch, ask_agent, kick_message
        store.register_session(self.repo, "agy", "c-1", terminal="tmux", window_id="%1", run_state="idle")
        store.register_session(self.repo, "agy", "c-2", terminal="tmux", window_id="%2", run_state="idle")
        r0 = store.create_issue(self.repo, "agy", "c-1", "Issue 0", "S0", "F0")
        ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
        fail_dp = lambda *a: {"ok": False, "error": "pane gone"}

        st_stage = store.stage_issues(self.repo, [r0.id], False, ok_pf, fail_dp)
        self.assertEqual(st_stage["staged"], [])
        self.assertFalse(st_stage["ok"])
        self.assertTrue(st_stage["dispatched"][0].get("rolled_back"))
        self.assertEqual(store.get_issue(self.repo, r0.id).bucket, "issues")

        st_apply = store.apply_batch(self.repo, {"stage": [r0.id]}, ok_pf, fail_dp)
        self.assertEqual(st_apply["staged"], [])
        self.assertEqual(store.get_issue(self.repo, r0.id).bucket, "issues")
        self.assertNotIn("0", store.read_state(self.repo)["pending_updates"])

        ask_res = store.ask_agent(self.repo, r0.id, "agy", "c-1", "agy", "c-2", "Need help?", ok_pf, fail_dp)
        self.assertFalse(ask_res["ok"])
        self.assertEqual(len(store.read_history(self.repo, r0.id)), 1)
        self.assertEqual(store.read_state(self.repo)["consults"]["open_awaits"], {})

        kick_res = store.kick_message(self.repo, "agy", "c-1", "Do work", ok_pf, fail_dp)
        self.assertFalse(kick_res["ok"])
        self.assertNotIn("agy:c-1", store.read_state(self.repo).get("pending_issue_prompts", {}))

        # 3. `reopen -all` exits non-zero / raises argparse error
        with self.assertRaises(SystemExit):
            cli.main(["reopen", "--repo", str(self.repo), "-all"])

        # 4. resume_env resets wedged awaiting_permission / running without active pending work
        with store._locked_state(self.repo) as st:
            st["paused"] = True
            st["sessions"]["agy:c-1"]["run_state"] = "awaiting_permission"
        store.resume_env(self.repo)
        self.assertEqual(store.read_state(self.repo)["sessions"]["agy:c-1"]["run_state"], "idle")

        # 5. Locked clear_env wipes .munchkin cleanly
        res_clear = store.clear_env(self.repo)
        self.assertTrue(res_clear["ok"])
        self.assertFalse(store.munchkin_dir(self.repo).exists())

    def test_prompt_batch_updates_bucket_chat_and_consult_context(self):
        store.register_session(self.repo, "agy", "c-p1", terminal="tmux", window_id="%1", run_state="idle")
        store.register_session(self.repo, "agy", "c-p2", terminal="tmux", window_id="%2", run_state="idle")
        r0 = store.create_issue(self.repo, "agy", "c-p1", "Unstaged chat", "S0", "F0")
        r1 = store.create_issue(self.repo, "agy", "c-p1", "Second issue", "S1", "F1")
        ok_pf = lambda *a: {"ok": True, "mode": "tmux"}
        prompts: list[str] = []
        ok_dp = lambda r, ag, cv, prompt, pf, recs: (prompts.append(prompt) or {"ok": True, "mode": "tmux"})

        # Unstaged issue chat explicitly forbids editing project files
        store.chat_issue(self.repo, r0.id, "Why did this happen?", ok_pf, ok_dp)
        self.assertIn("do NOT edit project files", prompts[-1])
        self.assertIn("munchkin_log_reply", prompts[-1])

        # Multi-issue stage prompt instructs single batched updates=[...] call
        store.stage_issues(self.repo, [r0.id, r1.id], False, ok_pf, ok_dp)
        self.assertIn("updates=[", prompts[-1])
        self.assertNotIn("Sum", prompts[-1])

        # Staged issue chat allows either Q&A log_reply or code-change update_staging
        store.chat_issue(self.repo, r0.id, "Please handle None too", ok_pf, ok_dp)
        self.assertIn("munchkin_update_staging", prompts[-1])
        self.assertIn("munchkin_log_reply", prompts[-1])

        # ask_agent avoids raw .munchkin path leak and specifies responder_agent/responder_convo_id
        store.ask_agent(self.repo, r0.id, "agy", "c-p1", "agy", "c-p2", "Check interface?", ok_pf, ok_dp)
        self.assertNotIn(".munchkin/", prompts[-1])
        self.assertIn("munchkin_get_issue", prompts[-1])
        self.assertIn("responder_convo_id='c-p2'", prompts[-1])

    def test_claude_plugin_merge_idempotency_and_surgical_clear(self):
        rules_p = self.repo / ".claude" / "rules" / "munchkin.md"
        settings_p = self.repo / ".claude" / "settings.local.json"
        mcp_p = self.repo / ".mcp.json"
        self.assertTrue(rules_p.is_file())
        self.assertTrue(settings_p.is_file())
        self.assertTrue(mcp_p.is_file())

        exclude = (self.repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertIn(".claude/rules/munchkin.md", exclude)
        self.assertIn(".claude/settings.local.json", exclude)
        self.assertIn(".mcp.json", exclude)

        # Preserve existing user .mcp.json servers & user .claude/settings.local.json hooks/keys
        mcp_doc = json.loads(mcp_p.read_text(encoding="utf-8"))
        mcp_doc["customMeta"] = True
        mcp_doc["mcpServers"]["other"] = {"command": "echo", "args": ["hi"]}
        mcp_p.write_text(json.dumps(mcp_doc, indent=2), encoding="utf-8")

        st_doc = json.loads(settings_p.read_text(encoding="utf-8"))
        st_doc["enabledMcpjsonServers"] = ["other", "munchkin"]
        st_doc["customFlag"] = "keep"
        st_doc["hooks"]["PreToolUse"].insert(0, {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-hook"}]})
        settings_p.write_text(json.dumps(st_doc, indent=2), encoding="utf-8")

        # Idempotent re-init/restart preserves user entries and avoids duplicating Munchkin hooks
        store.restart_env(self.repo, self.munchkin_root)
        mcp_after_restart = json.loads(mcp_p.read_text(encoding="utf-8"))
        self.assertTrue(mcp_after_restart["customMeta"])
        self.assertIn("other", mcp_after_restart["mcpServers"])
        self.assertIn("munchkin", mcp_after_restart["mcpServers"])

        st_after_restart = json.loads(settings_p.read_text(encoding="utf-8"))
        self.assertEqual(st_after_restart["customFlag"], "keep")
        self.assertIn("other", st_after_restart["enabledMcpjsonServers"])
        self.assertEqual(st_after_restart["enabledMcpjsonServers"].count("munchkin"), 1)
        pre_entries = st_after_restart["hooks"]["PreToolUse"]
        munchkin_pre = [
            h
            for g in pre_entries
            for h in g.get("hooks", [])
            if plugin_gen.CLAUDE_HOOK_MARKER in h.get("command", "")
        ]
        user_pre = [g for g in pre_entries if g.get("matcher") == "Bash"]
        self.assertEqual(len(munchkin_pre), 1)
        self.assertEqual(len(user_pre), 1)

        # Surgical clear removes only Munchkin entries while keeping user config
        store.clear_env(self.repo)
        self.assertFalse(rules_p.exists())
        mcp_cleared = json.loads(mcp_p.read_text(encoding="utf-8"))
        self.assertNotIn("munchkin", mcp_cleared["mcpServers"])
        self.assertIn("other", mcp_cleared["mcpServers"])
        st_cleared = json.loads(settings_p.read_text(encoding="utf-8"))
        self.assertEqual(st_cleared["enabledMcpjsonServers"], ["other"])
        self.assertNotIn("Stop", st_cleared["hooks"])
        self.assertEqual(len(st_cleared["hooks"]["PreToolUse"]), 1)
        self.assertEqual(st_cleared["hooks"]["PreToolUse"][0]["matcher"], "Bash")

        # Empty .mcp.json and .claude/settings.local.json are unlinked on clear_env; tracked .mcp.json stays unexcluded
        mcp_p.unlink()
        settings_p.unlink()
        store.init_env(self.repo, self.munchkin_root)
        subprocess.run(["git", "-C", str(self.repo), "add", "-f", ".mcp.json"], check=True, capture_output=True)
        plugin_gen.add_git_excludes(self.repo)
        excl_tracked = (self.repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertNotIn(".mcp.json", excl_tracked)
        store.clear_env(self.repo)
        self.assertFalse(mcp_p.exists())
        self.assertFalse(settings_p.exists())
        self.assertFalse((self.repo / ".claude").exists())


if __name__ == "__main__":
    unittest.main()
