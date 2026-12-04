"""Batch Detail Clear of a refinement-line batch: its branch is `{stage}-{model}-{shard}`, not the Stage 2 Part name."""
import unittest
from pathlib import Path

from tests.fakes import HEAD1
from tests.test_issue_9928_s4 import OTHER, S4_DROP, S4_RELATION, world
from warroom import control
from warroom.store import STAGE3_METHOD


class RefineClear(unittest.TestCase):
    def setUp(self):
        self.w = world(self)
        self.assertTrue(self.w.store.start_stage3("codex", "continuous")[0])

    def batch(self, tag, branch):
        w = self.w
        path = w.paths.worktrees / f"{tag}-001"
        path.mkdir(parents=True)
        w.git.reg[str(path)] = branch
        bid = w.store.create_batch(method=STAGE3_METHOD, producer="codex", shard="001", batch=tag,
                                   branch=branch, worktree=str(path))
        w.store.update(bid, state="ERROR")
        return w.store.batch(bid), path

    def clear(self, b):
        ok, msg = control.request_clear(self.w.store, "codex", STAGE3_METHOD, b["id"])
        self.assertTrue(ok, msg)
        self.w.tick(2)

    def with_pr(self, branch, paths):
        w = self.w
        w.pr_info(7, HEAD1, head_ref=branch)
        w.gh.by_branch[branch] = [{"number": 7, "state": "OPEN", "headRefOid": HEAD1}]
        w.gh.files[7] = [{"path": p} for p in paths]
        w.git.remote[branch] = HEAD1
        w.git.local_head = HEAD1

    def assert_cleared(self, path):
        self.assertIsNone(self.w.store.clear_request("codex", STAGE3_METHOD))
        self.assertIsNone(self.w.store.active_batch("codex", STAGE3_METHOD))
        self.assertFalse(Path(path).exists())

    def test_stage4_batch_clears(self):
        b, path = self.batch("s4", "s4-codex-001")
        self.clear(b)
        self.assert_cleared(path)

    def test_stage3_batch_clears(self):
        b, path = self.batch("all", "s3-codex-001")
        self.clear(b)
        self.assert_cleared(path)

    def test_stage4_cross_shard_pr_is_closed(self):
        b, path = self.batch("s4", "s4-codex-001")
        self.with_pr("s4-codex-001", [S4_RELATION, OTHER])
        self.clear(b)
        self.assert_cleared(path)
        self.assertEqual(self.w.gh.pull(7)["state"], "closed")

    def test_stage4_pr_outside_its_scope_is_preserved(self):
        b, path = self.batch("s4", "s4-codex-001")
        self.with_pr("s4-codex-001", [S4_RELATION, S4_DROP.replace("001", "007")])
        self.clear(b)
        self.assertEqual(self.w.store.clear_request("codex", STAGE3_METHOD)["status"], "BLOCKED")
        self.assertTrue(path.exists())
        self.assertEqual(self.w.gh.pull(7)["state"], "open")

    def test_foreign_branch_is_preserved(self):
        b, path = self.batch("s4", "s3-codex-001-s4")
        self.clear(b)
        self.assertEqual(self.w.store.clear_request("codex", STAGE3_METHOD)["status"], "BLOCKED")
        self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
