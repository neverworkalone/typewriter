"""Parallel refinement chunk judgment (Issue #3149, PR 2): dynamic chunk-task scheduler with a single-writer save.

A *new* shard (`s3_mode_<batch>` = "parallel") judges its prepared Stage CLI chunks as independent answer-only
sessions, up to the shard's fixed cap (`refine_max_parallel` when its plan began) at once. The batch stays PRODUCING with `run_kind="s3_parallel"` and `pid=None`;
the real executions are task runs (`runs.task`, `s2_tasks`). Each tick, in this fixed order:

1. apply a Maintainer release (invalidated tasks) and restore tasks whose chunk the checkpoint already holds,
2. re-attach open runs that lost their task link, then follow RUNNING tasks to their end and preserve each answer
   (`.warroom-scratch/s3-tasks/NNN/decisions.txt`),
3. save preserved answers one at a time with `save-chunk --chunk NNN --expect-view-sha256` (the Supervisor is the only
   writer; completion order never changes the final data),
4. a FAILED task blocks every new assignment (running ones are still followed and saved), then halts to ERROR,
5. once every chunk is SAVED and the checkpoint is complete, persist `closed` and hand over to the existing finalize,
6. fill free slots (`cap - slots in use`, a slot being free only when its run's end is confirmed). The cap is recorded
   in the shard's parallel baseline when its plan begins, so a config reload or Supervisor restart changes only the
   plan of the NEXT new shard.

Task states: PENDING, RUNNING, RESPONDED (answer preserved, save pending), SAVED, FAILED. A refinement shard has no same-session
correction loop: a missing answer gets exactly one new session; a strict save rejection never calls the AI again.

Record-bound Policy Skip (#10047, a spec with `refusal_records`, i.e. Stage 4): a provider prompt refusal of a chunk
whose launched view is proven unchanged binds to that view's Canonical records. The chunk task becomes SPLIT and each
of its records becomes one record task (`NNN-<record_id>`, chunk_id `NNN`) that runs exactly once on the record view
(same slots and cap). A record answer is RESPONDED, a record refusal is POLICY; anything else — no judgment, any failure,
a lost run, a changed view — is HELD, never retried. When every record is settled, the chunk answer is composed (record
bodies, then `P <refused records>`; all `none` -> `none`), the Policy Skip request is persisted through the existing
Issue path, the record tasks become MERGED and the chunk is saved by the ordinary single writer. A single-record chunk
is already bound: its record is POLICY without a new run. A HELD chunk (or a refusal that cannot be bound) stays
incomplete without blocking other chunks; once nothing else can progress the shard stops (ERROR) with an owner report
and is never finalized.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import prompts, refine, taskruns
from .gitops import GitError, GitTransient
from .launch_gate import LaunchDenied, task_launch_scope
from .github import GhTransient
from .refine import RefineError
from .store import REFINE_METHODS

RUN_KIND = "s3_parallel"
RUN_RECORD_KIND = "s3_chunk_new"
TRANSIENT = (GhTransient, GitTransient)
_ERRORS = (GitError, RefineError, OSError, ValueError, KeyError, TypeError)
HARD = ("auth", "usage_limit", "free_quota", "effort", "fast_unavailable")
MAX_SAVE_FAILURES = 2
MAX_CORRECTIONS = 1
RECORD_DONE = ("RESPONDED", "POLICY", "MERGED")


def is_record(row) -> bool:
    """A record task of a refused chunk (#10047); a chunk task's id is its chunk id."""
    return row["task"] != row["chunk_id"]


def record_of(row) -> str | None:
    return row["task"][len(row["chunk_id"]) + 1:] if is_record(row) else None


def record_task(chunk: str, record: str) -> str:
    return f"{chunk}-{record}"


def is_parallel(store, b) -> bool:
    return b["method"] in REFINE_METHODS and store.get(refine.mode_key(b["id"])) == refine.PARALLEL


def plan_state(store, b) -> str | None:
    return store.get(refine.plan_key(b["id"])) if is_parallel(store, b) else None


def _data(row) -> dict:
    try:
        data = json.loads(row["data"] or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def complete_response(answer, task: str) -> str | None:
    """The answer when it has the exact chunk header AND a body; None for no answer, no header or a header only.

    The serial normalizer turns a header-only answer into `none` (kept for the serial path); a parallel task never
    does: only an explicit `chunk NNN` + `none` is Keep-all."""
    if not isinstance(answer, str):
        return None
    lines = [line.strip() for line in answer.strip().splitlines() if line.strip()]
    return answer if len(lines) >= 2 and lines[0] == f"chunk {task}" else None


class _Round:
    """The remote/PR/preflight lookups of ONE processing round, made lazily once (a plain wait tick never asks)."""

    def __init__(self, s3p, b):
        self.s3p, self.b = s3p, b
        self._remote = self._pr = self._preflight = self._unset = object()
        self.boundary = None
        self.run = None   # the RunSpec proven by `preflight()`

    def remote(self):
        if self._remote is self._unset:
            self._remote = self.s3p.sup.git.remote_head(self.b["branch"])
        return self._remote

    def pr(self):
        if self._pr is self._unset:
            self._pr = self.s3p.sup._find_recovery_pr(self.b)
        return self._pr

    def preflight(self):
        """Resolve this round's RunSpec once and prove exactly it; every task launched in the round spawns `self.run`."""
        if self._preflight is self._unset:
            self.run, self._preflight = self.s3p.sup.batch_run(self.b)
        return self._preflight


class ParallelStage3:
    def __init__(self, sup):
        self.sup = sup

    # ---- accessors -----------------------------------------------------------------------------------------------
    @property
    def store(self):
        return self.sup.store

    @property
    def cfg(self):
        return self.sup.cfg

    def _wt(self, b) -> Path:
        return Path(b["worktree"])

    def _adapter(self, b):
        return self.sup._adapter(b["producer"])

    def _env(self, b) -> dict:
        return self.sup._launch_env(b, RUN_RECORD_KIND, self.sup._agent_env())

    def _set(self, b, task: str, data: dict | None = None, **fields) -> None:
        if data is not None:
            fields["data"] = json.dumps(data, ensure_ascii=False, sort_keys=True)
        self.store.update_task(b["id"], task, **fields)

    def _decisions(self, b, task: str) -> Path:
        return self._wt(b) / refine.task_path(task, "decisions.txt")

    def _baseline(self, b) -> dict | None:
        try:
            value = json.loads(self.store.get(refine.parallel_start_key(b["id"])) or "null")
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def cap(self, b) -> int:
        """This shard's concurrent-session cap, fixed in its parallel baseline: recorded when the plan begins; a shard
        planned before #9934 records the effective `refine_max_parallel` once, the first time it is read here."""
        key = refine.parallel_start_key(b["id"])
        base = self._baseline(b)
        cap = base.get("cap") if base is not None else None
        if type(cap) is int and cap >= 1:
            return cap
        cap = self.cfg["refine_max_parallel"]
        if base is not None:
            self.store.set(key, json.dumps({**base, "cap": cap}, sort_keys=True))
            self.store.log(b["id"], f"진행 중 샤드의 병렬 상한을 현재 설정값 {cap}으로 고정했습니다")
        return cap

    def workers_alive(self, b) -> bool:
        return taskruns.workers_alive(self.store, self._adapter(b), b["id"])

    def stop_workers(self, b, acknowledge: bool = False) -> bool:
        """Ask every live task process to stop; True once all are confirmed gone and their runs closed.

        A run that had exited 0 keeps its status so the next poll still reads its answer. Any other stopped run returns
        its task to PENDING (a new session); preserved answers, budgets and SAVED tasks are untouched. Only the
        operator's own Stop (`acknowledge`) acknowledges FAILED tasks."""
        if acknowledge:
            for row in self.store.task_rows(b["id"]):
                data = _data(row)
                if row["state"] == "FAILED" and not data.get("ack"):
                    self._set(b, row["task"], data | {"ack": True})

        def returned(run):
            row = self.store.task_row(b["id"], run["task"])
            if row is not None and row["state"] == "RUNNING" and row["run_id"] == run["id"]:
                self._set(b, row["task"], _data(row), state="PENDING", run_id=None, session_id=None)
        return taskruns.stop_open_runs(self.store, self._adapter(b), b["id"], returned)

    # ---- shard start ----------------------------------------------------------------------------------------------
    def begin(self, b) -> None:
        """Own worktree -> parallel Git baseline (once) -> prepare (once) -> register tasks. Every step is idempotent."""
        wt = self._wt(b)
        try:
            if self.sup.git.registered(wt) != b["branch"]:
                return self.sup._fail(b, "ERROR", f"worktree가 있지만 소유 확인 불가: {wt}")
            head, remote = self.sup.git.head(wt), self.sup.git.remote_head(b["branch"])
            env = self._env(b)
            state = refine.ops(b).checkpoint(wt, b["shard"])
            if state is None:
                state = refine.ops(b).prepare(self.sup.runner, env, wt, b["shard"])
        except TRANSIENT:
            raise
        except _ERRORS as error:
            return self.sup._fail(b, "ERROR", f"{refine.spec_for(b).label} 병렬 청크 계획 준비 실패: {error}. worktree를 보존합니다.")
        if self.store.get(refine.parallel_start_key(b["id"])) is None:   # not the serial s3_run_start baseline
            self.store.set(refine.parallel_start_key(b["id"]), json.dumps(
                {"branch": b["branch"], "worktree": str(b["worktree"]), "head": head, "remote_head": remote,
                 "invalidated": [], "cap": self.cfg["refine_max_parallel"]}, sort_keys=True))
        total = state["chunk_total"]
        self.store.add_tasks(b["id"], [(f"{n:03d}", f"{n:03d}") for n in range(1, total + 1)])
        self.store.update(b["id"], state="PRODUCING", run_kind=RUN_KIND, pid=None, session_id=None, retries=0,
                          retry_after=None, error=None, progress_kind="chunks", progress_done=len(state["completed_chunks"]),
                          progress_total=total)
        if total == 0:
            self.store.set(refine.plan_key(b["id"]), "closed")
            return self.continue_after_close(self.store.batch(b["id"]))
        self.store.set(refine.plan_key(b["id"]), "open")
        self.store.log(b["id"], f"{refine.spec_for(b).label} 병렬 청크 계획: {total}개 청크 · 동시 상한 {self.cap(b)}")
        self.poll(self.store.batch(b["id"]))

    # ---- one scheduling tick ----------------------------------------------------------------------------------------
    def poll(self, b) -> None:
        try:
            self._poll(b)
        except TRANSIENT as error:
            self.sup._transient_wait(f"b{b['id']}:s3_parallel", error, b["id"])

    def _poll(self, b) -> None:
        self.sup.maint.adopt_released_baseline(b)   # a crash between a Maintainer release and its baseline write
        b = self.store.batch(b["id"])
        self.sup._record_progress(b)
        if self.store.get(refine.plan_key(b["id"])) == "closed":
            return self.continue_after_close(b)
        try:
            state = refine.ops(b).checkpoint(self._wt(b), b["shard"])
        except RefineError as error:
            return self.sup._fail(b, "ERROR", f"{error}. worktree를 보존합니다.")
        if state is None:
            return self.begin(b)
        if state["chunk_total"] == 0:   # a restart between the batch update and the plan write of a zero-chunk shard
            self.store.set(refine.plan_key(b["id"]), "closed")
            return self.continue_after_close(b)
        self.store.add_tasks(b["id"], [(f"{n:03d}", f"{n:03d}") for n in range(1, state["chunk_total"] + 1)])
        round_ = _Round(self, b)
        self._restore_saved(b, state)
        self._apply_invalidated(b, state)
        self._adopt(b)
        self._reset_acknowledged_failures(b, round_)
        for row in self.store.task_rows(b["id"]):
            if row["state"] == "RUNNING":
                self._poll_task(b, row, round_)
        if refine.spec_for(b).refusal_records:
            self._settle_splits(b)
        for row in self.store.task_rows(b["id"]):
            if row["state"] == "RESPONDED" and not is_record(row):
                if self._halted_by_boundary(b, round_):
                    break
                self._save_task(b, self.store.task_row(b["id"], row["task"]), round_)
                self._refill_after_save(b, round_)   # a freed slot starts now, not after every other save
        b = self.store.batch(b["id"])
        if b["state"] != "PRODUCING":
            return
        rows = {r["task"]: r for r in self.store.task_rows(b["id"])}
        failed = [r for r in rows.values() if r["state"] == "FAILED"]
        if failed:   # before any slot is refilled: nothing new starts, running tasks are still followed and saved
            # A record task's RESPONDED answer waits for its chunk's composition, not for a save (#10047).
            if not any(r["state"] == "RUNNING" or (r["state"] == "RESPONDED" and not is_record(r)) for r in rows.values()) \
                    and not taskruns.open_runs(self.store, b["id"]):
                return self._halt(b, failed)
            return
        if self._all_saved(b, rows):
            return self._finish(b)
        if self._only_held_left(b, rows):
            return self._halt_held(b, rows)
        self._fill_slots(b, rows, round_)

    def _refill_after_save(self, b, round_: _Round) -> None:
        """Each save-chunk takes seconds and several answers often arrive in one tick: start a pending task in the slot
        a save just freed instead of after the whole save loop. The same gates as the end of the tick apply."""
        b = self.store.batch(b["id"])
        if b["state"] != "PRODUCING":
            return
        rows = {r["task"]: r for r in self.store.task_rows(b["id"])}
        if any(r["state"] == "FAILED" for r in rows.values()):
            return
        self._fill_slots(b, rows, round_)

    def _all_saved(self, b, rows) -> bool:
        chunks = [task for task, r in rows.items() if not is_record(r)]
        if (not chunks or any(r["state"] != ("MERGED" if is_record(r) else "SAVED") for r in rows.values())
                or taskruns.open_runs(self.store, b["id"])):
            return False
        try:
            state = refine.ops(b).checkpoint(self._wt(b), b["shard"])
        except RefineError:
            return False
        return state is not None and sorted(state["completed_chunks"]) == sorted(chunks)

    # ---- Git boundary ---------------------------------------------------------------------------------------------------
    def _halted_by_boundary(self, b, round_: _Round) -> bool:
        problem = self._boundary_problem(b, round_)
        if problem:
            self.sup._fail(b, "ERROR", problem)
            return True
        return False

    def boundary_problem(self, b, base: dict) -> str | None:
        """The same checks as a pure query against a proposed baseline (a merged fix not released yet)."""
        return self._boundary_problem(b, _Round(self, b), base)

    def _boundary_problem(self, b, round_: _Round, base: dict | None = None) -> str | None:
        """Cheap local ownership checks every time; remote ref and PR lookups once per processing round."""
        base = self._baseline(b) if base is None else base
        try:
            if base is None or base.get("branch") != b["branch"] or base.get("worktree") != str(b["worktree"]):
                return f"{self.sup._stage(b)} 병렬 Git 경계 기준이 없거나 다른 실행을 가리킵니다. worktree를 보존합니다."
            wt = self._wt(b)
            if self.sup.git.registered(wt) != b["branch"]:
                return f"{self.sup._stage(b)} 병렬 worktree가 소유 브랜치 {b['branch']}에 있지 않습니다. 후속 실행을 중단합니다."
            head = self.sup.git.head(wt)
            if head != base.get("head"):
                return f"{self.sup._stage(b)} 병렬 실행 중 소유 HEAD가 변경됐습니다 ({base.get('head')} / {head}). 후속 실행을 중단합니다."
            tracked = [line for line in self.sup.git.dirty(wt).splitlines() if line and not line.startswith("??")]
            if tracked:
                return f"{self.sup._stage(b)} 병렬 실행 중 추적 파일이 수정됐습니다. 후속 실행을 중단하고 보존합니다."
            if round_.remote() != base.get("remote_head"):
                return (f"{self.sup._stage(b)} 병렬 실행 중 원격 브랜치 {b['branch']}가 변경됐습니다 "
                        f"({base.get('remote_head')} / {round_.remote()}). 후속 실행을 중단합니다.")
            info = round_.pr()
            if info is not None:
                return f"병렬 {self.sup._stage(b)} 실행 중 소유 브랜치에 예상하지 않은 PR #{info['number']}이 있습니다. PR과 worktree를 보존합니다."
        except TRANSIENT:
            raise
        except Exception as error:   # RecoveryBlocked, GitError, ...
            return f"{self.sup._stage(b)} 병렬 Git/PR 경계를 확인하지 못했습니다: {error}. worktree를 보존합니다."
        return None

    # ---- Maintainer release, saved-chunk restore, orphan runs ------------------------------------------------------------
    def _restore_saved(self, b, state) -> None:
        """A chunk the checkpoint already holds whose task is not SAVED (a crash between save and the task update):
        confirm it with the preserved answer (`already_saved`) and mark SAVED. The AI is never called."""
        done = set(state["completed_chunks"])
        busy = {r["task"] for r in taskruns.open_runs(self.store, b["id"])}
        for row in self.store.task_rows(b["id"]):
            task = row["task"]
            if is_record(row) or row["state"] == "SAVED" or task not in done or task in busy:
                continue
            data = _data(row)
            rel = refine.task_path(task, "decisions.txt")
            if not (self._wt(b) / rel).exists() or not row["view_sha256"]:
                self._task_failed(b, row, data, f"[{task}] checkpoint에는 완료됐지만 보존된 응답 또는 view 증거가 없어 SAVED로 복원할 수 없습니다",
                                  "ownership")
                continue
            try:
                result = refine.ops(b).save_chunk_by_number(self.sup.runner, self._env(b), self._wt(b), b["shard"], task, rel,
                                                     row["view_sha256"])
            except RefineError as error:
                self._task_failed(b, row, data, f"[{task}] 완료 청크의 저장 응답을 확인하지 못했습니다: {error}", "ownership")
                continue
            if result.get("already_saved") is not True:
                self._task_failed(b, row, data, f"[{task}] 완료 청크의 응답 확인이 already_saved가 아닙니다", "ownership")
                continue
            self._set(b, task, data, state="SAVED")
            self.store.log(b["id"], f"[{task}] checkpoint 완료 청크를 보존된 응답으로 확인해 SAVED로 복원했습니다 (AI 호출 없음)")

    def _apply_invalidated(self, b, state) -> None:
        """Tasks whose pending view the Maintainer's integration changed: keep the old answer aside, re-run fresh."""
        base = self._baseline(b)
        pending = (base or {}).get("invalidated") or []
        if not pending:
            return
        done = set(state["completed_chunks"])
        busy = {r["task"] for r in taskruns.open_runs(self.store, b["id"])}
        remaining = []
        for task in pending:
            row = self.store.task_row(b["id"], task)
            if row is None or row["state"] == "SAVED" or task in done:
                continue
            if task in busy:
                remaining.append(task)
                continue
            data = _data(row)
            if row["state"] in ("SPLIT", "HELD") or data.get("split"):
                # #10047: a refused chunk is never submitted again, also not with a new view: the owner decides.
                self._held(b, row, data, f"[{task}] 정책 거부 청크의 view가 승인된 통합으로 바뀌었습니다. 재제출하지 않고 보류합니다")
                continue
            old = row["view_sha256"] or "none"
            answer = self._decisions(b, task)
            if answer.exists():
                answer.replace(answer.with_name(f"superseded-{old}.txt"))
            data.setdefault("superseded", []).append({"view_sha256": old, "run_id": row["run_id"]})
            for key in ("response", "save_failures", "failure_kind", "error", "ack", "correction", "partial", "resumed"):
                data.pop(key, None)   # `correction` named Senses of the old view
            self._set(b, task, data, state="PENDING", run_id=None, session_id=None, view_sha256=None)
            self.store.log(b["id"], f"[{task}] 승인된 통합으로 view가 바뀌어 이전 응답을 superseded로 보존하고 새 세션으로 다시 판정합니다", "warn")
        base["invalidated"] = remaining
        self.store.set(refine.parallel_start_key(b["id"]), json.dumps(base, sort_keys=True))

    def _adopt(self, b) -> None:
        """An open run whose task link was not written (crash right after the run was recorded) is re-attached; a run
        whose owner is unclear keeps its slot and is only preserved."""
        for run in taskruns.open_runs(self.store, b["id"]):
            row = self.store.task_row(b["id"], run["task"])
            if row is not None and row["state"] == "RUNNING" and row["run_id"] == run["id"]:
                continue
            if row is not None and row["state"] == "PENDING" and row["run_id"] is None and row["view_sha256"]:
                self._set(b, row["task"], _data(row), state="RUNNING", run_id=run["id"], session_id=run["session_id"],
                          attempts=row["attempts"] + 1)
                self.store.log(b["id"], f"[{row['task']}] task 링크가 없던 실행 중 run을 다시 연결했습니다")
            else:
                key = f"s3_orphan_run_{run['id']}"
                if self.store.get(key) is None:
                    self.store.set(key, "1")
                    self.store.log(b["id"], f"run #{run['id']}의 task 소유가 불명확해 슬롯을 점유한 채 보존·차단합니다", "warn")

    # ---- task run results -------------------------------------------------------------------------------------------------
    def _poll_task(self, b, row, round_: _Round) -> None:
        ad, task = self._adapter(b), row["task"]
        run = self.store.run(row["run_id"]) if row["run_id"] is not None else None
        data = _data(row)
        if run is None:
            return self._task_failed(b, row, data, f"[{task}] task 실행 기록(run)이 없습니다", "ownership")
        log = Path(run["log_file"])
        seen = taskruns.observe_run(self.store, ad, run, row["session_id"])
        if seen[0] == "wait":
            if seen[1] and seen[1] != row["session_id"]:
                self._set(b, task, session_id=seen[1])
            return
        if seen[0] == "problem":
            return self._task_failed(b, row, data, f"[{task}] {seen[1]}", "hard")
        code, run = seen[1], seen[2]
        if run["session_id"] and run["session_id"] != row["session_id"]:
            self._set(b, task, session_id=run["session_id"])
            row = self.store.task_row(b["id"], task)
        if code is None:
            return self._task_failed(b, row, data, f"[{task}] AI 프로세스가 종료 상태 기록 없이 사라졌습니다. 응답·세션을 보존합니다.", "run_failed")
        if code != 0:
            return self._run_failed(b, row, data, run, code)
        sid = row["session_id"] or ad.session_id(log)
        recorded = taskruns.recorded_spec(run)
        problem = ad.completion_problem(log, recorded, sid, b["worktree"], self.sup.env)
        if problem and not ad.completion_incomplete(log, recorded, sid, b["worktree"], self.sup.env):
            return self._task_failed(b, row, data, f"[{task}] {problem[1]}", "hard")
        self._accept_answer(b, row, data, run)

    def _run_failed(self, b, row, data, run, code: int) -> None:
        task = row["task"]
        cls = self.sup._classify_run(b["producer"], run["log_file"])
        self.store.log(b["id"], f"[{task}] AI 종료 코드 {code}, 분류={cls}", "warn")
        hard = cls in HARD
        # Stage 4 keeps editorial Skip and a refusal apart (#9928) and binds a refusal to records instead (#10047).
        if data.get("partial"):   # a record split would re-judge the settled Senses: a refused part is only held
            if not hard and self._adapter(b).confirmed_prompt_refusal(Path(run["log_file"])):
                return self._held(b, row, data, f"[{task}] 부분 복구 입력이 정책 거부됐습니다. 보존 판정을 두고 보류합니다")
        elif not hard and refine.spec_for(b).refusal_records and self._policy_refusal_records(b, row, data, run):
            return
        if not hard:   # a complete current answer with a proven run identity survives an ordinary non-zero exit
            ad, log = self._adapter(b), Path(run["log_file"])
            sid = run["session_id"] or ad.session_id(log)
            if complete_response(ad.final_answer(log), task) is not None \
                    and ad.output_identity_problem(log, taskruns.recorded_spec(run), sid, b["worktree"], self.sup.env) is None:
                self.store.log(b["id"], f"[{task}] 비정상 종료지만 현재 청크의 완전한 응답과 실행 identity를 확인해 저장 경로로 진행합니다", "warn")
                return self._accept_answer(b, row, data, run)
        if data.get("resumed") and not hard and cls not in ("rate_limit", "network"):
            data["partial"]["session_id"] = None
            data["resumed"] = False
            self._set(b, task, data, state="PENDING", run_id=None, session_id=None)
            return self.store.log(b["id"], f"[{task}] 세션 resume 실패 — 미해결 부분만 새 세션으로 판정합니다", "warn")
        if is_record(row):   # one record run only (#10047): no transient retry, no PAUSED relaunch
            return self._held(b, row, data, f"[{task}] record 실행이 판정 없이 종료됐습니다(코드 {code}, {cls}). 재실행하지 않고 보류합니다")
        if hard:
            message = (self.sup._fast_unavailable_message(run["log_file"]) if cls == "fast_unavailable" else
                       {"usage_limit": "CLI 사용량 한도에 도달했습니다 — 자동 전환·재시도 없이 중지합니다. 한도 해제 후 Retry.",
                        "free_quota": "무료 한도 소진이 확인되었습니다 — 자동 모델 전환 없이 중지합니다."}.get(
                           cls, f"AI 실행이 {cls}로 실패했습니다 — 자동 전환·재시도 없이 중지합니다."))
            if cls == "usage_limit":
                data["pause"] = True   # a plan limit is not a defect: PAUSED for the owner's Retry, never a Maintainer incident
            return self._task_failed(b, row, data, f"[{task}] {message}", "hard")
        if cls not in ("rate_limit", "network"):
            return self._task_failed(b, row, data, f"[{task}] AI 실행 실패(코드 {code}, {cls}) — 자동 재시도 없이 보존합니다.", "run_failed")
        retries = data.get("transient_retries", 0)
        if retries < self.cfg["rate_limit_retries"]:   # this task's own transient budget
            data["transient_retries"] = retries + 1
            data["retry_after"] = self.sup.clock() + self.sup._transient_gap(retries + 1)
            self._set(b, task, data, state="PENDING", run_id=None, session_id=None)
            return self.store.log(b["id"], f"[{task}] 일시 실패 — 이 task만 {retries + 1}번째 재시도 예약", "warn")
        self._task_failed(b, row, data, f"[{task}] AI 실행 실패(코드 {code}, {cls}) 재시도 한도 초과", "transient")


    # ---- record-bound Policy Skip (#10047) --------------------------------------------------------------------------------
    def _held(self, b, row, data, message: str) -> None:
        """Keep a task incomplete without blocking other chunks; its answer files and data stay as they are."""
        data["error"] = message
        self._set(b, row["task"], data, state="HELD")
        self.store.log(b["id"], message, "warn")

    def _policy_refusal_records(self, b, row, data, run) -> bool:
        """An exact provider refusal of this task's prompt, bound to the Canonical records of its proven launch view.
        A record task becomes POLICY; a chunk task becomes SPLIT into one-time record tasks (a single record is POLICY at
        once). A refusal whose launch view cannot be proven holds the task. True when handled."""
        task, ad = row["task"], self._adapter(b)
        log = Path(run["log_file"])
        reason = ad.confirmed_prompt_refusal(log)
        if not reason:
            return False
        sid = run["session_id"] or row["session_id"] or ad.session_id(log)
        if problem := ad.output_identity_problem(log, taskruns.recorded_spec(run), sid, b["worktree"], self.sup.env):
            self._task_failed(b, row, data, f"[{task}] 정책 거부 실행의 소유권/핀 확인 실패: {problem[1]}", "ownership")
            return True
        chunk, record = row["chunk_id"], record_of(row)
        try:
            view, _prompt, sha, completed = refine.ops(b).read_chunk_by_number(self.sup.runner, self._env(b), self._wt(b),
                                                                               b["shard"], chunk, record)
        except RefineError as error:
            self._held(b, row, data, f"[{task}] 정책 거부 view를 확인하지 못해 거부 범위를 record에 결속할 수 없습니다: {error}")
            return True
        records = list(dict.fromkeys(sense.get("record_id") for sense in view.get("senses") or []))
        if completed or sha != row["view_sha256"] or not records or not all(isinstance(r, str) for r in records):
            self._held(b, row, data, f"[{task}] 정책 거부 청크가 이미 저장됐거나 실행 뒤 view가 바뀌어 거부 범위를 record에 결속할 수 없습니다")
            return True
        if record is not None:
            data.pop("error", None)
            data["policy"] = {"reason": reason, "run_id": run["id"]}
            self._set(b, task, data, state="POLICY")
            self.store.log(b["id"], f"[{task}] record 실행도 정책 거부: 이 record만 Policy Skip으로 확정합니다", "warn")
            return True
        data.pop("failure_kind", None)
        data["split"] = {"records": records, "reason": reason, "run_id": run["id"]}
        self._set(b, task, data, state="SPLIT")
        self.store.log(b["id"], f"[{task}] 정책 거부: " + ("record 1개 청크라 거부 범위가 그 record로 확정됩니다" if len(records) == 1
                                                     else f"{len(records)}개 record를 각각 1회 독립 실행합니다"), "warn")
        self._ensure_split(b, self.store.task_row(b["id"], task))
        return True

    def _ensure_split(self, b, parent) -> list:
        """The record task rows of a SPLIT chunk (idempotent; a restart right after SPLIT re-creates them)."""
        chunk, split = parent["task"], _data(parent).get("split") or {}
        records = split.get("records") or []
        self.store.add_tasks(b["id"], [(record_task(chunk, record), chunk) for record in records])
        kids = [self.store.task_row(b["id"], record_task(chunk, record)) for record in records]
        if len(kids) == 1 and kids[0]["state"] == "PENDING" and kids[0]["attempts"] == 0 and kids[0]["run_id"] is None:
            data = _data(kids[0]) | {"policy": {"reason": split.get("reason"), "run_id": split.get("run_id"), "chunk": True}}
            self._set(b, kids[0]["task"], data, state="POLICY", view_sha256=parent["view_sha256"])
            kids = [self.store.task_row(b["id"], kids[0]["task"])]
        return kids

    def _settle_splits(self, b) -> None:
        """Advance every refused chunk: hold a record that cannot run again, hold the chunk of a held record, compose a
        fully settled chunk, and finish MERGED after a restart. No step calls the AI."""
        busy = {r["task"] for r in taskruns.open_runs(self.store, b["id"])}
        for parent in self.store.task_rows(b["id"]):
            if is_record(parent) or not _data(parent).get("split"):
                continue
            kids = self._ensure_split(b, parent)
            if parent["state"] in ("RESPONDED", "SAVED"):   # composed: only the MERGED marks may be missing
                for kid in kids:
                    if kid["state"] in ("RESPONDED", "POLICY"):
                        self._set(b, kid["task"], state="MERGED")
                continue
            if parent["state"] == "HELD":
                for kid in kids:
                    if kid["state"] in ("PENDING", "RESPONDED", "POLICY") and kid["task"] not in busy:
                        self._set(b, kid["task"], state="HELD")
                continue
            if parent["state"] != "SPLIT":
                continue
            for kid in kids:
                if kid["state"] == "PENDING" and kid["attempts"] >= 1 and kid["task"] not in busy:
                    self._held(b, kid, _data(kid), f"[{kid['task']}] record 실행이 판정 없이 중단됐습니다. 재실행하지 않고 보류합니다")
            kids = [self.store.task_row(b["id"], kid["task"]) for kid in kids]
            held = [kid["task"] for kid in kids if kid["state"] == "HELD"]
            if held:
                self._held(b, parent, _data(parent), f"[{parent['task']}] 보류된 record({', '.join(held)})가 있어 청크를 합성·저장하지 않습니다")
                for kid in kids:
                    if kid["state"] in ("PENDING", "RESPONDED", "POLICY") and kid["task"] not in busy:
                        self._set(b, kid["task"], state="HELD")
            elif kids and all(kid["state"] in RECORD_DONE for kid in kids):
                self._compose(b, parent, kids)

    def _compose(self, b, parent, kids) -> None:
        """The chunk answer of a SPLIT chunk: each answered record's lines, then `P <refused records>`; only `none`
        answers make `none`. A Policy Skip request is persisted before the answer becomes saveable."""
        chunk, data = parent["task"], _data(parent)
        split = data["split"]
        try:
            view, _prompt, sha, completed = refine.ops(b).read_chunk_by_number(self.sup.runner, self._env(b), self._wt(b), b["shard"], chunk)
        except RefineError as error:
            return self._held(b, parent, data, f"[{chunk}] 합성할 청크 view를 확인하지 못했습니다: {error}")
        if completed or sha != parent["view_sha256"]:
            return self._held(b, parent, data, f"[{chunk}] 거부된 청크가 이미 저장됐거나 view가 바뀌어 합성하지 않습니다")
        body, policy = [], []
        closing, closed = getattr(refine.spec_for(b).rule, "closing_line", None), False
        for record, kid in zip(split["records"], kids):
            if kid["state"] == "POLICY":
                policy.append((record, (_data(kid).get("policy") or {}).get("reason") or split["reason"]))
                continue
            path, response = self._decisions(b, kid["task"]), _data(kid).get("response") or {}
            try:
                raw = path.read_bytes()
            except OSError:
                raw = b""
            if not response or hashlib.sha256(raw).hexdigest() != response.get("sha256") or response.get("view_sha256") != sha:
                return self._held(b, parent, data, f"[{chunk}] record {record}의 보존 응답이 응답 identity와 달라 합성하지 않습니다")
            lines = [line.strip() for line in raw.decode("utf-8").splitlines() if line.strip()][1:]
            if closing in lines:   # one closing line ends the joined answer, after the `P` line
                lines, closed = [line for line in lines if line != closing], True
            if lines != ["none"]:
                body.extend(lines)
        lines = [f"chunk {chunk}", *body] + ([f"P {' '.join(record for record, _ in policy)}"] if policy else [])
        lines += [closing] if closed else []
        text = "\n".join(lines if len(lines) > 1 else [*lines, "none"]) + "\n"
        if policy:
            spec = refine.spec_for(b)
            report = [f"{spec.label} {b['shard']} chunk {chunk}: provider 정책 거부가 record 범위로 확정되어 해당 record의 "
                      "독립 Polish를 Policy Skip했습니다 (편집 Skip/no-op 아님, 기존 Relation 유지). 나머지 record는 정상 판정·저장됩니다."]
            for record, reason in policy:
                senses = [sense for sense in view.get("senses") or [] if sense.get("record_id") == record]
                report.append(f"{record}	{senses[0].get('lemma') if senses else ''}	Sense {len(senses)}	"
                              f"{','.join(str(sense.get('sense_id')) for sense in senses)}	{reason}")
            try:
                request_id = self.sup.maint.report_issue(f"[Policy Skip][{spec.short}/{b['producer']}] {b['shard']} Chunk {chunk}",
                                                         "\n".join(report), urgent=False,
                                                         event_key=f"{spec.id}-policy-skip:{b['shard']}:{b['producer']}:{chunk}")
            except Exception as error:   # persist the request before the effect; the next tick tries again
                return self.store.log(b["id"], f"[{chunk}] Policy Skip 수동 Issue 요청을 영속화하지 못해 합성을 미룹니다: {error}", "warn")
            data["policy_request"] = request_id
        path = self._decisions(b, chunk)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, "utf-8")
        tmp.replace(path)
        run = self.store.run(split["run_id"])
        run = dict(run) if run is not None else {}
        data["response"] = {"run_id": split["run_id"], "session_id": run.get("session_id"),
                            "model": run.get("model"), "effort": run.get("effort"),
                            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "view_sha256": sha, "composed": True}
        data.pop("error", None)
        self._set(b, chunk, data, state="RESPONDED")
        for kid in kids:
            self._set(b, kid["task"], state="MERGED")
        self.store.log(b["id"], f"[{chunk}] record 결과를 합성했습니다 (Policy Skip record {len(policy)}개)" +
                       (f", 수동 Issue 요청 #{data['policy_request']}" if policy else ""), "warn" if policy else "info")

    def _only_held_left(self, b, rows) -> bool:
        chunks = [r for r in rows.values() if not is_record(r)]
        return (any(r["state"] == "HELD" for r in chunks) and not taskruns.open_runs(self.store, b["id"])
                and all(r["state"] in ("SAVED", "HELD") for r in chunks)
                and all(r["state"] in ("MERGED", "HELD") for r in rows.values() if is_record(r)))

    def _halt_held(self, b, rows) -> None:
        """Every other chunk is saved: report the held chunks to the owner and stop without finalizing."""
        spec = refine.spec_for(b)
        held = [r for r in rows.values() if not is_record(r) and r["state"] == "HELD"]
        for r in held:
            data = _data(r)
            records = (data.get("split") or {}).get("records") or []
            try:
                self.sup.maint.report_issue(
                    f"[Policy Hold][{spec.short}/{b['producer']}] {b['shard']} Chunk {r['task']}",
                    "\n".join([f"{spec.label} {b['shard']} chunk {r['task']}: 정책 거부 범위를 record로 확정하지 못해 미완료로 보류합니다. "
                               "재제출·분할 재시도하지 않습니다. 다른 청크의 저장 결과는 보존됩니다 — 오너 결정 필요",
                               f"사유: {data.get('error') or ''}", f"records: {', '.join(records) or '미확정'}"]),
                    urgent=False, event_key=f"{spec.id}-policy-hold:{b['shard']}:{b['producer']}:{r['task']}")
            except Exception as error:
                self.store.log(b["id"], f"[{r['task']}] 보류 보고 Issue 요청을 영속화하지 못했습니다: {error}", "warn")
        self.sup._fail(b, "ERROR", f"{self.sup._stage(b)} 정책 거부 범위를 확정하지 못한 청크 "
                                   f"{', '.join(r['task'] for r in held)}를 보류합니다. 다른 청크는 저장됐고 최종화하지 않습니다 — 오너 결정 필요")

    def _accept_answer(self, b, row, data, run, recovered_answer=None) -> None:
        task, ad = row["task"], self._adapter(b)
        final = recovered_answer if recovered_answer is not None else ad.final_answer(Path(run["log_file"]))
        if complete_response(final, row["chunk_id"]) is None:   # no answer / no header / header only: never an implicit `none`
            return self._missing_answer(b, row, data, "현재 청크 헤더와 판정 본문이 있는 응답이 없습니다.")
        chunk, record = row["chunk_id"], record_of(row)
        try:
            view, _prompt, sha, _completed = refine.ops(b).read_chunk_by_number(self.sup.runner, self._env(b), self._wt(b), b["shard"],
                                                                                chunk, record)
            if sha != row["view_sha256"]:
                return self._task_failed(b, row, data, f"[{task}] 실행 중 청크 view가 바뀌어 응답을 저장하지 않습니다 (응답 보존)", "input_changed")
            rule = refine.spec_for(b).rule
            context = rule.decision_context(view, chunk) if record is None else rule.decision_context(view, chunk, record)
            normalized, warnings = rule.normalize_decisions(final, chunk, context)
        except refine.NoJudgment as error:   # no usable judgment: the missing-answer path, never Keep-all
            return self._missing_answer(b, row, data, str(error))
        except RefineError as error:
            return self._task_failed(b, row, data, f"[{task}] 응답을 정규화하지 못했습니다: {error}", "no_response")
        body = [line.strip() for line in final.strip().splitlines() if line.strip()][1:]
        if normalized == f"chunk {chunk}\nnone\n" and body != ["none"]:   # prose or only-invalid proposals: not an explicit Keep-all
            return self._missing_answer(b, row, data, "유효한 D/L 제안이나 명시적 `none`이 없는 응답입니다.")
        if warnings:
            self.store.log(b["id"], f"[{task}] 판정 정규화: {'; '.join(warnings)}", "warn")
        if data.get("partial"):   # the official CLI joins this answer to the settled verdicts of the same view
            part = self._decisions(b, task).with_name("partial-answer.txt")
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_text(normalized, "utf-8")
            try:
                normalized = refine.ops(b).salvage_chunk(
                    self.sup.runner, self._env(b), self._wt(b), b["shard"], chunk, refine.task_path(task, part.name), sha,
                    refine.task_path(task, "partial.txt"))["text"]
            except RefineError as error:
                return self._task_failed(b, row, data, f"[{task}] 부분 판정을 보존 판정과 합치지 못했습니다: {error}", "no_response")
        path = self._decisions(b, task)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(normalized, "utf-8")
        tmp.replace(path)   # the preserved answer: a restart saves it without the AI
        data["response"] = {"run_id": run["id"], "session_id": run["session_id"], "model": run["model"],
                            "effort": run["effort"], "sha256": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
                            "view_sha256": sha}
        data.pop("failure_kind", None)
        self._set(b, task, data, state="RESPONDED")

    def _missing_answer(self, b, row, data, why: str) -> None:
        task = row["task"]
        if is_record(row):   # one record run only (#10047)
            return self._held(b, row, data, f"[{task}] record 실행에서 판정을 확보하지 못했습니다 ({why}). 재실행하지 않고 보류합니다")
        if data.get("fresh_retries", 0) < 1:
            data["fresh_retries"] = 1
            if data.get("partial"):
                data["partial"]["session_id"] = None
            self._set(b, task, data, state="PENDING", run_id=None, session_id=None)
            return self.store.log(b["id"], f"[{task}] 응답 누락 — 이 task만 새 세션으로 1회 재실행합니다 ({why})", "warn")
        self._task_failed(b, row, data, f"[{task}] {why} 기록을 보존합니다.", "no_response")

    # ---- saving ---------------------------------------------------------------------------------------------------------------
    def _save_task(self, b, row, round_: _Round) -> None:
        task, data = row["task"], _data(row)
        rel = refine.task_path(task, "decisions.txt")
        try:
            result = refine.ops(b).save_chunk_by_number(self.sup.runner, self._env(b), self._wt(b), b["shard"], task, rel,
                                                 row["view_sha256"])
            state = refine.ops(b).checkpoint(self._wt(b), b["shard"])
        except TRANSIENT:
            raise
        except RefineError as error:
            detail = str(error)
            if "view changed since it was launched" in detail:
                return self._task_failed(b, row, data, f"[{task}] 실행 시 입력 view가 바뀌어 저장하지 않았습니다. 응답을 보존합니다: {detail[:300]}", "input_changed")
            if "already saved with different decisions" in detail or "outside 001" in detail:
                return self._task_failed(b, row, data, f"[{task}] 이미 다른 판정이 저장돼 있어 덮어쓰지 않습니다: {detail[:300]}", "ownership")
            data["save_failures"] = data.get("save_failures", 0) + 1   # a real strict rejection of this answer
            self.store.log(b["id"], f"[{task}] 저장 거부: {detail[:300]}", "warn")
            if self._salvageable(b, row, data, error.full):
                return self._recover_part(b, row, data, detail, round_)
            if self._correctable(b, row, data, error.full):   # `detail` is only the tail of a long refusal
                return self._queue_correction(b, row, data, error.full)
            return self._task_failed(b, row, data, f"[{task}] 저장이 거부됐습니다(AI 재호출 없음): {detail[:500]}", "save_rejected")
        except (OSError, ValueError) as error:
            return self._task_failed(b, row, data, f"[{task}] 판정 저장 처리 실패: {error}. 응답을 보존합니다.", "run_failed")
        if state is None or task not in state["completed_chunks"]:
            return self._task_failed(b, row, data, f"[{task}] 저장 결과가 checkpoint에 반영되지 않았습니다", "ownership")
        self._set(b, task, data, state="SAVED")
        self.store.log(b["id"], f"[{task}] 판정이 save-chunk --chunk를 통과해 저장됐습니다" + (" (already_saved)" if result.get("already_saved") else ""))

    # ---- partial recovery (#11365) ------------------------------------------------------------------------------------
    def _salvageable(self, b, row, data, detail: str) -> bool:
        rule = refine.spec_for(b).rule
        return (getattr(rule, "salvages", False) and not data.get("split") and not (data.get("response") or {}).get("composed")
                and rule.correctable_rejection(detail, row["chunk_id"]))

    def _recover_part(self, b, row, data, detail: str, round_: _Round) -> None:
        """Three outcomes of what the refused answer settles. Nothing unresolved: the CLI's cleaned text goes to the
        strict save, without the AI. A strictly smaller unresolved set (so recovery ends): only those Senses are queued.
        Otherwise the task fails with every answer preserved."""
        task, response = row["task"], data.get("response") or {}
        try:
            result = refine.ops(b).salvage_chunk(self.sup.runner, self._env(b), self._wt(b), b["shard"], row["chunk_id"],
                                                 refine.task_path(task, "decisions.txt"), row["view_sha256"])
        except RefineError as error:
            return self._task_failed(b, row, data, f"[{task}] 거부된 답변의 정상 판정을 확인하지 못했습니다: {error}", "save_rejected")
        open_, before = result["unresolved"], (data.get("partial") or {}).get("unresolved")
        named = ", ".join(map(str, open_[:20]))
        if not open_:
            return self._resave_cleaned(b, row, data, result["text"], detail, round_)
        if before is not None and not set(open_) < set(before):
            if set(open_) == set(before) and self._correctable(b, row, data, detail):
                return self._correct_partial(b, row, data, detail)
            return self._task_failed(b, row, data, f"[{task}] 부분 복구에 진전이 없어 중단합니다 (미해결 Sense {named}): "
                                                   f"{detail[:300]}", "save_rejected")
        kept = self._decisions(b, task).with_name("partial.txt")
        tmp = kept.with_name(kept.name + ".tmp")
        tmp.write_text(result["text"], "utf-8")
        tmp.replace(kept)
        self._reconcile_submit_failures(b, row, data)
        data["partial"] = {"unresolved": open_, "view_sha256": row["view_sha256"],
                           "sha256": hashlib.sha256(result["text"].encode("utf-8")).hexdigest(),
                           **{key: response.get(key) for key in ("session_id", "model", "effort")}}
        for key in ("response", "save_failures", "failure_kind", "error", "ack"):
            data.pop(key, None)
        self._set(b, task, data, state="PENDING", run_id=None, session_id=None, view_sha256=None)
        self.store.log(b["id"], f"[{task}] 정상 판정은 보존하고 미해결 Sense {len(open_)}개만 다시 판정합니다: {named}", "warn")

    def _correct_partial(self, b, row, data, detail: str) -> None:
        """One diagnostic correction in a new session, preserving the bound settled verdicts."""
        data["partial"]["session_id"] = None
        self._queue_correction(b, row, data, detail)

    def _resave_cleaned(self, b, row, data, text: str, detail: str, round_: _Round) -> None:
        """Repeats and unknown numbers were all that was wrong: keep the refused answer aside and save the cleaned one.
        A refusal of text that cleaning no longer changes is no progress, so this cannot repeat."""
        task, path = row["task"], self._decisions(b, row["task"])
        old = path.read_bytes()
        if old == text.encode("utf-8"):
            return self._task_failed(b, row, data, f"[{task}] 교정할 것이 없는 답변이 거부돼 중단합니다: {detail[:300]}",
                                     "save_rejected")
        path.with_name(f"previous-{hashlib.sha256(old).hexdigest()[:12]}.txt").write_bytes(old)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, "utf-8")
        tmp.replace(path)
        self._reconcile_submit_failures(b, row, data)
        data.pop("save_failures", None)
        data["response"]["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self._set(b, task, data, state="RESPONDED")
        self.store.log(b["id"], f"[{task}] 중복·미지 번호만 정리한 답변을 AI 호출 없이 다시 저장합니다", "warn")
        self._save_task(b, self.store.task_row(b["id"], task), round_)

    def _open_part(self, b, row, data, sha: str) -> str | None:
        """The input of a partial task's unresolved Senses, or None after failing it: the view and the settled verdicts
        must be exactly the ones recorded."""
        task, partial = row["task"], data["partial"]
        rel = refine.task_path(task, "partial.txt")
        try:
            if sha != partial["view_sha256"] or hashlib.sha256((self._wt(b) / rel).read_bytes()).hexdigest() != partial["sha256"]:
                raise RefineError("view 또는 보존 판정이 기록과 다릅니다")
            result = refine.ops(b).salvage_chunk(self.sup.runner, self._env(b), self._wt(b), b["shard"], row["chunk_id"], rel, sha)
            if result["unresolved"] != partial["unresolved"]:
                raise RefineError("미해결 Sense 집합이 기록과 다릅니다")
        except (RefineError, OSError) as error:
            self._task_failed(b, row, data, f"[{task}] 부분 복구를 안전하게 이어갈 수 없습니다: {error}", "ownership")
            return None
        return result["prompt_view"]

    def _correctable(self, b, row, data, detail: str) -> bool:
        """One correction per task, only for a refusal of the answer's own content. A composed answer is never
        resubmitted: it holds a refused record (#10047)."""
        if data.get("corrections", 0) >= MAX_CORRECTIONS or data.get("split") or (data.get("response") or {}).get("composed"):
            return False
        check = getattr(refine.spec_for(b).rule, "correctable_rejection", None)
        return check is not None and check(detail, row["chunk_id"])

    def _queue_correction(self, b, row, data, detail: str) -> None:
        """Judge the same chunk again in a new session that is told the official refusal; the refused answer is kept
        aside at launch and nothing is filled in for it."""
        task = row["task"]
        self._reconcile_submit_failures(b, row, data)   # counted on the refused answer's run before it is forgotten
        data["corrections"] = data.get("corrections", 0) + 1
        data["correction"] = detail[:500]
        for key in ("response", "save_failures", "failure_kind", "error", "ack"):
            data.pop(key, None)
        self._set(b, task, data, state="PENDING", run_id=None, session_id=None, view_sha256=None)
        self.store.log(b["id"], f"[{task}] 저장 거부 진단을 전달해 이 청크만 새 세션에서 1회 교정합니다", "warn")

    def _reconcile_submit_failures(self, b, row, data) -> None:
        """Count a real rejection on the answer's own run exactly once, however often the Supervisor restarted."""
        want, response = data.get("save_failures", 0), data.get("response") or {}
        run_id = response.get("run_id")
        if not want or run_id is None:
            return
        run = self.store.run(run_id)
        have = (run["submit_failures"] or 0) if run is not None else want
        for _ in range(max(0, want - have)):
            self.store.add_submit_failure(b["id"], run_id)

    # ---- slots ----------------------------------------------------------------------------------------------------------------------
    def _fill_slots(self, b, rows, round_: _Round) -> None:
        free = self.cap(b) - taskruns.slots_used(self.store, b["id"])
        if free <= 0:
            return
        now = self.sup.clock()
        busy = {r["task"] for r in taskruns.open_runs(self.store, b["id"])}
        due = [r for r in sorted(rows.values(), key=lambda r: r["task"])
               if r["state"] == "PENDING" and r["task"] not in busy and _data(r).get("retry_after", 0) <= now]
        retried = lambda r: bool(_data(r).get("fresh_retries") or _data(r).get("transient_retries") or _data(r).get("superseded")
                                  or _data(r).get("corrections") or _data(r).get("partial"))
        queue = [r for r in due if retried(r)] + [r for r in due if not retried(r)]
        if not queue:
            return
        self._start_queued(b, round_, queue, free)

    def _start_allowed(self, b, round_: _Round) -> bool:
        if round_.boundary is None:   # proved once per round, only when something is about to start
            round_.boundary = not self._halted_by_boundary(b, round_)
        if not round_.boundary:
            return False
        problem = round_.preflight()
        if problem:
            from .adapters import PREFLIGHT_PENDING
            if not problem.startswith(PREFLIGHT_PENDING):   # else still proving the pin; the next tick retries
                self.sup._fail(b, "ERROR", f"실행 전 확인 실패: {problem}")
            return False
        return True

    def _start_queued(self, b, round_: _Round, queue, free) -> None:
        checked = False
        for row in queue[:free]:
            if self.store.batch(b["id"])["state"] != "PRODUCING":
                return
            with self.sup.launch_gate.unit():   # one task per admission (#3787)
                if not checked:
                    if not self._start_allowed(b, round_):
                        return
                    checked = True
                if not self._launch_task(b, self.store.task_row(b["id"], row["task"]), round_):
                    return

    @task_launch_scope
    def _launch_task(self, b, row, round_: _Round) -> bool:
        task, data, sup = row["task"], _data(row), self.sup
        wt, ad = self._wt(b), self._adapter(b)
        chunk, record = row["chunk_id"], record_of(row)
        if record is not None and row["attempts"] >= 1:   # a record runs once (#10047), also across stops/restarts
            self._held(b, row, data, f"[{task}] record 실행은 1회뿐입니다. 다시 시작하지 않고 보류합니다")
            return True
        run = round_.run   # proven by this round's preflight (`_start_allowed`), never re-resolved
        if run is None:
            sup._fail(b, "ERROR", "실행 전 확인을 거치지 않은 실행 설정으로 AI를 시작하지 않았습니다")
            return False
        ts = int(sup.clock())
        while any((sup.paths.logs / f"batch-{b['id']}-s3-{task}-{ts}.{x}").exists() for x in ("log", "exit")):
            ts += 1
        log = sup.paths.logs / f"batch-{b['id']}-s3-{task}-{ts}.log"
        ex = sup.paths.logs / f"batch-{b['id']}-s3-{task}-{ts}.exit"
        try:
            env = self._env(b)
            extra = {"git_dir": sup.git.worktree_gitdir(wt)} if getattr(ad, "needs_git_dir", False) else {}
            view, prompt_view, sha, completed = refine.ops(b).read_chunk_by_number(sup.runner, env, wt, b["shard"], chunk, record)
            if completed:
                raise prompts.PromptError(f"청크 {chunk}는 이미 checkpoint에 저장돼 있어 다시 판정하지 않습니다")
            if record is not None:
                parent = self.store.task_row(b["id"], chunk)
                if parent is None or parent["state"] != "SPLIT" or sha != parent["view_sha256"]:
                    self._held(b, row, data, f"[{task}] 거부된 청크 view와 record view의 결속을 증명하지 못해 실행하지 않고 보류합니다")
                    return True
            partial, resume_sid, note = data.get("partial"), None, data.get("correction")
            if partial:   # only the unresolved Senses of the same view; the settled ones stay in `partial.txt`
                rest = self._open_part(b, row, data, sha)
                if rest is None:
                    return True
                prompt_view = rest
                note = (f"Sense {', '.join(map(str, partial['unresolved']))}의 판정이 없거나 충돌. "
                        f"입력에 보이는 Sense만 판정한다. {note or ''}")
                if (partial.get("model"), partial.get("effort")) == (run.model, run.effort):
                    resume_sid = partial.get("session_id")
            prompt = prompts.stage3_chunk(b, chunk, prompt_view, correction=note)
            old = self._decisions(b, task)
            if old.exists():   # an earlier attempt's answer is kept aside, never read as this run's answer
                old.replace(old.with_name(f"previous-{hashlib.sha256(old.read_bytes()).hexdigest()[:12]}.txt"))
            for key in ("response", "save_failures", "failure_kind", "error"):
                data.pop(key, None)
            # The run and the view digest are recorded BEFORE the process exists (pid unknown until it starts), so a
            # crash right after the detached worker starts leaves a visible open run instead of an untracked process.
            self._set(b, task, data, view_sha256=sha)   # makes a crash right after add_run re-attachable by `_adopt`
            run_id = self.store.add_run(b["id"], RUN_RECORD_KIND, None, None, log, ex, model=run.model,
                                        effort=run.effort, permission_profile=run.permission_profile, task=task,
                                        fast_mode=run.fast)
            data["resumed"] = bool(resume_sid)
            self._set(b, task, data, state="RUNNING", run_id=run_id, session_id=resume_sid, view_sha256=sha,
                      attempts=row["attempts"] + 1)
            try:
                handle = None
                if resume_sid:
                    try:
                        resume_prompt = prompts.stage3_partial(chunk, prompt_view, note=refine.spec_for(b).partial_note)
                        if sup.store.get(f"s3_resume_prompt_{b['id']}"):
                            resume_prompt += "\n\n" + prompts.stage3_chunk(b, chunk, prompt_view, resumed=True)
                        handle = ad.resume(resume_sid, resume_prompt, wt, env, run, log, ex, **extra)
                    except LaunchDenied:
                        raise
                    except Exception as error:   # this session cannot be resumed: a new one gets the same part only
                        self.store.log(b["id"], f"[{task}] 세션 resume 불가, 미해결 부분만 새 세션으로 판정합니다: {error}", "warn")
                        data["resumed"] = False
                        self._set(b, task, data, session_id=None)
                if handle is None:
                    handle = ad.start(prompt, wt, env, run, f"{refine.spec_for(b).label} {b['shard']} chunk {task}", log, ex, **extra)
            except LaunchDenied:
                raise   # denial happens before the first write (the permit is held), never through this rollback
            except BaseException:
                self.store.finish_run(run_id, "stopped")   # nothing was started: release the slot and the task
                self._set(b, task, data, state="PENDING", run_id=None, session_id=None)
                raise
            self.store.set_run_pid(run_id, handle.pid)
        except prompts.PromptError as error:
            sup._fail(b, "ERROR", f"프롬프트 오류로 AI를 시작하지 않았습니다: {error}")
            return False
        except TRANSIENT:
            raise
        except Exception as error:
            sup._fail(b, "ERROR", f"AI 실행 시작 실패 [{task}]: {error}")
            return False
        data.pop("retry_after", None)
        self._set(b, task, data)
        self.store.log(b["id"], f"[{task}] 시작 (model={run.model}, effort={run.effort}, {view.get('relation_count')} Relation)")
        return True

    # ---- failures, operator Retry, halt, finish -------------------------------------------------------------------------------
    def _task_failed(self, b, row, data, message: str, kind: str) -> None:
        if is_record(row):   # a record task is never FAILED or retried (#10047): no deadlock with its siblings
            return self._held(b, row, data, message)
        data.update(error=message, failure_kind=kind)
        self._set(b, row["task"], data, state="FAILED")
        self._reconcile_submit_failures(b, row, data)
        self.store.log(b["id"], message, "error")

    def _halt(self, b, failed) -> None:
        """No worker is running any more: the shard goes to PAUSED (usage_limit only) or ERROR with every answer, session
        and budget preserved."""
        message = "; ".join(_data(r).get("error", f"[{r['task']}] 실패") for r in failed)[:900]
        state = "PAUSED" if all(_data(r).get("pause") for r in failed) else "ERROR"
        for r in failed:
            self._set(b, r["task"], _data(r) | {"ack": True})
        self.sup._fail(b, state, f"{self.sup._stage(b)} 병렬 청크 판정 중지: {message}")

    def _reset_acknowledged_failures(self, b, round_: _Round) -> None:
        """After an operator Retry: a rejected save re-saves its preserved answer once more when every proof still holds;
        any other failure without a protected answer re-enters as a new session. Hard/unproven evidence is never re-run
        from the answer file alone."""
        busy = {r["task"] for r in taskruns.open_runs(self.store, b["id"])}
        for row in self.store.task_rows(b["id"]):
            if row["state"] != "FAILED" or row["task"] in busy:
                continue
            data = _data(row)
            if not data.get("ack"):
                continue
            kind = data.get("failure_kind")
            if (kind == "no_response" and data.get("partial") and refine.spec_for(b).headerless_partial
                    and self.store.get(f"s3_resume_prompt_{b['id']}") and row["run_id"] is not None):
                run = self.store.run(row["run_id"])
                if (run and run["batch_id"] == b["id"] and run["task"] == row["task"]
                        and run["session_id"] == row["session_id"] and run["ended_at"] is not None
                        and run["exit_status"] == "0" and row["view_sha256"]):
                    answer = self._adapter(b).final_answer(Path(run["log_file"]))
                    # An isolated partial response can omit only the chunk header; never infer verdicts.
                    lines = answer.strip().splitlines() if isinstance(answer, str) else []
                    rule = refine.spec_for(b).rule
                    if lines and all(any(p.fullmatch(line.strip()) for p in rule._LINE.values()) for line in lines):
                        if self._open_part(b, row, data, row["view_sha256"]) is None:
                            continue
                        self._accept_answer(b, row, data, run, f"chunk {row['chunk_id']}\n" + "\n".join(lines))
                        continue
            if kind == "ownership":
                continue   # stays FAILED: the operator must inspect it (or Clear)
            if kind == "save_rejected":
                problem = self._resave_problem(b, row, data)
                if problem:
                    data["error"] = f"[{row['task']}] 동일 답변 재저장 불가: {problem}"
                    self._set(b, row["task"], data)
                    continue
                if data.get("partial") and "부분 복구에 진전이 없어" in data.get("error", ""):
                    if self._open_part(b, row, data, row["view_sha256"]) is not None and self._correctable(b, row, data, data["error"]):
                        self._correct_partial(b, row, data, data["error"])
                    continue
                for key in ("ack", "error", "failure_kind", "pause"):
                    data.pop(key, None)
                self._set(b, row["task"], data, state="RESPONDED")
                continue
            for key in ("ack", "error", "failure_kind", "response", "pause"):
                data.pop(key, None)
            self._set(b, row["task"], data, state="PENDING", run_id=None, session_id=None, view_sha256=None)

    def _resave_problem(self, b, row, data) -> str | None:
        """None when the preserved answer may be saved once more; otherwise why not (never decided by the file alone)."""
        task, response = row["task"], data.get("response") or {}
        if data.get("save_failures", 0) >= MAX_SAVE_FAILURES:
            return "저장 거부가 이미 2회입니다"
        run = self.store.run(response.get("run_id")) if response.get("run_id") is not None else None
        if run is None or run["task"] != task or run["session_id"] != response.get("session_id") \
                or run["model"] != response.get("model") or run["effort"] != response.get("effort"):
            return "응답의 run/session/model/effort 핀이 일치하지 않습니다"
        try:
            spec = self.sup._run(b)
            if (spec.model, spec.effort) != (run["model"], run["effort"]):
                return "현재 모델/effort 설정이 응답을 만든 실행과 다릅니다"
            path = self._decisions(b, task)
            if hashlib.sha256(path.read_bytes()).hexdigest() != response.get("sha256"):
                return "보존된 응답 파일이 응답 identity와 다릅니다"
            _view, _prompt, sha, completed = refine.ops(b).read_chunk_by_number(self.sup.runner, self._env(b), self._wt(b), b["shard"], task)
        except (RefineError, OSError, ValueError, KeyError) as error:
            return f"응답/view를 확인하지 못했습니다: {error}"
        if completed or sha != row["view_sha256"] or sha != response.get("view_sha256"):
            return "현재 prepared view가 최초 view digest와 다릅니다"
        return None

    def _finish(self, b) -> None:
        """Every chunk is SAVED and the checkpoint is complete: persist `closed` first, then finalize."""
        if self.sup._finalization_held(b, "s3_plan_close"):
            return   # Restart STOPPING: nothing is written; the next instance re-enters here from the same facts
        tasks = [row for row in self.store.task_rows(b["id"]) if not is_record(row)]
        if tasks and all(row["state"] == "SAVED" for row in tasks):
            total = len(tasks)
            self.store.update(b["id"], progress_kind="chunks", progress_done=total, progress_total=total,
                              records_done=None)
        self.store.set(refine.plan_key(b["id"]), "closed")
        self.store.log(b["id"], f"{self.sup._stage(b)} 병렬 청크 판정 완료: 모든 청크 저장, plan 종료. 최종화(apply → verify → PR)로 진행합니다.")
        self.store.update(b["id"], retries=0, retry_after=None, error=None, session_id=None)
        self.continue_after_close(self.store.batch(b["id"]))

    def continue_after_close(self, b) -> None:
        """Enter (or re-enter after a restart) the existing finalize path."""
        self.sup._stage3_finalize(b)
