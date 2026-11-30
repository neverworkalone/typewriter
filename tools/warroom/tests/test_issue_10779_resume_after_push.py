"""Issue #10779: a retry after the Supervisor's own approved integration already pushed must not hold on remote_head."""
import tempfile
import unittest
from types import SimpleNamespace

from warroom import maintenance

OLD, NEW, OTHER = "a" * 40, "b" * 40, "c" * 40


class PreservedAfterOwnPush(unittest.TestCase):
    def check(self, remote, head, proof, defect):
        with tempfile.TemporaryDirectory() as wt:
            facts = {"head": head, "remote_head": remote, "dirty": False, "pr_number": 5, "pr_head": OLD}
            obs = {"git": {"status": "ok", "value": {**facts, "head": OLD, "remote_head": OLD}},
                   "checkpoint": {"status": "missing"}, "runs": {"status": "missing"}}
            fake = SimpleNamespace(_git_facts=lambda b: facts, _scratch_digests=lambda b: None,
                                   _fix_merged_integration_proof=lambda b, d, old, new: proof,
                                   store=SimpleNamespace(runs=lambda i: []))
            return maintenance.Maintenance._preserved(fake, {"worktree": wt, "id": 1}, obs, True, defect=defect)

    def test_own_proven_push_is_accepted(self):
        self.assertIsNone(self.check(NEW, NEW, {"head": NEW}, object()))

    def test_unproven_or_foreign_remote_move_still_holds(self):
        self.assertIn("remote_head", self.check(NEW, NEW, None, object()))
        self.assertIn("remote_head", self.check(OTHER, NEW, {"head": NEW}, object()))
        self.assertIn("remote_head", self.check(NEW, NEW, {"head": NEW}, None))


if __name__ == "__main__":
    unittest.main()
