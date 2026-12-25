"""D5 (#13998, #13994): the fifth Stage of the Drop line — same-root related words of each search Sense.

D5 starts once D4 is done (shard 001 reads `d4_ok_428`; a later shard is the successor of D5's own). Its CLI
(`scripts/relation/d5-cli.mjs`) shows every approved direction relation of the shard's Senses, from its own file and
from every other shard's, and applies the model's verdicts: D5-01 deletes the link, D5-02 hides only the judged search
direction. It covers shards 001..430 and may change any shard's Relation file. Its run profile is D1's unless
`assignments.d5` names one.
"""
from __future__ import annotations

import re

from . import fixcoord, prbody, refine, stage_d1, stage_d4
from .d5_rule import D5Rule
from .store import DROP_METHOD

RULE = D5Rule("D5")


def _gate(kv, shard: str) -> bool:
    """All of D4 before the first D5 shard."""
    return shard != "001" or bool(kv.get(stage_d4.SPEC.ok_key(stage_d4.SPEC.final_shard)))


SPEC = refine.register(refine.RefineSpec(
    id="d5", tag="d5", label="D5", role="d5", short="D5", issue=prbody.D5_ISSUE, cli="scripts/relation/d5-cli.mjs",
    scratch="relation-d5", title=prbody.D5_TITLE, issue_link=prbody.D5_ISSUE_LINK,
    detail_title=re.compile(r"\[D5/([A-Za-z0-9-]+)\] (\d{3})"), search_phrases=('"D5"',),
    chunk_prompt="d5_chunk", fix_prompt="d5_fix", policy_card="d5_policy_card",
    gate=_gate, gate_label="전체 D4",
    rule=RULE,
    fix=fixcoord.FixSpec(prefix="d5", label="D5", response=".warroom-scratch/d5-fix-response.json",
                         amend_input=".warroom-scratch/d5-fix-amend.txt",
                         commit_subject="Apply D5 review amendments", amend_header="amend"),
    cross_shard=True, no_change_complete=True, no_change_summary=prbody.d5_summary,
    refusal_records=True, relations_only=True, shards=430, fix_embeds_card=True,
    # No `assignments.d5`: D1's model, effort, permission profile and fast mode; `assignments.d5` overrides it.
    profile_fallback=stage_d1.SPEC.role,
    method=DROP_METHOD, verify_judgments=True, replay_drops_only=False, body=prbody.d5_body, headerless_partial=True,
    cost_report=prbody.run_usage,
    partial_note="D는 `D <관계 번호> <D5-01|D5-02>`, N은 Sense 번호 목록이며 Sense마다 D 줄들 또는 N 중 하나다. "))
