"""The answer rule of D4 Link Repair (#13329, #13330): `L <n> <sense_id> [<form>]`, `X <n...>`, `K <n...>`.

A D4 view shows the shard's own text-only Relations (`T<n>`, each under its source record `W` and Sense `S`) with their
official lookup candidates (`C`). The CLI's save is strict: a missing, repeated or unknown row, or an `L` Sense outside
the official lookup, refuses the answer; this module only checks the compact grammar against the prepared view. The
structure is `drop_rule.DropRule`'s (the same salvage, record refusal and partial resume), with rows in place of Senses.
"""
from __future__ import annotations

import re

from .refine import NoJudgment, RefineError

# The official save's refusals of what the answer itself says (`parseDecisionText` of `rules/d4.mjs`).
_ANSWER_REFUSAL = (r"(?:has no verdict for row|has no judgment|judges row \d+ more than once|names unknown (?:row|record)"
                   r"|L must be|[XK] names no row|has an unknown line|L names a Sense outside the official lookup)")


class LinkRule:
    # A D4 answer is salvaged like a Drop answer (#11365): only the rows without one valid verdict are judged again.
    salvages = True

    def __init__(self, label: str):
        self.label = label
        self._LINE = {
            "L": re.compile(r"L\s+([1-9]\d*)\s+(w\d+-s\d+)(?:\s+(\S.*))?"),
            "X": re.compile(r"X((?:\s+[1-9]\d*)+)"),
            "K": re.compile(r"K((?:\s+[1-9]\d*)+)"),
        }

    def correctable_rejection(self, detail: str, chunk: str) -> bool:
        """True when the save refused the answer's own content, so the same chunk can be judged once more with it."""
        return re.search(rf"\b{self.label} chunk {re.escape(chunk)} {_ANSWER_REFUSAL}", detail) is not None

    def _lines(self, answer, chunk: str, error) -> list[str]:
        if not isinstance(answer, str):
            raise error(f"{self.label} answer is missing")
        lines = [line.strip() for line in answer.strip().splitlines() if line.strip()]
        if not lines or lines[0] != f"chunk {chunk}":
            raise error(f"{self.label} answer must begin with chunk {chunk}")
        return lines

    def decision_text(self, answer: str, chunk: str) -> str:
        """Accept only the compact L/X/K grammar; the CLI remains the authority for rows, lookups and coverage."""
        lines = self._lines(answer, chunk, RefineError)
        if len(lines) < 2 or any(not any(pattern.fullmatch(line) for pattern in self._LINE.values()) for line in lines[1:]):
            raise RefineError(f"{self.label} answer must contain only L, X and K lines")
        return "\n".join(lines) + "\n"

    def decision_context(self, view: dict, chunk: str, record: str | None = None) -> dict:
        """The prepared view's row numbers and records, in order. D4 shows no Relation list (`relation_count` 0): each
        row is one text-only Relation with its candidates. A record view (#10047) keeps the chunk's own numbers."""
        if (not isinstance(view, dict) or view.get("chunk") != chunk or not isinstance(view.get("senses"), list)
                or type(view.get("sense_count")) is not int or view.get("relation_count") != 0):
            raise RefineError(f"{self.label} prepared view does not match chunk {chunk}")
        rows = []
        for row in view["senses"]:
            if (not isinstance(row, dict) or type(row.get("n")) is not int or not isinstance(row.get("record_id"), str)
                    or not isinstance(row.get("text"), str) or not isinstance(row.get("candidates"), list)
                    or row.get("relations") != []):
                raise RefineError(f"{self.label} prepared view has an invalid row in chunk {chunk}")
            rows.append({"n": row["n"], "record_id": row["record_id"], "candidates": len(row["candidates"])})
        numbers = [row["n"] for row in rows]
        numbered = (numbers == list(range(1, len(numbers) + 1)) if record is None
                    else all(n >= 1 for n in numbers) and all(a < b for a, b in zip(numbers, numbers[1:])))
        if (not numbered or len(rows) != view["sense_count"]
                or (record is not None and (not rows or view.get("record") != record
                                            or any(r["record_id"] != record for r in rows)))):
            raise RefineError(f"{self.label} prepared view numbering does not match chunk {chunk}")
        return {"chunk": chunk, "sense_count": len(rows), "relation_count": 0, "senses": rows, "relations": []}

    def validate_prompt_view(self, prompt_view, context: dict, total: int) -> None:
        """Fail closed unless the compact view binds to the same chunk and rows in order: `W` (headword, homograph or
        `-`), `S` (POS, gloss), `T<n>` (text, type, tier) and its `C` candidates (origin d|s, Sense, headword, POS,
        gloss), and nothing else — never a Relation list."""
        if not isinstance(prompt_view, str):
            raise RefineError(f"{self.label} prompt_view is missing or not text")
        chunk = context["chunk"]
        lines = prompt_view.split("\n")
        header = re.fullmatch(r"chunk (\d+)/(\d+) rows (\d+)", lines[0])
        if (not header or header.group(1) != chunk or int(header.group(2)) != total
                or int(header.group(3)) != context["sense_count"]):
            raise RefineError(f"{self.label} prompt_view header does not match chunk {chunk}")
        rows = iter(context["senses"])
        word = sense = False
        current, seen = None, 0
        for line in lines[1:]:
            fields = line.split("\t")
            if any("\\" in re.sub(r"\\[\\tnr]", "", field) for field in fields):
                raise RefineError(f"{self.label} prompt_view has an invalid escape in chunk {chunk}")
            if fields[0] in ("W", "S"):
                if len(fields) != 3 or (fields[0] == "S" and not word):
                    raise RefineError(f"{self.label} prompt_view record or Sense row is malformed in chunk {chunk}")
                word, sense = True, sense or fields[0] == "S"
                if fields[0] == "W":
                    sense = False
                continue
            if fields[0] == "C":
                if (current is None or len(fields) != 6 or fields[1] not in ("d", "s")
                        or not re.fullmatch(r"w\d+-s\d+", fields[2])):
                    raise RefineError(f"{self.label} prompt_view candidate row is malformed in chunk {chunk}")
                seen += 1
                continue
            tag = re.fullmatch(r"T([1-9]\d*)", fields[0])
            if current is not None and seen != current["candidates"]:
                raise RefineError(f"{self.label} prompt_view candidates do not match row {current['n']} in chunk {chunk}")
            current, seen = next(rows, None), 0
            if not tag or not sense or current is None or current["n"] != int(tag.group(1)) or len(fields) != 4:
                raise RefineError(f"{self.label} prompt_view row does not match chunk {chunk}")
        if current is not None and seen != current["candidates"]:
            raise RefineError(f"{self.label} prompt_view candidates do not match row {current['n']} in chunk {chunk}")
        if next(rows, None) is not None:
            raise RefineError(f"{self.label} prompt_view is missing rows in chunk {chunk}")

    def normalize_decisions(self, answer: str | None, chunk: str, context: dict) -> tuple[str, list[str]]:
        """Discard only lines that are not L/X/K grammar; keep every other line for the CLI's strict save (a missing,
        repeated or unknown row refuses there and the answer is kept, never filled in). No usable line is `NoJudgment`."""
        if not isinstance(context, dict) or context.get("chunk") != chunk or not isinstance(context.get("senses"), list):
            raise RefineError(f"{self.label} decision context does not match chunk {chunk}")
        lines = self._lines(answer, chunk, NoJudgment)
        accepted, warnings = [], []
        numbers = {row["n"] for row in context["senses"]}
        for line in lines[1:]:
            if any(pattern.fullmatch(line) for pattern in self._LINE.values()):
                accepted.append(" ".join(line.split()))
                continue
            # Expand only explicit, ascending X/K ranges entirely within this view; no verdict is inferred.
            parts = line.split()
            expanded = []
            if len(parts) > 1 and parts[0] in ("X", "K"):
                for part in parts[1:]:
                    match = re.fullmatch(r"([1-9]\d*)-([1-9]\d*)", part)
                    if match:
                        start, end = map(int, match.groups())
                        if start > end or end - start >= len(numbers) or not set(range(start, end + 1)) <= numbers:
                            break
                        expanded.extend(map(str, range(start, end + 1)))
                    elif re.fullmatch(r"[1-9]\d*", part):
                        expanded.append(part)
                    else:
                        break
                else:
                    accepted.append(" ".join([parts[0], *expanded]))
                    continue
            warnings.append(f"형식이 잘못된 판정 줄 폐기: {line[:100]}")
        if not accepted:
            raise NoJudgment("유효한 L/X/K 판정이 없는 응답입니다")
        return "\n".join([f"chunk {chunk}", *accepted]) + "\n", warnings
