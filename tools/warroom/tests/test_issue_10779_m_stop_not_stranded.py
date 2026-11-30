"""Issue #10779: a Maintainer Stop is consumed by its own Line even when another model keeps a stale Retry."""
import unittest

from tests.test_issue_1555 import world


class MaintainerStopNotStranded(unittest.TestCase):
    def test_pending_stop_is_consumed_despite_a_stale_retry_on_another_model(self):
        w = world(self)
        w.store.set_line("aaa", "m", retry_batch=3448)      # stale Retry that sorts first
        w.store.set_line("sonnet", "m", force_stop=1)
        w.sup._tick_maintenance()
        self.assertEqual(w.store.peek_line("sonnet", "m")["force_stop"], 0)


if __name__ == "__main__":
    unittest.main()
