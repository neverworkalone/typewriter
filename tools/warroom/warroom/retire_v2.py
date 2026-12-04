"""One-time V2 transition (#10357 §3·§5): retire the S1/S2/S3 operating history from the War Room DB.

The order is fixed: the Supervisor and TUI are already stopped (this command holds the Supervisor and launch locks for
its whole run) → a restorable SQLite backup → the backup and the targets are verified → one transaction deletes exactly
the retired rows → VACUUM outside it. Nothing is deleted by a name prefix: a row goes only through its retired batch,
run or defect ID, or as an exact S2-only record family. Re-running finds nothing more to delete. Starting V2 afterwards
never starts S4/D1 by itself: a Refinement or Drop line without an unfinished batch is left stopped (`run=0`).

Kept on purpose: the 428 `s3_ok_SSS` completion records (verified byte for byte), every S4/D1/Maintainer row, shared
control and Recovery data, and a retired batch whose history an unresolved defect or an open Maintainer still needs.

    tools/warroom/.local/venv/bin/python -m warroom.retire_v2 --dry-run      # plan and counts only
    tools/warroom/.local/venv/bin/python -m warroom.retire_v2                # backup, delete, VACUUM, report
    tools/warroom/.local/venv/bin/python -m warroom.retire_v2 --clean-files MANIFEST   # after V2 started cleanly

`--db PATH` rehearses on a copy (no locks are taken for a DB other than the operating one).
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Paths

RETIRED_METHODS = ("a", "b", "c", "d", "s2")       # S1 a/b/c/d and S2: every batch of these lines
RETIRED_S3 = ("s3", "all")                         # S3: method='s3' AND batch='all' (S4 shares the line with batch='s4')
TERMINAL_DEFECTS = ("RELEASED", "OVERRIDDEN")
LINE_METHODS = ("s3", "drop")                      # V2 production lines: never started by the transition itself
SHARDS = 428

S3_OK = re.compile(r"s3_ok_\d{3}")
# Exact S2-only records that are not scoped to one batch (completion, layout and per-model wait/poll records).
S2_GLOBAL = re.compile(r"s2_ok_\d{3}_\d{2}_\d{2}|s2_okb_\d{3}_\d{2}|s2_oks_\d{3}|s2_layout_\d{3}")
# Batch-scoped KV families: the first ID is the owning batch. Stage-prefixed families (`ab_`, `c_`, `d_`, `s2_`, `s3_`)
# are shared by name with S4/D1 for `s3_`, so the batch ID, never the prefix, decides.
BATCH_KEYS = [re.compile(p) for p in (
    r"(?:ab|c|d|s2|s3|tw_s2|tw_s3)_[a-z0-9_]*?[a-z]_(?P<b>[1-9]\d*)(?:_\d+)?",
    r"(?:last_poll|last_poll_fixhead|headlag|verified_completion_run|fix_claim|fix_context_sent|fix_context_pending"
    r"|defect_hold|usage_limit_override|no_pr_recovery|last_merge_check|pending|pr_create|cleanup_proof|relation_replay"
    r"|recovery_takeover|maintenance_review_pending)_(?P<b>[1-9]\d*)",
    r"defect_file_(?P<b>[1-9]\d*)(?:_.+)?",
    r"(?:incident_recurrence|incident_envelope|incident_conflict|incident_deferred)_(?P<b>[1-9]\d*)_.+",
    r"incident_recurrence_of_incident:(?P<b>[1-9]\d*):e\d+",
    r"(?:auto_chunk_retry_|tw_b|b)(?P<b>[1-9]\d*):.+",
    r"(?:denial_noted|d_fix)_(?P<b>[1-9]\d*)[_:]\d+",
)]
RUN_KEYS = re.compile(r"s3_orphan_run_(?P<r>[1-9]\d*)")
DEFECT_KEYS = re.compile(r"(?:incident_outcome_(?P<d1>[1-9]\d*)_.+|(?:no_code_approval|defect_release_try|defect_issue_try"
                         r"|defect_recovery|restart_needed|defect_reproof_head|defect_cleanup_wait|verify_evidence_try)"
                         r"_(?P<d2>[1-9]\d*))")
# Per-line control records of a retired line.
LINE_KEYS = ("stop_pin_{model}_{method}", "line:{model}:{method}:prepare", "tw_line:{model}:{method}:prepare")
S2_MODEL_KEYS = ("s2_wait_{model}", "s2_poll_{model}")
# Operating-config keys only S2/S3 used (§4); every other setting is left exactly as written.
CONFIG_TOP = ("stage2_chunk_candidates", "stage2_max_parallel")
CONFIG_ROLES = ("stage2", "stage3")
TABLES = ("batches", "runs", "events", "handled_events", "s2_tasks", "defects", "kv", "lines", "clear_requests",
          "drain_schedules", "recovery_case_batches", "maintenance", "issue_requests", "recovery_cases", "recovery_runs")


class TransitionBlocked(RuntimeError):
    """A retired target is still live (or would be orphaned): resolve it with the existing procedure first."""


@dataclass
class Plan:
    batches: list[int] = field(default_factory=list)       # retired batch IDs deleted
    held: dict[int, str] = field(default_factory=dict)      # retired batch ID -> why it is kept
    runs: list[int] = field(default_factory=list)
    defects: list[int] = field(default_factory=list)
    kv: list[str] = field(default_factory=list)
    lines: list[tuple[str, str]] = field(default_factory=list)          # retired (model, method) rows deleted
    stopped: list[tuple[str, str]] = field(default_factory=list)        # V2 lines whose run flag is cleared
    line_events: int = 0
    orphan_kv: int = 0          # of `kv`: keys whose batch/run/defect row was already gone before this transition

    def summary(self) -> dict:
        return {"batches": len(self.batches), "held_batches": self.held, "runs": len(self.runs),
                "defects": len(self.defects), "kv": len(self.kv), "lines": [f"{m}/{k}" for m, k in self.lines],
                "stopped_lines": [f"{m}/{k}" for m, k in self.stopped], "line_events": self.line_events,
                "orphan_kv": self.orphan_kv}


def _ids(c, sql, args=()) -> list[int]:
    return [row[0] for row in c.execute(sql, args)]


def plan(c: sqlite3.Connection) -> Plan:
    """The exact rows to retire, or TransitionBlocked when a retired target is still live."""
    p = Plan()
    retired = _ids(c, f"SELECT id FROM batches WHERE method IN ({','.join('?' * len(RETIRED_METHODS))}) "
                      "OR (method=? AND batch=?) ORDER BY id", (*RETIRED_METHODS, *RETIRED_S3))
    if not retired:
        retired_set: set[int] = set()
    else:
        retired_set = set(retired)
        live = [(r[0], r[1]) for r in c.execute(
            "SELECT id, state FROM batches WHERE id IN (SELECT value FROM json_each(?)) AND state!='COMPLETE'",
            (json.dumps(retired),))]
        if live:
            raise TransitionBlocked(f"완료되지 않은 은퇴 배치가 있습니다 (먼저 기존 절차로 정리): {live[:10]}")
        busy = _ids(c, "SELECT DISTINCT batch_id FROM runs WHERE ended_at IS NULL AND batch_id IN "
                       "(SELECT value FROM json_each(?))", (json.dumps(retired),))
        busy += _ids(c, "SELECT batch_id FROM clear_requests WHERE batch_id IN (SELECT value FROM json_each(?))",
                     (json.dumps(retired),))
        if busy:
            raise TransitionBlocked(f"실행 중 run 또는 진행 중 Clear가 남은 은퇴 배치: {sorted(set(busy))[:10]}")
    # A defect is kept while it is unresolved, while its Issue's Maintainer is not DONE (the HELD-Maintainer judgment
    # reads its linked defects), or while a kept batch still points at it. Its retired batch is then kept with it.
    open_issues = {row[0] for row in c.execute("SELECT issue_number FROM maintenance WHERE state!='DONE'")}
    kept_batch_defects = {row[0] for row in c.execute("SELECT defect_id FROM batches WHERE defect_id IS NOT NULL")}
    retired_defects, kept_defects = [], []
    for did, bid, state, issue, key in c.execute("SELECT id, batch_id, state, issue_number, event_key FROM defects"):
        s2_verify = bid == 0 and str(key).startswith("verify:")   # an S2 verify defect outside every batch JOIN
        if bid not in retired_set and not s2_verify:
            continue
        if state not in TERMINAL_DEFECTS:
            why = f"미해결 결함 #{did} ({state})"
        elif issue is not None and issue in open_issues:
            why = f"미완료 Maintainer Issue #{issue}의 결함 #{did}"
        else:
            why = ""
        if why:
            kept_defects.append(did)
            if bid in retired_set:
                p.held.setdefault(bid, why)
        else:
            retired_defects.append(did)
    held_s3 = _ids(c, "SELECT id FROM batches WHERE method=? AND batch=? AND id IN (SELECT value FROM json_each(?))",
                   (*RETIRED_S3, json.dumps(sorted(p.held))))
    if held_s3:   # V2 has no S3 Stage to read these rows: resolve them first
        raise TransitionBlocked(f"미해결 결함이 남은 S3 배치: {held_s3} ({[p.held[b] for b in held_s3]})")
    for did in retired_defects:   # a deleted defect that a kept batch still points at stays
        if did in kept_batch_defects:
            kept_defects.append(did)
    p.defects = sorted(set(retired_defects) - set(kept_defects))
    p.batches = [b for b in retired if b not in p.held]
    gone = set(p.batches)
    p.runs = _ids(c, "SELECT id FROM runs WHERE batch_id IN (SELECT value FROM json_each(?)) ORDER BY id",
                  (json.dumps(p.batches),))
    runs, defects = set(p.runs), set(p.defects)

    kept_methods = {row[0] for row in c.execute(
        "SELECT DISTINCT method FROM batches WHERE id NOT IN (SELECT value FROM json_each(?))", (json.dumps(p.batches),))}
    retired_lines = [(m, k) for m, k in c.execute("SELECT model, method FROM lines")
                     if k in RETIRED_METHODS and k not in kept_methods]
    p.lines = retired_lines
    line_keys = {t.format(model=m, method=k) for m, k in retired_lines for t in LINE_KEYS}
    s2_models = {m for m, k in retired_lines if k == "s2"}
    line_keys |= {t.format(model=m) for m in s2_models for t in S2_MODEL_KEYS}
    p.line_events = c.execute(
        "SELECT count(*) FROM events WHERE batch_id IS NULL AND line IN (SELECT value FROM json_each(?))",
        (json.dumps([f"{m}/{k}" for m, k in retired_lines]),)).fetchone()[0]

    # A scoped key goes with its retired owner; one whose owner row was already gone (an orphan) goes too, since no
    # row can ever read it again (IDs are AUTOINCREMENT, never reused).
    kept_batches = set(_ids(c, "SELECT id FROM batches")) - gone
    all_runs, all_defects = set(_ids(c, "SELECT id FROM runs")), set(_ids(c, "SELECT id FROM defects"))
    for (key,) in c.execute("SELECT key FROM kv"):
        if S3_OK.fullmatch(key):
            continue
        if key in line_keys or S2_GLOBAL.fullmatch(key):   # read only by the removed S2 selection, never by a batch
            p.kv.append(key)
        elif m := RUN_KEYS.fullmatch(key):
            if int(m["r"]) in runs or int(m["r"]) not in all_runs:
                p.kv.append(key)
                p.orphan_kv += int(m["r"]) not in all_runs
        elif m := DEFECT_KEYS.fullmatch(key):
            did = int(m["d1"] or m["d2"])
            if did in defects or did not in all_defects:
                p.kv.append(key)
                p.orphan_kv += did not in all_defects
        else:
            owner = next((int(m["b"]) for pattern in BATCH_KEYS if (m := pattern.fullmatch(key))), None)
            if owner is not None and owner not in kept_batches:
                p.kv.append(key)
                p.orphan_kv += owner not in gone

    unfinished = {(r[0], r[1]) for r in c.execute("SELECT producer, method FROM batches WHERE state!='COMPLETE'")}
    p.stopped = [(m, k) for m, k, run in c.execute(
        f"SELECT model, method, run FROM lines WHERE method IN ({','.join('?' * len(LINE_METHODS))})", LINE_METHODS)
        if run and (m, k) not in unfinished]
    return p


def s3_ok(c) -> dict[str, str]:
    return {k: v for k, v in c.execute("SELECT key, value FROM kv WHERE key GLOB 's3_ok_[0-9][0-9][0-9]'")}


def counts(c) -> dict[str, int]:
    names = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES if t in names}


def db_size(db: Path) -> int:
    return sum(p.stat().st_size for p in (db, Path(f"{db}-wal")) if p.exists())


def apply(c: sqlite3.Connection) -> tuple[Plan, dict]:
    """Delete exactly the planned rows in one transaction (re-planned under the write lock); returns the plan, manifest."""
    before_ok = s3_ok(c)
    c.execute("BEGIN IMMEDIATE")
    try:
        p = plan(c)
        manifest = owned_files(c, p)
        b, r, d = json.dumps(p.batches), json.dumps(p.runs), json.dumps(p.defects)
        each = "(SELECT value FROM json_each(?))"
        for sql, arg in (
                (f"DELETE FROM runs WHERE id IN {each}", r),
                (f"DELETE FROM events WHERE batch_id IN {each}", b),
                (f"DELETE FROM handled_events WHERE batch_id IN {each}", b),
                (f"DELETE FROM s2_tasks WHERE batch_id IN {each}", b),
                (f"DELETE FROM drain_schedules WHERE batch_id IN {each}", b),
                (f"DELETE FROM recovery_case_batches WHERE batch_id IN {each}", b),
                (f"DELETE FROM defects WHERE id IN {each}", d),
                (f"DELETE FROM kv WHERE key IN {each}", json.dumps(p.kv)),
                (f"DELETE FROM batches WHERE id IN {each}", b)):
            c.execute(sql, (arg,))
        lines = json.dumps([f"{m}/{k}" for m, k in p.lines])
        c.execute(f"DELETE FROM events WHERE batch_id IS NULL AND line IN {each}", (lines,))
        c.execute(f"DELETE FROM drain_schedules WHERE batch_id IS NULL AND model || '/' || method IN {each}", (lines,))
        c.execute(f"DELETE FROM lines WHERE model || '/' || method IN {each}", (lines,))
        for model, method in p.stopped:
            c.execute("UPDATE lines SET run=0, updated_at=? WHERE model=? AND method=?", (time.time(), model, method))
        if s3_ok(c) != before_ok:
            raise TransitionBlocked("s3_ok 완료 키가 바뀌었습니다: 전환을 되돌립니다")
        leftover = c.execute("SELECT count(*) FROM batches WHERE method=? AND batch=?", RETIRED_S3).fetchone()[0]
        if leftover:
            raise TransitionBlocked(f"S3 배치 {leftover}개가 남았습니다: 전환을 되돌립니다")
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    return p, manifest


def owned_files(c, p: Plan) -> dict:
    """Log/exit files and worktrees owned exactly by the retired batches/runs (never one a kept batch still uses)."""
    b, r = json.dumps(p.batches), json.dumps(p.runs)
    files = set()
    for row in c.execute("SELECT log_file, exit_file FROM runs WHERE id IN (SELECT value FROM json_each(?))", (r,)):
        files.update(x for x in row if x)
    for row in c.execute("SELECT log_file, exit_file FROM batches WHERE id IN (SELECT value FROM json_each(?))", (b,)):
        files.update(x for x in row if x)
    kept = {row[0] for row in c.execute("SELECT worktree FROM batches WHERE id NOT IN (SELECT value FROM json_each(?))", (b,))}
    trees = {row[0] for row in c.execute("SELECT worktree FROM batches WHERE id IN (SELECT value FROM json_each(?))", (b,))}
    return {"files": sorted(files), "worktrees": sorted(trees - kept)}


def backup(db: Path, dest: Path) -> Path:
    """A restorable copy through the SQLite backup API, verified by integrity_check and identical row counts."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(db)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
            if out.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise TransitionBlocked(f"백업 무결성 검사 실패: {dest}")
            if counts(out) != counts(src) or s3_ok(out) != s3_ok(src):
                raise TransitionBlocked(f"백업 행 수가 원본과 다릅니다: {dest}")
        finally:
            out.close()
    finally:
        src.close()
    return dest


def clean_config(path: Path) -> list[str]:
    """Remove only the S2/S3 settings from the operating config (a `.pre-v2` copy is kept); returns the removed paths."""
    if not path.exists():
        return []
    raw = json.loads(path.read_text("utf-8"))
    gone = [k for k in CONFIG_TOP if raw.pop(k, None) is not None]
    assign = raw.get("assignments")
    if isinstance(assign, dict):
        gone += [f"assignments.{role}" for role in CONFIG_ROLES if assign.pop(role, None) is not None]
    if gone:
        shutil.copy2(path, path.with_name(path.name + ".pre-v2"))
        path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", "utf-8")
    return gone


def clean_files(manifest: Path, paths: Paths) -> dict:
    """After V2 started cleanly: remove the manifest's files and leftover worktrees, only inside War Room's own state."""
    data = json.loads(manifest.read_text("utf-8"))
    local = paths.local.resolve()
    removed, skipped = [], []
    for name in data["files"]:
        f = Path(name)
        if not f.resolve().is_relative_to(local):
            skipped.append(name)
        elif f.exists():
            f.unlink()
            removed.append(name)
    for name in data["worktrees"]:
        wt = Path(name)
        if not wt.resolve().is_relative_to(paths.worktrees.resolve()) or not wt.exists():
            continue
        listed = subprocess.run(["git", "-C", str(paths.repo_root), "worktree", "list", "--porcelain"],
                                capture_output=True, text=True, check=True).stdout
        if f"worktree {wt.resolve()}" in listed.splitlines():
            subprocess.run(["git", "-C", str(paths.repo_root), "worktree", "remove", "--force", str(wt)], check=True)
        else:
            shutil.rmtree(wt)
        removed.append(name)
    return {"removed": len(removed), "skipped_outside_state": skipped}


def _locks(paths: Paths, db: Path):
    """The Supervisor and launch locks, held for the whole run, so no Supervisor (or TUI launcher) can start meanwhile."""
    if db.resolve() != paths.db.resolve():
        return []
    from .supervisor import acquire_lock
    held = []
    for lock in (paths.local / "supervisor-launch.lock", paths.lock):
        f = acquire_lock(lock)
        if f is None:
            for h in held:
                h.close()
            raise TransitionBlocked("Supervisor 또는 TUI 기동기가 실행 중입니다: 정상 종료 후 다시 실행하세요")
        held.append(f)
    tui = subprocess.run(["tmux", "has-session", "-t", "=warroom"], capture_output=True) if shutil.which("tmux") else None
    if tui is not None and tui.returncode == 0:
        for h in held:
            h.close()
        raise TransitionBlocked("TUI tmux 세션(warroom)이 열려 있습니다: TUI를 종료한 뒤 다시 실행하세요")
    return held


def run(db: Path, paths: Paths, *, dry_run: bool, backup_dir: Path, config: Path | None) -> dict:
    report: dict = {"db": str(db), "size_before": db_size(db)}
    if dry_run:
        c = sqlite3.connect(db)
        try:
            c.execute("PRAGMA query_only=ON")   # a WAL database cannot open `mode=ro` without its -shm: never write instead
            report.update(counts_before=counts(c), plan=plan(c).summary(), s3_ok=len(s3_ok(c)))
        finally:
            c.close()
        return report
    held = _locks(paths, db)
    try:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        report["backup"] = str(backup(db, backup_dir / f"warroom-pre-v2-{stamp}.db"))
        c = sqlite3.connect(db, isolation_level=None)
        try:
            report["counts_before"] = counts(c)
            ok = s3_ok(c)
            if len(ok) != SHARDS:
                raise TransitionBlocked(f"s3_ok 완료 키가 {len(ok)}개입니다 ({SHARDS}개 필요): 전환하지 않습니다")
            p, manifest = apply(c)
            c.execute("VACUUM")
            report.update(plan=p.summary(), counts_after=counts(c), s3_ok=len(s3_ok(c)))
        finally:
            c.close()
        out = backup_dir / f"warroom-v2-files-{stamp}.json"
        out.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), "utf-8")
        report["file_manifest"] = str(out)
        report["config_removed"] = clean_config(config) if config else []
    finally:
        for h in held:
            h.close()
    report["size_after"] = db_size(db)
    return report


def main(argv=None) -> int:
    paths = Paths()
    ap = argparse.ArgumentParser(prog="warroom.retire_v2", description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, default=paths.db)
    ap.add_argument("--backup-dir", type=Path, default=paths.local / "backups")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--clean-files", type=Path, metavar="MANIFEST")
    args = ap.parse_args(argv)
    try:
        if args.clean_files:
            result = clean_files(args.clean_files, paths)
        else:
            operating = args.db.resolve() == paths.db.resolve()
            result = run(args.db, paths, dry_run=args.dry_run, backup_dir=args.backup_dir,
                         config=paths.local / "config.json" if operating else None)
    except TransitionBlocked as e:
        print(f"전환 중단: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
