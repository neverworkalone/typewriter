"""SQLite persistent state. Short-lived connections: TUI and Supervisor share the file."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .usage import parse_usage

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  method TEXT NOT NULL, producer TEXT NOT NULL,
  shard TEXT NOT NULL, batch TEXT NOT NULL,
  branch TEXT NOT NULL, worktree TEXT NOT NULL,
  state TEXT NOT NULL, paused_from TEXT,
  pr_number INTEGER, head_sha TEXT, session_id TEXT,
  pid INTEGER, exit_file TEXT, log_file TEXT, run_kind TEXT,
  model_tier TEXT NOT NULL DEFAULT 'free',
  retries INTEGER NOT NULL DEFAULT 0, retry_after REAL,
  records_done INTEGER, records_total INTEGER,
  error TEXT, merged INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  UNIQUE(method, producer, shard, batch)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER,
  ts REAL NOT NULL, level TEXT NOT NULL, msg TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handled_events (
  batch_id INTEGER NOT NULL, pr INTEGER NOT NULL, head_sha TEXT NOT NULL,
  event_key TEXT NOT NULL, ts REAL NOT NULL,
  PRIMARY KEY (batch_id, pr, head_sha, event_key)
);
-- Operator Clear: one batch-ID-specific request per unfinished batch; the Supervisor owns the teardown.
CREATE TABLE IF NOT EXISTS clear_requests (
  batch_id INTEGER PRIMARY KEY, model TEXT NOT NULL, method TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'REQUESTED',   -- REQUESTED (teardown runs) | BLOCKED (waits for an operator retry)
  error TEXT, note TEXT NOT NULL DEFAULT '', prior_state TEXT, requested_at REAL NOT NULL
);
"""

# Additive migration (user_version 2): per-Line controls and run history. Existing tables/rows
# are never rewritten or dropped; legacy kv controls and logs are imported by _migrate.
SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS lines (
  model TEXT NOT NULL, method TEXT NOT NULL,
  mode TEXT NOT NULL DEFAULT 'single', run INTEGER NOT NULL DEFAULT 0,
  drain INTEGER NOT NULL DEFAULT 0, force_stop INTEGER NOT NULL DEFAULT 0,
  retry_batch INTEGER, blocked TEXT NOT NULL DEFAULT '',
  model_tier TEXT NOT NULL DEFAULT 'free', updated_at REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (model, method)
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER NOT NULL,
  kind TEXT NOT NULL, session_id TEXT, pid INTEGER,
  log_file TEXT, exit_file TEXT,
  started_at REAL NOT NULL, ended_at REAL, exit_status TEXT
);
CREATE INDEX IF NOT EXISTS runs_batch ON runs(batch_id);
CREATE INDEX IF NOT EXISTS events_line ON events(batch_id);
"""
# Additive migration (user_version 3): every run records the CLI model ID and reasoning effort it was pinned to.
# Old runs keep NULL; nothing is rewritten.
RUN_COLUMNS_V3 = ("model", "effort")
# Additive migration (user_version 4): a one-shot "finish this batch, then stop" request set by Drain All.
# Additive migration (user_version 5): every run also records the Codex permission profile it was pinned to
# ('' = none configured). Old runs keep NULL, which the pin-drift check treats as "not recorded".
RUN_COLUMNS_V5 = ("permission_profile",)
# Additive migration (user_version 6, Issue #1555): shared-defect reports (`defects`), the issue-scoped Maintainer
# task record (`maintenance`), and the pause reason / defect link of a batch. Nothing existing is rewritten.
SCHEMA_V6 = """
CREATE TABLE IF NOT EXISTS defects (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_key TEXT NOT NULL UNIQUE, batch_id INTEGER NOT NULL, source TEXT NOT NULL,
  defect_class TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, report TEXT NOT NULL,
  issue_number INTEGER, hold_reason TEXT, merge_sha TEXT, integrated_sha TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS defects_issue ON defects(issue_number);
CREATE TABLE IF NOT EXISTS maintenance (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_number INTEGER NOT NULL UNIQUE, state TEXT NOT NULL,
  batch_id INTEGER, pr_number INTEGER, merge_sha TEXT, hold_reason TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL
);
"""
# Additive migration (user_version 10, Issue #2291): durable requests for ordinary and urgent Issues. These requests
# are separate from `defects`, whose batch-pause and shared-defect lifecycle remains unchanged.
SCHEMA_V10 = """
CREATE TABLE IF NOT EXISTS issue_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_key TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL, body TEXT NOT NULL,
  urgent INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'PENDING',
  issue_number INTEGER UNIQUE,
  created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS issue_requests_state ON issue_requests(state, id);
"""
# Additive migration (user_version 13, Issue #2430): durable one-shot Drain reservations.
SCHEMA_V13 = """
CREATE TABLE IF NOT EXISTS drain_schedules (
  target TEXT PRIMARY KEY,
  model TEXT, method TEXT, batch_id INTEGER,
  due_at REAL NOT NULL, created_at REAL NOT NULL,
  CHECK ((target='all' AND model IS NULL AND method IS NULL AND batch_id IS NULL)
      OR (target LIKE 'batch:%' AND model IS NOT NULL AND method IS NOT NULL AND batch_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS drain_schedules_due ON drain_schedules(due_at);
"""
# Additive migration (user_version 14, Issue #3047): parallel Stage 2 primary tasks. `s2_tasks` is the Supervisor's
# execution state of one fixed plan task (the plan itself lives in the Part's worktree); `runs.task` ties a run to it.
SCHEMA_V14 = """
CREATE TABLE IF NOT EXISTS s2_tasks (
  batch_id INTEGER NOT NULL, task TEXT NOT NULL, chunk_id TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'PENDING',   -- PENDING | RUNNING | RESPONDED | FIXING | SAVED
  run_id INTEGER, session_id TEXT, view_sha256 TEXT,
  attempts INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL DEFAULT '{}',
  updated_at REAL NOT NULL,
  PRIMARY KEY (batch_id, task)
);
"""
# Additive migration (user_version 17): the Recovery lane (former tools/warroom/recovery-desk ledger.json). A case is one
# failure group (`defect:<issue>` / `batch:<id>` / `supervisor`); a batch belongs to at most one open case; recovery runs
# live in their own table so they never hold a batch (`runs.batch_id`) or the restart drain.
SCHEMA_V17 = """
CREATE TABLE IF NOT EXISTS recovery_cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT NOT NULL, kind TEXT NOT NULL,          -- kind: task | pr | maintainer | supervisor | stall
  issue INTEGER, pr_number INTEGER,
  state TEXT NOT NULL DEFAULT 'OPEN',             -- OPEN | MAINTAINER | TRACKING | WAITING_OWNER | RESOLVED
  blocking_unit TEXT NOT NULL DEFAULT '{}',       -- evidence recorded when the case opened (what must recover)
  fingerprint TEXT, stale_checks INTEGER NOT NULL DEFAULT 0,
  run_id INTEGER, session_id TEXT, producer TEXT,
  last_prompt_hash TEXT, no_progress_turns INTEGER NOT NULL DEFAULT 0, next_action_at REAL,
  wait_reason TEXT, last_report TEXT, notes TEXT NOT NULL DEFAULT '',
  opened_at REAL NOT NULL, updated_at REAL NOT NULL, resolved_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS recovery_cases_open_key ON recovery_cases(key) WHERE state != 'RESOLVED';
CREATE TABLE IF NOT EXISTS recovery_case_batches (
  case_id INTEGER NOT NULL, batch_id INTEGER NOT NULL UNIQUE,
  PRIMARY KEY (case_id, batch_id)
);
CREATE TABLE IF NOT EXISTS recovery_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER NOT NULL,
  kind TEXT NOT NULL, producer TEXT, model TEXT, effort TEXT, permission TEXT,
  session_id TEXT, pid INTEGER, log_file TEXT, exit_file TEXT,
  started_at REAL NOT NULL, ended_at REAL, exit_status TEXT
);
CREATE INDEX IF NOT EXISTS recovery_runs_case ON recovery_runs(case_id);
"""
# The one duplicate-launch guard shared by the Supervisor, a replacement instance and the external watchdog
# (`recovery_watch.py` repeats this exact statement): a run is inserted only while its case is open, has no open run,
# and fewer than `max_parallel` recovery runs are open in total. One statement, so the check and the insert are atomic.
CLAIM_RECOVERY_RUN_SQL = (
    "INSERT INTO recovery_runs(case_id,kind,producer,model,effort,permission,session_id,log_file,exit_file,started_at) "
    "SELECT ?,?,?,?,?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM recovery_cases WHERE id=? AND state!='RESOLVED') "
    "AND NOT EXISTS (SELECT 1 FROM recovery_runs WHERE case_id=? AND ended_at IS NULL) "
    "AND (SELECT COUNT(*) FROM recovery_runs WHERE ended_at IS NULL) < ?")
# Additive migration (user_version 7, Issue #1684): `lines.shard_pin` is the shard a Single-mode Stage 2 run is bound to.
# Additive migration (user_version 8, Issue #1809): the observed unit of intermediate progress (chunks/senses).
# Additive migration (user_version 9, Issue #2033): per-run token / tool-call usage read from the run's own log when
# the run ends. NULL = not measured (old runs, missing usage); never 0 as a stand-in.
RUN_USAGE_COLUMNS_V9 = ("input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens",
                        "reasoning_output_tokens", "tool_calls", "submit_failures")
# Additive migration (user_version 12, Issue #2361): best-effort/incomplete OpenCode usage quality for honest totals.
# Additive migration (user_version 15, Issue #3349): `batches.error_seq/error_at/error_first` number each non-ERROR -> ERROR
# transition; `defects.fix_kind/applied_code_sha` record how a merged Maintainer fix was proven applied.
# Additive migration (user_version 16, Issue #3583): nullable per-run Codex Fast setting; old runs remain unknown.
# Additive migration (user_version 17): the Recovery lane tables (SCHEMA_V17).
SCHEMA_VERSION = 17

RESTART_PHASE_KEY = "restart_phase"
MAINTENANCE_METHOD = "m"   # the hidden Maintainer's execution record lives in `batches` under this method
MAINTENANCE_DIAGNOSIS_HOLD_PREFIX = "증거 검증 차단으로 HELD 인계"
CLEARED_HOLD = "운영자가 Maintainer 실행을 Clear함 — Issue·결함 기록 보존, 명시적 Retry 전에는 자동 재시작하지 않습니다"
STAGE2_METHOD = "s2"       # Stage 2 Relation Admission: ONE Part at a time across all models, not a Stage 1 queue method
STAGE3_METHOD = "s3"       # Stage 3 editorial pass: one owned shard and one PR at a time
# #10171: the Drop line (D1) runs the same refinement engine beside the Refinement line, in parallel with it.
# Not "d": that is the retired Stage 1 method D, whose rows stay in the DB.
DROP_METHOD = "drop"
REFINE_METHODS = (STAGE3_METHOD, DROP_METHOD)   # every line the shared refinement engine runs


def refine_line_name(method: str) -> str:
    """The name a refinement line's messages use: `Stage 3` (the historical Refinement line) or `Drop`."""
    return "Drop" if method == DROP_METHOD else "Stage 3"

ACTIVE_STATES = ("PREPARE", "PRODUCING", "WAITING_REVIEW", "FIXING", "MERGED",
                 "CLEANUP", "PAUSED", "ERROR", "CLEARING")
# Per-batch kv keys the Supervisor writes; removed with the batch by Clear.
BATCH_KV_PREFIXES = ("last_poll_", "last_poll_fixhead_", "headlag_", "last_merge_check_", "no_pr_recovery_",
                     "verified_completion_run_", "defect_hold_", "cleanup_proof_", "stop_after_pr_",
                     "fix_claim_",
                     "s2_run_start_", "s2_chunk_correction_", "s2_chunk_retry_fix_", "s2_links_start_",
                     "s2_repair_state_", "s2_repair_run_start_",
                     "s2_finalize_base_", "s2_commit_head_", "s2_fix_start_",
                     "s3_run_start_", "s3_wait_", "s3_apply_ready_", "s3_apply_result_", "s3_commit_head_",
                     "s3_merge_wait_", "s3_mode_", "s3_plan_", "s3_parallel_start_",
                     "s2_mode_", "s2_plan_", "s2_defect_path_",
                     "pending_", "pr_create_")


class LineBusy(Exception):
    """A Line owns at most one unfinished batch."""


class LineNotRunnable(Exception):
    """The Line's controls no longer allow a new batch (run cancelled, Drain, Drain All) at insert time."""


VERDICT_OUTCOME_FIELDS = frozenset({"state", "retries", "retry_after"})


def exit_verdict_key(batch_id: int) -> str:
    """kv key of the uncommitted exit verdict of a batch's last run (present only until its outcome is committed)."""
    return f"exit_verdict_{batch_id}"


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            if c.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
                self._migrate(c)

    @staticmethod
    def _migrate(c) -> None:
        old = c.execute("PRAGMA user_version").fetchone()[0]
        c.executescript(SCHEMA_V2)
        if "line" not in {r["name"] for r in c.execute("PRAGMA table_info(events)")}:
            c.execute("ALTER TABLE events ADD COLUMN line TEXT")
        have = {r["name"] for r in c.execute("PRAGMA table_info(runs)")}
        for col in RUN_COLUMNS_V3 + RUN_COLUMNS_V5:
            if col not in have:
                c.execute(f"ALTER TABLE runs ADD COLUMN {col} TEXT")
        if "fast_mode" not in have:
            c.execute("ALTER TABLE runs ADD COLUMN fast_mode INTEGER")
        # Legacy single-worker controls become the controls of that batch's Line.
        legacy = {r["key"]: r["value"] for r in c.execute("SELECT key,value FROM kv")}
        rows = c.execute("SELECT * FROM batches ORDER BY id").fetchall()
        for key in sorted({(r["producer"], r["method"]) for r in rows}):
            latest = [r for r in rows if (r["producer"], r["method"]) == key][-1]
            busy = latest["state"] != "COMPLETE"
            retry = legacy.get("retry", "")
            c.execute(
                "INSERT OR IGNORE INTO lines(model,method,mode,run,drain,force_stop,retry_batch,blocked,"
                "model_tier,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (key[0], key[1], "continuous" if legacy.get("mode") == "continuous" else "single",
                 1 if busy and legacy.get("run") == "1" else 0, 1 if legacy.get("stop_after") == "1" else 0,
                 # A pending (unprocessed) Stop / Retry belongs to the Line owning the unfinished batch.
                 1 if busy and legacy.get("force_stop") == "1" else 0,
                 # Stop wins over a Retry that was queued alongside it.
                 int(retry) if busy and retry == str(latest["id"]) and legacy.get("force_stop") != "1" else None,
                 legacy.get("blocked", "") if busy or legacy.get("run") == "1" else "",
                 latest["model_tier"], time.time()))
        # Run history from the logs the old Supervisor kept: batch-<id>-<ts>.log/.exit. Only a pre-v2 database has such
        # history to import; re-running this on every later schema bump globbed the whole logs directory once per batch
        # (8k batches x 96k files kept ./kwar in the v17 migration for ~20 min with no Supervisor).
        for r in (rows if old < 2 else ()):
            if not r["log_file"]:
                continue
            log = Path(r["log_file"])
            for f in sorted(log.parent.glob(f"batch-{r['id']}-*.log")):
                m = re.fullmatch(rf"batch-{r['id']}-(\d+)\.log", f.name)
                if not m or c.execute("SELECT 1 FROM runs WHERE log_file=?", (str(f),)).fetchone():
                    continue
                ex = f.with_suffix(".exit")
                try:
                    status = ex.read_text().strip() if ex.exists() else None
                except OSError:
                    status = None
                last = str(f) == r["log_file"]
                c.execute("INSERT INTO runs(batch_id,kind,session_id,pid,log_file,exit_file,started_at,ended_at,"
                          "exit_status) VALUES(?,?,?,?,?,?,?,?,?)",
                          (r["id"], (r["run_kind"] if last and r["run_kind"] else "legacy"),
                           r["session_id"] if last else None, r["pid"] if last and status is None else None,
                           str(f), str(ex), float(m.group(1)),
                           ex.stat().st_mtime if status is not None else None, status))
        c.executescript(SCHEMA_V6)
        have = {r["name"] for r in c.execute("PRAGMA table_info(batches)")}
        if "pause_reason" not in have:
            c.execute("ALTER TABLE batches ADD COLUMN pause_reason TEXT NOT NULL DEFAULT ''")
        if "defect_id" not in have:
            c.execute("ALTER TABLE batches ADD COLUMN defect_id INTEGER")
        if "shard_pin" not in {r["name"] for r in c.execute("PRAGMA table_info(lines)")}:
            c.execute("ALTER TABLE lines ADD COLUMN shard_pin TEXT NOT NULL DEFAULT ''")
        for col in ("progress_kind TEXT", "progress_done INTEGER", "progress_total INTEGER"):
            if col.split()[0] not in have:
                c.execute(f"ALTER TABLE batches ADD COLUMN {col}")
        have = {r["name"] for r in c.execute("PRAGMA table_info(runs)")}
        for col in RUN_USAGE_COLUMNS_V9:
            if col not in have:
                c.execute(f"ALTER TABLE runs ADD COLUMN {col} INTEGER")
        if "usage_quality" not in have:
            c.execute("ALTER TABLE runs ADD COLUMN usage_quality TEXT")
        c.executescript(SCHEMA_V10)
        c.executescript(SCHEMA_V13)
        c.executescript(SCHEMA_V14)
        if "task" not in {r["name"] for r in c.execute("PRAGMA table_info(runs)")}:
            c.execute("ALTER TABLE runs ADD COLUMN task TEXT")
        handled_columns = {r["name"] for r in c.execute("PRAGMA table_info(handled_events)")}
        for column in ("status TEXT NOT NULL DEFAULT 'LEGACY'", "run_id INTEGER", "reply_id INTEGER",
                       "completed_at REAL"):
            name = column.split()[0]
            if name not in handled_columns:
                c.execute(f"ALTER TABLE handled_events ADD COLUMN {column}")
        have = {r["name"] for r in c.execute("PRAGMA table_info(batches)")}
        for col in ("error_seq INTEGER NOT NULL DEFAULT 0", "error_at REAL", "error_first TEXT"):
            if col.split()[0] not in have:
                c.execute(f"ALTER TABLE batches ADD COLUMN {col}")
        have = {r["name"] for r in c.execute("PRAGMA table_info(defects)")}
        for col in ("fix_kind TEXT", "applied_code_sha TEXT"):
            if col.split()[0] not in have:
                c.execute(f"ALTER TABLE defects ADD COLUMN {col}")
        c.executescript(SCHEMA_V17)
        c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # --- key/value (operator controls, supervisor heartbeat) ---
    def get(self, key: str, default: str | None = None) -> str | None:
        with self._conn() as c:
            row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: str) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # --- restart_phase: {instance, phase, request, seq[, stopping_at]}, changed only by an exact-match CAS (#3774, #5162) ---
    def restart_phase(self) -> dict | None:
        raw = self.get(RESTART_PHASE_KEY)
        try:
            value = json.loads(raw) if raw else None
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def begin_restart_phase(self, instance: str) -> dict:
        """A new instance supersedes whatever an earlier instance left: its STOPPING proves nothing about this one."""
        value = {"instance": instance, "phase": "RUNNING", "request": "", "seq": 0}
        self.set(RESTART_PHASE_KEY, json.dumps(value, sort_keys=True))
        return value

    def cas_restart_phase(self, expect: dict, phase: str, request: str, stopping_at: float | None = None) -> dict | None:
        """Move `expect` to `phase` iff the stored value is exactly `expect` (one BEGIN IMMEDIATE winner). seq increases on
        every change. `stopping_at` (when the bounded handoff began) is written once, by the first STOPPING, and carried
        unchanged afterwards. Returns the new value, or None when another actor won."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT value FROM kv WHERE key=?", (RESTART_PHASE_KEY,)).fetchone()
            try:
                current = json.loads(row["value"]) if row else None
            except ValueError:
                current = None
            if current != expect:
                return None
            new = {"instance": expect["instance"], "phase": phase, "request": request, "seq": expect["seq"] + 1}
            started = expect.get("stopping_at", stopping_at if phase == "STOPPING" else None)
            if started is not None:
                new["stopping_at"] = started
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (RESTART_PHASE_KEY, json.dumps(new, sort_keys=True)))
            return new

    def kv_prefix(self, prefix: str) -> list:
        with self._conn() as c:
            return c.execute("SELECT key, value FROM kv WHERE substr(key, 1, ?)=? ORDER BY key",
                             (len(prefix), prefix)).fetchall()

    def stage2_shards(self) -> set[str]:
        """Shards with any Stage 2 batch row, whatever its state (a trace of earlier Stage 2 work)."""
        with self._conn() as c:
            return {r["shard"] for r in c.execute("SELECT DISTINCT shard FROM batches WHERE method=?", (STAGE2_METHOD,))}

    def delete_prefix(self, prefix: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM kv WHERE substr(key, 1, ?)=?", (len(prefix), prefix))

    def delete(self, key: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM kv WHERE key=?", (key,))

    # --- batches ---
    def create_batch(self, from_run: bool = False, kv: dict | None = None, **f) -> int:
        """Insert a PREPARE batch (`kv`: key/value rows committed in the SAME transaction, e.g. a fixed execution mode). `from_run`: the Supervisor assigns it on behalf of a run reservation, so the
        Line's *current* controls (read under the same write lock) must still allow it: a Stop, Drain or
        Drain All that landed after the tick read the Line cannot be overtaken."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")   # check + insert under one write lock: concurrent Starts cannot both claim
            if from_run:
                ln = c.execute("SELECT run, drain, force_stop FROM lines WHERE model=? AND method=?",
                               (f["producer"], f["method"])).fetchone()
                if ln is None or not ln["run"] or ln["drain"] or ln["force_stop"]:
                    raise LineNotRunnable(f"{f['producer']}/{f['method']} 라인이 신규 배치를 받을 수 없는 상태입니다.")
                # The same write lock the Controller's STOPPING CAS takes (#5162): a claim either commits before
                # STOPPING is recorded or sees it here. A new instance resets the phase before it dispatches anything.
                phase = c.execute("SELECT value FROM kv WHERE key=?", (RESTART_PHASE_KEY,)).fetchone()
                try:
                    stopping = phase is not None and json.loads(phase["value"]).get("phase") == "STOPPING"
                except (ValueError, AttributeError):
                    stopping = False
                if stopping:
                    raise LineNotRunnable("Supervisor가 STOPPING 중이라 신규 배치를 만들지 않습니다.")
            if c.execute("SELECT 1 FROM batches WHERE method=? AND producer=? AND state!='COMPLETE'",
                         (f["method"], f["producer"])).fetchone():
                raise LineBusy(f"{f['producer']}/{f['method']} 라인에 미완료 배치가 있습니다.")
            if f["method"] == STAGE2_METHOD:   # Stage 2 owns ONE Part for the whole factory, whichever model holds it
                held = c.execute("SELECT producer, shard, batch, state FROM batches WHERE method=? AND state!='COMPLETE'",
                                 (STAGE2_METHOD,)).fetchone()
                if held:
                    raise LineBusy(f"Stage 2는 전체에서 한 Part만 점유합니다: {held['producer']}가 "
                                   f"{held['shard']}_{held['batch']}({held['state']})를 소유 중입니다.")
                s3 = c.execute("SELECT producer, shard, state FROM batches WHERE method=? AND shard=? "
                               "AND state!='COMPLETE'", (STAGE3_METHOD, f["shard"])).fetchone()
                if s3:
                    raise LineBusy(f"Stage 3가 샤드 {f['shard']}를 점유 중입니다 ({s3['producer']}/{s3['state']}).")
            if f["method"] in REFINE_METHODS:
                # One shard at a time per refinement line (#10171): the Refinement and Drop lines do not occupy each
                # other; their concurrent edits meet by relation key (replay).
                name = refine_line_name(f["method"])
                held = c.execute("SELECT producer, shard, state FROM batches WHERE method=? AND state!='COMPLETE'",
                                 (f["method"],)).fetchone()
                if held:
                    raise LineBusy(f"{name}는 한 번에 한 샤드만 점유합니다: {held['producer']}가 "
                                   f"샤드 {held['shard']}({held['state']})를 소유 중입니다.")
                # A completed shard blocks a repeat of the same refinement Stage only (`batch` is the Stage tag,
                # #6555): the next Stage runs exactly on the shards the previous one completed.
                prior = c.execute("SELECT producer, state FROM batches WHERE method=? AND shard=? AND batch=? "
                                  "AND state='COMPLETE' AND merged=1", (f["method"], f["shard"], f["batch"])).fetchone()
                if prior:
                    raise LineBusy(f"{name} 샤드 {f['shard']}는 이미 {prior['producer']}의 완료 기록이 있습니다.")
                s2 = c.execute("SELECT producer, batch, state FROM batches WHERE method=? AND shard=? "
                               "AND state!='COMPLETE'", (STAGE2_METHOD, f["shard"])).fetchone()
                if s2:
                    raise LineBusy(f"Stage 2가 샤드 {f['shard']}를 점유 중입니다 ({s2['producer']}/{s2['batch']}/{s2['state']}).")
            cur = c.execute(
                "INSERT INTO batches(method,producer,shard,batch,branch,worktree,state,"
                "model_tier,records_total,run_kind,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (f["method"], f["producer"], f["shard"], f["batch"], f["branch"],
                 f["worktree"], "PREPARE", f.get("model_tier", "free"),
                 f.get("records_total"), f.get("run_kind"), now, now))
            for key, value in (kv or {}).items():   # committed with the batch: a crash can never split them
                c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key.format(id=cur.lastrowid), value))
            if f.get("shard_pin") is not None:   # the Single shard binding commits WITH the Part: a crash cannot split them
                c.execute("INSERT OR IGNORE INTO lines(model,method,updated_at) VALUES(?,?,?)", (f["producer"], f["method"], now))
                c.execute("UPDATE lines SET shard_pin=?, blocked='', updated_at=? WHERE model=? AND method=?",
                          (f["shard_pin"], now, f["producer"], f["method"]))
            return cur.lastrowid

    def restart_completed_stage2_for_reconcile(self, *, producer: str, shard: str, batch: str, branch: str,
                                                worktree: str, model_tier: str = "free", run_kind: str,
                                                from_run: bool = False, shard_pin: str | None = None) -> int | None:
        """Reuse this producer's unique Stage 2 Part row for deterministic reconciliation after later Relation edits.

        Stage 2 stores one row per Part. Reconciliation therefore reopens that completed identity in place, while its
        earlier PR remains visible in the event history, instead of inventing a second Part key or violating UNIQUE.
        """
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if from_run:
                ln = c.execute("SELECT run, drain, force_stop FROM lines WHERE model=? AND method=?",
                               (producer, STAGE2_METHOD)).fetchone()
                if ln is None or not ln["run"] or ln["drain"] or ln["force_stop"]:
                    raise LineNotRunnable(f"{producer}/{STAGE2_METHOD} 라인이 신규 배치를 받을 수 있는 상태가 아닙니다.")
            if c.execute("SELECT 1 FROM batches WHERE method=? AND producer=? AND state!='COMPLETE'",
                         (STAGE2_METHOD, producer)).fetchone():
                raise LineBusy(f"{producer}/{STAGE2_METHOD} 라인에 미완료 배치가 있습니다.")
            held = c.execute("SELECT producer, shard, batch, state FROM batches WHERE method=? AND state!='COMPLETE'",
                             (STAGE2_METHOD,)).fetchone()
            if held:
                raise LineBusy(f"Stage 2는 전체에서 한 Part만 점유합니다: {held['producer']}가 "
                               f"{held['shard']}_{held['batch']}({held['state']})를 소유 중입니다.")
            prior = c.execute("SELECT id, pr_number FROM batches WHERE method=? AND producer=? AND shard=? AND batch=? "
                              "AND state='COMPLETE'", (STAGE2_METHOD, producer, shard, batch)).fetchone()
            if prior is None:
                return None
            batch_id = prior["id"]
            c.execute("UPDATE batches SET branch=?, worktree=?, state='PREPARE', paused_from=NULL, pr_number=NULL, "
                      "head_sha=NULL, session_id=NULL, pid=NULL, exit_file=NULL, log_file=NULL, run_kind=?, model_tier=?, "
                      "retries=0, retry_after=NULL, records_done=NULL, records_total=NULL, progress_kind=NULL, "
                      "progress_done=NULL, progress_total=NULL, error=NULL, merged=0, pause_reason='', defect_id=NULL, updated_at=? "
                      "WHERE id=?", (branch, worktree, run_kind, model_tier, now, batch_id))
            c.execute("DELETE FROM clear_requests WHERE batch_id=?", (batch_id,))
            if prior["pr_number"] is not None:
                c.execute("INSERT INTO events(batch_id,ts,level,msg) VALUES(?,?,?,?)",
                          (batch_id, now, "info", f"Stage 2 Part가 후속 Relation 변경 조정으로 재개됨 (이전 PR #{prior['pr_number']})"))
            if shard_pin is not None:
                c.execute("INSERT OR IGNORE INTO lines(model,method,updated_at) VALUES(?,?,?)",
                          (producer, STAGE2_METHOD, now))
                c.execute("UPDATE lines SET shard_pin=?, blocked='', updated_at=? WHERE model=? AND method=?",
                          (shard_pin, now, producer, STAGE2_METHOD))
            return batch_id

    def update(self, batch_id: int, **fields) -> None:
        if not fields:
            return
        now = fields["updated_at"] = time.time()
        sets, params = [f"{k}=?" for k in fields], list(fields.values())
        if fields.get("state") == "ERROR":
            # Incident number (#3349): SET expressions read the OLD row, so only a non-ERROR -> ERROR transition counts.
            # Repeated ERROR writes (a new message, a repeated _fail) keep the number, the first time and the first text.
            sets += ["error_seq=error_seq+CASE WHEN state='ERROR' THEN 0 ELSE 1 END",
                     "error_at=CASE WHEN state='ERROR' THEN error_at ELSE ? END",
                     "error_first=CASE WHEN state='ERROR' THEN error_first ELSE ? END"]
            params += [now, None if fields.get("error") is None else str(fields["error"])]
        with self._conn() as c:
            c.execute(f"UPDATE batches SET {', '.join(sets)} WHERE id=?", (*params, batch_id))
            if VERDICT_OUTCOME_FIELDS & fields.keys():   # the outcome and its committed marker are one transaction
                c.execute("DELETE FROM kv WHERE key=?", (exit_verdict_key(batch_id),))

    def complete_batch(self, batch_id: int) -> None:
        """Mark a batch complete and apply its Line's completion policy atomically with Drain requests."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            b = c.execute("SELECT producer, method FROM batches WHERE id=?", (batch_id,)).fetchone()
            if b is None:
                return
            c.execute("UPDATE batches SET state='COMPLETE', error=NULL, updated_at=? WHERE id=?", (now, batch_id))
            if b["method"] == MAINTENANCE_METHOD:
                # Maintainer Drain outlives the Issue; cleanup only ends the current run.
                c.execute("UPDATE lines SET run=0, updated_at=? WHERE model=? AND method=?",
                          (now, b["producer"], b["method"]))
            elif b["method"] == STAGE2_METHOD:
                # Stage 2 keeps its run reservation between Parts unless Drain was requested.
                c.execute("UPDATE lines SET run=0, drain=0, shard_pin='', updated_at=? "
                          "WHERE model=? AND method=? AND drain!=0",
                          (now, b["producer"], b["method"]))
            else:
                # This shares the write lock with request_drain_all: a Drain that wins before completion is
                # cleared here; one that lands after the COMPLETE transition remains armed on the empty Line.
                c.execute("UPDATE lines SET run=0, drain=0, updated_at=? "
                          "WHERE model=? AND method=? AND (mode!='continuous' OR drain!=0)",
                          (now, b["producer"], b["method"]))

    def complete_diagnosis(self, batch_id: int, issue: int, reason: str, *, expected_defect_id: int) -> bool:
        """One transaction for a proof-backed blocked handoff (#3409): the Issue and incident defects are HELD, the
        original batch stays PAUSED with its blocker/next action, and the Maintainer execution completes to return its
        slot. This does not mark production resolved or resume it. Idempotent."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            m = c.execute("SELECT producer, method, state FROM batches WHERE id=?", (batch_id,)).fetchone()
            if m is None or m["state"] == "COMPLETE":
                return False
            linked = c.execute("SELECT d.id AS linked_defect_id, b.* FROM defects d JOIN batches b ON b.id=d.batch_id "
                               "WHERE d.issue_number=? AND d.state='LINKED'", (issue,)).fetchall()
            if len(linked) != 1 or linked[0]["linked_defect_id"] != expected_defect_id:
                return False
            source = linked[0]
            line = c.execute("SELECT force_stop,retry_batch FROM lines WHERE model=? AND method=?",
                             (source["producer"], source["method"])).fetchone()
            if (source["state"] != "PAUSED" or source["pause_reason"] != "shared_defect"
                    or source["defect_id"] != expected_defect_id
                    or (line is not None and (line["force_stop"] or line["retry_batch"] == source["id"]))
                    or c.execute("SELECT 1 FROM clear_requests WHERE batch_id=?", (source["id"],)).fetchone()
                    or c.execute("SELECT 1 FROM kv WHERE key=?",
                                 (f"stop_pin_{source['producer']}_{source['method']}",)).fetchone()
                    or c.execute("SELECT 1 FROM kv WHERE key=? AND value!=''",
                                 (f"defect_hold_{source['id']}",)).fetchone()):
                return False
            c.execute("UPDATE maintenance SET state='HELD', hold_reason=?, updated_at=? WHERE issue_number=?", (reason, now, issue))
            for d in c.execute("SELECT id, batch_id FROM defects WHERE issue_number=? AND state='LINKED'",
                               (issue,)).fetchall():
                c.execute("UPDATE defects SET state='HELD', hold_reason=?, updated_at=? WHERE id=?", (reason, now, d["id"]))
                c.execute("UPDATE batches SET error=?, updated_at=? WHERE id=? AND state='PAUSED' AND defect_id=?",
                          (f"장애 진단 완료 — {reason} (Issue #{issue})", now, d["batch_id"], d["id"]))
            c.execute("UPDATE batches SET state='COMPLETE', error=NULL, updated_at=? WHERE id=?", (now, batch_id))
            c.execute("UPDATE lines SET run=0, updated_at=? WHERE model=? AND method=?", (now, m["producer"], m["method"]))
            return True

    def approve_no_code_resume(self, maintainer_batch_id: int, issue: int, defect_id: int,
                               approval: dict) -> bool:
        """Atomically authorize one evidence-bound resume of one failed task or serial chunk.

        The caller has already re-read the source snapshot and official task evidence. This transaction repeats the
        source/event/attempt ownership and operator-control checks, then lets that method's existing scheduler resume
        the exact failed task. It does not manufacture a merge SHA or mark the incident resolved.
        """
        now = time.time()
        key = f"no_code_approval_{defect_id}"
        task = approval.get("task")
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            d = c.execute("SELECT * FROM defects WHERE id=? AND issue_number=?", (defect_id, issue)).fetchone()
            b = c.execute("SELECT * FROM batches WHERE id=?", (approval.get("batch_id"),)).fetchone()
            m = c.execute("SELECT * FROM batches WHERE id=? AND method=?", (maintainer_batch_id, MAINTENANCE_METHOD)).fetchone()
            maint = c.execute("SELECT * FROM maintenance WHERE issue_number=? AND batch_id=?",
                              (issue, maintainer_batch_id)).fetchone()
            if (d is None or d["state"] != "LINKED" or d["event_key"] != approval.get("event_key")
                    or b is None or b["state"] != "PAUSED" or b["pause_reason"] != "shared_defect"
                    or b["defect_id"] != defect_id or b["paused_from"] != "PRODUCING"
                    or b["error_seq"] != approval.get("source_error_seq")
                    or b["method"] not in ("s2", *REFINE_METHODS) or b["pid"] is not None
                    or m is None or m["state"] != "PRODUCING" or m["batch"] != str(issue)
                    or m["pr_number"] is not None or m["merged"]
                    or maint is None or maint["state"] != "ACTIVE"
                    or maint["batch_id"] != maintainer_batch_id
                    or c.execute("SELECT 1 FROM kv WHERE key=?", (key,)).fetchone()
                    or c.execute("SELECT 1 FROM runs WHERE batch_id IN (?,?) AND ended_at IS NULL",
                                 (b["id"], m["id"])).fetchone()
                    or c.execute("SELECT 1 FROM runs WHERE batch_id=? AND task IS NOT NULL AND ended_at IS NULL",
                                 (b["id"],)).fetchone()
                    or c.execute("SELECT 1 FROM clear_requests WHERE batch_id IN (?,?)",
                                 (b["id"], m["id"])).fetchone()):
                return False
            line = c.execute("SELECT force_stop,retry_batch FROM lines WHERE model=? AND method=?",
                             (b["producer"], b["method"])).fetchone()
            if (line is not None and (line["force_stop"] or line["retry_batch"] == b["id"])
                    or c.execute("SELECT 1 FROM kv WHERE key=?",
                                 (f"stop_pin_{b['producer']}_{b['method']}",)).fetchone()
                    or c.execute("SELECT 1 FROM kv WHERE key=? AND value!=''",
                                 (f"defect_hold_{b['id']}",)).fetchone()):
                return False
            row = (c.execute("SELECT * FROM s2_tasks WHERE batch_id=? AND task=?", (b["id"], task)).fetchone()
                   if task is not None else None)
            if task is not None:
                if approval.get("recovery_type") in ("resume_report_task", "continue_after_saved_report"):
                    owner = approval.get("task_report")
                    expected_kind = {"s2": "s2_parallel"}.get(b["method"])
                    task_kinds = {"s2": {"s2_chunk_new", "s2_chunk_resume", "s2_chunk_fix",
                                         "s2_chunk_format_fix"}}.get(b["method"], set())
                    if (not isinstance(owner, dict) or b["run_kind"] != expected_kind
                            or not isinstance(task, str) or not task or row is None
                            or row["state"] not in (("SAVED",) if approval.get("recovery_type") == "continue_after_saved_report"
                                                    else ("RUNNING", "FIXQ", "FAILED"))
                            or row["state"] != approval.get("baseline_task_state")
                            or row["state"] != owner.get("row_state")
                            or row["chunk_id"] != approval.get("chunk") or row["chunk_id"] != owner.get("chunk")
                            or row["run_id"] != approval.get("baseline_task_run_id")
                            or row["run_id"] != owner.get("task_run_id")
                            or row["session_id"] != approval.get("session_id")
                            or row["session_id"] != owner.get("session_id")
                            or owner.get("task") != task or owner.get("path") != approval.get("task_report_path")
                            or owner.get("run_id") != approval.get("run_id")
                            or owner.get("run_kind") not in task_kinds):
                        return False
                    if row["state"] == "FAILED":
                        try:
                            task_data = json.loads(row["data"] or "{}")
                        except (TypeError, ValueError):
                            return False
                        if not isinstance(task_data, dict) or not task_data.get("ack"):
                            return False
                    run = c.execute("SELECT * FROM runs WHERE id=? AND batch_id=? AND task=?",
                                    (owner["run_id"], b["id"], task)).fetchone()
                    if (run is None or run["ended_at"] is None or run["kind"] != owner["run_kind"]
                            or run["session_id"] != row["session_id"]):
                        return False
                else:
                    if (approval.get("recovery_type") != "resume_failed_task"
                            or not isinstance(task, str) or not task or row is None or row["state"] != "FAILED"
                            or row["chunk_id"] != approval.get("chunk") or row["run_id"] is None
                            or row["run_id"] != approval.get("run_id")
                            or row["session_id"] != approval.get("session_id")):
                        return False
                    try:
                        task_data = json.loads(row["data"] or "{}")
                    except (TypeError, ValueError):
                        return False
                    if not isinstance(task_data, dict) or not task_data.get("ack"):
                        return False
                    run = c.execute("SELECT * FROM runs WHERE id=? AND batch_id=? AND task=?",
                                    (row["run_id"], b["id"], task)).fetchone()
                    if (run is None or run["ended_at"] is None or run["session_id"] != row["session_id"]):
                        return False
            else:
                if (approval.get("recovery_type") != "resume_same_session"
                        or not isinstance(approval.get("chunk"), str) or not approval["chunk"]
                        or c.execute("SELECT 1 FROM s2_tasks WHERE batch_id=? LIMIT 1", (b["id"],)).fetchone()
                        or not isinstance(approval.get("session_id"), str) or not approval["session_id"]
                        or b["session_id"] != approval["session_id"]
                        or approval.get("run_kind") != b["run_kind"]):
                    return False
                run = c.execute("SELECT * FROM runs WHERE batch_id=? AND task IS NULL ORDER BY id DESC LIMIT 1",
                                (b["id"],)).fetchone()
                if (run is None or run["ended_at"] is None or run["id"] != approval.get("run_id")
                        or run["session_id"] != approval["session_id"]):
                    return False
            followup_tasks = None
            if approval.get("recovery_type") == "continue_after_saved_report":
                return False   # only the removed D path had a saved-report follow-up (#9933)
            max_run_id = c.execute("SELECT COALESCE(MAX(id),0) FROM runs WHERE batch_id=?", (b["id"],)).fetchone()[0]
            saved = {**approval, "status": "APPROVED", "approved_at": now,
                     "followup_tasks": followup_tasks, "baseline_run_id": max_run_id}
            c.execute("INSERT INTO kv(key,value) VALUES(?,?)",
                      (key, json.dumps(saved, sort_keys=True, separators=(",", ":"))))
            c.execute("UPDATE defects SET state='RECOVERING', fix_kind='no-code', hold_reason=NULL, updated_at=? "
                      "WHERE id=? AND state='LINKED'", (now, defect_id))
            c.execute("UPDATE batches SET state='PRODUCING',pause_reason='',defect_id=NULL,error=NULL,retries=0,"
                      "retry_after=NULL,updated_at=? WHERE id=? AND state='PAUSED' AND defect_id=?",
                      (now, b["id"], defect_id))
            c.execute("UPDATE maintenance SET state='RECOVERING',hold_reason=NULL,updated_at=? "
                      "WHERE issue_number=? AND batch_id=? AND state='ACTIVE'",
                      (now, issue, maintainer_batch_id))
            c.execute("UPDATE batches SET state='COMPLETE',error=NULL,updated_at=? WHERE id=? AND state='PRODUCING'",
                      (now, maintainer_batch_id))
            c.execute("UPDATE lines SET run=0,updated_at=? WHERE model=? AND method=?",
                      (now, m["producer"], MAINTENANCE_METHOD))
            scope_text = f"task {task}/{row['chunk_id']}" if row is not None else f"serial chunk {approval['chunk']}"
            self._add_event(c, b["id"], f"Maintainer Issue #{issue}: evidence-bound no-code resume approved for {scope_text}; existing recovery path will continue", level="warn")
            return True

    def finish_no_code_recovery(self, issue: int, defect_id: int, batch_id: int, task: str | None,
                                *, serial_progress: bool = False, followup_task: str | None = None) -> bool:
        """Confirm resolution only after the original failed task is durably SAVED by its existing method path."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            d = c.execute("SELECT * FROM defects WHERE id=? AND issue_number=? AND state='RECOVERING'",
                          (defect_id, issue)).fetchone()
            b = c.execute("SELECT state,error_seq FROM batches WHERE id=?", (batch_id,)).fetchone()
            row = (c.execute("SELECT state FROM s2_tasks WHERE batch_id=? AND task=?", (batch_id, task)).fetchone()
                   if task is not None else None)
            approval = c.execute("SELECT value FROM kv WHERE key=?", (f"no_code_approval_{defect_id}",)).fetchone()
            try:
                proof = json.loads(approval["value"]) if approval is not None else None
            except (TypeError, ValueError):
                return False
            if isinstance(proof, dict) and proof.get("recovery_type") == "continue_after_saved_report":
                return False   # only the removed D path had a saved-report follow-up (#9933)
            elif isinstance(proof, dict) and task is not None:
                baseline = proof.get("baseline_run_id")
                if "baseline_run_id" not in proof:
                    # Older persisted approvals predate the run-id boundary. Only a run started strictly after
                    # their recorded approval can establish new progress; missing or invalid time fails closed.
                    approved_at = proof.get("approved_at")
                    if (isinstance(approved_at, bool) or not isinstance(approved_at, (int, float))
                            or not math.isfinite(approved_at) or approved_at <= 0):
                        return False
                    new_run = c.execute(
                        "SELECT 1 FROM runs WHERE batch_id=? AND task=? AND started_at>? AND ended_at IS NOT NULL AND exit_status='0' LIMIT 1",
                        (batch_id, task, approved_at)).fetchone()
                elif type(baseline) is int and baseline >= 0:
                    new_run = c.execute(
                        "SELECT 1 FROM runs WHERE batch_id=? AND task=? AND id>? AND ended_at IS NOT NULL AND exit_status='0' LIMIT 1",
                        (batch_id, task, baseline)).fetchone()
                else:
                    return False
                if new_run is None:
                    return False
            if (d is None or b is None or approval is None
                    or (task is not None and (row is None or row["state"] != "SAVED"))
                    or (task is None and not serial_progress and b["state"] not in ("WAITING_REVIEW", "MERGED", "CLEANUP", "COMPLETE"))):
                return False
            c.execute("UPDATE defects SET state='RELEASED',integrated_sha=NULL,merge_sha=NULL,fix_kind='no-code',"
                      "applied_code_sha=NULL,hold_reason=NULL,updated_at=? WHERE id=? AND state='RECOVERING'",
                      (now, defect_id))
            other = c.execute("SELECT 1 FROM defects WHERE issue_number=? AND id!=? "
                              "AND state IN ('REPORTED','LINKED','FIX_MERGED','HELD','RECOVERING') LIMIT 1",
                              (issue, defect_id)).fetchone()
            if other is None:
                c.execute("UPDATE maintenance SET state='DONE',hold_reason=NULL,updated_at=? "
                          "WHERE issue_number=? AND state='RECOVERING'", (now, issue))
            try:
                saved = json.loads(approval["value"])
            except ValueError:
                saved = {}
            if isinstance(saved, dict):
                saved.update(status="VERIFIED", verified_at=now,
                             verified_task_state=(row["state"] if row is not None else "CHECKPOINT_ADVANCED"),
                             verified_batch_state=b["state"], verified_error_seq=b["error_seq"],
                             verified_followup_task=followup_task)
                c.execute("UPDATE kv SET value=? WHERE key=?",
                          (json.dumps(saved, sort_keys=True, separators=(",", ":")), f"no_code_approval_{defect_id}"))
            self._add_event(c, batch_id, f"Maintainer Issue #{issue}: original failed scope {task if task is not None else 'serial chunk'} progress verified")
            return True

    def hold_no_code_recurrence(self, issue: int, defect_id: int, batch_id: int, reason: str) -> bool:
        """Keep a repeated no-code failure unresolved without releasing another retry or reserving the AI slot."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            d = c.execute("SELECT state FROM defects WHERE id=? AND issue_number=?",
                          (defect_id, issue)).fetchone()
            b = c.execute("SELECT state,error_seq FROM batches WHERE id=?", (batch_id,)).fetchone()
            if d is None or d["state"] != "RECOVERING" or b is None or b["state"] != "ERROR":
                return False
            msg = reason[:1000]
            c.execute("UPDATE defects SET state='HELD',hold_reason=?,updated_at=? WHERE id=? AND state='RECOVERING'",
                      (msg, now, defect_id))
            c.execute("UPDATE maintenance SET state='HELD',hold_reason=?,updated_at=? "
                      "WHERE issue_number=? AND state='RECOVERING'", (msg, now, issue))
            self._add_event(c, batch_id, f"Maintainer Issue #{issue}: no-code resume did not progress; original event remains unresolved: {msg}", level="error")
            return True

    def finish_recovery_progress(self, defect_id: int, batch_id: int) -> bool:
        """Mark a merged fix resolved only after its captured failing task(s) are SAVED or the next PR stage is reached."""
        now = time.time()
        key = f"defect_recovery_{defect_id}"
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            d = c.execute("SELECT issue_number,state,fix_kind FROM defects WHERE id=?", (defect_id,)).fetchone()
            b = c.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            raw = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            if (d is None or d["state"] != "RELEASED" or d["fix_kind"] not in ("runtime", "worktree")
                    or b is None or raw is None):
                return False
            try:
                proof = json.loads(raw["value"])
            except (TypeError, ValueError):
                return False
            if (not isinstance(proof, dict) or proof.get("batch_id") != batch_id
                    or proof.get("defect_id") != defect_id or proof.get("status") == "VERIFIED"):
                return False
            targets = proof.get("failed_tasks")
            if not isinstance(targets, list):
                return False
            if targets:
                for target in targets:
                    row = c.execute("SELECT state,chunk_id,run_id FROM s2_tasks WHERE batch_id=? AND task=?",
                                    (batch_id, target.get("task"))).fetchone()
                    if (row is None or row["state"] != "SAVED" or row["chunk_id"] != target.get("chunk")):
                        return False
            elif proof.get("source_state") == "CLEANUP":
                # Returning to the same cleanup state is not progress; its verified cleanup must actually finish.
                if b["state"] != "COMPLETE":
                    return False
            elif b["state"] not in ("WAITING_REVIEW", "MERGED", "CLEANUP", "COMPLETE"):
                return False
            proof.update(status="VERIFIED", verified_at=now, verified_batch_state=b["state"])
            c.execute("UPDATE kv SET value=? WHERE key=?", (json.dumps(proof, sort_keys=True, separators=(",", ":")), key))
            if d["issue_number"] is not None:
                pending = c.execute(
                    "SELECT 1 FROM defects x LEFT JOIN kv k ON k.key=('defect_recovery_' || x.id) "
                    "WHERE x.issue_number=? AND (x.state IN ('REPORTED','LINKED','FIX_MERGED','HELD','RECOVERING') "
                    "OR (x.state='RELEASED' AND x.fix_kind IN ('runtime','worktree') "
                    "AND (k.value IS NULL OR json_extract(k.value,'$.status')!='VERIFIED'))) LIMIT 1",
                    (d["issue_number"],)).fetchone()
                if pending is None:
                    c.execute("UPDATE maintenance SET state='DONE',hold_reason=NULL,updated_at=? "
                              "WHERE issue_number=? AND state='RECOVERING'", (now, d["issue_number"]))
            self._add_event(c, batch_id, f"Maintainer Issue #{d['issue_number']}: original failed production task progress verified")
            return True

    def hold_recovery_recurrence(self, defect_id: int, batch_id: int, reason: str) -> bool:
        """Keep a merged fix unresolved when the original production batch fails again before its target task saves."""
        now = time.time()
        key = f"defect_recovery_{defect_id}"
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            d = c.execute("SELECT issue_number,state FROM defects WHERE id=?", (defect_id,)).fetchone()
            b = c.execute("SELECT state,error_seq FROM batches WHERE id=?", (batch_id,)).fetchone()
            raw = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            if d is None or d["state"] != "RELEASED" or b is None or b["state"] != "ERROR" or raw is None:
                return False
            try:
                proof = json.loads(raw["value"])
            except (TypeError, ValueError):
                return False
            if (not isinstance(proof, dict) or proof.get("status") == "VERIFIED"
                    or b["error_seq"] <= proof.get("source_error_seq", -1)):
                return False
            proof.update(status="RECURRENCE", recurrence_error_seq=b["error_seq"], recurrence_at=now,
                         recurrence=reason[:1000])
            c.execute("UPDATE kv SET value=? WHERE key=?", (json.dumps(proof, sort_keys=True, separators=(",", ":")), key))
            c.execute("UPDATE defects SET state='HELD',hold_reason=?,updated_at=? WHERE id=? AND state='RELEASED'",
                      (reason[:1000], now, defect_id))
            if d["issue_number"] is not None:
                c.execute("UPDATE maintenance SET state='HELD',hold_reason=?,updated_at=? "
                          "WHERE issue_number=? AND state='RECOVERING'", (reason[:1000], now, d["issue_number"]))
            self._add_event(c, batch_id, f"Maintainer Issue #{d['issue_number']}: merged fix did not advance original task; event remains unresolved: {reason[:800]}",
                            level="error")
            return True

    def batch(self, batch_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()

    def active_batch(self, model: str, method: str):
        """The Line's single unfinished batch (any state except COMPLETE), or None."""
        with self._conn() as c:
            return c.execute("SELECT * FROM batches WHERE producer=? AND method=? AND state != 'COMPLETE' "
                             "ORDER BY id DESC LIMIT 1", (model, method)).fetchone()

    def incomplete_batches(self):
        with self._conn() as c:
            return c.execute("SELECT * FROM batches WHERE state != 'COMPLETE' ORDER BY id").fetchall()

    def maintenance_batches(self):
        """Every unfinished Maintainer issue attempt; one AI slot can coexist with many PR watches."""
        with self._conn() as c:
            return c.execute("SELECT * FROM batches WHERE method=? AND state!='COMPLETE' ORDER BY id",
                             (MAINTENANCE_METHOD,)).fetchall()

    def latest_batch(self, model: str, method: str):
        with self._conn() as c:
            return c.execute("SELECT * FROM batches WHERE producer=? AND method=? ORDER BY id DESC LIMIT 1",
                             (model, method)).fetchone()

    def line_batches(self, model: str, method: str):
        with self._conn() as c:
            return c.execute("SELECT * FROM batches WHERE producer=? AND method=? ORDER BY id DESC",
                             (model, method)).fetchall()

    # --- lines: per (model, method) operator controls ---
    def line(self, model: str, method: str):
        with self._conn() as c:
            c.execute("INSERT OR IGNORE INTO lines(model,method,updated_at) VALUES(?,?,?)",
                      (model, method, time.time()))
            return c.execute("SELECT model, method, mode, run, drain, force_stop, retry_batch, blocked, model_tier, "
                             "updated_at, shard_pin FROM lines WHERE model=? AND method=?",
                             (model, method)).fetchone()

    def peek_line(self, model: str, method: str) -> dict:
        """Read-only view of a Line's controls (defaults if it has no row yet); never writes."""
        with self._conn() as c:
            row = c.execute("SELECT model, method, mode, run, drain, force_stop, retry_batch, blocked, model_tier, "
                            "updated_at, shard_pin FROM lines WHERE model=? AND method=?",
                            (model, method)).fetchone()
        return dict(row) if row else {"model": model, "method": method, "mode": "single", "run": 0,
                                      "drain": 0, "force_stop": 0, "retry_batch": None, "blocked": "",
                                      "model_tier": "free", "shard_pin": ""}

    def set_line(self, model: str, method: str, **fields) -> None:
        self.line(model, method)
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE lines SET {cols} WHERE model=? AND method=?", (*fields.values(), model, method))

    def lines(self):
        with self._conn() as c:
            return c.execute("SELECT model, method, mode, run, drain, force_stop, retry_batch, blocked, model_tier, "
                             "updated_at, shard_pin FROM lines ORDER BY model, method").fetchall()

    def request_drain(self, model: str, method: str, on: bool) -> None:
        """Set this Line's Drain explicitly; ON cancels a run reservation only when no batch is active."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT OR IGNORE INTO lines(model,method,updated_at) VALUES(?,?,?)", (model, method, now))
            if on:
                active = c.execute("SELECT state FROM batches WHERE producer=? AND method=? AND state!='COMPLETE'",
                                   (model, method)).fetchone()
                if active is not None and active["state"] == "CLEARING":
                    return
                if active:
                    c.execute("UPDATE lines SET drain=1, updated_at=? WHERE model=? AND method=?",
                              (now, model, method))
                else:
                    c.execute("UPDATE lines SET drain=1, run=0, updated_at=? WHERE model=? AND method=?",
                              (now, model, method))
            else:
                c.execute("UPDATE lines SET drain=0, updated_at=? WHERE model=? AND method=?",
                          (now, model, method))

    def start_stage2(self, model: str, mode: str) -> tuple[bool, str]:
        """Reserve the single Stage 2 occupancy for `model` in ONE write transaction (shared with `create_batch`).

        Refused while any model owns an unfinished Stage 2 Part (a restart with another model must recover that Part
        through its owner) or another model already holds a run reservation, so two Starts can never both win.
        """
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            held = c.execute("SELECT producer, shard, batch, state FROM batches WHERE method=? AND state!='COMPLETE'",
                             (STAGE2_METHOD,)).fetchone()
            if held:
                return False, (f"Stage 2는 전체에서 한 Part만 점유합니다: {held['producer']}가 미완료 Part "
                               f"{held['shard']}_{held['batch']}({held['state']})를 소유 중입니다. "
                               "같은 모델로 Retry하거나 Batch Detail에서 Clear하세요.")
            other = c.execute("SELECT model FROM lines WHERE method=? AND run=1 AND model!=?",
                              (STAGE2_METHOD, model)).fetchone()
            if other:
                return False, f"Stage 2는 이미 {other['model']}가 시작 예약 중입니다 (전체에서 한 작업만 허용)."
            ln = c.execute("SELECT drain FROM lines WHERE model=? AND method=?", (model, STAGE2_METHOD)).fetchone()
            if ln is not None and ln["drain"]:
                return False, f"{model}/S2 라인이 Drain 중입니다. 해당 라인의 Cancel Drain 후 시작하세요."
            c.execute("DELETE FROM kv WHERE key IN (?, ?)", (f"s2_wait_{model}", f"s2_poll_{model}"))
            c.execute("INSERT OR IGNORE INTO lines(model,method,updated_at) VALUES(?,?,?)", (model, STAGE2_METHOD, now))
            c.execute("UPDATE lines SET mode=?, force_stop=0, blocked='', run=1, shard_pin='', updated_at=? "
                      "WHERE model=? AND method=?", ("continuous" if mode == "continuous" else "single", now, model,
                                                    STAGE2_METHOD))
        return True, ""

    def stage2_merged_complete(self, shard: str, batch: str) -> bool:
        with self._conn() as c:
            return c.execute("SELECT 1 FROM batches WHERE method=? AND shard=? AND batch=? "
                             "AND merged=1 AND state='COMPLETE' LIMIT 1", (STAGE2_METHOD, shard, batch)).fetchone() is not None

    def start_stage3(self, model: str, mode: str, method: str = STAGE3_METHOD) -> tuple[bool, str]:
        """Reserve one shared run of a refinement line (the Refinement line `s3` or the Drop line `d`, #10171); same-shard
        Stage 2 ownership is checked again at batch creation."""
        if method not in REFINE_METHODS:
            return False, f"정제 라인이 아닙니다: {method!r}"
        name = refine_line_name(method)
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            held = c.execute("SELECT producer, shard, state FROM batches WHERE method=? AND state!='COMPLETE'",
                             (method,)).fetchone()
            if held:
                return False, (f"{name}는 전체에서 한 샤드만 점유합니다: {held['producer']}가 "
                               f"샤드 {held['shard']}({held['state']})를 소유 중입니다. "
                               "같은 모델로 Retry하거나 Batch Detail에서 Clear하세요.")
            other = c.execute("SELECT model FROM lines WHERE method=? AND run=1 AND model!=?",
                              (method, model)).fetchone()
            if other:
                return False, f"{name}는 이미 {other['model']}가 시작 예약 중입니다."
            ln = c.execute("SELECT drain FROM lines WHERE model=? AND method=?", (model, method)).fetchone()
            if ln is not None and ln["drain"]:
                return False, f"{model}/{method.upper()} 라인이 Drain 중입니다. 해당 라인의 Cancel Drain 후 시작하세요."
            c.execute("DELETE FROM kv WHERE key IN (?, ?)", (f"{method}_wait_{model}", f"{method}_poll_{model}"))
            c.execute("INSERT OR IGNORE INTO lines(model,method,updated_at) VALUES(?,?,?)", (model, method, now))
            c.execute("UPDATE lines SET mode=?, force_stop=0, blocked='', run=1, shard_pin='', updated_at=? "
                      "WHERE model=? AND method=?", ("continuous" if mode == "continuous" else "single", now,
                                                       model, method))
        return True, ""

    def request_drain_all(self, lines) -> int:
        """Drain target Lines that own an unfinished batch, in one transaction shared with `create_batch`.

        Empty Lines only lose a pending run reservation; they are not newly drained. Returns the number of
        unfinished-batch Lines Drain All applied to.
        """
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            return self._drain_all_tx(c, lines, now)

    # --- one-shot Drain reservations (Issue #2430) ---
    def drain_schedule(self, target: str):
        with self._conn() as c:
            return c.execute("SELECT * FROM drain_schedules WHERE target=?", (target,)).fetchone()

    def create_drain_schedule(self, target: str, due_at: float, *, model: str | None = None,
                              method: str | None = None, batch_id: int | None = None,
                              created_at: float | None = None) -> tuple[bool, str]:
        """Persist one schedule. Detail reservations are accepted only for the exact active, non-Clear batch."""
        created_at = time.time() if created_at is None else created_at
        if target == "all":
            if model is not None or method is not None or batch_id is not None:
                raise ValueError("Drain All schedule must not name a Line or batch")
        elif (target.startswith("batch:") and method != MAINTENANCE_METHOD and model and method
              and batch_id is not None and target == f"batch:{batch_id}"):
            pass
        else:
            raise ValueError("invalid Drain schedule target")
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if target != "all":
                active = c.execute(
                    "SELECT id FROM batches WHERE id=? AND producer=? AND method=? "
                    "AND state NOT IN ('COMPLETE','CLEARING') AND id=(SELECT id FROM batches "
                    "WHERE producer=? AND method=? AND state NOT IN ('COMPLETE','CLEARING') "
                    "ORDER BY id DESC LIMIT 1)",
                    (batch_id, model, method, model, method)).fetchone()
                if active is None:
                    return False, "화면의 미완료 배치가 바뀌었거나 이미 종료되었습니다. 새로 고친 뒤 다시 예약하세요."
            c.execute("INSERT INTO drain_schedules(target,model,method,batch_id,due_at,created_at) "
                      "VALUES(?,?,?,?,?,?) ON CONFLICT(target) DO UPDATE SET "
                      "model=excluded.model,method=excluded.method,batch_id=excluded.batch_id,"
                      "due_at=excluded.due_at,created_at=excluded.created_at",
                      (target, model, method, batch_id, due_at, created_at))
            line = f"{model}/{method}" if model is not None else None
            self._add_event(c, batch_id, f"Drain 예약 저장: {target} · due {due_at:.0f}", line=line, ts=created_at)
        return True, ""

    def cancel_drain_schedule(self, target: str) -> bool:
        """Delete only the planned firing; an already applied Drain flag is left untouched."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM drain_schedules WHERE target=?", (target,)).fetchone()
            if row is None:
                return False
            c.execute("DELETE FROM drain_schedules WHERE target=?", (target,))
            line = f"{row['model']}/{row['method']}" if row["model"] is not None else None
            self._add_event(c, row["batch_id"], f"Drain 예약 취소: {target}", line=line)
        return True

    def fire_due_drain_schedules(self, now: float, board_lines) -> list[dict]:
        """Atomically apply and consume all due reservations; returns one result per fired/expired schedule."""
        results = []
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            rows = c.execute("SELECT * FROM drain_schedules WHERE due_at<=? ORDER BY due_at,target", (now,)).fetchall()
            for row in rows:
                target = row["target"]
                if target == "all":
                    count = self._drain_all_tx(c, board_lines, now)
                    self._add_event(c, None, f"예약 Drain All 발화: {count}개 미완료 배치 보유 Line Drain ON", ts=now)
                    result = {"target": target, "status": "fired", "count": count}
                else:
                    active = c.execute(
                        "SELECT id FROM batches WHERE id=? AND producer=? AND method=? "
                        "AND state NOT IN ('COMPLETE','CLEARING') AND id=(SELECT id FROM batches "
                        "WHERE producer=? AND method=? AND state NOT IN ('COMPLETE','CLEARING') "
                        "ORDER BY id DESC LIMIT 1)",
                        (row["batch_id"], row["model"], row["method"], row["model"], row["method"])).fetchone()
                    line = f"{row['model']}/{row['method']}"
                    if active is None:
                        self._add_event(c, row["batch_id"],
                                        f"예약 Drain 만료: batch id {row['batch_id']}가 완료·Clear·교체되었거나 소유 관계가 바뀜",
                                        line=line, ts=now)
                        result = {"target": target, "status": "expired", "count": 0}
                    else:
                        c.execute("INSERT OR IGNORE INTO lines(model,method,updated_at) VALUES(?,?,?)",
                                  (row["model"], row["method"], now))
                        c.execute("UPDATE lines SET drain=1,updated_at=? WHERE model=? AND method=?",
                                  (now, row["model"], row["method"]))
                        self._add_event(c, row["batch_id"],
                                        f"예약 Drain 발화: batch id {row['batch_id']} · {line}", line=line, ts=now)
                        result = {"target": target, "status": "fired", "count": 1}
                c.execute("DELETE FROM drain_schedules WHERE target=?", (target,))
                results.append(result)
        return results

    @staticmethod
    def _drain_all_tx(c, lines, now: float) -> int:
        count = 0
        for model, method in lines:
            if method == MAINTENANCE_METHOD:
                continue
            active = c.execute("SELECT state FROM batches WHERE producer=? AND method=? AND state!='COMPLETE' "
                               "ORDER BY id DESC LIMIT 1", (model, method)).fetchone()
            if active is None:
                # Cancel only a Start reservation. Preserve any explicitly set Drain and allow a later Start.
                c.execute("UPDATE lines SET run=0, updated_at=? WHERE model=? AND method=? AND run!=0",
                          (now, model, method))
                continue
            if active["state"] == "CLEARING":
                continue
            c.execute("INSERT OR IGNORE INTO lines(model,method,updated_at) VALUES(?,?,?)", (model, method, now))
            c.execute("UPDATE lines SET drain=1, updated_at=? WHERE model=? AND method=?",
                      (now, model, method))
            count += 1
        return count

    def stop_lines(self, model: str | None = None, method: str | None = None) -> None:
        """Request stop for one Line (or every Line): no new run is allowed until Start/Retry."""
        where, args = (("WHERE model=? AND method=?", (model, method)) if model
                       else ("WHERE method!=?", (MAINTENANCE_METHOD,)))   # Stop All is a production control
        # A Line whose batch is CLEARING is pinned by the Clear: a Stop (All) must not leave a flag behind that the
        # Supervisor would consume after the Clear ends (e.g. when it hands a merged PR to the regular cleanup).
        where += (" AND NOT EXISTS (SELECT 1 FROM batches b WHERE b.producer=lines.model AND b.method=lines.method "
                  "AND b.state='CLEARING')")
        with self._conn() as c:
            c.execute(f"UPDATE lines SET run=0, force_stop=1, retry_batch=NULL, updated_at=? {where}", (time.time(), *args))

    def request_stop_pinned(self, model: str, method: str, batch_id: int) -> bool:
        """Stop request bound to the execution the operator saw (the Maintainer's Detail): one transaction checks that
        `batch_id` is still this Line's unfinished batch, then writes the flag and the pin the Supervisor re-checks when
        it consumes the flag. False (nothing written): the screen is stale."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM batches WHERE id=? AND producer=? AND method=? AND state NOT IN ('COMPLETE','CLEARING')",
                         (batch_id, model, method)).fetchone() is None:
                return False
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (f"stop_pin_{model}_{method}", str(batch_id)))
            c.execute("UPDATE lines SET run=0, force_stop=1, retry_batch=NULL, updated_at=? "
                      "WHERE model=? AND method=?", (time.time(), model, method))
            return True

    # --- Clear: abandon one unfinished batch (Supervisor-owned teardown) ---
    def request_clear(self, model: str, method: str, batch_id: int, issue_number: int | None = None) -> tuple[bool, str]:
        """TUI -> Supervisor. Writes only the batch-ID-specific request; a stale ID is refused, a BLOCKED one is re-armed.

        The Maintainer's execution also needs the urgent Issue number shown on screen (`issue_number`).
        """
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            b = c.execute("SELECT state FROM batches WHERE id=? AND producer=? AND method=? AND state!='COMPLETE'",
                          (batch_id, model, method)).fetchone()
            if b is None:
                return False, "대상 배치가 이미 끝났거나 이 라인의 미완료 배치가 아닙니다 (화면을 새로 고치세요)."
            if method == MAINTENANCE_METHOD:   # the Issue the operator saw must still own exactly this execution
                m = None if issue_number is None else c.execute(
                    "SELECT 1 FROM maintenance WHERE issue_number=? AND batch_id=?", (issue_number, batch_id)).fetchone()
                if m is None:
                    return False, "화면의 Issue와 현재 Maintainer 실행이 다릅니다 (화면을 새로 고치세요)."
            c.execute("INSERT OR IGNORE INTO clear_requests(batch_id,model,method,prior_state,requested_at) "
                      "VALUES(?,?,?,?,?)", (batch_id, model, method, b["state"], now))
            c.execute("UPDATE clear_requests SET status='REQUESTED', error=NULL WHERE batch_id=?", (batch_id,))
        return True, ""

    def clear_request(self, model: str, method: str, *, batch_id: int | None = None, actionable: bool = False):
        query = "SELECT * FROM clear_requests WHERE model=? AND method=?"
        args = [model, method]
        if batch_id is not None:
            query += " AND batch_id=?"
            args.append(batch_id)
        if actionable:
            query += " AND status != ?"
            args.append("BLOCKED")
        with self._conn() as c:
            return c.execute(query + " ORDER BY requested_at, batch_id LIMIT 1", args).fetchone()

    def set_clear(self, batch_id: int, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE clear_requests SET {cols} WHERE batch_id=?", (*fields.values(), batch_id))

    def add_clear_note(self, batch_id: int, text: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE clear_requests SET note=note||? WHERE batch_id=?", (text, batch_id))

    def drop_clear(self, batch_id: int) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM clear_requests WHERE batch_id=?", (batch_id,))
            # Clear ended without removing the batch: no control written meanwhile may act on it afterwards.
            c.execute("UPDATE lines SET force_stop=0, retry_batch=NULL, "
                      "drain=CASE WHEN method=? THEN drain ELSE 0 END "   # a Maintainer Drain outlives a Clear
                      "WHERE (model, method) IN (SELECT producer, method FROM batches WHERE id=?)",
                      (MAINTENANCE_METHOD, batch_id))

    def pin_clear(self, model: str, method: str, *, batch_id: int | None = None):
        """Supervisor: atomically pin the requested batch ID as CLEARING and switch off everything that could start,
        retry or recover this Line. Returns the request, or None (no request / stale one dropped)."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            query = "SELECT * FROM clear_requests WHERE model=? AND method=?"
            args = [model, method]
            if batch_id is not None:
                query += " AND batch_id=? AND status != ?"
                args.extend([batch_id, "BLOCKED"])
            req = c.execute(query + " ORDER BY requested_at, batch_id LIMIT 1", args).fetchone()
            if req is None:
                return None
            b = c.execute("SELECT state FROM batches WHERE id=? AND producer=? AND method=?",
                          (req["batch_id"], model, method)).fetchone()
            if b is None or b["state"] == "COMPLETE":
                c.execute("DELETE FROM clear_requests WHERE batch_id=?", (req["batch_id"],))
                return None
            if b["state"] != "CLEARING":
                # An operator Clear outranks an automatic incident: its open defects are OVERRIDDEN in the same transaction.
                c.execute("UPDATE defects SET state='OVERRIDDEN', hold_reason='운영자 Clear', updated_at=? "
                          "WHERE batch_id=? AND state IN ('REPORTED','LINKED','FIX_MERGED','HELD','RECOVERING')",
                          (time.time(), req["batch_id"]))
                self._hold_overridden_recoveries(c)
                c.execute("UPDATE batches SET state='CLEARING', error=NULL, updated_at=? WHERE id=?",
                          (time.time(), req["batch_id"]))
                c.execute("UPDATE lines SET run=0, drain=CASE WHEN method=? THEN drain ELSE 0 END, "
                          "force_stop=0, retry_batch=NULL, blocked='', updated_at=? WHERE model=? AND method=?",
                          (MAINTENANCE_METHOD, time.time(), model, method))
            return req

    @staticmethod
    def _hold_overridden_recoveries(c) -> None:
        # An operator override is not proof of recovery. Close only orphaned recovery tracking,
        # preserving the incident and the reason; never hide an unresolved sibling incident.
        c.execute("UPDATE maintenance SET state='HELD', hold_reason=?, updated_at=? "
                  "WHERE state='RECOVERING' "
                  "AND EXISTS (SELECT 1 FROM defects d WHERE d.issue_number=maintenance.issue_number) "
                  "AND NOT EXISTS (SELECT 1 FROM defects d WHERE d.issue_number=maintenance.issue_number "
                  "AND d.state!='OVERRIDDEN')",
                  ('연결된 incident가 모두 운영자에 의해 OVERRIDDEN', time.time()))

    def reconcile_overridden_recoveries(self) -> None:
        with self._conn() as c:
            c.execute('BEGIN IMMEDIATE')
            self._hold_overridden_recoveries(c)

    def finish_clear(self, b, audit: str) -> None:
        """One transaction: the batch row (so nothing stays claimed), its runs, review dedupe, events, request and
        per-batch kv go; the Line is IDLE; a line-level audit event remains."""
        bid, now = b["id"], time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            for table in ("runs", "handled_events", "events", "clear_requests", "s2_tasks"):
                c.execute(f"DELETE FROM {table} WHERE batch_id=?", (bid,))
            for prefix in BATCH_KV_PREFIXES:
                c.execute("DELETE FROM kv WHERE key=?", (f"{prefix}{bid}",))
            # Transient-retry backoff keys are `tw_b<bid>:<stage>`; the trailing colon keeps b1 from touching b10.
            c.execute("DELETE FROM kv WHERE substr(key, 1, ?)=?", (len(f"tw_b{bid}:"), f"tw_b{bid}:"))
            # The batch is gone for good: its shared-defect reports must leave the publish/release loops (other
            # batches linked to the same Issue keep their own defect rows untouched).
            c.execute("UPDATE defects SET state='OVERRIDDEN', hold_reason='운영자가 배치를 Clear함', updated_at=? "
                      "WHERE batch_id=? AND state NOT IN ('RELEASED','OVERRIDDEN')", (now, bid))
            # The Maintainer's execution leaves its Issue HELD with no execution (never a dangling batch_id); the urgent
            # Issue, the defects that depend on it and their PAUSED batches stay untouched until an explicit Retry.
            c.execute("UPDATE maintenance SET state='HELD', batch_id=NULL, hold_reason=?, updated_at=? WHERE batch_id=?",
                      (CLEARED_HOLD, now, bid))
            c.execute("DELETE FROM batches WHERE id=?", (bid,))
            c.execute("UPDATE lines SET run=0, drain=CASE WHEN method=? THEN drain ELSE 0 END, "
                      "force_stop=0, retry_batch=NULL, blocked='', shard_pin='', updated_at=? WHERE model=? AND method=?",
                      (MAINTENANCE_METHOD, now, b["producer"], b["method"]))
            c.execute("INSERT INTO events(batch_id,ts,level,msg,line) VALUES(NULL,?,?,?,?)",
                      (now, "info", audit, f"{b['producer']}/{b['method']}"))

    # --- run history ---
    def add_run(self, batch_id: int, kind: str, session_id, pid, log_file, exit_file,
                model: str | None = None, effort: str | None = None,
                permission_profile: str | None = None, task: str | None = None,
                fast_mode: bool | None = None) -> int:
        """Record a launch with the settings it was pinned to (what the CLI was asked for)."""
        with self._conn() as c:
            c.execute("DELETE FROM kv WHERE key=?", (exit_verdict_key(batch_id),))   # a new run is a committed outcome
            return c.execute("INSERT INTO runs(batch_id,kind,session_id,pid,log_file,exit_file,started_at,model,effort,"
                             "permission_profile,task,fast_mode) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                             (batch_id, kind, session_id, pid, str(log_file), str(exit_file), time.time(),
                              model, effort, permission_profile, task,
                              None if fast_mode is None else int(fast_mode))).lastrowid

    def set_run_pid(self, run_id: int, pid: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE runs SET pid=? WHERE id=?", (pid, run_id))

    def set_run_session_by_id(self, run_id: int, session_id: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE runs SET session_id=? WHERE id=?", (session_id, run_id))

    def run(self, run_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()

    def finish_run(self, run_id: int, status) -> None:
        """Close exactly one run (the parallel Stage 2 counterpart of `finish_runs`) and record its own usage."""
        with self._conn() as c:
            row = c.execute("SELECT log_file FROM runs WHERE id=? AND ended_at IS NULL", (run_id,)).fetchone()
        if row is None:
            return
        try:
            u = parse_usage(row["log_file"]) if row["log_file"] else None
        except Exception:   # noqa: BLE001 - a measurement failure must not block closing the run
            u = None
        u = u or {}
        with self._conn() as c:
            sets = ", ".join(f"{k}=?" for k in (*RUN_USAGE_COLUMNS_V9, "usage_quality"))
            c.execute(f"UPDATE runs SET {sets} WHERE id=? AND ended_at IS NULL",
                      (*[u.get(k) for k in (*RUN_USAGE_COLUMNS_V9, "usage_quality")], run_id))
            c.execute("UPDATE runs SET ended_at=?, exit_status=? WHERE id=? AND ended_at IS NULL",
                      (time.time(), "unknown" if status is None else str(status), run_id))

    # --- parallel Stage 2 primary tasks (#3047) ---
    def task_rows(self, batch_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM s2_tasks WHERE batch_id=? ORDER BY task", (batch_id,)).fetchall()

    def task_row(self, batch_id: int, task: str):
        with self._conn() as c:
            return c.execute("SELECT * FROM s2_tasks WHERE batch_id=? AND task=?", (batch_id, task)).fetchone()

    def add_tasks(self, batch_id: int, tasks: list[tuple[str, str]]) -> None:
        """Register plan tasks as (task id, chunk id); an already registered task keeps its state (idempotent)."""
        with self._conn() as c:
            for task, chunk_id in tasks:
                c.execute("INSERT OR IGNORE INTO s2_tasks(batch_id,task,chunk_id,updated_at) VALUES(?,?,?,?)",
                          (batch_id, task, chunk_id, time.time()))

    _TASK_FIELDS = ("state", "run_id", "session_id", "view_sha256", "attempts", "data")

    def update_task(self, batch_id: int, task: str, **fields) -> None:
        bad = set(fields) - set(self._TASK_FIELDS)
        if bad:
            raise ValueError(f"알 수 없는 task 필드: {sorted(bad)}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE s2_tasks SET {sets}, updated_at=? WHERE batch_id=? AND task=?",
                      (*fields.values(), time.time(), batch_id, task))

    def open_task_runs(self, batch_id: int):
        """Runs of the batch's tasks that have no recorded end (their PIDs must be confirmed gone before teardown)."""
        with self._conn() as c:
            return c.execute("SELECT * FROM runs WHERE batch_id=? AND task IS NOT NULL AND ended_at IS NULL "
                             "ORDER BY id", (batch_id,)).fetchall()

    def set_run_session(self, batch_id: int, session_id: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE runs SET session_id=? WHERE id=(SELECT MAX(id) FROM runs WHERE batch_id=?)",
                      (session_id, batch_id))

    def finish_runs(self, batch_id: int, status, *, clear_pid: bool = False, verdict: bool = False) -> None:
        """Close the batch's open run(s) with an exit status (None -> 'unknown') and record each run's own usage.

        Measuring never affects the run's outcome: an unreadable or unrecognised log leaves the usage NULL.

        `clear_pid=True` clears the batch PID in the same transaction. `verdict=True` (single-run non-zero exit, #3790) also
        stores an exact run-ID-bound "exit verdict not yet committed" marker, so a crash or a denied launch can never leave
        a failed run without either its committed outcome or the evidence to re-derive it."""
        with self._conn() as c:
            open_runs = c.execute("SELECT id, log_file FROM runs WHERE batch_id=? AND ended_at IS NULL", (batch_id,)).fetchall()
        measured = []
        for r in open_runs:   # read the logs outside the write transaction
            try:
                u = parse_usage(r["log_file"]) if r["log_file"] else None
            except Exception:   # noqa: BLE001 - a measurement failure must not block closing the run
                u = None
            measured.append((r["id"], u or {}))
        with self._conn() as c:
            sets = ", ".join(f"{k}=?" for k in (*RUN_USAGE_COLUMNS_V9, "usage_quality"))
            for rid, u in measured:
                c.execute(f"UPDATE runs SET {sets} WHERE id=? AND ended_at IS NULL",
                          (*[u.get(k) for k in (*RUN_USAGE_COLUMNS_V9, "usage_quality")], rid))
            c.execute("UPDATE runs SET ended_at=?, exit_status=? WHERE batch_id=? AND ended_at IS NULL",
                      (time.time(), "unknown" if status is None else str(status), batch_id))
            if clear_pid:
                c.execute("UPDATE batches SET pid=NULL, updated_at=? WHERE id=?", (time.time(), batch_id))
            if verdict and measured:
                c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (exit_verdict_key(batch_id), json.dumps({"run_id": max(rid for rid, _ in measured),
                                                                   "code": status}, sort_keys=True)))

    def add_submit_failure(self, batch_id: int, run_id: int | None = None) -> None:
        """One rejected `save-chunk` of the AI run's own answer (the run already closed, so its CLI log cannot show it).
        Parallel Stage 2 passes the run_id; without it the batch's latest run is meant."""
        with self._conn() as c:
            if run_id is not None:
                c.execute("UPDATE runs SET submit_failures=COALESCE(submit_failures,0)+1 WHERE id=? AND batch_id=?",
                          (run_id, batch_id))
                return
            c.execute("UPDATE runs SET submit_failures=COALESCE(submit_failures,0)+1 "
                      "WHERE id=(SELECT MAX(id) FROM runs WHERE batch_id=?)", (batch_id,))

    def runs(self, batch_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM runs WHERE batch_id=? ORDER BY id DESC", (batch_id,)).fetchall()

    def line_runs(self, model: str, method: str, limit: int = 200):
        """Runs of one Line. The single Maintainer is one Line whichever producer ran an Issue (history spans producers)."""
        who = "" if method == MAINTENANCE_METHOD else "b.producer=? AND "
        args = (method, limit) if method == MAINTENANCE_METHOD else (model, method, limit)
        with self._conn() as c:
            return c.execute("SELECT r.*, b.shard, b.batch FROM runs r JOIN batches b ON b.id=r.batch_id "
                             f"WHERE {who}b.method=? ORDER BY r.id DESC LIMIT ?", args).fetchall()

    def all_batches(self):
        with self._conn() as c:
            return c.execute("SELECT * FROM batches ORDER BY id").fetchall()

    # --- events / log ---
    @staticmethod
    def _add_event(c, batch_id: int | None, msg: str, *, line: str | None = None, ts: float | None = None,
                   level: str = "info") -> None:
        if line is None and batch_id is not None:
            row = c.execute("SELECT producer, method FROM batches WHERE id=?", (batch_id,)).fetchone()
            line = f"{row['producer']}/{row['method']}" if row else None
        c.execute("INSERT INTO events(batch_id,ts,level,msg,line) VALUES(?,?,?,?,?)",
                  (batch_id, time.time() if ts is None else ts, level, msg, line))

    def log(self, batch_id: int | None, msg: str, level: str = "info", line: str | None = None) -> None:
        with self._conn() as c:
            self._add_event(c, batch_id, msg, line=line, level=level)

    def log_once(self, batch_id: int | None, msg: str, level: str = "info", line: str | None = None) -> bool:
        """Write one existing Audit Log event per batch/message, even when a finalization is retried."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM events WHERE batch_id IS ? AND msg=? LIMIT 1", (batch_id, msg)).fetchone():
                return False
            self._add_event(c, batch_id, msg, line=line, level=level)
            return True

    def recent_events(self, limit: int = 100):
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return list(reversed(rows))

    def line_events(self, model: str, method: str, after_id: int = 0, limit: int = 500):
        """Audit events of one Line (incremental by id)."""
        with self._conn() as c:
            if method == MAINTENANCE_METHOD:   # one Maintainer Line across producers
                return c.execute("SELECT * FROM events WHERE id>? AND (line LIKE ? OR batch_id IN "
                                 "(SELECT id FROM batches WHERE method=?)) ORDER BY id LIMIT ?",
                                 (after_id, f"%/{method}", method, limit)).fetchall()
            return c.execute(
                "SELECT * FROM events WHERE id>? AND (line=? OR batch_id IN "
                "(SELECT id FROM batches WHERE producer=? AND method=?)) ORDER BY id LIMIT ?",
                (after_id, f"{model}/{method}", model, method, limit)).fetchall()

    def line_events_tail(self, model: str, method: str, limit: int = 300):
        """The newest `limit` audit events of one Line, oldest first, read with one bounded query."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM events WHERE (line=? OR batch_id IN "
                "(SELECT id FROM batches WHERE producer=? AND method=?)) ORDER BY id DESC LIMIT ?",
                (f"{model}/{method}", model, method, limit)).fetchall()
        return list(reversed(rows))

    def last_event(self, batch_id: int, progress_only: bool = False):
        """The batch's latest event; `progress_only` skips warn/error events (a retry loop's noise is no progress)."""
        where = " AND level NOT IN ('warn','error')" if progress_only else ""
        with self._conn() as c:
            return c.execute(f"SELECT * FROM events WHERE batch_id=?{where} ORDER BY id DESC LIMIT 1",
                             (batch_id,)).fetchone()

    def event_summary_after(self, batch_id: int, after_id: int, skip_prefix: str = "") -> tuple[int, int, int, str]:
        """(events, non-warn events, max id, latest message) of a batch after `after_id`, skipping `skip_prefix`."""
        with self._conn() as c:
            row = c.execute("SELECT COUNT(*), COALESCE(SUM(level NOT IN ('warn','error')),0), COALESCE(MAX(id),0) "
                            "FROM events WHERE batch_id=? AND id>? AND (?='' OR substr(msg,1,length(?))!=?)",
                            (batch_id, after_id, skip_prefix, skip_prefix, skip_prefix)).fetchone()
            last = c.execute("SELECT msg FROM events WHERE batch_id=? AND id>? ORDER BY id DESC LIMIT 1",
                             (batch_id, after_id)).fetchone()
        return int(row[0]), int(row[1]), int(row[2]), (last[0] if last else "")

    def batch_events(self, batch_id: int):
        """The persisted audit trail for one owned batch, in write order."""
        with self._conn() as c:
            return c.execute("SELECT * FROM events WHERE batch_id=? ORDER BY id", (batch_id,)).fetchall()

    def events_after(self, after_id: int = 0, limit: int = 500):
        with self._conn() as c:
            return c.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after_id, limit)).fetchall()

    # --- review event dedupe: PR + HEAD + event id ---
    def is_handled(self, batch_id: int, pr: int, head: str, key: str) -> bool:
        with self._conn() as c:
            return c.execute("SELECT 1 FROM handled_events WHERE batch_id=? AND pr=? AND "
                             "head_sha=? AND event_key=? AND status IN ('HANDLED','LEGACY')",
                             (batch_id, pr, head, key)).fetchone() is not None

    def claim_events(self, batch_id: int, pr: int, head: str, keys: list[str], run_id: int) -> None:
        """Record assignment to one fix run without treating the review event as completed."""
        with self._conn() as c:
            for key in keys:
                c.execute("INSERT INTO handled_events(batch_id,pr,head_sha,event_key,ts,status,run_id,reply_id,completed_at) "
                          "VALUES(?,?,?,?,?,'CLAIMED',?,NULL,NULL) ON CONFLICT(batch_id,pr,head_sha,event_key) "
                          "DO UPDATE SET ts=excluded.ts,status='CLAIMED',run_id=excluded.run_id,reply_id=NULL,completed_at=NULL",
                          (batch_id, pr, head, key, time.time(), run_id))

    def mark_handled(self, batch_id: int, pr: int, head: str, keys: list[str], *,
                     run_id: int | None = None, reply_id: int | None = None) -> None:
        """Complete a fix event with run/reply proof; no-proof callers retain their legacy Stage 2 behavior."""
        now = time.time()
        with self._conn() as c:
            for key in keys:
                status = "HANDLED" if run_id is not None and reply_id is not None else "LEGACY"
                completed_at = now if status == "HANDLED" else None
                c.execute("INSERT INTO handled_events(batch_id,pr,head_sha,event_key,ts,status,run_id,reply_id,completed_at) "
                          "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(batch_id,pr,head_sha,event_key) "
                          "DO UPDATE SET ts=excluded.ts,status=excluded.status,run_id=excluded.run_id,"
                          "reply_id=excluded.reply_id,completed_at=excluded.completed_at",
                          (batch_id, pr, head, key, now, status, run_id, reply_id, completed_at))

    def handled_event(self, batch_id: int, pr: int, head: str, key: str):
        with self._conn() as c:
            return c.execute("SELECT * FROM handled_events WHERE batch_id=? AND pr=? AND head_sha=? AND event_key=?",
                             (batch_id, pr, head, key)).fetchone()

    # --- durable Issue publication requests (Issue #2291) ---
    def request_issue(self, event_key: str, title: str, body: str, urgent: bool = False) -> dict:
        """Persist an Issue request before any GitHub call; repeated event keys must retain the same payload."""
        if not isinstance(event_key, str) or not event_key.strip():
            raise ValueError("event_key must be a non-empty string")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        if not isinstance(body, str):
            raise ValueError("body must be a string")
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            old = c.execute("SELECT * FROM issue_requests WHERE event_key=?", (event_key,)).fetchone()
            if old is not None:
                if (old["title"], old["body"], bool(old["urgent"])) != (title, body, bool(urgent)):
                    raise ValueError("event_key is already registered with a different Issue request")
                return dict(old)
            issue_id = c.execute(
                "INSERT INTO issue_requests(event_key,title,body,urgent,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)", (event_key, title, body, int(bool(urgent)), "PENDING", now, now)
            ).lastrowid
            return dict(c.execute("SELECT * FROM issue_requests WHERE id=?", (issue_id,)).fetchone())

    def issue_requests(self, states: tuple[str, ...] | None = None) -> list[dict]:
        with self._conn() as c:
            if states:
                rows = c.execute(f"SELECT * FROM issue_requests WHERE state IN ({','.join('?' * len(states))}) "
                                  "ORDER BY id", states).fetchall()
            else:
                rows = c.execute("SELECT * FROM issue_requests ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def issue_request(self, event_key: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM issue_requests WHERE event_key=?", (event_key,)).fetchone()
        return dict(row) if row is not None else None

    def mark_issue_request_creating(self, request_id: int) -> bool:
        """Persist the create attempt before calling GitHub so a lost response can be reconciled after restart."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("UPDATE issue_requests SET state='CREATING',updated_at=? "
                            "WHERE id=? AND state IN ('PENDING','CREATING')", (now, request_id))
            return cur.rowcount == 1

    def mark_issue_request_created(self, request_id: int, issue_number: int) -> bool:
        """Persist the remote number before adding its event marker or making the request visible as complete."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT state,issue_number FROM issue_requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                return False
            if row["state"] in ("CREATED", "PUBLISHED"):
                if row["issue_number"] != issue_number:
                    raise ValueError("Issue request is already linked to a different GitHub Issue")
                return True
            cur = c.execute("UPDATE issue_requests SET state='CREATED',issue_number=?,updated_at=? "
                            "WHERE id=? AND state IN ('PENDING','CREATING')", (issue_number, now, request_id))
            return cur.rowcount == 1

    def complete_issue_request(self, request_id: int, issue_number: int) -> bool:
        """Mark publication complete and, for urgent requests only, register the existing Maintainer queue atomically."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT state,issue_number,urgent FROM issue_requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                return False
            if row["state"] == "PUBLISHED":
                return row["issue_number"] == issue_number
            if row["state"] != "CREATED" or row["issue_number"] != issue_number:
                return False
            c.execute("UPDATE issue_requests SET state='PUBLISHED',updated_at=? WHERE id=?", (now, request_id))
            if row["urgent"]:
                c.execute("INSERT OR IGNORE INTO maintenance(issue_number,state,created_at,updated_at) "
                          "VALUES(?,?,?,?)", (issue_number, "QUEUED", now, now))
            return True

    # --- shared defects (Issue #1555) ---
    def report_defect(self, batch_id: int, event_key: str, source: str, defect_class: str, state: str,
                      report: str, pause_reason: str, error: str | None, expect: dict | None = None) -> int | None:
        """Record one defect event and pause its batch in ONE transaction. A repeated event_key changes nothing (None).

        The batch keeps its worktree, branch, PR and session; only its state moves to PAUSED (`paused_from` = where it
        was) so a duplicate event, a restart or a crash between the two writes can never leave a half-paused batch.

        `expect` (autonomous incident intake, #3349) makes the transaction re-verify everything the intake decided on:
        the exact ERROR event, no live process or task run, and every operator control (Clear, Stop, Retry, stop pin,
        defect hold). Any difference changes nothing (None) and the batch stays in its ERROR.
        """
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM defects WHERE event_key=?", (event_key,)).fetchone():
                return None
            b = c.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if b is None or b["state"] in ("COMPLETE", "MERGED", "CLEANUP"):
                return None
            if expect is not None:
                if (b["state"] != "ERROR" or b["pid"] is not None
                        or any(b[k] != expect.get(k) for k in ("error_seq", "paused_from", "run_kind", "branch", "worktree"))
                        or c.execute("SELECT 1 FROM runs WHERE batch_id=? AND task IS NOT NULL AND ended_at IS NULL",
                                     (batch_id,)).fetchone()
                        or c.execute("SELECT 1 FROM clear_requests WHERE batch_id=?", (batch_id,)).fetchone()):
                    return None
                ln = c.execute("SELECT force_stop, retry_batch FROM lines WHERE model=? AND method=?",
                               (b["producer"], b["method"])).fetchone()
                if ln is not None and (ln["force_stop"] or ln["retry_batch"] == batch_id):
                    return None
                for key in (f"stop_pin_{b['producer']}_{b['method']}", f"defect_hold_{batch_id}"):
                    row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
                    if row is not None and (key.startswith("stop_pin_") or row["value"]):
                        return None
                error = b["error"]   # the original text is kept as written
            prev = b["paused_from"] if b["state"] in ("PAUSED", "ERROR") else b["state"]
            did = c.execute("INSERT INTO defects(event_key,batch_id,source,defect_class,state,report,created_at,updated_at)"
                            " VALUES(?,?,?,?,?,?,?,?)", (event_key, batch_id, source, defect_class, state, report,
                                                         now, now)).lastrowid
            c.execute("UPDATE batches SET state='PAUSED', paused_from=?, pause_reason=?, defect_id=?, error=?, "
                      "retry_after=NULL, updated_at=? WHERE id=?", (prev, pause_reason, did, error, now, batch_id))
            return did

    def intake_candidates(self):
        """ERROR batches of the autonomous-recovery methods that carry an incident number and no incident row yet."""
        with self._conn() as c:
            rows = c.execute("SELECT * FROM batches WHERE state='ERROR' AND error_seq>0 AND method IN ('s2','s3','drop') "
                             "AND COALESCE(paused_from,'')!='CLEARING' ORDER BY id").fetchall()
            done = {r["event_key"] for r in c.execute("SELECT event_key FROM defects WHERE source='incident'")}
        return [r for r in rows if f"incident:{r['id']}:e{r['error_seq']}" not in done]

    def legacy_errors(self):
        with self._conn() as c:
            return c.execute("SELECT id, method, shard, batch FROM batches WHERE state='ERROR' AND error_seq=0 "
                             "AND method IN ('s2','s3','drop') ORDER BY id").fetchall()

    def defect(self, defect_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM defects WHERE id=?", (defect_id,)).fetchone()

    def defect_by_event(self, event_key: str):
        with self._conn() as c:
            return c.execute("SELECT * FROM defects WHERE event_key=?", (event_key,)).fetchone()

    def defects(self, states=None):
        with self._conn() as c:
            rows = c.execute("SELECT * FROM defects ORDER BY id").fetchall()
        return [r for r in rows if states is None or r["state"] in states]

    def update_defect(self, defect_id: int, **fields) -> None:
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE defects SET {cols} WHERE id=?", (*fields.values(), defect_id))

    def rearm_held_defect(self, defect_id: int, batch_id: int, code_head: str) -> bool:
        """Requeue one previously unprovable incident only after a new code-root HEAD, honoring operator controls."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            d = c.execute("SELECT * FROM defects WHERE id=? AND batch_id=?", (defect_id, batch_id)).fetchone()
            b = c.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if (d is None or d["state"] != "HELD" or d["source"] != "incident"
                    or not (d["hold_reason"] or "").startswith("재개 증명 불가:")
                    or not d["merge_sha"] or b is None or b["state"] != "PAUSED"
                    or b["pause_reason"] != "shared_defect" or b["defect_id"] != defect_id or b["pid"] is not None):
                return False
            marker = f"defect_reproof_head_{defect_id}"
            previous = c.execute("SELECT value FROM kv WHERE key=?", (marker,)).fetchone()
            if previous is not None and previous["value"] == code_head:
                return False
            line = c.execute("SELECT force_stop FROM lines WHERE model=? AND method=?",
                             (b["producer"], b["method"])).fetchone()
            if (c.execute("SELECT 1 FROM clear_requests WHERE batch_id=?", (batch_id,)).fetchone()
                    or (line is not None and line["force_stop"])
                    or c.execute("SELECT 1 FROM kv WHERE key=?", (f"stop_pin_{b['producer']}_{b['method']}",)).fetchone()
                    or c.execute("SELECT 1 FROM kv WHERE key=? AND value!=''", (f"defect_hold_{batch_id}",)).fetchone()
                    or c.execute("SELECT 1 FROM runs WHERE batch_id=? AND task IS NOT NULL AND ended_at IS NULL",
                                 (batch_id,)).fetchone()):
                return False
            c.execute("UPDATE defects SET state='FIX_MERGED', hold_reason=NULL, updated_at=? WHERE id=?",
                      (now, defect_id))
        return True

    def release_defect(self, defect_id: int, batch_id: int, integrated_sha: str | None,
                       run_start: tuple[str, str] | list[tuple[str, str]] | None = None, *, force_run: bool = True,
                       fix_kind: str | None = None, applied_code_sha: str | None = None,
                       recovery_snapshot: dict | None = None) -> bool:
        """The ONE automatic Retry: batch back to the phase it was paused in, defect RELEASED, in one transaction.

        `run_start` = (kv key, value) or a list of them: verified execution baselines retargeted to the integrated HEAD,
        written in the same transaction so a crash can never leave RELEASED with the superseded baseline.
        `integrated_sha` is None for a runtime-only fix (no worktree integration happened: never a false HEAD).
        `force_run=False` (incidents) leaves the Line's run/drain flags to the operator; the transaction then also
        re-checks every operator control and refuses to release over one.

        False (nothing changed) unless the batch is still paused for exactly this defect and the defect is still
        FIX_MERGED, so a repeated poll or a restart can never retry twice.
        """
        now = time.time()
        pairs = [] if run_start is None else ([run_start] if isinstance(run_start, tuple) else list(run_start))
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            d = c.execute("SELECT state,issue_number FROM defects WHERE id=?", (defect_id,)).fetchone()
            b = c.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if (d is None or d["state"] != "FIX_MERGED" or b is None or b["state"] != "PAUSED"
                    or b["pause_reason"] != "shared_defect" or b["defect_id"] != defect_id or b["pid"] is not None):
                return False
            if not force_run:
                ln = c.execute("SELECT force_stop FROM lines WHERE model=? AND method=?",
                               (b["producer"], b["method"])).fetchone()
                if (c.execute("SELECT 1 FROM clear_requests WHERE batch_id=?", (batch_id,)).fetchone()
                        or (ln is not None and ln["force_stop"])
                        or c.execute("SELECT 1 FROM kv WHERE key=?", (f"stop_pin_{b['producer']}_{b['method']}",)).fetchone()
                        or c.execute("SELECT 1 FROM kv WHERE key=? AND value!=''", (f"defect_hold_{batch_id}",)).fetchone()
                        or c.execute("SELECT 1 FROM runs WHERE batch_id=? AND task IS NOT NULL AND ended_at IS NULL",
                                     (batch_id,)).fetchone()):
                    return False
            c.execute("UPDATE batches SET state=?, pause_reason='', defect_id=NULL, error=NULL, retries=0, "
                      "retry_after=NULL, updated_at=? WHERE id=?", (b["paused_from"] or "PRODUCING", now, batch_id))
            c.execute("INSERT OR IGNORE INTO lines(model,method,updated_at) VALUES(?,?,?)",
                      (b["producer"], b["method"], now))
            if force_run:
                c.execute("UPDATE lines SET run=1, retry_batch=NULL, updated_at=? WHERE model=? AND method=?",
                          (now, b["producer"], b["method"]))
            c.execute("UPDATE defects SET state='RELEASED', integrated_sha=?, fix_kind=?, applied_code_sha=?, "
                      "hold_reason=NULL, updated_at=? WHERE id=?",
                      (integrated_sha, fix_kind, applied_code_sha, now, defect_id))
            if recovery_snapshot is not None:
                c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (f"defect_recovery_{defect_id}", json.dumps(recovery_snapshot, sort_keys=True, separators=(",", ":"))))
                if d["issue_number"] is not None:
                    c.execute("UPDATE maintenance SET state='RECOVERING',hold_reason=NULL,updated_at=? "
                              "WHERE issue_number=? AND state IN ('ACTIVE','DONE')", (now, d["issue_number"]))
            for pair in pairs:
                c.execute("INSERT INTO kv(key,value) VALUES(?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", pair)
            return True

    # --- Stage 2 verify blocks (Issue #2154): a completed Batch/shard whose exact verify fails deterministically ---
    # Same `defects` table with source="verify" and batch_id=0 (no production batch exists: nothing is paused, and no
    # batch-keyed path may treat 0 as one). The scope's defect_class identifies the single active block.
    VERIFY_OPEN = ("REPORTED", "LINKED", "FIX_MERGED", "HELD")

    def report_verify_failure(self, event_key: str, defect_class: str, report: str) -> int | None:
        """Insert one verify block, or None when the event exists or the scope already has an active block."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM defects WHERE event_key=?", (event_key,)).fetchone():
                return None
            if c.execute(f"SELECT 1 FROM defects WHERE source='verify' AND defect_class=? AND state IN ({','.join('?' * len(self.VERIFY_OPEN))})",
                         (defect_class, *self.VERIFY_OPEN)).fetchone():
                return None
            return c.execute("INSERT INTO defects(event_key,batch_id,source,defect_class,state,report,created_at,updated_at)"
                             " VALUES(?,?,?,?,?,?,?,?)", (event_key, 0, "verify", defect_class, "REPORTED", report,
                                                          now, now)).lastrowid

    def active_verify(self, defect_class: str):
        """The scope's active block as a dict (row + `last_sha`, the master SHA it was last verified on), or None."""
        with self._conn() as c:
            row = c.execute(f"SELECT * FROM defects WHERE source='verify' AND defect_class=? AND state IN "
                            f"({','.join('?' * len(self.VERIFY_OPEN))}) ORDER BY id DESC", (defect_class, *self.VERIFY_OPEN)).fetchone()
        if row is None:
            return None
        try:
            last = json.loads(row["report"]).get("sha", "")
        except ValueError:
            last = ""
        return {**dict(row), "last_sha": last}

    def last_verify_defect_id(self, defect_class: str) -> int:
        with self._conn() as c:
            row = c.execute("SELECT MAX(id) AS m FROM defects WHERE source='verify' AND defect_class=?", (defect_class,)).fetchone()
        return row["m"] or 0

    def release_verify(self, defect_id: int, sha: str, ok_key: str) -> bool:
        """The scope's exact verify succeeded on `sha`: RELEASED and the `ok_key` cache in ONE transaction."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute(f"UPDATE defects SET state='RELEASED', integrated_sha=?, hold_reason=NULL, updated_at=? WHERE id=? "
                            f"AND source='verify' AND state IN ({','.join('?' * len(self.VERIFY_OPEN))})",
                            (sha, now, defect_id, *self.VERIFY_OPEN))
            if cur.rowcount != 1:
                return False
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (ok_key, sha))
            return True

    def link_defect(self, defect_id: int, issue_number: int) -> bool:
        """REPORTED -> LINKED and the Maintainer queue row (QUEUED, if none) in ONE transaction (shared defects and verify blocks)."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("UPDATE defects SET state='LINKED', issue_number=?, updated_at=? WHERE id=? AND state='REPORTED'",
                            (issue_number, now, defect_id))
            if cur.rowcount != 1:
                return False
            c.execute("INSERT OR IGNORE INTO maintenance(issue_number,state,created_at,updated_at) VALUES(?,?,?,?)",
                      (issue_number, "QUEUED", now, now))
            return True

    def link_recurrence(self, defect_id: int, issue_number: int, prior_defect_id) -> bool:
        """REPORTED -> LINKED on the Issue that owns the failed recovery, and one follow-up attempt queued (#5245).

        The superseded incident leaves the open-defect set (its approval/receipt kv rows are kept unchanged except that an
        unverified status becomes RECURRENCE, so it is never reused). The Issue is requeued only when no attempt is live and
        the operator has not cleared it. A repeated call changes nothing.
        """
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("UPDATE defects SET state='LINKED', issue_number=?, updated_at=? WHERE id=? AND state='REPORTED'",
                            (issue_number, now, defect_id))
            if cur.rowcount != 1:
                return False
            if prior_defect_id is not None:
                verified = False
                for key in (f"no_code_approval_{prior_defect_id}", f"defect_recovery_{prior_defect_id}"):
                    row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
                    try:
                        value = json.loads(row["value"]) if row else None
                    except (TypeError, ValueError):
                        value = None
                    verified = verified or (isinstance(value, dict) and value.get("status") == "VERIFIED")
                    if isinstance(value, dict) and value.get("status") not in ("VERIFIED", "RECURRENCE"):
                        value.update(status="RECURRENCE", superseded_by=defect_id, recurrence_at=now)
                        c.execute("UPDATE kv SET value=? WHERE key=?", (json.dumps(value, sort_keys=True), key))
                if not verified:   # a verified recovery stays RELEASED: it remains prior evidence of later incidents
                    c.execute("UPDATE defects SET state='OVERRIDDEN', hold_reason=?, updated_at=? WHERE id=? "
                              "AND state IN ('RECOVERING','RELEASED','HELD','FIX_MERGED')",
                              (f"복구가 확인되기 전 재발: 같은 Issue #{issue_number}의 defect #{defect_id}로 이어짐", now, prior_defect_id))
            m = c.execute("SELECT * FROM maintenance WHERE issue_number=?", (issue_number,)).fetchone()
            if m is None:
                c.execute("INSERT INTO maintenance(issue_number,state,created_at,updated_at) VALUES(?,?,?,?)",
                          (issue_number, "QUEUED", now, now))
                self._stamp_queued(c, issue_number, now)
                return True
            live = c.execute(
                "SELECT 1 FROM batches b WHERE b.method=? AND b.batch=? AND "
                "(b.state NOT IN ('COMPLETE','ERROR','PAUSED') OR b.pid IS NOT NULL OR EXISTS "
                "(SELECT 1 FROM runs r WHERE r.batch_id=b.id AND r.ended_at IS NULL)) LIMIT 1",
                (MAINTENANCE_METHOD, str(issue_number))).fetchone()
            if m["state"] in ("HELD", "DONE", "RECOVERING") and m["hold_reason"] != CLEARED_HOLD and not live:
                c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (f"maintenance_prior_{issue_number}_{m['batch_id']}",
                           json.dumps({k: m[k] for k in m.keys()}, sort_keys=True, default=str)))
                c.execute("UPDATE maintenance SET state='QUEUED', batch_id=NULL, hold_reason=NULL, pr_number=NULL, "
                          "merge_sha=NULL, updated_at=? WHERE issue_number=?", (now, issue_number))
                self._stamp_queued(c, issue_number, now)
            return True

    def maintenance_attempt_count(self, issue_number: int) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) AS n FROM batches WHERE method=? AND batch=?",
                             (MAINTENANCE_METHOD, str(issue_number))).fetchone()["n"]

    # --- Maintainer task record: one row per urgent Issue ---
    def ensure_maintenance(self, issue_number: int):
        now = time.time()
        with self._conn() as c:
            c.execute("INSERT OR IGNORE INTO maintenance(issue_number,state,created_at,updated_at) VALUES(?,?,?,?)",
                      (issue_number, "QUEUED", now, now))
            return c.execute("SELECT * FROM maintenance WHERE issue_number=?", (issue_number,)).fetchone()

    def maintenance(self, issue_number: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM maintenance WHERE issue_number=?", (issue_number,)).fetchone()

    def maintenance_rows(self):
        with self._conn() as c:
            return c.execute("SELECT * FROM maintenance ORDER BY id").fetchall()

    def update_maintenance(self, issue_number: int, **fields) -> None:
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE maintenance SET {cols} WHERE issue_number=?", (*fields.values(), issue_number))

    def reserve_maintainer_continuation(self, batch_id: int, *, expected_state: str, run_id: int | None,
                                        record: dict, error: str) -> str:
        """Hand one ended Maintainer run to the continuation queue in ONE transaction (#5256).

        The reservation (`m_continuation_<id>`), PAUSED, pause_reason, the paused_from/error a `_fail` would write and
        the cleanup of its exit verdict, pending re-entry and backoff counters commit together, so a stop between writes
        can never leave a reservation the queue does not see. The transaction re-checks the Issue's ownership of this
        attempt, the expected state, that `run_id` is its last and ended run with no live process, and Stop/Clear/stop
        pin. A repeat for the same ended run is idempotent and keeps the first queue time.
        Returns "RESERVED", "ALREADY" (the same run is already waiting) or "REFUSED" (nothing written).
        """
        now = time.time()
        key = f"m_continuation_{batch_id}"
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            b = c.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if b is None or b["method"] != MAINTENANCE_METHOD:
                return "REFUSED"
            raw = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            try:
                existing = json.loads(raw["value"]) if raw else None
            except (TypeError, ValueError):
                existing = None
            if (b["state"] == "PAUSED" and b["pause_reason"] == "maintainer_continuation"
                    and isinstance(existing, dict) and existing.get("run_id") == run_id):
                return "ALREADY"
            last = c.execute("SELECT id, ended_at FROM runs WHERE batch_id=? ORDER BY id DESC LIMIT 1",
                             (batch_id,)).fetchone()
            if (b["state"] != expected_state or b["pid"] is not None
                    or c.execute("SELECT 1 FROM runs WHERE batch_id=? AND ended_at IS NULL", (batch_id,)).fetchone()
                    or (last["id"] if last else None) != run_id or (last is not None and last["ended_at"] is None)):
                return "REFUSED"
            m = c.execute("SELECT * FROM maintenance WHERE issue_number=?", (int(b["batch"]),)).fetchone()
            if m is None or m["batch_id"] != batch_id or m["state"] != "ACTIVE":
                return "REFUSED"
            line = c.execute("SELECT force_stop FROM lines WHERE model=? AND method=?",
                             (b["producer"], MAINTENANCE_METHOD)).fetchone()
            if ((line is not None and line["force_stop"])
                    or c.execute("SELECT 1 FROM clear_requests WHERE batch_id=?", (batch_id,)).fetchone()
                    or c.execute("SELECT 1 FROM kv WHERE key=?",
                                 (f"stop_pin_{b['producer']}_{MAINTENANCE_METHOD}",)).fetchone()):
                return "REFUSED"   # the operator's control is handled first; it is never overwritten by a handoff
            queued_at = existing.get("queued_at") if isinstance(existing, dict) else None
            record = {**record, "run_id": run_id,
                      "queued_at": queued_at if isinstance(queued_at, (int, float)) else now}
            prev = b["state"] if b["state"] not in ("PAUSED", "ERROR") else b["paused_from"]
            c.execute("UPDATE batches SET state='PAUSED', paused_from=?, pause_reason='maintainer_continuation', "
                      "error=?, retry_after=NULL, updated_at=? WHERE id=?", (prev, error, now, batch_id))
            for gone in (exit_verdict_key(batch_id), f"pending_{batch_id}"):
                c.execute("DELETE FROM kv WHERE key=?", (gone,))
            c.execute("DELETE FROM kv WHERE substr(key, 1, ?)=?", (len(f"tw_b{batch_id}:"), f"tw_b{batch_id}:"))
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(record, ensure_ascii=False, sort_keys=True)))
            self._add_event(c, batch_id, error, level="error")
            return "RESERVED"

    def resume_maintainer_continuation(self, batch_id: int) -> bool:
        """Give the free Maintainer slot to one unfinished attempt waiting in PAUSED/maintainer_continuation (#5245).

        One transaction re-checks the single-execution boundary, the Issue's ownership of this attempt and the
        operator controls (Stop, Clear, Retry pin). A produce attempt returns to PRODUCING with its worktree and session,
        so the existing relaunch path resumes it with the recovery prompt. A fix attempt releases only the CLAIMED events
        of its ended, unproven fix runs and returns to its PR watch, which re-reads the current PR HEAD and launches only
        the events still unanswered there; proven HANDLED replies are kept.
        """
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            b = c.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if (b is None or b["method"] != MAINTENANCE_METHOD or b["state"] != "PAUSED"
                    or b["pause_reason"] != "maintainer_continuation" or b["pid"] is not None
                    or c.execute("SELECT 1 FROM runs WHERE batch_id=? AND ended_at IS NULL", (batch_id,)).fetchone()):
                return False
            if c.execute(
                    "SELECT 1 FROM batches x WHERE x.method=? AND "
                    "(x.state IN ('PREPARE','PRODUCING','FIXING') OR x.pid IS NOT NULL OR EXISTS "
                    "(SELECT 1 FROM runs r WHERE r.batch_id=x.id AND r.ended_at IS NULL)) LIMIT 1",
                    (MAINTENANCE_METHOD,)).fetchone():
                return False
            m = c.execute("SELECT * FROM maintenance WHERE issue_number=?", (int(b["batch"]),)).fetchone()
            if m is None or m["batch_id"] != batch_id or m["state"] != "ACTIVE":
                return False
            line = c.execute("SELECT force_stop,retry_batch FROM lines WHERE model=? AND method=?",
                             (b["producer"], MAINTENANCE_METHOD)).fetchone()
            if ((line is not None and (line["force_stop"] or line["retry_batch"] == batch_id))
                    or c.execute("SELECT 1 FROM clear_requests WHERE batch_id=?", (batch_id,)).fetchone()
                    or c.execute("SELECT 1 FROM kv WHERE key=?",
                                 (f"stop_pin_{b['producer']}_{MAINTENANCE_METHOD}",)).fetchone()):
                return False
            raw = c.execute("SELECT value FROM kv WHERE key=?", (f"m_continuation_{batch_id}",)).fetchone()
            try:
                record = json.loads(raw["value"]) if raw else None
            except (TypeError, ValueError):
                record = None
            if not isinstance(record, dict) or record.get("kind") not in ("produce", "fix"):
                return False
            if record["kind"] == "fix":
                if b["pr_number"] is None:
                    return False
                c.execute("DELETE FROM handled_events WHERE batch_id=? AND pr=? AND status='CLAIMED' AND run_id IN "
                          "(SELECT id FROM runs WHERE batch_id=? AND ended_at IS NOT NULL)",
                          (batch_id, b["pr_number"], batch_id))
                c.execute("DELETE FROM kv WHERE key=?", (f"fix_claim_{batch_id}",))
                c.execute("DELETE FROM kv WHERE key=?", (f"last_poll_{batch_id}",))
                state = "WAITING_REVIEW"
            else:
                state = "PRODUCING"
            c.execute("UPDATE batches SET state=?, pause_reason='', error=NULL, retry_after=NULL, retries=0, "
                      "updated_at=? WHERE id=?", (state, now, batch_id))
            c.execute("DELETE FROM kv WHERE key=?", (f"m_continuation_{batch_id}",))
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (f"m_continuation_resumed_{batch_id}", json.dumps({**record, "resumed_at": now}, sort_keys=True)))
            self._add_event(c, batch_id, f"Maintainer continuation resumed [{record.get('reason')}] -> {state}")
            return True

    @staticmethod
    def _stamp_queued(c, issue_number: int, now: float) -> None:
        """The time an Issue (re)entered the Maintainer queue; kept while it waits (row updated_at is not stable)."""
        c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (f"m_queued_at_{issue_number}", repr(now)))

    def maintenance_batch_open(self) -> bool:
        """Whether the one Maintainer AI execution/modification slot is occupied.

        PR review, merge, cleanup, and paused recovery supervision remain attached to their issue batches, but do not
        reserve the AI slot. A review fix returns to this slot when its batch enters FIXING.
        """
        with self._conn() as c:
            return c.execute(
                "SELECT 1 FROM batches b WHERE b.method=? AND "
                "(b.state IN ('PREPARE','PRODUCING','FIXING') OR b.pid IS NOT NULL OR EXISTS "
                "(SELECT 1 FROM runs r WHERE r.batch_id=b.id AND r.ended_at IS NULL)) LIMIT 1",
                (MAINTENANCE_METHOD,)).fetchone() is not None

    def claim_maintenance(self, issue_number: int, producer: str, branch: str, worktree: str) -> int | None:
        """Create the issue's execution record and link it to its task row in one transaction (None: not claimable).

        An Issue is claimed once (its row leaves QUEUED), and only one Maintainer execution exists at a time.
        """
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            m = c.execute("SELECT * FROM maintenance WHERE issue_number=?", (issue_number,)).fetchone()
            if m is None or m["state"] != "QUEUED" or m["batch_id"] is not None:
                return None
            if c.execute(
                    "SELECT 1 FROM batches b WHERE b.method=? AND "
                    "(b.state IN ('PREPARE','PRODUCING','FIXING') OR b.pid IS NOT NULL OR EXISTS "
                    "(SELECT 1 FROM runs r WHERE r.batch_id=b.id AND r.ended_at IS NULL)) LIMIT 1",
                    (MAINTENANCE_METHOD,)).fetchone():
                return None   # only one Maintainer may execute AI work at a time; PR watches keep their own rows
            if c.execute("SELECT 1 FROM lines WHERE method=? AND drain=1", (MAINTENANCE_METHOD,)).fetchone():
                return None   # Drain: the current Issue finishes normally, the next one is not claimed automatically
            prior_attempts = c.execute(
                "SELECT COUNT(*) AS n FROM batches WHERE method=? AND batch=?",
                (MAINTENANCE_METHOD, str(issue_number))).fetchone()["n"]
            shard = "issue" if prior_attempts == 0 else f"issue-{prior_attempts + 1}"
            bid = c.execute(
                "INSERT INTO batches(method,producer,shard,batch,branch,worktree,state,model_tier,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)", (MAINTENANCE_METHOD, producer, shard, str(issue_number), branch,
                                                 worktree, "PREPARE", "free", now, now)).lastrowid
            c.execute("UPDATE maintenance SET state='ACTIVE', batch_id=?, updated_at=? WHERE issue_number=?",
                      (bid, now, issue_number))
            c.execute("DELETE FROM kv WHERE key=?", (f"m_queued_at_{issue_number}",))
            return bid

    def maintenance_drained(self) -> bool:
        """The operator's Maintainer Drain (a flag on any Maintainer Line): no further Issue is claimed automatically."""
        with self._conn() as c:
            return c.execute("SELECT 1 FROM lines WHERE method=? AND drain=1", (MAINTENANCE_METHOD,)).fetchone() is not None

    @staticmethod
    def _undetermined_diagnosis_retry(c, issue_number: int):
        """Return a completed no-code handoff only when its exact held source batches remain safe to reassess."""
        m = c.execute("SELECT * FROM maintenance WHERE issue_number=?", (issue_number,)).fetchone()
        hold = (m["hold_reason"] or "") if m is not None else ""
        outcome = next((value for value in ("undetermined", "external")
                        if f"{MAINTENANCE_DIAGNOSIS_HOLD_PREFIX}({value}):" in hold), None)
        if (m is None or m["state"] != "HELD" or m["batch_id"] is None
                or m["pr_number"] is not None or m["merge_sha"] is not None
                or outcome is None):
            return None
        attempt = c.execute("SELECT * FROM batches WHERE id=?", (m["batch_id"],)).fetchone()
        if (attempt is None or attempt["method"] != MAINTENANCE_METHOD or attempt["state"] != "COMPLETE"
                or attempt["batch"] != str(issue_number) or attempt["pr_number"] is not None or attempt["merged"]):
            return None
        proof_row = c.execute("SELECT value FROM kv WHERE key=?", (f"m_diag_{attempt['id']}",)).fetchone()
        try:
            proof = json.loads(proof_row["value"]) if proof_row else None
        except (TypeError, ValueError):
            proof = None
        if not isinstance(proof, dict) or proof.get("outcome") != outcome or proof.get("issue") != issue_number:
            return None
        if outcome == "external" and (
                proof.get("version") != 3 or not isinstance(proof.get("recovery"), dict)
                or not isinstance(proof["recovery"].get("dependency"), str)):
            return None
        if c.execute(
                "SELECT 1 FROM batches b WHERE b.method=? AND "
                "(b.state IN ('PREPARE','PRODUCING','FIXING') OR b.pid IS NOT NULL OR EXISTS "
                "(SELECT 1 FROM runs r WHERE r.batch_id=b.id AND r.ended_at IS NULL)) LIMIT 1",
                (MAINTENANCE_METHOD,)).fetchone():
            return None
        defects_ = c.execute(
            "SELECT d.id,d.batch_id,b.state AS batch_state,b.pause_reason,b.defect_id AS batch_defect_id,"
            "b.producer,b.method FROM defects d JOIN batches b ON b.id=d.batch_id "
            "WHERE d.issue_number=? AND d.state='HELD'",
            (issue_number,)).fetchall()
        if not defects_ or any(d["batch_state"] != "PAUSED" or d["pause_reason"] != "shared_defect"
                               or d["batch_defect_id"] != d["id"] for d in defects_):
            return None
        for d in defects_:
            line = c.execute("SELECT force_stop,retry_batch FROM lines WHERE model=? AND method=?",
                             (d["producer"], d["method"])).fetchone()
            if ((line is not None and (line["force_stop"] or line["retry_batch"] == d["batch_id"]))
                    or c.execute("SELECT 1 FROM clear_requests WHERE batch_id=?", (d["batch_id"],)).fetchone()
                    or c.execute("SELECT 1 FROM runs WHERE batch_id=? AND ended_at IS NULL", (d["batch_id"],)).fetchone()
                    or c.execute("SELECT 1 FROM kv WHERE key=?",
                                 (f"stop_pin_{d['producer']}_{d['method']}",)).fetchone()
                    or c.execute("SELECT 1 FROM kv WHERE key=? AND value!=''",
                                 (f"defect_hold_{d['batch_id']}",)).fetchone()):
                return None
        return attempt, defects_

    def maintenance_retryable(self, issue_number: int) -> bool:
        """Whether Detail may explicitly re-open a blocked no-PR diagnosis; never duplicate an active attempt."""
        with self._conn() as c:
            return self._undetermined_diagnosis_retry(c, issue_number) is not None

    def requeue_maintenance(self, issue_number: int, *, expected_defect_id: int | None = None) -> bool:
        """Explicit operator Retry of a cleared Issue or a blocked diagnosis with no live execution.

        A diagnosis retry relinks only its still-paused source defects and keeps their production batches PAUSED.
        Refuse other holds, stale pointers and live executions; a new attempt receives its own batch history.
        """
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            now = time.time()
            if expected_defect_id is None:
                cur = c.execute("UPDATE maintenance SET state='QUEUED', hold_reason=NULL, updated_at=? "
                                "WHERE issue_number=? AND state='HELD' AND batch_id IS NULL", (now, issue_number))
                if cur.rowcount == 1:
                    self._stamp_queued(c, issue_number, now)
                    return True
            retry = self._undetermined_diagnosis_retry(c, issue_number)
            if retry is None:
                return False
            attempt, incidents = retry
            if expected_defect_id is not None and (len(incidents) != 1 or incidents[0]["id"] != expected_defect_id):
                return False
            cur = c.execute("UPDATE maintenance SET state='QUEUED', batch_id=NULL, hold_reason=NULL, updated_at=? "
                            "WHERE issue_number=? AND state='HELD' AND batch_id=?",
                            (now, issue_number, attempt["id"]))
            if cur.rowcount != 1:
                return False
            self._stamp_queued(c, issue_number, now)
            for defect in incidents:
                c.execute("UPDATE defects SET state='LINKED', hold_reason=NULL, updated_at=? WHERE id=? AND state='HELD'",
                          (now, defect["id"]))
                c.execute("UPDATE batches SET error=NULL, updated_at=? WHERE id=? AND state='PAUSED' AND defect_id=?",
                          (now, defect["batch_id"], defect["id"]))
            c.execute("INSERT INTO events(batch_id,ts,level,msg) VALUES(?,?,?,?)", (
                attempt["id"], now, "warn",
                f"운영자 Retry: Issue #{issue_number}의 undetermined 진단을 재조사 대기열에 넣었습니다. "
                "incident 배치는 PAUSED로 보존합니다."))
            return True

    # --- Recovery lane (user_version 17) ---------------------------------------------------------------------------
    def open_recovery_case(self, key: str, kind: str, *, batch_ids=(), issue: int | None = None,
                           pr_number: int | None = None, blocking_unit: dict | None = None, state: str = "OPEN",
                           notes: str = "", session_id: str | None = None, producer: str | None = None,
                           now: float | None = None) -> int | None:
        """Open one case for a failure group, or None when an open case already has this key or one of its batches
        (a batch is owned by at most one open case). One transaction: two callers never both open it."""
        now = time.time() if now is None else now
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM recovery_cases WHERE key=? AND state!='RESOLVED'", (key,)).fetchone():
                return None
            for bid in batch_ids:
                if c.execute("SELECT 1 FROM recovery_case_batches WHERE batch_id=?", (bid,)).fetchone():
                    return None
            cid = c.execute("INSERT INTO recovery_cases(key,kind,issue,pr_number,state,blocking_unit,notes,session_id,"
                            "producer,opened_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (key, kind, issue, pr_number, state, json.dumps(blocking_unit or {}, sort_keys=True),
                             notes, session_id, producer, now, now)).lastrowid
            for bid in batch_ids:
                c.execute("INSERT INTO recovery_case_batches(case_id,batch_id) VALUES(?,?)", (cid, bid))
            return cid

    def attach_recovery_batch(self, case_id: int, batch_id: int) -> bool:
        """Add a dependent batch to an open case (False: it already belongs to an open case)."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM recovery_case_batches WHERE batch_id=?", (batch_id,)).fetchone():
                return False
            if not c.execute("SELECT 1 FROM recovery_cases WHERE id=? AND state!='RESOLVED'", (case_id,)).fetchone():
                return False
            c.execute("INSERT INTO recovery_case_batches(case_id,batch_id) VALUES(?,?)", (case_id, batch_id))
            return True

    def recovery_case(self, case_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM recovery_cases WHERE id=?", (case_id,)).fetchone()

    def recovery_case_by_key(self, key: str):
        with self._conn() as c:
            return c.execute("SELECT * FROM recovery_cases WHERE key=? AND state!='RESOLVED'", (key,)).fetchone()

    def open_recovery_cases(self):
        with self._conn() as c:
            return c.execute("SELECT * FROM recovery_cases WHERE state!='RESOLVED' ORDER BY id").fetchall()

    def recovery_cases(self, limit: int = 50):
        with self._conn() as c:
            return c.execute("SELECT * FROM recovery_cases ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def recovery_case_batch_ids(self, case_id: int) -> list[int]:
        with self._conn() as c:
            return [r["batch_id"] for r in c.execute(
                "SELECT batch_id FROM recovery_case_batches WHERE case_id=? ORDER BY batch_id", (case_id,))]

    def recovery_case_for_batch(self, batch_id: int):
        with self._conn() as c:
            return c.execute("SELECT rc.* FROM recovery_cases rc JOIN recovery_case_batches b ON b.case_id=rc.id "
                             "WHERE b.batch_id=? AND rc.state!='RESOLVED'", (batch_id,)).fetchone()

    RECOVERY_CASE_FIELDS = frozenset({"state", "kind", "issue", "pr_number", "blocking_unit", "fingerprint",
                                      "stale_checks", "run_id", "session_id", "producer", "last_prompt_hash",
                                      "no_progress_turns", "next_action_at", "wait_reason", "last_report", "notes"})

    def update_recovery_case(self, case_id: int, **fields) -> None:
        bad = set(fields) - self.RECOVERY_CASE_FIELDS
        if bad:
            raise ValueError(f"unknown recovery case fields: {sorted(bad)}")
        if not fields:
            return
        for k in ("blocking_unit", "wait_reason"):
            if isinstance(fields.get(k), dict):
                fields[k] = json.dumps(fields[k], sort_keys=True)
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE recovery_cases SET {sets}, updated_at=? WHERE id=? AND state!='RESOLVED'",
                      (*fields.values(), time.time(), case_id))

    def resolve_recovery_case(self, case_id: int, note: str = "") -> bool:
        """RESOLVED is final: the case leaves the open index and frees its batches; its runs and logs stay as history."""
        now = time.time()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM recovery_runs WHERE case_id=? AND ended_at IS NULL", (case_id,)).fetchone():
                return False   # never resolve under a live run
            cur = c.execute("UPDATE recovery_cases SET state='RESOLVED', resolved_at=?, updated_at=?, "
                            "notes=CASE WHEN ?='' THEN notes ELSE notes || ? END WHERE id=? AND state!='RESOLVED'",
                            (now, now, note, ("\n" if note else "") + note, case_id))
            if cur.rowcount != 1:
                return False
            c.execute("DELETE FROM recovery_case_batches WHERE case_id=?", (case_id,))
            return True

    def claim_recovery_run(self, case_id: int, kind: str, *, producer: str | None, model: str | None,
                           effort: str | None, permission: str | None, session_id: str | None, log_file, exit_file,
                           max_parallel: int, now: float | None = None) -> int | None:
        """Record a recovery run BEFORE its spawn (CLAIM_RECOVERY_RUN_SQL): None = refused (case closed, a run of this
        case is open, or the parallel limit is reached)."""
        now = time.time() if now is None else now
        with self._conn() as c:
            cur = c.execute(CLAIM_RECOVERY_RUN_SQL,
                            (case_id, kind, producer, model, effort, permission, session_id, str(log_file),
                             str(exit_file), now, case_id, case_id, max_parallel))
            if cur.rowcount != 1:
                return None
            run_id = cur.lastrowid
            c.execute("UPDATE recovery_cases SET run_id=?, producer=COALESCE(?, producer), updated_at=? WHERE id=?",
                      (run_id, producer, now, case_id))
            return run_id

    def set_recovery_run(self, run_id: int, **fields) -> None:
        allowed = {"pid", "session_id"}
        if set(fields) - allowed:
            raise ValueError("pid/session_id only")
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE recovery_runs SET {sets} WHERE id=?", (*fields.values(), run_id))

    def finish_recovery_run(self, run_id: int, status: str, now: float | None = None) -> bool:
        with self._conn() as c:
            return c.execute("UPDATE recovery_runs SET ended_at=?, exit_status=? WHERE id=? AND ended_at IS NULL",
                             (time.time() if now is None else now, status, run_id)).rowcount == 1

    def recovery_run(self, run_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM recovery_runs WHERE id=?", (run_id,)).fetchone()

    def open_recovery_runs(self):
        with self._conn() as c:
            return c.execute("SELECT * FROM recovery_runs WHERE ended_at IS NULL ORDER BY id").fetchall()

    def recovery_runs(self, case_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM recovery_runs WHERE case_id=? ORDER BY id", (case_id,)).fetchall()
