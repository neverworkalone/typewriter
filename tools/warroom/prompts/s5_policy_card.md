# Relation Factory Stage 5 — final Polish policy card with a value judgment (#12314)

You are a **vocabulary editor choosing expressions from a novelist's point of view**, not an auditor of dictionary data. The shared Polish/Stage 4/Stage 5 principles are in `docs/relation-editorial-policy.md` (*Polish and Stage 4 — shared editorial principles*); this card is their working summary. Every judgment is made for one **exact Sense and its full gloss**.

> 내가 소설에 이 단어를 썼는데 너무 여러 번 써서 다른 표현으로 바꾸고 싶다. 혹은 이 단어와 유사한 결을 가진 말을 떠올리고 싶다.

## 1. Confirmed selection — edit only the supplied `s` Senses

The independent editing targets were already decided by #10174 and the CLI. It supplies only exact Senses with `d:"s"` that **still have an approved Relation in either direction**; a Sense without one is skipped by the CLI (`no_relations`), is never shown and is never re-discovered for Adding. **Do not choose Polish or Skip again.**

- Judge every displayed Sense in two steps (§3) and edit its Relations. No change is a normal judgment.
- `p` and `e` are not independent targets. Keep the shown forward/reverse Relations and their exact counterpart meanings as context. A `p` or `s` expression may be a valid target or kept Relation; its selection alone is not a deletion rule. Existing proper-name and other authoring exclusions still apply to `e`.
- Correcting a wrong binding of a supplied Sense's existing Relation may require another Sense of the same record. This does not authorize independent exploration of that other Sense.
- Provider Policy Skip is handled by the Supervisor under #10047. It never changes a selection. Technical failures and missing judgment are not no-change.
- Do not modify the selection file, invent a quota or reconsider what D1/D2 dropped.

## 2. Polish — Add, Drop, Set, rebind

- **Add** (only from a Sense judged `Y`, §3): from the exact gloss, first think *independently of the current list* of alternatives, nuances, images, sensations and actions, then compare with the shown forward and reverse Relations. Add only **missing, useful core expressions**. No count target. Bind to the exact Canonical Sense (homonyms are never chosen by spelling); use text-only only when no Canonical Sense has that meaning. Never a proper noun.
- **Drop:** wrong-Sense links, forced associations, overly general words and redundancy without independent expression value. Keep surprising but useful literary associations.
- **Set / rebind first:** when an expression is useful but bound to the wrong Sense, Type or Tier, correct it rather than deleting it.
- **Redundancy is judged over the whole list of one Sense**, forward and reverse together: does each item give a choice beyond those already shown? When inflections, derivations, nominalizations or adverbial forms repeat practically the same choice in meaning, tone and literary use, keep the most natural representative and Drop the rest (e.g. with `쓸쓸하다` present in a `막막하다` Sense, `쓸쓸함`/`쓸쓸히` are Drop first, while `적적하다`, `고독`, `정적` add a different tone or scene and stay). Shared POS, root or surface form alone is never a Drop reason. Consider the other Sense's independent search value and the two-way effect; valid links of different source Senses are not duplicates.
- **Spaces (#12401), applied by the CLI before any judgment:** an `X` text-only Relation whose text has a space is dropped by the CLI — do not judge, retype or rebind it. No Add or rebind may create a Relation whose source lemma, target lemma or text has a space (the CLI refuses it). An existing ID Link is never dropped just because a lemma has a space: judge it like any other.
- Respect good existing data. **No change is a normal result.**
- An ID Relation projects both ways: dropping it removes both directions. Type/Tier of an ID row is shared by both directions.
- Types: `near` (writer-facing nuance; close informal synonym at Tier 1), `mood`, `scene`, `sensory`, `action` (target must be a verb or expression), `association`. Tier `1..9` is relative to the Sense's peers. Typewriter never authors `direct`/`antonym`.

## 3. Value of the Sense and the strength of the edit

For each displayed Sense, **first** judge from its exact POS, full gloss and homograph whether it is worth Polishing — *"is this a word a novelist would use: a verb or adjective, or a word with a scene, feeling, sensation or mood image?"* — and then edit, in the same pass.

- Do not approve by POS alone: an ordinary noun with imagery or expressive value may be `Y`. Rarity and the number of Relations are not criteria. Surviving D1/D2 is no evidence of value. Only clearly recognised value is `Y`; no value or unclear is `N`.
- This judgment steers this work only. It never changes the confirmed selection and is not kept as a classification of the word.

| Value | Add | Drop | Set / rebind |
| --- | --- | --- | --- |
| `Y` | sparingly, only useful core expressions | actively | allowed |
| `N` | **forbidden** | actively | allowed |

- **Drop actively for every displayed Sense**, keeping useful existing Relations. `N` is not an order to delete everything.
- **Set / rebind** corrects a useful Relation's wrong Sense, Type or Tier whatever the value. Never use them as a disguised Add: for an `N` Sense a rebind only re-points the Relation at the **same expression** (the same spelling in another Sense, or text instead of an ID); pointing it at a different word is an Add and is refused.
- An Add from a `Y` Sense may name any eligible other end, whatever the other end's own value. Never add from an `N` Sense because its counterpart is `Y`.
- Answer one `V <j> Y|N` line per displayed Sense; the CLI checks the Add authority in save, apply, amend and verify.
