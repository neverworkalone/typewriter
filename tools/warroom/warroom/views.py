"""Pure view text for the War Room board and Batch Detail (stdlib only, so CI can test it without Textual)."""
from __future__ import annotations

import os
import time
import unicodedata

from . import control, stage2
from .config import (MAINTAINER, STAGE2, adapter_label, ordered_models, refine_models, refine_roles, registry,
                     role_for, role_label, role_view, stage2_models)
from .store import MAINTENANCE_METHOD, REFINE_METHODS, STAGE2_METHOD, STAGE3_METHOD
from .timing import elapsed_seconds


def _hhmm(ts) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "-"


def _when(ts) -> str:
    """Time of day for today, date + time otherwise."""
    if not ts:
        return "-"
    t = time.localtime(ts)
    return time.strftime("%H:%M" if t[:3] == time.localtime()[:3] else "%m-%d %H:%M", t)


def scheduled_at(ts) -> str:
    """A persisted epoch rendered as an unambiguous host-local date and time."""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def role_column(cfg: dict, adapter: str) -> str | None:
    """Logical model column for an adapter, in the board's established model order."""
    reg = registry(cfg)
    return next((model for model in ordered_models(cfg) if reg[model]["adapter"] == adapter), None)


def stage2_column(cfg: dict) -> str | None:
    """Stage 2's fixed Claude column, with the first eligible model as a configuration fallback."""
    return role_column(cfg, "claude") or next(iter(stage2_models(cfg)), None)


def stage2_display_model(store, cfg: dict, statuses: dict | None = None) -> str | None:
    """Choose the real Stage 2 owner for its single shared board card without changing line ownership."""
    models = stage2_models(cfg)
    if not models:
        return None
    if statuses is None:
        statuses = {model: control.line_status(store, model, STAGE2_METHOD) for model in models}

    active = next((model for model in models if statuses[model]["batch"] is not None), None)
    if active:
        return active
    reserved = next((model for model in models if statuses[model]["run"]), None)
    if reserved:
        return reserved

    latest = []
    for model in models:
        runs = store.line_runs(model, STAGE2_METHOD, limit=1)
        if runs:
            latest.append((runs[0]["started_at"], runs[0]["id"], model))
    if latest:
        return max(latest)[2]
    return stage2_column(cfg)


def refine_column(cfg: dict) -> str | None:
    """The refinement card's fixed board column, preferring Codex so the Stage 2 / Refinement cards sit side by side."""
    return role_column(cfg, "codex") or next(iter(refine_models(cfg)), None)


def refine_display_model(store, cfg: dict, statuses: dict | None = None, method: str = STAGE3_METHOD) -> str | None:
    """Choose the current/last owner of a refinement line (Refinement `s3` or Drop `drop`, #10171) for its single
    shared board card (every Stage of that line)."""
    models = refine_models(cfg)
    if not models:
        return None
    if statuses is None:
        statuses = {model: control.line_status(store, model, method) for model in models}

    active = next((model for model in models if statuses[model]["batch"] is not None), None)
    if active:
        return active
    reserved = next((model for model in models if statuses[model]["run"]), None)
    if reserved:
        return reserved

    latest = []
    for model in models:
        runs = store.line_runs(model, method, limit=1)
        if runs:
            latest.append((runs[0]["started_at"], runs[0]["id"], model))
    if latest:
        return max(latest)[2]
    return refine_column(cfg)


CARD_W = 34   # content cells of a card (column 38 - border - padding): every line is fit to it
PHASE = {"WAITING_REVIEW": "REVIEW", "PRODUCING": "WORKING"}   # display names; the stored state stays PRODUCING
PHASE.update({"FIX_MERGED": "FIX 머지됨·반영 중"})
ICON = {"PREPARE": "…", "PRODUCING": "▶", "WAITING_REVIEW": "◔", "FIXING": "✎", "MERGED": "⇄",
        "CLEANUP": "⌫", "COMPLETE": "✓", "PAUSED": "‖", "ERROR": "✖", "CLEARING": "⌦"}


def cell_len(text: str) -> int:
    """Terminal cells: East Asian wide/fullwidth characters take two."""
    return sum(0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def set_cell_size(text: str, width: int) -> str:
    """Longest prefix of `text` that fits `width` cells."""
    out, used = [], 0
    for ch in text:
        w = cell_len(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


SELECT_CHROME = 10    # border 2 + padding 4 + arrow/gap 4: a label of N cells needs N + 10 columns on one line
SELECT_CHROME_TIGHT = 9   # Adapter/Model/Method: one spare cell less, the label still fits on one line
CONTROLS_MIN_W = 8


def select_width(labels, minimum: int = CONTROLS_MIN_W, chrome: int = SELECT_CHROME) -> int:
    """Width of a top-bar Select so its longest option label stays on one line."""
    return max([cell_len(str(x)) for x in labels] + [minimum]) + chrome


def control_columns(widths, total: int) -> int:
    """Grid columns for the wrapped top bar: every equal-width cell must hold the widest visible control."""
    widest = max([w for w in widths if w > 0] + [1])
    return max(1, min(len(widths) or 1, total // widest))


def _fit(text: str, width: int = CARD_W) -> str:
    text = " ".join(text.split())
    return text if cell_len(text) <= width else set_cell_size(text, width - 1).rstrip() + "…"


def _idle_phase(st: dict) -> str:
    """A Line without a batch: a pending Start or a Drain that will block it is still operator-relevant."""
    if st["drain"]:
        return "비어 있음+DRAIN" + (" 시작 예약" if st.get("run") else "")
    return "—  시작 예약 중" if st.get("run") else "—  실행 이력 없음"


def _idle_card(st: dict, title: str, width: int = CARD_W) -> str:
    """Neutral empty card: its title, idle phase, wait reason and any current problem."""
    wait = _fit("대기: " + st["wait"], width) if st.get("wait") else ""
    problem = (_fit("오류: " + st["error"], width) if st.get("error") else
               _fit("문제: " + st["blocked"], width) if st.get("blocked") else "")
    return "\n".join([_fit(title, width), _fit(_idle_phase(st), width), wait, problem])


CARD_LINES = 4   # every card has exactly these content lines (empty ones stay blank) so all cards share one height


def fmt_elapsed(seconds) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}초"
    if s < 3600:
        return f"{s // 60}분 {s % 60:02d}초"
    return f"{s // 3600}시간 {s % 3600 // 60:02d}분"


def _two_sided(left: str, right: str, width: int = CARD_W) -> str:
    """`left` flush left, `right` flush right; `left` is the one that gets cut when they do not fit."""
    right = _fit(right, width)
    room = width - cell_len(right) - (1 if right else 0)
    left = _fit(left, max(room, 0)) if room > 0 else ""
    return left + " " * (width - cell_len(left) - cell_len(right)) + right


def model_title(label: str, width: int = CARD_W + 2) -> str:
    """Column heading: the model's display name as written (cut with an ellipsis only if it overflows)."""
    return _fit(label, width)


def progress_bar(done: int, total: int, width: int = CARD_W) -> str:
    n = round(width * min(done, total) / total) if total else 0
    return "█" * n + "░" * (width - n)


def progress_of(st: dict) -> tuple:
    """(done, total, unit) of the observed progress: saved chunks/senses while producing, else the final file's records."""
    if st.get("progress_kind") and st.get("progress_done") is not None and st.get("progress_total"):
        return st["progress_done"], st["progress_total"], st["progress_kind"]
    return st.get("records_done"), st.get("records_total"), "records"


def card_text(st: dict, width: int = CARD_W) -> str:
    """Card = Line summary in a fixed 4-line layout (title / records / bar / PR + elapsed).

    Only observed values are shown: no records -> `진행량 확인 중` and no bar, never an estimate. DRAIN is
    spelled out (never colour-only); shared Stage 2/3 cards also show their owner and wait/problem cues. Activity stays in Detail.
    `width` is the card's content cells (the two-column Refinement card is wider than one column).
    """
    m = control.method_label(st["method"])
    is_stage2 = st["method"] == STAGE2_METHOD
    is_stage3 = st["method"] in REFINE_METHODS
    owner = st.get("display_owner") or st["model"]
    if st["batch"] is None:
        return _idle_card(st, m, width)
    icon = ICON.get(st["state"], "?")
    s2 = st.get("stage2")
    phase = PHASE.get(st["state"], st["state"])
    if st["drain"]:
        phase += "+DRAIN"
    identity = (f"Stage 2 · {s2['shard']}/{s2['batch']}/{s2['part']}" if s2
                else f"{st.get('stage_label') or m} · {st['batch']}")
    title = _two_sided(identity, f"{phase}  {icon}", width)
    done, total, unit = progress_of(st)
    observed = done is not None and bool(total)
    if observed:
        if is_stage2:
            progress = f"{done} / {total} · {done / total * 100:.1f}%"
            records = _two_sided(owner, progress, width)
        elif is_stage3:
            progress = f"{owner} · {done} / {total} {unit}"
            records = _two_sided(progress, f"{done / total * 100:.1f}%", width)
        else:
            progress = f"{done} / {total} {unit}"
            records = _two_sided(progress, f"{done / total * 100:.1f}%", width)
        bar = progress_bar(done, total, width)
    else:
        records, bar = (f"{owner} · 진행량 확인 중" if (is_stage2 or is_stage3) else "진행량 확인 중"), ""
    ops = _two_sided(f"PR #{st['pr']}" if st["pr"] else "PR 생성 전",
                     f"경과 {fmt_elapsed(st['elapsed'])}" if st.get("elapsed") is not None else "", width)
    lines = [title, records, bar, ops]
    tasks = (s2.get("tasks") if s2 else None) or st.get("tasks")
    if tasks and (is_stage2 or is_stage3):
        queued = tasks["queued"] + (tasks.get("responded", 0) if is_stage3 else 0)
        left = f"실행 {tasks['running']} · 대기 {queued}"
        if tasks["failed"]:
            left += f" · 실패 {tasks['failed']}"
        lines.append(_two_sided(left, f"저장 {tasks['saved']}/{tasks['total']}", width))
    if (is_stage2 or is_stage3) and st.get("wait"):
        lines.append(_fit("대기: " + st["wait"], width))
    if (is_stage2 or is_stage3) and st.get("error"):
        lines.append(_fit("오류: " + st["error"], width))
    elif (is_stage2 or is_stage3) and st.get("blocked"):
        lines.append(_fit("문제: " + st["blocked"], width))
    return "\n".join(lines)


def maintainer_card_text(card: dict) -> str:
    """Status-only Maintainer card (Issue #1555 progress moved off the top area): 4 fixed lines, neutral when idle."""
    if card["state"] == "IDLE":
        return "\n".join([_fit("Maintainer"), _fit("—  진행 중인 작업 없음")] + [""] * (CARD_LINES - 2))
    title = _two_sided("Maintainer", {"ERROR": "ERROR  ✖", "COMING": "COMING", "WORKING": "WORKING  ▶",
                                      "WAITING": "대기 중"}[card["state"]])
    if card.get("issue"):   # as the Stage 2 card: identity, a blank line, then PR / elapsed time on the last line
        bottom = card["pr"] or card["detail"]
        elapsed = f"경과 {fmt_elapsed(card['elapsed'])}" if card.get("elapsed") is not None else ""
        return "\n".join([title, _fit(card["issue"]), "", _two_sided(bottom, elapsed)])
    text, lines = " ".join(card["text"].split()), []
    while text and len(lines) < CARD_LINES - 1:   # wrap by terminal cells; the last line is cut with an ellipsis
        head = set_cell_size(text, CARD_W)
        if len(lines) == CARD_LINES - 2 and head != text:
            head = _fit(text)
        lines.append(head)
        text = text[len(head):].lstrip()
    return "\n".join([title] + lines + [""] * (CARD_LINES - 1 - len(lines)))


RECOVERY_LABELS = {"WORKING": "WORKING  ▶", "TRACKING": "추적 중", "WAITING_OWNER": "오너 대기", "ERROR": "ERROR  ✖"}


def recovery_card_text(card: dict) -> str:
    """Recovery card, the Maintainer card's fixed 4-line format: title/state, case, summary, model and elapsed time."""
    if card["state"] == "IDLE":
        return "\n".join([_fit("Recovery"), _fit("—  " + (card.get("summary") or "열린 복구 case 없음"))]
                         + [""] * (CARD_LINES - 2))
    title = _two_sided("Recovery", RECOVERY_LABELS[card["state"]])
    key = card["key"] + (f" (+{card['more']}건)" if card.get("more") else "")
    elapsed = f"경과 {fmt_elapsed(card['elapsed'])}" if card.get("elapsed") is not None else ""
    return "\n".join([title, _fit(key), _fit(card.get("summary") or ""), _two_sided(card.get("model") or "", elapsed)])


def board_footer() -> str:
    """One-line board key legend; values are Rich markup."""
    return "[b #ffa500]q[/] Quit · [b #ffa500]Shift+S[/] Stop All · [b #ffa500]r[/] 설정 리로드"


def _maintainer_header(st: dict, who: str) -> str:
    """Maintainer Detail header: the Issue it works on, its real phase and every other open Issue (identifiable)."""
    mt = st["maintainer"]
    issue = f"Issue #{mt['issue']}" if mt["issue"] else "열린 urgent Issue 없음"
    head = [f"{who} · {issue}", PHASE.get(st["state"], st["state"]) + ("+DRAIN" if st["drain"] else "")]
    if st["pr"]:
        head.append(f"PR #{st['pr']}")
    lines = ["   ".join(head)]
    if mt["text"]:
        lines.append(mt["text"])
    if st["activity"]:
        lines.append(f"최근 활동 {_when(st['activity'][0])} {st['activity'][1]}")
    if mt["others"]:
        lines.append("그 밖의 열린 urgent Issue: " + " | ".join(f"#{n} {t}" for n, t in mt["others"]))
    if mt["drain_note"]:
        lines.append(mt["drain_note"])
    if st.get("clear"):
        lines.append("Clear 진행 중: AI 중지 → PR·원격/로컬 브랜치·worktree 정리 (Issue·결함 기록은 보존)"
                     if st["clear"]["status"] == "REQUESTED"
                     else "Clear 중단됨 (보존됨) — Clear 버튼으로 이어서 재시도할 수 있습니다")
    if st["error"]:
        lines.append(f"ERROR/PAUSED 사유: {st['error']}")
    if st["blocked"]:
        lines.append(f"BLOCKED: {st['blocked']}")
    lines += list(mt["reasons"].values())
    return "\n".join(lines)


def detail_header(st: dict, reg: dict, model: str) -> str:
    """Short operating header; ids, SHAs and paths live in `detail_meta`."""
    who = f"{adapter_label(reg.get('adapter', '?'))} / {control.method_label(st['method'])}"
    if st.get("maintainer"):
        return _maintainer_header(st, who)
    if st["batch"] is None:
        return f"{who}  ({_idle_phase(st).lstrip('— ')})"
    s2 = st.get("stage2")
    batch = stage2.label(s2["shard"], f"{s2['batch']}-{s2['part']}") if s2 else st["batch"]
    head = [f"{who} · {batch}", PHASE.get(st["state"], st["state"]) + ("+DRAIN" if st["drain"] else "")]
    if st["pr"]:
        head.append(f"PR #{st['pr']}")
    if st["progress"]:
        if s2:
            done, total, _unit = progress_of(st)
            head.append(f"{done} / {total} {done / total * 100:.1f}%" if done is not None and total
                        else st["progress"])
        else:
            head.append(st["progress"])
    lines = [("  " if s2 else "   ").join(head)]
    second = [control.MODES.get(st["mode"], "Single")]
    if st["state"] == "COMPLETE":
        second.append(f"완료 {_when(st['updated'])}")
    elif st["activity"]:
        second.append(f"최근 활동 {_when(st['activity'][0])} {st['activity'][1]}")
    if st["run"]:
        second.append("실행 예약 중")
    lines.append("  ·  ".join(second))
    if st.get("clear"):
        lines.append("Clear 진행 중: AI 중지 → PR·원격/로컬 브랜치·worktree 정리" if st["clear"]["status"] == "REQUESTED"
                     else "Clear 중단됨 (보존됨) — Clear 버튼으로 이어서 재시도할 수 있습니다")
    if st["error"]:
        lines.append(f"ERROR/PAUSED 사유: {st['error']}")
    if st["blocked"]:
        lines.append(f"BLOCKED: {st['blocked']}")
    return "\n".join(lines)


def _recorded_pin(reg: dict, run, source: str) -> dict:
    return {**reg, "model": run["model"] or "", "effort": run["effort"] or "",
            "permission_profile": run["permission_profile"] or "", "unassigned": None, "source": source}


def pin_view(store, cfg: dict, model: str, method: str) -> dict:
    """What the Line's model runs (or ran) with, from records only — never a display-only state:

    a running session -> its recorded RunSpec; an unfinished batch between sessions -> its own Stage's assignment;
    a finished batch -> its last recorded run; no batch yet -> the assignment of each Stage the line may run."""
    reg = registry(cfg).get(model) or {}
    b = None if method == MAINTENANCE_METHOD else store.latest_batch(model, method)
    runs = [r for r in store.runs(b["id"]) if r["model"]] if b is not None else []
    live = next((r for r in runs if r["ended_at"] is None), None)
    if live is not None:
        return _recorded_pin(reg, live, "실행 중 기록")
    if b is not None and b["state"] != "COMPLETE":
        try:
            role = role_for(b)
        except ValueError as error:   # an unregistered Stage tag: no profile is guessed
            return {**reg, "model": "", "effort": "", "permission_profile": "", "unassigned": str(error), "source": ""}
        return {**role_view(cfg, model, role), "source": f"{role_label(role)} 배정"}
    if runs:
        return _recorded_pin(reg, runs[0], "마지막 실행 기록")
    roles = ((MAINTAINER,) if method == MAINTENANCE_METHOD else (STAGE2,) if method == STAGE2_METHOD
             else refine_roles(method) if method in REFINE_METHODS else ())
    if len(roles) == 1:
        return {**role_view(cfg, model, roles[0]), "source": f"{role_label(roles[0])} 배정"}
    return {**reg, "stages": [(role_label(role), role_view(cfg, model, role)) for role in roles]}


def _pin_text(reg: dict) -> str:
    if reg.get("unassigned"):   # a stage with no profile: never show another stage's pin
        return f"model id: (이 단계 미배정)   effort: (이 단계 미배정)   사유: {reg['unassigned']}"
    permission = (f"   permission_profile: {reg.get('permission_profile') or '(기본)'}"
                  if reg.get("adapter") == "codex" else "")
    source = f"   ({reg['source']})" if reg.get("source") else ""
    return f"model id: {reg.get('model') or '-'}   effort: {reg.get('effort') or '-'}{permission}{source}"


def _pins(reg: dict, st: dict) -> str:
    """The model, effort, and optional permission profile the Line runs with (`pin_view`)."""
    if "stages" in reg:
        return "   ".join(f"[{label}] {_pin_text(entry)}" for label, entry in reg["stages"]) or "model id: -"
    return _pin_text(reg)


def detail_meta(st: dict, reg: dict, model: str) -> str:
    """Metadata / Details: what the header leaves out. A cleaned-up worktree is history, not a live path."""
    wt = st["worktree"]
    if not wt:
        wt_line = "worktree: -"
    elif st["state"] == "COMPLETE":
        wt_line = f"worktree (과거 사용 경로 · 정리 완료, 현재 존재하지 않음): {wt}"
    elif not os.path.exists(wt):
        wt_line = f"worktree (경로 없음): {wt}"
    else:
        wt_line = f"worktree: {wt}"
    lines = [f"model: {reg.get('label', model)} ({model})   adapter: {reg.get('adapter', '?')}   {_pins(reg, st)}"]
    if st.get("maintainer"):
        mt = st["maintainer"]
        lines.append(f"urgent Issue: #{mt['issue'] or '-'}   PR: {('#' + str(st['pr'])) if st['pr'] else '-'}   "
                     f"phase: {st['state']}" + (f"   hold: {mt['hold']}" if mt["hold"] else ""))
    return "\n".join(lines + [f"branch: {st['branch'] or '-'}", f"HEAD: {st['head'] or '-'}",
                              f"session: {st['session'] or '-'}", wt_line])


def _tok(n) -> str:
    return "unknown" if n is None else f"{n:,}"


def usage_text(runs, pricing: dict | None = None, now: float | None = None) -> str:
    """Cumulative usage of ONE batch's runs (resumes included); elapsed is their interval union.

    Unmeasured usage is shown as unknown / incomplete, never as 0; the cost needs configured `pricing`.
    """
    import time as _t
    from .usage import estimate_cost, sum_usage
    if not runs:
        return ""
    now = _t.time() if now is None else now
    total = sum_usage(runs)
    wall = elapsed_seconds(runs, now=now)
    cost = estimate_cost(total, pricing)
    lines = [f"사용량(배치 누적, run {total['runs']}개): 경과 {fmt_elapsed(wall)}   "
             f"input {_tok(total['input_tokens'])} (cached {_tok(total['cached_input_tokens'])}, "
             f"cache write {_tok(total['cache_write_tokens'])})   "
             f"output {_tok(total['output_tokens'])} (reasoning {_tok(total['reasoning_output_tokens'])})",
             f"도구 호출 {_tok(total['tool_calls'])}   submit 실패 {_tok(total['submit_failures'])}   "
             f"추정 비용 {'unknown' if cost is None else f'${cost:,.2f}'}"]
    if total["partial"]:
        lines.append(f"※ 일부 run/항목에 사용량 기록이 없어 부분 합계입니다 ({', '.join(total['partial'])})")
    if total["best_effort_runs"]:
        lines.append("※ 과거 OpenCode JSON 로그 집계는 best-effort입니다. 마지막 step_finish가 누락될 수 있어 "
                     "관측 토큰은 하한이며 누락량을 추정하지 않습니다. "
                     f"관측상 불완전한 run: {total['incomplete_runs']}/{total['best_effort_runs']}개")
    return "\n".join(lines)
