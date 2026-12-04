"""Event-based proof: closing the gate just before a parallel launcher's slot fill leaves DB and files byte-identical.
Restart behaviour is covered by test_issue_3786_3787_units."""
import sqlite3
import threading
import unittest
from pathlib import Path



def snapshot(w):
    """Every DB row (except the per-tick heartbeat) and every file below the world's root, byte for byte."""
    conn = sqlite3.connect(w.store.path)
    try:
        dump = [line for line in conn.iterdump() if "heartbeat" not in line]
    finally:
        conn.close()
    files = {}
    for path in sorted(Path(w.tmp.name).rglob("*")):
        if path.is_file() and path.suffix not in (".sqlite", ".db") and not path.name.endswith(("-wal", "-shm")):
            files[str(path)] = path.read_bytes()
    return dump, files


def build_s3(case):
    from tests.test_issue_3149 import Helpers
    h = Helpers()
    h.addCleanup = case.addCleanup
    h.assertTrue = case.assertTrue
    w = h.world(3, cap=1)   # one slot: the other chunks wait for a freed slot, which is filled outside any admission
    return w, w.sup.s3p, lambda: h.respond(w, "001")



class DenialIsWriteFree(unittest.TestCase):
    def check(self, build):
        w, par, free_one = build(self)
        gate, seen = w.sup.launch_gate, {}
        original = par._fill_slots

        def closing_fill(*args, **kwargs):
            if "before" in seen or gate.held():   # inside an admitted launch the gate may close, but cannot deny it
                return original(*args, **kwargs)
            closer = threading.Thread(target=gate.close)
            closer.start()
            with gate._condition:
                self.assertTrue(gate._condition.wait_for(lambda: not gate._open, timeout=5))
            seen["before"] = snapshot(w)
            seen["launches"] = len(w.adapter.launches)
            try:
                return original(*args, **kwargs)
            finally:
                seen["closer"] = closer

        par._fill_slots = closing_fill
        free_one()   # a slot frees: the next tick collects the result and fills the slot with the next task
        w.tick()
        self.assertIn("before", seen, "the launcher never reached its slot fill")
        seen["closer"].join(5)
        self.assertEqual(snapshot(w), seen["before"])
        self.assertEqual(len(w.adapter.launches), seen["launches"])
        w.tick(2)   # a frozen lane stays frozen while the gate is closed
        self.assertEqual(snapshot(w)[1], seen["before"][1])
        self.assertEqual(len(w.adapter.launches), seen["launches"])


    def test_s3(self):
        self.check(build_s3)
