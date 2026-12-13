import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from munchkin import plugin_gen, store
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


if __name__ == "__main__":
    unittest.main()
