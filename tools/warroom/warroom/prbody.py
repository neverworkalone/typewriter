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


def d2_sense_summary(result: dict) -> str:
    """The D2 counts of an apply result (#11941 §5): Mechanical Drops are counted apart from the model's verdicts."""
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    return (f"Skip Senses: {_n(_count(senses.get('skip_senses')))} (no Relation {_n(_count(senses.get('no_relations')))}, "
            f"Mechanical D {_n(_count(senses.get('mechanical')))}, judged {_n(_count(senses.get('judged')))}: "
            f"D {_n(_count(senses.get('dropped')))}, N {_n(_count(senses.get('not_target')))}, "
            f"H {_n(_count(senses.get('held')))}, Policy Skip {_n(_count(senses.get('policy_skipped')))})")


def d2_body(model: str, shard: str, *, result: dict, cost: str | None = None) -> str:
    """The D2 PR body from the persisted apply result (#11941 §5); missing members stay unmeasured."""
    senses = result.get("senses") if isinstance(result.get("senses"), dict) else {}
    categories = senses.get("by_category") if isinstance(senses.get("by_category"), dict) else None
    done, total = _count(result.get("chunks_done")), _count(result.get("chunks_total"))
    files = result.get("changed_files") if isinstance(result.get("changed_files"), list) else None
    lines = [
        "- Method: D2",
        f"- Model: {model}",
        f"- Shard: {shard}",
        "- Scope: Confirmed s Senses, Mechanical Drop and the #11941 categories (own Relation file only)",
        f"- Completed Chunks: {'미측정' if done is None or total is None else f'{done}/{total}'}",
        f"- {d2_sense_summary(result)}",
        f"- AI D by Category: {', '.join(f'{k}: {v}' for k, v in categories.items()) if categories else '없음' if categories == {} else '미측정'}",
        f"- Removed Relations: {_n(_count(result.get('removed_relations')))}",
        f"- Changed Files: {_n(len(files) if files is not None else None)}",
        "- Edit Apply: PASS",
        "- D2 Deletion Verify: PASS",
    ]
    if cost:
        lines.append(f"- Token Cost / Duration: {cost}")
    return "\n".join(lines + ["", f"Refs #{D2_ISSUE}"]) + "\n"
