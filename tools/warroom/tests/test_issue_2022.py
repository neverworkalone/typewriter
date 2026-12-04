"""#2022: Maintainer issue ownership, clear, stop, retry, and drain semantics.

Invariant: every Maintainer control acts on the exact Issue + execution shown, only on the Maintainer Line, and a Clear
removes only a proven-owned execution (fail closed otherwise) while the urgent Issue, its defects and the PAUSED
origin batch stay untouched and nothing restarts without an explicit Retry. Fake AI/GitHub/git only.
"""
import unittest
from unittest import mock
from pathlib import Path

from tests.fakes import HEAD1
from tests.test_issue_1555 import (MERGE, make_batch, maintainer_row, produce_and_report, run_maintainer_to_merge,
                                   world)
from warroom import control
from warroom.store import CLEARED_HOLD


def start_maintainer(w):
    """A producing batch reports a defect; the Maintainer (sonnet) is running on urgent Issue #101."""
    b = produce_and_report(w)
    w.tick()
    m = maintainer_row(w)
    assert m["producer"] == "sonnet" and m["state"] in ("PREPARE", "PRODUCING"), m["state"]
    return b, m


def open_pr(w, n=50, head=HEAD1):
    w.pr_info(n, head, head_ref="maint-101")
    w.gh.by_branch["maint-101"] = [{"number": n, "state": "OPEN", "headRefOid": head}]
    w.git.remote["maint-101"] = head
    w.git.local_head = head


class World2022(unittest.TestCase):
    def setUp(self):
        self.w = world()

    def tearDown(self):
        self.w.tmp.cleanup()

    def clear(self, m, issue=101):
        return control.request_clear(self.w.store, "sonnet", "m", m["id"], issue)

    def assert_origin_untouched(self, b):
        w = self.w
        now = w.row()
        self.assertEqual((now["state"], now["pause_reason"], now["session_id"]), ("PAUSED", "shared_defect", b["session_id"]))
        self.assertTrue(Path(b["worktree"]).exists())
        self.assertEqual([(d["state"], d["issue_number"]) for d in w.store.defects()], [("LINKED", 101)])
        self.assertEqual(len(w.gh.created), 1)


class MaintainerStatus(World2022):
    def test_control_status_binds_actions_to_the_active_maintainer_issue(self):
        w = self.w
        st = control.maintainer_status(w.store, w.cfg, control.maintainer_producer(w.store, w.cfg))
        self.assertEqual((st["state"], st["maintainer"]["issue"]), ("IDLE", None))
        self.assertFalse(st["can_drain"] or st["can_stop"] or st["can_clear"] or st["can_retry"])
        self.assertEqual(control.maintainer_producer(w.store, w.cfg, "deepseek"), "sonnet")   # not the card's column
        b, m = start_maintainer(w)
        w.store.ensure_maintenance(150)                  # an older, still queued Issue
        w.store.update_maintenance(150, created_at=1)
        st = control.maintainer_status(w.store, w.cfg, "sonnet")
        self.assertEqual((st["state"], st["maintainer"]["issue"], st["batch_id"]), ("PRODUCING", 101, m["id"]))
        self.assertEqual([n for n, _ in st["maintainer"]["others"]], [150])
        self.assertTrue(st["can_stop"] and st["can_drain"] and not st["can_retry"])
        self.assertFalse(control.retry_maintainer(w.store))
        w.store.update(m["id"], state="ERROR", error="원인 [x] 전문 " * 40, pid=None)
        st = control.maintainer_status(w.store, w.cfg, "sonnet")
        self.assertEqual((st["state"], st["maintainer"]["issue"], st["batch_id"]), ("ERROR", 101, m["id"]))
        self.assertTrue(st["can_retry"] and st["can_clear"] and not st["can_stop"])
        self.assertTrue(control.retry_maintainer(w.store))


class MaintainerClear(World2022):
    def test_clear_with_open_pr_removes_only_the_execution_and_keeps_the_issue_held(self):
        w = self.w
        b, m = start_maintainer(w)
        open_pr(w)
        self.assertTrue(self.clear(m)[0])
        w.tick(3)
        self.assertEqual(w.gh.closed, [50])                       # closed, never merged
        self.assertEqual(w.git.remote_deleted, ["maint-101"])
        self.assertEqual([x for x in w.git.discarded if x[1] == "maint-101"][0][1], "maint-101")
        self.assertIsNone(maintainer_row(w))                      # no ghost ACTIVE
        row = w.store.maintenance(101)
        self.assertEqual((row["state"], row["batch_id"], row["hold_reason"]), ("HELD", None, CLEARED_HOLD))
        self.assertIsNone(w.store.clear_request("sonnet", "m"))
        self.assert_origin_untouched(b)
        launches, claims = len(w.adapter.launches), len(w.store.all_batches())
        w.tick(5)                                                 # nothing restarts, nothing is released or duplicated
        self.assertEqual((len(w.adapter.launches), len(w.store.all_batches())), (launches, claims))
        self.assertEqual(w.git.integrated, [])
        self.assertEqual(w.store.maintenance(101)["state"], "HELD")
        st = control.maintainer_status(w.store, w.cfg, "sonnet")
        self.assertEqual((st["state"], st["can_retry"], st["can_clear"], st["can_stop"]), ("HELD", True, False, False))
        # explicit Retry starts exactly one new attempt for the SAME Issue
        self.assertTrue(control.retry_maintainer(w.store, 101))
        self.assertFalse(control.retry_maintainer(w.store, 101))  # a repeated request requeues nothing
        w.tick(2)
        again = maintainer_row(w)
        self.assertEqual((again["batch"], again["branch"], w.store.maintenance(101)["batch_id"]), ("101", "maint-101", again["id"]))
        self.assertEqual(len([x for x in w.store.all_batches() if x["method"] == "m"]), 1)
        self.assertEqual(len(w.gh.created), 1)

    def test_clear_request_cannot_target_another_issue_or_execution(self):
        w = self.w
        b, m = start_maintainer(w)
        w.store.ensure_maintenance(999)
        for args in ((m["id"], 999), (m["id"], None), (m["id"] + 7, 101)):
            ok, _ = control.request_clear(w.store, "sonnet", "m", *args)
            self.assertFalse(ok, args)
        self.assertEqual(control.request_clear(w.store, "deepseek", "m", m["id"], 101)[0], False)
        w.tick(2)
        self.assertEqual((maintainer_row(w)["id"], w.store.maintenance(101)["batch_id"]), (m["id"], m["id"]))

    def test_unverifiable_ownership_fails_closed_and_preserves_everything(self):
        w = self.w
        b, m = start_maintainer(w)
        open_pr(w)
        w.pr_info(50, HEAD1, head_ref="someone-elses-branch")
        self.assertTrue(self.clear(m)[0])
        w.tick(3)
        self.assertEqual((w.gh.closed, w.git.remote_deleted), ([], []))
        row = maintainer_row(w)
        self.assertEqual(row["state"], "CLEARING")
        self.assertEqual(w.store.clear_request("sonnet", "m")["status"], "BLOCKED")
        self.assertEqual((w.store.maintenance(101)["state"], w.store.maintenance(101)["batch_id"]), ("ACTIVE", m["id"]))
        self.assertTrue(Path(m["worktree"]).exists())
        self.assert_origin_untouched(b)
        n = len(w.adapter.launches)
        w.tick(4)
        self.assertEqual(len(w.adapter.launches), n)             # CLEARING pins it: nothing relaunches

    def test_a_branch_that_is_not_the_issues_own_is_refused(self):
        w = self.w
        b, m = start_maintainer(w)
        w.store.update(m["id"], branch="maint-102")
        self.assertTrue(self.clear(m)[0])
        w.tick(3)
        self.assertEqual(w.store.clear_request("sonnet", "m")["status"], "BLOCKED")
        self.assertEqual(w.git.discarded, [])

    def test_a_merged_pr_is_never_abandoned_it_goes_through_the_normal_cleanup(self):
        w = self.w
        b, m = start_maintainer(w)
        open_pr(w)
        w.pr_info(50, HEAD1, state="closed", merged=True, head_ref="maint-101", merge_sha=MERGE)
        self.assertTrue(self.clear(m)[0])
        w.tick(4)
        self.assertEqual((w.gh.closed, w.git.remote_deleted), ([], []))
        self.assertEqual(maintainer_row(w)["state"], "COMPLETE")
        self.assertEqual(w.store.maintenance(101)["state"], "DONE")
        self.assertIsNone(w.store.clear_request("sonnet", "m"))

    def test_clear_waits_for_the_ai_to_exit_before_deleting_anything(self):
        w = self.w
        b, m = start_maintainer(w)
        pid = w.store.batch(m["id"])["pid"]
        self.assertIsNotNone(pid)
        self.assertTrue(self.clear(m)[0])
        w.tick()
        self.assertTrue(Path(m["worktree"]).exists())            # the first tick only stops the AI: nothing removed yet
        w.tick(3)                                                # exit confirmed -> teardown
        self.assertIsNone(maintainer_row(w))
        self.assertFalse(Path(m["worktree"]).exists())
        self.assertEqual(w.store.maintenance(101)["state"], "HELD")


class MaintainerControls(World2022):
    def test_stop_pauses_only_the_maintainer_and_retry_is_pinned_to_the_screen(self):
        w = self.w
        other = make_batch(w, "drop", "claude", "004", "d1", "s3_chunk_new", state="PAUSED")   # another Line's batch
        b, m = start_maintainer(w)
        self.assertTrue(control.stop_maintainer(w.store, "sonnet", m["id"]))
        w.tick(2)
        paused = maintainer_row(w)
        self.assertEqual(paused["state"], "PAUSED")
        self.assertTrue(Path(m["worktree"]).exists())
        self.assertEqual(w.store.maintenance(101)["batch_id"], m["id"])
        self.assertEqual(w.store.batch(other["id"])["state"], other["state"])   # no other Line was touched
        self.assertFalse(control.retry_maintainer(w.store, 101, m["id"] + 1))   # stale batch id
        self.assertFalse(control.retry_maintainer(w.store, 999, m["id"]))       # stale Issue
        self.assertTrue(control.retry_maintainer(w.store, 101, m["id"]))
        w.tick(2)
        self.assertEqual(maintainer_row(w)["state"], "PRODUCING")
        self.assertEqual(len([x for x in w.store.all_batches() if x["method"] == "m"]), 1)

    def test_retry_collects_merged_pr_without_relaunch_and_preserves_failure_on_query_error(self):
        w = self.w
        _, m = start_maintainer(w)
        w.adapter.finish(m["pid"])
        w.store.finish_runs(m["id"], 1)
        open_pr(w)
        w.store.update(m["id"], state="PAUSED", paused_from="FIXING", pid=None,
                       pr_number=50, head_sha=HEAD1, error="permission denied")
        self.assertTrue(control.retry_maintainer(w.store, 101, m["id"]))
        launches = len(w.adapter.launches)
        w.gh.fail_pull = True
        w.sup._tick_maintenance()
        self.assertEqual(w.store.batch(m["id"])["state"], "PAUSED")
        self.assertEqual(len(w.adapter.launches), launches)
        w.gh.fail_pull = False
        w.pr_info(50, HEAD1, state="closed", merged=True, head_ref="maint-101", merge_sha=MERGE)
        w.sup._tick_maintenance()
        self.assertEqual(w.store.batch(m["id"])["state"], "MERGED")
        self.assertEqual(len(w.adapter.launches), launches)

    def test_retry_does_not_relaunch_for_unowned_unmerged_pr(self):
        for state in ("open", "closed"):
            with self.subTest(state=state):
                w = world()
                try:
                    _, m = start_maintainer(w)
                    w.adapter.finish(m["pid"])
                    w.store.finish_runs(m["id"], 1)
                    w.pr_info(50, HEAD1, state=state, merged=False, head_ref="another-branch")
                    w.store.update(m["id"], state="PAUSED", paused_from="FIXING", pid=None,
                                   pr_number=50, head_sha=HEAD1, error="permission denied")
                    self.assertTrue(control.retry_maintainer(w.store, 101, m["id"]))
                    launches = len(w.adapter.launches)
                    w.sup._tick_maintenance()
                    self.assertEqual(w.store.batch(m["id"])["state"], "PAUSED")
                    self.assertEqual(len(w.adapter.launches), launches)
                finally:
                    w.tmp.cleanup()

    def test_retry_is_consumed_on_its_producer_when_other_model_sorts_first(self):
        w = self.w
        _, m = start_maintainer(w)
        w.adapter.finish(m["pid"])
        w.store.finish_run(w.store.runs(m["id"])[0]["id"], 0)
        w.store.update(m["id"], state="ERROR", paused_from="PRODUCING", pid=None, error="failed")
        w.store.set_line("sonnet", "m", run=0)
        w.store.line("alpha", "m")
        self.assertTrue(control.retry_maintainer(w.store, 101, m["id"]))
        w.sup._tick_maintenance()
        self.assertEqual(w.store.batch(m["id"])["state"], "PRODUCING")
        self.assertIsNone(w.store.line("sonnet", "m")["retry_batch"])
        self.assertEqual(w.store.line("alpha", "m")["run"], 0)

    def test_retry_uses_the_selected_issue_batch_when_a_newer_attempt_exists(self):
        w = self.w
        _, first = start_maintainer(w)
        first_run = w.store.runs(first["id"])[0]
        w.store.finish_run(first_run["id"], 0)
        w.store.update(first["id"], state="ERROR", paused_from="PRODUCING", pid=None,
                       error="first issue failed")

        w.gh.issues[202] = {"state": "open", "labels": ["urgent"], "title": "Issue 202", "body": "diagnosis"}
        w.store.ensure_maintenance(202)
        second_id = w.store.claim_maintenance(
            202, "sonnet", "maint-202", str(w.paths.worktrees / "maint-202"),
        )
        self.assertIsNotNone(second_id)
        w.store.update(second_id, state="PRODUCING", pid=12345, paused_from="PRODUCING")
        self.assertFalse(control.retry_maintainer(w.store, 101, first["id"]))
        self.assertIsNone(w.store.line("sonnet", "m")["retry_batch"])

        w.store.update(second_id, state="ERROR", pid=None, error="second issue failed")
        self.assertEqual(w.store.active_batch("sonnet", "m")["id"], second_id)
        self.assertTrue(control.retry_maintainer(w.store, 101, first["id"]))
        self.assertEqual(w.store.line("sonnet", "m")["retry_batch"], first["id"])
        self.assertEqual(w.store.batch(second_id)["state"], "ERROR")

    def test_retry_recovers_maintainer_code_pr_without_candidate_claim(self):
        w = self.w
        _, m = start_maintainer(w)
        run_id = w.store.runs(m["id"])[0]["id"]
        w.adapter.finish(m["pid"])
        with mock.patch.object(w.sup.maint, "_start"):   # #5245: no PR yet → the attempt waits in the continuation queue
            w.tick()
        self.assertEqual((maintainer_row(w)["state"], maintainer_row(w)["pause_reason"]), ("PAUSED", "maintainer_continuation"))
        self.assertEqual(w.store.get("verified_completion_run_" + str(m["id"])), str(run_id))

        open_pr(w)
        w.gh.files[50] = [{"path": "tools/warroom/prompts/m.md"}]
        launches = len(w.adapter.launches)
        self.assertTrue(control.retry_maintainer(w.store, 101, m["id"]))
        w.tick()
        self.assertEqual(maintainer_row(w)["state"], "PRODUCING")
        w.tick()

        recovered = maintainer_row(w)
        self.assertEqual((recovered["state"], recovered["pr_number"], recovered["head_sha"]),
                         ("WAITING_REVIEW", 50, HEAD1))
        self.assertEqual(len(w.adapter.launches), launches)

    def test_retry_recovers_merged_maintainer_code_pr_through_cleanup_without_ai(self):
        w = self.w
        source, m = start_maintainer(w)
        run_id = w.store.runs(m["id"])[0]["id"]
        w.adapter.finish(m["pid"])
        with mock.patch.object(w.sup.maint, "_start"):   # #5245: no PR yet → the attempt waits in the continuation queue
            w.tick()
        self.assertEqual((maintainer_row(w)["state"], maintainer_row(w)["pause_reason"]), ("PAUSED", "maintainer_continuation"))
        self.assertEqual(w.store.get("verified_completion_run_" + str(m["id"])), str(run_id))

        w.pr_info(50, HEAD1, state="closed", merged=True, head_ref="maint-101", merge_sha=MERGE)
        w.gh.by_branch["maint-101"] = [{
            "number": 50, "state": "CLOSED", "headRefOid": HEAD1, "mergedAt": "2026-11-06T07:00:00Z",
        }]
        w.gh.files[50] = [{"path": "tools/warroom/prompts/m.md"}]
        launches = len(w.adapter.launches)
        self.assertTrue(control.retry_maintainer(w.store, 101, m["id"]))
        w.tick()
        w.tick()

        with w.sup.lanes.try_hold(source["producer"], source["method"]) as held:
            self.assertTrue(held)
            w.tick(5)
            self.assertEqual(maintainer_row(w)["state"], "COMPLETE")
            self.assertEqual(w.store.maintenance(101)["state"], "DONE")
            defect, = w.store.defects()
            self.assertEqual(defect["state"], "FIX_MERGED")
            self.assertEqual(w.store.batch(source["id"])["state"], "PAUSED")
        self.assertEqual(len(w.adapter.launches), launches)

    def test_retry_fails_closed_when_multiple_maintainer_prs_share_the_owned_branch(self):
        w = self.w
        _, m = start_maintainer(w)
        run_id = w.store.runs(m["id"])[0]["id"]
        w.adapter.finish(m["pid"])
        with mock.patch.object(w.sup.maint, "_start"):   # #5245: no PR yet → the attempt waits in the continuation queue
            w.tick()
        self.assertEqual((maintainer_row(w)["state"], maintainer_row(w)["pause_reason"]), ("PAUSED", "maintainer_continuation"))
        self.assertEqual(w.store.get("verified_completion_run_" + str(m["id"])), str(run_id))

        for number in (50, 51):
            w.pr_info(number, HEAD1, head_ref="maint-101")
            w.gh.files[number] = [{"path": "tools/warroom/prompts/m.md"}]
        w.gh.by_branch["maint-101"] = [
            {"number": 50, "state": "OPEN", "headRefOid": HEAD1},
            {"number": 51, "state": "OPEN", "headRefOid": HEAD1},
        ]
        launches = len(w.adapter.launches)
        self.assertTrue(control.retry_maintainer(w.store, 101, m["id"]))
        w.tick()
        w.tick()

        current = maintainer_row(w)
        self.assertEqual(current["state"], "ERROR")
        self.assertIsNone(current["pr_number"])
        self.assertIn("PR이 여러 개 있습니다", current["error"])
        self.assertTrue(Path(m["worktree"]).exists())
        self.assertEqual(len(w.adapter.launches), launches)

    def test_stop_bound_to_a_finished_issue_never_stops_the_next_one(self):
        w = self.w
        b, m = start_maintainer(w)
        w.store.ensure_maintenance(202)
        w.gh.issues[202] = {"state": "open", "labels": ["urgent"], "title": "t", "body": ""}
        run_maintainer_to_merge(w, 101)                          # A completes, B (#202) is claimed
        w.tick(2)
        nxt = w.store.active_batch("sonnet", "m")
        self.assertEqual(nxt["batch"], "202")
        self.assertFalse(control.stop_maintainer(w.store, "sonnet", m["id"]))   # Yes on A's stale confirmation
        w.tick(2)
        self.assertEqual(w.store.active_batch("sonnet", "m")["state"], "PRODUCING")
        # a request that was accepted for A but is consumed after B was claimed is dropped by the Supervisor
        w.store.set("stop_pin_sonnet_m", str(m["id"]))
        w.store.set_line("sonnet", "m", force_stop=1)
        w.tick(2)
        self.assertEqual((w.store.active_batch("sonnet", "m")["id"], w.store.active_batch("sonnet", "m")["state"]), (nxt["id"], "PRODUCING"))
        self.assertIsNone(w.store.get("stop_pin_sonnet_m"))
        self.assertEqual(w.store.peek_line("sonnet", "m")["force_stop"], 0)
        self.assertTrue(control.stop_maintainer(w.store, "sonnet", nxt["id"]))    # the current execution still stops
        w.tick(2)
        self.assertEqual(w.store.active_batch("sonnet", "m")["state"], "PAUSED")


    def test_drain_finishes_the_current_issue_but_claims_no_next_one(self):
        w = self.w
        b, m = start_maintainer(w)
        w.store.ensure_maintenance(202)
        w.gh.issues[202] = {"state": "open", "labels": ["urgent"], "title": "t", "body": ""}
        control.set_drain(w.store, "sonnet", "m", True)
        st = control.maintainer_status(w.store, w.cfg, "sonnet")
        self.assertTrue(st["line_drain"] and st["can_drain"])
        run_maintainer_to_merge(w, 101)                           # the current Issue completes normally ...
        self.assertEqual(w.store.maintenance(101)["state"], "DONE")
        w.tick(4)                                                 # ... and the next is NOT claimed
        self.assertEqual((w.store.maintenance(202)["state"], w.store.maintenance(202)["batch_id"]), ("QUEUED", None))
        self.assertTrue(w.store.maintenance_drained())            # Drain survives the completion until cancelled
        control.set_drain(w.store, "sonnet", "m", False)
        w.tick(2)
        self.assertEqual(w.store.maintenance(202)["state"], "ACTIVE")


    def test_drain_stop_all_and_drain_all_never_touch_the_maintainer(self):
        w = self.w
        b, m = start_maintainer(w)
        control.stop_all(w.store)
        control.drain_all(w.store, [("deepseek", "a"), ("sonnet", "a")])
        w.tick(2)
        self.assertEqual(maintainer_row(w)["state"], "PRODUCING")
        self.assertFalse(w.store.maintenance_drained())

if __name__ == "__main__":
    unittest.main()
