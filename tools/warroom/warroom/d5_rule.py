"""The answer rule of D5 (#13998, #13994): `D <relation n> <D5-01|D5-02>` per dropped relation, `N <Sense n...>`.

Unlike the other Drop Stages, a D5 view shows each Sense's approved relation list, and one Sense's verdict may take
several `D` lines. So no line that could be a verdict is ever discarded here: a lost `D` line would silently keep a
relation. The CLI's save is strict (coverage, repeats, unknown numbers, a D5-02 leaving nothing); this module only checks
the compact grammar against the prepared view. The rest is the Drop line's (`drop_rule.DropRule`: salvage, record
refusal, partial resume).
"""
from __future__ import annotations

import re

from .drop_rule import DropRule
from .refine import NoJudgment, RefineError

# The official save's refusals of what the answer itself says (`parseDecisionText` of `rules/d5.mjs`).
_ANSWER_REFUSAL = (r"(?:has no verdict for Sense|has no judgment|judges (?:Sense|relation) \d+ more than once"
                   r"|names unknown (?:Sense|relation|record)|D must be|N names no Sense|has an unknown line"
                   r"|keeps no representative|has D lines but no END)")
_D = re.compile(r"D\s+([1-9]\d*)\s+(D5-0[12])")
_N = re.compile(r"N((?:\s+[1-9]\d*)+)")
# A last line that says the answer was written to its end: the CLI settles a partial D list only with it.
_END = "END"


class D5Rule(DropRule):
    # A record answer keeps it until the chunk answer is composed, which closes the joined answer with one (#10047).
    closing_line = _END

    def __init__(self, label: str):
        self.label = label
        self._LINE = {"D": _D, "N": _N}

    def correctable_rejection(self, detail: str, chunk: str) -> bool:
        return re.search(rf"\b{self.label} chunk {re.escape(chunk)} {_ANSWER_REFUSAL}", detail) is not None

    def decision_text(self, answer: str, chunk: str) -> str:
        lines = self._lines(answer, chunk, RefineError)
        body = lines[:-1] if lines[-1] == _END else lines
        if len(body) < 2 or any(not (_D.fullmatch(line) or _N.fullmatch(line)) for line in body[1:]):
            raise RefineError(f"{self.label} answer must contain only D and N lines")
        return "\n".join(lines) + "\n"

    def decision_context(self, view: dict, chunk: str, record: str | None = None) -> dict:
        """The prepared view's Sense numbers, records and each Sense's relation numbers, in order. A record view
        (#10047) keeps the chunk's own numbers."""
        def ascending(numbers: list) -> bool:
            if record is None:
                return numbers == list(range(1, len(numbers) + 1))
            return all(n >= 1 for n in numbers) and all(a < b for a, b in zip(numbers, numbers[1:]))

        if (not isinstance(view, dict) or view.get("chunk") != chunk or not isinstance(view.get("senses"), list)
                or type(view.get("sense_count")) is not int or type(view.get("relation_count")) is not int):
            raise RefineError(f"{self.label} prepared view does not match chunk {chunk}")
        senses, relations = [], []
        for sense in view["senses"]:
            rows = sense.get("relations") if isinstance(sense, dict) else None
            if (not isinstance(rows, list) or not rows or type(sense.get("n")) is not int
                    or not isinstance(sense.get("record_id"), str)
                    or any(not isinstance(row, dict) or type(row.get("n")) is not int for row in rows)):
                raise RefineError(f"{self.label} prepared view has an invalid Sense in chunk {chunk}")
            numbers = [row["n"] for row in rows]
            senses.append({"n": sense["n"], "record_id": sense["record_id"], "relations": numbers})
            relations.extend(numbers)
        if (not ascending([sense["n"] for sense in senses]) or not ascending(relations)
                or len(senses) != view["sense_count"] or len(relations) != view["relation_count"]
                or (record is not None and (not senses or view.get("record") != record
                                            or any(s["record_id"] != record for s in senses)))):
            raise RefineError(f"{self.label} prepared view numbering does not match chunk {chunk}")
        return {"chunk": chunk, "sense_count": len(senses), "relation_count": len(relations), "senses": senses,
                "relations": relations, "record": record}

    def validate_prompt_view(self, prompt_view, context: dict, total: int) -> None:
        """Fail closed unless the compact view binds to the same chunk, Senses and relations in order: `W` rows
        (headword, homograph number or `-`), `S<n>` rows (POS, gloss) and relation rows (number, type, tier, headword or
        text, POS, gloss)."""
        if not isinstance(prompt_view, str):
            raise RefineError(f"{self.label} prompt_view is missing or not text")
        chunk = context["chunk"]
        lines = prompt_view.split("\n")
        header = re.fullmatch(r"chunk (\d+)/(\d+) senses (\d+) relations (\d+)", lines[0])
        if (not header or header.group(1) != chunk or int(header.group(2)) != total
                or int(header.group(3)) != context["sense_count"] or int(header.group(4)) != context["relation_count"]):
            raise RefineError(f"{self.label} prompt_view header does not match chunk {chunk}")
        senses = iter(context["senses"])
        word, pending = False, []   # the open Sense's relation numbers still expected
        for line in lines[1:]:
            fields = line.split("\t")
            if any("\\" in re.sub(r"\\[\\tnr]", "", field) for field in fields):
                raise RefineError(f"{self.label} prompt_view has an invalid escape in chunk {chunk}")
            if fields[0].isdigit():
                if len(fields) != 6 or not pending or int(fields[0]) != pending.pop(0):
                    raise RefineError(f"{self.label} prompt_view relation row does not match chunk {chunk}")
                continue
            if pending:
                raise RefineError(f"{self.label} prompt_view is missing relations in chunk {chunk}")
            if fields[0] == "W":
                if len(fields) != 3:
                    raise RefineError(f"{self.label} prompt_view record row is malformed in chunk {chunk}")
                word = True
                continue
            tag = re.fullmatch(r"S([1-9]\d*)", fields[0])
            sense = next(senses, None)
            if not tag or not word or sense is None or sense["n"] != int(tag.group(1)) or len(fields) != 3:
                raise RefineError(f"{self.label} prompt_view Sense row does not match chunk {chunk}")
            pending = list(sense["relations"])
        if pending or next(senses, None) is not None:
            raise RefineError(f"{self.label} prompt_view is missing Senses or relations in chunk {chunk}")

    def normalize_decisions(self, answer: str | None, chunk: str, context: dict) -> tuple[str, list[str]]:
        """Discard only lines without any digit (fences, headings); every other line stays for the CLI's strict save.
        `END` stays only when no judgment line follows it. A record answer (#10047) is joined into its chunk's answer
        without a save of its own, so its `D` lines without `END` are no judgment here. Explicit ascending `N` ranges within this view are expanded. No usable line is `NoJudgment`."""
        if not isinstance(context, dict) or context.get("chunk") != chunk or not isinstance(context.get("senses"), list):
            raise RefineError(f"{self.label} decision context does not match chunk {chunk}")
        lines = self._lines(answer, chunk, NoJudgment)
        accepted, warnings = [], []
        numbers = {sense["n"] for sense in context["senses"]}
        judged = [line for line in lines[1:] if line == _END or re.search(r"\d", line)]
        ended = bool(judged) and judged[-1] == _END
        for line in lines[1:]:
            if line == _END:
                continue
            if not re.search(r"\d", line):
                warnings.append(f"판정이 아닌 줄 폐기: {line[:100]}")
                continue
            parts = line.split()
            if parts[0] == "N" and any("-" in part for part in parts[1:]):
                expanded = []
                for part in parts[1:]:
                    match = re.fullmatch(r"([1-9]\d*)(?:-([1-9]\d*))?", part)
                    start, end = (int(match.group(1)), int(match.group(2) or match.group(1))) if match else (0, -1)
                    if start > end or end - start >= len(numbers) or not set(range(start, end + 1)) <= numbers:
                        break
                    expanded.extend(map(str, range(start, end + 1)))
                else:
                    parts = ["N", *expanded]
            accepted.append(" ".join(parts))
        if not accepted:
            raise NoJudgment("유효한 D/N 판정이 없는 응답입니다")
        if context.get("record") is not None and not ended and any(line.split()[0] == "D" for line in accepted):
            raise NoJudgment("D 판정이 있는데 마지막 END 줄이 없어 잘렸을 수 있는 record 응답입니다")
        return "\n".join([f"chunk {chunk}", *accepted, *([_END] if ended else [])]) + "\n", warnings
