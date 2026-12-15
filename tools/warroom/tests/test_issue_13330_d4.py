"""Issue #13330: D4 Link Repair (#13329) runs on the Drop line after D3, follows S5 shard by shard without stopping the
line, runs on D1's profile unless `assignments.d4` names one, and inherits the shared D-line fixes by its spec flags."""
import unittest

from tests.fakes import World, assign_profiles
from warroom import prbody, prompts, refine, stage5, stage_d1, stage_d3, stage_d4
from warroom.config import config_problem, refine_problem, run_spec
from warroom.refine import NoJudgment, RefineError
from warroom.store import DROP_METHOD

FINAL = f"{refine.SHARDS:03d}"


def view(*rows):
    """A stripped D4 chunk view: `rows` is [(record_id, candidate count), ...]."""
    senses = [{"n": n, "record_id": record, "sense_id": f"{record}-s1", "text": f"말{n}", "type": "near", "tier": 3,
               "candidates": [{"origin": "d", "sense_id": f"w9{n}-s{k}"} for k in range(1, count + 1)], "relations": []}
              for n, (record, count) in enumerate(rows, start=1)]
    return {"chunk": "001", "total_chunks": 1, "sense_count": len(senses), "relation_count": 0, "senses": senses}


PROMPT = ("chunk 001/001 rows 2\nW\t고요\t-\nS\tnoun\t고요의 뜻.\nT1\t새벽\tscene\t4\nC\td\tw91-s1\t새벽\tnoun\t날이 밝을 무렵.\n"
          "W\t쓸쓸하다\t1\nS\tadjective\t외롭다.\nT2\t너따위\tassociation\t5")


class Registration(unittest.TestCase):
    def test_d4_follows_d3_on_the_drop_line_and_writes_its_own_file_only(self):
        d3, d4 = stage_d3.SPEC, stage_d4.SPEC
        self.assertEqual([spec.id for spec in refine.stages(DROP_METHOD)][-2:], ["d3", "d4"])
        for name in ("method", "cross_shard", "relations_only", "no_change_complete", "refusal_records",
                     "verify_judgments", "headerless_partial", "profile_fallback"):
            self.assertEqual(getattr(d4, name), getattr(d3, name), name)
        self.assertEqual((d4.id, d4.role, d4.issue, d4.cli, d4.ok_key("001"), d4.title_for("Terra", "001")),
                         ("d4", "d4", 13329, "scripts/relation/d4-cli.mjs", "d4_ok_001", "[D4/Terra] 001"))
        self.assertEqual(d4.scope("007", ["data/relations/relation-008.jsonl"]), {"data/relations/relation-007.jsonl"})
        # A conversion adds an ID Link: a Relation-only replay, never `--drops-only`; the other D Stages keep theirs.
        self.assertFalse(d4.replay_drops_only)
        self.assertTrue(stage_d1.SPEC.replay_drops_only and stage_d3.SPEC.replay_drops_only)
        self.assertTrue(d4.gate_waits)
        self.assertFalse(any(spec.gate_waits for spec in refine.stages() if spec is not d4))


class FollowsS5(unittest.TestCase):
    """D4 reads only the same shard's S5 completion and waits for it without stopping the line."""

    def choose(self, spec, kv, latest=None):
        return refine.ops_for(spec).choose(kv=kv, open_prs=[], stage3_batches=[], latest_pr=latest)

    def test_the_gate_is_the_same_shards_s5_only(self):
        d4 = stage_d4.SPEC
        self.assertFalse(d4.gate({}, "001"))
        self.assertFalse(d4.gate({stage5.SPEC.ok_key("002"): "x", stage_d3.SPEC.ok_key(FINAL): "x"}, "001"))
        self.assertTrue(d4.gate({stage5.SPEC.ok_key("001"): "x"}, "001"), "never all of S5")
        self.assertTrue(d4.gate({stage5.SPEC.ok_key("007"): "x"}, "007"))

    def test_an_unmet_gate_waits_while_other_stages_still_stop(self):
        waiting = self.choose(stage_d4.SPEC, {}, {"title": "[D4/Terra] 006"})
        self.assertEqual((waiting.status, waiting.note), ("wait", "다음 샤드 007 같은 샤드 S5 완료 대기"))
        ready = self.choose(stage_d4.SPEC, {stage5.SPEC.ok_key("007"): "x"}, {"title": "[D4/Terra] 006"})
        self.assertEqual((ready.status, ready.shard), ("shard", "007"))
        self.assertEqual(self.choose(stage_d3.SPEC, {}).status, "unready", "D3 keeps its line-stopping gate")


class Profiles(unittest.TestCase):
    """No hardcoded model: D4 is D1's profile (model, effort, permission profile) unless `assignments.d4` names one."""

    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.tmp.cleanup)
        self.cfg = self.w.cfg
        self.cfg["producers"] = {"codex": {"label": "Sol", "adapter": "codex", "model": "gpt-x", "effort": "high"}}
        assign_profiles(self.cfg)
        self.cfg["model_profiles"]["terra"] = {"adapter": "codex", "model": "gpt-terra", "effort": "medium",
                                               "permission_profile": "worktree"}
        self.cfg["model_profiles"]["opus"] = {"adapter": "codex", "model": "gpt-opus", "effort": "xhigh",
                                              "permission_profile": "worktree"}
        self.cfg["assignments"]["d1"] = {"codex": "terra"}

    def test_d4_inherits_d1_and_an_explicit_assignment_overrides_it(self):
        self.assertIsNone(config_problem(self.cfg))
        self.assertEqual(run_spec(self.cfg, "codex", "d4"), run_spec(self.cfg, "codex", "d1"))
        self.assertIsNone(refine_problem(self.cfg, "codex", "d4"))
        self.cfg["assignments"]["d4"] = {"codex": "opus"}
        self.assertEqual((run_spec(self.cfg, "codex", "d4").model, run_spec(self.cfg, "codex", "d4").effort),
                         ("gpt-opus", "xhigh"))
        self.assertEqual(run_spec(self.cfg, "codex", "d1").model, "gpt-terra", "D1 itself is unchanged")


class LinkGrammar(unittest.TestCase):
    def setUp(self):
        self.rule = stage_d4.RULE
        self.context = self.rule.decision_context(view(("w1", 1), ("w2", 0)), "001")

    def test_only_l_x_k_lines_pass_and_ranges_expand_within_the_view(self):
        self.assertEqual(self.rule.decision_text("chunk 001\nL 1 w91-s1\nL 2 w5-s1 가을 하늘\nX 2\nK 1\n", "001"),
                         "chunk 001\nL 1 w91-s1\nL 2 w5-s1 가을 하늘\nX 2\nK 1\n")
        with self.assertRaises(RefineError):
            self.rule.decision_text("chunk 001\nD 1 3\n", "001")
        self.assertEqual(self.rule.normalize_decisions("chunk 001\nL 1 w91-s1\nK 1-2\nnone\n", "001", self.context),
                         ("chunk 001\nL 1 w91-s1\nK 1 2\n", ["형식이 잘못된 판정 줄 폐기: none"]))
        with self.assertRaises(NoJudgment):
            self.rule.normalize_decisions("chunk 001\nK 1-3\n", "001", self.context)

    def test_answer_refusals_are_corrected_but_not_identity_refusals(self):
        for detail in ("D4 chunk 001 has no verdict for row 2", "D4 chunk 001 judges row 1 more than once (K 1)",
                       "D4 chunk 001 L names a Sense outside the official lookup: row 1: w9-s1 ..."):
            self.assertTrue(self.rule.correctable_rejection(detail, "001"), detail)
        self.assertFalse(self.rule.correctable_rejection("D4 decision of x is not bound to prepared chunk 001", "001"))
        self.assertFalse(self.rule.correctable_rejection("D1 chunk 001 has no verdict for Sense 2", "001"))

    def test_the_prompt_view_shows_rows_and_candidates_and_never_a_relation_list(self):
        self.rule.validate_prompt_view(PROMPT, self.context, 1)
        for broken in (PROMPT.replace("rows 2", "senses 2"), PROMPT.replace("T2\t", "T3\t"),
                       PROMPT + "\nC\td\tw92-s1\t너\tnoun\t대명사.", PROMPT.replace("\nC\td\tw91-s1\t새벽\tnoun\t날이 밝을 무렵.", ""),
                       PROMPT + "\nF1\t새벽\tnoun\t뜻\tnear\t3"):
            with self.assertRaises(RefineError):
                self.rule.validate_prompt_view(broken, self.context, 1)
        with self.assertRaises(RefineError):
            self.rule.decision_context({**view(("w1", 1)), "relation_count": 3}, "001")


class PromptsAndBody(unittest.TestCase):
    def test_the_chunk_prompt_carries_the_card_and_the_one_lookup_command(self):
        text = prompts.stage3_chunk({"shard": "001", "branch": "d4-Terra-001", "batch": "d4", "id": 1}, "001", PROMPT)
        for phrase in ("Link Repair card (#13329)", "node scripts/relation/d4-cli.mjs lookup --text", "실웃음→웃음",
                       "새하얀→새하얗다", "Never pick the first Sense", "L <n> <sense_id> <form>"):
            self.assertIn(phrase, text)

    def test_the_body_accounts_every_row_once_and_refs_the_directive(self):
        senses = {"text_only": 12, "spaced": 1, "joined": 1, "linked_direct": 2, "linked_search": 1, "linked_restored": 1,
                  "self": 1, "duplicate": 1, "kept": 1, "blocked_spacing": 1, "blocked_excluded": 1, "blocked_action": 0,
                  "policy_skipped": 1, "withdrawn": 0, "unjudged": 0}
        self.assertEqual(sum(value for key, value in senses.items() if key != "text_only"), senses["text_only"])
        runs = [{"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 30, "reasoning_output_tokens": 10,
                 "started_at": 0.0, "ended_at": 600.0}]
        body = prbody.d4_body("Terra", "001", result={"senses": senses, "removed_relations": 9, "added_relations": 4,
                                                      "changed_files": ["data/relations/relation-001.jsonl"],
                                                      "chunks_done": 1, "chunks_total": 1},
                              cost=stage_d4.SPEC.cost_report(runs))
        for line in ("spaced DROP 1, mis-joined DROP 1", "links direct 2, search form 1, AI-restored 1",
                     "self-reference DROP 1, duplicate DROP 1; KEEP 3", "Policy Skip 1; incomplete 0",
                     "- Removed Relations: 9, Added ID Links: 4",
                     "- AI Tokens / Duration: Input 100, Cached 40, Output 30, Reasoning 10 tokens / 10 min", "Refs #13329"):
            self.assertIn(line, body)
        self.assertNotIn("Closes", body)
        self.assertIsNone(prbody.run_usage([{**runs[0], "reasoning_output_tokens": None}]), "never a partial sum")
        self.assertIn("미측정", prbody.d4_summary({}))


if __name__ == "__main__":
    unittest.main()
