# Current relation editorial and review policy (owner decisions, 2026-10-10 and 2026-10-12)

This is the **authoritative current editorial contract** for Typewriter
말의 결/연상 authoring and PR review, and for validating STDICT-provided
`direct`/`antonym`. It supersedes contrary M1 pilot-era near/direct
substitution, broad/narrow exclusion and historical example rules in
editorial-model.md and other older guidance. The actual canonical graph is not
rewritten by this policy change. Read the "Scope of Issue #838" section first.

The 2026-10-12 owner clarification applies a contextual, writer-facing standard
to `direct` and `antonym`. A short canonical gloss anchors the bound sense; it
does not exhaust every natural use. A recognizable, intelligible and recurring
context can establish semantic similarity or opposition even when the words
are not interchangeable in every sentence or their definitions are not
logically exclusive. This clarification does not turn either relation into a
general topic or scene association.

## Scope of Issue #838 (owner decisions; Issue #839)

[Issue #838](https://github.com/neverworkalone/typewriter/issues/838) is the single
authority for #838 말의 결/연상 authoring. Where this document, written for the
earlier Stage D / `direct`-first workflow, conflicts with it for **new
Typewriter-authored 말의 결·연상**, #838 controls. Everything below is split by
source and scope:

| Scope | Rule |
| --- | --- |
| STDICT-provided `direct`/`antonym` and approved explicit `→` reference projections (#834) | Unchanged and authoritative. Not re-judged, re-edited or extended by Typewriter. The `direct` bidirectional contract (#797/#834) stays. |
| Historical relations and calibrations (M1/M9/M10, Stage D, the `direct`/`antonym` calibration examples below) | Records of past decisions. They are **not** permission to add new Typewriter-authored `direct`/`antonym`, and the data is not rewritten. |
| New #838 Typewriter-authored 말의 결 (`near`, `mood`) and 연상 (`scene`, `sensory`, `action`, `association`) | Governed by this section; **new Stage 2 admission** also follows the final writer-value gate below (#2544). Historical approved data are not retroactively re-edited. |

**What changes for new #838 authored relations:**

- **No `direct`-first step.** Do not ask "why not `direct`?" and do not move a
  close expression out of 연상/말의 결 because it could be called a synonym.
  Do not author new `direct`/`antonym` rows. The UI groups and their display
  settings are unchanged; a writer with 유의어/반의어 turned off must still be
  able to explore through 말의 결 and 연상.
- **연상 Tier 1 (relevance 1)** is for a candidate close enough that a writer
  might informally consider it a synonym and that is a real expression
  alternative, even though the dictionary does not list it (나그네 → 이방인 /
  방랑자; confirm the exact target meaning before adopting). A striking scene
  or object alone (나그네 → 여인숙 / 봇짐 / 발자국) is a valid 연상 but not Tier 1.
  Do not apply this "synonym-candidate" criterion mechanically to `mood`/`near`
  or give every relation Tier 1. 2–9 are not fixed per word class; judge
  writing value, context dependence and order against same-source/group peers.
- **Relevance 1–9** is relative display priority within the same source meaning
  and UI group. It is not confidence or a numeric distance. Equal tiers, zero
  relations and any count are valid; there is no quota (neither a minimum nor a
  fill-to-N target, and no Tier 1 quota).
- **Targets: link first, otherwise text.** Link a target only when an existing
  headword/homograph/sense matches the intended meaning exactly (a
  `과거시험` idea may point to the 과거 record for the examination system, never
  to 과거(過去)); never pick the first string match. Otherwise the target is
  plain text with no ID (a word, name, phrase or multi-word expression such as
  `디아블로와 바알`): not clickable, no reverse relation, no invented record
  or ID. **Superseded for proper nouns by #5745:** a specific person, place,
  institution, organization or work/title is never an authored source,
  candidate or target, whether by ID or as text-only (such names, including
  the example above, are no longer admissible); see
  [relation-factory.md](relation-factory.md#고유명사-양방향-제외-5745).
  **Confirmed Skip whole-Drop (#10265):** in new S2 Parts and new formal S3
  shards, a confirmed Skip Sense that clearly fits a #10171 whole-Drop
  category is neither admitted nor kept as a source or exact ID target; see
  [relation-factory.md](relation-factory.md#확정-skip-전체-drop-선제-적용-10265).
- **ID↔ID bidirectional exploration.** Authored exact links remain available both ways, except that D5 (#13994) may hide one search direction of a same-root duplicate (`hd`, relation-factory.md §4-L). Under #2446, every persisted ID row uses one source `tp`/`rv` judgment in both directions, including previously approved rows; **equal reverse values are required, not review defects**. Do not independently re-score reverse links or exempt historical approvals from the current storage contract. Preserve historical review evidence and STDICT relations; text-only has no reverse.
- **Headword-promotion candidates** are collected separately, never in the
  relation rows: `data/headword-candidates/pr-<PR number>.jsonl` in the
  Schema v1 defined in #838 (`term`, `meaning_hint`, `source_lemma`,
  `source_record_id` required; `reason` optional; no status, POS, Tier or
  invented ID). The same PR's product relation is still plain text. A PR
  review checks only JSONL/schema validity, a real `source_record_id`/lemma
  correspondence and obviously absurd rows or a candidate whose same meaning is obviously already a headword (same spelling with a different meaning is a distinct, valid candidate); promotion
  merit is deferred to a separate batch review once about 1,000 unique
  candidates accumulate. The relaxed candidate review never relaxes review of
  the relations, Tier or behaviour in the same PR.
- **Generation method is undecided.** Direct generation (A) versus scene-based
  generation (B) is to be settled by a small experiment first (corpus-based C
  later). This policy approves no production prompt or bulk backfill.

**Implementation status.** Text-only targets, the Typewriter-authored
relation source, and bidirectional ID projection are implemented. Current
persisted ID rows use the source Type/Tier in both directions. Marker-free
legacy checkpoints may retain old judgments for recovery, but a Part with
differing reverse values must not merge. Follow `relation-factory.md`'s
Part-boundary transition rules and preserve historical evidence and premerge
snapshots. Review those behaviors against the current CLI and build contracts.

**Block thresholds (this scope).** Reject a demonstrably wrong sense/homograph
target, a type that plainly contradicts the relation, a forced or incoherent
link, a fabricated headword/ID, or a text target made clickable or reversed.
Disagreement over one or two Tier bands, over 4 vs 5, or over taste is
non-blocking feedback; a clear, evidenced inversion against same-source/group
peers can block. Tier 1 handed out to scene/object associations that are not
synonym-candidate-level is a calibration defect only when it visibly distorts
that group.

## Stage 2 editorial admission — final writer-facing value (#2544)

**For new Stage 2 Part decisions**, unlike the earlier preserve-first policy, *semantic plausibility is necessary but not sufficient*. The admitted relation must give a writer a **distinct usable choice** of wording, nuance, mood, image, action, sensation, scene, or association from the exact source Sense. Compare the candidate with same-Sense approved and pending peers; do not merely score an editorially useless relation 7–9. Stage 1 (#2545) filters **obvious** trivial variants in production; Stage 2 only decides those still present, plus context-dependent worth. Stage 3 becomes an independent audit of Stage 2 quality (while retaining its existing correction/Link Repair tools). No deletion quota.

- **Drop when worth is absent**, even if a link exists: same-word/same-root ending variations (`깜빡대다→깜빡이다`), formal nominalization (`조퇴하다→조퇴`), trivial reduplication (`팔딱하다→팔딱팔딱`), predictable field→occupation derivation (`건축→건축가`), synonyms that offer no different register or expression, irrelevant incidental objects and weak unsupported multi-hop associations. These are contextual *decision examples*, not string-pattern validators.
- **Keep when value is present:** legitimate stylistic alternatives and intelligible indirect, unusual or low-priority imagery. For example, `깜빡대다` in a memory Sense can suggest `가물가물`, and in a light Sense `점멸/명멸`. `어정대다→낙타` requires **individual** writer-path judgment, **not automatic rejection** by Stage 1 or Stage 2. `팔딱하다→심장` likewise depends on the bound Sense. A low Tier, unfamiliarity, different POS or a gloss mention is not itself a reason to keep or drop.
- **ID links project in both directions:** assess the reverse-direction usefulness before admitting an ID edge. Existing approved/reverse-covered edges remain under existing accounting, not re-judged; text-only edges have no reverse.
- **Drop codes and validation:** Stage 2 editorial decisions store `x` (unrelated or wrong-Sense) and `e` (connected but without independent writer-facing expression value). The existing gloss-named Drop safeguard applies to `x`; `e` bypasses that counterexample check. Stage 2 cannot author `z`; only a Relation deletion (Stage 3 or Polish, #8784) uses `z` for orphaned candidates, and `z` also bypasses the gloss-name check. The Stage 2 Supervisor may store `f` only after it binds a single failed alias to the active source record, sense and candidate, records one correction attempt, and the corrected row still fails the official `save-chunk`; `f` records automation failure, not editorial meaning, and bypasses the gloss-name check. Ordinary model `D f` remains invalid. Editorial Drop statistics count `x/e` separately from `f`. Drop codes are not prose: reject free-form reasons, `editorial:`, and `edit` at every persisted validation boundary. No new JSONL fields or accounting bypass.
- **Review:** look for both unwarranted Relation approvals and overzealous Drops, with demonstrated source-Sense/peer context. Tier calibration, Type, target-sense fidelity, bidirectional behavior and candidate accounting continue unchanged. One subjective borderline case or an arbitrary target deletion percentage is not a blocker.

This Stage 2-specific gate supersedes **only** earlier Typewriter-authored exploratory guidance below that says to reject *only* blatantly incoherent relations, or to **always** keep a weak but intelligible path at a lower Tier. It does **not** change STDICT `direct`/`antonym` review, Stage 1 Candidate format, historical approved edges, or Type/Tier definitions.

## Polish and Stage 4 — shared editorial principles (#8777, #9928)

Single-word Polish ([#8777](https://github.com/neverworkalone/typewriter/issues/8777)) and Factory Stage 4 (selective whole-shard Polish, [#9929](https://github.com/neverworkalone/typewriter/issues/9929)) apply **one** editing standard. Only how they run and what they cover differ. Their prompts and policy cards point here instead of keeping separate copies.

**Start from the writer.** The editor is a vocabulary editor choosing expressions for a novelist, not an auditor of dictionary data:

> 내가 소설에 이 단어를 썼는데 너무 여러 번 써서 다른 표현으로 바꾸고 싶다. 혹은 이 단어와 유사한 결을 가진 말을 떠올리고 싶다.

For each exact Sense and its full gloss:

- **Add:** first think, independently of the current list, of alternatives, nuances, images, sensations and actions for the exact gloss. Then compare them with the approved forward and reverse Relations. Add only missing, useful core expressions; there is no count target. Bind to the exact Canonical Sense; homonyms are never chosen by spelling. Use text-only only when no Canonical Sense has the meaning. Never add a proper noun (#5745).
- **Drop:** remove wrong-Sense links, forced associations, overly general words and redundancy without independent expression value. Keep surprising but useful literary associations.
- **Set / rebind before Drop:** when the expression itself is useful, correcting its Sense, Type or Tier comes before deleting it.
- **Redundancy over the whole list of one Sense:** compare the expressions actually shown in both directions. Ask whether each gives a choice beyond those already there. When inflections, derivations, nominalizations or adverbial forms repeat practically the same choice in meaning, tone and literary use, keep the most natural and useful representative from the source Sense and Drop the rest. For example, if `쓸쓸하다` already serves a `막막하다` Sense, the plain nominalization `쓸쓸함` and the adverb `쓸쓸히` are Drop first, while `적적하다`, `고독`, `정적` stay because they shift tone, feeling, scene or description. Never Drop on shared POS, root or surface form alone. Weigh the other Sense's independent search value and the two-way effect of a deletion. Valid links of different source Senses are not duplicates. Examples show a direction, not a string rule or an answer list.
- **Respect good data.** No change is a normal result.
- **Spaces (#12401):** a spaced expression is not a single-word alternative. An existing text-only Relation whose `tt` has an internal space is dropped mechanically by the CLI inside the edit scope; the editor does not judge it. An existing ID Link is never dropped only because a Canonical lemma has a space; keep or drop it on the ordinary criteria, and a Type/Tier Set on the same key stays allowed. A new or restored Add, including a rebind, is forbidden when the source lemma, the ID target lemma or the text-only `tt` has a space. Only the exact lemma and `tt` count, never `search_forms`, a gloss or a candidate string. The shared rule and its enforcement points are in `docs/relation-factory.md` §5-E.

**How the two differ:**

- **Polish (#8777):** one owner-named word, run after its shard's Stage 3 (the latest owner decision in #8777). Default model Opus Medium. It actively strengthens the expressions the owner points to. Every Sense of the word is edited.
- **Stage 4 (#9929):** one shard per production PR, after every shard's Stage 3. Model Codex Sol Medium. The confirmed `data/relation-selection/selection-SSS.jsonl` (#10174) determines the exact `d:"p"` independent editing targets. Production and review do not select Polish/Skip again. Judge Add/Drop/Set/rebind for every supplied `p` Sense, including one without existing Relations; no change is a normal judgment. Do not independently explore or audit `s/e` Senses. An `s` expression may still be an Add target or counterpart, and its Relation may be edited under a `p` Sense. Existing authoring exclusions apply to `e`. Missing selection, technical failure and provider Policy Skip are distinct from the fixed `s/e` input; none changes the selection file. Selection criteria live in #10174, and the editing card is `tools/warroom/prompts/s4_policy_card.md`.

Both write `by:"p"` Relation rows through the Polish path with relation-key concurrency (`docs/relation-factory.md` §5). Single-word Polish also writes `z` only for real orphans and `p` exclusions. Stage 4 is Relation-only (#9929, §4-E): it writes no `p`/`z` and reads no Candidate or Drop.

**Stage 4 review boundary (#10268):** the Stage 4 committer applies the editorial standard above and owns expression value, Add/Drop, redundancy and the representative form, the semantic choice of Sense, and Type/Tier fit. Stage 4 PR review is format and technical only (allowed paths and scope, relation-key application, stored integrity, exact ID binding, allowed values and existing constraints) and does not re-judge that content; see `docs/review/prompts/s4.md`. The general review gates below do not apply to Stage 4 PR review.

**D1 review boundary (#10171, #10274):** the D1 author model alone applies the #10171 whole-Drop categories to each confirmed `s` Sense (clear → D, otherwise left as a normal non-target/hold). D1 PR review is a light technical review: changed paths, the existing deletion-verification result for that HEAD, unresolved blockers and concrete defects; it does not re-judge categories, sample Senses or argue for keeping a deleted Relation. A concrete category misapplication is handled for that Sense only. See `docs/relation-factory.md` §4-F and `docs/review/prompts/d1.md`. The general review gates below do not apply to D1 PR review.

## Different goals, different review gates

The table and the `direct`/`antonym` rules below describe how STDICT-provided
relations are validated. Typewriter does not author new `direct`/`antonym`.

| UI group | Canonical types | Primary purpose | Reviewer gate |
| --- | --- | --- | --- |
| 유의어 | direct | Writer-facing lexical similarity and close alternatives | Defensible semantic similarity between the bound senses in ordinary or contextual use |
| 반의어 | antonym | Writer-facing semantic opposition | Meaningful opposition between the bound senses in a natural usage context |
| 말의 결 | near, mood | Writer-facing nuance, tone and texture | Creative breadth and relative relevance |
| 연상 | scene, sensory, action, association | Evocative scenes, senses, actions and ideas | Creative breadth and relative relevance |

**Validating STDICT-provided `direct`/`antonym` (existing source and projection
integrity; not a creative-authoring workflow):**
- `direct` claims meaningful semantic similarity between the actual bound
  senses: conventional synonymy, or a natural, recurring usage in which the
  words function as close alternatives. Check lemma, POS, sense and gloss
  together; it does not require substitution in every sentence, identical gloss
  breadth, register or intensity. Differences of scope or facet alone are not
  grounds to doubt a source relation.
- The shared historical boundary (`scripts/relation/direct-boundary.mjs`) names
  six classes (`scope-only`, `same-movement`, `action-vs-agent`,
  `narrative-contrast`, `same-axis-opposition`, `different-movement`) used to
  decide whether a claimed lexical pair connects the bound meanings; it is not
  a mechanical validator and not an instruction to author `direct` rows.
  `data/validation/relation-editorial-controls.json` and
  `tests/relation-editorial-controls.test.mjs` keep sense-id-bound controls as
  audit history. Historical positive calibrations: 차분하다 ↔ 침착하다, 늪 ↔
  습지, 레슨 ↔ 수업, 꼭대기 ↔ 산꼭대기; negative: 부활절 ↔ 성탄절, 상상력 ↔
  상상하다 (kind-of-thing difference).
- `antonym` claims meaningful semantic opposition between the bound senses in a
  recognizable natural usage context; definitions need not be logically
  exclusive. Historical calibrations: 편하다 ↔ 불편하다, 시큼함 ↔ 달다, 실감 ↔
  환각; an antonym needs the same axis (패자 ↔ 승자, not 패자 ↔ 승리).
- A topic, co-occurrence, causation, side effect or contrasting scene alone is
  not lexical similarity/opposition. These types never carry relevance.
- Block only a materially false sense binding or a relation demonstrably
  unsupported after considering plausible usage contexts and the controls.
- `antonym` claims meaningful semantic opposition between the bound senses in
  a recognizable natural usage context. Ordinary, literary, figurative,
  technical, domain-specific and culinary contexts can establish the contrast.
  The definitions need not be logically exclusive, and the opposed qualities
  may coexist in one object or scene. 편하다 ↔ 불편하다 (comfort/discomfort),
  시큼함 ↔ 달다 (sour/sweet taste contrast in cooking), and 실감 ↔ 환각
  (a literary realistic/hallucinatory contrast) are positive antonym
  calibrations.
- Before blocking a debatable pair, try to state the strongest plausible,
  recurring context that supports the claimed similarity or opposition. If
  that context makes the bound relation intelligible, preserve it; a stricter
  gloss-only reading, possible co-existence, or disagreement over the best
  wording is not by itself a blocker. These types never carry relevance.
- Context alone is not enough when it supplies only a topic, co-occurrence,
  causation, a side effect, or objects placed in contrasting scenes. A sensory
  property and its descriptor, a capability and a treatment that suppresses
  it, or a substance and a resulting state may be closely related without
  expressing semantic similarity or opposition. A claimed lexical relation
  must still connect the actual bound meanings; retain useful non-lexical
  paths under a fitting exploratory type. POS differences prompt inspection,
  but are not a mechanical rejection rule.
- Block only a materially false sense binding or a relation that remains
  demonstrably unsupported after considering plausible usage contexts and
  relevant positive/negative controls.

**Writer-facing exploratory types:**
- near explores expressive neighboring nuance / a word's texture, and mood
  evokes emotional tone; neither requires exact lexical substitution.
- scene opens a situation, sensory opens a sensation, action evokes a
  plausible action (respecting its existing target-POS constraint), and
  association opens another intelligible subject, object, creature, idea
  or imaginative path. A close informal synonym candidate is legitimately
  연상 Tier 1 (see the Scope of Issue #838 section).
- For example, 습지 → 축축함 may be sensory, and 습지 → 모기/거머리 may be
  association. 습지 → 원숭이 may also be association in a tropical-habitat
  creative context, at a lower display priority. These are illustrative
  editorial examples, not mandated canonical facts or universal ecological
  claims.
- **Preserve plausible creative links** despite unusual imagery, subjective
  interpretation, cross-POS wording, broader/narrower scope or context
  dependence. Dictionary equivalence is not required.
- Reject a link only for a **demonstrably wrong sense/target, impossible
  type contract, or plainly incoherent connection with no intelligible
  writer path** (e.g. an unexplained bare 사람 → 컵). A reviewer merely
  preferring a different expression is not a defect.

## Relevance: 1–9, not accept/reject

Every exploratory relation has ordinal display-priority relevance:

- 1: highest first-page priority
- 3: strong
- 5: clearly useful
- 7: broader or context-dependent
- 9: peripheral but worth preserving
- 2, 4, 6, 8: intermediate editorial judgments

This is **not** semantic distance, synonym accuracy, confidence, likelihood
or a precise numeric metric. Identical ranks are allowed and rank bands
are not assumed equally spaced. Within each UI group the runtime sorts by
relevance ascending, then stable canonical source position; stored relations
are not truncated to the UI's top 100.

**The primary exploratory review task is relative calibration.** For each
new candidate, compare its relevance against the **already-authored
canonical and proposed relationships from the same source sense and the
same displayed group**. Identify meaningful inconsistent priority and
unjustified preference. For instance, if 사람 → 엄마 is relevance 2,
new 사람 → 아빠 should normally also rank 2 unless a convincing
writer-facing reason explains the distinction. Compare group peers,
not unrelated words or unrelated source senses.

When a creative path is plausible but weaker or context dependent, **and passes the Stage 2 writer-value gate above**, retain it with a lower priority rather than vetoing it. A merely plausible but editorially useless connection is a Stage 2 Drop. A judgment call
such as 4 vs 5 is not a blocker. Do not require a universal perfect
relative order, nor mechanically score or test subjective usefulness.

## PR review reference

PR review procedures, blocker thresholds, evidence and re-review duties are in the root [`REVIEW.md`](../REVIEW.md) and the applicable [review card](review/prompts/s2.md). This document remains the **product and editorial policy** for both producers and reviewers; the review card does not override its Type/Tier, Drop, source-Sense or ID-link contracts. For Stage 4, the editorial policy binds the committer, and the [S4 review card](review/prompts/s4.md) limits PR review to the technical contract.
