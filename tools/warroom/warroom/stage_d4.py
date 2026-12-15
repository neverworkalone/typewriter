"""D4 (#13329, #13330): the fourth Stage of the Drop line — Link Repair of the shard's own text-only Relations.

D4 starts once D3 is done (the Drop line runs its Stages in order) and follows S5 shard by shard: it reads only the shard
S5 has completed (`s5_ok_SSS`, a merged-and-verified PR or an official no-change completion) and waits, without stopping
the line, while S5 has not reached it (`gate_waits`). Its CLI (`scripts/relation/d4-cli.mjs`) drops spaced texts itself,
shows every other own-file text-only row with its official lookup candidates, and turns the model's verdicts (`L` bind,
`X` mis-joined drop, `K` keep) into drops and text -> ID conversions of `relation-SSS.jsonl` only. Its run profile is D1's
unless `assignments.d4` names one. A replay keeps every conversion atomic (`relation-delta.mjs`), so S5 and D4 run beside
each other without restoring, duplicating or losing either side's change.
"""
from __future__ import annotations

import re

from . import fixcoord, prbody, refine, stage5, stage_d1
from .link_rule import LinkRule
from .store import DROP_METHOD

RULE = LinkRule("D4")


def _gate(kv, shard: str) -> bool:
    """The same shard's S5 is complete; D4 never waits for all of S5."""
    return bool(kv.get(stage5.SPEC.ok_key(shard)))


SPEC = refine.register(refine.RefineSpec(
    id="d4", tag="d4", label="D4", role="d4", short="D4", issue=prbody.D4_ISSUE, cli="scripts/relation/d4-cli.mjs",
    scratch="relation-d4", title=prbody.D4_TITLE, issue_link=prbody.D4_ISSUE_LINK,
    detail_title=re.compile(r"\[D4/([A-Za-z0-9-]+)\] (\d{3})"), search_phrases=('"D4"',),
    chunk_prompt="d4_chunk", fix_prompt="d4_fix", policy_card="d4_policy_card",
    gate=_gate, gate_label="같은 샤드 S5", gate_waits=True,
    rule=RULE,
    fix=fixcoord.FixSpec(prefix="d4", label="D4", response=".warroom-scratch/d4-fix-response.json",
                         amend_input=".warroom-scratch/d4-fix-amend.txt",
                         commit_subject="Apply D4 review amendments", amend_header="amend"),
    cross_shard=False, no_change_complete=True, no_change_summary=prbody.d4_summary,
    refusal_records=True, relations_only=True,
    # No `assignments.d4`: D1's model, effort, permission profile and fast mode (#13330); `assignments.d4` overrides it.
    profile_fallback=stage_d1.SPEC.role,
    # A conversion adds an ID Link, so D4 replays as a Relation-only Stage, not `--drops-only` (#13330).
    method=DROP_METHOD, verify_judgments=True, replay_drops_only=False, body=prbody.d4_body, headerless_partial=True,
    cost_report=prbody.run_usage,   # Input / Cached / Output / Reasoning tokens and time (#13329 §7)
    partial_note="L은 `L <행 번호> <sense_id> [<복원형>]`, X·K는 행 번호 목록이며 행마다 정확히 한 번이다. "))
