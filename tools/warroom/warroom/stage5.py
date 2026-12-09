"""S5 (#12314, #12318): the last Refinement Stage — Polish of the confirmed `s` Senses that still have a Relation.

S5 is S4 on the same line and engine (`stage4.PolishRule`, the keyed cross-shard Relation-only CLI). For each shown Sense
the model first judges its value (`V <n> Y|N`) and then edits its Relations; only a `Y` Sense may receive a new Add, which
the CLI checks in save, apply, amend and verify. A confirmed `s` Sense without a Relation is `no_relations` and never
shown, so a shard with nothing to show runs no AI session. It starts once S4 and D2 are done and never waits for D3.
"""
from __future__ import annotations

import re

from . import fixcoord, prbody, refine, stage4

RULE = stage4.PolishRule("Stage 5", values=True)


def _gate(kv, shard: str) -> bool:
    """Only the first shard, 001, checks the final completion of S4 and of D2; a later shard follows S5's own sequence."""
    from . import stage_d2   # imported on use: registering S5 must not register the Drop line's Stages before their turn
    final = f"{refine.SHARDS:03d}"
    return shard != "001" or bool(kv.get(stage4.SPEC.ok_key(final)) and kv.get(stage_d2.SPEC.ok_key(final)))


SPEC = refine.register(refine.RefineSpec(
    id="s5", tag="s5", label="Stage 5", role="stage5", short="S5", issue=prbody.S5_ISSUE, cli="scripts/relation/s5-cli.mjs",
    scratch="relation-s5", title=prbody.S5_TITLE, issue_link=prbody.S5_ISSUE_LINK,
    detail_title=re.compile(r"\[S5/([A-Za-z0-9-]+)\] (\d{3})"), search_phrases=('"S5"',),
    chunk_prompt="s5_chunk", fix_prompt="s5_fix", policy_card="s5_policy_card",
    gate=_gate, gate_label="전체 S4·D2",
    rule=RULE,
    fix=fixcoord.FixSpec(prefix="s5", label="Stage 5", response=".warroom-scratch/s5-fix-response.json",
                         amend_input=".warroom-scratch/s5-fix-amend.txt",
                         commit_subject="Apply Stage 5 review amendments", amend_header="amend"),
    cross_shard=True, no_change_complete=True, no_change_summary=prbody.s5_sense_summary,
    refusal_records=True, relations_only=True,
    # No `assignments.stage5`: the stage4 high-capability run profile (the owner sets the concrete model and effort, #12314).
    profile_fallback=stage4.SPEC.role,
    # The CLI keeps its judgments (checkpoint + views) after apply; verify checks every Add against them.
    verify_judgments=True,
    body=prbody.s5_body))
