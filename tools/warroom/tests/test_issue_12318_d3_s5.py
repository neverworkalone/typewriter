"""Issue #12318: D3 (#12313, the whole Drop of confirmed Policy Senses) and S5 (#12314, final Polish with a value
judgment) run on the existing Drop and Refinement lines. D3 follows D2 and never S4; S5 follows S4 and D2 and never D3."""
import unittest

from tests.fakes import World, assign_profiles
from warroom import prbody, prompts, refine, stage4, stage5, stage_d1, stage_d2, stage_d3
from warroom.config import config_problem, refine_problem, run_spec
from warroom.refine import NoJudgment, RefineError
from warroom.store import DROP_METHOD, STAGE3_METHOD

FINAL = f"{refine.SHARDS:03d}"


def view(*senses):
    """A stripped S5 chunk view: `senses` is [(record_id, [dir, ...]), ...]."""
    out, n = [], 0
    for index, (record, dirs) in enumerate(senses, start=1):
        rels = []
        for direction in dirs:
            n += 1
            rels.append({"n": n, "dir": direction, "type": "near", "tier": 3})
        out.append({"n": index, "record_id": record, "sense_id": f"{record}-s{index}", "relations": rels})
    return {"chunk": "001", "total_chunks": 1, "sense_count": len(out), "relation_count": n, "senses": out}


class Registration(unittest.TestCase):
    def test_the_stages_extend_the_existing_lines_in_order(self):
        self.assertEqual([spec.id for spec in refine.stages(STAGE3_METHOD)], ["s4", "s5"])
        self.assertEqual([spec.id for spec in refine.stages(DROP_METHOD)], ["d1", "d2", "d3", "d4"])
        self.assertEqual([spec.role for spec in refine.stages()], ["stage4", "stage5", "d1", "d2", "d3", "d4"])

    def test_d3_is_d2_on_the_drop_line_under_its_own_identity(self):
        d2, d3 = stage_d2.SPEC, stage_d3.SPEC
        for name in ("method", "cross_shard", "relations_only", "no_change_complete", "refusal_records",
                     "verify_judgments", "replay_drops_only", "headerless_partial", "partial_note"):
            self.assertEqual(getattr(d3, name), getattr(d2, name), name)
        self.assertEqual((d3.id, d3.role, d3.issue, d3.cli, d3.ok_key("001"), d3.title_for("Sol", "001")),
                         ("d3", "d3", 12313, "scripts/relation/d3-cli.mjs", "d3_ok_001", "[D3/Sol] 001"))
        self.assertEqual(d3.profile_fallback, "d1")
        self.assertEqual(d3.allowed("007"), {"data/relations/relation-007.jsonl"})

    def test_s5_is_s4_on_the_refinement_line_under_its_own_identity(self):
        s4, s5 = stage4.SPEC, stage5.SPEC
        for name in ("method", "cross_shard", "relations_only", "no_change_complete", "refusal_records"):
            self.assertEqual(getattr(s5, name), getattr(s4, name), name)
        self.assertTrue(s5.cross_shard and s5.verify_judgments and not s4.verify_judgments)
        self.assertEqual((s5.id, s5.role, s5.issue, s5.cli, s5.ok_key("001"), s5.title_for("Sol", "001")),
                         ("s5", "stage5", 12314, "scripts/relation/s5-cli.mjs", "s5_ok_001", "[S5/Sol] 001"))
        self.assertEqual(s5.profile_fallback, "stage4")
        self.assertEqual(s5.scope("001", ["data/relations/relation-007.jsonl", "data/relation-drops/drop-007.jsonl"]),
                         {"data/relations/relation-001.jsonl", "data/relations/relation-007.jsonl"})


class Gates(unittest.TestCase):
    """The first shard checks the prerequisite Stages' final completion; a later shard follows the Stage's own sequence."""

    def test_d3_001_needs_d2_and_not_s4(self):
        d3 = stage_d3.SPEC
        self.assertFalse(d3.gate({}, "001"))
        self.assertFalse(d3.gate({stage4.SPEC.ok_key(FINAL): "x", stage_d1.SPEC.ok_key(FINAL): "x"}, "001"))
        self.assertFalse(d3.gate({stage_d2.SPEC.ok_key("427"): "x"}, "001"))
        self.assertTrue(d3.gate({stage_d2.SPEC.ok_key(FINAL): "x"}, "001"), "no S4 completion is needed")
        self.assertTrue(d3.gate({}, "002"), "a successor shard reads no completion")

    def test_s5_001_needs_s4_and_d2_and_not_d3(self):
        s5, s4_ok, d2_ok = stage5.SPEC, stage4.SPEC.ok_key(FINAL), stage_d2.SPEC.ok_key(FINAL)
        self.assertFalse(s5.gate({}, "001"))
        self.assertFalse(s5.gate({s4_ok: "x"}, "001"))
        self.assertFalse(s5.gate({d2_ok: "x"}, "001"))
        self.assertFalse(s5.gate({stage4.SPEC.ok_key("427"): "x", d2_ok: "x"}, "001"))
        self.assertTrue(s5.gate({s4_ok: "x", d2_ok: "x"}, "001"), "no D3 completion is needed")
        self.assertTrue(s5.gate({}, "002"))

    def test_the_two_stages_are_independent_of_each_other(self):
        done = {stage4.SPEC.ok_key(FINAL): "x", stage_d2.SPEC.ok_key(FINAL): "x"}
        self.assertTrue(stage_d3.SPEC.gate(done, "001") and stage5.SPEC.gate(done, "001"))
        for spec in (stage_d3.SPEC, stage5.SPEC):
            self.assertNotIn(stage5.SPEC.ok_key("001") if spec is stage_d3.SPEC else stage_d3.SPEC.ok_key("001"), done)


class Routing(unittest.TestCase):
    def test_titles_and_issue_links_are_each_stages_own(self):
        d3, s5 = refine.ops_for(stage_d3.SPEC), refine.ops_for(stage5.SPEC)
        pr = lambda title, issue: {"title": title, "body": f"Refs #{issue}"}
        self.assertEqual(d3.shard_pr(pr("[D3/Sol] 007", 12313)), "007")
        self.assertEqual(s5.shard_pr(pr("[S5/Sol] 007", 12314)), "007")
        for ops, title, issue in ((d3, "[D3/Sol] 007", 12314), (d3, "[D2/Sol] 007", 12313), (s5, "[S5/Sol] 007", 12313),
                                  (s5, "[S4/Sol] 007", 12314), (d3, "[D3/Sol] 007", 11941)):
            self.assertIsNone(ops.shard_pr(pr(title, issue)), (title, issue))
        self.assertEqual(refine.spec_for({"id": 1, "batch": "s5"}), stage5.SPEC)
        self.assertEqual(refine.spec_for({"id": 1, "batch": "d3"}), stage_d3.SPEC)

    def test_the_d3_body_counts_the_mechanical_drops_and_refs_its_issue(self):
        result = {"senses": {"policy_senses": 9, "touched": 7, "no_relations": 2, "forced_text_drops": 5,
                             "whole_drop_senses": 1, "by_category": {"11": 1}, "removed_relations": 8, "ai_tokens": 0},
                  "removed_relations": 8, "changed_files": ["data/relations/relation-001.jsonl"]}
        body = prbody.d3_body("Sol", "001", result=result)
        for line in ("- Method: D3 (mechanical, no AI)",
                     "Policy Senses: 9 (no Relation 2; spaced text-only drops 5, whole Drop Senses 1)",
                     "- Whole Drop by Category: 11: 1", "- Removed Relations: 8", "- AI Tokens: 0",
                     "- D3 Deletion Verify: PASS", "Refs #12313"):
            self.assertIn(line, body)
        self.assertNotIn("Closes", body)
        self.assertNotIn("Mechanical D", body)
        self.assertEqual(stage_d3.SPEC.no_change_summary(result), prbody.d3_sense_summary(result))
        d2 = {"senses": {"skip_senses": 9, "judged": 5, "no_relations": 1, "mechanical": 3, "dropped": 2, "not_target": 2,
                         "held": 1, "policy_skipped": 0}}
        self.assertIn("Skip Senses: 9 (no Relation 1, Mechanical D 3", prbody.d2_sense_summary(d2), "D2 keeps its own wording")

    def test_the_s5_body_reports_every_count_of_the_issue(self):
        result = {"selection": {"p": 900, "s": 80, "e": 20},
                  "senses": {"total": 1000, "targets": 60, "no_relations": 20, "policy_skipped": 1, "value": {"yes": 25, "no": 34}},
                  "decisions": {"add": 4, "drop": 10, "set": 3, "rebind": 2}, "conflicts": [], "chunks_done": 2, "chunks_total": 2,
                  "affected_shards": ["001", "002"]}
        body = prbody.s5_body("Sol", "001", result=result, cost="10 tokens / 1 min")
        for line in ("- Method: S5", "input p 900, s 80, e 20", "targets 60, no Relation 20", "value Y 25, N 34",
                     "Policy Skip 1", "Add 4, Drop 10, Set 3, Rebind 2", "- Key Conflicts Resolved: 0",
                     "- Affected Shards: 001, 002", "- Add Authority Verify: PASS", "Refs #12314"):
            self.assertIn(line, body)
        self.assertNotIn("Closes", body)
        self.assertIn("미측정", prbody.s5_sense_summary({}))


class ValueGrammar(unittest.TestCase):
    """S5 = S4's grammar plus exactly one `V <n> Y|N` per shown Sense; S4 itself is unchanged."""

    def setUp(self):
        self.rule = stage5.RULE
        self.context = stage4.decision_context(view(("w1", ["F", "R"]), ("w2", ["X"])), "001")

    def test_s4_keeps_its_module_level_rule_and_rejects_value_lines(self):
        self.assertIs(stage4.SPEC.rule.decision_text, stage4.decision_text)
        with self.assertRaises(RefineError):
            stage4.decision_text("chunk 001\nV 1 Y\nnone\n", "001")
        self.assertEqual(stage4.normalize_decisions("chunk 001\nV 1 Y\nD 1\n", "001", self.context),
                         ("chunk 001\nD 1\n", ["형식이 잘못된 판정 줄 폐기: V 1 Y"]))
        self.assertTrue(stage4.correctable_rejection("Stage 4 chunk 001 has no valid judgment", "001"))
        self.assertFalse(stage4.correctable_rejection("Stage 4 chunk 001 has no value judgment for Sense 1", "001"))

    def test_s5_accepts_value_lines_with_edits_or_none(self):
        text = "chunk 001\nV 1 Y\nV 2 N\nA 1 w9-s1 near 3\nD 2\n"
        self.assertEqual(self.rule.decision_text(text, "001"), text)
        self.assertEqual(self.rule.decision_text("chunk 001\nV 1 N\nV 2 N\nnone\n", "001"), "chunk 001\nV 1 N\nV 2 N\nnone\n")
        for bad in ("V 1", "V 1 y", "V 1 Y N", "V 0 Y", "V one Y"):
            with self.assertRaises(RefineError, msg=bad):
                self.rule.decision_text(f"chunk 001\n{bad}\n", "001")

    def test_s5_normalize_keeps_every_value_line_for_the_strict_save(self):
        text, warnings = self.rule.normalize_decisions("chunk 001\nV 1 Y\nV 2 N\nV 1 N\nV 9 Y\nD 1\n", "001", self.context)
        self.assertEqual(text, "chunk 001\nV 1 Y\nV 2 N\nV 1 N\nV 9 Y\nD 1\n", "repeated and unknown numbers refuse in the CLI")
        self.assertEqual(warnings, [])
        # Only value lines (or none, or edits that were all discarded) is a judgment: the edit part becomes `none`.
        self.assertEqual(self.rule.normalize_decisions("chunk 001\nV 1 Y\nV 2 N\n", "001", self.context),
                         ("chunk 001\nV 1 Y\nV 2 N\nnone\n", []))
        self.assertEqual(self.rule.normalize_decisions("chunk 001\nV 1 Y\nV 2 N\nnone\n", "001", self.context),
                         ("chunk 001\nV 1 Y\nV 2 N\nnone\n", []))
        discarded = self.rule.normalize_decisions("chunk 001\nV 1 Y\nV 2 N\nD 9\n", "001", self.context)
        self.assertEqual(discarded[0], "chunk 001\nV 1 Y\nV 2 N\nnone\n")
        self.assertEqual(len(discarded[1]), 1)
        # Edits without any value line still reach the CLI, which refuses the answer; none alone is kept as it is.
        self.assertEqual(self.rule.normalize_decisions("chunk 001\nD 1\n", "001", self.context), ("chunk 001\nD 1\n", []))
        with self.assertRaises(NoJudgment):
            self.rule.normalize_decisions("chunk 001\nD 9\n", "001", self.context)
        with self.assertRaises(RefineError):
            self.rule.normalize_decisions("chunk 002\nV 1 Y\n", "001", self.context)

    def test_s5_corrects_a_value_refusal_once_but_never_an_identity_refusal(self):
        for detail in ("Stage 5 chunk 001 has no value judgment for Sense 2", "Stage 5 chunk 001 has an invalid value line (V 9 Y)",
                       "Stage 5 chunk 001 judges the value of Sense 1 more than once", "Stage 5 chunk 001 has no judgment"):
            self.assertTrue(self.rule.correctable_rejection(detail, "001"), detail)
        for detail, chunk in (("Stage 5 chunk 002 has no value judgment for Sense 2", "001"),
                              ("Stage 4 chunk 001 has no value judgment for Sense 2", "001"),
                              ("Stage 5 chunk 001 Policy Skip Sense 1 also has an edit", "001")):
            self.assertFalse(self.rule.correctable_rejection(detail, chunk), detail)

    def test_the_view_checks_name_the_stage(self):
        with self.assertRaisesRegex(RefineError, "Stage 5 prepared view does not match chunk 002"):
            self.rule.decision_context(view(("w1", ["F"])), "002")


class Prompts(unittest.TestCase):
    def test_the_s5_card_carries_the_value_step_and_its_grammar(self):
        b = {"method": STAGE3_METHOD, "shard": "001", "batch": "s5", "branch": "s5-codex-001"}
        card = prompts.stage3_chunk(b, "001", "chunk 001/001 senses 1 relations 1\nW\t말\nS1\tnoun\t뜻.\nF1\t물결\tnoun\t뜻\tnear\t3")
        for text in ("node scripts/relation/s5-cli.mjs lookup", "`V <j> Y|N`", "no Add", "Value:", "confirmed `s` Sense",
                     "Stage 5 — final Polish policy card", "V 1 Y"):
            self.assertIn(text, card)
        self.assertNotIn("s4-cli", card)
        self.assertNotIn("selected as `p`", card)

    def test_the_d3_card_states_the_mechanical_rule_and_no_model(self):
        b = {"method": DROP_METHOD, "shard": "001", "batch": "d3", "branch": "d3-codex-001"}
        card = prompts.stage3_chunk(b, "001", "chunk 001/001 senses 1\nW\t말\t-\nS1\tnoun\t뜻.")
        for text in ("no chunk", "calls no model", "never rendered"):
            self.assertIn(text, card)
        self.assertNotIn("A1-A8", card)


class Profiles(unittest.TestCase):
    """No config code changes: D3 runs on the d1 profile and S5 on the stage4 profile unless it has its own assignment."""

    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.tmp.cleanup)
        self.cfg = self.w.cfg
        self.cfg["producers"] = {"codex": {"label": "Sol", "adapter": "codex", "model": "gpt-x", "effort": "high"}}
        assign_profiles(self.cfg)
        self.cfg["model_profiles"]["sol"] = {"adapter": "codex", "model": "gpt-6.1-sol", "effort": "medium",
                                             "permission_profile": "worktree"}
        self.cfg["model_profiles"]["opus"] = {"adapter": "codex", "model": "gpt-opus", "effort": "xhigh",
                                              "permission_profile": "worktree"}
        self.cfg["assignments"]["stage4"] = {"codex": "opus"}
        self.cfg["assignments"]["d1"] = {"codex": "sol"}

    def test_unset_assignments_fall_back(self):
        self.assertIsNone(config_problem(self.cfg))
        self.assertEqual(run_spec(self.cfg, "codex", "d3"), run_spec(self.cfg, "codex", "d1"))
        self.assertEqual(run_spec(self.cfg, "codex", "stage5"), run_spec(self.cfg, "codex", "stage4"))
        self.assertEqual(run_spec(self.cfg, "codex", "stage5").model, "gpt-opus")
        self.assertEqual(run_spec(self.cfg, "codex", "d3").model, "gpt-6.1-sol")
        self.assertIsNone(refine_problem(self.cfg, "codex", "d3"))
        self.assertIsNone(refine_problem(self.cfg, "codex", "stage5"))

    def test_an_explicit_assignment_wins_and_the_fallback_never_crosses_lines(self):
        self.cfg["assignments"]["stage5"] = {"codex": "sol"}
        self.cfg["assignments"]["d3"] = {"codex": "opus"}
        self.assertEqual(run_spec(self.cfg, "codex", "stage5").model, "gpt-6.1-sol")
        self.assertEqual(run_spec(self.cfg, "codex", "d3").model, "gpt-opus")
        self.assertEqual(run_spec(self.cfg, "codex", "stage4").model, "gpt-opus")
        self.assertEqual(run_spec(self.cfg, "codex", "d1").model, "gpt-6.1-sol")


class KeptJudgmentFinalize(unittest.TestCase):
    """S5 keeps its checkpoint after apply (for verify), like the Drop Stages. A finalize that stops after its data
    commit (here a failed verify) and is retried must not apply the kept decisions again: over its own commit the keyed
    Polish apply would edit relations that already changed and stop the line."""

    RELATION = "data/relations/relation-001.jsonl"

    def setUp(self):
        from pathlib import Path
        self.w = w = World()
        self.addCleanup(w.tmp.cleanup)
        w.cfg["producers"] = {"codex": {"label": "Sol", "adapter": "codex", "model": "gpt-x", "effort": "high"}}
        assign_profiles(w.cfg)
        path = w.paths.worktrees / "s5-001"
        path.mkdir(parents=True)
        w.git.reg[str(path)] = "s5-codex-001"
        bid = w.store.create_batch(method=STAGE3_METHOD, producer="codex", shard="001", batch="s5",
                                   branch="s5-codex-001", worktree=str(path))
        w.store.update(bid, state="PRODUCING", run_kind="s3_finalize")
        self.bid = bid
        self.ops = refine.ops_for(stage5.SPEC)
        w.gh.issues[prbody.S5_ISSUE] = {"state": "open", "labels": ["batch"], "title": "S5", "body": ""}
        self.checkpoint = {"version": 1, "shard": "001", "chunk_total": 1, "completed_chunks": ["001"], "decisions": []}

    def run_finalize(self, apply):
        from unittest import mock
        with mock.patch.object(self.ops, "checkpoint", return_value=self.checkpoint), \
                mock.patch.object(self.ops, "apply", side_effect=apply) as applied, \
                mock.patch.object(self.ops, "report", return_value={"shard": "001"}):
            self.w.sup._stage3_finalize_do(self.w.store.batch(self.bid))
        return applied.call_count, self.w.store.batch(self.bid)

    def test_a_retry_after_the_data_commit_submits_it_without_applying_again(self):
        w = self.w

        def first(*_args, **_kwargs):
            w.git.dirty_text = f" M {self.RELATION}\n"
            return {"status": "applied", "selection": {"p": 5, "s": 3, "e": 1},
                    "senses": {"total": 9, "targets": 2, "no_relations": 1, "value": {"yes": 1, "no": 1},
                               "policy_skipped": 0},
                    "decisions": {"add": 1, "drop": 1, "set": 0, "rebind": 0}, "affected_shards": ["001"],
                    "conflicts": []}

        def again(*_args, **_kwargs):
            raise RefineError("edits[1]: no approved relation to drop")

        w.git.refine_verify_fail = ("001",)
        calls, b = self.run_finalize(first)
        self.assertEqual((calls, b["state"]), (1, "ERROR"))
        self.assertEqual(w.git.commits, [([self.RELATION], "[S5/Sol] 001")])
        w.git.refine_verify_fail = ()
        w.store.update(self.bid, state="PRODUCING", run_kind="s3_finalize", error=None)
        calls, b = self.run_finalize(again)
        self.assertEqual((calls, b["state"]), (0, "WAITING_REVIEW"), b["error"])
        self.assertEqual(len(w.git.commits), 1)
        self.assertIn("value Y 1, N 1", w.gh.created_prs[0]["body"], "the saved apply result is the PR body's")

    def test_a_maintainer_integration_replay_still_applies_from_the_integrated_head(self):
        w = self.w
        w.store.set(f"s3_apply_ready_{self.bid}", "1")
        w.store.set(f"s3_apply_result_{self.bid}", "{}")
        w.store.set(f"s3_finalize_replay_base_{self.bid}", "a" * 40)

        def applied(*_args, **kwargs):
            self.assertEqual(kwargs.get("base"), "a" * 40)
            w.git.dirty_text = f" M {self.RELATION}\n"
            return {"status": "applied", "affected_shards": ["001"], "conflicts": []}
        calls, _ = self.run_finalize(applied)
        self.assertEqual(calls, 1)


class MaintenanceReplayScope(unittest.TestCase):
    """The finalize replay path of a cross-shard Polish Stage is chosen by the spec, not by the S4 name (#12318)."""

    def test_only_the_cross_shard_stages_replay(self):
        self.assertEqual({spec.id: spec.cross_shard for spec in refine.stages()},
                         {"s4": True, "s5": True, "d1": False, "d2": False, "d3": False, "d4": False})

    def test_the_maintenance_branch_reads_the_spec_flag(self):
        import inspect
        from warroom import maintenance
        source = inspect.getsource(maintenance)
        self.assertIn("replay = spec.cross_shard and current != old_first", source)
        self.assertNotIn('.id == "s4"', source)


if __name__ == "__main__":
    unittest.main()
