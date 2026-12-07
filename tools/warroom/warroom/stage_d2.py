"""D2 (#11941, #11943): the second Stage of the Drop line — the added whole Drop of confirmed Skip Senses.

D2 is D1 on the same line and engine. Its CLI (`scripts/relation/d2-cli.mjs`) drops the confirmed `s` Senses of a
multi-word lemma by rule (Mechanical Drop, never shown to the model) and judges the rest with the 11 D1 categories and
`A1`-`A8`; a shard with nothing to show runs no AI session. It starts once D1 is done: only its first shard reads D1's
final completion, later shards follow D2's own sequence (`RefineOps.choose`).
"""
from __future__ import annotations

import re

from . import fixcoord, prbody, refine, stage_d1
from .drop_rule import DropRule
from .store import DROP_METHOD

RULE = DropRule("D2", r"[1-9]|1[01]|A[1-8]")


def _gate(kv, shard: str) -> bool:
    return shard != "001" or bool(kv.get(stage_d1.SPEC.ok_key(f"{refine.SHARDS:03d}")))


SPEC = refine.register(refine.RefineSpec(
    id="d2", tag="d2", label="D2", role="d2", short="D2", issue=prbody.D2_ISSUE, cli="scripts/relation/d2-cli.mjs",
    scratch="relation-d2", title=prbody.D2_TITLE, issue_link=prbody.D2_ISSUE_LINK,
    detail_title=re.compile(r"\[D2/([A-Za-z0-9-]+)\] (\d{3})"), search_phrases=('"D2"',),
    chunk_prompt="d2_chunk", fix_prompt="d2_fix", policy_card="d2_policy_card",
    gate=_gate, gate_label="전체 D1",
    rule=RULE,
    fix=fixcoord.FixSpec(prefix="d2", label="D2", response=".warroom-scratch/d2-fix-response.json",
                         amend_input=".warroom-scratch/d2-fix-amend.txt",
                         commit_subject="Apply D2 review amendments", amend_header="amend"),
    cross_shard=False, no_change_complete=True, no_change_summary=prbody.d2_sense_summary,
    refusal_records=True, relations_only=True,
    profile_fallback=stage_d1.SPEC.role,
    method=DROP_METHOD, verify_judgments=True, replay_drops_only=True, body=prbody.d2_body, headerless_partial=True,
    partial_note="D는 `D <Sense 번호> <범주 1-11 또는 A1-A8>` 순서로 Sense마다 한 줄이다. "))
