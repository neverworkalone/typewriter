"""D1 (#10171): whole Drop of confirmed Skip Senses — the first Stage of the Drop line, its spec and its answer rule.

D1 runs on the Drop line (`DROP_METHOD`), the refinement engine's second line beside Refinement: the same parallel
chunk engine, finalize, Review FIXING Coordinator and replay, one shard and one PR at a time on its own line. Its CLI
(`scripts/relation/d1-cli.mjs`) shows each confirmed `s` Sense's headword, POS and gloss only; the model gives every
shown Sense one verdict (`D <n> <1-11>`, `N <n...>`, `H <n...>`) and the CLI drops every Relation of the shard's own
Relation file touching a `D` Sense (#10330) through the Relation-only Polish write path. The answer rule is the shared
`drop_rule.DropRule`.
"""
from __future__ import annotations

import re

from . import fixcoord, prbody, refine
from .drop_rule import DropRule
from .store import DROP_METHOD

RULE = DropRule("D1", r"[1-9]|1[01]")
salvages, _LINE = RULE.salvages, RULE._LINE
correctable_rejection, decision_text = RULE.correctable_rejection, RULE.decision_text
decision_context, validate_prompt_view = RULE.decision_context, RULE.validate_prompt_view
normalize_decisions = RULE.normalize_decisions


def _gate(kv, shard: str) -> bool:
    """D1 never waits for Stage 4 (#10517). Only the first new D1 shard, 001, checks that every shard's Stage 3 is
    complete; `RefineOps.choose` reaches a later shard only as the successor of the latest D1 production PR or of its
    contiguous official no-change completions, so 002 onward reads no Stage 3 or Stage 4 completion."""
    return refine.first_shard_gate(kv, shard)


SPEC = refine.register(refine.RefineSpec(
    id="d1", tag="d1", label="D1", role="d1", short="D1", issue=prbody.D1_ISSUE, cli="scripts/relation/d1-cli.mjs",
    scratch="relation-d1", title=prbody.D1_TITLE, issue_link=prbody.D1_ISSUE_LINK,
    detail_title=re.compile(r"\[D1/([A-Za-z0-9-]+)\] (\d{3})"), search_phrases=('"D1"',),
    chunk_prompt="d1_chunk", fix_prompt="d1_fix", policy_card="d1_policy_card",
    gate=_gate, gate_label="전체 Stage 3",
    rule=RULE,
    fix=fixcoord.FixSpec(prefix="d1", label="D1", response=".warroom-scratch/d1-fix-response.json",
                         amend_input=".warroom-scratch/d1-fix-amend.txt",
                         commit_subject="Apply D1 review amendments", amend_header="amend"),
    cross_shard=False, no_change_complete=True, no_change_summary=prbody.d1_sense_summary,
    refusal_records=True, relations_only=True,
    method=DROP_METHOD, verify_judgments=True, replay_drops_only=True, body=prbody.d1_body, headerless_partial=True,
    extra_prompts=("whole_drop_card",), partial_note="D는 `D <Sense 번호> <범주 번호 1-11>` 순서로 Sense마다 한 줄이다. "))
