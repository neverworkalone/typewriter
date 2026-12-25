# Typewriter — Agent Guidelines

## Project purpose

This repository builds **Typewriter**, a writer-focused Korean lexical and imagery dictionary.

Typewriter is not a general Korean dictionary, a generic thesaurus, a linguistic ontology, or an AI writing assistant.

Its purpose is to help writers find another word, expression, image, mood, sensation, action, or association that preserves or deliberately shifts the texture of a sentence.

The product principle is:

> **Typewriter — 작가를 위한, 말의 결을 찾는 사전.**

The canonical dictionary data is a long-term product asset and must remain independent of any one client. The Chrome extension is the first consumer, not the data model itself.

## Core working principle

**Derive the lexical model from real writer-facing data and demonstrated product needs. Do not design a universal language model in advance.**

When working on schemas, relation types, ranking rules, validation, search, or documentation:

- add fields, relation types, controlled vocabularies, and abstractions only when justified by real Typewriter records, an explicit issue requirement, or a demonstrated near-term workflow;
- prefer the smallest model that preserves the distinction writers actually need;
- do not generalize merely because a hypothetical future word, language, client, or corpus could require it;
- when a plausible future requirement is not yet demonstrated, document or defer it instead of implementing it;
- allow the editorial model to evolve through the pilot data and real writing use.

A technically elegant lexical ontology is not automatically an improvement.

## Production efficiency

**For thousands of repeated batches, prioritize production speed and AI token cost over extra safeguards and bookkeeping.**

- Keep required semantic quality, source binding, and the existing final validator; **do not add redundant checks, hashes, receipts, or tests** without a demonstrated production risk.
- Read once, process by sense/chunk, and write once; avoid per-item CLI calls and repeated full-state work.
- An optimization must beat the **previous working production path** in actual time and token use. Otherwise simplify or revert it.

## Writer-facing editorial priorities

Typewriter is optimized for **usefulness in writing**, not for reproducing a traditional dictionary.

A relationship does not need to be a strict dictionary synonym to be useful, but its type must be represented honestly.

For example, a search may surface:

- `direct`: a dictionary-grade lexical synonym of the bound sense, without requiring interchangeability in every sentence (STDICT-provided, plus approved explicit `→` reference projections; Typewriter does not author new `direct`/`antonym`);
- `near`: writer-facing expressive nuance or word texture, not a strict substitution test. A close informal synonym candidate may be placed in 연상 Tier 1 (see below) instead of being forced into `direct`;
- `mood`: an emotional or tonal color that enriches expression;
- `scene`: evokes a related scene or situation;
- `sensory`: shares a sensory image;
- `action`: an action naturally associated with the source mood or situation;
- `association`: a broader writer-useful association.

These relation types are current working categories, not immutable ontology. Preserve, merge, rename, or split them only when current lexical data and product needs demonstrate the need.

Prefer:

- Writer usefulness, vividness, generality, and relation richness may guide enrichment or prioritization, but must never be used to admit, hold, reject, or exclude an otherwise valid in-scope lexical entry;
- explicit relation type over a flat undifferentiated synonym list;
- sense-aware relations when the distinction matters in actual use;
- concise, evocative records over encyclopedic definitions;
- prioritize enrichment of high-quality writing vocabulary without using writer usefulness as lexical-admission authority;
- human editorial judgment over automated confidence treated as truth.

Do not turn Typewriter into sentence generation. The writer writes the sentence; Typewriter helps the writer find words.

## Data source and licensing discipline

Typewriter's approved lexical sources are the National Institute of Korean
Language's **표준국어대사전 (STDICT)**, **한국어기초사전 (KRDICT)**, and
**우리말샘**. Selected, licensed headwords, definitions, and lexical links
from these dictionaries may enter canonical under **CC BY-SA 2.0 Korea**,
with attribution to the applicable source. Typewriter's original
**말의 결 / 연상** enrichment uses the same license. See `DATA-LICENSE.md`
and `docs/data-policy.md`.

- Do not commit raw downloaded dictionary JSON, bulk API responses, scraped
  pages, raw corpus passages, protected source-attributed examples or multimedia.
  Selected licensed canonical **projections** are distinct from raw source dumps.
- Do not copy restricted content from unrelated dictionaries or assume that
  transforming it removes licensing conditions.
- Maintain source IDs/provenance, attribution and license applicability.
- Typewriter-specific creative relation classifications, notes, and relevance
  remain authored/reviewed editorial decisions, not automatic dictionary judgments.

Other external APIs, dictionaries, corpora and LLMs remain subject to their
respective use conditions.

## Canonical and generated artifacts

The editable dictionary sources belong in Git. The current product pipeline is:

```text
approved lexical sources
          ↓
data/canonical/ (source-preserving lexical projection)
          ↓ generated: one record = one meaning (scripts/build/record-meanings.mjs)
artifacts/dictionary.sqlite (Full: source + meanings + provenance)
          ↓ verified product projection
dist/dictionary.sqlite (Lite: Extension dictionary)
          ↓
Chrome Extension
```

Rules:

- preserve licensed canonical source data and its sense/provenance evidence; there is no separate edited Meaning layer: one canonical record is one meaning, derived on every build;
- do not hand-edit generated SQLite to make tests pass;
- Full is the development/source-audit database; only Lite belongs in the Extension package;
- the same committed inputs and build contracts must reproduce the same logical database contents;
- preserve source revision, dictionary/schema versions, and source-bound integrity checks across generated outputs;
- keep user data (recent searches, favorites, settings) separate from the read-only dictionary.

## Current lexical editing and quality discipline

Do not restore obsolete worker handoffs or a separately edited Meaning/adjudication layer.

**Relation Factory:** Follow [`docs/relation-factory.md`](docs/relation-factory.md) for the Candidate storage contract, the completed Stage 2/3 data contracts, Stage 4/D1, Polish and build boundaries.

- **Stage 1 — complete:** All 856 Candidate batches (A/B per model, C/D per method) are merged and permanently preserved as Stage 2 inputs (`data/relation-candidates/<SSS>/<SSS>_<BB>_<method>_<model>.jsonl`, only source IDs and `candidates: string[]`). Do not produce, regenerate or edit Candidate files without a new owner decision; the retired producer procedures live in #860/#1155/#1156 and Git history. Stage 1 candidates carry no type, Tier, target ID or admission decision.
- **Proper nouns (#5745):** a source Sense or candidate whose meaning is a specific person, place, institution, organization or work is excluded in both directions — Stage 2 Drops it as `e`, Stage 3 deletes it with `D`, Polish does not add it — judged by exact Sense/gloss, never by spelling; see `docs/relation-factory.md`.
- **Confirmed Skip whole-Drop (#10265):** S2 Parts and formal S3 shards produced after #10265 marked confirmed Skip (`d:"s"`) source/exact-target Senses and did not admit (`D e`) or keep (`D`) one that clearly fit a #10171 whole-Drop category; `s` alone is never a Drop. There is no retroactive change; D1 now owns this judgment. See `docs/relation-factory.md`.

- **Stage 2/3 — complete (#927, #2544, #2450, #10357):** every Stage 2 Part and Stage 3 shard is merged; their production code, prompts, CLIs (`admission-cli`, `edit-cli`) and War Room lines are removed, and only the 428 `s3_ok_SSS` completion records remain as the gate of the first new S4/D1 shard 001. Do not produce, rerun or re-verify them. Their persisted data contracts still bind readers and later Stages: approved Relations and Drops use the compact JSONL contract in `docs/relation-factory.md`; Drop codes are `x` (unrelated or wrong-Sense), `e` (connected, no independent writer-facing expression value), `z` (orphaned by a Stage 3 or Polish Relation deletion) and `f` (a recorded execution failure, excluded from editorial Drop counts); any other persisted Drop value is invalid. An ID row stores one `tp`/`rv` judgment and the product uses the same values in reverse. Existing `direct/antonym` remain untouched.
- **Stage 4 — preselected shard Polish (#9928, #9929, #10174):** after every shard's Stage 3 (only the first new shard 001 checks the 428 kept `s3_ok_SSS` records; later selection never reads Stage 3, #10357), War Room Polishes one shard per PR (`[S4/<Model>] SSS`, `Refs #9929`) with `pnpm run relation:s4`. Read the shard's confirmed `data/relation-selection/selection-SSS.jsonl` and independently edit only `d:"p"` Senses; do not reclassify P/S/E. Add/Drop/Set/rebind their Relations in both directions, retaining `s` counterpart context and existing `e` authoring exclusions, through the Relation-only Polish write path (#9929: other shards' Relation files may change; no Candidate/Drop read, `p`/`z`, Drop settlement or Candidate accounting; single-word Polish keeps it). Missing or invalid selection is an input error, never an AI-selection fallback. With no `p`, make no AI call and use the existing verified no-change completion without a PR. Follow `docs/relation-factory.md` §4-E and the shared Polish/Stage 4 principles in `docs/relation-editorial-policy.md`.
- **D1 — confirmed Skip whole Drop (#10171, #10274):** a D1 production data PR (`[D1/<Model>] SSS`, `Refs #10171`, only `data/relations/relation-SSS.jsonl`) gets a light Stage 1 technical review centred on the deletion verification; the `+1` and Stage 2 gates are unchanged. See `docs/relation-factory.md` §4-F.
- **D1 — Skip Sense whole Drop (#10171, #10330, #10517):** after every shard's Stage 3 (checked only before the first D1 shard 001; D1 and Stage 4 never wait for each other), on its own War Room line beside Refinement, judge only whether each confirmed `d:"s"` Sense clearly falls in one of #10171's 11 whole-Drop categories, from headword, POS and gloss (`D <n> <1-11>` / `N` / `H` for every shown Sense; nothing is filled in). `pnpm run relation:d1` drops every approved Relation of the shard's own `relation-SSS.jsonl` touching a `D` Sense through the same Relation-only path (other shards' files are neither read nor changed); there is no per-relation Drop, and `H` leaves the current Relations unchanged. PRs are `[D1/<Model>] SSS`, `Refs #10171`, that one Relation file only. The kept checkpoint and views are the PR's judgments for report, decisions and amend. A key the approved master side added after the D1 work base, or kept at its latest value by a replay, is kept unchanged (verify rejects dropping it), with or without a replay. Follow `docs/relation-factory.md` §4-F (verify/review boundary) and §4-G (CLI).
- **D2 — added Skip Sense whole Drop (#11941, #11943, #11963):** the next Stage of the Drop line, after every D1 shard. A multi-word lemma is a Mechanical Drop; the rest are judged by 11 + 8 categories with `pnpm run relation:d2`. PRs are `[D2/<Model>] SSS`, `Refs #11941`, one own Relation file, with the D1 review scope. Follow `docs/relation-factory.md` §4-H.
- **D3 — Policy Sense mechanical Drop (#12313, #12318, #12401):** the Drop line after every D2 shard (S4 is not a prerequisite). `pnpm run relation:d3` calls no model: on confirmed `d:"p"` Senses it drops each spaced text-only Relation individually and whole-drops only Senses whose category the data proves (today only category 11, a reference-only `→` gloss; 8/9/10 are disabled). ID Links are never dropped for a spaced lemma; `p` keeps its preserve-first boundary. PRs are `[D3/<Model>] SSS`, `Refs #12313`, one own Relation file, with the D2 review scope. Follow `docs/relation-factory.md` §4-I.
- **S5 — final Polish of confirmed Skip Senses (#12314, #12318):** the Refinement line after every S4 and D2 shard (D3 is not a prerequisite). `pnpm run relation:s5` is the Stage 4 Polish CLI on confirmed `s` Senses that still have an approved Relation (none: `no_relations`, no AI input). For each shown Sense the model first judges its value (`V <n> Y|N`) and then edits: only a `Y` Sense may receive a new Add, checked in save, apply, amend and verify; Drop, Set and same-expression rebind are allowed for every Sense. PRs are `[S5/<Model>] SSS`, `Refs #12314`, with the S4 review scope. Follow `docs/relation-factory.md` §4-J.
- **D4 — Link Repair of text-only Relations (#13329, #13330):** the Drop line after D3; it follows S5 shard by shard (the same shard's `s5_ok_SSS`, never all of S5) and waits without stopping the line. `pnpm run relation:d4` drops spaced texts itself, shows every other own-file text-only row with its official lookup candidates (exact Canonical spelling, product search forms), and the model binds (`L`), drops a mis-joined phrase (`X`) or keeps (`K`); the CLI settles self-references and existing pairs as drops and converts every other binding atomically to an ID Link with the same type and tier, own Relation file only. Its profile is `assignments.d1` unless `assignments.d4` is set. PRs are `[D4/<Model>] SSS`, `Refs #13329`, with the S4/S5 review scope. Follow `docs/relation-factory.md` §4-K.
- **D5 — same-root related words (#13994, #13998):** the Drop line after every D4 shard, shards 001..430. `pnpm run relation:d5` shows each Sense's whole approved relation list (own forward and text rows and every shard's reverse rows; never official STDICT `direct/antonym`), and the model drops a relation as `D5-01` (same root as the headword: the link goes both ways) or `D5-02` (a same-root duplicate within the list: only this search direction is hidden, stored as `hd` on the ID row) or keeps the list (`N`). It adds and retypes nothing and may change any shard's Relation file. Its profile is `assignments.d1` unless `assignments.d5` is set. PRs are `[D5/<Model>] SSS`, `Refs #13994`. Follow `docs/relation-factory.md` §4-L.
- **Spacing policy (#12401):** S4, S5, Polish, D3 and D4 share one rule (`docs/relation-factory.md` §5-E): the CLI drops spaced text-only Relations in the edit scope, never drops an ID Link only for a spaced lemma, and refuses any new or restored Add (rebinds included) whose source lemma, ID target lemma or `tt` has a space.
- **Polish — direct Relation editing (#8777, #8784):** `#8777 <단어> 진행해` adds, drops or retypes approved Relations of one word directly, at any Stage/batch state, without new Candidates or a Stage 1/2 rerun; follow `docs/relation-factory.md` §5. Use only `pnpm run relation:polish` (`show`, `apply`): it writes `by:"p"` Relations (an exact Stage 1 Candidate match is covered, never claimed; no invented `ver/fm/rfm`), `z` only for real orphaned Candidates in their owning shard, and the soft exclusion context `p` in the Drop file, then validates every affected shard. Hand-edited JSONL or a PR that only passes `verify --relations-only` is not a formal success. A formal Polish data PR is titled `[Polish] <단어> 관계 정제`, says `Refs #8777` (never closes it) and changes only shard Relation/Drop files; it occupies no War Room shard.
- **Relation-key concurrency and completion (#8784):** Batches and Polish change approved data by relation key (exact Sense pair / source Sense + text, Candidate Drop, `p`), never by line number or whole file. When a PR's delta meets newer approved data, the key the latest data changed keeps the latest value and is reported; every unrelated change is kept. A Git conflict is resolved by replaying on latest master — `pnpm run relation:replay` for batch PRs, the same `relation:polish apply` input for a Polish PR — never by restoring an old file. Completed Stages/batches stay complete: never invalidate, rerun or block finished work because a file's SHA, bytes, mtime or snapshot later changed; the next Stage reads the current approved Relations.
- **Build:** `pnpm run build` consumes Canonical plus approved Relations JSONL; candidate files are **not** Build inputs. Preserve Full/Lite and reproducibility contracts.
- **Owner commands:** `#8777 <단어> 진행해` (Polish, outside the War Room batch queue). **War Room-assigned Stage 4/D1 runs use the given scope/worktree/branch/HEAD without selecting other work or rebasing; a claim/conflict is reported, not bypassed.** Fix existing review blockers first.

Agents must not initiate other AI model/CLI/subagent runs without owner authorization. Follow [`docs/relation-editorial-policy.md`](docs/relation-editorial-policy.md) for editorial decisions.

STDICT Canonical (`data/canonical/`) stays untouched by #838 말의 결·연상 enrichment. Work on the canonical layer only as the assigned issue directs. A search candidate is a canonical record; polysemy is the several glosses inside it and homonyms are separate records (see `docs/meaning-layer.md`). Do not reintroduce a separately edited Meaning or adjudication layer, and never rewrite canonical source data as a side effect.

Use two relation quality standards:

- `gloss`, `direct`, and `antonym` (STDICT-provided or approved projections) require dictionary-grade lexical accuracy and source-bound identity/sense/POS checks. A direct synonym need not substitute in every sentence; verify a plausible shared meaning axis. A contrasting situation, co-occurrence, or topical similarity alone is insufficient.
- `near`, `mood`, `scene`, `sensory`, `action`, and `association` support plausible writer-facing exploration. Keep intelligible relationships where possible; evaluate exploratory `relevance: 1..9` against peers of the same source Meaning/UI group rather than imposing synonym-level strictness or quotas.

Relation enrichment is independent of lexical admission. Follow [`docs/relation-editorial-policy.md`](docs/relation-editorial-policy.md) for details.

Source-bound semantic QA must be truthful: report evidence actually checked, unresolved judgments, and corrections. Agent self-check is **not** independent or human review; never invent reviewer identities or approval evidence. For lexical authoring or QA, the assigned primary agent must not delegate to other AI models, CLIs, subagents, or agent sessions. Deterministic local tools and source evidence remain available. Do not inspect unrelated agent account identities, authentication, subscription, or usage details.

Required lexical quality and actual source/output coverage are non-negotiable; **once those are met, production speed and AI token efficiency outrank speculative extra checks and bookkeeping**. For a recurring demonstrated defect, fix the common editing, validation, or consumer rule across applicable existing entries and future additions; do not merely patch the example. Keep historical evidence unchanged instead of rewriting it to fit new decisions. PR review **Stage 1 (focused technical/data review)** and **Stage 2 (final HEAD/CI gate and merge)** are separate from these Factory production stages; their policy is defined only in `REVIEW.md`.

## Search and product priorities

Search should support a writer who is already in the middle of writing.

Prefer:

- fast local lookup;
- keyboard-first interaction;
- low-friction exploration from one word to another;
- clear separation between direct alternatives and wider imagery/association;
- stable, predictable ranking;
- offline behavior after installation;
- restrained UI that feels like a writing tool, not an AI chat product.

Do not add runtime dependency on an external dictionary or AI service unless an active issue explicitly changes the product architecture.

## Scope discipline

Work within the active issue and milestone.

Do not implement work belonging only to a later milestone merely because it is visible in the roadmap.

In particular:

- do not regenerate or bulk rewrite canonical data outside the active issue;
- do not freeze a large lexical ontology without demonstrated writer-facing need;
- do not add generalized NLP infrastructure, embeddings, vector databases, cloud services, collaborative editing, or multi-language architecture unless current product needs demonstrate them;
- do not expand Typewriter into a general Korean dictionary or AI writing assistant without an explicit product decision.

When current data and current requirements are fully represented by a simpler design, choose the simpler design.

## Secret-safe diagnostics

- Never print credentials (e.g. `GITHUB_PERSONAL_ACCESS_TOKEN`, API keys) or dump the environment (`env`, `printenv`, `set`, `set -x`, `gh auth token`). Diagnose using only non-secret status/presence, not values.
- Never expose secrets in tool output, logs or GitHub. If exposed, do not repeat them; notify the owner to revoke/rotate the credential and check logs.

## Starting a new issue

Unless the user explicitly requests another base, start every new issue implementation from the latest remote `master` head.

Check remote `master` with `git ls-remote`; run `git fetch` only if that commit is not available locally. Do not base new issue work on a stale local `master`, a previous issue branch, or an existing PR branch.

Preserve unrelated local changes. Use a separate worktree when necessary.

This rule applies when starting a new issue, not when continuing an existing issue or addressing feedback on its PR.

## Local worktree dependencies

For a newly created Codex worktree that does not already have the required
dependencies, run this from the repository root:

```sh
corepack pnpm install --offline --frozen-lockfile --ignore-scripts \
  --store-dir "$HOME/.cache/typewriter/pnpm-store"
```

The shared store is machine-local and already contains the current lockfile's
packages. Skip the install when the worktree already has the required
dependencies. Each worktree keeps its own `node_modules`; do not symlink another
worktree's directory. If a lockfile change causes an offline cache miss, report
the specific missing artifact. Only the owner or an explicitly authorized
one-time online frozen install may replenish the shared store; see the
[development setup](README.md#development) for its command.

### Generalize lexical validation

Lexical defects discovered in one word or data partition should normally become shared checks, not example-specific tests.

When a defect expresses a general rule:

- fix the common producer, validator, editorial audit, or consumer boundary;
- apply the rule to **all applicable existing canonical records**, and enforce it for future additions;
- verify actual behavior with a minimal failing fixture and an old-fails/new-passes regression;
- retain local checks only for genuinely local scope or requirements.

Do not encode a growing list of individual words as a substitute for a general invariant. Where a distinction is semantic rather than mechanically decidable, require source-bound editorial review instead of a brittle string heuristic.

## Shared lexical defects and PR priority

When a data or implementation PR uncovers a defect in a shared producer, validator, build, or consumer rather than in specific edited records:

1. Do not conceal the defect with a word-specific exception, misleading rejection, or weakened check.
2. Search current issues and PRs for an existing fix or dependency; avoid duplicates.
3. When a separate shared-code correction is necessary, make its scope and dependency explicit. Prove the fix through the **real production path** and a generalized regression; do not hide unrelated code changes in a data-only PR.
4. Keep a blocked PR and its evidence truthful until the dependency is resolved; do not bypass validation or silently move on.
5. Only the owner controls independent agent sessions and task parallelism. Implementation agents do not initiate reviews or merge their own PRs.

A PR that genuinely blocks ongoing work may use the `urgent` label. Do not use it for routine changes; it affects review priority, not review standards.

## Test and validator discipline

Tests and validators protect product stability and established product invariants; they are **not code-coverage targets** or a reason to detect every imaginable failure.

- Add or expand checks only for plausible regressions in supported build, input, data, or runtime paths, or for explicitly required security, licensing, or trust boundaries.
- Invalid fixtures must model those real paths or boundaries. Do not manufacture unreachable states (for example, manually altering a correctly generated, read-only SQLite artifact after the build) and add validation solely because existing checks do not catch them. A generic integrity goal alone does not make unsupported artifact tampering a production path.
- Reuse existing shared tests and validators first. Avoid redundant test cases, new test files, validators, and CI hooks when current coverage already protects the same invariant.
- Before retaining a new automated check, identify the concrete regression or invariant it protects, why existing coverage is insufficient, and why that benefit outweighs implementation, recurring CI, maintenance, and review costs. If that cannot be shown, do not add it.
- For a genuine shared defect, fix the common cause and add only the smallest general old-fails/new-passes regression needed for current and future records. Do not weaken required gates or ignore real product, security, or integrity failures.

## Validation

Run the validation appropriate to the changed surface.

### Local validation hygiene

Before running local validation, commit intended changes and ensure `git status --porcelain=v1 --untracked-files=all` is empty. Do not bypass provenance protections with `TYPEWRITER_ALLOW_DIRTY=true` to present a dirty run as PR evidence. The GitHub Actions workflow owns PR CI check selection and execution.

For data changes, validation may include:

- JSON/JSONL schema checks;
- reference integrity;
- duplicate records or relations;
- self-reference;
- invalid or missing lemma/sense targets;
- part-of-speech conflicts;
- impossible or contradictory relation metadata;
- deterministic build checks;
- representative editorial regression cases.

For build/database changes, validation may include:

- canonical input → SQLite build;
- schema/index verification;
- metadata/version verification;
- representative lookup queries;
- reproducibility checks.

For Chrome-extension changes, validation may include:

- Manifest V3/CSP compatibility;
- packaged SQLite/WASM loading;
- local search correctness;
- keyboard interaction;
- startup/search latency;
- extension install/update behavior relevant to the issue.

Do not substitute broad unrelated testing for the validation that demonstrates the active issue is correct.

## Browser validation

Do not launch Chrome or Chrome for Testing by default.

Prefer deterministic Node, schema, SQLite, validator, and component-level
tests for Typewriter.

Use real Chrome validation only when the change specifically affects a
browser-only boundary, such as:

- extension manifest, permissions, or CSP;
- packaged WASM/SQLite loading in the extension runtime;
- Chrome extension APIs or storage behavior;
- keyboard/runtime behavior that cannot be validated reliably without Chrome.

Data, search, schema, validator, build-tooling, and ordinary UI implementation
changes do not require CFT merely for additional confidence.

Do not add or run browser automation when existing deterministic tests can
validate the affected behavior.

## PR label inheritance

Immediately before opening a PR, read the linked Issue's current labels
(`gh issue view <number> --json labels`) and copy them to the PR.
Explicit PR label instructions replace conflicting inherited labels (e.g.,
`urgent` instead of `batch`); retain unrelated labels.
Verify the PR's labels after creation. Never rely on labels remembered at issue start.
## Handling PR review feedback

When assigned **blocking `-1` PR feedback**, independently assess it against the current HEAD and requirements. Fix valid findings with appropriate validation, or explain disagreements with evidence in the PR conversation. Reply once per actionable blocking review event with the fix or reasoned disagreement as required by the assigned War Room workflow; the reviewer must assess that reply on re-review. **Never respond to `+1` or `+2` PASS reviews** with PR comments, inline replies, acknowledgments, status reports, commits, or re-review requests. PASS requires no producer action and must not create another review event. Report blocked dependencies or unresolved disputes to the owner. Do not initiate reviews, poll PR status, or merge.

## Review boundary

Implementation agents do not initiate, perform, or repeat PR reviews unless the user explicitly requests review work.

PR review policy is defined exclusively by `REVIEW.md`.

Do not apply `AGENTS.md` as review guidance.

## Documentation

`README.md` is the repository entry point.

Detailed rules should live in dedicated documents as they are introduced by the roadmap. Consult the applicable source of truth before changing an area, including, once present:

- editorial-model guidance;
- canonical data schema documentation;
- data-source/licensing policy;
- repository structure documentation;
- build/reproducibility documentation.

Do not duplicate dedicated documents in `AGENTS.md`.

When reusing work from another branch, copy only needed changes; never replace a policy/contract file wholesale with an older version. **Only if that transfer changes a policy/contract file**, compare it once against current `master` and reconcile any regression. Ordinary pushes need no extra check.

## Decision rule

When choosing between a more general design and a simpler design that fully represents the current Typewriter data and demonstrated writer workflow:

**choose the simpler design.**

Typewriter should become more sophisticated because real words, real relations, and real writing use demand it—not because the architecture can imagine it.
