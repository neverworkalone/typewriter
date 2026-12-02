# D1 Luna + Skill experiment

This isolated experiment applies the `.agents/skills/d1-refinement/SKILL.md` content from PR #11006 to the first 100 official D1 Sense targets from Shard 002. It uses the same fixed source revision and rendered Sense input recorded for #11004. It does not use or reproduce the earlier experiment's verdicts.

## Run

- Base: `59f4a9996eb649870c33aa22fc34cffa15180dc7`
- Model and effort: `gpt-6-luna`, high
- Session count: 1
- Policy: #10171 §§3.2–3.3, using the D1 rules at the base revision
- Input: `input.txt`; ordered Sense IDs: `target-sense-ids.txt`
- Applied Skill: `applied-skill.md`; full model input: `model-prompt.txt`
- Model output: `judgments.jsonl`

The D1 prompt was rendered with the unchanged War Room templates. The Skill was appended as additional context to that prompt and included in the single model request. The input SHA-256 is `47ee5a31fb9f12ece1fb4f6dc49abfd9185a7e8af8365ead3deddd2282987dd3`.

## Result

- Verdicts: D 61, N 39, H 0; Policy Skip 0.
- D categories: 1=22, 2=10, 3=9, 4=7, 5=12, 11=1.
- The shard's full prepared input has 580 `no_relations` Senses; those were not part of the 100 model judgments.
- The existing D1 apply path deleted 1,401 Relations from `data/relations/relation-002.jsonl`. No other data file changed.
- D1 `verifyDecisions` passed against the relation-only data commit `9174ad88491b81b2f89cb645809be81769c1abb8`: 61 D Senses, 1,401 deleted Relations, 0 latest keys preserved, 1 changed file.
- The full shard has seven chunks. Only chunk 001 was judged and persisted; the checkpoint remains at 1/7 and this PR does not claim a completed D1 shard.

## Execution measurements

The single Codex CLI session used 34,506 input tokens (12,928 cached), 4,010 output tokens (3,513 reasoning) and approximately 75 seconds from CLI launch through completion. The totals include the appended Skill; its separate token cost was not measured.

## Process disclosure

While preparing the fixed input, the coordinating agent opened a baseline artifact named `decision-input.txt` before realizing it contained the previous experiment’s judgment response. That content was not included in this model prompt and was not used to parse the new response, apply deletions, or verify the data. This records the accidental exposure; the new Luna session ran separately on the fixed base and did not have that artifact in its worktree.
