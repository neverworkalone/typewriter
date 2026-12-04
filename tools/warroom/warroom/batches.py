"""Open-PR shard claims for refinement-line batches.

A data PR occupies the shard whose Relation/Drop files it touches (#927); a formal Polish data PR occupies none (#8784).
"""
from __future__ import annotations

import re


class BatchError(Exception):
    pass


# A shard's cumulative Relation/Drop files (#927): a PR touching them occupies that shard.
_SHARD_FILE = re.compile(r"data/(?:relations/relation|relation-drops/drop)-(\d{3})\.jsonl")


_POLISH_TITLE = re.compile(r"\[Polish\](?:\s|$)")
_POLISH_ISSUE = re.compile(r"\bRefs\s+(?:#|https://github\.com/[\w.-]+/[\w.-]+/issues/)8777(?!\d)")


def is_polish_data_pr(pr: dict) -> bool:
    """A formal Polish data PR (#8784): `[Polish]` title, `Refs #8777` body and only shard Relation/Drop files.

    Polish edits approved data by relation key and is replayed onto newer data, so it never occupies a shard. Any other
    shape (no body, a code/doc file, an unknown file list) keeps the ordinary occupancy rule.
    """
    files = pr.get("files")
    return (bool(_POLISH_TITLE.match(pr.get("title") or "")) and bool(_POLISH_ISSUE.search(pr.get("body") or ""))
            and isinstance(files, list) and bool(files)
            and all(_SHARD_FILE.fullmatch((f or {}).get("path", "")) for f in files))



def pr_stage3_shards(pr: dict) -> set[str]:
    """Shards whose Relation/Drop files an open PR touches (an unknown file list is never "no files").

    A formal Polish data PR occupies none (#8784)."""
    files = pr.get("files")
    if not isinstance(files, list):
        raise BatchError(f"열린 PR #{pr.get('number')}의 파일 목록을 알 수 없어 중복 점유를 배제할 수 없습니다")
    if is_polish_data_pr(pr):
        return set()
    return {m.group(1) for f in files if (m := _SHARD_FILE.fullmatch((f or {}).get("path", "")))}


_RELATION_FILE = re.compile(r"data/relations/relation-(\d{3})\.jsonl")


def relation_only_line(pr: dict):
    """(line method, shard) of a well-formed Relation-only refinement Stage PR (S4, D1, ...): its title and Issue link
    match a registered Relation-only Stage and it changes only Relation files. None for any other PR. The title is
    checked first, so other PRs' file lists are not fetched for this."""
    from . import refine
    for spec in refine.stages():
        if not spec.relations_only:
            continue
        shard = refine.ops_for(spec).shard_pr(pr)
        if shard is None:
            continue
        files = pr.get("files")
        if isinstance(files, list) and files and all(_RELATION_FILE.fullmatch((f or {}).get("path", "")) for f in files):
            return spec.method, shard
    return None


def pr_line_shards(pr: dict, method: str) -> set[str]:
    """Shards an open PR occupies for the refinement line `method` (#10171).

    A well-formed Relation-only Stage PR of **another** line occupies none: the Refinement and Drop lines edit by
    relation key and meet in replay. A PR of **this** line keeps its file claims and also claims its title shard, so a
    line never re-selects a shard whose production PR is still open, even without a local batch. Every other PR keeps
    the shard file rule; an unknown file list is never "no files"."""
    line = relation_only_line(pr)
    if line is not None and line[0] != method:
        return set()
    shards = pr_stage3_shards(pr)
    return shards | {line[1]} if line is not None else shards


def pr_claims(b, pr: dict) -> list:
    """What an open PR claims, in the shape `expected_claim(b)` uses: refinement line shard keys."""
    from .store import REFINE_METHODS
    if b["method"] in REFINE_METHODS:
        return [(b["method"], s) for s in sorted(pr_line_shards(pr, b["method"]))]
    return [(b["method"], s) for s in sorted(pr_stage3_shards(pr))]


def expected_claim(b) -> tuple:
    return (b["method"], b["shard"])
