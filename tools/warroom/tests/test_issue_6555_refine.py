"""Issue #6555 §5: refinement Stages share one line and run in order, each a `RefineSpec`."""
import dataclasses
import re
import unittest
from unittest import mock

from tests.fakes import World, assign_profiles, stage3_done
from warroom import refine, s3parallel, stage4, stage_d1, stage_d2
from warroom.adapters import RunSpec
from warroom.config import config_problem, role_problem
from warroom.store import DROP_METHOD, STAGE3_METHOD, LineBusy

FINAL = f"{refine.SHARDS:03d}"


class RefinementStageRegistry(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.tmp.cleanup)
        self.w.cfg["producers"] = {"codex": {"adapter": "codex", "model": "gpt-x", "effort": "high"}}
        assign_profiles(self.w.cfg)
        stage3_done(self.w.store)
        # #9934: the test-only Stage's own profile, distinct from Stage 4's, under its own `assignments.<role>`.
        self.w.cfg["model_profiles"]["codex-t5"] = {"adapter": "codex", "model": "gpt-t5", "effort": "xhigh"}
        self.w.cfg["assignments"]["stage-test"] = {"codex": "codex-t5"}
        self.assertTrue(self.w.store.start_stage3("codex", "continuous")[0])
        # The registry mechanics are proven with a test-only Stage right after Stage 4 (#10357: the first registered
        # Stage of the Refinement line): only a spec with its own CLI scratch, PR naming and its gate on Stage 4.
        refine.stages()
        # The real S5, D3 and D4 (#12318, #13330) are registered too; this mechanics test stands in a Stage of its own, so they step
        # aside for its duration (their own order and gates are proven in `test_issue_12318_d3_s5`).
        snapshot = list(refine._REGISTRY)
        refine._REGISTRY[:] = [spec for spec in snapshot if spec.id not in ("s5", "d3", "d4")]
        self.addCleanup(refine._REGISTRY.__setitem__, slice(None), snapshot)
        self.t5 = refine.register(dataclasses.replace(
            stage4.SPEC, id="t5", tag="t5", label="Stage 5", role="stage-test", short="T5",
            scratch="relation-t5", title=re.compile(r"^\[T5/[^\]/\s]+\] (\d{3})$"),
            detail_title=re.compile(r"\[T5/([A-Za-z0-9-]+)\] (\d{3})"), search_phrases=('"T5"',),
            gate=lambda kv, shard: bool(kv.get(stage4.SPEC.ok_key(shard))), gate_label="Stage 4",
            fix=dataclasses.replace(stage4.SPEC.fix, prefix="t5", label="Stage 5")))
        self.addCleanup(refine._REGISTRY.remove, self.t5)
        self.addCleanup(refine._OPS.pop, "t5", None)

    def start(self):
        with mock.patch.object(self.w.sup, "_prepare_existing") as prepare:
            self.w.sup._prepare_new_stage3(dict(self.w.store.line("codex", STAGE3_METHOD)))
        return prepare

    def test_the_next_stage_starts_after_every_shard_of_the_previous_one_gated_per_shard(self):
        w = self.w
        w.store.set(stage4.SPEC.ok_key(FINAL), w.git.base_sha)   # Stage 4's recorded final-shard completion
        self.start().assert_not_called()   # Stage 4 is done, but shard 001 has no Stage 4 success yet
        self.assertEqual(w.store.line("codex", STAGE3_METHOD)["run"], 0)
        self.assertIsNone(w.store.latest_batch("codex", STAGE3_METHOD))

        # The shard's merged Stage 4 batch is in the store, as in production; it blocks only another Stage 4 batch.
        done = w.store.create_batch(method=STAGE3_METHOD, producer="codex", shard="001", batch="s4",
                                    branch="s4-codex-001", worktree="/tmp/s4-001")
        w.store.update(done, state="COMPLETE", merged=1)
        with self.assertRaises(LineBusy):
            w.store.create_batch(method=STAGE3_METHOD, producer="codex", shard="001", batch="s4",
                                 branch="s4-codex-001", worktree="/tmp/s4-001")
        self.assertTrue(w.store.start_stage3("codex", "continuous")[0])
        w.store.set(stage4.SPEC.ok_key("001"), w.git.base_sha)
        self.start().assert_called_once()
        b = w.store.latest_batch("codex", STAGE3_METHOD)
        self.assertEqual((b["shard"], b["batch"], b["branch"]), ("001", "t5", "t5-codex-001"))
        self.assertTrue(b["worktree"].endswith("t5-001"))
        ops = refine.ops(b)
        self.assertIsInstance(ops, refine.RefineOps)
        self.assertEqual(str(ops.checkpoint_path("/wt", "001")), "/wt/.warroom-scratch/relation-t5-001.json")
        self.assertIs(refine.spec_for(b), self.t5)
        self.assertIs(w.sup._refine_fix(b).spec, self.t5.fix)
        # its runs resolve to its own Stage profile, and the round's preflight proves exactly the RunSpec it spawns
        self.assertEqual(w.sup._run(b), RunSpec("gpt-t5", "xhigh"))
        self.assertEqual(w.sup.batch_run(b), (RunSpec("gpt-t5", "xhigh"), None))
        round_ = s3parallel._Round(w.sup.s3p, b)
        self.assertIsNone(round_.preflight())
        self.assertEqual(round_.run, RunSpec("gpt-t5", "xhigh"))
        self.assertIsNone(config_problem(w.cfg))

    def test_a_missing_stage_profile_blocks_only_that_stage_and_never_borrows_another(self):
        w = self.w
        del w.cfg["assignments"]["stage-test"]
        w.store.set(stage4.SPEC.ok_key(FINAL), w.git.base_sha)
        w.store.set(stage4.SPEC.ok_key("001"), w.git.base_sha)
        self.start().assert_not_called()
        line = w.store.line("codex", STAGE3_METHOD)
        self.assertIn("Stage 5", line["blocked"])
        self.assertIn("assignments.stage-test", line["blocked"])
        self.assertIsNone(w.store.latest_batch("codex", STAGE3_METHOD))
        self.assertIsNone(role_problem(w.cfg, "codex", "stage4"))   # Stage 4 still runs on its own profile

    def test_the_line_ends_normally_after_the_last_registered_stage(self):
        w = self.w
        w.store.set(stage4.SPEC.ok_key(FINAL), w.git.base_sha)
        w.gh.latest_t5_pr = {"title": "[T5/Codex] 428", "merge_commit_sha": w.git.base_sha}
        w.store.set(self.t5.ok_key(FINAL), w.git.base_sha)
        self.start().assert_not_called()
        self.assertEqual(w.store.line("codex", STAGE3_METHOD)["run"], 0)
        self.assertIsNone(w.store.latest_batch("codex", STAGE3_METHOD))
        self.assertIn("등록된 모든 정제 Stage", " ".join(e["msg"] for e in w.store.recent_events()))

    def later_stage(self, base, sid, gate_on, method=STAGE3_METHOD, **extra):
        """#10512: a test-only Stage after `gate_on` on `method`'s line, with its own profile."""
        role = f"{sid}-test"
        self.w.cfg["assignments"][role] = {"codex": "codex-t5"}
        spec = refine.register(dataclasses.replace(
            base, id=sid, tag=sid, label=sid.upper(), role=role, short=sid.upper(), method=method,
            title=re.compile(rf"^\[{sid.upper()}/[^\]/\s]+\] (\d{{3}})$"),
            detail_title=re.compile(rf"\[{sid.upper()}/([A-Za-z0-9-]+)\] (\d{{3}})"),
            search_phrases=(f'"{sid.upper()}"',), gate=lambda kv, shard: bool(kv.get(gate_on.ok_key(shard))),
            gate_label=gate_on.label, fix=dataclasses.replace(base.fix, prefix=sid, label=sid.upper()),
            **extra))
        self.addCleanup(refine._REGISTRY.remove, spec)
        self.addCleanup(refine._OPS.pop, sid, None)
        return spec

    def start_looked_up(self, method=STAGE3_METHOD):
        """Run one selection; return whether a batch was prepared and the Stage ids whose PRs were looked up."""
        w = self.w
        with mock.patch.object(w.gh, "latest_refine_production", wraps=w.gh.latest_refine_production) as lookup, \
                mock.patch.object(w.sup, "_prepare_existing") as prepare:
            w.sup._prepare_new_stage3(dict(w.store.line("codex", method)))
        return prepare.called, [call.args[1].id for call in lookup.call_args_list]

    def test_a_completed_stage_is_skipped_without_any_pr_lookup_on_every_later_selection(self):
        w, final = self.w, FINAL
        s6 = self.later_stage(self.t5, "s6", self.t5)
        w.store.set(stage4.SPEC.ok_key(final), w.git.base_sha)
        w.store.set(self.t5.ok_key(final), w.git.base_sha)
        w.store.set(self.t5.ok_key("001"), w.git.base_sha)
        self.assertEqual(self.start_looked_up(), (True, ["s6"]))
        b = w.store.latest_batch("codex", STAGE3_METHOD)
        self.assertEqual((b["shard"], b["batch"]), ("001", "s6"))
        # its next shard after a restart: the recorded completions persist, so still only S6 is looked up
        w.store.update(b["id"], state="COMPLETE", merged=1)
        w.store.set(s6.ok_key("001"), w.git.base_sha)
        w.gh.latest_s6_pr = {"title": "[S6/Codex] 001", "merge_commit_sha": w.git.base_sha}
        w.store.set(self.t5.ok_key("002"), w.git.base_sha)
        self.assertTrue(w.store.start_stage3("codex", "continuous")[0])
        self.assertEqual(self.start_looked_up(), (True, ["s6"]))
        self.assertEqual(w.store.latest_batch("codex", STAGE3_METHOD)["shard"], "002")

    def test_the_drop_line_skips_a_stage_whose_last_shard_completed_without_changes(self):
        w, final = self.w, FINAL
        d2 = stage_d2.SPEC   # #11943: the real next Drop Stage
        w.cfg["assignments"]["d2"] = {"codex": "codex-t5"}
        self.assertTrue(w.store.start_stage3("codex", "continuous", DROP_METHOD)[0])
        w.store.set(stage_d1.SPEC.nochange_key(final), w.git.base_sha)   # its official no-change: no PR
        w.store.set(stage_d1.SPEC.ok_key(final), w.git.base_sha)
        w.store.set(stage_d1.SPEC.ok_key("001"), w.git.base_sha)
        self.assertEqual(self.start_looked_up(DROP_METHOD), (True, ["d2"]))
        self.assertEqual(w.store.latest_batch("codex", DROP_METHOD)["batch"], "d2")

        w.store.update(w.store.latest_batch("codex", DROP_METHOD)["id"], state="COMPLETE", merged=1)
        w.store.set(d2.ok_key(final), w.git.base_sha)
        self.assertTrue(w.store.start_stage3("codex", "continuous", DROP_METHOD)[0])
        self.assertEqual(self.start_looked_up(DROP_METHOD), (False, []), "every Stage done: no lookup at all")
        self.assertEqual(w.store.line("codex", DROP_METHOD)["run"], 0)
        self.assertIn("등록된 모든 정제 Stage", " ".join(e["msg"] for e in w.store.recent_events()))

    def test_a_merged_last_pr_without_its_recorded_completion_does_not_skip_the_stage(self):
        w = self.w
        w.gh.latest_s4_pr = {"title": "[S4/Codex] 428", "merge_commit_sha": w.git.base_sha}
        self.assertEqual(self.start_looked_up(), (False, ["s4"]))
        self.assertEqual(w.store.line("codex", STAGE3_METHOD)["run"], 0)
        self.assertIsNone(w.store.latest_batch("codex", STAGE3_METHOD))
        self.assertIn("Stage 4 최종 샤드 428 완료 기록 없음", " ".join(e["msg"] for e in w.store.recent_events()))

    def test_the_no_change_summary_is_the_stages_own(self):
        w = self.w
        with self.assertRaises(ValueError):
            refine.register(dataclasses.replace(self.t5, id="s9", tag="s9", role="s9-test", no_change_summary=None))
        s6 = self.later_stage(self.t5, "s6", self.t5, no_change_complete=True,
                              no_change_summary=lambda result: f"S6 판정 {result['n']}건")
        wt = w.paths.worktrees / "s6-001"
        bid = w.store.create_batch(method=STAGE3_METHOD, producer="codex", shard="001", batch="s6",
                                   branch="s6-codex-001", worktree=str(wt))
        w.git.reg[str(wt)] = "s6-codex-001"
        with mock.patch.object(w.sup, "_stage3_finalize_verify", return_value=None):
            w.sup._refine_no_change(w.store.batch(bid), w.git.base_sha, {"n": 7})
        self.assertEqual(w.store.get(s6.ok_key("001")), w.git.base_sha)
        self.assertIn("샤드 001 무변경 완료: S6 판정 7건", " ".join(e["msg"] for e in w.store.recent_events()))

    def test_registration_rejects_a_duplicate_or_reserved_role(self):
        for role in ("stage-test", "stage4", "d1", "maintainer", "recovery"):
            with self.subTest(role=role), self.assertRaises(ValueError):
                refine.register(dataclasses.replace(self.t5, id="s9", tag="s9", role=role))


if __name__ == "__main__":
    unittest.main()
