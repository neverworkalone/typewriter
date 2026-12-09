"""D3 (#12313, #12318): the third Stage of the Drop line — the whole Drop of confirmed Policy Senses.

D3 is D2 on the same line and engine; only the target differs. Its CLI (`scripts/relation/d3-cli.mjs`) is the D2 Drop rule
with the confirmed `p` Senses: a multi-word lemma is a Mechanical Drop, the model judges the rest by the 11 + 8 D2
categories (verbs and adjectives only 9 and 11). It starts once D2 is done and never waits for S4: only its first shard
reads D2's final completion, later shards follow D3's own sequence (`RefineOps.choose`).
"""
from __future__ import annotations

import re

from . import fixcoord, prbody, refine, stage_d1, stage_d2
from .drop_rule import DropRule
from .store import DROP_METHOD

RULE = DropRule("D3", r"[1-9]|1[01]|A[1-8]")


def _gate(kv, shard: str) -> bool:
    return shard != "001" or bool(kv.get(stage_d2.SPEC.ok_key(f"{refine.SHARDS:03d}")))


SPEC = refine.register(refine.RefineSpec(
    id="d3", tag="d3", label="D3", role="d3", short="D3", issue=prbody.D3_ISSUE, cli="scripts/relation/d3-cli.mjs",
    scratch="relation-d3", title=prbody.D3_TITLE, issue_link=prbody.D3_ISSUE_LINK,
    detail_title=re.compile(r"\[D3/([A-Za-z0-9-]+)\] (\d{3})"), search_phrases=('"D3"',),
    chunk_prompt="d3_chunk", fix_prompt="d3_fix", policy_card="d3_policy_card",
    gate=_gate, gate_label="전체 D2",
    rule=RULE,
    fix=fixcoord.FixSpec(prefix="d3", label="D3", response=".warroom-scratch/d3-fix-response.json",
                         amend_input=".warroom-scratch/d3-fix-amend.txt",
                         commit_subject="Apply D3 review amendments", amend_header="amend"),
    cross_shard=False, no_change_complete=True, no_change_summary=prbody.d3_sense_summary,
    refusal_records=True, relations_only=True,
    # No `assignments.d3`: the d1 low-cost run profile (the owner sets the concrete model and effort, #12313).
    profile_fallback=stage_d1.SPEC.role,
    method=DROP_METHOD, verify_judgments=True, replay_drops_only=True, body=prbody.d3_body, headerless_partial=True,
    partial_note="D는 `D <Sense 번호> <범주 1-11 또는 A1-A8>` 순서로 Sense마다 한 줄이다. "))
