"""#10357 §3·§5: the one-time V2 transition deletes exactly the retired S1/S2/S3 history and keeps everything else."""
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from warroom import retire_v2
from warroom.config import Paths
from warroom.store import Store


class Transition(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.paths = Paths(repo_root=root, local=root / "local")
        self.db = root / "warroom.db"
        Store(self.db)   # the current schema
        self.c = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(self.c.close)
        self.ids = {name: self.batch(*spec) for name, spec in {
            "a": ("a", "codex", "001", "01"), "s2": ("s2", "codex", "001", "01-01"), "s3": ("s3", "codex", "001", "all"),
            "held": ("c", "codex", "002", "01"), "s4": ("s3", "codex", "001", "s4", "PRODUCING"),
            "d1": ("drop", "codex", "001", "d1"), "m": ("m", "claude", "maint", "101")}.items()}
        for n in range(1, retire_v2.SHARDS + 1):
            self.kv(f"s3_ok_{n:03d}", f"sha{n}")
        for name, bid in self.ids.items():
            self.c.execute("INSERT INTO runs (batch_id, kind, started_at, ended_at, log_file) VALUES (?, 'k', 1, 2, ?)",
                           (bid, str(self.paths.local / "logs" / f"{name}.log")))
            self.c.execute("INSERT INTO events (batch_id, ts, level, msg) VALUES (?, 1, 'info', 'x')", (bid,))
            self.kv(f"last_poll_{bid}", "1")
            self.kv(f"s3_mode_{bid}", "parallel")
        self.c.execute("INSERT INTO s2_tasks (batch_id, task, chunk_id, updated_at) VALUES (?, '001', '001', 1)",
                       (self.ids["s4"],))
        self.c.execute("INSERT INTO s2_tasks (batch_id, task, chunk_id, updated_at) VALUES (?, '001', '001', 1)",
                       (self.ids["s2"],))
        for line in ("codex/a", "codex/s3", ""):
            self.c.execute("INSERT INTO events (batch_id, ts, level, msg, line) VALUES (NULL, 1, 'info', 'line', ?)",
                           (line,))
        for model, method, run in (("codex", "a", 0), ("codex", "s2", 1), ("codex", "c", 0), ("codex", "s3", 1),
                                   ("claude", "drop", 1)):
            self.c.execute("INSERT INTO lines (model, method, run) VALUES (?, ?, ?)", (model, method, run))
        self.defect(self.ids["s2"], "RELEASED")                       # retired with its batch
        self.defect(self.ids["held"], "UNVERIFIED")                   # unresolved: its retired batch is kept
        self.kv("s2_ok_001_01_01", "x")
        self.kv("s2_wait_codex", "x")
        self.kv("ab_sha_9999_1", "orphan")                            # an S1 key whose batch row was already gone
        self.kv("heartbeat", "1")

    def batch(self, method, producer, shard, batch, state="COMPLETE"):
        now = time.time()
        return self.c.execute(
            "INSERT INTO batches (method, producer, shard, batch, branch, worktree, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (method, producer, shard, batch, f"{method}-{shard}-{batch}",
                                                  str(self.paths.worktrees / f"{method}-{batch}"), state, now, now)).lastrowid

    def kv(self, key, value):
        self.c.execute("INSERT INTO kv (key, value) VALUES (?, ?)", (key, value))

    def defect(self, bid, state):
        did = self.c.execute("INSERT INTO defects (event_key, batch_id, source, state, report, created_at, updated_at) "
                             "VALUES (?, ?, 'report', ?, '{}', 1, 1)", (f"report:{bid}:{state}", bid, state)).lastrowid
        self.kv(f"defect_release_try_{did}", "1")
        return did

    def transition(self, **kw):
        return retire_v2.run(self.db, self.paths, dry_run=False, backup_dir=Path(self.tmp.name) / "bk", config=None, **kw)

    def rows(self, sql, *args):
        return [tuple(r) for r in self.c.execute(sql, args)]

    def test_exactly_the_retired_history_goes_and_a_rerun_changes_nothing(self):
        ok = dict(self.rows("SELECT key, value FROM kv WHERE key LIKE 's3_ok_%'"))
        report = self.transition()
        ids = self.ids
        self.assertEqual(sorted(r[0] for r in self.rows("SELECT id FROM batches")),
                         sorted([ids["held"], ids["s4"], ids["d1"], ids["m"]]))
        self.assertEqual(report["plan"]["held_batches"], {ids["held"]: "미해결 결함 #2 (UNVERIFIED)"})
        self.assertEqual(dict(self.rows("SELECT key, value FROM kv WHERE key LIKE 's3_ok_%'")), ok)   # byte for byte
        kept_keys = {r[0] for r in self.rows("SELECT key FROM kv WHERE key NOT LIKE 's3_ok_%'")}
        self.assertEqual(kept_keys, {f"{p}_{ids[n]}" for p in ("last_poll", "s3_mode") for n in ("held", "s4", "d1", "m")}
                         | {"defect_release_try_2", "heartbeat"})   # `s3_*` of S4 stays: the ID decides, not the prefix
        self.assertEqual(self.rows("SELECT batch_id FROM s2_tasks"), [(ids["s4"],)])
        self.assertEqual(sorted(r[0] for r in self.rows("SELECT line FROM events WHERE batch_id IS NULL")), ["", "codex/s3"])
        self.assertEqual(self.rows("SELECT state FROM defects"), [("UNVERIFIED",)])   # never closed to be deleted
        self.assertEqual(sorted(self.rows("SELECT model, method, run FROM lines")),
                         [("claude", "drop", 0), ("codex", "c", 0), ("codex", "s3", 1)])   # S4 001 is still running
        self.assertEqual(report["plan"]["orphan_kv"], 1)
        backup = sqlite3.connect(report["backup"])
        self.assertEqual(backup.execute("SELECT count(*) FROM batches").fetchone()[0], 7)   # restorable as it was
        backup.close()
        manifest = json.loads(Path(report["file_manifest"]).read_text())
        self.assertEqual(sorted(Path(f).name for f in manifest["files"]), ["a.log", "s2.log", "s3.log"])

        again = self.transition()
        self.assertEqual((again["plan"]["batches"], again["plan"]["kv"], again["counts_before"]),
                         (0, 0, again["counts_after"]))

    def test_a_live_retired_target_or_a_missing_completion_key_blocks_before_any_delete(self):
        self.c.execute("UPDATE batches SET state='PRODUCING' WHERE id=?", (self.ids["s2"],))
        with self.assertRaises(retire_v2.TransitionBlocked):
            self.transition()
        self.c.execute("UPDATE batches SET state='COMPLETE' WHERE id=?", (self.ids["s2"],))
        self.defect(self.ids["s3"], "HELD")   # V2 cannot read an S3 batch: it is never kept, the transition stops
        with self.assertRaises(retire_v2.TransitionBlocked):
            self.transition()
        self.c.execute("DELETE FROM defects WHERE batch_id=?", (self.ids["s3"],))
        self.c.execute("DELETE FROM kv WHERE key='s3_ok_428'")
        with self.assertRaises(retire_v2.TransitionBlocked):
            self.transition()
        self.assertEqual(self.rows("SELECT count(*) FROM batches"), [(7,)])

    def test_the_operating_db_needs_the_supervisor_and_launch_locks(self):
        paths = Paths(repo_root=Path(self.tmp.name), local=Path(self.tmp.name))
        with mock.patch("warroom.supervisor.acquire_lock", return_value=None):
            with self.assertRaises(retire_v2.TransitionBlocked):
                retire_v2.run(paths.db, paths, dry_run=False, backup_dir=Path(self.tmp.name) / "bk", config=None)
        self.assertEqual(self.rows("SELECT count(*) FROM batches"), [(7,)])

    def test_only_the_s2_s3_settings_leave_the_operating_config(self):
        config = Path(self.tmp.name) / "config.json"
        config.write_text(json.dumps({"stage2_max_parallel": 8, "refine_max_parallel": 4,
                                      "assignments": {"stage2": {"codex": "p"}, "stage3": {"codex": "p"},
                                                      "stage4": {"codex": "p"}}}))
        self.assertEqual(retire_v2.clean_config(config), ["stage2_max_parallel", "assignments.stage2", "assignments.stage3"])
        self.assertEqual(json.loads(config.read_text()), {"refine_max_parallel": 4, "assignments": {"stage4": {"codex": "p"}}})
        self.assertTrue(config.with_name("config.json.pre-v2").exists())
        self.assertEqual(retire_v2.clean_config(config), [])


if __name__ == "__main__":
    unittest.main()
