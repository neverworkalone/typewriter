"""Issue #10779: a Maintainer integration must move the review-fix baseline with the worktree HEAD."""
import json
import unittest
from types import SimpleNamespace

from warroom import maintenance, refine
from warroom.store import STAGE3_METHOD

OLD, NEW, OTHER = "a" * 40, "b" * 40, "c" * 40


class Store(dict):
    def get(self, k):
        return dict.get(self, k)

    def log(self, *a, **k):
        pass


def run(base, *, head=NEW, contains=True, branch="br", method=STAGE3_METHOD, wt="/w"):
    store = Store({"s4_fix_start_7": json.dumps(base)} if base is not None else {})
    git = SimpleNamespace(registered=lambda p: branch, head=lambda p: head, contains=lambda p, sha: contains)
    key = SimpleNamespace(_key=lambda name, b: f"{refine.spec_for(b).fix.prefix}_fix_{name}_{b['id']}")
    fake = SimpleNamespace(store=store, sup=SimpleNamespace(git=git, _refine_fix=lambda b: key))
    b = {"id": 7, "method": method, "batch": "s4", "branch": "br", "worktree": wt}
    return maintenance.Maintenance._retargeted_fix_baselines(fake, b, NEW)


class RetargetFixBaseline(unittest.TestCase):
    base = {"branch": "br", "worktree": "/w", "head": OLD, "supervised": True}

    def test_baseline_moves_to_integrated_head(self):
        (key, raw), = run(self.base)
        self.assertEqual(key, "s4_fix_start_7")
        moved = json.loads(raw)
        self.assertEqual(moved["head"], NEW)
        self.assertEqual({k: v for k, v in moved.items() if k != "head"}, {k: v for k, v in self.base.items() if k != "head"})

    def test_no_baseline_means_nothing_to_move(self):
        self.assertEqual(run(None), [])

    def test_unprovable_baseline_is_held(self):
        self.assertIsNone(run(self.base, contains=False))
        self.assertIsNone(run(self.base, head=OTHER))
        self.assertIsNone(run(self.base, branch="other"))
        self.assertIsNone(run({**self.base, "worktree": "/x"}))
        self.assertIsNone(run({**self.base, "head": "bad"}))


if __name__ == "__main__":
    unittest.main()
