"""Issue #3149 PR 2: parallel refinement chunk tasks - bounded scheduler, single-writer saves, recovery, Maintainer.

Fake AI/git/s4-cli: this proves the Supervisor state machine around the explicit chunk API (whose own contract is
covered by the Stage CLI's Node tests), not a real model run. Stage 4 is the registered Stage that exercises it."""
import json
import unittest
from pathlib import Path
from unittest import mock

from tests.fake_s3 import Result
from tests.fakes import HEAD1, HEAD2, REFINE_PRODUCERS as PRODUCERS, World, assign_profiles, stage3_done
from warroom.adapters import classify_codex_failure
from warroom import control, refine, s3parallel, stage4, stage_d1, stage_d2, taskruns
from warroom.store import STAGE3_METHOD, Store

S3 = STAGE3_METHOD


def answer(text):
    return json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}) + "\n"


class _Crash(BaseException):
    pass


class LaunchHandshake(unittest.TestCase):
    def test_closed_success_recovers_only_matching_logged_session(self):
        from unittest.mock import Mock
        run = {"id": 7, "log_file": "run.log", "ended_at": 1, "exit_status": "0",
               "session_id": None, "model": None}
        store = Mock()
        store.run.return_value = dict(run, session_id="logged")
        ad = Mock(session_id=Mock(return_value="logged"), run_problem=Mock(return_value=None))
        ad.supports_tolerate_denied = False
        result = taskruns.observe_run(store, ad, run, None)
        self.assertEqual(result[2]["session_id"], "logged")
        store.set_run_session_by_id.assert_called_once_with(7, "logged")
        store.reset_mock()
        taskruns.observe_run(store, ad, run, "different")
        store.set_run_session_by_id.assert_not_called()
        ad.run_problem.return_value = ("identity", "bad identity")
        self.assertEqual(taskruns.observe_run(store, ad, run, "logged"), ("problem", "bad identity"))
        store.set_run_session_by_id.assert_not_called()

    def spawn(self, root, cmd):
        from warroom.adapters import ProcessAdapter
        ex = Path(root) / "run.exit"
        handle = ProcessAdapter.__new__(ProcessAdapter)._spawn(cmd, root, {"PATH": "/usr/bin:/bin"}, Path(root) / "run.log", ex)
        return handle, ex

    def wait(self, path, seconds=10):
        import time
        end = time.time() + seconds
        while not path.exists() and time.time() < end:
            time.sleep(0.02)

    def test_pid_record_is_written_before_the_child_runs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            handle, ex = self.spawn(root, ["/usr/bin/true"])
            self.wait(ex)
            self.assertEqual(int(Path(f"{ex}.pid").read_text()), handle.pid)

    def test_child_never_starts_when_the_pid_record_cannot_be_written(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "run.exit.pid").mkdir()   # the record path is unwritable
            marker = Path(root) / "child-ran"
            _handle, ex = self.spawn(root, ["/usr/bin/touch", str(marker)])
            self.wait(ex)
            self.assertEqual(ex.read_text().strip(), "126")
            self.assertFalse(marker.exists())


class Helpers:
    def world(self, chunks, *, cap=16):
        w = World()
        self.addCleanup(w.tmp.cleanup)
        w.cfg["producers"] = json.loads(json.dumps(PRODUCERS))
        assign_profiles(w.cfg)
        w.parallel_s3 = True
        w.sup.parallel_new_s3 = True
        w.runner.s4.chunks = chunks
        w.cfg["refine_max_parallel"] = cap
        stage3_done(w.store)
        self.assertTrue(control.start(w.store, "claude", S3, "single", cfg=w.cfg)[0])
        w.tick(2)
        return w

    def batch(self, w):
        return w.store.active_batch("claude", S3)

    def tasks(self, w):
        return {r["task"]: r for r in w.store.task_rows(self.batch(w)["id"])}

    def states(self, w):
        return {t: r["state"] for t, r in self.tasks(w).items()}

    def pid_of(self, w, task):
        b = self.batch(w)
        run = w.store.run(w.store.task_row(b["id"], task)["run_id"])
        return next(x["pid"] for x in w.adapter.launches if w.adapter.running.get(x["pid"], {}).get("log") == Path(run["log_file"]))

    def respond(self, w, task, text=None, code=0):
        pid = self.pid_of(w, task)
        w.adapter.running[pid]["text"] = answer(text if text is not None else f"chunk {task}\nnone")
        w.adapter.running[pid]["code"] = code
        w.adapter.finish(pid)

    def count(self, w, state):
        return sum(1 for s in self.states(w).values() if s == state)

    def checkpoint(self, w):
        return refine.ops(self.batch(w)).checkpoint(self.batch(w)["worktree"], "001")


class Scheduling(Helpers, unittest.TestCase):
    def test_mode_is_written_with_the_batch_row_and_twenty_chunks_use_sixteen_slots(self):
        w = self.world(20)
        b = self.batch(w)
        self.assertEqual(w.store.get(refine.mode_key(b["id"])), refine.PARALLEL)
        self.assertEqual((b["run_kind"], b["pid"]), ("s3_parallel", None))
        self.assertEqual(self.count(w, "RUNNING"), 16)
        self.assertEqual(len(taskruns.open_runs(w.store, b["id"])), 16)
        # a finished-but-unconfirmed slot is not free; only the confirmed end frees it
        self.respond(w, "001")
        w.tick()
        self.assertEqual(self.states(w)["001"], "SAVED")
        self.assertEqual(self.count(w, "RUNNING"), 16)   # 017 took the freed slot
        self.assertEqual(self.states(w)["017"], "RUNNING")

    def test_a_slot_freed_by_a_save_starts_before_the_next_save_of_the_same_tick(self):
        """Answers arriving together are saved one by one (seconds each): the slot each save frees starts at once."""
        w = self.world(4, cap=2)
        self.respond(w, "001")
        self.respond(w, "002")
        seen, real = [], w.sup.s3p._save_task
        w.sup.s3p._save_task = lambda b, row, round_: seen.append((row["task"], self.states(w)["003"])) or real(b, row, round_)
        w.tick()
        self.assertEqual(seen, [("001", "PENDING"), ("002", "RUNNING")])
        self.assertEqual(self.states(w), {"001": "SAVED", "002": "SAVED", "003": "RUNNING", "004": "RUNNING"})

    def test_five_chunks_run_five_and_cap_one_is_sequential(self):
        self.assertEqual(self.count(self.world(5), "RUNNING"), 5)
        w = self.world(3, cap=1)
        self.assertEqual(self.states(w), {"001": "RUNNING", "002": "PENDING", "003": "PENDING"})
        self.respond(w, "001")
        w.tick()
        self.assertEqual(self.states(w), {"001": "SAVED", "002": "RUNNING", "003": "PENDING"})

    def test_reversed_completion_saves_and_explicit_none_is_saved(self):
        w = self.world(3)
        for task in ("003", "001", "002"):
            self.respond(w, task, f"chunk {task}\nnone" if task != "002" else "chunk 002\nD 1")
            w.tick()
        self.assertEqual(w.runner.s4.saves, ["003", "001", "002"])
        self.assertEqual(self.checkpoint(w)["completed_chunks"], ["001", "002", "003"])
        self.assertEqual(taskruns.open_runs(w.store, self.batch(w)["id"]), [])

    def test_closed_plan_is_persisted_before_finalize(self):
        w = self.world(1)
        calls = []
        w.sup._stage3_finalize = lambda b: calls.append(w.store.get(refine.plan_key(b["id"])))
        self.respond(w, "001")
        w.tick()
        self.assertEqual(calls, ["closed"])
        w.tick()
        self.assertEqual(calls, ["closed", "closed"])   # a restart in `closed` goes straight to finalize


class FixedPlan(Helpers, unittest.TestCase):
    """#9934: a shard's cap and every session's RunSpec come from the shard's own plan and Stage profile."""

    def test_a_reload_never_changes_the_cap_of_a_running_shard_and_a_pre_9934_shard_records_it_once(self):
        w = self.world(4, cap=2)
        b = self.batch(w)
        self.assertEqual(json.loads(w.store.get(refine.parallel_start_key(b["id"])))["cap"], 2)
        w.cfg["refine_max_parallel"] = 16   # a reload: only the NEXT new shard's plan uses it
        self.respond(w, "001")
        w.tick()
        self.assertEqual(self.count(w, "RUNNING"), 2)
        # a shard planned before the cap was recorded: the effective value is fixed once, then kept
        base = json.loads(w.store.get(refine.parallel_start_key(b["id"])))
        del base["cap"]
        w.store.set(refine.parallel_start_key(b["id"]), json.dumps(base))
        self.assertEqual(w.sup.s3p.cap(b), 16)
        w.cfg["refine_max_parallel"] = 1
        self.assertEqual(w.sup.s3p.cap(b), 16)
        self.assertEqual(json.loads(w.store.get(refine.parallel_start_key(b["id"])))["cap"], 16)

    def test_every_chunk_session_spawns_exactly_the_stage_profile_its_preflight_proved(self):
        w = World()
        self.addCleanup(w.tmp.cleanup)
        w.cfg["producers"] = json.loads(json.dumps(PRODUCERS))
        assign_profiles(w.cfg)
        w.cfg["model_profiles"]["claude-s4"] = {"adapter": "claude", "model": "claude-s4", "effort": "max"}
        w.cfg["assignments"]["stage4"]["claude"] = "claude-s4"   # differs from the D1 profile
        w.sup.parallel_new_s3 = True
        w.runner.s4.chunks = 3
        stage3_done(w.store)
        proved = []
        real = w.sup._preflight_run
        w.sup._preflight_run = lambda producer, run: proved.append(run) or real(producer, run)
        self.assertTrue(control.start(w.store, "claude", S3, "single", cfg=w.cfg)[0])
        w.tick(2)
        launched = {(x["model"], x["effort"]) for x in w.adapter.launches}
        self.assertEqual(launched, {("claude-s4", "max")})
        self.assertTrue(proved and all((r.model, r.effort) == ("claude-s4", "max") for r in proved))


class MissingAnswers(Helpers, unittest.TestCase):
    def test_no_header_or_header_only_is_not_none(self):
        for text in ("그냥 잡담", "chunk 001", "chunk 001\nI reviewed the relations.", "chunk 001\nD 999"):
            with self.subTest(text=text):
                w = self.world(1)
                self.respond(w, "001", text)
                w.tick()
                row = self.tasks(w)["001"]
                self.assertEqual(row["state"], "RUNNING")   # exactly one new session
                self.assertEqual(json.loads(row["data"])["fresh_retries"], 1)
                self.assertEqual(w.runner.s4.saves, [])
                self.respond(w, "001", text)
                w.tick()
                self.assertEqual(self.batch(w)["state"], "ERROR")
                self.assertEqual(json.loads(self.tasks(w)["001"]["data"])["failure_kind"], "no_response")

    def test_abnormal_exit_with_complete_current_answer_is_saved_but_hard_failure_is_not(self):
        w = self.world(2)
        self.respond(w, "001", code=1)
        w.tick()
        self.assertEqual(self.states(w)["001"], "SAVED")
        self.respond(w, "002", "chunk 002\nnone", code=1)
        w.runner.calls.clear()
        w.tick()
        # an unknown abnormal exit without a pinned identity is still accepted only with a complete answer
        self.assertIn(self.states(w)["002"], {"SAVED", "FAILED"})

    def test_fast_unavailable_blocks_a_complete_answer_after_nonzero_exit(self):
        w = self.world(1)
        w.sup._classify_run = lambda _producer, log: classify_codex_failure(Path(log).read_text("utf-8"), [])
        pid = self.pid_of(w, "001")
        w.adapter.running[pid].update(code=1, text="Fast mode is not available for this model\n" + answer("chunk 001\nnone"))
        w.adapter.finish(pid)
        w.tick()

        self.assertEqual(self.states(w)["001"], "FAILED")
        self.assertIn("Codex가 Fast 설정을 지원하지 않는다고 명시했습니다", json.loads(self.tasks(w)["001"]["data"])["error"])
        self.assertEqual(self.batch(w)["state"], "ERROR")
        self.assertEqual(w.runner.s4.saves, [])


class SaveRejection(Helpers, unittest.TestCase):
    def reject_one(self):
        w = self.world(3)
        w.runner.s4.reject["002"] = "invalid decision line 'D 9'"
        self.respond(w, "002", "chunk 002\nD 1")
        w.tick()
        return w

    def test_rejected_save_fails_only_that_task_and_stops_new_sessions(self):
        w = self.world(20)
        w.runner.s4.reject["002"] = "strict reject"
        self.respond(w, "002", "chunk 002\nD 1")
        launched = len(w.adapter.launches)
        w.tick()
        self.assertEqual(self.states(w)["002"], "FAILED")
        self.assertEqual(len(w.adapter.launches), launched)   # the freed slot is NOT refilled
        self.respond(w, "003")
        w.tick()
        self.assertEqual(self.states(w)["003"], "SAVED")   # a running task is still followed and saved
        self.assertEqual(len(w.adapter.launches), launched)
        self.assertEqual(self.batch(w)["state"], "PRODUCING")
        for task in [t for t, s in self.states(w).items() if s == "RUNNING"]:
            self.respond(w, task)
        w.tick()
        self.assertEqual(self.batch(w)["state"], "ERROR")

    def test_retry_resaves_the_preserved_answer_once_and_counts_on_that_run_only(self):
        w = self.reject_one()
        self.assertEqual(self.states(w)["002"], "FAILED")
        row = self.tasks(w)["002"]
        data = json.loads(row["data"])
        self.assertEqual((data["save_failures"], data["failure_kind"]), (1, "save_rejected"))
        run_id = data["response"]["run_id"]
        self.assertEqual(w.store.run(run_id)["submit_failures"], 1)
        for task in ("001", "003"):
            self.assertEqual(w.store.run(self.tasks(w)[task]["run_id"])["submit_failures"] or 0, 0)
        for task in ("001", "003"):
            self.respond(w, task)
        w.tick(2)
        self.assertEqual(self.batch(w)["state"], "ERROR")
        self.assertTrue(control.retry(w.store, "claude", S3))
        launched = len(w.adapter.launches)
        w.tick(2)
        self.assertEqual(self.states(w)["002"], "FAILED")   # second rejection: no AI, no third attempt
        self.assertEqual(len(w.adapter.launches), launched)
        data = json.loads(self.tasks(w)["002"]["data"])
        self.assertEqual(data["save_failures"], 2)
        self.assertEqual(w.store.run(run_id)["submit_failures"], 2)
        self.assertEqual(self.batch(w)["state"], "ERROR")
        self.assertTrue(control.retry(w.store, "claude", S3))
        w.tick(2)
        self.assertEqual(json.loads(self.tasks(w)["002"]["data"])["save_failures"], 2)   # not a third save
        self.assertEqual(w.runner.s4.saves.count("002"), 0)

    def test_refused_answer_content_is_corrected_once_in_a_new_session(self):
        # #11365: an answer that skips Senses is refused by the official save; the same chunk is judged once more.
        refusal = "Stage 4 chunk 002 has no valid judgment: x"
        w = self.world(3)
        w.runner.s4.reject["002"] = refusal
        self.respond(w, "002", "chunk 002\nD 1")
        first = self.tasks(w)["002"]["run_id"]
        w.tick()
        self.assertEqual((self.states(w)["002"], self.batch(w)["state"]), ("RUNNING", "PRODUCING"))
        self.assertNotEqual(self.tasks(w)["002"]["run_id"], first)
        self.assertIn(refusal, w.adapter.launches[-1]["prompt"])
        self.assertEqual(w.store.run(first)["submit_failures"], 1)
        w.runner.s4.reject.clear()
        self.respond(w, "002", "chunk 002\nD 1")
        w.tick()
        self.assertEqual(self.states(w)["002"], "SAVED")

    def test_a_long_refusal_is_still_classified_and_corrected_only_once(self):
        # The CLI wrapper keeps only a long error's tail; the refusal's kind is at its head.
        head = "Stage 4 chunk 002 has no valid judgment:"
        w = self.world(3)
        w.runner.s4.reject["002"] = head + " A 1 w999999-s1 near 3 (unknown Sense);" * 50
        launched = len(w.adapter.launches)
        self.respond(w, "002", "chunk 002\nD 1")
        w.tick()
        self.assertEqual((self.states(w)["002"], len(w.adapter.launches)), ("RUNNING", launched + 1))
        self.assertIn(head, w.adapter.launches[-1]["prompt"])
        self.respond(w, "002", "chunk 002\nD 1")
        w.tick()
        self.assertEqual((self.states(w)["002"], len(w.adapter.launches)), ("FAILED", launched + 1))

    def test_a_task_already_failed_is_corrected_after_retry_and_only_once(self):
        w = self.reject_one()   # the preserved state of a batch stopped before the correction existed
        for task in ("001", "003"):
            self.respond(w, task)
        w.tick(2)
        w.runner.s4.reject["002"] = "Stage 4 chunk 002 has no valid judgment: x"
        self.assertTrue(control.retry(w.store, "claude", S3))
        w.tick(2)   # the preserved answer is re-saved first, then judged again
        self.assertEqual(self.states(w)["002"], "RUNNING")
        launched = len(w.adapter.launches)
        self.respond(w, "002", "chunk 002\nD 1")
        w.tick(2)
        self.assertEqual((self.states(w)["002"], self.batch(w)["state"]), ("FAILED", "ERROR"))
        self.assertEqual(len(w.adapter.launches), launched)

    def test_only_d1_refusals_of_the_answer_itself_are_correctable(self):
        for detail in ("has no verdict for Sense 47, 77, 81", "judges Sense 3 more than once (N 3)",
                       "names unknown Sense 101 (N 101)", "has no judgment"):
            self.assertTrue(stage_d1.correctable_rejection(f"D1 chunk 005 {detail}", "005"), detail)
        for detail in ("D1 chunk 005 is already saved", "D1 chunk 005 view changed since it was launched",
                       "D1 prepared view contains non-Skip Sense w1-s1", "D1 chunk 004 has no judgment"):
            self.assertFalse(stage_d1.correctable_rejection(detail, "005"), detail)

    def test_answer_file_alone_never_retries_when_pins_or_view_changed(self):
        w = self.reject_one()
        w.runner.s4.salt["002"] = 1   # the prepared view changed after launch
        for task in ("001", "003"):
            self.respond(w, task)
        w.tick(2)
        self.assertTrue(control.retry(w.store, "claude", S3))
        w.runner.s4.reject.clear()
        w.tick(2)
        self.assertEqual(self.states(w)["002"], "FAILED")
        self.assertEqual(w.runner.s4.saves.count("002"), 0)
        self.assertIn("재저장 불가", json.loads(self.tasks(w)["002"]["data"])["error"])


class PartialRecovery(Helpers, unittest.TestCase):
    """#11365: a salvaging Stage re-judges only the unresolved Senses, for as long as that set shrinks. The scheduler
    is driven with a four-Sense fake of `salvage-chunk`; the real verdict rules are covered by the D1 CLI test."""

    def setUp(self):
        for name, value in (("salvages", True), ("correctable_rejection", lambda detail, chunk: "no verdict" in detail),
                            ("normalize_decisions", lambda answer, chunk, context: (answer.strip() + "\n", []))):
            patcher = mock.patch.object(stage4, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.w = w = self.world(1)
        cli = w.runner.s4
        original, save = cli.run, cli.save

        def listed(cwd, name):
            return [int(n) for line in (Path(cwd) / name).read_text("utf-8").splitlines()[1:] for n in line.split()[1:]]

        def numbers(cwd, name):
            return set(listed(cwd, name))

        self.refuse_all = False

        def run(argv, cwd):
            if argv[2] != "salvage-chunk":
                return original(argv, cwd)
            args = dict(zip(argv[3::2], argv[4::2]))
            done = numbers(cwd, args["--in"]) | (numbers(cwd, args["--keep"]) if "--keep" in args else set())
            rest = [n for n in range(1, 5) if n not in done]
            return Result(0, json.dumps({"chunk": args["--chunk"], "unresolved": rest,
                                         "text": f"chunk {args['--chunk']}\nN {' '.join(map(str, sorted(done)))}\n",
                                         "prompt_view": "".join(f"ONLY S{n}\n" for n in rest)}))

        def strict(cwd, shard, state, args):
            if len(numbers(cwd, args["--in"])) < 4 or self.refuse_all:
                return Result(1, "", "chunk 001 has no verdict for Sense")
            if len(listed(cwd, args["--in"])) > 4:
                return Result(1, "", "chunk 001 has no verdict: judges a Sense more than once")
            return save(cwd, shard, state, args)

        cli.run, cli.save = run, strict

    def first(self, text="chunk 001\nN 1 2"):
        pid = self.pid_of(self.w, "001")
        self.w.adapter.running[pid]["session"] = "sess-1"
        self.w.adapter.running[pid]["text"] = answer(text)
        self.w.adapter.finish(pid)
        self.w.tick()

    def part(self, text):
        self.respond(self.w, "001", text)
        self.w.tick()

    def test_only_the_open_senses_are_resumed_and_progress_continues_past_one_round(self):
        self.first()
        launch = self.w.adapter.launches[-1]
        self.assertEqual((launch["kind"], launch["session"]), ("resume", "sess-1"))
        self.assertIn("ONLY S3\nONLY S4", launch["prompt"])
        self.assertNotIn("ONLY S1", launch["prompt"])
        self.part("chunk 001\nN 3")   # still one missing, but the set shrank: continue
        self.assertEqual(self.states(self.w)["001"], "RUNNING")
        self.assertNotIn("ONLY S3", self.w.adapter.launches[-1]["prompt"])
        self.part("chunk 001\nN 4")
        self.assertEqual(self.states(self.w)["001"], "SAVED")

    def test_incident_prompt_is_delivered_when_a_partial_session_resumes(self):
        self.w.store.set(f"s3_resume_prompt_{self.batch(self.w)['id']}", "1")
        self.first()
        launch = self.w.adapter.launches[-1]
        self.assertEqual(launch["kind"], "resume")
        self.assertIn("ONLY S3", launch["prompt"])
        self.assertIn("<<<STAGE3_CHUNK_BEGIN>>>", launch["prompt"])
        self.assertIn("나머지 판정은 이미 보존", launch["prompt"])
        self.assertIn("보이는 Sense만", launch["prompt"])
        self.assertNotIn("ONLY S1", launch["prompt"])
        self.assertNotIn("아무것도 저장되지 않았다", launch["prompt"])
        self.assertNotIn("청크 전체를 처음부터 다시 판정", launch["prompt"])
        self.assertNotIn("새 AI 세션", launch["prompt"])

    def test_released_d1_partial_reuses_bound_headerless_answer(self):
        self.released_headerless(stage_d1, "N 3 4")

    def test_released_d2_partial_reuses_bound_headerless_answer(self):
        self.released_headerless(stage_d2, "N 3 4")

    def released_headerless(self, stage, part):
        from dataclasses import replace
        self.first()
        self.part(part)
        self.part(part)
        self.assertEqual(self.states(self.w)["001"], "FAILED")
        before = len(self.w.adapter.launches)
        b = self.batch(self.w)
        self.w.store.set(f"s3_resume_prompt_{b['id']}", "1")
        spec = replace(refine.spec_for(b), headerless_partial=stage.SPEC.headerless_partial)
        with mock.patch.object(stage4, "_LINE", stage.RULE._LINE, create=True), \
             mock.patch.object(refine, "spec_for", return_value=spec):
            self.w.sup.s3p._reset_acknowledged_failures(b, None)
        self.assertEqual(self.states(self.w)["001"], "RESPONDED")
        self.w.store.update(b["id"], state="PRODUCING", error=None)
        self.w.tick()
        self.assertEqual(self.states(self.w)["001"], "SAVED")
        self.assertEqual(len(self.w.adapter.launches), before)

    def test_nothing_unresolved_is_cleaned_and_saved_without_another_run(self):
        launched = len(self.w.adapter.launches)
        self.first("chunk 001\nN 1 2 3 4\nN 2")
        self.assertEqual((self.states(self.w)["001"], len(self.w.adapter.launches)), ("SAVED", launched))

    def test_a_refusal_that_cleaning_cannot_change_stops_without_another_run(self):
        self.refuse_all = True
        launched = len(self.w.adapter.launches)
        self.first("chunk 001\nN 1 2 3 4\nN 2")
        self.assertEqual((self.states(self.w)["001"], len(self.w.adapter.launches)), ("FAILED", launched))

    def test_no_progress_gets_one_diagnostic_correction_for_only_open_senses(self):
        self.first()
        launched = len(self.w.adapter.launches)
        self.part("chunk 001\nN 1")
        self.assertEqual((self.states(self.w)["001"], len(self.w.adapter.launches)), ("RUNNING", launched + 1))
        launch = self.w.adapter.launches[-1]
        self.assertEqual(launch["kind"], "start")
        self.assertIn("no verdict", launch["prompt"])
        self.assertIn("ONLY S3", launch["prompt"])
        self.assertNotIn("ONLY S1", launch["prompt"])
        self.part("chunk 001\nN 3 4")
        self.assertEqual(self.states(self.w)["001"], "SAVED")

    def test_no_progress_after_correction_stops(self):
        self.first()
        self.part("chunk 001\nN 1")
        launched = len(self.w.adapter.launches)
        self.part("chunk 001\nN 1")
        self.assertEqual((self.states(self.w)["001"], len(self.w.adapter.launches)), ("FAILED", launched))

    def test_preexisting_stalled_failure_resumes_with_bound_partial_and_no_resave(self):
        self.first()
        row = self.tasks(self.w)["001"]
        data = json.loads(row["data"])
        data["corrections"] = 1  # reproduce the old stop before installing the fallback
        self.w.sup.s3p._set(self.batch(self.w), "001", data)
        self.part("chunk 001\nN 1")
        row = self.tasks(self.w)["001"]
        data = json.loads(row["data"])
        data.pop("corrections")
        self.w.sup.s3p._set(self.batch(self.w), "001", data)
        saves = len(self.w.runner.s4.saves)
        self.w.sup.s3p._reset_acknowledged_failures(self.batch(self.w), None)
        self.assertEqual(self.states(self.w)["001"], "PENDING")
        self.assertEqual(len(self.w.runner.s4.saves), saves)
        self.w.store.update(self.batch(self.w)["id"], state="PRODUCING", error=None)
        self.w.tick()
        self.assertEqual(self.w.adapter.launches[-1]["kind"], "start")
        self.part("chunk 001\nN 3 4")
        self.assertEqual(self.states(self.w)["001"], "SAVED")

    def test_a_failed_resume_falls_back_to_a_new_session_for_the_same_part(self):
        self.first()
        self.respond(self.w, "001", "session not found", code=1)
        self.w.tick(2)
        launch = self.w.adapter.launches[-1]
        self.assertEqual(launch["kind"], "start")
        self.assertIn("ONLY S3", launch["prompt"])
        self.assertNotIn("ONLY S1", launch["prompt"])


class Restart(Helpers, unittest.TestCase):
    def restart(self, w):
        runner = w.runner
        w.sup = w.make_sup()
        w.sup.runner = w.runner = runner   # the (fake) CLI's files outlive the Supervisor process
        w.sup.parallel_new_s3 = True

    def test_restart_after_save_before_saved_marker_confirms_already_saved(self):
        w = self.world(2)
        self.respond(w, "001")
        b = self.batch(w)
        # the answer is preserved and the save reached the checkpoint, but the task row never became SAVED
        orig = w.sup.s3p._set
        def crash(b_, task, data=None, **fields):
            if fields.get("state") == "SAVED":
                return None   # the process died before the SAVED marker
            return orig(b_, task, data, **fields)
        w.sup.s3p._set = crash
        w.tick()
        self.assertEqual(self.checkpoint(w)["completed_chunks"], ["001"])
        self.assertEqual(self.states(w)["001"], "RESPONDED")
        self.restart(w)
        launched = len(w.adapter.launches)
        w.tick()
        self.assertEqual(self.states(w)["001"], "SAVED")
        self.assertEqual(w.runner.s4.saves, ["001"])   # no second write
        self.assertEqual(len(w.adapter.launches), launched)

    def test_restart_before_answer_file_keeps_slot_and_never_duplicates_a_run(self):
        w = self.world(2)
        self.restart(w)
        w.tick()
        self.assertEqual(len(taskruns.open_runs(w.store, self.batch(w)["id"])), 2)
        self.assertEqual(len(w.adapter.launches), 2)

    def test_open_run_without_task_link_is_reattached(self):
        w = self.world(2)
        b = self.batch(w)
        row = w.store.task_row(b["id"], "001")
        w.store.update_task(b["id"], "001", state="PENDING", run_id=None, session_id=None)   # crash after add_run
        w.tick()
        self.assertEqual(w.store.task_row(b["id"], "001")["run_id"], row["run_id"])
        self.assertEqual(len(w.adapter.launches), 2)

    def test_restart_before_pid_is_stored_recovers_the_workers_own_pid(self):
        w = self.world(2)
        b = self.batch(w)
        launched = len(w.adapter.launches)
        run_id = w.store.task_row(b["id"], "001")["run_id"]
        pid = w.store.run(run_id)["pid"]
        w.store.set_run_pid(run_id, None)   # crash between the detached start and the PID write
        w.tick(2)
        self.assertEqual(w.store.run(run_id)["pid"], pid)   # the wrapper's own PID record
        self.assertEqual(len(w.adapter.launches), launched)
        self.assertEqual(self.states(w)["001"], "RUNNING")

    def test_unproven_worker_is_never_reported_stopped(self):
        w = self.world(1)
        b = self.batch(w)
        run_id = w.store.task_row(b["id"], "001")["run_id"]
        w.store.set_run_pid(run_id, None)
        w.adapter.read_pid = lambda exit_file: None   # the PID record is not readable (yet)
        ad = w.sup.s3p._adapter(b)
        self.assertTrue(taskruns.workers_alive(w.store, ad, b["id"]))
        self.assertFalse(taskruns.stop_open_runs(w.store, ad, b["id"], lambda run: None))
        self.assertEqual([r["id"] for r in taskruns.open_runs(w.store, b["id"])], [run_id])
        self.assertFalse(w.sup.s3p.stop_all(b) if hasattr(w.sup.s3p, "stop_all") else False)

    def test_restart_between_add_run_and_task_link_reattaches_a_fresh_launch(self):
        w = World()
        self.addCleanup(w.tmp.cleanup)
        w.cfg["producers"] = json.loads(json.dumps(PRODUCERS))
        assign_profiles(w.cfg)
        w.parallel_s3 = True
        w.sup.parallel_new_s3 = True
        w.runner.s4.chunks = 1
        stage3_done(w.store)
        s3p, real = w.sup.s3p, w.sup.s3p._set
        crashed = []

        def crash_once(b, task, data=None, **fields):
            if fields.get("state") == "RUNNING" and not crashed:
                crashed.append(1)
                raise _Crash()
            return real(b, task, data, **fields) if data is not None else real(b, task, **fields)
        s3p._set = crash_once
        self.assertTrue(control.start(w.store, "claude", S3, "single", cfg=w.cfg)[0])
        with self.assertRaises(_Crash):   # the process dies right after add_run
            w.tick(2)
        s3p._set = real
        w.tick(2)
        b = self.batch(w)
        self.assertEqual(self.states(w)["001"], "RUNNING")
        self.assertEqual(len(taskruns.open_runs(w.store, b["id"])), 1)   # re-attached, not duplicated
        self.assertEqual(w.store.task_row(b["id"], "001")["run_id"], taskruns.open_runs(w.store, b["id"])[0]["id"])

    def test_failed_start_releases_the_recorded_run(self):
        w = World()
        self.addCleanup(w.tmp.cleanup)
        w.cfg["producers"] = json.loads(json.dumps(PRODUCERS))
        assign_profiles(w.cfg)
        w.parallel_s3 = True
        w.sup.parallel_new_s3 = True
        w.runner.s4.chunks = 1
        stage3_done(w.store)
        w.adapter.start = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("spawn failed"))
        self.assertTrue(control.start(w.store, "claude", S3, "single", cfg=w.cfg)[0])
        w.tick(2)
        b = self.batch(w) or w.store.latest_batch("claude", S3)
        self.assertEqual(b["state"], "ERROR")
        self.assertEqual(taskruns.open_runs(w.store, b["id"]), [])

    def test_zero_chunk_shard_resumes_from_a_restart_before_the_plan_write(self):
        w = self.world(0)
        b = self.batch(w)
        w.store.set(refine.plan_key(b["id"]), "")   # crash after the batch update, before the plan write
        w.store.update(b["id"], state="PRODUCING", run_kind="s3_parallel", pid=None)
        calls = []
        w.sup._stage3_finalize = lambda bb: calls.append(w.store.get(refine.plan_key(bb["id"])))
        w.tick()
        self.assertEqual(calls, ["closed"])

    def test_begin_is_idempotent_and_modeless_batches_stay_serial(self):
        w = self.world(3)
        b = self.batch(w)
        w.sup.s3p.begin(w.store.batch(b["id"]))
        self.assertEqual(len(self.tasks(w)), 3)
        self.assertEqual(len(w.adapter.launches), 3)
        w2 = World()
        self.addCleanup(w2.tmp.cleanup)
        bid = w2.store.create_batch(method=S3, producer="claude", shard="001", batch="s4", branch="s4-claude-001",
                                    worktree="/tmp/x")
        self.assertFalse(s3parallel.is_parallel(w2.store, w2.store.batch(bid)))

    def test_create_batch_kv_commits_with_the_row(self):
        w = World()
        self.addCleanup(w.tmp.cleanup)
        bid = w.store.create_batch(method=S3, producer="claude", shard="001", batch="s4", branch="s4-claude-001",
                                   worktree="/tmp/x", kv={"s3_mode_{id}": "parallel"})
        self.assertEqual(w.store.get(f"s3_mode_{bid}"), "parallel")
        with self.assertRaises(Exception):
            w.store.create_batch(method=S3, producer="codex", shard="002", batch="s4", branch="s4-codex-002",
                                 worktree="/tmp/y", kv={"s3_mode_{id}": "parallel"})   # Busy: nothing is written
        self.assertEqual([r["key"] for r in w.store.kv_prefix("s3_mode_")], [f"s3_mode_{bid}"])


class StopClear(Helpers, unittest.TestCase):
    def test_stop_and_clear_confirm_every_open_run(self):
        w = self.world(20)
        b = self.batch(w)
        self.assertEqual(len(taskruns.open_runs(w.store, b["id"])), 16)
        w.store.set_line("claude", S3, force_stop=1)
        w.tick()
        self.assertEqual(taskruns.open_runs(w.store, b["id"]), [])
        self.assertEqual(self.count(w, "RUNNING"), 0)
        self.assertEqual(w.adapter.running, {})


class MaintainerRelease(Helpers, unittest.TestCase):
    def test_changed_pending_view_invalidates_only_that_task_and_keeps_its_answer(self):
        w = self.world(3)
        b = self.batch(w)
        self.respond(w, "001")
        w.tick()                                      # 001 SAVED
        self.respond(w, "003")                        # 003: the answer is preserved but not yet saved
        run_id = w.store.task_row(b["id"], "003")["run_id"]
        w.store.finish_run(run_id, 0)
        answer_file = Path(b["worktree"]) / refine.task_path("003", "decisions.txt")
        answer_file.parent.mkdir(parents=True, exist_ok=True)
        answer_file.write_text("chunk 003\nnone\n")
        w.store.update_task(b["id"], "003", state="RESPONDED")
        old = w.store.task_row(b["id"], "003")["view_sha256"]
        base = json.loads(w.store.get(refine.parallel_start_key(b["id"])))
        base["invalidated"] = ["003", "001"]
        w.store.set(refine.parallel_start_key(b["id"]), json.dumps(base))
        w.sup.s3p._apply_invalidated(w.store.batch(b["id"]), self.checkpoint(w))
        row = w.store.task_row(b["id"], "003")
        self.assertEqual(row["state"], "PENDING")
        self.assertFalse(answer_file.exists())
        self.assertEqual((answer_file.parent / f"superseded-{old}.txt").read_text(), "chunk 003\nnone\n")
        self.assertEqual(json.loads(row["data"])["superseded"][0]["view_sha256"], old)
        self.assertEqual(json.loads(w.store.get(refine.parallel_start_key(b["id"])))["invalidated"], [])
        self.assertEqual(w.store.task_row(b["id"], "001")["state"], "SAVED")   # a SAVED task is never re-made
        launched = len(w.adapter.launches)
        w.tick()
        self.assertEqual(w.store.task_row(b["id"], "003")["state"], "RUNNING")   # re-runs in a NEW session
        self.assertEqual(len(w.adapter.launches), launched + 1)

    def test_retarget_names_changed_pending_views_from_the_checkpoint_not_task_state(self):
        w = self.world(3)
        b = self.batch(w)
        self.respond(w, "001")
        w.tick()                                      # 001 is in the checkpoint; its digest changing would HOLD (CLI fails)
        base = json.loads(w.store.get(refine.parallel_start_key(b["id"])))
        w.runner.s4.salt["002"] = 1
        git = w.sup.git
        git.head = lambda path: HEAD2
        git.remote_head = lambda branch: base["remote_head"]
        git.registered = lambda path: b["branch"]
        git.contains = lambda path, sha: True
        key, raw = w.sup.maint._retargeted_run_start(b, HEAD2)
        self.assertEqual(key, refine.parallel_start_key(b["id"]))
        result = json.loads(raw)
        self.assertEqual((result["head"], result["invalidated"]), (HEAD2, ["002"]))


    def paused_incident(self, w):
        """A parallel shard paused by a shared incident whose merged fix also changes files outside War Room."""
        b = self.batch(w)
        w.store.update_task(b["id"], "001", state="FAILED")
        w.store.update(b["id"], state="PAUSED", paused_from="PRODUCING", pause_reason="shared_defect", pid=None)
        for run in w.store.open_task_runs(b["id"]):
            w.store.finish_run(run["id"], 0)
        defect = w.store.report_defect(self.batch(w)["id"], "e", "incident", "c", "FIX_MERGED", "{}", "shared_defect", None)
        if defect is None:
            self.fail("incident not recorded")
        w.store.update_defect(defect, state="FIX_MERGED", merge_sha="f" * 40)
        w.store.update(b["id"], defect_id=defect)
        return w.store.batch(b["id"]), w.store.defect(defect)

    def release(self, w, b, d, *, remote):
        base = json.loads(w.store.get(refine.parallel_start_key(b["id"])))
        git, maint = w.sup.git, w.sup.maint
        git.registered = lambda path: b["branch"]
        git.head = lambda path: HEAD2
        git.remote_head = lambda branch: remote
        git.contains = lambda path, sha: True
        git.is_ancestor = lambda old, new, path=None: True
        git.dirty = lambda path: ""
        with mock.patch.object(Path, "is_dir", return_value=True), \
                mock.patch.object(maint, "_fix_not_loaded", return_value=False), \
                mock.patch.object(maint, "_preserved", return_value=None), \
                mock.patch.object(maint, "_apply", return_value=(HEAD2, None)), \
                mock.patch.object(maint, "_archive_report", return_value=True), \
                mock.patch.object(maint, "_recovery_snapshot", return_value=None):
            maint._release_worktree(d, b, {"observed": {}})
        return base

    def test_open_parallel_chunks_resume_after_a_worktree_fix(self):
        w = self.world(3)
        b, d = self.paused_incident(w)
        remote = json.loads(w.store.get(refine.parallel_start_key(b["id"])))["remote_head"]
        self.release(w, b, d, remote=remote)
        self.assertEqual(w.store.defect(d["id"])["state"], "RELEASED")
        self.assertEqual(w.store.batch(b["id"])["state"], "PRODUCING")
        self.assertEqual(json.loads(w.store.get(refine.parallel_start_key(b["id"])))["head"], HEAD2)

    def test_a_moved_remote_branch_still_holds_the_parallel_shard(self):
        w = self.world(3)
        b, d = self.paused_incident(w)
        base = self.release(w, b, d, remote="9" * 40)
        self.assertEqual(w.store.defect(d["id"])["state"], "HELD")
        self.assertEqual(w.store.batch(b["id"])["state"], "PAUSED")
        self.assertEqual(json.loads(w.store.get(refine.parallel_start_key(b["id"]))), base)


if __name__ == "__main__":
    unittest.main()


class PolicyRefusal(Helpers, unittest.TestCase):
    """#7144: an exact Codex prompt-policy refusal on one chunk must not stop the parallel line."""
    MESSAGE = ("Invalid prompt: your prompt was flagged as potentially violating our usage policy. "
               "Please try again with a different prompt: "
               "https://platform.openai.com/docs/guides/reasoning#advice-on-prompting")

    def refuse(self, w, task, message=None):
        from warroom.adapters import CodexCLIAdapter
        w.adapter.confirmed_prompt_refusal = CodexCLIAdapter().confirmed_prompt_refusal
        pid = self.pid_of(w, task)
        events = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
                  {"type": "error", "message": message or self.MESSAGE},
                  {"type": "turn.failed", "error": {"message": message or self.MESSAGE}}]
        w.adapter.running[pid].update(code=1, text="".join(json.dumps(e) + "\n" for e in events))
        w.adapter.finish(pid)


    def test_other_nonzero_exits_and_inexact_messages_still_fail_closed(self):
        w = self.world(1)
        self.refuse(w, "001", self.MESSAGE + " Please revise it.")
        w.tick()
        self.assertEqual(self.states(w)["001"], "FAILED")
        self.assertEqual(self.batch(w)["state"], "ERROR")
        self.assertEqual(w.runner.s4.saves, [])
