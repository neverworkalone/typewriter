"""Refinement PR title and body contract (#2838). Pure functions: every number is an argument measured elsewhere.

A statistic that could not be measured is `None` and is printed as 미측정, never as 0 or a guess.
"""
from __future__ import annotations

import re

S4_ISSUE = 9929   # the Stage 4 standing production Issue (#9928 implements it)
S4_TITLE = re.compile(r"^\[S4/[^\]/\s]+\] (\d{3})$")
S4_ISSUE_LINK = re.compile(rf"(?:#{S4_ISSUE}|issues/{S4_ISSUE})(?!\d)")
D1_ISSUE = 10171   # the D1 standing production Issue: whole Drop of confirmed Skip Senses
D1_TITLE = re.compile(r"^\[D1/[^\]/\s]+\] (\d{3})$")
D1_ISSUE_LINK = re.compile(rf"(?:#{D1_ISSUE}|issues/{D1_ISSUE})(?!\d)")
D2_ISSUE = 11941   # the D2 standing production Issue: the added whole Drop of confirmed Skip Senses
D2_TITLE = re.compile(r"^\[D2/[^\]/\s]+\] (\d{3})$")
D2_ISSUE_LINK = re.compile(rf"(?:#{D2_ISSUE}|issues/{D2_ISSUE})(?!\d)")
D3_ISSUE = 12313   # the D3 standing production Issue: the whole Drop of confirmed Policy Senses
D3_TITLE = re.compile(r"^\[D3/[^\]/\s]+\] (\d{3})$")
D3_ISSUE_LINK = re.compile(rf"(?:#{D3_ISSUE}|issues/{D3_ISSUE})(?!\d)")
D4_ISSUE = 13329   # the D4 standing execution directive: Link Repair of the shard's own text-only Relations
D4_TITLE = re.compile(r"^\[D4/[^\]/\s]+\] (\d{3})$")
D4_ISSUE_LINK = re.compile(rf"(?:#{D4_ISSUE}|issues/{D4_ISSUE})(?!\d)")
D5_ISSUE = 13994   # the D5 standing execution directive: same-root related words
D5_TITLE = re.compile(r"^\[D5/[^\]/\s]+\] (\d{3})$")
D5_ISSUE_LINK = re.compile(rf"(?:#{D5_ISSUE}|issues/{D5_ISSUE})(?!\d)")
S5_ISSUE = 12314   # the S5 standing production Issue: final Polish of confirmed Skip Senses with a value judgment
S5_TITLE = re.compile(r"^\[S5/[^\]/\s]+\] (\d{3})$")
S5_ISSUE_LINK = re.compile(rf"(?:#{S5_ISSUE}|issues/{S5_ISSUE})(?!\d)")


def _count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _n(value) -> str:
    return "미측정" if value is None else str(value)


def run_cost(runs) -> str | None:
    """Sum total input + output tokens and wall time of recorded runs, only if every run was measured; otherwise None (never a partial sum)."""
    rows = list(runs)
    if not rows:
        return None
    tokens = 0
    seconds = 0.0
    for row in rows:
        # input_tokens already includes cached/cache-write input (usage.py), so cache fields are never added again.
        if row["input_tokens"] is None or row["output_tokens"] is None or row["ended_at"] is None:
            return None
        tokens += row["input_tokens"] + row["output_tokens"]
        seconds += max(0.0, row["ended_at"] - row["started_at"])
    return f"{tokens} tokens / {round(seconds / 60)} min"


def stage4_sense_summary(result: dict) -> str:
    selection = result.get("selection") if isinstance(result.get("selection"), dict) else {}
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    return (f"Senses: {_n(_count(senses.get('total')))} "
            f"(input p {_n(_count(selection.get('p')))}, s {_n(_count(selection.get('s')))}, "
            f"e {_n(_count(selection.get('e')))}; Polish {_n(_count(senses.get('polished')))}, "
            f"Policy Skip {_n(_count(senses.get('policy_skipped')))})")


def stage4_body(model: str, shard: str, *, result: dict, cost: str | None = None) -> str:
    """The Stage 4 PR body from the persisted apply result (#9928); missing members stay unmeasured."""
    decisions = result.get("decisions") if isinstance(result.get("decisions"), dict) else {}
    done, total = _count(result.get("chunks_done")), _count(result.get("chunks_total"))
    shards = result.get("affected_shards") if isinstance(result.get("affected_shards"), list) else None
    conflicts = result.get("conflicts")
    lines = [
        "- Method: S4",
        f"- Model: {model}",
        f"- Shard: {shard}",
        "- Scope: Preselected p Senses (Add / Drop / Set / Rebind)",
        f"- Completed Chunks: {'미측정' if done is None or total is None else f'{done}/{total}'}",
        f"- {stage4_sense_summary(result)}",
        f"- Decisions: Add {_n(_count(decisions.get('add')))}, Drop {_n(_count(decisions.get('drop')))}, "
        f"Set {_n(_count(decisions.get('set')))}, Rebind {_n(_count(decisions.get('rebind')))}",
        f"- Spaced Text-only Drops (CLI): {_n(_count(result.get('forced_text_drops')))}",
        f"- Key Conflicts Resolved: {_n(len(conflicts) if isinstance(conflicts, list) else None)}",
        f"- Affected Shards: {', '.join(shards) if shards else '미측정'}",
        "- Edit Apply: PASS",
        "- Affected Shard Relation Verify: PASS",
    ]
    if cost:
        lines.append(f"- Token Cost / Duration: {cost}")
    return "\n".join(lines + ["", f"Refs #{S4_ISSUE}"]) + "\n"


def d1_sense_summary(result: dict) -> str:
    """The D1 judgment counts of an apply result (#10171): judged `s` Senses and their verdicts."""
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    return (f"Skip Senses: {_n(_count(senses.get('skip_senses')))} (judged {_n(_count(senses.get('judged')))}, "
            f"no Relation {_n(_count(senses.get('no_relations')))}; D {_n(_count(senses.get('dropped')))}, "
            f"N {_n(_count(senses.get('not_target')))}, H {_n(_count(senses.get('held')))}, "
            f"Policy Skip {_n(_count(senses.get('policy_skipped')))})")


def d1_body(model: str, shard: str, *, result: dict, cost: str | None = None) -> str:
    """The D1 PR body from the persisted apply result (#10171 §5); missing members stay unmeasured."""
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    categories = senses.get("by_category") if isinstance(senses.get("by_category"), dict) else None
    done, total = _count(result.get("chunks_done")), _count(result.get("chunks_total"))
    files = result.get("changed_files") if isinstance(result.get("changed_files"), list) else None
    shards = sorted({m.group(1) for path in files or [] if (m := re.search(r"relation-(\d{3})\.jsonl$", str(path)))})
    lines = [
        "- Method: D1",
        f"- Model: {model}",
        f"- Shard: {shard}",
        "- Scope: Confirmed s Senses, whole Drop by the #10171 categories (own Relation file only)",
        f"- Completed Chunks: {'미측정' if done is None or total is None else f'{done}/{total}'}",
        f"- {d1_sense_summary(result)}",
        f"- D by Category: {', '.join(f'{k}: {v}' for k, v in categories.items()) if categories else '없음' if categories == {} else '미측정'}",
        f"- Removed Relations: {_n(_count(result.get('removed_relations')))}",
        f"- Changed Files: {_n(len(files) if files is not None else None)} ({len(shards)} shards)",
        "- Edit Apply: PASS",
        "- D1 Deletion Verify: PASS",
    ]
    if cost:
        lines.append(f"- Token Cost / Duration: {cost}")
    return "\n".join(lines + ["", f"Refs #{D1_ISSUE}"]) + "\n"


def _drop_sense_summary(result: dict, noun: str) -> str:
    """The counts of a whole-Drop apply result with a Mechanical Drop (D2 #11941 §5): Mechanical Drops are
    counted apart from the model's verdicts. `noun` names the confirmed Senses the Stage judges (the CLI's
    `skip_senses` member holds their count, whichever value the Stage selects)."""
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    return (f"{noun} Senses: {_n(_count(senses.get('skip_senses')))} (no Relation {_n(_count(senses.get('no_relations')))}, "
            f"Mechanical D {_n(_count(senses.get('mechanical')))}, judged {_n(_count(senses.get('judged')))}: "
            f"D {_n(_count(senses.get('dropped')))}, N {_n(_count(senses.get('not_target')))}, "
            f"H {_n(_count(senses.get('held')))}, Policy Skip {_n(_count(senses.get('policy_skipped')))})")


def _drop_body(label: str, scope: str, summary: str, issue: int, model: str, shard: str, *, result: dict,
               cost: str | None = None) -> str:
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    categories = senses.get("by_category") if isinstance(senses.get("by_category"), dict) else None
    done, total = _count(result.get("chunks_done")), _count(result.get("chunks_total"))
    files = result.get("changed_files") if isinstance(result.get("changed_files"), list) else None
    lines = [
        f"- Method: {label}",
        f"- Model: {model}",
        f"- Shard: {shard}",
        f"- Scope: {scope}",
        f"- Completed Chunks: {'미측정' if done is None or total is None else f'{done}/{total}'}",
        f"- {summary}",
        f"- AI D by Category: {', '.join(f'{k}: {v}' for k, v in categories.items()) if categories else '없음' if categories == {} else '미측정'}",
        f"- Removed Relations: {_n(_count(result.get('removed_relations')))}",
        f"- Changed Files: {_n(len(files) if files is not None else None)}",
        "- Edit Apply: PASS",
        f"- {label} Deletion Verify: PASS",
    ]
    if cost:
        lines.append(f"- Token Cost / Duration: {cost}")
    return "\n".join(lines + ["", f"Refs #{issue}"]) + "\n"


def d2_sense_summary(result: dict) -> str:
    return _drop_sense_summary(result, "Skip")


def d2_body(model: str, shard: str, *, result: dict, cost: str | None = None) -> str:
    """The D2 PR body from the persisted apply result (#11941 §5); missing members stay unmeasured."""
    return _drop_body("D2", "Confirmed s Senses, Mechanical Drop and the #11941 categories (own Relation file only)",
                      d2_sense_summary(result), D2_ISSUE, model, shard, result=result, cost=cost)


def d3_sense_summary(result: dict) -> str:
    """The counts of a deterministic D3 apply result (#12313 §5, #12401): confirmed p Senses, those without an own-file
    Relation, spaced text-only drops and deterministic-category whole Drops, counted apart."""
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    return (f"Policy Senses: {_n(_count(senses.get('policy_senses')))} (no Relation {_n(_count(senses.get('no_relations')))}; "
            f"spaced text-only drops {_n(_count(senses.get('forced_text_drops')))}, "
            f"whole Drop Senses {_n(_count(senses.get('whole_drop_senses')))})")


def d3_body(model: str, shard: str, *, result: dict, cost: str | None = None) -> str:
    """The D3 PR body from the persisted apply result (#12313 §5, #12401): every count is deterministic and the model use
    is none (AI tokens 0); missing members stay unmeasured."""
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    categories = senses.get("by_category") if isinstance(senses.get("by_category"), dict) else None
    files = result.get("changed_files") if isinstance(result.get("changed_files"), list) else None
    lines = [
        "- Method: D3 (mechanical, no AI)",
        f"- Model: {model}",
        f"- Shard: {shard}",
        "- Scope: Confirmed p Senses — spaced text-only Relations and deterministic-category whole Drops (own Relation file only)",
        f"- {d3_sense_summary(result)}",
        f"- Whole Drop by Category: {', '.join(f'{k}: {v}' for k, v in categories.items()) if categories else '없음' if categories == {} else '미측정'}",
        f"- Removed Relations: {_n(_count(result.get('removed_relations')))}",
        f"- Changed Files: {_n(len(files) if files is not None else None)}",
        f"- AI Tokens: {_n(_count(senses.get('ai_tokens')))}",
        "- Edit Apply: PASS",
        "- D3 Deletion Verify: PASS",
    ]
    if cost:
        lines.append(f"- Duration: {cost}")
    return "\n".join(lines + ["", f"Refs #{D3_ISSUE}"]) + "\n"


def run_usage(runs) -> str | None:
    """Input / cached / output / reasoning tokens and wall time of the recorded runs (#13330), only if every run was
    measured; otherwise None (never a partial sum). Input already includes cached input (usage.py)."""
    rows = list(runs)
    if not rows:
        return None
    total = {"input": 0, "cached": 0, "output": 0, "reasoning": 0}
    seconds = 0.0
    for row in rows:
        if row["input_tokens"] is None or row["output_tokens"] is None or row["ended_at"] is None:
            return None
        total["input"] += row["input_tokens"]
        total["output"] += row["output_tokens"]
        for name, column in (("cached", "cached_input_tokens"), ("reasoning", "reasoning_output_tokens")):
            value = row[column]
            if value is None:
                return None
            total[name] += value
        seconds += max(0.0, row["ended_at"] - row["started_at"])
    return (f"Input {total['input']}, Cached {total['cached']}, Output {total['output']}, Reasoning {total['reasoning']} "
            f"tokens / {round(seconds / 60)} min")


def d4_summary(result: dict) -> str:
    """The D4 counts of an apply result (#13329 §7): every own-file text-only row once, by its fate."""
    s = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    c = lambda name: _n(_count(s.get(name)))
    blocked = [s.get(name) for name in ("blocked_spacing", "blocked_excluded", "blocked_action")]
    kept = (_count(s.get("kept")) + sum(blocked)) if _count(s.get("kept")) is not None and all(
        _count(value) is not None for value in blocked) else None
    return (f"Text-only rows: {c('text_only')} (spaced DROP {c('spaced')}, mis-joined DROP {c('joined')}; "
            f"links direct {c('linked_direct')}, search form {c('linked_search')}, AI-restored {c('linked_restored')}; "
            f"self-reference DROP {c('self')}, duplicate DROP {c('duplicate')}; KEEP {_n(kept)} "
            f"(model {c('kept')}, blocked spacing {c('blocked_spacing')}, excluded {c('blocked_excluded')}, "
            f"action POS {c('blocked_action')}); Policy Skip {c('policy_skipped')}; incomplete "
            f"{_n(_count(s.get('withdrawn')) + _count(s.get('unjudged')) if _count(s.get('withdrawn')) is not None and _count(s.get('unjudged')) is not None else None)})")


def d4_body(model: str, shard: str, *, result: dict, cost: str | None = None) -> str:
    """The D4 PR body from the persisted apply result (#13329 §7); missing members stay unmeasured. A D4 PR refers to the
    standing directive and never closes it."""
    done, total = _count(result.get("chunks_done")), _count(result.get("chunks_total"))
    files = result.get("changed_files") if isinstance(result.get("changed_files"), list) else None
    lines = [
        "- Method: D4 Link Repair",
        f"- Model: {model}",
        f"- Shard: {shard}",
        "- Scope: Approved text-only Relations of this shard's own Relation file (DROP or text -> ID Link only)",
        f"- Completed Chunks: {'미측정' if done is None or total is None else f'{done}/{total}'}",
        f"- {d4_summary(result)}",
        f"- Removed Relations: {_n(_count(result.get('removed_relations')))}, Added ID Links: {_n(_count(result.get('added_relations')))}",
        f"- Changed Files: {_n(len(files) if files is not None else None)}",
        "- Edit Apply: PASS",
        "- D4 Plan Verify: PASS",
        f"- AI Tokens / Duration: {cost or '미측정'}",
    ]
    return "\n".join(lines + ["", f"Refs #{D4_ISSUE}"]) + "\n"


def d5_summary(result: dict) -> str:
    """The D5 counts of an apply result (#13998): Senses and shown direction relations by verdict."""
    s = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    c = lambda name: _n(_count(s.get(name)))
    return (f"Target Senses: {c('target_senses')}, direction relations {c('shown_relations')} "
            f"(D5-01 DROP {c('d5_01')}, D5-02 DROP {c('d5_02')}, KEEP {c('kept')}; "
            f"all-KEEP Senses {c('not_target')}, Policy Skip {c('policy_skipped')})")


def d5_body(model: str, shard: str, *, result: dict, cost: str | None = None) -> str:
    """The D5 PR body from the persisted apply result (#13998); missing members stay unmeasured. A D5 PR refers to the
    standing directive and never closes it."""
    done, total = _count(result.get("chunks_done")), _count(result.get("chunks_total"))
    listed = lambda name: len(result[name]) if isinstance(result.get(name), list) else None
    lines = [
        "- Method: D5 same-root related words",
        f"- Model: {model}",
        f"- Shard: {shard}",
        "- Scope: every approved direction relation of this shard's Senses (DROP or one-way hiding only)",
        f"- Completed Chunks: {'미측정' if done is None or total is None else f'{done}/{total}'}",
        f"- Incomplete Chunks: {_n(None if done is None or total is None else total - done)}",
        f"- {d5_summary(result)}",
        f"- Stored Rows Deleted: {_n(_count(result.get('deleted_rows')))}, "
        f"Directions Hidden: {_n(_count(result.get('hidden_directions')))}, "
        f"Already Applied (no change): {_n(_count(result.get('unchanged')))}",
        f"- Possible Lost Representatives (not restored): {_n(_count(result.get('lost_representative_suspects')))}",
        f"- Latest Approved Keys Kept (replay conflicts): {_n(listed('replay_conflicts'))}",
        f"- Changed Files: {_n(listed('changed_files'))}",
        "- Edit Apply: PASS",
        "- D5 Judgment Verify: PASS",
        f"- AI Tokens / Duration: {cost or '미측정'}",
    ]
    return "\n".join(lines + ["", f"Refs #{D5_ISSUE}"]) + "\n"


def s5_sense_summary(result: dict) -> str:
    """The S5 counts of an apply result (#12314 §5): confirmed p/s/e, surviving targets, s without a Relation and the
    value judgments."""
    selection = result.get("selection") if isinstance(result.get("selection"), dict) else {}
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    value = senses.get("value") if isinstance(senses.get("value"), dict) else {}
    return (f"Senses: {_n(_count(senses.get('total')))} (input p {_n(_count(selection.get('p')))}, "
            f"s {_n(_count(selection.get('s')))}, e {_n(_count(selection.get('e')))}; "
            f"targets {_n(_count(senses.get('targets')))}, no Relation {_n(_count(senses.get('no_relations')))}; "
            f"value Y {_n(_count(value.get('yes')))}, N {_n(_count(value.get('no')))}; "
            f"Policy Skip {_n(_count(senses.get('policy_skipped')))})")


def s5_body(model: str, shard: str, *, result: dict, cost: str | None = None) -> str:
    """The S5 PR body from the persisted apply result (#12314 §5); missing members stay unmeasured."""
    decisions = result.get("decisions") if isinstance(result.get("decisions"), dict) else {}
    done, total = _count(result.get("chunks_done")), _count(result.get("chunks_total"))
    shards = result.get("affected_shards") if isinstance(result.get("affected_shards"), list) else None
    conflicts = result.get("conflicts")
    lines = [
        "- Method: S5",
        f"- Model: {model}",
        f"- Shard: {shard}",
        "- Scope: Confirmed s Senses with a Relation (value judgment, then Add / Drop / Set / Rebind)",
        f"- Completed Chunks: {'미측정' if done is None or total is None else f'{done}/{total}'}",
        f"- {s5_sense_summary(result)}",
        f"- Decisions: Add {_n(_count(decisions.get('add')))}, Drop {_n(_count(decisions.get('drop')))}, "
        f"Set {_n(_count(decisions.get('set')))}, Rebind {_n(_count(decisions.get('rebind')))}",
        f"- Spaced Text-only Drops (CLI): {_n(_count(result.get('forced_text_drops')))}",
        f"- Key Conflicts Resolved: {_n(len(conflicts) if isinstance(conflicts, list) else None)}",
        f"- Affected Shards: {', '.join(shards) if shards else '미측정'}",
        "- Edit Apply: PASS",
        "- Affected Shard Relation Verify: PASS",
        "- Add Authority Verify: PASS",
    ]
    if cost:
        lines.append(f"- Token Cost / Duration: {cost}")
    return "\n".join(lines + ["", f"Refs #{S5_ISSUE}"]) + "\n"
