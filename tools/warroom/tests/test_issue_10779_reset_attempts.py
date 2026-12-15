"""Issue #10779: a released review-fix gets its AI returns back after the shared defect was fixed."""
import unittest
from types import SimpleNamespace

from warroom import maintenance


class ResetAttempts(unittest.TestCase):
    def run_reset(self, kind):
        deleted = []
        fake = SimpleNamespace(_resume_kind=lambda b: kind, store=SimpleNamespace(delete=deleted.append))
        maintenance.Maintenance._reset_fix_apply_attempts(fake, {"id": 7})
        return deleted

    def test_fix_resume_clears_every_stage_counter_of_the_batch(self):
        self.assertEqual(self.run_reset("fix"), [f"{p}_fix_apply_attempts_7" for p in ("s4", "s5", "d1", "d2", "d3", "d4")])

    def test_other_resume_kinds_keep_their_counters(self):
        self.assertEqual(self.run_reset("s3_chunk"), [])


if __name__ == "__main__":
    unittest.main()
