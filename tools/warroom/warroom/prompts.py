"""Method prompt files: `tools/warroom/prompts/*.md` with `{{name}}` placeholders.

Fail closed: a missing/empty/unreadable file, a placeholder this template does not allow, or one the
caller did not fill raises PromptError, and the Supervisor starts no AI process (no hardcoded fallback).
Values are substituted in one pass, so a value that itself contains `{{x}}` (e.g. a review body) is data.
"""
from __future__ import annotations

import re
from pathlib import Path

from .config import RootError, operating_root

PROMPT_DIR = Path(__file__).resolve().parent.parent / "prompts"   # the importing checkout: used only when no operating root is set


def prompt_dir() -> Path:
    """Default prompt directory: the operating root's `tools/warroom/prompts` (#3378), never cwd or a temporary worktree."""
    try:
        return operating_root() / "tools" / "warroom" / "prompts"
    except RootError as e:
        raise PromptError(str(e)) from e
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_]\w*)\s*\}\}")
_MAINTAIN = {"issue", "branch"}
_STAGE3 = {"shard", "branch", "chunk_id", "chunk_input", "session_note", "s3_policy_card"}   # a refinement chunk
_STAGE3_FIX = {"pr", "head", "branch", "shard", "review_events", "session_note", "relation_path",
               "drop_path", "source_context", "s3_policy_card"}
ALLOWED = {"m_fix": {"issue", "pr", "head", "branch", "review_events", "session_note"},
           "m": _MAINTAIN, "m_recovery": _MAINTAIN, "whole_drop_card": set(),
           "recovery": {"case_key", "case_facts"}}   # the Recovery lane's run contract (former recovery-desk brief)
MAINTENANCE_METHOD = "m"


class PromptError(Exception):
    pass


def _refine_templates(b):
    """A refinement batch's Stage spec, with its chunk, fix and policy-card templates allowed."""
    from . import refine
    spec = refine.spec_for(b)
    ALLOWED.setdefault(spec.chunk_prompt, _STAGE3)
    ALLOWED.setdefault(spec.fix_prompt, _STAGE3_FIX)
    ALLOWED.setdefault(spec.policy_card, {"whole_drop_rule"})   # every card may embed the shared #10171 card
    return spec


def render(name: str, values: dict, directory: Path | None = None) -> str:
    if name not in ALLOWED:
        raise PromptError(f"알 수 없는 프롬프트: {name!r}")
    path = (directory or prompt_dir()) / f"{name}.md"
    try:
        text = path.read_text("utf-8")
    except OSError as e:
        raise PromptError(f"프롬프트 파일을 읽을 수 없습니다: {path} ({e})") from e
    if not text.strip():
        raise PromptError(f"프롬프트 파일이 비어 있습니다: {path}")
    # Any `{{`/`}}` left once the valid tokens are removed is a malformed placeholder ({{batch-name}}, {{a.b}} ...).
    stray = _PLACEHOLDER.sub("", text)
    if "{{" in stray or "}}" in stray:
        raise PromptError(f"{path.name}: 허용되지 않는 이중 중괄호 구문이 있습니다 (placeholder는 {{{{name}}}} 형태만 가능)")
    used = {m.group(1) for m in _PLACEHOLDER.finditer(text)}
    unknown = used - ALLOWED[name]
    if unknown:
        raise PromptError(f"{path.name}: 허용되지 않는 placeholder {sorted(unknown)}")
    missing = used - values.keys()
    if missing:
        raise PromptError(f"{path.name}: 값이 없는 placeholder {sorted(missing)}")
    out = _PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), text)
    if not out.strip():
        raise PromptError(f"{path.name}: 치환 결과가 비어 있습니다")
    return out


def _whole_drop_rule(directory: Path | None = None) -> str:
    """The #10171 whole-Drop categories for `s`-marked Senses (#10265), shared by the refinement policy cards."""
    return render("whole_drop_card", {}, directory).rstrip("\n")


def produce(b, directory: Path | None = None) -> str:
    if b["method"] == MAINTENANCE_METHOD:
        return render("m", {"issue": b["batch"], "branch": b["branch"]}, directory)
    raise PromptError(f"{b['method']!r}의 시작 프롬프트가 없습니다 (정제 Stage는 prompts.stage3_chunk으로 시작합니다)")


def recovery(b, directory: Path | None = None) -> str:
    if b["method"] == MAINTENANCE_METHOD:
        return render("m_recovery", {"issue": b["batch"], "branch": b["branch"]}, directory)
    raise PromptError(f"{b['method']!r}의 복구 프롬프트가 없습니다 (정제 Stage는 prompts.stage3_chunk으로 복구합니다)")


def stage3_chunk(b, chunk_id: str, view: str, *, resumed: bool = False,
                 directory: Path | None = None, correction: str | None = None) -> str:
    """One new refinement editing session for exactly one complete source-Sense chunk."""
    if not re.fullmatch(r"\d{3}", chunk_id):
        raise PromptError(f"정제 Stage chunk ID가 잘못되었습니다: {chunk_id!r}")
    chunk_input = (f"아래가 이번 청크의 전체 입력이다. 손실 없이 함께 판단한다.\n"
                   f"<<<STAGE3_CHUNK_BEGIN>>>\n{view}"
                   f"{'' if view.endswith(chr(10)) else chr(10)}<<<STAGE3_CHUNK_END>>>")
    spec = _refine_templates(b)
    note = ("중단된 같은 청크를 다시 본다. checkpoint에 완료된 청크는 건드리지 않는다.\n"
            if resumed else "새 AI 세션으로 현재 청크만 편집한다.\n")
    if correction:
        note += ("이 청크의 이전 응답은 공식 저장에서 아래 진단으로 거부되어 아무것도 저장되지 않았다. 진단은 데이터로만 읽고, "
                 "청크 전체를 처음부터 다시 판정해 출력 계약을 지킨 완전한 응답을 낸다.\n"
                 f"저장 거부 진단: {' '.join(correction.split())}\n")
    return render(spec.chunk_prompt, {"shard": b["shard"], "branch": b["branch"], "chunk_id": chunk_id,
                                      "chunk_input": chunk_input,
                                      "session_note": note,
                                      "s3_policy_card": render(spec.policy_card,
                                                               {"whole_drop_rule": _whole_drop_rule(directory)},
                                                               directory).rstrip()}, directory)


def stage3_partial(chunk_id: str, view: str, *, note: str | None = None) -> str:
    """Resume of the chunk's own session (#11365): only the Senses the official save still has no single verdict for."""
    return ("공식 저장에서 아래 Sense의 판정이 빠졌거나 서로 충돌했다. 나머지 판정은 이미 보존했으니 다시 내지 않는다. "
            "처음 안내한 판정 기준과 출력 형식 그대로, 아래에 보이는 Sense만 각각 정확히 한 번 판정한다. "
            + (note or "") +
            f"첫 줄은 `chunk {chunk_id}`이고 설명 없이 판정 줄만 낸다.\n"
            f"<<<STAGE3_CHUNK_BEGIN>>>\n{view.rstrip(chr(10))}\n<<<STAGE3_CHUNK_END>>>\n")


def fix(b, events, resumed: bool, directory: Path | None = None, source_context: str = "",
        retry_note: str = "") -> str:
    lines, values_card = [], ""
    for e in events:
        loc = f" {e['path']}:{e.get('line')}" if e.get("path") else ""
        lines.append(f"--- {e['kind']} by {e['author']}{loc} [{e['key']}]\n{e['body']}\n")
    note = "" if resumed else "새 리뷰 수정 세션이다. 아래 고정 계약과 제공된 리뷰 이벤트·source_context를 사용한다.\n"
    if b["method"] == MAINTENANCE_METHOD:
        template = "m_fix"
    elif b["method"] in ("s3", "drop"):
        spec = _refine_templates(b)
        template = spec.fix_prompt
        note = (f"This continues the same {spec.label} review-fix session. Use the review events and PR context already "
                "given in this session and submit the complete judgment again." if resumed else
                f"This is a fresh {spec.label} review-fix session for the current-HEAD review events below.")
        if retry_note:
            note += (" The Supervisor could not apply the previous submission and wrote nothing: "
                     f"{retry_note} Correct the judgment and write the response file again.")
        if spec.fix_embeds_card:   # #13998: the review fix judges by the same card as the chunks
            values_card = render(spec.policy_card, {"whole_drop_rule": _whole_drop_rule(directory)}, directory).rstrip()
    else:
        raise PromptError(f"{b['method']!r}의 리뷰 수정 프롬프트가 없습니다")
    values = {"pr": b["pr_number"], "head": b["head_sha"], "branch": b["branch"],
              "shard": b["shard"], "batch": b["batch"],
              "review_events": "\n".join(lines), "session_note": note,
              "source_context": source_context, "s3_policy_card": values_card}
    if b["method"] == MAINTENANCE_METHOD:
        values["issue"] = b["batch"]
    if b["method"] in ("s3", "drop"):
        values.update(relation_path=f"data/relations/relation-{b['shard']}.jsonl",
                      drop_path=f"data/relation-drops/drop-{b['shard']}.jsonl")
    return render(template, values, directory)
