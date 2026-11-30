"""Issue #10779: a pending review-fix judgment follows the approved shared-defect integration of its own branch."""
import json
import tempfile
import unittest
from types import SimpleNamespace

from warroom import supervisor

OLD, NEW = "a" * 40, "b" * 40


class Rebind(unittest.TestCase):
    def run_case(self, *, head=NEW, integrated=NEW, state="RELEASED", kind="worktree", contains=True, dirty=""):
        with tempfile.TemporaryDirectory() as wt:
            kv, logs = {}, []
            defect = {"batch_id": 7, "state": state, "fix_kind": kind, "integrated_sha": integrated}
            fake = SimpleNamespace(
                git=SimpleNamespace(head=lambda p: head, registered=lambda p: "br", dirty=lambda p: dirty,
                                    contains=lambda p, sha: contains),
                store=SimpleNamespace(defects=lambda states: [defect], set=kv.__setitem__,
                                      log=lambda *a, **k: logs.append(a)))
            b = {"id": 7, "worktree": wt, "branch": "br"}
            out = supervisor.Supervisor.rebind_integrated_fix_baseline(fake, b, "k", {"head": OLD, "nonce": "n"})
            return out, kv

    def test_rebinds_to_the_released_integration_head(self):
        out, kv = self.run_case()
        self.assertEqual(out["head"], NEW)
        self.assertEqual(json.loads(kv["k"])["head"], NEW)

    def test_overridden_recurrence_of_the_integrating_defect_still_proves_it(self):
        out, _ = self.run_case(state="OVERRIDDEN")
        self.assertEqual(out["head"], NEW)

    def test_anything_unproven_keeps_the_baseline(self):
        for kw in ({"integrated": "c" * 40}, {"state": "FIX_MERGED"}, {"kind": "runtime"},
                   {"contains": False}, {"dirty": " M x"}):
            out, kv = self.run_case(**kw)
            self.assertEqual(out["head"], OLD, kw)
            self.assertEqual(kv, {})


if __name__ == "__main__":
    unittest.main()
