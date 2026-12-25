"""D5 (#13998): the Stage's registration, its 001..430 range and its answer rule over the real CLI view."""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from warroom import prompts, refine
from warroom.store import DROP_METHOD

refine.stages()   # register every Stage in run order before importing single Stage modules
from warroom import stage_d1, stage_d4, stage_d5   # noqa: E402
from warroom.s3parallel import ParallelStage3   # noqa: E402

ROOT = Path(__file__).resolve().parents[3]

# Render with the official D5 rule, so the War Room checks bind to the view the CLI really writes.
VIEW_SCRIPT = """
import { renderChunk, renderPromptView } from './scripts/relation/refine/rules/d5.mjs';
const sense = (id, gloss) => ({ sense: { id, pos: 'verb', gloss }, relations: [] });
const first = sense('w1-s1', 'a\\tgloss');
first.relations = [{ type: 'near', relevance: 2, to: 'w2-s1' }, { type: 'scene', relevance: 4, text: '비웃다' }];
const second = sense('w3-s1', 'gloss');
second.relations = [{ type: 'mood', relevance: 3, to: 'w2-s1' }];
const groups = [first, second].map((entry) => ({ record: { id: entry.sense.id.split('-')[0], lemma: '조롱하다' }, senses: [entry] }));
const index = { senses: new Map([['w2-s1', { record: { lemma: '웃음' }, sense: { pos: 'noun', gloss: '웃는 일.' } }]]) };
const view = renderChunk(groups, index, 1, 1);
console.log(JSON.stringify({ view, prompt_view: renderPromptView(view) }));
"""


class D5Stage(unittest.TestCase):
    def test_registration_range_and_gate(self):
        spec = stage_d5.SPEC
        self.assertEqual(refine.stages(DROP_METHOD)[-2:], [stage_d4.SPEC, spec])
        self.assertEqual((spec.final_shard, stage_d4.SPEC.final_shard, spec.profile_fallback),
                         ("430", "428", stage_d1.SPEC.role))
        self.assertTrue(spec.cross_shard and spec.verify_judgments and not spec.replay_drops_only)
        self.assertFalse(spec.gate({}, "001"))
        self.assertTrue(spec.gate({"d4_ok_428": "x"}, "001"))
        self.assertTrue(spec.gate({}, "429"))

        def choose(previous, kv):
            return refine.ops_for(spec).choose(kv=kv, open_prs=[], stage3_batches=[],
                                               latest_pr={"title": f"[D5/Luna] {previous}"})
        self.assertEqual(choose("428", {}).shard, "429")
        self.assertEqual(choose("429", {}).shard, "430")
        self.assertEqual(choose("430", {"d5_ok_430": "x"}).status, "done")

    def test_answer_rule_over_the_cli_view(self):
        out = subprocess.run(["node", "--input-type=module", "-e", VIEW_SCRIPT], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout
        data = json.loads(out)
        rule = stage_d5.RULE
        context = rule.decision_context(data["view"], "001")
        rule.validate_prompt_view(data["prompt_view"], context, 1)
        self.assertEqual([sense["relations"] for sense in context["senses"]], [[1, 2], [3]])
        with self.assertRaises(refine.RefineError):   # a truncated list
            rule.validate_prompt_view(data["prompt_view"].rsplit("\n", 1)[0], context, 1)
        # No line that could be a verdict is dropped: a malformed D line reaches the CLI's strict save.
        answer = "chunk 001\n```\nD 1 D5-01\nD 2 D5-3\nN 2-2\n```"
        text, warnings = rule.normalize_decisions(answer, "001", context)
        self.assertEqual((text, len(warnings)), ("chunk 001\nD 1 D5-01\nD 2 D5-3\nN 2\n", 2))
        # `END` survives only as the end of the judgments.
        self.assertEqual(rule.normalize_decisions("chunk 001\n```\nN 1 2\nEND\n```", "001", context)[0],
                         "chunk 001\nN 1 2\nEND\n")
        self.assertEqual(rule.normalize_decisions("chunk 001\nN 1\nEND\nN 2", "001", context)[0], "chunk 001\nN 1\nN 2\n")
        # A record answer is joined unsaved: its D lines need `END` here.
        record = {**context, "record": "w1"}
        with self.assertRaises(refine.NoJudgment):
            rule.normalize_decisions("chunk 001\nD 1 D5-01", "001", record)
        self.assertEqual(rule.normalize_decisions("chunk 001\nD 1 D5-01\nEND", "001", record)[0],
                         "chunk 001\nD 1 D5-01\nEND\n")
        self.assertTrue(rule.correctable_rejection("D5 chunk 001 has D lines but no END line: the answer may be cut", "001"))
        self.assertTrue(rule.correctable_rejection("D5 chunk 001 keeps no representative for Sense 1 with D5-02", "001"))
        self.assertFalse(rule.correctable_rejection("D5 chunk 001 view changed since it was launched", "001"))

    def test_record_answers_are_joined_under_one_end(self):
        answers = {"001-w1": "chunk 001\nD 1 D5-01\nEND\n", "001-w3": "chunk 001\nN 2\n"}
        with tempfile.TemporaryDirectory() as directory:
            sup = mock.MagicMock()
            sup._decisions = lambda _b, task: Path(directory) / f"{task}.txt"
            kids = []
            for task, text in [*answers.items(), ("001-w5", None)]:
                response = {} if text is None else {"view_sha256": "v", "sha256": hashlib.sha256(text.encode()).hexdigest()}
                if text is not None:
                    (Path(directory) / f"{task}.txt").write_text(text, "utf-8")
                kids.append({"task": task, "state": "POLICY" if text is None else "RESPONDED",
                             "data": json.dumps({"response": response})})
            parent = {"task": "001", "view_sha256": "v",
                      "data": json.dumps({"split": {"records": ["w1", "w3", "w5"], "reason": "r", "run_id": 1}})}
            ops = mock.MagicMock()
            ops.read_chunk_by_number.return_value = ({"senses": []}, "", "v", False)
            with mock.patch.object(refine, "ops", return_value=ops):
                ParallelStage3._compose(sup, {"id": 1, "method": DROP_METHOD, "batch": "d5", "shard": "001", "producer": "p"},
                                    parent, kids)
            self.assertEqual((Path(directory) / "001.txt").read_text("utf-8"), "chunk 001\nD 1 D5-01\nN 2\nP w5\nEND\n")

    def test_prompts_and_pr_body(self):
        b = {"id": 1, "method": DROP_METHOD, "batch": "d5", "shard": "429", "branch": "d5-luna-429", "pr_number": 7,
             "head_sha": "a" * 40}
        chunk = prompts.stage3_chunk(b, "001", "chunk 001/001 senses 1 relations 1", resumed=False)
        fix = prompts.fix(b, [], resumed=False, source_context="context")
        for text in (chunk, fix):
            self.assertEqual(text.count("## D5-02"), 1)
        result = {"chunks_done": 2, "chunks_total": 2, "deleted_rows": 3, "hidden_directions": 2, "replay_conflicts": [],
                  "senses": {"target_senses": 2, "shown_relations": 7, "d5_01": 1, "d5_02": 4, "kept": 2}}
        body = stage_d5.SPEC.body("Luna", "429", result=result)
        for expected in ("Target Senses: 2, direction relations 7 (D5-01 DROP 1, D5-02 DROP 4, KEEP 2",
                         "Stored Rows Deleted: 3, Directions Hidden: 2", "Refs #13994"):
            self.assertIn(expected, body)
        self.assertNotIn("Closes", body)


if __name__ == "__main__":
    unittest.main()
