"""The answer rule of a Drop Stage (D1 #10171, D2 #11943): `D <n> <category>`, `N <n...>`, `H <n...>`.

One rule for every Drop Stage; only its label and the D categories differ. The CLI's save is strict (a missing or
conflicting verdict refuses the answer); this module only checks the compact grammar against the prepared view.
"""
from __future__ import annotations

import re

from .refine import NoJudgment, RefineError

# The official save's refusals of what the answer itself says (`parseDecisionText`): coverage, repeats, unknown numbers
# or grammar. Identity, view and checkpoint refusals are not in this list.
_ANSWER_REFUSAL = (r"(?:has no verdict for Sense|has no judgment|judges Sense \d+ more than once|names unknown (?:Sense|record)"
                   r"|D must be|[NH] names no Sense|has an unknown line)")


class DropRule:
    # #11365: a Drop CLI settles an answer's valid verdicts (`salvage-chunk`), so only the unresolved Senses are re-judged.
    salvages = True

    def __init__(self, label: str, categories: str):
        self.label = label
        self._LINE = {
            "D": re.compile(rf"D\s+([1-9]\d*)\s+({categories})"),
            "N": re.compile(r"N((?:\s+[1-9]\d*)+)"),
            "H": re.compile(r"H((?:\s+[1-9]\d*)+)"),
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
        """Accept only the compact D/N/H grammar; the CLI remains the authority for numbers and full coverage."""
        lines = self._lines(answer, chunk, RefineError)
        if len(lines) < 2 or any(not any(pattern.fullmatch(line) for pattern in self._LINE.values()) for line in lines[1:]):
            raise RefineError(f"{self.label} answer must contain only D, N and H lines")
        return "\n".join(lines) + "\n"

    def decision_context(self, view: dict, chunk: str, record: str | None = None) -> dict:
        """The prepared view's Sense numbers and records, in order. A Drop Stage shows no Relation
        (`relation_count` 0). A record view (#10047) keeps the chunk's own numbers."""
        if (not isinstance(view, dict) or view.get("chunk") != chunk or not isinstance(view.get("senses"), list)
                or type(view.get("sense_count")) is not int or view.get("relation_count") != 0):
            raise RefineError(f"{self.label} prepared view does not match chunk {chunk}")
        senses = []
        for sense in view["senses"]:
            if (not isinstance(sense, dict) or type(sense.get("n")) is not int or not isinstance(sense.get("record_id"), str)
                    or sense.get("relations") != []):
                raise RefineError(f"{self.label} prepared view has an invalid Sense in chunk {chunk}")
            senses.append({"n": sense["n"], "record_id": sense["record_id"]})
        numbers = [sense["n"] for sense in senses]
        numbered = (numbers == list(range(1, len(numbers) + 1)) if record is None
                    else all(n >= 1 for n in numbers) and all(a < b for a, b in zip(numbers, numbers[1:])))
        if (not numbered or len(senses) != view["sense_count"]
                or (record is not None and (not senses or view.get("record") != record
                                            or any(s["record_id"] != record for s in senses)))):
            raise RefineError(f"{self.label} prepared view numbering does not match chunk {chunk}")
        return {"chunk": chunk, "sense_count": len(senses), "relation_count": 0, "senses": senses, "relations": []}

    def validate_prompt_view(self, prompt_view, context: dict, total: int) -> None:
        """Fail closed unless the compact view binds to the same chunk and Senses in order: `W` rows (headword, homograph
        number or `-`) and `S<n>` rows (POS, gloss) only."""
        if not isinstance(prompt_view, str):
            raise RefineError(f"{self.label} prompt_view is missing or not text")
        chunk = context["chunk"]
        lines = prompt_view.split("\n")
        header = re.fullmatch(r"chunk (\d+)/(\d+) senses (\d+)", lines[0])
        if (not header or header.group(1) != chunk or int(header.group(2)) != total
                or int(header.group(3)) != context["sense_count"]):
            raise RefineError(f"{self.label} prompt_view header does not match chunk {chunk}")
        senses = iter(context["senses"])
        word = False
        for line in lines[1:]:
            fields = line.split("\t")
            if any("\\" in re.sub(r"\\[\\tnr]", "", field) for field in fields):
                raise RefineError(f"{self.label} prompt_view has an invalid escape in chunk {chunk}")
            if fields[0] == "W":
                if len(fields) != 3:
                    raise RefineError(f"{self.label} prompt_view record row is malformed in chunk {chunk}")
                word = True
                continue
            tag = re.fullmatch(r"S([1-9]\d*)", fields[0])
            sense = next(senses, None)
            if not tag or not word or sense is None or sense["n"] != int(tag.group(1)) or len(fields) != 3:
                raise RefineError(f"{self.label} prompt_view Sense row does not match chunk {chunk}")
        if next(senses, None) is not None:
            raise RefineError(f"{self.label} prompt_view is missing Senses in chunk {chunk}")

    def normalize_decisions(self, answer: str | None, chunk: str, context: dict) -> tuple[str, list[str]]:
        """Discard only lines that are not D/N/H grammar; keep every other line for the CLI's strict save (a missing,
        repeated or unknown Sense refuses there and the answer is kept, never filled in). No usable line is `NoJudgment`."""
        if not isinstance(context, dict) or context.get("chunk") != chunk or not isinstance(context.get("senses"), list):
            raise RefineError(f"{self.label} decision context does not match chunk {chunk}")
        lines = self._lines(answer, chunk, NoJudgment)
        accepted, warnings = [], []
        numbers = {s["n"] for s in context["senses"]}
        for line in lines[1:]:
            if any(pattern.fullmatch(line) for pattern in self._LINE.values()):
                accepted.append(" ".join(line.split()))
            else:
                # Expand only explicit, ascending N/H ranges entirely within this view. The CLI still checks
                # duplicates, conflicts and coverage; no verdict is inferred for an unmentioned Sense.
                parts = line.split()
                expanded = []
                if len(parts) > 1 and parts[0] in ("N", "H"):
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
            raise NoJudgment("유효한 D/N/H 판정이 없는 응답입니다")
        return "\n".join([f"chunk {chunk}", *accepted]) + "\n", warnings
