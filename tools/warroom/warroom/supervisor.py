"""Supervisor: persistent per-batch state machine, independent of the TUI.

One Supervisor drives many independent Production Lines: a Line is (logical model, method)
and owns at most one unfinished batch. Every state transition, poll, stop and drain below is
scoped to that Line; no Line reads another Line's controls or batch.

PREPARE -> PRODUCING -> WAITING_REVIEW <-> FIXING -> MERGED -> CLEANUP -> COMPLETE
with PAUSED (recoverable, needs operator) and ERROR (safety stop, everything kept).
The AI process exiting never completes a batch; only GitHub `merged=true` does.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import time
import traceback
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from pathlib import Path

from . import (auth, batches, control, defects, fixcoord, prbody, prompts, refine, reviews, s3parallel)
from .adapters import (NO_CHILD_ERRNOS, PREFLIGHT_PENDING, RunSpec, classify_claude_failure, classify_failure,
                       classify_codex_failure, usage_limit_override_key)
from .config import (adapter_label, config_problem, load_config, registry, registry_problems,
                     refine_problem, reload_problem, role_for, run_spec)
from .github import GhError, GhTransient
from .gitops import CleanupBlocked, FastForwardBlocked, FastForwardRace, Git, GitError, GitTransient, IntegrationBlocked, RefineAmendRejected, ResourceFenced
from .lanes import Lanes
from .launch_gate import LaunchDenied, LaunchGate
from . import maintenance as maint_results
from .maintenance import Maintenance
from .recovery import FORCE_STOP_PREFIX, Recovery
from .store import MAINTENANCE_METHOD, REFINE_METHODS, LineBusy, LineNotRunnable, exit_verdict_key


RECOVERY_KEY = ("recovery", "*")   # the Recovery lane's Coordinator job key (never a Line: no Line row has method "*")

# A failed *query* asking again can fix. It is never a verdict: callers re-raise it past every broad `except`.
TRANSIENT = (GhTransient, GitTransient)

S3_FIX_CONTEXT_ROWS = 400   # base rows shown to a refinement review fix; more are read with one `decisions --senses` call


MERGE_ORDER_HOLD_SECONDS = 3600   # longest a single-shard finalize waits for one cross-shard PR to merge

class DuplicateClaim(Exception):
    pass


class RecoveryBlocked(Exception):
    """A discovered PR cannot be tied safely to this batch's completed producer run."""


def acquire_lock(path: Path):
    """Single War Room instance: returns an open locked file, or None if held."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    owner_path = path.with_name(f"{path.stem}-owner{path.suffix}")
    owner = None
    try:
        owner = open(owner_path, "a+")
        # flock preserves same-process and cross-process single-instance behavior. POSIX record
        # locks conflict with flock on macOS, so hold the queryable owner lock on a companion file.
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.lockf(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if owner is not None:
            owner.close()
        f.close()
        return None
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    return _SupervisorLock(f, owner)


class _SupervisorLock:
    """Keep both OS locks alive and release them together through the existing close() seam."""

    def __init__(self, instance_file, owner_file):
        self.instance_file, self.owner_file = instance_file, owner_file

    def close(self):
        self.owner_file.close()
        self.instance_file.close()


def _single_launch_scope(fn):
    """Keep the single-run launch's durable preparation and PID publication in one permit."""
    @wraps(fn)
    def wrapped(self, *args, **kwargs):
        with self.launch_gate.permit():
            return fn(self, *args, **kwargs)
    return wrapped


class FixIncomplete(str):
    """A review-fix outcome whose reply/completion record is missing (#5245). It is still a plain problem text for every
    producer; the Maintainer continues the same attempt with it instead of parking an ERROR."""


class NoOwnedPR(str):
    """A denial-completion reason meaning only "the owned branch has no PR". Plain text for every producer; a Maintainer
    run then reaches its own no-PR diagnosis path instead of pausing on the missing PR alone (#5471)."""


class Supervisor:
    def __init__(self, paths, cfg, store, runner, adapter, gh, git, env, clock=time.time, fence=None):
        self.paths, self.cfg, self.store = paths, cfg, store
        self.fence = fence   # crash fence (#3773); its instance id is the one #3774's record_runtime() reuses
        if fence is not None:
            fence.attach_log(lambda message: store.log(None, message, "warn"))
        self.runner, self.adapter, self.gh, self.git, self.env = runner, adapter, gh, git, env
        self.clock = clock
        self.lanes = Lanes()
        self.launch_gate = LaunchGate()
        self.replaying: set[int] = set()   # batches whose relation replay runs now (no pid or run row shows it)
        self.launch_gate.guard = self._stop_requested   # an in-flight tick admits no new AI once STOPPING is recorded
        for ad in (adapter.values() if isinstance(adapter, dict) else [adapter]):
            if hasattr(ad, 'required_launch_gate'):   # every AI spawn must run inside a permit (#3787)
                ad.required_launch_gate = self.launch_gate
        self._frozen_lanes = set()
        self._frozen_lock = threading.Lock()
        # Restart handoff (#5162): the Controller moves this instance RUNNING -> STOPPING and nothing moves it back.
        # `_submit_hold` is the Coordinator's own; `_drain` is the one memory boundary Workers read through
        # accepting_new_work().
        self.phase_instance = (fence.instance if fence is not None else None) or str(uuid.uuid4())
        self._drain = threading.Event()   # STOPPING: no new production, batch, Finalization or review-fix
        self._submit_hold = False         # STOPPING: the Coordinator submits no Worker at all
        self._stop_seen = False           # this process has read its own STOPPING (any thread)
        self._interval = 5.0
        self._submitted_at: dict = {}
        self._slow_logged: set = set()
        self._phase_logged: set = set()
        self._maintenance_lane = threading.Lock()
        # The Supervisor code this process loaded (#3326): a merged fix to tools/warroom/warroom/ is applied only after it is in this HEAD.
        self.code_root = Path(__file__).resolve().parents[3]
        self.code_sha = self._loaded_code_sha(git)
        self.maint = Maintenance(self)   # shared-defect Issues, the hidden Maintainer and applying its merged fix
        self.s3p = s3parallel.ParallelStage3(self)   # parallel Stage 3 chunk tasks inside a new shard (#3149)
        self.recovery = Recovery(self)   # the Recovery lane: deterministic detection, AI only for an opened case
        self.refine_fix = {}   # #6555: one Review FIXING Coordinator per refinement Stage (`_refine_fix`)
        self.parallel_new_s3 = True   # False only lets a fixture exercise the serial Stage 3 path an already running shard keeps

    @property
    def instance_id(self) -> str | None:
        return self.fence.instance if self.fence is not None else None

    def accepting_new_work(self) -> bool:
        """False from the moment this instance is STOPPING. Collecting an already running AI's exit, saving it, Stop and
        Clear are NOT new work."""
        return not self._drain.is_set() and self.launch_gate.is_open

    def _finalization_held(self, b, kind: str) -> bool:
        """Hold a Finalization that has not made its first persistent write yet. One that already started (its run_kind is
        the finalize kind) runs to completion; a held one is re-entered by the next instance from its checkpoint/HEAD/PR."""
        if self.accepting_new_work():
            return False
        run_kind = b["run_kind"] or ""
        if run_kind == kind:
            return False
        key = (b["id"], kind)
        if key not in self._phase_logged:
            self._phase_logged.add(key)
            self.store.log(b["id"], f"Restart STOPPING 중이므로 새 Finalization({kind})을 시작하지 않습니다 — 저장된 상태를 보존하고 "
                           "새 instance가 이어서 실행합니다", "warn")
        return True

    def begin_instance(self) -> None:
        """Publish this instance's RUNNING restart_phase (superseding whatever an earlier instance left)."""
        self.store.begin_restart_phase(self.phase_instance)

    # ---- Restart handoff (#5162) --------------------------------------------------------------------------------------
    def _stopping(self) -> bool:
        """True once the Controller moved THIS instance to STOPPING: no Worker is submitted, no new AI, batch or
        Finalization starts, and the process leaves as soon as its in-flight Workers return. It never decides that work is
        "finished" - whatever still runs at the Controller's deadline is recovered by the next instance from the batch's
        own DB, checkpoint, process, Git and PR facts, exactly as after a crash."""
        if self._submit_hold:
            return True
        if not self._stop_requested():
            return False
        self._submit_hold = True
        self.store.log(None, "Restart: STOPPING — 새 Worker·AI·배치·Finalization을 시작하지 않고, 진행 중 Worker가 반환되면 "
                       "종료합니다 (남은 작업은 새 instance가 이어서 처리)", "warn")
        return True

    def _stop_requested(self) -> bool:
        """Has the Controller recorded STOPPING for THIS instance? Read from the Store by whichever thread asks (the
        Coordinator, the serial loop, and the LaunchGate before every admission), so a tick already under way starts no
        new AI either. The first reader closes the memory boundary and the gate; nothing reopens them."""
        if self._stop_seen:
            return True
        cur = self.store.restart_phase()
        if cur is None or cur.get("instance") != self.phase_instance or cur.get("phase") != "STOPPING":
            return False
        self._drain.set()          # memory boundary first: no new batch, Finalization or review-fix from here
        self.launch_gate.shut()    # every later AI permit is denied, also for a thread inside a wider permit
        self._stop_seen = True
        return True

    def _batch_has_open_work(self, b) -> bool:
        """An AI/task still running, or a recorded outcome not yet collected and saved."""
        if b["pid"] is not None or self.store.open_task_runs(b["id"]):
            return True
        runs = self.store.runs(b["id"])
        if any(r["ended_at"] is None for r in runs):
            return True
        tasks = [r for r in self.store.task_rows(b["id"]) if r["state"] in ("RUNNING", "RESPONDED", "FIXING")]
        if tasks:
            if b["state"] != "PAUSED" or b["pause_reason"] != "shared_defect":
                return True   # an active batch still needs this result officially collected
            by_id = {r["id"]: r for r in runs}
            for task in tasks:
                run = by_id.get(task["run_id"]) if task["run_id"] is not None else None
                if run is None or run["batch_id"] != b["id"] or run["task"] != task["task"]:
                    return True   # defer only task evidence bound to a confirmed, ended run
            # The shared-defect pause intentionally prevents collection until Maintenance releases the batch. Preserve
            # these completed run/task rows for the next instance instead of resubmitting an unproductive Line forever.
        return self.store.get(exit_verdict_key(b["id"])) is not None

    def _freeze(self, key) -> None:
        with self._frozen_lock:
            self._frozen_lanes.add(key)

    def _frozen_skips(self, key) -> bool:
        """A frozen lane means "no new AI start". While the gate is closed it still runs its tick (collection, save, Stop/
        Clear: a denied launch there writes nothing); with the gate open it keeps its old meaning and is skipped."""
        with self._frozen_lock:
            return key in self._frozen_lanes and self.launch_gate.is_open

    def _repo_fenced(self) -> bool:
        return self.fence is not None and bool(self.fence.blocked({"repo"}))

    def _adapter(self, producer: str):
        """`adapter` is one AgentAdapter, or a {name: adapter} map resolved via the registry."""
        if not isinstance(self.adapter, dict):
            return self.adapter
        name = registry(self.cfg).get(producer, {}).get("adapter", "")
        if name not in self.adapter:
            raise RuntimeError(f"adapter {name!r} 미지원")
        return self.adapter[name]

    # ---- control -------------------------------------------------------
    def tick(self) -> None:
        self.store.set("heartbeat", str(self.clock()))
        self._handle_reload()
        # Scheduled operator commands are one-shot and must commit before this tick can assign work to any Line.
        self.store.fire_due_drain_schedules(self.clock(), control.board_line_keys(self.store, self.cfg))
        for b in self.store.incomplete_batches():  # a Line row always exists for a live batch
            if not control.retired(b, self.cfg):
                self.store.line(b["producer"], b["method"])
        for ln in self.store.lines():
            if ln["method"] == MAINTENANCE_METHOD or control.retired(ln, self.cfg):
                continue   # Maintainer has one serialized AI slot; a retired Line (#9933) is history only
            if self._stop_requested():
                return   # STOPPING was recorded during this tick: no further Line is dispatched
            try:
                self._tick_line(ln["model"], ln["method"])
            except Exception:  # one Line's failure never stalls the others
                self.store.log(None, f"line {ln['model']}/{ln['method']} 예외:\n"
                               + traceback.format_exc()[-800:], "error", line=f"{ln['model']}/{ln['method']}")
        with self._frozen_lock:
            maintenance_frozen = None in self._frozen_lanes
        if self._stop_requested():
            return
        if not maintenance_frozen and not self._repo_fenced():
            try:
                try:
                    self._tick_maintenance()
                except Exception:
                    batches_ = self.store.maintenance_batches()
                    self.store.log(None, "Maintainer 실행/PR 감시 예외:\n" + traceback.format_exc()[-800:], "error",
                                   line=f"{batches_[0]['producer']}/m" if batches_ else None)
                self.maint.step()   # after the Lines: it reads the batch states they just advanced
            except LaunchDenied:
                self._freeze(None)
        self._recovery_step()

    def _recovery_step(self) -> None:
        """The Recovery lane, in its own try: its failure never stops a Line (serial tick and Coordinator alike)."""
        try:
            self.recovery.step()
        except LaunchDenied:
            pass   # STOPPING: no new recovery run; open ones are adopted by the next instance
        except Exception:
            self.store.log(None, "Recovery 예외:\n" + traceback.format_exc()[-800:], "error", line="recovery")

    def _handle_reload(self) -> None:
        """Operator `r`: re-read config.json. The new config replaces `self.cfg` only if it passes every check."""
        token = self.store.get("reload_req")
        if token is None or token == self.store.get("reload_done"):
            return
        self.store.set("reload_done", token)   # one request is answered once, whatever the outcome
        try:
            new = load_config(self.paths)
            problem = reload_problem(self.cfg, new, {b["producer"] for b in self.store.incomplete_batches()
                                                     if not control.retired(b, self.cfg) and not control.retired(b, new)})
        except (OSError, ValueError) as e:   # unreadable file or invalid JSON (JSONDecodeError is a ValueError)
            new, problem = None, f"config.json을 읽을 수 없습니다: {e}"
        if problem:
            msg = f"설정 리로드 거부 (기존 설정 유지): {problem}"
            self.store.log(None, msg, "error")
            self.store.set("reload_result", f"{token}\tfail\t{msg}")
            return
        self.cfg = new
        cleared = 0
        for ln in self.store.lines():   # a config-caused Start block is re-evaluated by the next Start
            if (ln["blocked"] or "").startswith("시작 차단:"):
                self.store.set_line(ln["model"], ln["method"], blocked="")
                cleared += 1
        msg = f"설정 리로드 완료: 모델 {', '.join(registry(new))}" + (f" · 차단 메시지 {cleared}건 정리" if cleared else "")
        self.store.log(None, msg)
        self.store.set("reload_result", f"{token}\tok\t{msg}")

    def _tick_line(self, model: str, method: str) -> None:
        key = (model, method)
        if self._frozen_skips(key):
            return
        if self._repo_fenced():
            return   # every Line needs the repository: wait for the fence to clear without touching Line state
        with self.lanes.try_hold(model, method) as held:
            if held:
                try:
                    self._tick_line_locked(model, method)
                except LaunchDenied:
                    self._freeze(key)

    def _tick_line_locked(self, model: str, method: str) -> None:
        ln = self.store.line(model, method)
        if method == MAINTENANCE_METHOD:
            return self._tick_maintenance()
        if control.retired_line(model, method, self.cfg):
            return   # #9933: a retired Line is never dispatched, whichever loop reached it
        if self.store.pin_clear(model, method) is not None:   # a Clear pins its batch before anything else can act
            b = self.store.active_batch(model, method)
            if b is not None and b["state"] == "CLEARING":
                return self._clear(b)
        b = self.store.active_batch(model, method)
        if ln["force_stop"]:
            self.store.set_line(model, method, force_stop=0)
            pin = self.store.get(f"stop_pin_{model}_{method}")
            if pin is not None:   # a Stop bound to the execution on screen never lands on another one
                self.store.delete(f"stop_pin_{model}_{method}")
                if b is None or str(b["id"]) != pin:
                    return self.store.log(b["id"] if b else None, f"Stop 무시: 요청한 실행 #{pin}이 더 이상 현재 실행이 아닙니다",
                                          "warn", line=f"{model}/{method}")
            return self._force_stop(b) if b is not None else self.store.set_line(model, method, run=0)
        if b is None:
            if (ln["run"] and not control.drained(self.store, ln) and not self._drain.is_set()
                    and not self._stop_requested()):
                self._prepare_new(ln)   # selecting a new batch is new work: never once this instance is STOPPING
            return
        handler = {"PREPARE": self._prepare_existing, "PRODUCING": self._poll_producing,
                   "FIXING": self._poll_run, "WAITING_REVIEW": self._watch,
                   "MERGED": self._to_cleanup, "CLEANUP": self._cleanup,
                   "PAUSED": self._wait_operator, "ERROR": self._wait_operator}[b["state"]]
        handler(b)

    def _tick_batch(self, b, *, allow_maintenance_fix: bool = True) -> None:
        """Advance one already-claimed batch without selecting a different issue or batch."""
        handler = {"PREPARE": self._prepare_existing, "PRODUCING": self._poll_producing,
                   "FIXING": self._poll_run, "WAITING_REVIEW": self._watch,
                   "MERGED": self._to_cleanup, "CLEANUP": self._cleanup,
                   "PAUSED": self._wait_operator, "ERROR": self._wait_operator}.get(b["state"])
        if handler is None:
            return
        if b["state"] == "WAITING_REVIEW" and b["method"] == MAINTENANCE_METHOD:
            return self._watch(b, allow_fix=allow_maintenance_fix)
        handler(b)

    def _tick_maintenance(self, *, collection_only: bool = False) -> None:
        """Run one Maintainer AI task while continuing every issue's independent PR lifecycle.

        Review feedback discovered during another issue's AI run stays attached to its own WAITING_REVIEW batch. It is
        applied only after the shared AI slot becomes free; merge detection and cleanup can continue in the meantime.
        """
        batches_ = self.store.maintenance_batches()
        current = [b for b in batches_ if b["state"] in ("PREPARE", "PRODUCING", "FIXING")
                   or b["pid"] is not None or self.store.open_task_runs(b["id"])]
        if len(current) > 1:
            ids = ", ".join(str(b["id"]) for b in current)
            self.store.log_once(None, f"Maintainer AI slot 충돌: 실행 상태 배치가 여러 개입니다 ({ids}). 모두 보존하고 시작을 멈춥니다.",
                                "error", line="maintainer")
            return
        # An operator Retry belongs to its producer, even when all Maintainer lines are idle.
        # Otherwise alphabetical default selection can leave another model's request stranded.
        # A pending Stop is consumed by its own Line too: a stale Retry on another model must not strand it (#10779).
        model = (current[0]["producer"] if current else
                 next((line["model"] for line in self.store.lines() if line["method"] == MAINTENANCE_METHOD
                       and line["force_stop"]), None)
                 or next((line["model"] for line in self.store.lines() if line["method"] == MAINTENANCE_METHOD
                          and line["retry_batch"] is not None), None))
        if model is None:
            model = next((line["model"] for line in self.store.lines() if line["method"] == MAINTENANCE_METHOD
                          and line["run"]), None)
        if model is None:
            model = next((line["model"] for line in self.store.lines()
                          if line["method"] == MAINTENANCE_METHOD), None)
        if model is None:
            return
        ln = self.store.line(model, MAINTENANCE_METHOD)

        # Clear belongs to the request owner, even when the active/default Maintainer model differs.
        clear = next((request for line in self.store.lines() if line["method"] == MAINTENANCE_METHOD
                      if (request := self.store.clear_request(line["model"], MAINTENANCE_METHOD, actionable=True))
                      is not None), None)
        request = (self.store.pin_clear(clear["model"], MAINTENANCE_METHOD, batch_id=clear["batch_id"])
                   if clear is not None else None)
        if request is not None:
            clearing = self.store.batch(request["batch_id"])
            if clearing is not None and clearing["state"] == "CLEARING":
                self._clear(clearing)
                batches_ = self.store.maintenance_batches()
                current = [b for b in batches_ if b["state"] in ("PREPARE", "PRODUCING", "FIXING")
                           or b["pid"] is not None or self.store.open_task_runs(b["id"])]

        pin = self.store.get(f"stop_pin_{model}_{MAINTENANCE_METHOD}")
        if ln["force_stop"]:
            target = next((b for b in batches_ if str(b["id"]) == str(pin)), None) if pin else None
            if pin is None:
                target = current[0] if current else self.store.active_batch(model, MAINTENANCE_METHOD)
            self.store.set_line(model, MAINTENANCE_METHOD, force_stop=0)
            if pin is not None:
                self.store.delete(f"stop_pin_{model}_{MAINTENANCE_METHOD}")
                if target is None:
                    return self.store.log(None, f"Stop 무시: 요청한 실행 #{pin}이 더 이상 현재 실행이 아닙니다",
                                          "warn", line=f"{model}/{MAINTENANCE_METHOD}")
            if target is not None:
                return self._force_stop(target)
            return self.store.set_line(model, MAINTENANCE_METHOD, run=0)

        just_ticked = current[0]["id"] if current else None
        if current and (not collection_only or self._batch_has_open_work(current[0])):
            pending_diagnosis = (current[0]["method"] == MAINTENANCE_METHOD
                                 and current[0]["state"] == "PRODUCING"
                                 and current[0]["pid"] is None
                                 and self.store.get(f"m_diag_{current[0]['id']}") is not None)
            if not pending_diagnosis:
                self._tick_batch(current[0])

        if collection_only or self._drain.is_set():
            return

        # Review/merge/cleanup work does not use the Maintainer AI slot. Keep every owned PR attached and progressing.
        for b in self.store.maintenance_batches():
            if self._drain.is_set():
                return
            if b["id"] == just_ticked:
                continue   # a batch that just reached WAITING_REVIEW is watched on the next tick
            if b["state"] not in ("WAITING_REVIEW", "MERGED", "CLEANUP"):
                continue
            self._tick_batch(b, allow_maintenance_fix=not self.store.maintenance_batch_open())

        # A Retry is pinned to its issue attempt. Parked failures without an explicit Retry never claim or run AI.
        if self._drain.is_set():
            return
        retry_id = self.store.line(model, MAINTENANCE_METHOD)["retry_batch"]
        if retry_id is not None:
            target = self.store.batch(retry_id)
            if target is not None and target["method"] == MAINTENANCE_METHOD and target["state"] in ("PAUSED", "ERROR"):
                self._tick_batch(target)

    def _poll_producing(self, b) -> None:
        """A parallel refinement shard is driven by its task plan (checked before the single-run poll); a closed plan
        re-enters finalize; every other batch keeps the single-run path."""
        if s3parallel.is_parallel(self.store, b) and b["run_kind"] == s3parallel.RUN_KIND:
            if s3parallel.plan_state(self.store, b) == "closed":
                return self.s3p.continue_after_close(b)   # a restart after the plan closed re-enters finalize
            return self.s3p.poll(b)
        return self._poll_run(b)

    def resume_prompt_names(self, b) -> set[str] | None:
        # Only the open parallel plan has a transactional delivery marker consumed by every resumed launch.
        if (b["method"] in REFINE_METHODS and b["run_kind"] == s3parallel.RUN_KIND
                and b["paused_from"] == "PRODUCING" and not b["pr_number"]
                and s3parallel.is_parallel(self.store, b) and s3parallel.plan_state(self.store, b) == "open"
                and any(r["state"] in ("PENDING", "FAILED") for r in self.store.task_rows(b["id"]))):
            spec = refine.spec_for(b)
            return {spec.chunk_prompt, spec.policy_card, *spec.extra_prompts}
        return None

    def prompt_checkout_clean(self, paths: list[str]) -> bool:
        """The main checkout (where prompts are re-read) has these files committed and unmodified."""
        try:
            r = subprocess.run(["git", "status", "--porcelain", "--", *paths], cwd=self.code_root,
                               capture_output=True, text=True, timeout=30)
            return r.returncode == 0 and not r.stdout.strip()
        except Exception:
            return False

    def _loaded_code_sha(self, git) -> str | None:
        """HEAD of the checkout this process loaded its code from; None when unknown or its runtime source is modified
        (then no commit can be claimed as loaded and runtime-code fixes wait)."""
        try:
            if not self.code_root.joinpath(".git").exists():
                return None
            r = subprocess.run(["git", "status", "--porcelain", "--", "tools/warroom/warroom"], cwd=self.code_root,
                               capture_output=True, text=True, timeout=30)
            if r.returncode != 0 or r.stdout.strip():
                return None
            return git.head(self.code_root)
        except Exception:
            return None

    def _fail(self, b, state: str, msg: str) -> None:
        prev = b["state"] if b["state"] not in ("PAUSED", "ERROR") else b["paused_from"]
        self.store.update(b["id"], state=state, paused_from=prev, error=msg)
        self._clear_batch_retry(b["id"])
        self.store.log(b["id"], msg, "error")

    # ---- transient (retryable query) failures ---------------------------------------------------------------------
    # Invariant: a query that failed in a way asking again can fix never changes the Line (run/mode/drain) or the batch
    # (state/run_kind/baseline/output) and never starts an AI; only that query/judgement is retried with backoff.
    def _transient_gap(self, count: int) -> float:
        return min(self.cfg["rate_limit_backoff_seconds"] * (2 ** max(0, count - 1)), self.cfg["poll_seconds"])

    def _transient_wait(self, key: str, exc, bid: int | None = None, line: str | None = None) -> None:
        """Record one more failed attempt for `key` and schedule the next one (logged at attempt 1 and powers of two)."""
        key = f"tw_{key}"
        try:
            rec = json.loads(self.store.get(key) or "")
            count = int(rec["count"]) + 1
            first = float(rec["first"])
        except (TypeError, ValueError, KeyError):
            count, first = 1, self.clock()
        gap = self._transient_gap(count)
        self.store.set(key, json.dumps({"first": first, "count": count, "last_error": str(exc)[:300],
                                        "next_at": self.clock() + gap}))
        if count & (count - 1) == 0:
            self.store.log(bid, f"조회 일시 실패 {count}회째({key[3:]}): {str(exc)[:200]} — {int(gap)}s 후 같은 조회만 재시도 "
                           "(AI 재실행·상태 변경 없음)", "warn", line=line)

    def _transient_due(self, key: str) -> bool:
        try:
            return self.clock() >= float(json.loads(self.store.get(f"tw_{key}") or "")["next_at"])
        except (TypeError, ValueError, KeyError):
            return True

    def _transient_clear(self, key: str, bid: int | None = None, line: str | None = None) -> None:
        if self.store.get(f"tw_{key}") is not None:
            self.store.delete(f"tw_{key}")
            self.store.log(bid, f"조회 회복({key}) — 정상 진행", line=line)

    def _clear_batch_retry(self, bid: int) -> None:
        """A decided transition: stale pending re-entry records and backoff counters of THIS batch go away."""
        self.store.delete(f"pending_{bid}")
        self.store.delete_prefix(f"tw_b{bid}:")

    def _pend(self, b, stage: str, exc, **evidence) -> None:
        """Remember what must be re-judged once the failed query works again (no state change, no AI)."""
        self.store.set(f"pending_{b['id']}", json.dumps({"stage": stage, "evidence": evidence}, sort_keys=True))
        self._transient_wait(f"b{b['id']}:{stage}", exc, b["id"])

    def _last_run(self, b):
        runs = self.store.runs(b["id"])
        return runs[0] if runs else None

    def _target_ident(self, b):
        """What the next AI start would work on, for pending re-entry checks; None: unknown (compared as unknown)."""
        return None

    def _chunk_retry_target(self, b) -> str | None:
        """Stable identity of the currently active chunk for the bounded, persisted AI re-entry allowance."""
        try:
            wt = Path(b["worktree"])
            if self._stage3_chunk_run(b):
                raw = self.store.get(refine.run_start_key(b["id"]))
                baseline = json.loads(raw or "null")
                if not isinstance(baseline, dict) or not isinstance(baseline.get("checkpoint"), dict):
                    return None
                if baseline.get("chunk") != refine.next_chunk(baseline["checkpoint"]):
                    return None
                current = refine.ops(b).checkpoint(wt, b["shard"])
                if current != baseline["checkpoint"] or self._stage3_chunk_saved(b):
                    return None
                return f"s3:{b['shard']}:{baseline['chunk']}"
        except (OSError, ValueError, KeyError, TypeError, refine.RefineError):
            return None
        return None

    def _auto_retry_key(self, b, target: str) -> str:
        return f"auto_chunk_retry_{b['id']}:{b['method']}:{target}"

    def _auto_retry_chunk(self, b, reason: str, *, fresh_session: bool = False) -> bool:
        """Use the one persisted additional re-entry for this exact active chunk, then reuse its normal Retry path."""
        if b["state"] != "PRODUCING" or b["pid"] is not None:
            return False
        target = self._chunk_retry_target(b)
        if target is None or (not fresh_session and not b["session_id"]):
            return False
        key = self._auto_retry_key(b, target)
        try:
            used = int(self.store.get(key) or 0)
        except (TypeError, ValueError):
            used = 1   # a damaged retry count must fail closed
        if used >= 1:
            self.store.log(b["id"], f"{target} 자동 재진입 한도를 이미 사용했습니다. 현재 상태를 보존합니다.", "warn")
            return False
        with self.launch_gate.permit():   # the budget is consumed only by a launch that is actually admitted
            self.store.set(key, str(used + 1))   # persisted before launch; duplicate ticks/restarts cannot regrant it
            if fresh_session:
                self.store.update(b["id"], session_id=None)
            self.store.log(b["id"], f"{target} {reason} — 같은 청크의 안전한 재개를 한 번 시도합니다 (1/1)", "warn")
            self._relaunch(self.store.batch(b["id"]))
        return True

    def _retry_unsaved_chunk(self, b, reason: str) -> bool:
        """Re-enter a missing-output chunk once, using a fresh session only when its method boundary is self-contained."""
        fresh = not bool(b["session_id"])
        if fresh and not self._safe_fresh_chunk_after_missing_session(b):
            return False
        return self._auto_retry_chunk(b, reason, fresh_session=fresh)

    def _saved_chunk_for_run(self, b) -> bool:
        """Exact active-chunk evidence for output-producing exits, bound to this run's start baseline."""
        if b["method"] in REFINE_METHODS and str(b["run_kind"] or "").startswith("s3_chunk_"):
            return self._stage3_chunk_saved(b)
        return False

    def _saved_chunk_identity_problem(self, b):
        ad = self._adapter(b["producer"])
        return ad.output_identity_problem(Path(b["log_file"]), self._recorded_run(b), b["session_id"],
                                          b["worktree"], self.env)

    def _stage3_chunk_run(self, b) -> bool:
        return b["method"] in REFINE_METHODS and isinstance(b["run_kind"], str) \
            and b["run_kind"].startswith("s3_chunk_")

    def _stage3_answer_only(self, b) -> bool:
        """True only for a complete answer bound to this exact current refinement chunk."""
        if not self._stage3_chunk_run(b) or b["state"] != "PRODUCING":
            return False
        try:
            raw = self.store.get(refine.run_start_key(b["id"]))
            baseline = json.loads(raw or "null")
            if (not isinstance(baseline, dict) or not isinstance(baseline.get("checkpoint"), dict)
                    or not isinstance(baseline.get("view"), dict)
                    or baseline.get("chunk") != refine.next_chunk(baseline["checkpoint"])):
                return False
            answer = self._adapter(b["producer"]).final_answer(Path(b["log_file"])) if b["log_file"] else None
            context = refine.spec_for(b).rule.decision_context(baseline["view"], baseline["chunk"])
            # The normalizer deliberately turns an empty body into `none` for its caller's save path. An
            # answer-only recovery must require an explicit decision body so a truncated header cannot advance.
            answer_lines = [line.strip() for line in answer.splitlines() if line.strip()] \
                if isinstance(answer, str) else []
            if len(answer_lines) < 2:
                return False
            normalized, warnings = refine.spec_for(b).rule.normalize_decisions(answer, baseline["chunk"], context)
            decisions = [line.strip() for line in normalized.splitlines() if line.strip()][1:]
            if decisions == ["none"]:
                return answer_lines[1:] == ["none"] and not warnings
            return bool(decisions)
        except (OSError, ValueError, KeyError, TypeError, refine.RefineError):
            return False

    def _safe_fresh_chunk_after_missing_session(self, b) -> bool:
        """Only methods with a self-contained, still-unsaved chunk may leave a dead session for a new one."""
        wt = Path(b["worktree"])
        if self._stage3_chunk_run(b) and b["run_kind"] == "s3_chunk_new":
            raw = self.store.get(refine.run_start_key(b["id"]))
            try:
                baseline = json.loads(raw or "null")
                if (not isinstance(baseline, dict) or baseline.get("view") is None
                        or self._stage3_chunk_boundary_problem(b) is not None
                        or self._stage3_chunk_saved(b)):
                    return False
                view = refine.ops(b).read_chunk(self.runner, self.env, wt, b["shard"])
                return view == baseline["view"] and view.get("chunk") == baseline.get("chunk")
            except (OSError, ValueError, KeyError, TypeError, refine.RefineError):
                return False
        return False

    def _guarded(self, b, stage: str, fn, **evidence):
        """Run one retryable step; a transient query failure becomes a pending re-entry instead of ERROR/PAUSED."""
        if stage == "prelaunch":   # preparation (worktree, evidence, plans) precedes the launch's first write
            with self.launch_gate.permit():
                return self._guarded_admitted(b, stage, fn, **evidence)
        return self._guarded_admitted(b, stage, fn, **evidence)

    def _guarded_admitted(self, b, stage: str, fn, **evidence):
        try:
            return fn(b)
        except TRANSIENT as e:
            last = self._last_run(b)
            b = self.store.batch(b["id"])
            if stage == "prelaunch":
                evidence = dict(evidence, target=self._target_ident(b), run_kind=b["run_kind"], worktree=str(b["worktree"]),
                                last_run_id=last["id"] if last else None, head=self._local_head(b))
            elif stage == "finalize":
                evidence = dict(evidence, run_kind=b["run_kind"], worktree=str(b["worktree"]), head=self._local_head(b))
            self._pend(b, stage, e, **evidence)

    def _local_head(self, b):
        try:
            return self.git.head(Path(b["worktree"]))
        except Exception:
            return None

    def _pending_gate(self, b) -> bool:
        """True: a pending re-entry exists (waiting for its backoff, re-entered now, or rejected as stale)."""
        raw = self.store.get(f"pending_{b['id']}")
        if raw is None:
            return False
        try:
            rec = json.loads(raw)
            stage, ev = rec["stage"], rec["evidence"]
        except (TypeError, ValueError, KeyError):
            self.store.delete(f"pending_{b['id']}")
            self._fail(b, "ERROR", "pending 재판정 기록이 손상되어 AI 재실행 없이 보존합니다.")
            return True
        if not self._transient_due(f"b{b['id']}:{stage}"):
            return True
        problem = self._pending_problem(b, stage, ev)
        if problem:
            self._fail(b, "ERROR", f"pending 재판정 증거 불일치({stage}: {problem}) — AI 재실행 없이 보존")
            return True
        if stage == "prelaunch":   # consuming the record is a write: admission comes first, so a denial leaves it intact
            with self.launch_gate.permit():
                return self._reenter_pending(b, stage, ev)
        return self._reenter_pending(b, stage, ev)

    def _reenter_pending(self, b, stage: str, ev: dict) -> bool:
        self.store.delete(f"pending_{b['id']}")   # consumed: a repeated transient failure records a new one
        if stage == "exit0":
            self._guarded(b, "exit0", self._judge_exit0, run_id=ev["run_id"])
        elif stage == "exit_failed":
            self._guarded(b, "exit_failed", lambda x: self._run_failed(x, ev["code"]), run_id=ev["run_id"], code=ev["code"])
        elif stage == "finalize":
            fin = {"s3_finalize": self._stage3_finalize}
            fin[ev["run_kind"]](b)
        elif stage == "prelaunch":
            entry = {"prepare_existing": self._prepare_existing, "relaunch": self._relaunch}[ev["entrypoint"]]
            entry(b)
        return True

    def _pending_problem(self, b, stage: str, ev: dict) -> str | None:
        """Why a pending record no longer describes this batch (None: the same situation, safe to re-enter)."""
        last = self._last_run(b)
        try:
            if stage in ("exit0", "exit_failed"):
                if last is None or last["id"] != ev["run_id"] or last["ended_at"] is None:
                    return f"기대 run #{ev['run_id']} / 실제 {last['id'] if last else None}"
                want = "0" if stage == "exit0" else str(ev["code"])
                if str(last["exit_status"]) != want or b["pid"] is not None:
                    return f"기대 exit {want} / 실제 {last['exit_status']}"
                return None
            if stage == "finalize":
                if b["run_kind"] != ev["run_kind"] or str(b["worktree"]) != ev["worktree"] \
                        or self.git.registered(Path(b["worktree"])) != b["branch"]:
                    return f"기대 {ev['run_kind']} / 실제 {b['run_kind']}"
                return None
            if stage == "prelaunch":
                if b["pid"] is not None or (last["id"] if last else None) != ev["last_run_id"]:
                    return f"기대 마지막 run #{ev['last_run_id']} / 실제 {last['id'] if last else None}"
                if ev["entrypoint"] != "prepare_existing" or Path(b["worktree"]).exists():
                    if str(b["worktree"]) != ev["worktree"] or b["run_kind"] != ev["run_kind"]:
                        return f"기대 {ev['run_kind']} / 실제 {b['run_kind']}"
                    if ev["head"] is not None and self._local_head(b) != ev["head"]:
                        return f"기대 HEAD {str(ev['head'])[:10]} / 실제 {str(self._local_head(b))[:10]}"
                    if ev["target"] is not None and self._target_ident(b) != ev["target"]:
                        return "대상 청크/Part가 달라졌습니다"
                return None
        except (KeyError, TypeError) as e:
            return f"증거 형식 오류 {e}"
        return f"알 수 없는 단계 {stage}"

    def _reap_stopped(self, b) -> bool:
        """Clear the PID of a stop-requested run only once the process is really gone."""
        if s3parallel.is_parallel(self.store, b) and not self.s3p.stop_workers(b):
            return False   # a parallel refinement shard: every chunk task process must be confirmed gone
        if b["pid"] is None:
            return True
        if self._adapter(b["producer"]).alive(b["pid"]):
            return False
        self.store.update(b["id"], pid=None)
        self.store.finish_runs(b["id"], "stopped")
        return True

    def _wait_operator(self, b) -> None:
        ln = self.store.line(b["producer"], b["method"])
        if not self._reap_stopped(b):
            # Stop is pending: Retry is not honoured (and not remembered) while the old AI lives.
            if ln["retry_batch"] is not None:
                self.store.set_line(b["producer"], b["method"], retry_batch=None)
            return
        b = self.store.batch(b["id"])
        if b["pause_reason"] == "shared_defect":
            # Paused for a shared defect: only Maintenance._release resumes it (once, after the fix is applied and
            # verified). An operator Retry counts only after an explicit Stop (the hold), as a deliberate override.
            # Its own PR merged meanwhile (merged=true is completion): hand it to cleanup instead of resuming or
            # holding it on a resume proof the merge itself invalidated (the deleted branch moves remote_head).
            if b["pr_number"] and self._recover_if_merged(b, force=ln["retry_batch"] == b["id"]):
                return
            if not b["pr_number"] and self._recover_unrecorded_merge(b):
                return
            if ln["retry_batch"] != b["id"]:
                return
            if not self.store.get(f"defect_hold_{b['id']}"):
                return self.store.set_line(b["producer"], b["method"], retry_batch=None)
            self._override_defect(b)
        elif ((ln["retry_batch"] != b["id"] or b["pr_number"])
              and self._recover_if_merged(b, force=ln["retry_batch"] == b["id"])):
            return
        elif (ln["retry_batch"] == b["id"] and not b["pr_number"]
              and self._complete_progress(b) and not self._verified_late_producer_exit(b)):
            # A full saved output can already have a merged PR even when the run
            # status was lost. Rule that out before honoring Retry.
            previous_error = b["error"]
            if self._recover_if_merged(b, force=True):
                return
            current = self.store.batch(b["id"])
            if current["state"] != b["state"] or current["error"] != previous_error:
                return
        if ln["retry_batch"] == b["id"]:
            # An owner Stop turns the exhausted ERROR into PAUSED, so Stop & Retry arrives here as PAUSED.
            target = self._chunk_retry_target(b)
            if target is not None:
                self.store.delete(self._auto_retry_key(b, target))   # only an explicit operator Retry grants one new chance
            resume_state = b["paused_from"] or "PRODUCING"
            legacy_ff_error = (b["state"] == "ERROR" and b["paused_from"] == "FIXING" and b["pr_number"] is not None
                              and isinstance(b["error"], str)
                              and b["error"].startswith("원격 ref와 로컬 HEAD 불일치:"))
            if legacy_ff_error:
                # Older Supervisor releases treated every remote/local SHA difference as divergence. Re-enter the
                # owned PR watcher; it retries only after the complete safe fast-forward proof below.
                resume_state = "WAITING_REVIEW"
                self.store.log(b["id"], "기존 원격/local HEAD 불일치 오류: AI 재실행 없이 소유 PR fast-forward 안전 조건을 재확인합니다", "warn")
            fields = dict(state=resume_state, error=None, retries=0, retry_after=None,
                          pause_reason="", defect_id=None)
            self._drop_usage_limit_holds(b)
            self.store.set_line(b["producer"], b["method"], retry_batch=None, run=1)
            self.store.update(b["id"], **fields)
            self.store.log(b["id"], f"운영자 재시도: {resume_state}로 복귀")

    def _drop_usage_limit_holds(self, b) -> None:
        """An operator Retry declares the plan usage limit reset (e.g. the owner reset the tokens): every stated-reset
        wait on this batch's parallel tasks is dropped so they relaunch now. A failure after this Retry is held again."""
        now = self.clock()
        self.store.set(usage_limit_override_key(b["id"]), str(max((r["id"] for r in self.store.runs(b["id"])), default=0)))
        dropped = []
        for row in self.store.task_rows(b["id"]):
            if row["state"] == "SAVED":
                continue
            try:
                data = json.loads(row["data"] or "{}")
            except ValueError:
                continue
            if not isinstance(data, dict) or ("limit_until" not in data and float(data.get("retry_after") or 0) <= now):
                continue
            data.pop("limit_until", None)
            data.pop("retry_after", None)
            self.store.update_task(b["id"], row["task"], data=json.dumps(data, ensure_ascii=False, sort_keys=True))
            dropped.append(row["task"])
        if dropped:
            self.store.log(b["id"], f"운영자 Retry: 사용량 한도 해제 대기를 무시하고 즉시 재개합니다 ({', '.join(dropped)})", "warn")

    def _override_defect(self, b) -> None:
        if b["defect_id"] is not None:
            self.store.update_defect(b["defect_id"], state="OVERRIDDEN",
                                     hold_reason="운영자가 Stop 후 Retry로 수정 반영 없이 직접 재개함")
        self.store.set(f"defect_hold_{b['id']}", "")
        self.store.log(b["id"], "공통 결함 PAUSED를 운영자가 직접 해제 (수정 반영 없음)", "warn")

    @staticmethod
    def _complete_progress(b) -> bool:
        done, total = b["records_done"], b["records_total"]
        return isinstance(done, int) and isinstance(total, int) and total > 0 and done == total

    def _recover_if_merged(self, b, force: bool = False) -> bool:
        """Recover a failed producer batch from its owned PR without starting another AI run.

        Known PRs keep the existing merged-only recovery. A missing PR number is rediscovered only when the producer
        exit is verified or saved record progress is complete. PR ownership is checked independently of worktree
        registration; cleanup separately rechecks merged=true and its worktree safety gates.
        """
        if b["paused_from"] == "CLEANUP" or b["pid"] is not None:
            return False
        verified_exit = self._verified_late_producer_exit(b)
        if not b["pr_number"] and not verified_exit and not self._complete_progress(b):
            return False
        key = f"last_merge_check_{b['id']}"
        if not force and self.clock() - float(self.store.get(key, "0")) < max(self.cfg["poll_seconds"], 60):
            return False
        self.store.set(key, str(self.clock()))
        try:
            if b["pr_number"]:
                info = self.gh.pull(b["pr_number"])
            else:
                info = self._find_recovery_pr(b)
        except Exception as e:
            if b["pr_number"]:
                self.store.log(b["id"], f"오류 배치 머지 재확인 실패(재시도 예정): {e}", "warn")
            else:
                self._fail(b, "ERROR", f"실패 배치의 기존 PR 재발견/머지 확인이 불명확합니다: {e}. "
                           "worktree와 실행 상태를 보존하며 AI를 재실행하지 않습니다.")
                return True
            return force  # an explicit retry must not relaunch while the owned PR state is unknown
        if info is None:
            if self.store.get(f"no_pr_recovery_{b['id']}") != "1":
                self.store.log(b["id"], "완료 기록이 남은 소유 브랜치에서 기존 PR을 찾지 못했습니다. "
                               "AI 재실행 없이 다음 제한 폴링에서 다시 확인합니다.", "warn")
                self.store.set(f"no_pr_recovery_{b['id']}", "1")
            return False
        if not b["pr_number"]:
            if info["merged"]:
                return self._enter_merged(b, info, f"{b['state']} 상태에서 누락 PR 복구")
            return self._handoff_recovered_pr(b, info, "PAUSED/ERROR 상태에서")
        if info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"]:
            self.store.log(b["id"], "PR 소유권이 배치와 일치하지 않아 복구하지 않습니다", "error")
            return True
        if not info["merged"]:
            return force and info.get("state", "").lower() != "open"
        return self._enter_merged(b, info, f"{b['state']} 상태에서")

    def _recover_unrecorded_merge(self, b) -> bool:
        """#14318: a shared-defect pause whose PR was created (the response was lost) and merged before any pass recorded
        it. Only after this batch's data commit, and only a merged PR holding exactly the worktree HEAD ends the pause;
        anything else, a failed lookup included, leaves it to Maintenance."""
        key = f"last_merge_check_{b['id']}"
        if (self.store.get(f"s3_commit_head_{b['id']}") is None
                or self.clock() - float(self.store.get(key, "0")) < max(self.cfg["poll_seconds"], 60)):
            return False
        self.store.set(key, str(self.clock()))
        try:
            info = self._find_recovery_pr(b)
            if info is None or not info["merged"] or info["head_sha"] != self.git.head(Path(b["worktree"])):
                return False
        except Exception as e:
            self.store.log(b["id"], f"PAUSED 배치의 누락 PR 확인 실패(재시도 예정): {e}", "warn")
            return False
        return self._enter_merged(b, info, f"{b['state']} 상태에서 누락 PR 복구")

    def _handoff_recovered_pr(self, b, info, context: str) -> bool:
        """Attach a previously untracked, fully ownership-checked PR without rerunning production."""
        self.store.update(b["id"], pr_number=info["number"], head_sha=info["head_sha"])
        self.store.log(b["id"], f"누락 PR #{info['number']} 재발견 및 소유권 확인 완료 (브랜치 {b['branch']})", "warn")
        b = self.store.batch(b["id"])
        if info["state"] == "open" and not info["merged"]:
            self._to_review(b, info, recovery_note=f"{context} 기존 PR #{info['number']} 재발견; "
                            "기존 리뷰·검증 게이트로 복귀했습니다 (AI 재실행 없음).")
            return True
        if not info["merged"]:
            # Keep the closed PR attached so an operator retry cannot relaunch production and create a duplicate.
            self.store.update(b["id"], state="ERROR", paused_from="WAITING_REVIEW",
                              error=f"PR #{info['number']}이 머지 없이 닫혀 있어 자동 복구하지 않습니다. "
                              "worktree·브랜치를 보존합니다.")
            self.store.log(b["id"], f"재발견한 PR #{info['number']}은 머지 없이 닫힘; 안전 정지", "error")
            return True
        return self._enter_merged(b, info, f"{context} 기존 PR #{info['number']} 확인 후")

    def _completed_fix_run(self, b) -> bool:
        """The last run is a finished FIX run (exit 0) whose completion the Supervisor verified; replies may still be pending."""
        last = self._last_run(b)
        return (last is not None and isinstance(last["kind"], str) and last["kind"].startswith("fix")
                and last["ended_at"] is not None and str(last["exit_status"]) == "0"
                and self.store.get(f"verified_completion_run_{b['id']}") == str(last["id"]) and bool(b["pr_number"]))

    def _verified_fix_exit(self, b) -> bool:
        """The last run is a finished FIX run (exit 0) whose completion evidence the Supervisor recorded."""
        return self._completed_fix_run(b)

    def _verified_late_producer_exit(self, b) -> bool:
        """Only inspect PRs after a terminal producer result, never after a stop or unverified success."""
        if b["pid"] is not None or b["paused_from"] != "PRODUCING":
            return False
        runs = self.store.runs(b["id"])
        if not runs:
            return False
        run = runs[0]
        if not isinstance(run["kind"], str) or not run["kind"].startswith("produce") or run["ended_at"] is None:
            return False
        try:
            code = int(run["exit_status"])
        except (TypeError, ValueError):
            return False
        if code != 0:
            return True
        # Keep completion evidence separate from mutable operator-facing error text. A later GitHub failure can
        # replace that text, but must not revoke proof that this exact producer run passed its completion gate.
        return self.store.get(f"verified_completion_run_{b['id']}") == str(run["id"])

    def _verified_current_producer_exit(self, b, code: int) -> bool:
        if b["pid"] is not None:
            return False
        runs = self.store.runs(b["id"])
        if not runs:
            return False
        run = runs[0]
        try:
            recorded = int(run["exit_status"])
        except (TypeError, ValueError):
            return False
        return (isinstance(run["kind"], str) and run["kind"].startswith("produce")
                and run["ended_at"] is not None and recorded == code)


    def _find_recovery_pr(self, b):
        """Find one owned-branch PR; data batches must also prove their Candidate or shard claim."""
        prs = self.gh.prs_for_branch(b["branch"])
        if not isinstance(prs, list):
            raise RecoveryBlocked("소유 브랜치 PR 조회 결과 형식이 잘못되었습니다")
        if not prs:
            return None
        if len(prs) != 1:
            numbers = ", ".join(str(pr.get("number", "?")) for pr in prs)
            raise RecoveryBlocked(f"소유 브랜치에 PR이 여러 개 있습니다: #{numbers}")
        number = prs[0].get("number")
        if not isinstance(number, int):
            raise RecoveryBlocked("소유 브랜치 PR 번호가 없습니다")
        info = self.gh.pull(number)
        if info.get("number") != number or info.get("head_ref") != b["branch"]:
            raise RecoveryBlocked(f"PR #{number}의 head 브랜치가 배치 소유 브랜치와 다릅니다")
        if b["method"] != MAINTENANCE_METHOD:
            files = self.gh.pull_files(number)
            if b["method"] in REFINE_METHODS:
                try:
                    shard = refine.ops(b).validate_pr(info, files)
                except refine.RefineError as error:
                    raise RecoveryBlocked(str(error)) from error
                if shard != b["shard"]:
                    raise RecoveryBlocked(f"PR #{number}가 {self._stage(b)} 소유 샤드 {b['shard']}와 다릅니다 ({shard})")
            candidates = batches.pr_claims(b, {"number": number, "files": files})
            expected = batches.expected_claim(b)
            # A no-op refinement PR has no files; a cross-shard Stage's PR claims every shard it edits (#9928), its
            # scope already proven by `validate_pr` above.
            stage3_empty_diff = b["method"] in REFINE_METHODS and (files == [] or refine.spec_for(b).cross_shard)
            if not stage3_empty_diff and (candidates.count(expected) != 1 or any(item != expected for item in candidates)):
                raise RecoveryBlocked(f"PR #{number}의 Candidate 파일 소유권이 배치와 일치하지 않습니다 "
                                      f"(기대 {expected}, 확인 {candidates})")
        dup = self._duplicate_claim(b, number)
        if dup:
            raise RecoveryBlocked(f"같은 배치를 다른 열린 PR #{dup}이 점유 — 복구를 중단합니다")
        if info.get("merged"):
            if info.get("state") != "closed":
                raise RecoveryBlocked(f"PR #{number}의 merged/state 값이 상충합니다")
            # The merged PR proves the durable batch/branch/candidate claim. Registration and residual files are
            # checked separately by CLEANUP, which requires a pre-removal proof before resuming partial deletion.
            return info
        wt = Path(b["worktree"])
        if self.git.registered(wt) != b["branch"]:
            raise RecoveryBlocked(f"worktree가 소유 브랜치 {b['branch']}로 등록되어 있지 않습니다")
        self.git.worktree_gitdir(wt)
        local = self.git.head(wt)
        if info.get("state") == "open":
            if local != info.get("head_sha"):
                raise RecoveryBlocked(f"PR #{number} HEAD와 로컬 worktree HEAD가 다릅니다 "
                                      f"({info.get('head_sha')} / {local})")
            remote = self.git.remote_head(b["branch"])
            if remote != local:
                raise RecoveryBlocked(f"PR #{number} HEAD와 원격 소유 브랜치가 다릅니다 "
                                      f"({info.get('head_sha')} / {remote})")
        elif info.get("state") == "closed":
            # Return the owned but unmerged PR so the caller can attach it and prevent a production Retry.
            if local != info.get("head_sha"):
                raise RecoveryBlocked(f"닫힌 PR #{number} HEAD와 로컬 worktree HEAD가 다릅니다 "
                                      f"({info.get('head_sha')} / {local})")
        else:
            raise RecoveryBlocked(f"PR #{number}의 GitHub 상태가 불명확합니다: {info.get('state')!r}")
        return info

    def _enter_merged(self, b, info, reason: str) -> bool:
        self.store.update(b["id"], state="MERGED", pr_number=info["number"], merged=1,
                          head_sha=info["head_sha"], error=None, retries=0, retry_after=None,
                          pause_reason="", defect_id=None)
        self._clear_batch_retry(b["id"])
        self.store.delete(f"pr_create_{b['id']}")
        self.store.log(b["id"], f"{reason} PR #{info['number']} merged=true 확인 → MERGED "
                       "(기존 cleanup worktree 검증으로 인계, AI 재실행 없음)")
        return True

    def _force_stop(self, b) -> None:
        ad = self._adapter(b["producer"])
        if s3parallel.is_parallel(self.store, b):
            self.s3p.stop_workers(b, acknowledge=True)   # the operator's Stop
        if b["pid"] and ad.alive(b["pid"]):
            ad.stop(b["pid"])   # keep the PID: it is cleared only after exit is confirmed
        self.store.set_line(b["producer"], b["method"], run=0, retry_batch=None)  # Stop wins over Retry
        if b["pause_reason"] == "shared_defect":   # the operator took over: no automatic release until a deliberate Retry
            self.store.set(f"defect_hold_{b['id']}", "1")
        self.store.update(b["id"], retry_after=None)
        self._fail(b, "PAUSED", f"{FORCE_STOP_PREFIX}. worktree·브랜치·PR은 보존됨 (프로세스 종료 확인 후 Retry로 재개).")
        self._reap_stopped(self.store.batch(b["id"]))

    # ---- CLEARING: operator-confirmed abandon of one batch ------------------
    def _clear_block(self, b, msg: str) -> None:
        """Teardown stopped safely: keep the CLEARING pin (nothing relaunches) until the operator re-arms Clear."""
        self.store.set_clear(b["id"], status="BLOCKED", error=msg)
        self.store.update(b["id"], error=msg)
        self.store.log(b["id"], f"Clear 중단(보존, 재시도 가능): {msg}", "error")

    def _clear(self, b) -> None:
        """Invariant: nothing is deleted before the AI process is gone and ownership of the worktree, every PR on the
        branch and the remote branch is proven; every step is idempotent, so a restart or retry resumes teardown."""
        req = self.store.clear_request(b["producer"], b["method"], batch_id=b["id"])
        if req is None or req["batch_id"] != b["id"]:
            return self._fail(b, "ERROR", "Clear 요청 기록을 찾을 수 없어 보존합니다.")
        if req["status"] == "BLOCKED":
            return
        ad = self._adapter(b["producer"])
        if s3parallel.is_parallel(self.store, b) and not self.s3p.stop_workers(b):
            return self.store.log(b["id"], f"Clear: 병렬 {self._stage(b)} task AI 프로세스 종료 요청, 종료 확인 대기")
        if b["pid"] is not None:
            if ad.alive(b["pid"]):
                ad.stop(b["pid"])
                return self.store.log(b["id"], "Clear: AI 프로세스 종료 요청, 종료 확인 대기")
            self.store.update(b["id"], pid=None)
            self.store.finish_runs(b["id"], "cleared")
            b = self.store.batch(b["id"])
        try:
            merged = self._clear_teardown(b, req)
        except ResourceFenced:
            raise
        except (CleanupBlocked, GitError, RecoveryBlocked) as e:
            return self._clear_block(b, str(e))
        except Exception as e:
            return self._clear_block(b, f"{type(e).__name__}: {e}")
        if merged is not None:   # merged work is never abandoned: hand it to the regular merged cleanup path
            self.store.drop_clear(b["id"])
            self._enter_merged(b, merged, "Clear 중단: 머지된")

    def _clear_teardown(self, b, req):
        branch, wt = b["branch"], Path(b["worktree"])
        maint = b["method"] == MAINTENANCE_METHOD
        if maint:
            owned = re.fullmatch(rf"maint-{re.escape(str(b['batch']))}(?:-[0-9]+)?", branch)
        elif b["method"] in REFINE_METHODS:   # a refinement Stage names its branch by its spec (`s4-<model>-<shard>`)
            owned = branch == refine.spec_for(b).branch(b["producer"], b["shard"])
        else:
            owned = branch == f"{b['method']}-{b['producer']}-{b['shard']}-{b['batch']}"
        if not owned:
            raise RecoveryBlocked(f"브랜치 {branch!r}가 War Room 소유 이름이 아닙니다")
        if maint:   # the Issue's task row must still point at exactly this execution (never another Issue's)
            row = self.store.maintenance(int(b["batch"])) if str(b["batch"]).isdigit() else None
            if row is None or row["batch_id"] != b["id"]:
                raise RecoveryBlocked(f"Issue #{b['batch']}의 Maintainer 작업 기록이 이 실행을 가리키지 않습니다")
        exists = self.git.verify_owned(wt, branch)
        nums = {p["number"] for p in self.gh.prs_for_branch(branch)} | ({b["pr_number"]} if b["pr_number"] else set())
        for pr in self.gh.open_prs():
            if pr.get("baseRefName") == branch and pr["number"] not in nums:
                raise RecoveryBlocked(f"열린 PR #{pr['number']}이 이 브랜치를 base로 사용합니다")
        infos = []
        for n in sorted(nums):
            info = self.gh.pull(n)
            if info.get("head_ref") != branch:
                raise RecoveryBlocked(f"PR #{n}의 head 브랜치 {info.get('head_ref')!r}가 소유 브랜치와 다릅니다")
            if info["merged"]:
                return info
            infos.append(info)
        open_prs = [i for i in infos if i["state"] == "open"]
        if not maint:   # a Maintainer PR is Issue-scoped: its ownership proof is the head branch checked above
            expected = batches.expected_claim(b)
            for i in open_prs:
                files = self.gh.pull_files(i["number"])
                if b["method"] in REFINE_METHODS:   # #11415: claims ignore non-shard files, so always prove the scope
                    try:
                        shard = refine.ops(b).validate_pr(i, files)
                    except refine.RefineError as error:
                        raise RecoveryBlocked(str(error)) from error
                    if shard != b["shard"]:
                        raise RecoveryBlocked(f"PR #{i['number']}가 {self._stage(b)} 소유 샤드 {b['shard']}와 다릅니다 ({shard})")
                    if refine.spec_for(b).cross_shard:   # its claims name every shard it edits (#9928)
                        continue
                cands = batches.pr_claims(b, {"number": i["number"], "files": files})
                if cands != [expected]:
                    raise RecoveryBlocked(f"PR #{i['number']}의 Candidate 파일 소유권이 배치와 일치하지 않습니다 "
                                          f"(기대 {expected}, 확인 {cands})")
        # Every ownership proof comes BEFORE the first irreversible step: a failing check must never leave a closed PR.
        remote = self.git.remote_head(branch)
        if remote is not None:
            allowed = {i["head_sha"] for i in infos} | ({self.git.head(wt)} if exists else set())
            if remote not in allowed:
                raise RecoveryBlocked(f"원격 브랜치 HEAD {remote[:10]}가 확인된 PR/로컬 HEAD와 다릅니다")
        for i in open_prs:
            self.gh.close_pr(i["number"])
            after = self.gh.pull(i["number"])
            if after["merged"]:
                return after
            if after["state"] == "open":
                raise RecoveryBlocked(f"PR #{i['number']}을 닫지 못했습니다")
            self.store.add_clear_note(b["id"], f"PR #{i['number']} 머지 없이 닫음; ")
            self.store.log(b["id"], f"Clear: PR #{i['number']} 머지 없이 닫음")
        if remote is not None:
            self.git.delete_remote_branch(branch, remote)   # lease: refused if origin moved since the proof above
            if self.git.remote_head(branch) is not None:
                raise RecoveryBlocked("원격 브랜치 삭제를 확인하지 못했습니다")
            self.store.add_clear_note(b["id"], "원격 브랜치 삭제; ")
        self.git.discard_owned(wt, branch)
        self._remove_run_files(b)
        note = self.store.clear_request(b["producer"], b["method"], batch_id=b["id"])["note"]
        what = (f"Maintainer urgent Issue #{b['batch']}" if maint
                else f"{self._stage(b)} 샤드 {b['shard']}" if b["method"] in REFINE_METHODS
                else f"{b['method'].upper()} 배치 {b['shard']}_{b['batch']}")
        self.store.finish_clear(b, f"Clear 완료: {b['producer']}/{control.method_label(b['method'])} {what} "
                                   f"(이전 상태 {req['prior_state']}, 기록 PR {('#' + str(b['pr_number'])) if b['pr_number'] else '없음'}); "
                                   f"{note}worktree·로컬 브랜치·실행 파일 정리")
        return None

    def _remove_run_files(self, b) -> None:
        logs = self.paths.logs.resolve()
        files = {Path(f) for r in self.store.runs(b["id"]) for f in (r["log_file"], r["exit_file"]) if f}
        files |= {Path(f) for f in (b["log_file"], b["exit_file"]) if f}
        files |= {f.with_name(f.name + ".prompt") for f in files if f.suffix == ".log"}   # oversized prompt (#6920)
        files |= set(logs.glob(f"batch-{b['id']}-*.log")) | set(logs.glob(f"batch-{b['id']}-*.exit"))
        files |= set(logs.glob(f"batch-{b['id']}-*.log.prompt"))
        for f in files:
            if f.parent.resolve() == logs and f.name.startswith(f"batch-{b['id']}-"):
                f.unlink(missing_ok=True)

    # ---- PREPARE -------------------------------------------------------
    def _blocked(self, ln, msg: str) -> None:
        self.store.set_line(ln["model"], ln["method"], blocked=msg, run=0)
        self.store.log(None, msg, "error", line=f"{ln['model']}/{ln['method']}")

    def _prepare_new(self, ln) -> None:
        model, method = ln["model"], ln["method"]
        reg = registry(self.cfg)
        if model not in reg:
            return self._blocked(ln, f"시작 차단: 등록되지 않은 모델 {model!r}")
        if model in registry_problems(self.cfg):
            return self._blocked(ln, "시작 차단: " + registry_problems(self.cfg)[model])
        if method in REFINE_METHODS and (why := refine_problem(self.cfg, model)):   # fail closed here too, not only in Start
            return self._blocked(ln, "시작 차단: " + why)
        # A refinement shard's Stage (and so its `assignments.<role>`) is known only once it is selected, and is proven
        # there before any batch exists.
        key, line = f"line:{model}:{method}:prepare", f"{model}/{method}"
        if not self._transient_due(key):
            return   # a retryable lookup is backing off: the Line stays exactly as the operator left it
        d = auth.diagnose(self.runner, self.env, self.cfg["repo"], self.cfg["expected_account"])
        if d.get("transient"):
            return self._transient_wait(key, d["transient"], line=line)
        if not d["ok"]:
            return self._blocked(ln, "시작 차단: " + "; ".join(d["problems"]))
        if (problem := self._adapter_problem(model)):
            return self._blocked(ln, "시작 차단: " + problem)
        if self._stop_requested():
            return   # STOPPING landed while this Line was being checked: no Git work and no claim start after it
        if method in REFINE_METHODS:
            return self._prepare_new_stage3(ln)
        return self._blocked(ln, f"시작 차단: 지원하지 않는 Line {method!r} (#9933)")

    def _prepare_new_stage3(self, ln) -> None:
        """Select the strict successor of the latest merged production PR of the first unfinished refinement Stage.

        Refinement Stages (S4, ...) share this line and run in order: a Stage starts only once every shard of the Stage
        before it is done. The first new shard of S4 and D1 checks the kept Stage 3 completion records (#10357)."""
        # The Drop line (D1, ... #10171) is a second line of the same engine: it selects among its own Stages and sees
        # only its own batches, so it runs beside the Refinement line.
        model, method = ln["model"], ln["method"]
        base, line = self.cfg["base_branch"], f"{model}/{method}"
        key = f"line:{model}:{method}:prepare"
        wait_key, poll_key = f"{method}_wait_{model}", f"{method}_poll_{model}"
        if self.store.get(wait_key) and self.clock() - float(self.store.get(poll_key, "0")) < self.cfg["poll_seconds"]:
            return
        if not self._transient_due(key):
            return
        all_batches = self.store.all_batches()
        s3_batches = [b for b in all_batches if b["method"] == method]   # this line's batches only
        occupied = next((b for b in s3_batches if b["state"] != "COMPLETE"), None)
        spec = refine.spec_for(occupied) if occupied else refine.stages(method)[0]
        try:
            if occupied:
                choice = refine.Choice("wait", note=f"{spec.label} 샤드 {occupied['shard']} 작업 점유")
            else:
                # #10512: a Stage whose final shard is complete (`<id>_ok_<its last shard>`: its merged-and-verified PR or its
                # official no-change completion, reachable only after every earlier shard in sequence) is skipped
                # without any PR lookup; only the first unfinished Stage selects its next shard.
                choice = refine.Choice("done")
                for spec in refine.stages(method):
                    if self.store.get(spec.ok_key(spec.final_shard)):
                        continue
                    latest = self.gh.latest_refine_production(base, spec)
                    sha = self.git.fetch_base(base)
                    if latest and not self.git.is_ancestor(latest["merge_commit_sha"], sha):
                        choice = refine.Choice("wait", note=f"최근 {spec.label} 머지의 master 반영 대기")
                        break
                    choice = refine.ops_for(spec).choose(
                        kv=self.store, open_prs=self.gh.open_prs(), stage3_batches=s3_batches, latest_pr=latest,
                        pin=ln["shard_pin"] if ln["mode"] == "single" else "")
                    break
        except TRANSIENT as error:
            return self._transient_wait(key, error, line=line)
        except Exception as error:
            return self._blocked(ln, f"{spec.label} 샤드 선정 실패: {error}")
        self._transient_clear(key, line=line)
        if choice.status == "wait":
            if self.store.get(wait_key) != choice.note:
                self.store.log(None, f"{spec.label} 대기: {choice.note}", line=line)
            self.store.set(wait_key, choice.note)
            return self.store.set(poll_key, str(self.clock()))
        self.store.set(wait_key, "")
        if choice.status in ("done", "unready"):
            self.store.set_line(model, method, run=0, shard_pin="")
            note = "등록된 모든 정제 Stage의 전체 샤드 생산이 완료되었습니다." if choice.status == "done" else choice.note
            return self.store.log(None, note, line=line)
        # The selected Stage's own profile, proven before the batch exists: a missing `assignments.<role>` blocks only
        # this line (never borrows another Stage's profile); the pin proven here is the one its runs resolve to.
        if why := refine_problem(self.cfg, model, spec.role):
            return self._blocked(ln, f"{spec.label} 시작 차단: {why}")
        problem = self._preflight_role(model, spec.role)
        if problem and problem.startswith(PREFLIGHT_PENDING):
            return
        if problem:
            return self._blocked(ln, f"{spec.label} 시작 차단: {problem}")
        shard = choice.shard
        branch = spec.branch(model, shard)
        wt = self.paths.worktrees / spec.worktree_name(shard)
        try:
            bid = self.store.create_batch(method=method, producer=model, shard=shard, batch=spec.tag, branch=branch,
                                          worktree=str(wt), model_tier=ln["model_tier"], from_run=True,
                                          shard_pin=shard if ln["mode"] == "single" else None,
                                          run_kind="s3_chunk_new",
                                          kv={"s3_mode_{id}": refine.PARALLEL}
                                          if self.parallel_new_s3 else None)   # same transaction as the batch row
        except LineNotRunnable:
            return
        except LineBusy as error:
            return self.store.log(None, str(error), "warn", line=line)
        self.store.log(bid, f"{spec.label} 샤드 {shard} 선정, 단일 PR 청크 편집을 준비합니다")
        self._prepare_existing(self.store.batch(bid))


    def _adapter_problem(self, producer: str) -> str | None:
        """Start is refused, never redirected, when this build has no adapter for the producer's CLI."""
        name = registry(self.cfg)[producer]["adapter"]
        if isinstance(self.adapter, dict) and name not in self.adapter:
            return f"{adapter_label(name)} CLI 어댑터가 이 War Room 빌드에 없습니다 — 다른 CLI로 대신 실행하지 않습니다."
        return None

    def _preflight_run(self, producer: str, run: RunSpec) -> str | None:
        """Fail closed before any process starts: the CLI must be able to run exactly this pinned RunSpec."""
        if problem := self._adapter_problem(producer):
            return problem
        return self._adapter(producer).preflight(self.runner, self.env, [run])

    def _preflight_role(self, producer: str, role: str) -> str | None:
        """Preflight of a not-yet-created batch: the pin `role` resolves to (a selected refinement Stage)."""
        try:
            run = run_spec(self.cfg, producer, role)
        except ValueError as e:
            return str(e)
        return self._preflight_run(producer, run)

    def batch_run(self, b) -> tuple[RunSpec | None, str | None]:
        """(the RunSpec this batch's next session runs with, why it must not start). The one resolution every launch
        path (serial, review FIXING, Retry/Resume, parallel chunks) uses: the batch's own Stage role (`role_for`),
        proven by preflight on exactly the returned RunSpec, which is then the one spawned."""
        if b["method"] in REFINE_METHODS and (problem := refine_problem(self.cfg, b["producer"])):
            return None, problem
        try:
            run = self._run(b)
        except ValueError as e:
            return None, str(e)
        return run, self._preflight_run(b["producer"], run)

    def _launch_env(self, b, kind: str, base_env: dict | None = None) -> dict:
        """Add run-specific worker environment without inheriting chunk restrictions into finalization."""
        env = dict(self.env if base_env is None else base_env)
        env.pop("WARROOM_SUPERVISOR_STATE_DB", None)
        env.pop("WARROOM_SUPERVISOR_BATCH_ID", None)
        env.pop("WARROOM_STAGE2_CHUNK", None)
        env.pop("WARROOM_GIT_EXECUTABLES", None)
        env.pop("WARROOM_PROTECTED_PATHS", None)
        env.pop("WARROOM_ANSWER_ONLY", None)
        # Chunk runs suppress auto-loaded AGENTS.md and web lookup. Execution rules stay adapter-specific; Codex keeps
        # the operator's configured permission profile, while answer-only results are judged by their output contract.
        # `WARROOM_STAGE2_CHUNK` keeps its historical name: the adapters read it for every chunk run.
        if b["method"] in REFINE_METHODS and isinstance(kind, str) and kind.startswith("s3_chunk_"):
            env["WARROOM_STAGE2_CHUNK"] = "1"
            git_executables = set()
            for entry in env.get("PATH", os.defpath).split(os.pathsep):
                candidate = Path(entry or os.curdir).expanduser() / "git"
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    git_executables.update((str(candidate.absolute()), str(candidate.resolve())))
            env["WARROOM_GIT_EXECUTABLES"] = json.dumps(sorted(git_executables))
            env["WARROOM_PROTECTED_PATHS"] = json.dumps([
                str(self.paths.git_admin_dir.resolve()), str((Path(b["worktree"]) / ".git").resolve()),
            ])
        return env

    def _prepare_existing(self, b) -> None:
        if self._pending_gate(b):
            return
        self._guarded(b, "prelaunch", self._prepare_existing_do, entrypoint="prepare_existing")

    def _prepare_existing_do(self, b) -> None:
        wt = Path(b["worktree"])
        try:
            if not wt.exists():
                self.git.fetch_base(self.cfg["base_branch"])
                self.git.create_worktree(wt, b["branch"], self.cfg["base_branch"])
            elif self.git.registered(wt) != b["branch"]:
                return self._fail(b, "ERROR", f"worktree가 있지만 소유 확인 불가: {wt}")
        except TRANSIENT:
            raise
        except (GitError, ValueError) as e:
            return self._fail(b, "ERROR", f"worktree 준비 실패: {e}")
        if b["method"] == MAINTENANCE_METHOD:
            if problem := self.maint.write_incident_evidence(b):
                return self._fail(b, "ERROR", problem)
        if b["method"] in REFINE_METHODS:
            return self._launch_stage3_next(b)
        self._launch(b, "produce")

    def _launch_stage3_next(self, b) -> None:
        if s3parallel.is_parallel(self.store, b):   # the mode was fixed with the batch row (#3149)
            if s3parallel.plan_state(self.store, b) == "closed":
                return self._guarded(b, "prelaunch", self.s3p.continue_after_close, entrypoint="launch_stage3_next")
            return self._guarded(b, "prelaunch", self.s3p.begin, entrypoint="launch_stage3_next")
        self._guarded(b, "prelaunch", lambda current: self._launch(current, "s3_chunk_new"),
                      entrypoint="launch_stage3_next")

    @_single_launch_scope
    def _relaunch_stage3_chunk(self, b) -> None:
        """Resume this exact unsaved chunk or accept its one saved checkpoint advance; never select a new shard."""
        try:
            if self.git.registered(Path(b["worktree"])) != b["branch"]:
                return self._fail(b, "ERROR", f"{self._stage(b)} worktree가 소유 브랜치에 등록되어 있지 않습니다. 보존합니다.")
            if self.git.dirty(b["worktree"]).strip():
                return self._fail(b, "ERROR", f"{self._stage(b)} 재시도 전 추적 파일 변경이 있어 보존합니다.")
            if self._find_recovery_pr(b) is not None:
                return self._fail(b, "ERROR", f"{self._stage(b)} 청크 중 예상하지 않은 소유 PR이 있어 재실행을 중단합니다. 보존합니다.")
        except TRANSIENT:
            raise
        except Exception as error:
            return self._fail(b, "ERROR", f"{self._stage(b)} 재시도 전 worktree/PR 확인 실패: {error}. 보존합니다.")
        raw = self.store.get(refine.run_start_key(b["id"]))
        if raw is not None:
            problem = self._stage3_chunk_boundary_problem(b)
            if problem:
                return self._fail(b, "ERROR", problem)
            baseline = json.loads(raw)
            if baseline.get("view") is None:
                if self._stage3_chunk_saved(b):
                    return self._fail(b, "ERROR", f"view 스냅샷이 없는 구 {self._stage(b)} 실행에서 checkpoint가 진행됐습니다. 저장 응답의 원본을 증명할 수 없어 다음 청크로 진행하지 않고 보존합니다.")
                return self._stage3_fallback_for_missing_view(b)
            if not isinstance(baseline["view"], dict):
                return self._fail(b, "ERROR", f"{self._stage(b)} 실행 시작 read-chunk view 스냅샷이 손상되었습니다. worktree와 응답을 보존합니다.")
            if baseline.get("answer_invalidated"):
                if self._stage3_chunk_saved(b):
                    return self._fail(b, "ERROR", f"입력 view 변경으로 응답이 무효화된 {self._stage(b)} 청크가 이미 저장됐습니다. checkpoint와 결과를 보존합니다.")
                try:
                    current_view = refine.ops(b).read_chunk(self.runner, self.env, b["worktree"], b["shard"])
                except TRANSIENT:
                    raise
                except Exception as error:
                    return self._fail(b, "ERROR", f"Maintainer 통합 후 현재 {self._stage(b)} 청크 재준비를 확인하지 못했습니다: {error}. 보존합니다.")
                if current_view != baseline["view"] or current_view.get("chunk") != baseline.get("chunk"):
                    return self._fail(b, "ERROR", f"Maintainer 통합 후 {self._stage(b)} 청크 view가 재결속된 기준과 달라 재사용/재생성을 중단합니다. 보존합니다.")
                try:
                    if self._find_recovery_pr(b) is not None:
                        return self._fail(b, "ERROR", f"{self._stage(b)} 청크 재준비 전에 예상하지 않은 소유 PR이 있어 중단합니다. 보존합니다.")
                except TRANSIENT:
                    raise
                except Exception as error:
                    return self._fail(b, "ERROR", f"{self._stage(b)} 청크 재준비 전 PR 소유권 확인 실패: {error}. 보존합니다.")
                self.store.log(b["id"], f"Maintainer 통합으로 {self._stage(b)} 청크 {baseline['chunk']} 입력 view가 바뀌어 이전 답변을 폐기하고 같은 미완료 청크만 새 세션으로 준비합니다.", "warn")
                self.store.update(b["id"], session_id=None)
                return self._launch(self.store.batch(b["id"]), "s3_chunk_fallback_new")
        if self._stage3_chunk_saved(b):
            if problem := self._saved_chunk_identity_problem(b):
                return self._fail(b, problem[0], f"저장된 {self._stage(b)} 청크의 실행 소유권/핀 확인 실패: {problem[1]}")
            self.store.log(b["id"], f"이전 실행의 현재 {self._stage(b)} 청크 저장을 확인했습니다. 재생산하지 않고 다음 청크로 진행합니다.")
            self.store.delete(refine.run_start_key(b["id"]))
            self.store.update(b["id"], session_id=None, retries=0, retry_after=None, error=None)
            return self._launch_stage3_next(self.store.batch(b["id"]))
        if raw is not None:
            if b["run_kind"] == "s3_chunk_fallback_new":
                return self._fail(b, "PAUSED", f"해당 {self._stage(b)} 청크의 허용된 새 세션도 완료되지 않았습니다. 추가 AI 재호출 없이 상태를 보존합니다.")
            latest_run = next(iter(self.store.runs(b["id"])), None)
            submit_failures = int(latest_run["submit_failures"] or 0) if latest_run else 0
            if submit_failures >= 2:
                return self._fail(b, "ERROR", f"정규화한 {self._stage(b)} 응답도 strict save-chunk가 거부했습니다. AI 재호출 없이 worktree와 응답을 보존합니다.")
            answer = self._adapter(b["producer"]).final_answer(Path(b["log_file"])) if b["log_file"] else None
            if answer is not None:
                if problem := self._saved_chunk_identity_problem(b):
                    self.store.log(b["id"], f"보존된 {self._stage(b)} 응답 소유권을 확인하지 못해 현재 청크만 새 세션으로 전환합니다: {problem[1]}", "warn")
                else:
                    self.store.log(b["id"], f"보존된 {self._stage(b)} 응답과 청크 소유권을 확인했습니다. AI 재호출 없이 결정 정규화와 strict 저장을 다시 수행합니다.", "warn")
                    return self._run_ok_stage3_chunk(self.store.batch(b["id"]))
            else:
                self.store.log(b["id"], f"보존된 {self._stage(b)} 최종 응답이 없어 현재 미완료 청크만 새 세션으로 생성합니다.", "warn")
            self.store.update(b["id"], session_id=None, run_kind="s3_chunk_fallback_new")
            return self._launch(self.store.batch(b["id"]), "s3_chunk_fallback_new")
        else:
            # A failed launch can occur before a chunk baseline is saved. Start only from a clean owned worktree;
            # `_launch` will create/validate the checkpoint and pin the exact current next chunk.
            kind = "s3_chunk_new"
        return self._launch(b, kind)

    def _stage3_chunk_saved(self, b) -> bool:
        raw = self.store.get(refine.run_start_key(b["id"]))
        if raw is None:
            return False
        try:
            baseline = json.loads(raw)
            if (not isinstance(baseline, dict) or not isinstance(baseline.get("checkpoint"), dict)
                    or baseline.get("chunk") != refine.next_chunk(baseline["checkpoint"])):
                return False
            after = refine.ops(b).checkpoint(b["worktree"], b["shard"])
            return refine.chunk_saved_since(baseline["checkpoint"], after)
        except (OSError, ValueError, KeyError, TypeError, refine.RefineError):
            return False

    def _stage3_chunk_boundary_problem(self, b, base_override: dict | None = None) -> str | None:
        raw = json.dumps(base_override) if base_override is not None else self.store.get(refine.run_start_key(b["id"]))
        if raw is None:
            return f"{self._stage(b)} 청크 실행 기준이 없어 재개를 중단합니다. worktree를 보존합니다."
        try:
            baseline = json.loads(raw)
            if (not isinstance(baseline, dict) or baseline.get("branch") != b["branch"]
                    or baseline.get("worktree") != str(b["worktree"])
                    or baseline.get("chunk") != refine.next_chunk(baseline.get("checkpoint", {}))):
                return f"{self._stage(b)} 청크 실행 기준이 손상되었거나 다른 실행을 가리킵니다. worktree를 보존합니다."
            wt = Path(b["worktree"])
            if self.git.registered(wt) != b["branch"]:
                return f"{self._stage(b)} worktree가 소유 브랜치에 등록되어 있지 않습니다. 보존합니다."
            if self.git.head(wt) != baseline.get("head"):
                return f"{self._stage(b)} AI 실행 중 worktree HEAD가 바뀌었습니다. 보존합니다."
            if self.git.remote_head(b["branch"]) != baseline.get("remote_head"):
                return f"{self._stage(b)} AI 실행 중 원격 브랜치가 바뀌었습니다. 보존합니다."
            if self.git.dirty(wt).strip():
                return f"{self._stage(b)} AI가 Git 추적 파일을 변경했습니다. 결정 파일로 받아들이지 않고 보존합니다."
            current = refine.ops(b).checkpoint(wt, b["shard"])
            original = baseline["checkpoint"]
            if current is None or (current != original and not refine.chunk_saved_since(original, current)):
                return f"{self._stage(b)} checkpoint가 실행 시작 상태와 다릅니다. 변경을 Keep-all로 가리지 않고 보존합니다."
        except TRANSIENT:
            raise
        except Exception as error:
            return f"{self._stage(b)} 실행 경계를 확인하지 못했습니다: {error}. 보존합니다."
        return None

    def _stage3_fallback_for_missing_view(self, b) -> None:
        """Discard an unbound legacy answer and start this exact chunk once with a saved view."""
        if b["run_kind"] == "s3_chunk_fallback_new":
            return self._fail(b, "PAUSED", f"새 {self._stage(b)} fallback 실행 기준에 read-chunk view가 없습니다. 추가 AI 재호출 없이 상태를 보존합니다.")
        with self.launch_gate.permit():
            self.store.log(b["id"], f"기존 {self._stage(b)} 실행에 원본 read-chunk view 스냅샷이 없어 보존 응답을 폐기하고 현재 청크만 새 세션으로 처리합니다.", "warn")
            self.store.update(b["id"], session_id=None, run_kind="s3_chunk_fallback_new")
            return self._launch(self.store.batch(b["id"]), "s3_chunk_fallback_new")

    def _run_ok_stage3_chunk(self, b) -> None:
        if problem := self._stage3_chunk_boundary_problem(b):
            return self._fail(b, "ERROR", problem)
        try:
            baseline = json.loads(self.store.get(refine.run_start_key(b["id"])) or "{}")
            chunk = baseline["chunk"]
            if baseline.get("view") is None:
                if self._stage3_chunk_saved(b):
                    return self._fail(b, "ERROR", f"view 스냅샷이 없는 구 {self._stage(b)} 실행에서 checkpoint가 진행됐습니다. 저장 응답의 원본을 증명할 수 없어 다음 청크로 진행하지 않고 보존합니다.")
                info = self._find_recovery_pr(b)
                if info is not None:
                    raise refine.RefineError(f"청크 실행 중 소유 PR #{info['number']}이 발견되었습니다")
                return self._stage3_fallback_for_missing_view(b)
            if not isinstance(baseline["view"], dict):
                raise refine.RefineError(f"{self._stage(b)} 실행 시작 read-chunk view 스냅샷이 손상되었습니다")
            if self._stage3_chunk_saved(b):
                info = self._find_recovery_pr(b)
                if info is not None:
                    raise refine.RefineError(f"저장 청크 진행 중 소유 PR #{info['number']}이 발견되었습니다")
                saved = {"chunk": chunk}
                after = refine.ops(b).checkpoint(b["worktree"], b["shard"])
            else:
                info = self._find_recovery_pr(b)
                if info is not None:
                    raise refine.RefineError(f"청크 실행 중 소유 PR #{info['number']}이 발견되었습니다")
                answer = self._adapter(b["producer"]).final_answer(Path(b["log_file"]))
                view = refine.ops(b).read_chunk(self.runner, self.env, b["worktree"], b["shard"])
                original_view = baseline["view"]
                if original_view != view:
                    raise refine.RefineError("read-chunk view가 실행 시작 시 저장한 결정 기준과 다릅니다")
                context = refine.spec_for(b).rule.decision_context(original_view, chunk)
                normalized, warnings = refine.spec_for(b).rule.normalize_decisions(answer, chunk, context)
                if warnings:
                    self.store.log(b["id"], f"{self._stage(b)} 청크 {chunk} 판정 정규화: {'; '.join(warnings)}", "warn")
                saved = refine.ops(b).save_chunk(self.runner, self.env, b["worktree"], b["shard"], chunk, normalized)
                after = refine.ops(b).checkpoint(b["worktree"], b["shard"])
                if saved.get("chunk") != chunk or not refine.chunk_saved_since(baseline["checkpoint"], after):
                    raise refine.RefineError("save-chunk 결과가 checkpoint를 정확히 한 청크만 진행시키지 않았습니다")
            progress = refine.progress(after)
        except TRANSIENT:
            raise
        except (OSError, ValueError, KeyError, TypeError, RecoveryBlocked, DuplicateClaim, refine.RefineError) as error:
            self.store.add_submit_failure(b["id"])
            return self._fail(b, "ERROR", f"{self._stage(b)} 청크 응답을 저장하지 못했습니다. worktree와 로그를 보존합니다: {error}")
        self.store.delete(refine.run_start_key(b["id"]))
        self.store.update(b["id"], session_id=None, retries=0, retry_after=None, error=None,
                          progress_kind="chunks", progress_done=progress[0], progress_total=progress[1])
        self.store.log(b["id"], f"{self._stage(b)} 청크 {saved.get('chunk', chunk)} 저장 ({progress[0]}/{progress[1]}). 다음 청크는 새 세션에서 시작합니다.")
        return self._launch_stage3_next(self.store.batch(b["id"]))

    @staticmethod
    def _stage3_cli_crash(outcome) -> bool:
        """Only a repeated project-code runtime exception can enter the shared Maintainer route.

        Structured rows/accounting failures are data or editorial verification findings. Unclassified command failures
        stay local unless their evidence identifies an uncaught exception in the shared Relation CLI itself.
        """
        code = getattr(outcome, "code", None)
        detail = str(getattr(outcome, "tail", "") or "")
        lowered = detail.lower()
        if (type(code) is not int or code in (0, 2, 124, 127)
                or not re.search(r"\b(?:TypeError|ReferenceError|SyntaxError|RangeError|AssertionError|ERR_ASSERTION)\b", detail)
                or not re.search(r"scripts/relation/", detail)):
            return False
        return not any(token in lowered for token in (
            "permission denied", "eacces", "eperm", "unauthorized", "authentication", "rate limit",
            "timed out", "timeout", "network", "module not found", "cannot find module", "command not found",
        ))

    def _replay_before_pr(self, b, wt: Path, head: str) -> str:
        """A cross-shard Stage PR (S4) edits most shards' Relation files, so a single-shard PR (D1) merged after its work
        base always meets it: replayed only after review, that costs a second verify and a re-review. Before the first
        push, bring the latest master in by the same relation-key replay; finalize then verifies and submits that HEAD
        once. Nothing happens when master has not moved, shares no changed shard data file with this commit or the
        branch was already pushed; a replay that cannot run leaves the commit as it was for the ordinary review replay."""
        spec = refine.spec_for(b)
        if not spec.cross_shard or self.git.remote_head(b["branch"]) is not None:
            return head
        base_ref = self.cfg["base_branch"]
        tip = self.git.fetch_base(base_ref)
        if self.git.contains(wt, tip):
            return head
        common = self.git.merge_base(wt, head, tip)
        ours = set(self.git.changed_between(common, head))
        data = lambda paths: {p for p in paths if Git._DATA_FILE.fullmatch(p)}
        if not data(ours) & data(self.git.changed_between(common, tip)):
            return head
        try:
            new_head, report = self.git.replay_relation_merge(wt, b["branch"], base_ref, tip, spec.scope(b["shard"], ours),
                                                              relations_only=spec.relations_only,
                                                              drops_only=spec.replay_drops_only)
        except IntegrationBlocked as error:
            self.store.log(b["id"], f"PR 전 최신 master relation replay를 건너뜁니다(리뷰 중 replay로 처리): {error}", "warn")
            return head
        conflicts = report.get("conflicts")
        if conflicts is None:
            conflicts = [c for file in report.get("files") or [] for c in file.get("conflicts") or []]
        self.store.log(b["id"], f"PR 전 최신 master {tip[:10]}를 관계 키 replay로 반영: {head[:10]} -> {new_head[:10]}"
                       + (f"; 최신 값 유지 {len(conflicts)}건: {', '.join(conflicts[:10])}" if conflicts else ""))
        return new_head

    def _own_prepr_replay(self, b, wt: Path, committed: str, head: str) -> bool:
        """True iff HEAD is this finalize's pre-PR replay of the recorded data commit, read from Git alone (a stop right
        after the merge commit, or after its push but before the PR, leaves no other record): not pushed or pushed
        exactly as HEAD, a merge whose first parent is that commit, whose second parent is on the base branch, and which
        adds only this Stage's data files over that base commit."""
        spec = refine.spec_for(b)
        if (not spec.cross_shard or self.git.remote_head(b["branch"]) not in (None, head)
                or self.git.commit_parent(wt) != committed
                or not self.git.contains_on_base(f"{head}^2", self.cfg["base_branch"])):
            return False
        changed = set(self.git.changed_between(f"{head}^2", head))
        return not changed - spec.scope(b["shard"], changed)

    def _stage3_finalize_verify(self, b, head: str) -> str | None:
        """Verify this exact Stage 3 commit; return an error or reported after a proven shared CLI crash."""
        verify, command = self._refine_verify_call(b, head)
        first = verify()
        if first.ok:
            return None
        if first.failure is not None:
            return f"{self._stage(b)} shard verify에서 데이터/편집 검증 오류가 확인됐습니다 (HEAD {head[:10]}): {first.tail}"
        second = verify()
        same_failure = (not second.ok and second.failure is None and first.code == second.code
                        and first.tail == second.tail)
        if not same_failure or not self._stage3_cli_crash(first):
            detail = second.tail if not same_failure else first.tail
            return (f"{self._stage(b)} shard verify 실패를 공통 코드 결함으로 확인하지 못했습니다 "
                    f"(HEAD {head[:10]}, 재현 일치={same_failure}): {detail}")

        fingerprint = hashlib.sha256(f"{head}\n{command}\n{first.code}\n{first.tail}".encode("utf-8")).hexdigest()[:16]
        report = {
            "version": 1,
            "defect_class": f"stage3-verify-cli-{b['shard']}",
            "summary": f"{self._stage(b)} 샤드 {b['shard']} verify가 같은 HEAD에서 Relation CLI runtime exception으로 두 번 실패했습니다.",
            "failing_cases": [f"HEAD {head}; {command}; exit {first.code}; {first.tail}"],
            "reproduction": f"{command} at HEAD {head}; 두 번 실행해 exit {first.code}와 동일 오류를 확인했습니다.",
            "suspected_layer": f"{command} (uncaught project-code runtime exception)",
            "root_cause": "공식 verify 명령이 코드 예외로 종료했습니다. Maintainer가 공유 CLI/검증기 원인을 조사해야 합니다.",
            "scope": f"{self._stage(b)} 최종화, shard {b['shard']}; 동일 명령과 오류를 재현한 HEAD {head}.",
            "proposed_fix": "예외를 발생시킨 공유 CLI/검증기 원인을 수정하고 재현 회귀를 추가합니다.",
            "regression": f"HEAD {head}의 {command}에서 관찰된 예외를 old-fails/new-passes로 재현합니다.",
        }
        event_key = f"stage3-verify:{b['id']}:{head}:{fingerprint}"
        self.maint.report(b, "report", event_key, json.dumps(report, ensure_ascii=False, sort_keys=True))
        current = self.store.batch(b["id"])
        if current["state"] == "PAUSED" and current["pause_reason"] == "shared_defect":
            self.store.log(b["id"], f"{self._stage(b)} shard verify의 공통 CLI 예외를 같은 HEAD에서 재현해 기존 Maintainer 경로로 이관했습니다 ({command}).", "warn")
            return "reported"
        return f"{self._stage(b)} verify의 재현된 CLI 오류를 Maintainer 경로에 등록하지 못했습니다. worktree를 보존합니다."

    def _refine_verify_call(self, b, head: str, base: str | None = None):
        """The exact-commit verify of a refinement batch's Stage, and its command for reports: the Stage CLI's own verify
        (S4, D1; #10330) over the PR's change `base`..`head` — by default the merge base with the base branch; after
        merge, the merged change itself."""
        spec = refine.spec_for(b)
        if base is None:
            base = self.git.merge_base(Path(b["worktree"]), head, f"origin/{self.cfg['base_branch']}")
        judgments = Path(b["worktree"]) if spec.verify_judgments else None   # D1: its kept judgments (#10171)
        return (lambda: self.git.verify_refine_outcome(head, spec.cli, b["shard"], base, judgments=judgments),
                f"node {spec.cli} verify --shard {b['shard']} --base {base}"
                + (f" --judgments {judgments}" if judgments else ""))

    def _refine_verify(self, b, head: str) -> tuple[bool, str]:
        """(ok, tail) of the exact-commit verify."""
        outcome = self._refine_verify_call(b, head)[0]()
        return outcome.ok, outcome.tail

    def _refine_no_change(self, b, head: str, result: dict) -> None:
        """#9928: every chunk is saved and the official apply changed nothing. Verify the unchanged HEAD, record the
        shard's completion (`<id>_nochange_SSS`, the produced shard only) and clean up without a commit or PR."""
        spec, wt = refine.spec_for(b), Path(b["worktree"])
        if self.git.registered(wt) != b["branch"] or self.git.dirty(wt).strip():
            raise GitError(f"{self._stage(b)} 무변경 완료 전 worktree 소유권·clean 상태를 확인하지 못했습니다")
        verify = self._stage3_finalize_verify(b, head)
        if verify == "reported":
            return
        if verify:
            raise GitError(verify)
        self.store.set(spec.nochange_key(b["shard"]), head)
        self.store.set(spec.ok_key(b["shard"]), head)
        self.store.log(b["id"], f"{self._stage(b)} 샤드 {b['shard']} 무변경 완료: {spec.no_change_summary(result)}, "
                       f"비용 {prbody.run_cost(self.store.runs(b['id'])) or '미측정'}. commit·PR 없이 정리합니다.")
        self.store.update(b["id"], state="CLEANUP", run_kind=None, pid=None)

    def _stage3_log_repair_conflicts(self, b, result: dict) -> None:
        conflicts = result.get("repair_conflicts", [])
        if not conflicts:
            return
        details = []
        for item in conflicts:
            conflict = item["conflict"]
            if conflict["kind"] == "other_shard_relation":
                origin = "다른 샤드 승인 Relation"
            elif conflict["kind"] == "surviving_relation":
                origin = f"기존 Relation row {conflict['relation_row']}"
            else:
                origin = f"앞서 선택한 Link Repair row {conflict['relation_row']}"
            details.append(
                f"row {item['relation_row']} {item['source_sense_id']}↔{item['target_sense_id']} "
                f"(중복 상대: {origin} {conflict['source_sense_id']}↔{conflict['target_sense_id']})"
            )
        self.store.log_once(b["id"], "중복 ID pair Link Repair를 text-only로 보존: " + "; ".join(details))

    def merge_order_blocker(self, b):
        """The cross-shard Stage PR this batch's finalize waits for, or None.

        Such a PR (S4) edits the Relation files of most shards, so every single-shard PR merged meanwhile (D1) conflicts
        with it, and its replay takes longer than the gap between those merges: it never reaches CI or merge. A
        single-shard batch without a PR therefore waits while one is in review. The wait is bounded once per waited-for
        PR, so a PR that stays unmerged cannot stop the other line."""
        if b["method"] not in REFINE_METHODS or b["pr_number"] or refine.spec_for(b).cross_shard:
            return None
        for other in self.store.incomplete_batches():
            if (other["method"] not in REFINE_METHODS or other["state"] != "WAITING_REVIEW" or not other["pr_number"]
                    or control.retired(other, self.cfg) or not refine.spec_for(other).cross_shard):
                continue
            key = f"merge_order_{other['id']}"
            since = self.store.get(key)
            if since is None:
                since = str(self.clock())
                self.store.set(key, since)
            if self.clock() - float(since) < MERGE_ORDER_HOLD_SECONDS:
                return other
        return None

    def _stage3_finalize(self, b) -> None:
        if self._finalization_held(b, "s3_finalize"):
            return
        self._guarded(b, "finalize", self._stage3_finalize_do)

    def _stage3_finalize_do(self, b) -> None:
        """Apply all persisted chunk edits, verify and submit the shard's single bounded data PR."""
        wt = Path(b["worktree"])
        self.store.update(b["id"], state="PRODUCING", pid=None, run_kind="s3_finalize", error=None)
        spec = refine.spec_for(b)
        label = registry(self.cfg)[b["producer"]].get("label", b["producer"])
        title = spec.title_for(label, b["shard"])
        try:
            info = self._find_recovery_pr(b)
            if info is not None:
                return self._to_review(b, info)
            ahead = self.merge_order_blocker(b)
            if ahead is not None:
                return self.store.log_once(b["id"], f"PR #{ahead['pr_number']}(여러 shard를 바꾼 PR)이 머지될 수 있도록 "
                                           f"{self._stage(b)} 최종화를 잠시 미룹니다 (최대 {MERGE_ORDER_HOLD_SECONDS // 60}분).")
            checkpoint = refine.ops(b).checkpoint(wt, b["shard"])
            applied_key = f"s3_apply_ready_{b['id']}"
            result_key = f"s3_apply_result_{b['id']}"
            pre_key = f"s3_pre_apply_{b['id']}"
            # A Stage that keeps its judgments after apply (`verify_judgments`: D1-D3, S5) still has its checkpoint once
            # the apply result is saved. Its apply is not repeated: over its own data commit a keyed Polish apply (S5)
            # would edit relations that already changed, and a repeated Drop apply would overwrite the saved counts.
            # A Maintainer integration replay (`s3_finalize_replay_base_`) still re-applies from the integrated HEAD.
            applied = (spec.verify_judgments and self.store.get(result_key) is not None
                       and self.store.get(f"s3_finalize_replay_base_{b['id']}") is None)
            if checkpoint is not None and not applied:
                if len(checkpoint["completed_chunks"]) != checkpoint["chunk_total"]:
                    raise refine.RefineError(f"모든 {self._stage(b)} 청크 완료 전에 apply 할 수 없습니다")
                # The edit CLI removes the local checkpoint after its atomic two-file apply. Persist this in-flight
                # finalization state so a Supervisor restart can report the Git diff and continue without re-editing.
                self.store.set(applied_key, "1")
                # The CLI deletes the checkpoint when apply finishes: persist the baseline measurements first so a
                # restart between apply and the result save can still report them.
                pre = {"chunks_done": len(checkpoint["completed_chunks"]), "chunks_total": checkpoint["chunk_total"]}
                reviewed = self.git.row_count(self.git.head(wt), f"data/relations/relation-{b['shard']}.jsonl")
                if reviewed is not None:
                    pre["reviewed"] = reviewed
                self.store.set(pre_key, json.dumps(pre, sort_keys=True))
                replay_base = self.store.get(f"s3_finalize_replay_base_{b['id']}")
                if replay_base is None:
                    result = refine.ops(b).apply(self.runner, self.env, wt, b["shard"])
                else:
                    result = refine.ops(b).apply(self.runner, self.env, wt, b["shard"], base=replay_base)
                    self.store.log_once(b["id"], "最新承認 Relation を保持した replay 衝突: " +
                                        json.dumps(result.get("replay_conflicts", []), ensure_ascii=False, sort_keys=True))
                result.update(pre)
                self.store.set(result_key, json.dumps(result, sort_keys=True))
            elif self.store.get(applied_key) == "1":
                raw_result = self.store.get(result_key)
                try:
                    result = json.loads(raw_result) if raw_result else {}
                except (TypeError, ValueError) as error:
                    raise refine.RefineError(f"저장된 {self._stage(b)} apply 결과를 읽을 수 없습니다") from error
                if not isinstance(result, dict):
                    raise refine.RefineError(f"저장된 {self._stage(b)} apply 결과 형식이 올바르지 않습니다")
                try:
                    pre = json.loads(self.store.get(pre_key) or "{}")
                except ValueError:
                    pre = {}
                for key, value in (pre if isinstance(pre, dict) else {}).items():
                    result.setdefault(key, value)
            else:
                raise refine.RefineError(f"{self._stage(b)} checkpoint가 없어 apply 완료 여부를 복구할 수 없습니다")
            self._stage3_log_repair_conflicts(b, result)
            discarded = result.get("discarded", [])
            if discarded:
                self.store.log_once(b["id"], "저장된 유효하지 않은 결정을 적용에서 제외: " +
                                    json.dumps(discarded, ensure_ascii=False, sort_keys=True))
            report = refine.ops(b).report(self.runner, self.env, wt, b["shard"])
            result.setdefault("removed", len(report.get("deleted_relations", [])))
            result.setdefault("repaired", len(report.get("link_repairs", [])))
            result.setdefault("edit_drops_added", len(report.get("added_drops", [])))
            self.store.set(result_key, json.dumps(result, sort_keys=True))
            changed = self.git.changed_paths(wt)
            # The Stage's edit scope, given what changed: the single definition (`RefineSpec.scope`).
            allowed = spec.scope(b["shard"], changed)
            unexpected = changed - allowed
            if unexpected:
                raise GitError(f"{self._stage(b)} apply가 허용되지 않은 파일을 변경했습니다: {sorted(unexpected)}")
            commit_key = f"s3_commit_head_{b['id']}"
            committed = self.store.get(commit_key)
            head = self.git.head(wt)
            self.maint.adopt_released_baseline(self.store.batch(b["id"]))
            released_head = self.store.get(f"s3_finalize_released_head_{b['id']}")
            if committed is not None:
                if committed == head:
                    if changed or set(self.git.changed_files(head)) - spec.scope(b["shard"], self.git.changed_files(head)):
                        raise GitError(f"기록된 {self._stage(b)} commit이 허용 파일 범위를 벗어났습니다 ({committed} / {head})")
                elif self._own_prepr_replay(b, wt, committed, head):
                    pass   # this finalize's own pre-PR replay over the recorded data commit, not yet pushed
                elif (released_head != head or not self.git.contains(wt, committed)
                      or set(self.git.changed_files(committed)) - spec.scope(b["shard"], self.git.changed_files(committed))):
                    raise GitError(f"기록된 {self._stage(b)} commit과 승인된 Maintainer 통합 HEAD가 다릅니다 ({committed} / {head})")
                else:
                    self.store.log(b["id"], f"승인된 Maintainer 통합 HEAD {head[:10]}에서 기존 {self._stage(b)} 데이터 commit {committed[:10]}을 이어 검증합니다.")
            elif changed:
                head = self.git.commit_paths(wt, sorted(changed), title)
                self.store.set(commit_key, head)
                self.store.log(b["id"], f"{self._stage(b)} 변경 파일을 commit했습니다 ({head[:10]})")
            elif self.git.commit_subject(wt) == title and self.git.commit_parent(wt) is not None:
                # A crash after the data commit but before its key: recover that commit and submit it. This comes before
                # the no-change completion (#10345), since a clean worktree over our own commit is not "no change".
                committed_paths = set(self.git.changed_files(head))
                unexpected = committed_paths - spec.scope(b["shard"], committed_paths)
                if unexpected:
                    raise GitError(f"기존 {self._stage(b)} commit이 허용되지 않은 파일을 변경했습니다: {sorted(unexpected)}")
                head = self.git.head(wt)
                self.store.set(commit_key, head)
                self.store.log(b["id"], f"기록 전 중단된 {self._stage(b)} 데이터 commit {head[:10]}을 복구해 제출을 이어갑니다")
            elif spec.no_change_complete:
                return self._refine_no_change(b, head, result)
            else:
                head = self.git.commit_paths(wt, [], title, allow_empty=True)
                self.store.set(commit_key, head)
                self.store.log(b["id"], f"{self._stage(b)} 변경이 없는 샤드를 명시적 empty commit으로 기록했습니다")
            if self.git.dirty(wt).strip():
                raise GitError(f"{self._stage(b)} commit 뒤 worktree가 깨끗하지 않아 push를 중단합니다")
            head = self._replay_before_pr(b, wt, head)
            remote = self.git.remote_head(b["branch"])
            remote_key = f"s3_commit_remote_head_{b['id']}"
            previous_remote = self.store.get(remote_key)
            if previous_remote is None:
                self.store.set(remote_key, remote or "")
            elif previous_remote != (remote or "") and remote != head:
                raise GitError(f"{self._stage(b)} verify 전 기록한 원격 기준이 변경됐습니다 ({previous_remote or None} / {remote})")
            verify = self._stage3_finalize_verify(b, head)
            if verify == "reported":
                return
            if verify:
                raise GitError(verify)
            if remote != head:
                if remote is not None and not self.git.contains(wt, remote):
                    raise GitError(f"{self._stage(b)} 원격 브랜치가 로컬 HEAD의 조상이 아닙니다 ({remote} / {head})")
                self.git.push_branch(wt, b["branch"])
                remote = self.git.remote_head(b["branch"])
            if remote != head:
                raise GitError(f"push 뒤 {self._stage(b)} 원격 HEAD가 다릅니다 ({remote} / {head})")
            open_prs = self.gh.open_prs()
            occupied = set().union(*(batches.pr_line_shards(pr, b["method"]) for pr in open_prs)) if open_prs else set()
            if b["shard"] in occupied:
                raise refine.RefineError(f"샤드 {b['shard']} Relation/Drop을 점유한 다른 PR이 열려 있습니다")
            info = self._find_recovery_pr(b)
            if info is not None:
                return self._to_review(b, info)
            issue = self.gh.issue(spec.issue)
            labels = issue.get("labels", [])
            cost = (spec.cost_report or prbody.run_cost)(self.store.runs(b["id"]))
            body = spec.body(label, b["shard"], result=result, cost=cost)
            return self._create_pr_once(b, title, body, labels)
        except TRANSIENT:
            raise
        except (GitError, refine.RefineError, OSError, ValueError, KeyError, TypeError) as error:
            return self._fail(b, "ERROR", f"{self._stage(b)} 최종화 중단: {error}. worktree와 checkpoint를 보존합니다.")
        except Exception as error:
            return self._fail(b, "ERROR", f"{self._stage(b)} 최종화 중단: {error}. worktree와 checkpoint를 보존합니다.")

    # ---- launching runs ------------------------------------------------
    def _stage(self, b) -> str:
        """The label of a refinement batch's own Stage for messages ("Stage 3"); "정제 Stage" for an unknown tag."""
        return control.stage_label(b) or "정제 Stage"

    def _run(self, b) -> RunSpec:
        """The model and effort this batch's next run is pinned to: its own Stage's assignment (`role_for`)."""
        return run_spec(self.cfg, b["producer"], role_for(b))

    def _recorded_run(self, b) -> RunSpec | None:
        """The settings the batch's current run was launched with (the store is the source of truth)."""
        r = next((r for r in self.store.runs(b["id"]) if r["model"]), None)
        return RunSpec(r["model"], r["effort"], r["permission_profile"] or "",
                       fast=None if r["fast_mode"] is None else bool(r["fast_mode"])) if r else None

    def _agent_env(self) -> dict:
        """Worker CLIs run with the normal environment (and normal Git). The Git binaries on PATH are only recorded so
        a chunk run can have them blocked; with none found, only that chunk fails closed."""
        env = {k: v for k, v in self.env.items() if k not in ("WARROOM_GIT_SHIM", "WARROOM_GIT_SHIM_EXEC_PID",
                                                               "WARROOM_REAL_GIT")}   # leftovers of the removed shim
        return env

    @_single_launch_scope
    def _launch(self, b, kind: str, events=None, *, fix_note: str = "") -> None:
        """Launch one run with the current effective settings; refinement Stages use bounded review-fix prompts."""
        ts = int(self.clock())
        while any((self.paths.logs / f"batch-{b['id']}-{ts}.{x}").exists() for x in ("log", "exit")):
            ts += 1   # one launch per log: a launch in the same second must not reuse (and append to) an earlier log
        log, ex = self.paths.logs / f"batch-{b['id']}-{ts}.log", self.paths.logs / f"batch-{b['id']}-{ts}.exit"
        wt = b["worktree"]
        sid = b["session_id"]
        ad = self._adapter(b["producer"])
        try:   # never run with a CLI default model or effort
            run = self._run(b)
        except ValueError as e:
            return self._fail(b, "ERROR", f"실행 설정 오류로 AI를 시작하지 않았습니다: {e}")
        if b["method"] in REFINE_METHODS and kind.endswith("_resume"):
            recorded = self._recorded_run(b)
            stage = refine.spec_for(b).label
            if recorded is None:
                return self._fail(b, "ERROR", f"{stage} 기존 세션의 model/effort/permission_profile/fast 기록이 없어 재개하지 않습니다. "
                                  "worktree와 세션을 보존합니다.")
            if recorded != run:
                return self._fail(
                    b, "ERROR",
                    f"{stage} 프로필이 기존 실행 후 바뀌어 그 세션을 새 설정으로 재개하지 않습니다 "
                    f"(기존 model={recorded.model}, effort={recorded.effort}, "
                    f"permission_profile={recorded.permission_profile or '(기본)'}, fast={recorded.fast}; "
                    f"현재 model={run.model}, effort={run.effort}, "
                    f"permission_profile={run.permission_profile or '(기본)'}, fast={run.fast}). "
                    "worktree와 세션을 보존합니다.",
                )
        if kind.startswith("fix") and b["method"] in (*REFINE_METHODS, MAINTENANCE_METHOD) and not events:
            return self._fail(b, "ERROR", "현재 PR HEAD에 유효한 리뷰 수정 이벤트가 없어 AI를 시작하지 않았습니다. 오래된 HEAD 이벤트는 되살리지 않습니다.")
        # Every launch proves the CLI again (cached once proven), on exactly the RunSpec it spawns.
        if b["method"] in REFINE_METHODS and (problem := refine_problem(self.cfg, b["producer"])):
            return self._fail(b, "ERROR", f"실행 전 확인 실패: {problem}")
        problem = self._preflight_run(b["producer"], run)
        if problem and problem.startswith(PREFLIGHT_PENDING):
            return   # still proving the pin in the background; the next tick retries this relaunch
        if problem:
            return self._fail(b, "ERROR", f"실행 전 확인 실패: {problem}")
        preclaimed_run_id = None
        if b["method"] == MAINTENANCE_METHOD and kind.startswith("fix"):
            # Persist assignment before spawning. A crash leaves CLAIMED evidence and never silently relaunches.
            preclaimed_run_id = self.store.add_run(
                b["id"], kind, None if kind == "fix_new" else sid, None, log, ex,
                model=run.model, effort=run.effort, permission_profile=run.permission_profile, fast_mode=run.fast)
            keys = [e["key"] for e in events]
            self.store.claim_events(b["id"], b["pr_number"], b["head_sha"], keys, preclaimed_run_id)
            self.store.set(f"fix_claim_{b['id']}", json.dumps({
                "pr": b["pr_number"], "head_sha": b["head_sha"], "event_keys": keys,
                "run_id": preclaimed_run_id, "status": "CLAIMED",
            }, sort_keys=True))
        try:
            agent_env = self._agent_env()
        except Exception as e:
            return self._fail(b, "ERROR", f"AI 실행 환경 설정 실패: {e}")
        extra = {}
        if getattr(ad, "needs_git_dir", False):   # one rule for every launch kind: the owned worktree's Git admin dir
            try:
                extra["git_dir"] = self.git.worktree_gitdir(Path(wt))
            except Exception as e:
                return self._fail(b, "ERROR", f"worktree의 Git 관리 디렉터리를 확인할 수 없어 AI를 시작하지 않았습니다: {e}")
        resume_checked = ad.resume

        try:
            run_env = self._launch_env(b, kind, agent_env)
            remote = "?"
            if isinstance(kind, str) and kind.startswith("s3_chunk_"):
                remote = self.git.remote_head(b["branch"])   # the one remote read, before any view/page/decision write
            if b["method"] in REFINE_METHODS and kind.startswith("s3_chunk_"):
                checkpoint = refine.ops(b).checkpoint(wt, b["shard"])
                if checkpoint is None:
                    checkpoint = refine.ops(b).prepare(self.runner, run_env, wt, b["shard"])
                chunk = refine.next_chunk(checkpoint)
                if chunk is None:
                    return self._stage3_finalize(b)
                view, prompt_view = refine.ops(b).read_chunk_prompt(self.runner, run_env, wt, b["shard"])
                if view["chunk"] != chunk:
                    raise prompts.PromptError(f"{self._stage(b)} read-chunk가 checkpoint의 다음 청크와 다릅니다")
                # The model sees only the compact view; the baseline keeps the unchanged JSON view for equality checks.
                prompt = prompts.stage3_chunk(b, chunk, prompt_view, resumed=kind == "s3_chunk_resume")
                baseline = {"checkpoint": checkpoint, "chunk": chunk, "branch": b["branch"],
                            "worktree": str(wt), "head": self.git.head(Path(wt)), "remote_head": remote,
                            "view": view}
                self.store.set(refine.run_start_key(b["id"]), json.dumps(baseline, sort_keys=True))
                title = f"{self._stage(b)} {b['shard']} chunk {chunk}"
                if kind == "s3_chunk_resume":
                    h = resume_checked(sid, prompt, wt, run_env, run, log, ex, **extra)
                else:
                    h = ad.start(prompt, wt, run_env, run, title, log, ex, **extra)
            elif kind == "produce":
                h = ad.start(prompts.produce(b), wt, run_env, run,
                                       f"{b['method'].upper()} {b['shard']}_{b['batch']}", log, ex, **extra)
            elif kind == "produce_resume":
                h = resume_checked(sid, prompts.recovery(b), wt, run_env, run, log, ex, **extra)
            elif kind == "produce_recover":
                h = ad.start(prompts.recovery(b), wt, run_env, run,
                                       f"{b['method'].upper()} {b['shard']}_{b['batch']} recover", log, ex, **extra)
            elif kind == "fix_resume":
                h = resume_checked(sid, prompts.fix(b, events, True, retry_note=fix_note), wt, run_env, run, log, ex,
                                   **extra)
            else:  # fix_new
                context = ""
                if b["method"] in REFINE_METHODS:
                    head = self.git.head(Path(wt))
                    base = self.git.merge_base(Path(wt), head, f"origin/{self.cfg['base_branch']}")
                    context = self._s3_fix_context(b, events or [], base, head)
                    self._refine_fix(b).begin(b, events or [], head=head, base=base)
                h = ad.start(prompts.fix(b, events, False, source_context=context), wt, run_env, run,
                                       f"PR {b['pr_number']} fix", log, ex, **extra)
        except prompts.PromptError as e:   # rendered before any process is started
            return self._fail(b, "ERROR", f"프롬프트 오류로 AI를 시작하지 않았습니다: {e}")
        except TRANSIENT:
            raise
        except Exception as e:
            return self._fail(b, "ERROR", f"{self.START_FAILURE_PREFIX}: {e}")
        self.store.set(f"headlag_{b['id']}", "")   # a new run supersedes any earlier push verification
        self._clear_batch_retry(b["id"])
        state = "FIXING" if kind.startswith("fix") else "PRODUCING"
        fields = dict(state=state, pid=h.pid, exit_file=str(ex), log_file=str(log),
                      run_kind=kind, retry_after=None, error=None)
        if kind == "fix_new" or kind in ("produce", "produce_recover", "s3_chunk_new"):
            fields["session_id"] = None  # captured from the new run's log
        self.store.update(b["id"], **fields)
        if preclaimed_run_id is not None:
            run_id = preclaimed_run_id
            self.store.set_run_pid(run_id, h.pid)
        else:
            run_id = self.store.add_run(b["id"], kind, fields.get("session_id", sid), h.pid, log, ex,
                                        model=run.model, effort=run.effort, permission_profile=run.permission_profile,
                                        fast_mode=run.fast)
        if events:
            keys = [e["key"] for e in events]
            if preclaimed_run_id is not None:
                pass  # Maintainer assignment was durably recorded before starting the process.
            elif b["method"] in REFINE_METHODS and kind.startswith("fix"):
                self.store.claim_events(b["id"], b["pr_number"], b["head_sha"], keys, run_id)
                self.store.set(f"fix_claim_{b['id']}", json.dumps({
                    "pr": b["pr_number"], "head_sha": b["head_sha"], "event_keys": keys,
                    "run_id": run_id, "status": "CLAIMED",
                }, sort_keys=True))
            else:
                self.store.mark_handled(b["id"], b["pr_number"], b["head_sha"], keys)
        permission = (f", permission_profile={run.permission_profile or '(기본)'}"
                      if registry(self.cfg)[b["producer"]]["adapter"] == "codex" else "")
        self.store.log(b["id"], f"{state} 시작 ({kind}, model={run.model}, effort={run.effort}{permission})")

    def _retry_denied_success(self, b) -> bool:
        """Retry after a denial pause: if the last exited run was a successful one (own session/result evidence) whose only
        problem was its permission denials, re-run the same completion evidence check instead of relaunching the AI."""
        if b["state"] == "FIXING" and b["method"] != MAINTENANCE_METHOD:
            return False   # a fix denial is never cleared for other producers (see _denied_run_problem): Retry re-runs it
        runs = self.store.runs(b["id"])
        # "unknown": the exit file was lost (e.g. a Supervisor restart). "stopped": the pre-#1832 denial pause stopped the
        # still-live CLI right after its final result. In both the log's own final success result, session and denial
        # evidence below, plus the owned-PR/Part verify gate, replace the exit code (a run stopped mid-way has no result).
        if not runs or runs[0]["ended_at"] is None or str(runs[0]["exit_status"]) not in ("0", "unknown", "stopped"):
            return False
        log = Path(runs[0]["log_file"] or "")
        ad = self._adapter(b["producer"])
        if not ad.denied_actions(log):
            return False
        if ad.completion_problem(log, self._recorded_run(b), b["session_id"], b["worktree"], self.env):
            return False   # not a clean success otherwise: the regular handling decides
        if b["state"] == "FIXING":
            # Maintainer fix: consume the Retry only when the preserved result alone can be handed off (or the regular fix
            # gate records its continuation); anything that needs the work resumed takes the regular relaunch path.
            why = self._maintainer_fix_retry_problem(b)
            if why is not None:
                self.store.log(b["id"], f"권한 관련 실패 후 Retry: 수정 완료 근거 없음({why}) — 기존 재개 경로로 진행", "warn")
                return False
            self.store.log(b["id"], "권한 관련 실패 후 Retry: 보존된 수정 결과(소유 PR·push된 HEAD)를 기존 리뷰 수정 완료 검증으로 판정합니다", "warn")
            self.store.set(f"verified_completion_run_{b['id']}", str(runs[0]["id"]))
            self._run_ok(b)
            return True
        why = self._denied_run_problem(b)
        if why is not None:
            # No proof the required work finished: the operator's explicit Retry takes the regular relaunch path
            # (owned-PR recovery checks, then session resume), never a re-pause on the old log.
            self.store.log(b["id"], f"권한 거부 후 Retry: 완료 증거 없음({why}) — 기존 재개 경로로 진행", "warn")
            return False
        self.store.log(b["id"], "권한 거부가 있었으나 소유 PR·push된 HEAD·Part verify로 필수 작업 완료를 확인했습니다 — 리뷰 감시로 인계", "warn")
        self.store.set(f"verified_completion_run_{b['id']}", str(runs[0]["id"]))
        self._run_ok(b)
        return True

    def _maintainer_fix_retry_problem(self, b) -> str | None:
        """Why a Maintainer fix run's preserved result cannot go straight to the fix gate, or None. Reads only: the fix
        gate (`_run_ok`) alone completes review events, so nothing is consumed here."""
        try:
            info = self.gh.pull(b["pr_number"])
            if info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"]:
                return "PR 번호 또는 소유 브랜치가 다릅니다"
            if info.get("state") != "open" or info.get("merged"):
                return "소유 PR이 열린 상태가 아닙니다"
            wt = Path(b["worktree"])
            if self.git.dirty(wt).strip():
                return "worktree에 미커밋 변경이 있습니다"
            if self.git.head(wt) != info["head_sha"]:
                return "worktree HEAD가 PR HEAD와 다릅니다"
        except TRANSIENT:
            raise
        except Exception as e:
            return f"확인 실패: {e}"
        return None

    def _relaunch(self, b) -> None:
        self._guarded(b, "prelaunch", self._relaunch_do, entrypoint="relaunch")

    def _relaunch_do(self, b) -> None:
        if self._retry_denied_success(b):
            return
        if b["method"] in REFINE_METHODS and not b["pr_number"] and s3parallel.is_parallel(self.store, b) \
                and b["run_kind"] in ("s3_chunk_new", s3parallel.RUN_KIND):
            return self._launch_stage3_next(b)   # a parallel shard never takes the serial chunk relaunch (#3149)
        if b["method"] in REFINE_METHODS and not b["pr_number"]:
            if b["run_kind"] == "s3_finalize":
                self.maint.adopt_released_baseline(b)
                return self._stage3_finalize(b)
            if isinstance(b["run_kind"], str) and b["run_kind"].startswith("s3_chunk_"):
                self.maint.adopt_released_baseline(b)
                return self._relaunch_stage3_chunk(b)
        kind = b["run_kind"] or "produce"
        base = "fix" if kind.startswith("fix") else "produce"
        if base == "fix":
            if b["method"] in REFINE_METHODS and self._verified_fix_exit(b) and \
                    (baseline := self._refine_fix(b).baseline(b)) is not None and self._refine_fix(b).apply(b, baseline):
                return
            if self._verified_fix_exit(b):
                # The fix run ended 0 with its own completion evidence: only its push is unverified. No AI, commit or push.
                try:
                    info = self.gh.pull(b["pr_number"])
                except TRANSIENT:
                    raise
                except Exception as e:
                    return self._fail(b, "ERROR", f"검증된 수정 실행 뒤 PR 조회가 확정적으로 실패했습니다: {e}. 보존합니다.")
                if self._check_fix_head(b, info) == "ok":
                    if b["method"] in REFINE_METHODS:
                        if problem := self._stage3_fix_completion_problem(b, info):
                            return self._fail(b, "ERROR", problem)
                    elif b["method"] == MAINTENANCE_METHOD:
                        if (info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"]
                                or info.get("state") != "open" or info.get("merged")):
                            return self._fail(b, "ERROR", "Maintainer PR 소유권 확인 실패. 보존합니다.")
                        if problem := self._complete_producer_fix_events(b, info):
                            return self._maintainer_fix_problem(b, problem)
                    self._to_review(b, info)
                return
            if b["method"] == MAINTENANCE_METHOD:
                # Never relaunch blindly, never park it (#5245): the continuation queue releases only this attempt's
                # unproven CLAIMED events and returns the PR watch to the current HEAD's unanswered events.
                return self.maint.continue_later(b, "fix_incomplete", "Maintainer 수정 실행의 완료 증거가 없습니다. "
                                                 + self._maintainer_run_facts(b), "fix")
            if b["method"] in REFINE_METHODS:
                return self._retry_producer_fix(b)
            return self._launch(b, self._fix_kind(b), self._events(b)[1])
        if not b["pr_number"]:
            runs = self.store.runs(b["id"])
            if runs:
                try:
                    failed_code = int(runs[0]["exit_status"])
                except (TypeError, ValueError):
                    failed_code = None
                is_terminal_producer = (isinstance(runs[0]["kind"], str)
                                        and runs[0]["kind"].startswith("produce")
                                        and runs[0]["ended_at"] is not None)
                if is_terminal_producer and failed_code is not None and failed_code != 0:
                    cls = self._classify_run(b["producer"], runs[0]["log_file"])
                    if self._handoff_failed_pr(b, failed_code, cls):
                        return
                elif is_terminal_producer and failed_code == 0:
                    # Retry is an explicit request to relaunch, but it must first rule out a PR from the prior run.
                    # Only a run that passed its completion gate can be adopted; an unverified zero exit is fail-closed.
                    try:
                        info = self._find_recovery_pr(b)
                    except TRANSIENT:
                        raise
                    except Exception as e:
                        self._fail(b, "ERROR", f"Retry 전 기존 PR 조회/검증 실패: {e}. "
                                   "worktree를 보존하고 AI를 재실행하지 않습니다.")
                        return
                    if info is not None:
                        if not self._verified_late_producer_exit(b):
                            self._fail(b, "ERROR", f"기존 소유 PR #{info['number']}을 확인했지만 종료 실행의 완료 증거가 "
                                       "없어 인계하거나 AI를 재실행하지 않습니다. worktree와 PR을 보존합니다.")
                            return
                        self._handoff_recovered_pr(b, info, "운영자 Retry 직전")
                        return
                elif is_terminal_producer and failed_code is None:
                    # An unknown exit status is not proof that production failed before creating a PR. Resolve the
                    # owned branch before an operator Retry; without completion evidence, never adopt a discovered PR.
                    try:
                        info = self._find_recovery_pr(b)
                    except TRANSIENT:
                        raise
                    except Exception as e:
                        self._fail(b, "ERROR", f"Retry 전 종료 상태가 불명확하고 기존 PR 조회/검증도 실패했습니다: {e}. "
                                   "worktree를 보존하고 AI를 재실행하지 않습니다.")
                        return
                    if info is not None:
                        self._fail(b, "ERROR", f"종료 상태를 확인할 수 없고 기존 소유 PR #{info['number']}이 있습니다. "
                                   "완료 증거가 없어 PR을 인계하거나 AI를 재실행하지 않습니다. "
                                   "worktree와 PR을 보존합니다.")
                        return
        self._launch(b, "produce_resume" if b["session_id"] else "produce_recover")

    # ---- PRODUCING / FIXING -------------------------------------------
    def _poll_run(self, b) -> None:
        if self._scan_report(b):
            return
        if b["pid"] is None:  # backoff elapsed, or operator Retry after PAUSED/ERROR
            if self._pending_gate(b):
                return   # a retryable query failed earlier: re-judge exactly that, never relaunch the AI
            if self._reapply_exit_verdict(b):
                return   # the last run ended but its outcome was never committed (crash / denied launch): re-derive it
            if b["state"] == "FIXING" and self.store.get(f"headlag_{b['id']}"):
                return self._recheck_fix_head(b)   # the fix already ran: only verify its push, never re-run the AI
            if b["retry_after"] is None or self.clock() >= b["retry_after"]:
                self._relaunch(b)
            return
        ad = self._adapter(b["producer"])
        sid = b["session_id"] or ad.session_id(Path(b["log_file"]))
        if sid and sid != b["session_id"]:
            self.store.update(b["id"], session_id=sid)
            self.store.set_run_session(b["id"], sid)
            b = self.store.batch(b["id"])
        self._record_progress(b)
        problem = ad.run_problem(Path(b["log_file"]), self._recorded_run(b), b["session_id"])
        if problem:   # the CLI contradicts its pins: stop it, keep worktree/PR, wait for the operator
            state, msg = problem
            if ad.alive(b["pid"]):
                ad.stop(b["pid"])
            return self._fail(b, state, msg)
        if ad.alive(b["pid"]):
            return   # Claude/Codex: a PR is taken over only after the run exited and its final result was verified
        code = ad.exit_code(Path(b["exit_file"]))
        # One transaction: pid=None, the run's exit status and the "outcome not yet committed" marker (#3790), for every
        # exit (0, non-zero, missing). Until a state/backoff/new-run write clears it, a new Supervisor re-derives this exact
        # verdict, unless the run's own official save already happened (see `_reapply_exit_verdict`).
        self.store.finish_runs(b["id"], code, clear_pid=True, verdict=True)
        b = self.store.batch(b["id"])
        self._apply_exit_verdict(b, code)

    def _exit_output_saved(self, b) -> bool:
        """The exact output of the run that just ended is already officially saved (bound to its start baseline)."""
        try:
            return bool(self._saved_chunk_for_run(b))
        except Exception:   # unknown is not saved: the verdict is re-derived, never skipped
            return False

    def _saved_exit_acceptable(self, b, code) -> bool:
        """The checks the normal path applies before it accepts stored output: blocking failure class, identity, completion."""
        try:
            ad = self._adapter(b["producer"])
            if code not in (None, 0) and self._classify_run(b["producer"], b["log_file"]) in (
                    "effort", "auth", "usage_limit", "fast_unavailable"):
                return False
            if self._saved_chunk_identity_problem(b):
                return False
            if code in (None, 0):
                problem = ad.completion_problem(Path(b["log_file"]), self._recorded_run(b), b["session_id"],
                                                b["worktree"], self.env)
                if problem and not ad.completion_incomplete(Path(b["log_file"]), self._recorded_run(b),
                                                            b["session_id"], b["worktree"], self.env):
                    return False
            return True
        except Exception:
            return False

    def _reapply_exit_verdict(self, b) -> bool:
        """Re-derive the verdict of the last run from its exact evidence when no outcome was committed. True: handled."""
        raw = self.store.get(exit_verdict_key(b["id"]))
        if raw is None:
            return False
        last = self._last_run(b)
        try:
            rec = json.loads(raw)
            run_id, code = int(rec["run_id"]), rec["code"]
            want = "unknown" if code is None else str(code)
            if last is None or last["id"] != run_id or last["ended_at"] is None or str(last["exit_status"]) != want:
                raise ValueError(f"기대 run #{run_id} exit {want} / 실제 {last['id'] if last else None}")
        except (TypeError, ValueError, KeyError) as e:
            self._fail(b, "ERROR", f"종료 판정 재진입 증거가 일치하지 않아 AI 재실행 없이 보존합니다: {e}")
            return True
        if self._exit_output_saved(b) and self._saved_exit_acceptable(b, code):
            if not self._denials_cleared(b, Path(b["log_file"])):
                return True   # the same permission-denial verdict as the normal path (PAUSED) is already committed
            # The run's own official save already completed and the original classification / identity checks pass: the
            # saved file is the authoritative effect, so the run-baseline-bound recovery (`_relaunch_*`) accepts it
            # instead of re-judging a tree the save itself changed. Anything else re-applies the full verdict below.
            self.store.delete(exit_verdict_key(b["id"]))
            return False
        self.store.log(b["id"], f"run #{run_id}의 종료 판정이 확정되기 전에 중단되어 같은 증거로 판정을 다시 적용합니다 (AI 재실행 없음).", "warn")
        self._apply_exit_verdict(b, code)
        return True

    def _apply_exit_verdict(self, b, code) -> None:
        """Classify the run that just ended. Nothing here may depend on the LaunchGate: only a truly new AI run asks for a
        permit, at its own first launch-specific write.

        An outcome write (state / backoff / a new run) clears the marker in its own transaction (Store). A handler that
        completes with no such write (a wait it records itself, e.g. a pending query or a fix-head lag) clears it here. A
        `LaunchDenied` or a crash leaves the marker, so the next Supervisor re-derives this exact verdict."""
        self._apply_exit_verdict_do(b, code)
        self.store.delete(exit_verdict_key(b["id"]))

    def _apply_exit_verdict_do(self, b, code) -> None:
        if code is None:
            saved_chunk = self._saved_chunk_for_run(b)
            stage3_answer_only = self._stage3_answer_only(b)
            if saved_chunk or stage3_answer_only:
                if self._saved_output_failure(b, self._classify_run(b["producer"], b["log_file"])):
                    return
                ad = self._adapter(b["producer"])
                if problem := self._saved_chunk_identity_problem(b):
                    return self._fail(b, problem[0], f"종료 기록은 없지만 청크 응답 실행 소유권/핀을 확인하지 못했습니다: {problem[1]}")
                problem = ad.completion_problem(Path(b["log_file"]), self._recorded_run(b), b["session_id"],
                                                b["worktree"], self.env)
                if problem and not ad.completion_incomplete(Path(b["log_file"]), self._recorded_run(b),
                                                            b["session_id"], b["worktree"], self.env):
                    return self._fail(b, "ERROR", f"종료 상태 기록이 없고 실행 증거도 불완전합니다: {problem[1]}. 청크 응답과 worktree를 보존합니다.")
                if not self._denials_cleared(b, Path(b["log_file"])):
                    return
                if saved_chunk:
                    self.store.log(b["id"], "AI 종료 상태 기록은 없지만 현재 청크의 정확한 저장 증거와 실행 핀을 확인했습니다. 저장물을 다시 만들지 않고 진행합니다.", "warn")
                else:
                    self.store.log(b["id"], f"AI 종료 상태 기록은 없지만 현재 {self._stage(b)} 청크의 완전한 D/L 응답과 실행 핀을 확인했습니다. 같은 strict save 경로로 저장합니다.", "warn")
                return self._run_ok(b)
            return self._fail(b, "ERROR", "AI 프로세스가 종료 상태 기록 없이 사라졌습니다. "
                              "자동 재생산하지 않음 — worktree/PR 확인 후 Retry.")
        last = self._last_run(b)
        if code == 0:
            return self._guarded(b, "exit0", self._judge_exit0, run_id=last["id"] if last else None)
        self._guarded(b, "exit_failed", lambda x: self._run_failed(x, code), run_id=last["id"] if last else None, code=code)

    def _judge_exit0(self, b) -> None:
        """Accept the result only with the run's own evidence (Claude: the session its init event reported; Codex: its
        thread id and turn record). Reads the log and GitHub only, so a retryable query failure re-runs just this."""
        ad = self._adapter(b["producer"])
        saved = self._saved_chunk_for_run(b)
        answer_only = self._stage3_answer_only(b)
        if saved or answer_only:
            if problem := self._saved_chunk_identity_problem(b):
                return self._fail(b, problem[0], f"저장 청크 실행의 소유권/핀 확인 실패: {problem[1]}")
        problem = ad.completion_problem(Path(b["log_file"]), self._recorded_run(b), b["session_id"],
                                        b["worktree"], self.env)
        if problem:
            if not (saved or answer_only) or not ad.completion_incomplete(
                    Path(b["log_file"]), self._recorded_run(b), b["session_id"], b["worktree"], self.env):
                return self._fail(b, problem[0], problem[1])
            if self._saved_output_failure(b, self._classify_run(b["producer"], b["log_file"])):
                return
            self.store.log(b["id"], "CLI의 최종 완료 로그는 없지만 현재 청크의 정확한 저장과 실행 핀을 확인했습니다. 저장물을 다시 만들지 않습니다.", "warn")
        if not self._denials_cleared(b, Path(b["log_file"])):
            return
        runs = self.store.runs(b["id"])
        if runs:
            self.store.set(f"verified_completion_run_{b['id']}", str(runs[0]["id"]))
        return self._run_ok(b)

    def _denials_cleared(self, b, log_file: Path) -> bool:
        """True: the exited, otherwise successful run had no permission denial, or its required work is proven done.

        Invariant: a permission denial pauses the run unless it is an answer-only chunk whose exact save and boundary are
        proven. Nothing is relaxed in the CLI permissions; a real block of a required step leaves it unsaved, so it stays
        PAUSED. False: already failed."""
        denied = self._adapter(b["producer"]).denied_actions(log_file)
        if denied is None:
            if (self._stage3_chunk_run(b) and b["state"] == "PRODUCING"
                    and (self._stage3_chunk_saved(b) or self._stage3_answer_only(b))):
                self.store.log(b["id"], "answer-only 청크 권한 결과가 없어도 출력·저장 및 부작용 경계로 판정합니다.", "warn")
                return True
            self._fail(b, "PAUSED", "CLI 최종 result가 없어 권한 거부 여부를 확인할 수 없습니다. 저장물과 실행 기록을 보존하고 중지합니다.")
            return False
        if not denied:
            return True
        if (self._stage3_chunk_run(b) and b["state"] == "PRODUCING"
                and (self._stage3_chunk_saved(b) or self._stage3_answer_only(b))):
            # Answer-only: a refused tool call is a metric, not a failure. The answer is judged by its block and its save,
            # and any real side effect (dirty tracked tree, moved HEAD/remote) by its boundary check.
            problem = self._stage3_chunk_boundary_problem(b)
            if problem:
                self._fail(b, "ERROR", problem)
                return False
            self.store.log(b["id"], f"{self._stage(b)} answer-only 청크에서 도구 호출 {len(denied)}건이 거부됐습니다 "
                           "(정확한 view/checkpoint 경계와 출력 검증으로 판정합니다)", "warn")
            return True
        names = sorted({str(d.get("tool_name")) for d in denied})
        cmds = [" ".join(str((d.get("tool_input") or {}).get("command", "")).split())[:80] for d in denied
                if isinstance(d.get("tool_input"), dict) and (d.get("tool_input") or {}).get("command")]
        what = f"도구: {', '.join(names)}" + (f"; 명령: {' | '.join(cmds[:3])}" if cmds else "")
        # Codex evidence is a failed command's output: it cannot tell a policy refusal, an approval wait and an OS error apart.
        kind = ("권한 관련 명령 실패(정책 거절·승인 대기·일반 OS 오류 구분 불가 — 미확인)" if any("evidence" in d for d in denied)
                else "로컬 CLI 권한 정책상 거부")
        pause = (f"{kind}로 실행이 불완전합니다 ({what}). 자동 권한 상승 없이 중지합니다. "
                 "로컬 CLI 설정을 직접 확인한 뒤 Retry 하세요 (worktree·PR·세션 보존).")
        if b["method"] == MAINTENANCE_METHOD and b["state"] in ("PRODUCING", "FIXING"):
            # A failed command is evidence, not the verdict: the Maintainer's own fix / no-PR diagnosis gates decide (#5471).
            why = None if b["state"] == "FIXING" else self._denied_run_problem(b)
            if why is None or isinstance(why, NoOwnedPR):
                route = ("리뷰 수정 완료 검증" if b["state"] == "FIXING"
                         else "소유 PR·push된 HEAD 확인" if why is None else "PR 없는 Maintainer 진단 결과 검증")
                self._note_denials(b, f"권한 관련 명령 실패 {len(denied)}건({what}) — 실패 증거를 보존하고 기존 {route}으로 판정합니다")
                return True
            self._fail(b, "PAUSED", f"{pause} 완료 증거 없음: {why}")
            return False
        why = self._denied_run_problem(b)
        if why is None:
            self.store.log(b["id"], f"권한 거부 {len(denied)}건({what}) 있었으나 소유 PR·push된 HEAD로 "
                           "필수 작업 완료를 확인했습니다 — 리뷰 감시로 인계", "warn")
            return True
        self._fail(b, "PAUSED", f"{pause} 완료 증거 없음: {why}")
        return False

    def _note_denials(self, b, msg: str) -> None:
        """Record a run's permission-failure evidence once per run (verdict re-entry and Retry never repeat it)."""
        run = self._last_run(b)
        key = f"denial_noted_{b['id']}_{run['id'] if run else 0}"
        if self.store.get(key) is None:
            self.store.log(b["id"], msg, "warn")
            self.store.set(key, "1")

    def _denied_run_problem(self, b) -> str | None:
        """Why a run with permission denials cannot be accepted as complete, or None when the evidence is conclusive."""
        try:
            info = self._find_recovery_pr(b)
            if info is None:
                return NoOwnedPR("소유 브랜치에 PR이 없습니다")
            if b["pr_number"] and info["number"] != b["pr_number"]:
                return f"PR #{info['number']}이 기록된 PR #{b['pr_number']}과 다릅니다"
            if info["state"] != "open" or info["merged"]:
                return f"PR #{info['number']}이 열린 상태가 아닙니다"
            if b["state"] == "FIXING":
                # A pending review blocker is semantic: Part verify passes before and after, and a new HEAD proves only
                # some change. Nothing shows the denied edit was non-required, so the fix flow is preserved (PAUSED).
                return "리뷰 피드백 수정 실행의 권한 거부는 필수 편집이 반영됐다는 증거가 없어 완료로 인정하지 않습니다"
            wt = Path(b["worktree"])
            if self.git.dirty(wt).strip():
                return "worktree에 미커밋 변경이 있습니다"
            # The same proof as a clean run is the owned open PR carrying the local HEAD from a clean worktree (the
            # review gates validate the content).
            return None if self.git.head(wt) == info["head_sha"] else "worktree HEAD가 PR HEAD와 다릅니다(push 안 됨)"
        except TRANSIENT:
            raise
        except Exception as e:
            return f"확인 실패: {e}"

    def _scan_report(self, b) -> bool:
        """A producer's structured shared-defect report (its own worktree scratch file) pauses its batch. True: handled.

        The file must be unchanged since the previous tick while the AI still runs (it may be mid-write); the Maintainer
        itself never reports. The same content is the same event, so it is processed once.
        """
        if b["method"] == MAINTENANCE_METHOD:
            return False
        f = Path(b["worktree"]) / defects.REPORT_FILE
        try:
            st = f.stat()
            raw = f.read_text("utf-8", errors="replace")
        except OSError:
            return False
        if not raw.strip():
            return False
        key = defects.report_event_key(b["id"], raw)
        prior = self.store.defect_by_event(key)
        while prior is not None and prior["state"] == "RELEASED":
            # The same content written again after its fix was applied (resolved reports are archived at release) is
            # new evidence that the defect still reproduces on the fixed HEAD: a new event, not the resolved one.
            key = f"{key}:after:{prior['id']}"
            prior = self.store.defect_by_event(key)
        if prior is not None:
            return False
        ad = self._adapter(b["producer"])
        live = bool(b["pid"]) and ad.alive(b["pid"])
        sig, sig_key = f"{st.st_mtime_ns}:{st.st_size}", f"defect_file_{b['id']}"
        if live and self.store.get(sig_key) != sig:
            self.store.set(sig_key, sig)
            return False
        if live:
            ad.stop(b["pid"])   # the PID is cleared only once the exit is confirmed (_reap_stopped)
        self.maint.report(b, "report", key, raw)
        return True


    def _record_progress(self, b) -> None:
        """Observed progress of the current worktree only: the refinement checkpoint's saved chunks."""
        if b["method"] in REFINE_METHODS:
            try:
                done, total = refine.progress(refine.ops(b).checkpoint(b["worktree"], b["shard"]))
            except (OSError, ValueError, KeyError, TypeError, refine.RefineError):
                return
            fields = {"records_done": None, "progress_kind": "chunks" if total else None,
                      "progress_done": done if total else None, "progress_total": total if total else None}
            changed = {key: value for key, value in fields.items() if value != b[key]}
            if changed:
                self.store.update(b["id"], **changed)
            return
        # Maintainer batches have no saved-progress artifact (#9933 removed the Stage 1 Candidate counters).

    def _run_ok(self, b) -> None:
        if b["method"] in REFINE_METHODS and b["state"] == "PRODUCING" and \
                isinstance(b["run_kind"], str) and b["run_kind"].startswith("s3_chunk_"):
            return self._run_ok_stage3_chunk(b)
        if b["state"] == "FIXING" and b["method"] in REFINE_METHODS and \
                (baseline := self._refine_fix(b).baseline(b)) is not None and self._refine_fix(b).apply(b, baseline):
            return
        try:
            if b["state"] == "PRODUCING":
                info = self._find_pr(b)
                if info is None:
                    if b["method"] == MAINTENANCE_METHOD:
                        return self._maintainer_without_pr(b)
                    refusal = self._adapter(b["producer"]).policy_refusal(Path(b["log_file"]))
                    if refusal:   # the local CLI policy stopped the PR step: keep everything, wait for the operator
                        return self._fail(b, "PAUSED", f"{refusal}. PR이 만들어지지 않았습니다. 로컬 설정을 확인한 뒤 "
                                          "Retry 하세요 (worktree·브랜치·세션 보존).")
                    cause = self.maint.resolved_note(b, short=True)
                    return self._fail(b, "ERROR", "AI가 정상 종료했지만 PR을 찾지 못했습니다 "
                                      "(자동 재생산 안 함, 로그 확인 후 Retry)." + (f" {cause}" if cause else ""))
            else:
                info = self.gh.pull(b["pr_number"])
        except DuplicateClaim as e:
            return self._fail(b, "ERROR", str(e))
        except TRANSIENT:
            raise
        except Exception as e:
            return self._fail(b, "ERROR", f"GitHub 조회 실패: {e}")
        if b["state"] == "FIXING":
            if self._check_fix_head(b, info) != "ok":
                return
            if b["method"] == MAINTENANCE_METHOD:
                if info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"]:
                    return self._fail(b, "ERROR", "리뷰 수정 완료 PR의 번호 또는 소유 브랜치가 다릅니다. worktree·PR을 보존합니다.")
                if info.get("state") != "open" or info.get("merged"):
                    return self._fail(b, "ERROR", "리뷰 수정 완료 시 소유 PR이 열린 상태가 아닙니다. worktree·PR을 보존합니다.")
                if problem := self._complete_producer_fix_events(b, info if b["method"] == MAINTENANCE_METHOD else None):
                    if b["method"] == MAINTENANCE_METHOD:
                        return self._maintainer_fix_problem(b, problem)
                    return self._fail(b, "ERROR", problem)
            if b["method"] in REFINE_METHODS:
                if problem := self._stage3_fix_completion_problem(b, info):
                    return self._fail(b, "ERROR", problem)
            elif info["head_sha"] == b["head_sha"]:
                self.store.log(b["id"], "수정 실행이 끝났지만 새 HEAD 없음 (코멘트로만 응답했을 수 있음)", "warn")
        self._to_review(b, info)

    def _maintainer_fix_problem(self, b, problem: str) -> None:
        """A missing reply or completion record of a Maintainer fix continues the attempt; other problems stop it."""
        if isinstance(problem, FixIncomplete):
            return self.maint.continue_later(self.store.batch(b["id"]), "fix_incomplete",
                                             f"{problem} {self._maintainer_run_facts(b)}", "fix")
        return self._fail(b, "ERROR", problem)

    def _maintainer_without_pr(self, b) -> None:
        """A Maintainer run ended without an adoptable PR: hand it off, continue it, or stop at a boundary (#5245).

        A run ending (exit 0, a "cannot" answer, a comment) is never completion and never a parked ERROR by itself.
        Only a verified handoff completes the attempt; an integrity/ownership boundary stops it with its reason; every
        other case continues the same attempt with the exact reason through the continuation queue.
        """
        result = self.maint.finish_diagnosis(b)
        if result.kind in (maint_results.HANDED_OFF, maint_results.DEFERRED):
            return   # proof-backed handoff (#3409) or a later re-judgement: not production completion
        if result.kind == maint_results.BLOCKED:
            current = self.store.batch(b["id"])
            if current is not None and current["state"] == "PRODUCING":
                self._fail(current, "ERROR", f"Maintainer 결과를 받을 수 없는 무결성·소유권 경계 [{result.reason}]: "
                           f"{result.fact}. worktree·증거를 보존합니다. 경계를 확인한 뒤 운영자 Retry로 같은 attempt를 재개합니다.")
            return
        if result.kind == maint_results.NOT_DIAGNOSIS or result.reason == "no_pr_no_result":
            refusal = self._adapter(b["producer"]).policy_refusal(Path(b["log_file"]))
            if refusal:   # the local CLI policy stopped the PR step: an independently confirmed external condition
                return self._fail(b, "PAUSED", f"{refusal}. PR이 만들어지지 않았습니다. 로컬 설정을 확인한 뒤 "
                                  "Retry 하세요 (worktree·브랜치·세션 보존).")
            result = maint_results.DiagnosisResult(maint_results.CONTINUE, "no_pr_no_result",
                                                   "PR도 구조화 진단 결과도 없이 실행이 끝났습니다. " + self._maintainer_run_facts(b))
        self.maint.continue_later(b, result.reason, result.fact, "produce")

    def _maintainer_run_facts(self, b) -> str:
        """Observed facts of the ended run, for the next run's handoff; an unobservable fact is stated as unknown."""
        facts = []
        runs = self.store.runs(b["id"])
        facts.append(f"exit={runs[0]['exit_status'] if runs else 'unknown'}")
        try:
            cls = self._classify_run(b["producer"], b["log_file"])
            if cls:
                facts.append(f"run_class={cls}")
        except Exception:
            facts.append("run_class=unknown")
        wt = Path(b["worktree"])
        try:
            base = self.store.get(f"m_base_head_{b['id']}")
            head = self.git.head(wt)
            facts.append(f"head={'시작 HEAD 그대로' if head == base else (head or 'unknown')[:12]}")
            facts.append(f"remote_branch={'있음' if self.git.remote_head(b['branch']) else '없음'}")
            dirty = self.git.dirty(wt).strip()
            facts.append(f"uncommitted={len(dirty.splitlines()) if dirty else 0}")
        except Exception:
            facts.append("git=unknown")
        cause = self.maint.resolved_note(b, short=True)
        if cause:
            facts.append(cause)
        return ", ".join(facts)

    def _stage3_fix_result_problem(self, b, info, verified: str | None = None) -> str | None:
        """Accept a Stage 3 review fix only when its owned PR still has the shard scope and verify passes on its HEAD.

        `verified` is the HEAD this same call already verified exactly before pushing it (#6555); it is not re-run."""
        if (info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"]
                or info.get("state") != "open" or info.get("merged")):
            return f"{self._stage(b)} 리뷰 수정이 열린 소유 PR 번호/head 브랜치에서 끝나지 않았습니다. worktree와 PR을 보존합니다."
        head = info.get("head_sha")
        if not isinstance(head, str) or not re.fullmatch(r"[a-f0-9]{40}", head):
            return f"{self._stage(b)} 리뷰 수정 PR HEAD가 유효한 commit SHA가 아닙니다. PR을 보존합니다."
        try:
            files = self.gh.pull_files(b["pr_number"])
            shard = refine.ops(b).validate_pr(info, files)
        except TRANSIENT:
            raise
        except Exception as error:
            return f"{self._stage(b)} 리뷰 수정 PR 파일 범위를 검증할 수 없습니다: {error}. PR을 보존합니다."
        if shard != b["shard"]:
            return f"{self._stage(b)} 리뷰 수정 PR 샤드 {shard}가 소유 샤드 {b['shard']}와 다릅니다. PR을 보존합니다."
        if verified == head:
            return None
        try:
            ok, detail = self._refine_verify(b, head)
        except TRANSIENT:
            raise
        except Exception as error:
            return f"{self._stage(b)} 리뷰 수정 HEAD 검증을 실행할 수 없습니다: {error}. PR을 보존합니다."
        if not ok:
            return f"{self._stage(b)} 리뷰 수정 HEAD의 shard verify 실패: {detail}. PR을 보존합니다."
        return None

    def _stage3_fix_completion_problem(self, b, info, verified: str | None = None) -> str | None:
        """Share the same PR scope, exact-HEAD verify and event-reply gate across every fix completion route."""
        if problem := self._stage3_fix_result_problem(b, info, verified):
            return problem
        return self._complete_producer_fix_events(b)

    def _refine_fix(self, b):
        """The Review FIXING Coordinator of this refinement batch's Stage."""
        return self._refine_fix_for(refine.spec_for(b))

    def _refine_fix_for(self, spec):
        """A Stage's coordinator: it applies that Stage's own CLI `amend` and shares Stage 3's completion gate."""
        if spec.id not in self.refine_fix:
            self.refine_fix[spec.id] = fixcoord.ReviewFixCoordinator(self, spec.fix, fixcoord.FixStage(
                allowed=lambda b, paths=(): spec.scope(b["shard"], paths),
                amend=lambda b, baseline, wt, rel: self.git.refine_amend(wt, spec.cli, b["shard"], baseline["base"], rel),
                rejected=RefineAmendRejected,
                verify_exact=self._refine_verify,
                completion=self._stage3_fix_completion_problem))
        return self.refine_fix[spec.id]

    def _s3_fix_context(self, b, events, base: str, head: str) -> str:
        """Bounded Stage 3 review context (#6555): the PR's decisions by base row, for the Senses the review names, or
        every edit of the PR when it names none. The AI reads nothing else to judge, so a failed lookup is a PromptError
        and no session starts."""
        wt = Path(b["worktree"])
        named = sorted(set(re.findall(r"\bw\d+-s\d+\b", "\n".join(str(e.get("body") or "") for e in events))))
        try:
            listed = self.git.refine_decisions(wt, refine.spec_for(b).cli, b["shard"], base, named or None)
        except TRANSIENT:
            raise
        except GitError as e:
            # Fail closed: without the PR's decisions the judgment would have no evidence, so no session starts and
            # the review events stay unanswered (#6599 review).
            raise prompts.PromptError(f"{self._stage(b)} 리뷰 수정 PR context(CLI decisions)를 만들지 못했습니다: {e}. "
                                      "PR과 리뷰 이벤트를 보존합니다") from e
        if isinstance(listed.get("senses"), dict) and refine.spec_for(b).verify_judgments:
            # D1 (#10171), D2, D3 (a Drop result carries `senses`; S5 keeps its judgments too but returns the edit diff): the PR is its kept Sense verdicts. Show those of the named Senses (with their base Relations),
            # or only the verdict counts when the review names none; never the whole verdict list or Relation diff.
            verdicts = [row for row in listed["decisions"] if row.get("sense") in set(named)]
            lines = [f"base {base}; PR HEAD {head}; verdicts {json.dumps(listed['senses'], ensure_ascii=False)}; "
                     f"this PR removes {listed.get('removed_relations')} relations"
                     + (f" and adds {listed['added_relations']} ID Links" if listed.get("added_relations") else "")
                     + f" in {len(listed.get('changed_files') or [])} files."]
            if named:
                lines.append(f"Verdicts of the named Senses {', '.join(named)}:")
                lines += [json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in verdicts]
                rows = listed.get("rows") or []
                if rows:
                    lines.append(f"Their base Relations with this PR's drop/keep{f' (first {S3_FIX_CONTEXT_ROWS} of {len(rows)})' if len(rows) > S3_FIX_CONTEXT_ROWS else ''}:")
                    lines += [json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows[:S3_FIX_CONTEXT_ROWS]]
            return "\n".join(lines)
        rows = listed.get("rows") or []
        scope = f"every base row of the named Senses {', '.join(named)}"
        if not rows:
            rows = listed["decisions"]
            scope = ("every edit of this PR" + (f" (the named Senses {', '.join(named)} have no base row in this shard)"
                                                  if named else ""))
        counts = {action: sum(1 for d in listed["decisions"] if d.get("action") == action) for action in ("drop", "repair")}
        summary = (f"this PR adds {listed['counts'].get('add')}, drops {listed['counts'].get('drop')} and sets "
                   f"{listed['counts'].get('set')} relations by key" if isinstance(listed.get("counts"), dict) else
                   f"this PR drops {counts['drop']} and repairs {counts['repair']} base rows")
        lines = [f"base {base}; PR HEAD {head}; {summary}.",
                 f"Rows below: {scope}{f' (first {S3_FIX_CONTEXT_ROWS} of {len(rows)})' if len(rows) > S3_FIX_CONTEXT_ROWS else ''}."]
        if isinstance(listed.get("value"), dict):
            # S5 (#12314): the value judgments the Adds were made under; an Add is allowed only from a Sense judged Y.
            lines.append(f"Value judgments of this PR {json.dumps(listed['value'])}; a new Add needs its source Sense judged Y"
                         + (f"; named Senses {json.dumps(listed['values'], ensure_ascii=False)}." if listed.get("values") else "."))
        lines += [json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows[:S3_FIX_CONTEXT_ROWS]]
        return "\n".join(lines)

    @staticmethod
    def _merged_owned_pr(b, info) -> bool:
        """Merge is a fact about the PR: a merged PR on this batch's owned branch.

        The merge normally deletes its remote branch, so only the remote-HEAD comparison is waived for it; ownership,
        reconcile scope, base commit, worktree HEAD and Part/exact-HEAD verify still apply."""
        return (info.get("merged") is True and info.get("state") == "closed"
                and info.get("head_ref") == b["branch"] and isinstance(info.get("number"), int))


    @staticmethod
    def _file_sha256(path: Path) -> str | None:
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


    def rebind_integrated_fix_baseline(self, b, key: str, baseline: dict) -> dict:
        """A review-fix judgment is bound to the HEAD it was written against. When the approved shared-defect fix was
        integrated into this branch meanwhile (a RELEASED worktree defect, or one OVERRIDDEN by a later recurrence of the same Issue, whose
        integrated HEAD is the current HEAD and which contains the old baseline HEAD), move the baseline forward to it; anything else is returned unchanged."""
        wt = Path(b["worktree"])
        try:
            head = self.git.head(wt)
            if head == baseline.get("head") or not isinstance(baseline.get("head"), str):
                return baseline
            # Any earlier incident of this batch whose worktree integration produced this HEAD: a later runtime-only
            # release (or an OVERRIDDEN recurrence) must not strand the judgment bound to the pre-integration HEAD.
            if not any(d["batch_id"] == b["id"] and d["state"] in ("RELEASED", "OVERRIDDEN")
                       and d["fix_kind"] == "worktree" and d["integrated_sha"] == head
                       for d in self.store.defects(("RELEASED", "OVERRIDDEN"))):
                return baseline
            if (self.git.registered(wt) != b["branch"] or self.git.dirty(wt).strip()
                    or not self.git.contains(wt, baseline["head"])):
                return baseline
        except TRANSIENT:
            raise
        except Exception:
            return baseline
        moved = {**baseline, "head": head}
        self.store.set(key, json.dumps(moved, sort_keys=True))
        self.store.log(b["id"], f"승인된 공통 수정 통합으로 리뷰 수정 판정 기준을 HEAD {head[:10]}로 전환했습니다.")
        return moved


    START_FAILURE_PREFIX = "AI 실행 시작 실패"

    def _spawn_never_started(self, b, spawn: dict, attempt: dict, current: dict) -> bool:
        """True only with durable proof that this reservation's launch FAILED before any worker existed (#6920).

        Absence of files is never proof: the detached wrapper writes `<exit>.pid` after `Popen` returns and the parent
        stores the pid/run row after that, so a restart in between would look identical to a never-started launch.
        Proof is (1) the `start_failed` marker `_launch` stored when `ad.start` raised, or (2) for a reservation made
        before that marker existed, a start-failure audit event newer than the last consumed one and not older than this
        reservation's own launch second (so an earlier launch's failure never vouches for it). Either way no exit/pid file may exist and the log must be absent or empty."""
        log, ex = spawn.get("log_file"), spawn.get("exit_file")
        if not isinstance(log, str) or not isinstance(ex, str):
            return False
        try:
            if Path(ex).exists() or Path(ex + ".pid").exists():
                return False
            logp = Path(log)
            if logp.exists() and logp.stat().st_size != 0:
                return False
            if spawn.get("start_failed") is True:
                return True
            consumed = current.get("start_failure_consumed_event", 0)
            # Attribute the event to THIS reservation: `_launch` names the log `batch-<id>-<launch second>.log` and a
            # later reservation only exists after the earlier failure moved the batch out of PRODUCING, so an earlier
            # launch's failure event is older than this launch second. No parseable launch time => no attribution.
            m = re.fullmatch(r"batch-\d+-(\d+)\.log", logp.name)
            if m is None or type(consumed) is not int:
                return False
            launched_at = int(m.group(1))
            def refused(msg: str) -> bool:   # only a fork/exec refusal (`[Errno N]`) proves no child existed
                found = re.search(r"\[Errno (\d+)\]", msg)
                return str(msg).startswith(self.START_FAILURE_PREFIX) and found is not None \
                    and int(found.group(1)) in NO_CHILD_ERRNOS
            return any(e["id"] > consumed and e["ts"] >= launched_at and refused(str(e["msg"]))
                       for e in self.store.batch_events(b["id"]))
        except (OSError, KeyError, TypeError):
            return False


    def _converge_to_latest_base(self, wt, branch: str, target: str, attempts: int = 12) -> bool:
        """Merge origin/<target> until the worktree contains its freshly fetched tip; True if any merge happened.

        A busy master can advance between consecutive fetches, so a fixed few passes turned a benign race into a
        batch ERROR. Merge conflicts still raise IntegrationBlocked from integrate(); only exhausting the bound is
        reported as transient so the tick asks again with the worktree preserved."""
        integrated = False
        for _ in range(attempts):
            latest = self.git.fetch_base(target)
            if self.git.contains(wt, latest):
                return integrated
            self.git.integrate(wt, branch, target, latest)
            integrated = True
        latest = self.git.fetch_base(target)
        if self.git.contains(wt, latest):
            return integrated
        raise GitTransient(f"latest {target} kept advancing during integration; preserving the worktree")


    # ---- PR creation ----------------------------------------------------------------------------------------------
    def _create_pr_once(self, b, title: str, body: str, labels: list[str]) -> None:
        """Open the batch PR at most once. Invariant: while it is unknown whether a create request made a PR, the request is
        never repeated; only the owned-branch lookup is (a transient 'unconfirmed' outcome raises GhTransient)."""
        key = f"pr_create_{b['id']}"
        raw = self.store.get(key)
        if raw is None:
            self.store.set(key, json.dumps({"head": self._local_head(b), "at": self.clock()}))
            try:
                self.gh.create_pr(b["branch"], self.cfg["base_branch"], title, body, labels)
            except GhTransient as e:   # unknown whether GitHub created it: look, never create again
                self.store.log(b["id"], f"PR 생성 응답 오류(생성 여부 미확정, 재생성 금지): {e}", "warn")
            except GhError as e:   # gh got an answer: a definite rejection unless it says the PR is already there
                if "already exists" not in str(e).lower():   # a definite rejection: nothing was created
                    self.store.delete(key)
                    return self._fail(b, "ERROR", f"PR 생성이 거부되었습니다(생성되지 않음): {e}. worktree·브랜치를 보존합니다.")
                self.store.log(b["id"], f"PR 생성이 같은 head/base의 기존 PR을 보고했습니다 — 소유권·HEAD를 확인합니다: {e}", "warn")
            except Exception as e:   # no answer to interpret (lost response, local failure): outcome unknown, never create again
                self.store.log(b["id"], f"PR 생성 응답 오류(생성 여부 미확정, 재생성 금지): {e}", "warn")
            raw = self.store.get(key)
        info = self._find_recovery_pr(b)
        if info is not None:
            self.store.delete(key)
            return self._to_review(b, info)
        try:
            waited = self.clock() - float(json.loads(raw)["at"])
        except (TypeError, ValueError, KeyError):
            waited = 0
        if waited >= self.cfg["pr_head_lag_timeout_seconds"]:
            # Past the head-lag window the owned-branch listing still shows no PR, so the earlier request created none
            # (a rejected/lost create, #2810): forget the marker and let the next pass ask exactly once more.
            self.store.delete(key)
            raise GhTransient("PR 생성 여부 확인 시간 초과 — 소유 브랜치에 PR이 없어 생성 요청을 한 번 다시 보냅니다(복구 대기)")
        raise GhTransient("PR 생성 반영 대기(목록 조회만 반복, 재생성 없음)")

    def _fix_kind(self, b) -> str:
        """Refinement review fixes start a bounded fresh session; the Maintainer resumes its own session when it has one."""
        if b["method"] in REFINE_METHODS:
            return "fix_new"
        return "fix_resume" if b["session_id"] else "fix_new"

    @_single_launch_scope
    def _retry_producer_fix(self, b) -> None:
        """Owner Retry rechecks the attached PR and current-HEAD blockers before assigning incomplete review events."""
        try:
            info, events = self._events(b)
            if info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"]:
                return self._fail(b, "ERROR", "Retry 차단: 현재 PR 번호 또는 head 브랜치가 배치 소유권과 다릅니다. 보존합니다.")
            if info.get("state") != "open" or info.get("merged"):
                return self._fail(b, "ERROR", "Retry 차단: 소유 PR이 열린 상태가 아닙니다. worktree와 PR을 보존합니다.")
            local = self.git.head(Path(b["worktree"]))
            if local != info["head_sha"]:
                self._fast_forward_pr_head(b, info)
                info, events = self._events(b)  # re-read review events after safe synchronization
                if info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"] \
                        or info.get("state") != "open" or info.get("merged"):
                    return self._fail(b, "ERROR", "Retry 중 소유 PR이 바뀌었습니다. worktree와 PR을 보존합니다.")
                if self.git.head(Path(b["worktree"])) != info["head_sha"]:
                    return self._fail(b, "ERROR", "Retry 중 local HEAD와 현재 PR HEAD가 일치하지 않습니다. 보존합니다.")
            remote = self.git.remote_head(b["branch"])
            if remote != info["head_sha"]:
                return self._fail(b, "ERROR", f"Retry 차단: 원격 소유 브랜치와 PR HEAD가 다릅니다 ({remote} / {info['head_sha']}). 보존합니다.")
            if b["head_sha"] != info["head_sha"]:
                self.store.update(b["id"], head_sha=info["head_sha"])
                b = self.store.batch(b["id"])
            events, problem = self._retryable_producer_fix_events(b, events)
            if problem:
                return self._fail(b, "ERROR", problem)
            if not events:
                self._to_review(b, info, "운영자 Retry: 현재 HEAD에 유효한 미해결 리뷰 이벤트가 없어 오래된 이벤트를 다시 실행하지 않았습니다.")
                return self.store.log(b["id"], "운영자 Retry: 현재 HEAD의 미해결 리뷰 이벤트 없음 — 리뷰 감시로 복귀")
            return self._launch(b, self._fix_kind(b), events)
        except TRANSIENT:
            raise
        except Exception as e:
            return self._fail(b, "ERROR", f"Retry 전 현재 PR/HEAD/리뷰 확인 실패: {e}. worktree와 PR을 보존합니다.")

    def _retryable_producer_fix_events(self, b, events) -> tuple[list[dict], str | None]:
        """Skip proven completions; recover legacy launch-time markers only when missing reply evidence proves a gap."""
        pending = []
        for event in events:
            row = self.store.handled_event(b["id"], b["pr_number"], b["head_sha"], event["key"])
            if row is None or row["status"] == "CLAIMED":
                pending.append(event)
                continue
            if row["status"] == "HANDLED":
                continue
            if row["status"] != "LEGACY":
                return [], f"알 수 없는 리뷰 이벤트 상태 {row['status']!r}; 이벤트와 PR을 보존했습니다."

            # Before #2322, the marker was written immediately after add_run(). Correlate only a nearby prior fix run;
            # if the old evidence cannot be tied to that event, do not revive or overwrite it speculatively.
            prior_runs = [run for run in self.store.runs(b["id"])
                          if isinstance(run["kind"], str) and run["kind"].startswith("fix")
                          and run["started_at"] is not None and run["started_at"] <= row["ts"]]
            prior_run = max(prior_runs, key=lambda run: run["started_at"], default=None)
            if prior_run is None or row["ts"] - prior_run["started_at"] > 60:
                return [], (f"legacy 이벤트 {event['key']}의 과거 fix 실행을 정확히 연결할 수 없어 자동 복구하지 않았습니다. "
                            "기록을 보존했습니다. 오너가 실행·답글 증거를 확인해야 합니다.")
            replies = []
            for comment in self.gh.issue_comments(b["pr_number"]):
                user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
                if (str(user.get("login") or "").casefold() == str(self.cfg["expected_account"]).casefold()
                        and str(comment.get("body") or "").strip() and comment.get("id") is not None
                        and reviews._ts(comment.get("created_at")) >= prior_run["started_at"]):
                    replies.append(comment)
            if replies:
                return [], (f"legacy 이벤트 {event['key']}의 과거 fix 실행 뒤 PR 답글이 있어 완료 여부가 모호합니다. "
                            "이벤트와 PR을 보존하고 자동 재실행하지 않았습니다.")
            pending.append(event)
            self.store.log(b["id"], f"운영자 Retry: legacy 리뷰 이벤트 {event['key']}의 관련 fix 실행은 있으나 "
                           "실행 후 PR 답글 증거가 없어 미완료 이벤트로 복구합니다.", "warn")
        return pending, None

    def _run_bound_app_replies(self, run, pr, comments) -> set[int]:
        """Bind a Codex app reply to its actual successful tool call and the unchanged GitHub comment."""
        try:
            found = set()
            for line in Path(run["log_file"]).read_text("utf-8").splitlines():
                try:
                    event = json.loads(line)
                    item = event.get("item", {})
                    if (event.get("type") != "item.completed" or item.get("type") != "mcp_tool_call"
                            or item.get("server") != "codex_apps" or item.get("tool") != "github.add_comment_to_issue"
                            or item.get("status") != "completed" or item.get("error") is not None):
                        continue
                    args, result = item["arguments"], item["result"]
                    comment_id = result["structured_content"]["id"]
                    if (args.get("repo_full_name") != self.cfg["repo"] or args.get("pr_number") != pr
                            or type(comment_id) is not int or not isinstance(args.get("comment"), str)):
                        continue
                    for comment in comments:
                        if (comment.get("id") == comment_id and comment.get("body") == args["comment"]
                                and reviews._ts(comment.get("created_at")) >= run["started_at"]):
                            found.add(comment_id)
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
            return found
        except (OSError, UnicodeError, TypeError):
            return set()

    def _complete_producer_fix_events(self, b, maintainer_info=None) -> str | None:
        """A fix event is complete only after its exact run, owned PR and a new PR reply are confirmed."""
        try:
            claim = json.loads(self.store.get(f"fix_claim_{b['id']}") or "")
            run = self._last_run(b)
            if (not isinstance(claim, dict) or claim.get("status") != "CLAIMED"
                    or claim.get("pr") != b["pr_number"] or claim.get("head_sha") != b["head_sha"]
                    or not isinstance(claim.get("event_keys"), list) or not claim["event_keys"]
                    or run is None or claim.get("run_id") != run["id"] or not run["kind"].startswith("fix")
                    or run["ended_at"] is None or str(run["exit_status"]) != "0"
                    or self.store.get(f"verified_completion_run_{b['id']}") != str(run["id"])):
                return FixIncomplete("수정 완료 증거가 현재 PR/HEAD에 배정된 fix 실행과 일치하지 않습니다. 리뷰 이벤트는 미완료로 보존했습니다.")
            conflict_keys = [key for key in claim["event_keys"] if key.startswith("conflict:")]
            if conflict_keys:
                current = self.gh.pull(b["pr_number"])
                if (maintainer_info is None or current.get("number") != b["pr_number"]
                        or current.get("state") != "open" or current.get("merged")
                        or current.get("head_ref") != b["branch"]
                        or current.get("base_ref") != self.cfg["base_branch"]
                        or current.get("head_sha") != maintainer_info.get("head_sha")
                        or self.git.registered(Path(b["worktree"])) != b["branch"]
                        or self.git.head(Path(b["worktree"])) != current.get("head_sha")
                        or self.git.remote_head(b["branch"]) != current.get("head_sha")):
                    return "충돌 수정 완료 시 PR/worktree/원격 소유 HEAD가 일치하지 않습니다. 보존합니다."
                if (len(conflict_keys) != 1
                        or not re.fullmatch(r"conflict:[a-f0-9]{40}", conflict_keys[0])
                        or maintainer_info.get("head_sha") == claim["head_sha"]
                        or not self.git.contains(Path(b["worktree"]), claim["head_sha"])
                        or not self.git.contains(Path(b["worktree"]), conflict_keys[0].split(":", 1)[1])):
                    return "충돌 수정 HEAD가 원래 PR HEAD와 기준 커밋을 모두 포함하지 않습니다. worktree와 이벤트를 보존합니다."
            replies = []
            comments = self.gh.issue_comments(b["pr_number"])
            app_reply_ids = self._run_bound_app_replies(run, b["pr_number"], comments)
            for comment in comments:
                user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
                if ((str(user.get("login") or "").casefold() != str(self.cfg["expected_account"]).casefold()
                     and comment.get("id") not in app_reply_ids)
                        or not str(comment.get("body") or "").strip()
                        or reviews._ts(comment.get("created_at")) < run["started_at"]
                        or comment.get("id") is None):
                    continue
                replies.append(comment)
            event_replies = {}
            for comment in replies:
                body_lines = {line.strip() for line in str(comment.get("body") or "").splitlines()}
                for key in claim["event_keys"]:
                    marker = ("WarRoom-CI-Event" if key.startswith("ci:") else
                              "WarRoom-Conflict-Event" if key.startswith("conflict:") else "WarRoom-Review-Event")
                    if (f"{marker}: {key}" in body_lines
                            and (not key.startswith(("ci:", "conflict:")) or (maintainer_info is not None
                                 and maintainer_info.get("head_sha") != claim["head_sha"]
                                 and f"WarRoom-{'CI' if key.startswith('ci:') else 'Conflict'}-Fix-Head: {maintainer_info.get('head_sha')}" in body_lines))):
                        comment_id = int(comment["id"])
                        old = event_replies.get(key)
                        if old is None or (reviews._ts(comment.get("created_at")), comment_id) > old[0]:
                            event_replies[key] = ((reviews._ts(comment.get("created_at")), comment_id), comment_id)
            for key, (_order, reply_id) in event_replies.items():
                self.store.mark_handled(b["id"], b["pr_number"], claim["head_sha"], [key],
                                        run_id=run["id"], reply_id=reply_id)
            missing = [key for key in claim["event_keys"] if key not in event_replies]
            if missing:
                claim.update(status="PARTIAL" if event_replies else "CLAIMED",
                             handled_event_keys=sorted(event_replies), missing_event_keys=missing,
                             completed_at=self.clock() if event_replies else None)
                self.store.set(f"fix_claim_{b['id']}", json.dumps(claim, sort_keys=True))
                if not event_replies:
                    return FixIncomplete(f"fix 실행 #{run['id']}의 성공 응답은 확인했지만 PR #{b['pr_number']}에 리뷰 이벤트 키가 표시된 "
                                         "실행 후 답글이 없습니다. 이벤트는 미완료로 보존했습니다. 원인 확인 후 소유자 Retry가 필요합니다.")
                return FixIncomplete(f"fix 실행 #{run['id']}의 PR 답글은 확인했지만 답변 증거가 없는 리뷰 이벤트가 남았습니다: "
                                     f"{', '.join(missing)}. 표시된 이벤트만 완료 처리하고 나머지는 보존했습니다. 원인 확인 후 소유자 Retry가 필요합니다.")
            reply_ids = {key: reply_id for key, (_order, reply_id) in event_replies.items()}
            claim.update(status="HANDLED", reply_ids=reply_ids, completed_at=self.clock())
            self.store.set(f"fix_claim_{b['id']}", json.dumps(claim, sort_keys=True))
            return None
        except TRANSIENT:
            raise
        except Exception as e:
            return f"리뷰 수정 완료 증거 조회 실패: {e}. 이벤트는 미완료로 보존했습니다."


    def _to_review(self, b, info, recovery_note: str | None = None) -> None:
        if self._merged_owned_pr(b, info):   # already merged: recover through MERGED→CLEANUP, never back to review
            self._enter_merged(b, info, "기존 소유 PR 재발견:")
            return
        self.store.update(b["id"], state="WAITING_REVIEW", pr_number=info["number"],
                          head_sha=info["head_sha"], error=recovery_note, retries=0)
        self._clear_batch_retry(b["id"])
        self.store.delete(f"pr_create_{b['id']}")
        self.store.log(b["id"], f"PR #{info['number']} HEAD {info['head_sha'][:10]} 리뷰 대기")

    def _pr_protected_paths(self, b, info) -> set[str]:
        """Return this PR's exact output paths whose contents must not change in an Update branch merge."""
        try:
            files = self.gh.pull_files(info["number"])
            if not isinstance(files, list) or any(not isinstance(f, dict) or not isinstance(f.get("path"), str)
                                                  for f in files):
                raise FastForwardBlocked("PR 파일 목록을 확인할 수 없습니다")
            paths = {f["path"] for f in files}
            if b["method"] in REFINE_METHODS:
                # A cross-shard Stage's PR edits other shards' files by design (#9928, #11415): its ownership is the
                # title shard and file scope `validate_pr` proves below, not one claim per touched shard file.
                if not refine.spec_for(b).cross_shard:
                    found = batches.pr_claims(b, {"number": info["number"], "files": files})
                    if found != ([batches.expected_claim(b)] if files else []):
                        raise FastForwardBlocked(
                            f"PR #{info['number']}의 {self._stage(b)} 산출물 소유권이 샤드와 일치하지 않습니다")
                try:
                    shard = refine.ops(b).validate_pr(info, files)
                except refine.RefineError as error:
                    raise FastForwardBlocked(str(error)) from error
                if shard != b["shard"]:
                    raise FastForwardBlocked(f"PR #{info['number']}의 {self._stage(b)} 샤드가 배치와 일치하지 않습니다")
                return paths
            if b["method"] == MAINTENANCE_METHOD and paths:
                return paths
            raise FastForwardBlocked(f"Method {b['method']!r}의 보호 산출물을 증명할 수 없습니다")
        except batches.BatchError as e:
            raise FastForwardBlocked(str(e)) from e

    def _fast_forward_pr_head(self, b, info) -> str:
        """Apply the shared ownership, process, PR, remote, ancestry, artifact, and clean-worktree gates."""
        number, branch, wt = b["pr_number"], b["branch"], Path(b["worktree"])
        if number is None or info.get("number") != number:
            raise FastForwardBlocked("PR 번호가 batch 소유 PR과 일치하지 않습니다")
        if info.get("state") != "open" or info.get("merged"):
            raise FastForwardRace(f"PR #{number}가 동기화 중 open 상태에서 이동했습니다")
        if info.get("head_ref") != branch:
            raise FastForwardBlocked(f"PR #{number}의 head 브랜치가 소유 브랜치 {branch!r}와 다릅니다")
        target = info.get("head_sha")
        if not isinstance(target, str) or not re.fullmatch(r"[a-f0-9]{40}", target):
            raise FastForwardBlocked(f"PR #{number} HEAD가 유효한 commit SHA가 아닙니다")
        if b["pid"] is not None:
            raise FastForwardRace("AI 프로세스 종료가 확인되지 않아 worktree 동기화를 미룹니다")

        protected = self._pr_protected_paths(b, info)

        def recheck_pr() -> None:
            current = self.gh.pull(number)
            if current.get("number") != number or current.get("head_ref") != branch:
                raise FastForwardBlocked(f"PR #{number}의 repository 또는 소유 head 브랜치가 바뀌었습니다")
            if current.get("state") != "open" or current.get("merged"):
                raise FastForwardRace(f"PR #{number}가 동기화 중 open 상태에서 이동했습니다")
            if current.get("head_sha") != target:
                raise FastForwardRace(f"PR #{number} HEAD가 확인 중 이동했습니다 ({target} / {current.get('head_sha')})")

        old = self.git.head(wt)
        self.git.fast_forward_open_pr(wt, branch, target, protected, recheck=recheck_pr)
        self.store.log(b["id"], f"소유 PR #{number} 안전 fast-forward: {old} -> {target}")
        return old

    # ---- FIXING: is the fix really on the PR? ------------------------------

    def _check_fix_head(self, b, info) -> str:
        """Accept a fix only on the owned PR; safely follow an Update branch fast-forward before returning to review."""
        key, wt = f"headlag_{b['id']}", Path(b["worktree"])
        if self.git.dirty(wt).strip():
            self.store.set(key, "")
            self._fail(b, "ERROR", "수정 후 worktree에 미커밋 변경이 있어 보존합니다.")
            return "stop"
        local = self.git.head(wt)
        if local == info["head_sha"]:
            self.store.set(key, "")
            return "ok"
        short = f"로컬 HEAD {local[:10]} / PR HEAD {info['head_sha'][:10]}"
        if info["merged"]:   # merged meanwhile: cleanup's own gates (clean, same HEAD or fast-forward) decide what is removed
            self.store.set(key, "")
            self.store.update(b["id"], state="MERGED", merged=1, head_sha=info["head_sha"], error=None)
            self.store.log(b["id"], f"PR #{info['number']} merged=true 확인 ({short}) — 정리 단계에서 검증")
            return "stop"
        if info["state"] != "open":
            self.store.set(key, "")
            self._fail(b, "ERROR", f"PR #{info['number']}이 머지 없이 닫혔습니다 ({short}). worktree 보존, 수동 조치 필요.")
            return "stop"
        if info["head_ref"] != b["branch"]:
            self.store.set(key, "")
            self._fail(b, "ERROR", (f"PR #{info['number']}의 head 브랜치 {info['head_ref']!r}가 소유 브랜치 "
                                      f"{b['branch']!r}와 다릅니다 (잘못된 PR/브랜치). 보존."))
            return "stop"
        try:
            remote = self.git.remote_head(b["branch"])
            if remote is None:
                self.store.set(key, "")
                self._fail(b, "ERROR", f"원격 소유 브랜치 {b['branch']}가 없습니다. worktree·브랜치를 보존합니다.")
                return "stop"
            if remote == local:
                return self._head_lag_wait(
                    b, key, f"원격에는 local HEAD {local[:10]}이 있지만 PR API HEAD는 {info['head_sha'][:10]}입니다")
            if remote != info["head_sha"]:
                # A stale PR API can briefly trail an Update branch push. Re-read once before classifying
                # an unrelated origin SHA as divergence; only a PR now pointing at that exact SHA may sync.
                current = self.gh.pull(info["number"])
                if current.get("merged"):
                    self.store.set(key, "")
                    self.store.update(b["id"], state="MERGED", merged=1, head_sha=current["head_sha"], error=None)
                    self.store.log(b["id"], f"PR #{info['number']} merged=true 확인 중 HEAD 재조회 — 정리 단계에서 검증")
                    return "stop"
                if current.get("state") != "open":
                    self.store.set(key, "")
                    self._fail(b, "ERROR", f"PR #{info['number']}이 머지 없이 닫혔습니다. worktree 보존.")
                    return "stop"
                if current.get("number") != b["pr_number"] or current.get("head_ref") != b["branch"]:
                    self.store.set(key, "")
                    self._fail(b, "ERROR", f"PR #{info['number']}의 repository 또는 소유 head 브랜치가 바뀌었습니다. worktree 보존.")
                    return "stop"
                if current.get("head_sha") != remote:
                    self.store.set(key, "")
                    self._fail(b, "ERROR", (f"원격 ref와 PR HEAD 불일치: 원격 {remote[:10]} / 로컬 {local[:10]} "
                                              f"(PR HEAD {current.get('head_sha')}). worktree·브랜치를 보존합니다."))
                    return "stop"
                info.update(current)
            self._fast_forward_pr_head(b, info)
            latest = self.gh.pull(info["number"])
            if latest.get("number") != b["pr_number"] or latest.get("head_ref") != b["branch"]:
                self.store.set(key, "")
                self._fail(b, "ERROR", f"PR #{info['number']}의 repository 또는 소유 head 브랜치가 바뀌었습니다. worktree 보존.")
                return "stop"
            if latest.get("merged"):
                self.store.set(key, "")
                self.store.update(b["id"], state="MERGED", merged=1, head_sha=latest["head_sha"], error=None)
                self.store.log(b["id"], f"PR #{info['number']} fast-forward 중 merged=true 확인 — 정리 단계에서 검증")
                return "stop"
            if latest.get("state") != "open":
                self.store.set(key, "")
                self._fail(b, "ERROR", f"PR #{info['number']}이 fast-forward 중 머지 없이 닫혔습니다. worktree 보존.")
                return "stop"
            local = self.git.head(wt)
            remote = self.git.remote_head(b["branch"])
            if remote is None:
                self.store.set(key, "")
                self._fail(b, "ERROR", f"원격 소유 브랜치 {b['branch']}가 fast-forward 후 사라졌습니다. worktree 보존.")
                return "stop"
            if latest.get("head_sha") != local or remote != local:
                return self._head_lag_wait(
                    b, key, f"fast-forward 후 PR/원격 HEAD가 local HEAD와 다릅니다 "
                    f"({latest.get('head_sha')} / {remote} / {local})")
            info.update(latest)
        except TRANSIENT as e:
            return self._head_lag_wait(b, key, f"안전 fast-forward 확인 일시 실패({e}); {short}")
        except GitError as e:
            self.store.set(key, "")
            self._fail(b, "ERROR", f"안전 fast-forward 차단: {e}. worktree·브랜치를 보존합니다.")
            return "stop"
        except Exception as e:
            self.store.set(key, "")
            self._fail(b, "ERROR", f"안전 fast-forward 확인 실패: {e}. worktree·브랜치를 보존합니다.")
            return "stop"
        self.store.set(key, "")
        return "ok"

    def _head_lag_wait(self, b, key: str, what: str) -> str:
        """PR metadata lag: wait (bounded by pr_head_lag_timeout_seconds) instead of declaring an unpushed fix."""
        now, first = self.clock(), self.store.get(key) or ""
        if first in ("", "expired"):
            self.store.set(key, str(now))
            self.store.log(b["id"], f"PR 메타데이터 지연: {what} — poll_seconds 간격으로 재확인 (AI 재실행 없음)", "warn")
            return "wait"
        if now - float(first) >= self.cfg["pr_head_lag_timeout_seconds"]:
            # Only a confirmed mismatch (origin's own ref) stops the fix; lag past the window is a warning, not a verdict.
            self._transient_wait(f"b{b['id']}:headlag", f"PR HEAD 반영 지연이 {self.cfg['pr_head_lag_timeout_seconds']}s를 넘음: {what}", b["id"])
        return "wait"

    def _recheck_fix_head(self, b) -> None:
        """FIXING with the AI finished and PR metadata lagging: re-poll the PR (rate-limited by poll_seconds)."""
        pk, key = f"last_poll_fixhead_{b['id']}", f"headlag_{b['id']}"
        if self.store.get(key) == "expired":   # operator Retry: a fresh window
            self.store.set(key, str(self.clock()))
        elif self.clock() - float(self.store.get(pk, "0")) < self.cfg["poll_seconds"]:
            return
        self.store.set(pk, str(self.clock()))
        try:
            info = self.gh.pull(b["pr_number"])
        except TRANSIENT as e:   # only a retryable failure is "lag"; a definite answer (401/404/...) is a verdict
            if self._head_lag_wait(b, key, f"GitHub 조회 일시 실패({e})") == "wait":
                self.store.log(b["id"], f"PR 재조회 실패(재시도 예정): {e}", "warn")
            return
        except Exception as e:
            return self._fail(b, "ERROR", f"수정 후 PR 재조회가 확정적으로 실패했습니다: {e}. worktree·원격 브랜치를 보존합니다.")
        if self._check_fix_head(b, info) == "ok":
            if b["method"] == MAINTENANCE_METHOD:
                if (info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"]
                        or info.get("state") != "open" or info.get("merged")):
                    return self._fail(b, "ERROR", "수정 완료 PR 소유권 또는 상태가 바뀌었습니다. 보존합니다.")
                if problem := self._complete_producer_fix_events(b, info):
                    return self._maintainer_fix_problem(b, problem)
            if b["method"] in REFINE_METHODS:
                if problem := self._stage3_fix_completion_problem(b, info):
                    return self._fail(b, "ERROR", problem)
            self._to_review(b, info)

    def _find_pr(self, b):
        """The batch's PR (by its owned branch) or None; raises DuplicateClaim on a rival PR."""
        prs = self.gh.prs_for_branch(b["branch"])
        if not prs:
            return None
        pr = sorted(prs, key=lambda p: p["number"])[-1]
        dup = self._duplicate_claim(b, pr["number"])
        if dup:
            raise DuplicateClaim(f"같은 배치를 다른 열린 PR #{dup}이 점유 — 중복 방지로 중단")
        return self.gh.pull(pr["number"])

    def _duplicate_claim(self, b, my_pr: int, own_claims: set | None = None) -> int | None:
        """A rival open PR on the same shard: one PR per shard and line, since the Relation files collide."""
        if b["method"] == MAINTENANCE_METHOD:   # an Issue-scoped PR, not a shard batch: the Issue claim is the guard
            return None
        for pr in self.gh.open_prs():
            if pr["number"] == my_pr:
                continue
            try:
                claims = batches.pr_claims(b, pr)
            except batches.BatchError as e:   # unknown file list: a duplicate cannot be ruled out -> stop
                raise DuplicateClaim(f"{e} — 중복 방지로 중단") from e
            if (own_claims or {batches.expected_claim(b)}) & set(claims):
                return pr["number"]
        return None

    def _handoff_failed_pr(self, b, code: int, cls: str) -> bool:
        """A failed producer may still have submitted its batch PR immediately before exiting."""
        if not self._verified_current_producer_exit(b, code):
            self._fail(b, "ERROR", f"AI 종료 코드 {code} 뒤 PR 인계를 검증할 종료 실행 증거가 없습니다. "
                       "worktree를 보존하고 AI를 재실행하지 않습니다.")
            return True
        try:
            info = self._find_recovery_pr(b)
        except TRANSIENT:
            raise
        except Exception as e:
            self._fail(b, "ERROR", f"AI 종료 코드 {code}, 분류={cls}; 실패 직후 소유 PR 조회/검증 실패: {e}. "
                       "worktree를 보존하고 AI를 재실행하지 않습니다.")
            return True
        if info is None:
            self.store.log(b["id"], f"AI 종료 코드 {code}, 분류={cls}; 소유 브랜치 PR 미발견 "
                           "(확인된 미발견이며 기존 실패 분류를 계속 적용합니다).", "warn")
            return False
        self.store.log(b["id"], f"AI 종료 코드 {code}, 분류={cls}; 기존 소유 PR #{info['number']} 인계 "
                       f"(state={info['state']}, merged={info['merged']}, HEAD {info['head_sha'][:10]}) — "
                       "AI 재실행 없이 기존 검증 절차를 유지합니다.", "warn")
        if info["merged"]:
            return self._enter_merged(b, info, f"AI 종료 코드 {code} 확인 후")
        if info["state"] == "open":
            self._to_review(b, info, recovery_note=f"AI 종료 코드 {code} (분류={cls}) 후 소유 PR "
                            f"#{info['number']} 인계; 기존 리뷰·검증 게이트를 계속합니다.")
            return True
        self.store.update(b["id"], state="ERROR", paused_from="WAITING_REVIEW", pr_number=info["number"],
                          head_sha=info["head_sha"], error=f"PR #{info['number']}이 머지 없이 닫혀 있어 "
                          "자동 복구하지 않습니다. worktree·브랜치를 보존합니다.")
        self.store.log(b["id"], f"AI 종료 코드 {code} 이후 발견한 PR #{info['number']}이 머지 없이 닫힘; "
                       "재생산을 막고 수동 확인을 요청합니다.", "error")
        return True

    def _classify_run(self, producer: str, log_file) -> str:
        """Failure class of ONE run's log. Codex Fast rejection needs an explicit CLI diagnostic."""
        try:
            text = Path(log_file).read_text("utf-8", errors="replace")[-30000:]
        except OSError:
            text = ""
        if getattr(self._adapter(producer), "name", None) == "claude":
            return classify_claude_failure(log_file, text, self.cfg["quota_patterns"])
        if getattr(self._adapter(producer), "name", None) == "codex":
            return classify_codex_failure(text, self.cfg["quota_patterns"])
        return classify_failure(text, self.cfg["quota_patterns"])

    @staticmethod
    def _fast_unavailable_message(log_file) -> str:
        return ("Codex가 Fast 설정을 지원하지 않는다고 명시했습니다. Fast로 실행하지 않았고 자동 Standard 재시도도 하지 않습니다. "
                "모델·로그인 방식·CLI 지원을 확인한 뒤 프로필을 조정하고 Retry하세요. "
                f"로그: {log_file}")

    def _saved_output_failure(self, b, cls: str) -> bool:
        """Keep known authentication, quota, Fast, and run-pin failures blocking even when a chunk file exists."""
        if cls == "fast_unavailable":
            self._fail(b, "ERROR", self._fast_unavailable_message(b["log_file"]))
            return True
        if cls == "effort":
            self._fail(b, "ERROR", "CLI가 요청한 모델 또는 추론 수준을 받아들이지 않았습니다 — 다른 값으로 "
                       f"대체하지 않습니다. 로그 확인 후 설정을 고치세요: {b['log_file']}")
            return True
        messages = {
            "auth": "인증 실패 — Board 상단의 GitHub 인증 안내를 확인하세요.",
            "usage_limit": "CLI 사용량 한도에 도달했습니다 — 자동 전환·재시도 없이 중지합니다. 한도 해제 후 Retry.",
            "free_quota": "무료 한도 소진이 확인되었습니다 — 저장 증거가 있어도 자동 모델 전환 없이 중지합니다.",
        }
        if cls in messages:
            self._fail(b, "PAUSED", messages[cls])
            return True
        return False

    def _accept_stored_output(self, accept, b) -> None:
        """A non-zero exit that left this run's stored output is judged by the success route. The exit marker is kept until
        an outcome commits; once the official save exists, re-entry accepts that saved file (`_reapply_exit_verdict`)."""
        return accept(b)

    def _run_failed(self, b, code: int) -> None:
        cls = self._classify_run(b["producer"], b["log_file"])
        self.store.log(b["id"], f"AI 종료 코드 {code}, 분류={cls}", "warn")
        # A stored chunk can outlive an ordinary non-zero exit, but it never converts a known authentication,
        # quota, or run-pin failure into success.
        safe_to_accept_stored = cls not in ("effort", "auth", "usage_limit", "free_quota", "fast_unavailable")
        if safe_to_accept_stored and self._stage3_chunk_run(b) and b["state"] == "PRODUCING":
            saved = self._stage3_chunk_saved(b)
            answer = self._stage3_answer_only(b)
            if saved or answer:
                reason = "checkpoint 저장" if saved else "완전한 현재 청크 D/L 응답"
                self.store.log(b["id"], f"AI가 비정상 종료했지만 {reason}을 확인해 {self._stage(b)}의 기존 검증·저장 경로로 전달합니다.", "warn")
                if problem := self._saved_chunk_identity_problem(b):
                    if cls == "session_missing":
                        self.store.log(b["id"], f"현재 {self._stage(b)} 응답의 세션 identity가 불충분합니다. 새 세션 재진입 안전성을 확인합니다: {problem[1]}", "warn")
                        if saved:
                            return self._fail(b, "PAUSED", f"저장 청크의 실행 세션을 확인할 수 없어 완료로 인정하지 않습니다. checkpoint와 worktree를 보존합니다: {problem[1]}")
                    else:
                        return self._fail(b, problem[0], f"현재 {self._stage(b)} 응답의 소유권/모델·effort/session 핀 확인 실패: {problem[1]}")
                else:
                    if not self._denials_cleared(b, Path(b["log_file"])):
                        return
                    return self._accept_stored_output(self._run_ok_stage3_chunk, b)
        chunk_run = self._stage3_chunk_run(b)
        if b["state"] == "PRODUCING" and not b["pr_number"] and not chunk_run:
            if self._handoff_failed_pr(b, code, cls):
                return
        if cls == "effort":
            return self._fail(b, "ERROR", "CLI가 요청한 모델 또는 추론 수준을 받아들이지 않았습니다 — 다른 값으로 "
                              f"대체하지 않습니다. 로그 확인 후 설정을 고치세요: {b['log_file']}")
        if cls == "fast_unavailable":
            return self._fail(b, "ERROR", self._fast_unavailable_message(b["log_file"]))
        if cls == "session_missing":
            if b["state"] == "PRODUCING" and self._safe_fresh_chunk_after_missing_session(b):
                self.store.update(b["id"], session_id=None)   # same chunk's local evidence is sufficient for a fresh session
                b = self.store.batch(b["id"])
                if self._auto_retry_chunk(b, "기존 세션을 찾지 못함", fresh_session=True):
                    return
            return self._fail(b, "PAUSED", "세션 ID를 찾지 못했습니다 — 이 청크의 저장·검색 상태로 안전한 새 세션 재개가 증명되지 않거나 자동 재진입 한도를 소진했습니다. "
                              "worktree와 기록을 보존합니다. 원인 확인 후 Retry.")
        if cls == "usage_limit":
            return self._fail(b, "PAUSED", "CLI 사용량 한도에 도달했습니다 — 자동 전환·재시도 없이 중지합니다. 한도 해제 후 Retry.")
        if cls == "free_quota":
            return self._fail(b, "PAUSED", "사용량 한도 도달로 보입니다. 이 CLI는 자동 모델 전환을 하지 않습니다 "
                              "(로그 확인 후 Retry).")
        if cls in ("rate_limit", "network"):
            if b["retries"] < self.cfg["rate_limit_retries"]:
                wait = self.cfg["rate_limit_backoff_seconds"] * (2 ** b["retries"])
                self.store.update(b["id"], retries=b["retries"] + 1, retry_after=self.clock() + wait)
                return self.store.log(b["id"], f"{cls}: {wait}s 후 재시도 ({b['retries'] + 1})", "warn")
            return self._fail(b, "PAUSED", f"{cls} 재시도 한도 초과 (무료 한도 소진으로 간주하지 않음)")
        if cls == "auth":
            return self._fail(b, "PAUSED", "인증 실패 — Board 상단의 GitHub 인증 안내를 확인하세요.")
        if b["run_kind"] == "fix_resume":  # session resume impossible -> safe recovery once
            with self.launch_gate.permit():
                self.store.log(b["id"], "세션 resume 실패 → 새 AI 세션으로 복구", "warn")
                return self._launch(b, "fix_new", self._events(b)[1])
        self._fail(b, "PAUSED", f"인식할 수 없는 AI 실패(코드 {code}) — 조용히 유료 전환/재생산하지 않음. 로그: {b['log_file']}")

    # ---- WAITING_REVIEW ------------------------------------------------
    def _events(self, b):
        info = self.gh.pull(b["pr_number"])
        evs = reviews.fix_events(
            head_sha=info["head_sha"], head_pushed_at=self.gh.commit_time(info["head_sha"]),
            self_login=self.cfg["expected_account"],
            reviews=self.gh.reviews(b["pr_number"]), inline=self.gh.inline_comments(b["pr_number"]),
            issue=self.gh.issue_comments(b["pr_number"]),
            trusted=self.cfg["trusted_reviewers"])
        return info, evs

    def _all_events(self, b):
        try:
            return self._events(b)[1]
        except Exception:
            return []

    def _reap(self, b):
        """Clear a finished AI pid; returns (batch, still_alive)."""
        if b["pid"] is None:
            return b, False
        ad = self._adapter(b["producer"])
        if ad.alive(b["pid"]):
            return b, True
        self.store.update(b["id"], pid=None)
        self.store.finish_runs(b["id"], ad.exit_code(Path(b["exit_file"])) if b["exit_file"] else None)
        self.store.log(b["id"], "AI 프로세스 종료 확인")
        return self.store.batch(b["id"]), False

    def _watch(self, b, *, allow_fix: bool = True) -> None:
        b, live = self._reap(b)
        last = float(self.store.get(f"last_poll_{b['id']}", "0"))
        if self.clock() - last < self.cfg["poll_seconds"]:
            return
        self.store.set(f"last_poll_{b['id']}", str(self.clock()))
        try:
            synced = False
            while True:
                info, evs = self._events(b)
                if info["merged"]:
                    self.store.update(b["id"], state="MERGED", merged=1, head_sha=info["head_sha"])
                    return self.store.log(b["id"], f"PR #{b['pr_number']} merged=true 확인")
                if info["state"] != "open":
                    if live:
                        self._adapter(b["producer"]).stop(b["pid"])
                    return self._fail(b, "ERROR", f"PR #{b['pr_number']}이 머지 없이 닫혔습니다. worktree 보존, 수동 조치 필요.")
                if info["head_sha"] != b["head_sha"]:
                    if self._pr_read_lags_own_push(b, info["head_sha"]):
                        return self.store.log(b["id"], f"PR 조회가 방금 push한 HEAD {b['head_sha'][:10]}보다 뒤처져 다음 감시에서 "
                                              "다시 확인합니다.", "warn")
                    self.store.update(b["id"], head_sha=info["head_sha"])
                    b = self.store.batch(b["id"])
                    self.store.log(b["id"], f"HEAD 변경 감지 → {info['head_sha'][:10]}")
                for e in ([] if b["method"] == MAINTENANCE_METHOD else evs):   # a trusted reviewer's explicit shared-defect
                    raw = defects.review_block(e["body"])                      # block pauses the batch instead of a fix run
                    key = defects.review_event_key(b["id"], b["pr_number"], e["key"])
                    if raw is not None and not self.store.defect_by_event(key):
                        if live:
                            self._adapter(b["producer"]).stop(b["pid"])
                        return self.maint.report(b, "review", key, raw, info)
                if b["method"] == MAINTENANCE_METHOD:
                    if info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"]:
                        return self._fail(b, "ERROR", "Maintainer PR 소유권이 일치하지 않습니다. 보존합니다.")
                    ci = self.gh.maintainer_ci_failure(b["pr_number"], info["head_sha"], b["branch"])
                    if ci:
                        current = self.gh.pull(b["pr_number"])
                        if (current.get("number") != b["pr_number"] or current.get("head_ref") != b["branch"]
                                or current.get("head_sha") != info["head_sha"] or current.get("state") != "open"
                                or current.get("merged")):
                            return self.store.log(b["id"], "CI 조회 중 PR이 변경되어 다음 감시에서 재확인합니다.", "warn")
                        evs.append(ci)
                    if info.get("mergeable") is False:
                        if info.get("base_ref") != self.cfg["base_branch"]:
                            return self._fail(b, "ERROR", "충돌 PR의 기준 브랜치 또는 SHA가 유효하지 않습니다. 보존합니다.")
                        # GitHub's PR `base.sha` stays at the base the PR was opened (or last pushed) on; once master
                        # moves it never equals origin/<base>. The conflict is with the current base tip (#10779).
                        base_sha = self.git.fetch_base(info["base_ref"])
                        if not isinstance(base_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", base_sha):
                            return self._fail(b, "ERROR", "충돌 PR의 기준 브랜치 또는 SHA가 유효하지 않습니다. 보존합니다.")
                        info["conflict_base_sha"] = base_sha
                        evs.append({"kind": "conflict", "author": "Supervisor", "key": f"conflict:{base_sha}",
                                    "body": f"소유 PR HEAD {info['head_sha']}와 기준 {info['base_ref']} {base_sha}의 충돌을 해결한다."})
                fresh = [e for e in evs if not self.store.is_handled(b["id"], b["pr_number"], info["head_sha"], e["key"])]
                if fresh and live:
                    # Never run two AI processes in one worktree: stop the old one, confirm exit
                    # on a following tick, then start the fix run.
                    self._adapter(b["producer"]).stop(b["pid"])
                    self.store.set(f"last_poll_{b['id']}", "0")
                    return self.store.log(b["id"], "새 리뷰 이벤트 — 실행 중인 AI 종료 요청, 종료 확인 후 수정 실행")
                try:
                    local = self.git.head(Path(b["worktree"]))
                except Exception as e:
                    return self._fail(b, "ERROR", f"소유 worktree HEAD를 확인할 수 없습니다: {e}. 보존.")
                if local != info["head_sha"]:
                    if synced:
                        self._transient_wait(f"b{b['id']}:branch_sync", "FF 중 PR HEAD가 다시 이동", b["id"])
                        return
                    try:
                        self._fast_forward_pr_head(b, info)
                    except TRANSIENT as e:
                        return self._transient_wait(f"b{b['id']}:branch_sync", e, b["id"])
                    except GitError as e:
                        return self._fail(b, "ERROR", f"안전 fast-forward 차단: {e}. worktree·브랜치를 보존합니다.")
                    except Exception as e:
                        return self._fail(b, "ERROR", f"안전 fast-forward 확인 실패: {e}. worktree·브랜치를 보존합니다.")
                    self._transient_clear(f"b{b['id']}:branch_sync", b["id"])
                    synced = True
                    continue   # re-read PR HEAD and review events after the FF; never act on a stale snapshot
                self._transient_clear(f"b{b['id']}:branch_sync", b["id"])
                if b["method"] in (*REFINE_METHODS, MAINTENANCE_METHOD) and not live:
                    # Older versions marked an event handled when the fix process STARTED, not when the
                    # reply was confirmed. A safe Update branch can return that failed run to REVIEW.
                    # Likewise, a stranded CLAIMED event must not launch again without operator Retry.
                    stranded = []
                    for event in evs:
                        row = self.store.handled_event(b["id"], b["pr_number"], info["head_sha"], event["key"])
                        if row is not None and row["status"] in ("LEGACY", "CLAIMED"):
                            stranded.append(f"{event['key']}({row['status']})")
                    if stranded:
                        return self._fail(
                            b, "ERROR", "미완료 리뷰 이벤트 감지: " + ", ".join(stranded) +
                            ". 이전 수정 실행의 완료·PR 답글 증거가 확정되지 않았습니다. "
                            "자동 재실행하지 않고 보존했습니다. 운영자 Retry에서 현재 PR/HEAD와 답글을 "
                            "재확인하여 미완료 이벤트만 복구합니다.")
                if fresh:
                    if b["method"] == MAINTENANCE_METHOD and not allow_fix:
                        pending_key = f"maintenance_review_pending_{b['id']}"
                        self.store.set(pending_key, json.dumps({
                            "pr": b["pr_number"], "head_sha": info["head_sha"],
                            "event_keys": [e["key"] for e in fresh],
                        }, sort_keys=True))
                        return self.store.log_once(
                            b["id"], "Maintainer PR 리뷰 수정은 다른 Issue의 AI 작업이 끝난 뒤 같은 PR/HEAD에서 직렬 실행합니다.")
                    if b["method"] == MAINTENANCE_METHOD:
                        for event in fresh:
                            if event.get("kind") == "ci":
                                event["body"] += "\n" + self.gh.maintainer_ci_diagnostic(event)
                    with self.launch_gate.permit():
                        if b["method"] == MAINTENANCE_METHOD and any(e.get("kind") == "conflict" for e in fresh):
                            wt = Path(b["worktree"])
                            if self.git.registered(wt) != b["branch"] or self.git.dirty(wt).strip():
                                return self._fail(b, "ERROR", "충돌 수정 전 worktree/브랜치 확인 실패. 보존합니다.")
                            if self.git.remote_head(b["branch"]) != info["head_sha"]:
                                # the owned branch moved (or was deleted by a merge) after this poll's snapshot: a
                                # newer push is not damage, so re-read the PR instead of freezing the batch (#5922)
                                self.store.set(f"last_poll_{b['id']}", "0")
                                return self.store.log(b["id"], "충돌 확인 중 원격 브랜치 HEAD가 바뀌어 다시 감시합니다.", "warn")
                            fetched = self.git.fetch_base(info["base_ref"])
                            current = self.gh.pull(b["pr_number"])
                            if (fetched != info.get("conflict_base_sha")
                                    or current.get("base_sha") != info.get("base_sha")
                                    or current.get("head_sha") != info["head_sha"]
                                    or current.get("head_ref") != b["branch"] or current.get("number") != b["pr_number"]
                                    or current.get("base_ref") != info["base_ref"] or current.get("state") != "open"
                                    or current.get("merged") or current.get("mergeable") is not False):
                                self.store.set(f"last_poll_{b['id']}", "0")
                                return self.store.log(b["id"], "충돌 확인 중 PR 또는 기준이 바뀌어 다시 감시합니다.", "warn")
                        if self.store.peek_line(b["producer"], b["method"]).get("force_stop"):
                            # a Stop (owner or Recovery takeover) written after this tick read its Line: never launch
                            # a fix that the Stop would kill seconds later (#10779)
                            return self.store.log_once(b["id"], "Stop 요청 처리 전이라 수정 실행을 시작하지 않습니다.", "warn")
                        self.store.delete(f"maintenance_review_pending_{b['id']}")
                        self.store.log(b["id"], f"새 리뷰 이벤트 {len(fresh)}건 → 수정 실행")
                        self._launch(b, self._fix_kind(b), fresh)
                elif b["method"] in REFINE_METHODS and not live and info.get("mergeable") is False:
                    self._replay_relation_pr(b, info)
                return
        except TRANSIENT as e:
            return self._transient_wait(f"b{b['id']}:watch", e, b["id"])
        except Exception as e:
            return self.store.log(b["id"], f"GitHub 폴링 실패(재시도 예정): {e}", "warn")

    def _pr_read_lags_own_push(self, b, pr_head: str) -> bool:
        """The PR API names an ancestor of the recorded HEAD while the worktree and origin's branch both hold the recorded
        one: a read that has not caught up with our push. Recording it would leave the batch behind its own branch."""
        wt, recorded = Path(b["worktree"]), b["head_sha"]
        return bool(recorded and self.git.head(wt) == recorded and self.git.is_ancestor(pr_head, recorded, path=wt)
                    and self.git.remote_head(b["branch"]) == recorded)

    def _replay_relation_pr(self, b, info) -> None:
        """#8784: rebuild an owned refinement PR that conflicts with its base by relation-key replay, verify and push it.

        Only a PR whose shared changes are its own shard Relation/Drop files is replayed, once per (PR HEAD, base). Its
        decisions are re-applied key by key onto the latest base by the official CLI (no AI run, no re-judgment); a key the
        latest data changed keeps the latest value. Completed work is never re-checked or reopened by this step."""
        self.replaying.add(b["id"])
        try:
            self._replay_owned_relation_pr(b, info)
        finally:
            self.replaying.discard(b["id"])

    def _replay_owned_relation_pr(self, b, info) -> None:
        wt, number = Path(b["worktree"]), b["pr_number"]
        base_ref, head = info.get("base_ref"), info.get("head_sha")
        if base_ref != self.cfg["base_branch"]:
            return self._fail(b, "ERROR", "충돌 PR의 기준 브랜치 또는 SHA가 유효하지 않습니다. 보존합니다.")
        key = f"relation_replay_{b['id']}"
        try:
            # GitHub keeps the PR `base.sha` at the base it was opened/pushed on, so it never equals a moved master:
            # replay onto the fetched base tip (#10779).
            base_sha = self.git.fetch_base(base_ref)
            if not re.fullmatch(r"[a-f0-9]{40}", base_sha or ""):
                return self._fail(b, "ERROR", "충돌 PR의 기준 브랜치 또는 SHA가 유효하지 않습니다. 보존합니다.")
            attempt = f"{head}:{base_sha}"
            if self.store.get(key) == attempt:
                return
            if (self.git.registered(wt) != b["branch"] or self.git.dirty(wt).strip() or self.git.head(wt) != head
                    or self.git.remote_head(b["branch"]) != head):
                self.store.set(f"last_poll_{b['id']}", "0")
                return self.store.log(b["id"], "relation replay 전 worktree·원격 HEAD가 PR과 달라 다시 감시합니다.", "warn")
            self.store.set(key, attempt)
            spec = refine.spec_for(b)
            owned = spec.scope(b["shard"], {f.get("path") for f in self.gh.pull_files(number)}
                               if spec.cross_shard else ())
            new_head, report = self.git.replay_relation_merge(wt, b["branch"], base_ref, base_sha, owned,
                                                              relations_only=spec.relations_only,   # #9929
                                                              drops_only=spec.replay_drops_only)   # D1, #10338
            ok, detail = self._refine_verify(b, new_head)
            if not ok:
                return self._fail(b, "ERROR", f"relation replay 뒤 verify 실패: {detail}. 미푸시 merge commit과 worktree를 보존합니다.")
            current = self.gh.pull(number)
            if current.get("head_sha") != head or current.get("state") != "open" or current.get("merged"):
                return self._fail(b, "ERROR", "relation replay 중 PR이 이동했습니다. 미푸시 merge commit과 worktree를 보존합니다.")
            self.git.push_owned_fix(wt, b["branch"], head, new_head)
            if self.git.remote_head(b["branch"]) != new_head:
                return self._fail(b, "ERROR", "relation replay push 뒤 원격 HEAD가 다릅니다. 보존합니다.")
            self.store.update(b["id"], head_sha=new_head)
            conflicts = report.get("conflicts")
            if conflicts is None:
                conflicts = [c for file in report.get("files") or [] for c in file.get("conflicts") or []]
            self.store.log(b["id"], f"PR #{number} 기준 {base_sha[:10]}와의 shard 데이터 충돌을 관계 키 replay로 해소: "
                           f"{head[:10]} -> {new_head[:10]}" + (f"; 최신 값 유지 {len(conflicts)}건: {', '.join(conflicts[:10])}"
                                                               if conflicts else ""))
        except TRANSIENT:
            raise
        except (GitError, IntegrationBlocked, FastForwardBlocked, OSError, ValueError, KeyError, TypeError) as error:
            return self._fail(b, "ERROR", f"PR #{number} relation replay 중단: {error}. worktree와 PR을 보존합니다.")


    # ---- MERGED / CLEANUP / COMPLETE ---------------------------------
    def _to_cleanup(self, b) -> None:
        try:
            info = self.gh.pull(b["pr_number"])
        except Exception as e:
            return self.store.log(b["id"], f"머지 재확인 실패: {e}", "warn")
        if not info["merged"]:
            return self._fail(b, "ERROR", "merged=true가 재확인되지 않아 정리하지 않습니다.")
        self.store.update(b["id"], state="CLEANUP", head_sha=info["head_sha"])
        self.store.log(b["id"], f"PR #{b['pr_number']} merged=true 재확인 → MERGED→CLEANUP "
                       "(clean/HEAD/소유 worktree 검증)")

    def _cleanup(self, b) -> None:
        key = f"b{b['id']}:cleanup"
        if not self._transient_due(key):
            return
        ad = self._adapter(b["producer"])
        if b["pid"] and ad.alive(b["pid"]):
            ad.stop(b["pid"])
            return self.store.log(b["id"], "남은 AI 프로세스 정지 요청, 종료 확인 대기")
        if b["method"] in REFINE_METHODS and not b["pr_number"]:
            return self._cleanup_no_change(b, key)
        try:
            info = self.gh.pull(b["pr_number"])
            if (info.get("number") != b["pr_number"] or info.get("head_ref") != b["branch"]):
                return self._fail(b, "ERROR", "PR 번호/head 브랜치가 배치 소유권과 일치하지 않아 정리하지 않습니다.")
            if not info.get("merged") or info.get("state") != "closed":
                return self._fail(b, "ERROR", "merged=true 아님 — 정리하지 않음")
            if b["method"] in REFINE_METHODS:
                try:
                    if refine.ops(b).validate_pr(info, self.gh.pull_files(b["pr_number"])) != b["shard"]:
                        return self._fail(b, "ERROR", f"머지 {self._stage(b)} PR 파일 범위가 소유 샤드와 다릅니다. worktree를 보존합니다.")
                except refine.RefineError as error:
                    return self._fail(b, "ERROR", f"머지 {self._stage(b)} PR 범위 검증 실패: {error}. worktree를 보존합니다.")
                if not self._stage3_merged_verify(b, info):
                    return
            path = Path(os.path.abspath(b["worktree"])).resolve()
            proof = {
                "version": 1,
                "batch_id": b["id"],
                "method": b["method"],
                "producer": b["producer"],
                "shard": b["shard"],
                "batch": b["batch"],
                "path": str(path),
                "branch": b["branch"],
                "pr_number": b["pr_number"],
                "head_sha": info["head_sha"],
                "remove_started": True,
            }
            proof_key = f"cleanup_proof_{b['id']}"
            saved = None
            try:
                candidate = json.loads(self.store.get(proof_key, ""))
            except (TypeError, ValueError):
                candidate = None
            if candidate == proof:
                saved = candidate

            def record_proof() -> None:
                self.store.set(proof_key, json.dumps(proof, sort_keys=True))
                self.store.log(b["id"], f"PR #{info['number']} merged + clean/HEAD/worktree ownership 확인 기록 후 cleanup 시작")

            self.git.remove_owned(path, b["branch"], info["head_sha"], cleanup_proof=saved,
                                  on_verified=record_proof)
        except TRANSIENT as e:   # the same ownership/HEAD/merged proof is simply asked again later
            return self._transient_wait(key, e, b["id"])
        except CleanupBlocked as e:
            return self._fail(b, "ERROR", f"정리 차단(보존): {e}")
        except Exception as e:
            return self._fail(b, "ERROR", f"정리 실패(보존): {e}")
        self._finish_cleanup(b)

    def _cleanup_no_change(self, b, key: str) -> None:
        """#9928: a refinement shard completed without changes has no PR; its worktree never committed, so the
        non-force removal of an uncommitted worktree (as for a diagnosis-only Maintainer run) is the whole cleanup."""
        spec = refine.spec_for(b)
        base = self.store.get(spec.nochange_key(b["shard"])) if spec.no_change_complete else None
        if not base:
            return self._fail(b, "ERROR", f"{self._stage(b)} PR 없는 배치에 무변경 완료 기록이 없어 정리하지 않습니다.")
        try:
            self.git.remove_diagnosis_worktree(Path(os.path.abspath(b["worktree"])), b["branch"], base)
        except TRANSIENT as e:
            return self._transient_wait(key, e, b["id"])
        except CleanupBlocked as e:
            return self._fail(b, "ERROR", f"정리 차단(보존): {e}")
        except Exception as e:
            return self._fail(b, "ERROR", f"정리 실패(보존): {e}")
        self._finish_cleanup(b)

    def _finish_cleanup(self, b) -> None:
        self.store.complete_batch(b["id"])
        self._clear_batch_retry(b["id"])
        self.store.delete(f"pr_create_{b['id']}")
        self.store.delete(f"cleanup_proof_{b['id']}")
        if b["method"] in REFINE_METHODS:
            self.store.delete(refine.run_start_key(b["id"]))
            self.store.delete(f"s3_apply_ready_{b['id']}")
            self.store.delete(f"s3_apply_result_{b['id']}")
            self.store.delete(f"s3_commit_head_{b['id']}")
            self.store.delete(f"s3_merge_wait_{b['id']}")
        self.store.finish_runs(b["id"], None)
        self.store.log(b["id"], f"배치 {b['shard']}_{b['batch']} 정리 완료")


    def _stage3_merged_verify(self, b, info) -> bool:
        """Count a refinement shard complete only after its merged change verifies: the Stage CLI's own verify (S4, D1
        with its kept judgments; #10330) of exactly the merged change `merge_sha^1`..`merge_sha`, so later master changes
        are not this PR's. That verified `merge_sha` is the S4/D1 completion record (#10338): a cleanup Retry after master
        moved finds it complete and never asks for the removed worktree again."""
        gate = f"s3_merge_wait_{b['id']}"
        if self.clock() - float(self.store.get(gate, "0")) < self.cfg["poll_seconds"]:
            return False
        self.store.set(gate, str(self.clock()))
        base = self.cfg["base_branch"]
        try:
            self.git.fetch_base(base)
            merge_sha = info.get("merge_commit_sha")
            if not isinstance(merge_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", merge_sha):
                self._fail(b, "ERROR", f"{self._stage(b)} PR merge commit SHA를 확인할 수 없어 완료 처리하지 않습니다.")
                return False
            if not self.git.contains_on_base(merge_sha, base):
                self.store.log(b["id"], f"머지 커밋 {merge_sha[:10]}이 아직 origin/{base}에 보이지 않습니다 — 재확인 예정", "warn")
                return False
            if self.store.get(refine.ops(b).ok_key(b["shard"])) == merge_sha:
                return True
            if refine.spec_for(b).cross_shard and b["shard"] != refine.spec_for(b).final_shard:
                # Owner decision (PR #11494): a merged shard's data is fixed by relation key whenever a defect is found,
                # before publication, and the next shard's finalize verify (nearly every shard) and Deep CI find it; a
                # blocking verify here only delays the next shard. The final shard, whose record completes the Stage
                # (#10512), still verifies its merged change.
                self.store.set(refine.ops(b).ok_key(b["shard"]), merge_sha)
                self.store.log(b["id"], f"머지 변경 {merge_sha[:10]}을 {self._stage(b)} 샤드 {b['shard']} 완료로 기록합니다 "
                               f"(머지 후 verify 생략: 다음 샤드 최종화 verify와 Deep CI가 대신 검사)")
                return True
            parent = self.git.merge_base(Path(b["worktree"]), f"{merge_sha}^1", merge_sha)
            outcome = self._refine_verify_call(b, merge_sha, parent)[0]()
            ok, detail = outcome.ok, outcome.tail
        except TRANSIENT as error:
            self._transient_wait(gate, error, b["id"])
            return False
        except Exception as error:
            self.store.log(b["id"], f"머지 후 {self._stage(b)} shard verify 준비 실패(재시도 예정): {error}", "warn")
            return False
        if not ok:
            self._fail(b, "ERROR", f"PR #{info['number']} 머지 후 최신 master에서 샤드 {b['shard']} verify 실패: "
                       f"{detail}. worktree를 보존하고 확인 후 Retry 하세요.")
            self.store.set(gate, "0")
            return False
        self.store.set(refine.ops(b).ok_key(b["shard"]), merge_sha)
        self.store.log(b["id"], f"머지 변경 {merge_sha[:10]}에서 {self._stage(b)} 샤드 {b['shard']} verify 통과")
        return True

    def _parallel_maintenance(self) -> None:
        # The Maintainer owns a distinct lane; it may non-blockingly acquire a production L1.
        with self._maintenance_lane:
            try:
                self._tick_maintenance(collection_only=self._drain.is_set())
            except Exception:
                self.store.log(None, "Maintainer 실행/PR 감시 예외:\n" + traceback.format_exc()[-800:],
                               "error", line="maintainer")
            if self._drain.is_set():
                return   # draining: only the collection above; no diagnosis, Issue, review-fix or production
            self.maint.step()

    def _parallel_cycle(self, pool, pending: dict, cursor: int, workers: int) -> int:
        """Coordinate one fixed-interval turn; no worker job is queued beyond available slots.

        RUNNING submits every lane; STOPPING submits nothing (in-flight Workers only return)."""
        self.store.set("heartbeat", str(self.clock()))
        self._handle_reload()
        self.store.fire_due_drain_schedules(self.clock(), control.board_line_keys(self.store, self.cfg))
        for b in self.store.incomplete_batches():
            if not control.retired(b, self.cfg):
                self.store.line(b["producer"], b["method"])
        for key, future in list(pending.items()):
            if not future.done():
                continue
            del pending[key]
            self._submitted_at.pop(key, None)
            self._slow_logged.discard(key)
            try:
                future.result()
            except LaunchDenied:
                self._freeze(key)
            except Exception:
                label = "Maintainer" if key is None else f"{key[0]}/{key[1]}"
                self.store.log(None, f"{label} worker 예외:\n" + traceback.format_exc()[-800:], "error", line=label)
        now = time.monotonic()
        for key, started in self._submitted_at.items():   # one line per long job, no per-Task logging or DB writes
            if key in pending and key not in self._slow_logged and now - started > 2 * self._interval:
                self._slow_logged.add(key)
                label = "maintainer" if key is None else f"{key[0]}/{key[1]}"
                self.store.log(None, f"Line job이 {2 * self._interval:g}초(2×interval)를 넘어 실행 중입니다: {label}", "warn", line=label)
        if self._stopping():
            return cursor
        keys = [(ln["model"], ln["method"]) for ln in self.store.lines()
                if ln["method"] != MAINTENANCE_METHOD and not control.retired(ln, self.cfg)]
        keys.append(None)
        # The Recovery lane runs in a Worker slot like a Line: its GitHub reads (PR scan, merge checks) never hold the
        # one Coordinator, and a slow turn only skips its own next submission (`key in pending`).
        keys.append(RECOVERY_KEY)
        offset = cursor % len(keys)
        for key in keys[offset:] + keys[:offset]:
            if self._frozen_skips(key):
                continue
            if len(pending) >= workers:
                break
            if key in pending:
                continue
            pending[key] = (pool.submit(self._parallel_maintenance) if key is None
                            else pool.submit(self._recovery_step) if key == RECOVERY_KEY
                            else pool.submit(self._tick_line, *key))
            self._submitted_at[key] = time.monotonic()
        return (offset + 1) % len(keys)

    def run_parallel(self, interval: float = 5.0, *, stop_event) -> None:
        """The workers>1 production loop: one Coordinator thread plus up to `supervisor_workers` Line Workers."""
        workers = self.cfg.get("supervisor_workers", 1)
        if type(workers) is not int or not 1 <= workers <= 16 or interval <= 0:
            raise ValueError("invalid parallel coordinator configuration")
        self._interval = interval
        pending = {}
        cursor, deadline = 0, time.monotonic()
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="warroom-line") as pool:
            while not stop_event.is_set():
                try:
                    cursor = self._parallel_cycle(pool, pending, cursor, workers)
                except Exception:
                    self.store.log(None, "parallel coordinator 예외:\n" + traceback.format_exc()[-800:], "error")
                if self._submit_hold:
                    if not pending:   # STOPPING and every in-flight Worker returned: leave now, the lock goes with us
                        self.store.log(None, "Restart: 진행 중 Worker가 모두 반환되어 이 instance를 종료합니다")
                        return
                    stop_event.wait(min(interval, 0.5))   # only waiting for Workers to return: look again soon
                    continue
                deadline += interval
                now = time.monotonic()
                if deadline < now:
                    deadline = now + interval
                stop_event.wait(max(0, deadline - now))

    # ---- daemon --------------------------------------------------------
    def run_forever(self, interval: float = 5.0) -> None:
        while True:
            if self._stopping():   # checked BEFORE every dispatch: the serial loop has no in-flight Worker between ticks
                self.store.log(None, "Restart: 이 instance를 종료합니다")
                return
            try:
                self.tick()
            except Exception:
                self.store.log(None, "supervisor tick 예외:\n" + traceback.format_exc()[-800:], "error")
            if self._stop_seen:
                continue   # STOPPING arrived during the tick: leave now instead of sleeping first
            time.sleep(interval)


def startup_refusal(fence, workers: int) -> str | None:
    """workers=1 keeps the plain serial Runner, so an unresolved earlier child must stop the start instead of being ignored."""
    if workers != 1 or fence is None:
        return None
    held = fence.unresolved()
    if not held:
        return None
    lines = []
    for item in held:
        e = item["entry"] if isinstance(item["entry"], dict) else {}
        lines.append(f"resource={','.join(item['resources'])} instance={item['instance']} pid={e.get('pid')} "
                     f"pgid={e.get('pgid')} marker={item['path']} 판정={item['verdict'].state}: {item['verdict'].reason}")
    return "이전 인스턴스의 Git/Node 자식이 해소되지 않아 시작할 수 없습니다 (기록 삭제는 안전 증명이 아님):\n  " + "\n  ".join(lines)


def build(paths=None, fence=None):
    """Wire the production Supervisor. `fence` (already scanned) protects git/node when several Workers run."""
    import os as _os

    from .adapters import ClaudeCodeAdapter, CodexCLIAdapter
    from .config import Paths, load_config, retired_notice
    from .gitops import Git
    from .github import GhClient
    from .shell import FencedRunner, Runner
    from .store import Store
    paths = paths or Paths()
    paths.ensure()
    cfg = load_config(paths)
    problem = config_problem(cfg)   # the same check a reload applies: never start on a config a reload would refuse
    if problem:
        raise SystemExit(f"config.json 오류: {problem}")
    env = auth.build_env(dict(_os.environ), paths.gh_config, cfg["git_name"], cfg["git_email"])
    refusal = startup_refusal(fence, cfg["supervisor_workers"])
    if refusal:
        raise SystemExit(refusal)
    runner = Runner()
    plain = runner   # gh and every non-git/node command, and the whole serial (workers=1) path
    if fence is not None and cfg["supervisor_workers"] > 1:
        runner = FencedRunner(plain, fence, paths.worktrees)
    adapters = {"claude": ClaudeCodeAdapter(cfg["claude_bin"]), "codex": CodexCLIAdapter(cfg["codex_bin"])}
    store = Store(paths.db)
    if notice := retired_notice(cfg):
        store.log(None, notice, "warn")
    if retired := control.retired_rows(store, cfg):
        store.log(None, f"지원 종료된 Line/배치 {len(retired)}건은 조회만 하고 실행하지 않습니다 (#9933): "
                  + ", ".join(sorted({f"{r['producer'] if 'producer' in r.keys() else r['model']}/{r['method']}" for r in retired})),
                  "warn")
    return Supervisor(paths, cfg, store, runner, adapters,
                      GhClient(runner, env, cfg["repo"]),
                      Git(runner, paths.repo_root, env, paths.worktrees, fence=fence), env, fence=fence)


def main() -> int:
    import sys

    from .config import Paths, RootError, check_runtime_root
    try:
        root = check_runtime_root()
    except RootError as e:
        print(f"[supervisor] 시작 거부: {e}", file=sys.stderr)
        return 1
    paths = Paths(repo_root=root)
    paths.ensure()
    lock = acquire_lock(paths.lock)
    if lock is None:
        print("War Room supervisor가 이미 실행 중입니다.")
        return 1
    paths.runtime_root_file.write_text(str(root), "utf-8")   # lets a launcher spot a live Supervisor from another checkout
    from .fence import Fence
    fence = Fence(paths.children).open()
    fence.scan_previous()   # before any Lane action or start log, whatever the Worker count (#3773)
    try:
        sup = build(paths, fence)
    except SystemExit as refused:
        for line in fence.drain_reports():
            print(f"[supervisor] {line}", file=sys.stderr)
        print(f"[supervisor] 시작 거부: {refused.code}", file=sys.stderr)
        return 1
    from .restart_controller import record_runtime
    workers = sup.cfg["supervisor_workers"]
    # Order (#3774): lock -> instance -> fence scan (above) -> startup checks (build) -> this instance's phase and runtime
    # record, naming the workers it ACTUALLY runs -> the first Coordinator/Line dispatch.
    sup.begin_instance()
    record_runtime(paths, sup.code_sha, configured_workers=workers, workers=workers, instance=sup.phase_instance)
    sup.store.log(None, f"supervisor 시작 (workers={workers}, instance={sup.phase_instance[:8]})")
    if workers > 1:
        sup.run_parallel(stop_event=threading.Event())
    else:
        sup.run_forever()   # workers=1: the serial regression/fallback path
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
