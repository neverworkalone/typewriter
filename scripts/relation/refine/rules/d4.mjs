// D4 rule (#13329, #13330): Link Repair of the shard's own text-only Relations. Every approved Typewriter-authored
// text-only row of `relation-SSS.jsonl` is a target, whatever the confirmed selection of its source Sense. The only
// changes are the drop of a target row or its conversion to an ID Link (the same type and tier); nothing else is read for
// writing and no other file is written. Other shards' Relation files are read only to find an existing ID pair.
//
// Order of judgment (#13329 §3), split between code and the model:
// 1. A text with an inner space is dropped by the CLI before anything else (`spacedTextOnly`, #12401).
// 2-3. `prepare` shows every other row with its candidates: the exact Canonical spelling (`sameSpellingTargets`, the
//    S4/S5 `lookup`) and the product's generated search forms (`generated_surface_forms`, the build's surface-form
//    projection). A search rank never binds a row.
// 4-6. The model binds a row to one exact Sense (`L`), drops a mis-joined phrase (`X`) or keeps it (`K`). A Sense that
//    is not a shown candidate must come from the official lookup of the form the model restored (`L <n> <sense> <form>`).
// 5. `apply` settles each binding deterministically: a Sense of the source's own record is a self-reference (drop), an
//    ID pair that already exists anywhere (or an official STDICT relation) is a duplicate (drop, the existing link
//    stays), and a binding the shared rules refuse (spacing #12401, an excluded `e` end, an `action` target POS) keeps
//    the row. Every other binding is one atomic conversion: drop the text row, add the ID row with its type and tier.
//
// The engine is the shared Refinement core and Drop CLI (keyed, Relation-only, own file only). The judgments are kept
// with the views they were made on (`keepDecisions`), like D1: report, decisions, amend and verify read them.
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';

import {
  ACTION_TARGET_POS, AdmissionVerifyError, normalizeCandidate, sameSpellingTargets,
} from '../../admission.mjs';
import {
  buildSurfaceFormProjection, loadSurfaceFormExceptionManifest, loadSurfaceFormReviewManifest,
} from '../../../inflection/surface-form-projection.mjs';
import { exclusionKey, parseRelationJsonl } from '../../persisted-jsonl.mjs';
import { addSpacingProblem, discardStaged, loadCanonical, scanTouching, spacedTextOnly, stageText } from '../../polish-cli.mjs';
import { escapeField, fail, gitHead, RefineInputError, viewDigest } from '../core.mjs';
import { diffSize, latestKeys, ownEntries } from './d1.mjs';
import {
  amendTargets, assertCleanSources, dataStatus, loadSelection, opsBetween, planOps, prState, revisionReader, writePlanned,
} from './s4.mjs';

export const label = 'D4';
export const scratch = 'relation-d4';
export const keyed = true;
export const crossShard = false;
export const relationsOnly = true;
export const keepDecisions = true;
export const inputPaths = ['data/relation-selection'];
// A chunk weighs its rows and their candidate Senses (one prompt line each); a record is never split.
export const chunkBounds = { minimum: 200, maximum: 300 };
export const scopedRow = null;
export const scopedName = null;

const VERDICTS = new Set(['L', 'X', 'K', 'P']);
const ORIGINS = { d: 'direct', s: 'search' };
const SENSE_ID = /^w\d+-s\d+$/u;
const keyOf = (row) => exclusionKey(row);
const keyName = (key) => key.replaceAll('\u0000', '|');
const ownRelationFile = (shard) => `data/relations/relation-${shard}.jsonl`;
const relationFile = (shard) => `data/relations/relation-${shard}.jsonl`;
const textKey = (sense, text) => keyOf({ source_sense_id: sense, text: normalizeCandidate(text) });
const pairKey = (a, b) => keyOf({ source_sense_id: a, target_sense_id: b });
const sha256 = (text) => (text === null ? null : createHash('sha256').update(text, 'utf8').digest('hex'));
const byKey = (a, b) => (a < b ? -1 : a > b ? 1 : 0);

export const usage = `Usage:
  node scripts/relation/d4-cli.mjs prepare --shard SSS
  node scripts/relation/d4-cli.mjs read-chunk --shard SSS [--chunk NNN [--record <record_id>]] [--out <file>]
  node scripts/relation/d4-cli.mjs refresh-pending --shard SSS
  node scripts/relation/d4-cli.mjs lookup --text <form>[,<form>...]        # Canonical and search-form Senses of a form
  node scripts/relation/d4-cli.mjs save-chunk --shard SSS --in <decisions.txt>
  node scripts/relation/d4-cli.mjs save-chunk --shard SSS --chunk NNN --in <decisions.txt> --expect-view-sha256 <hash>
  node scripts/relation/d4-cli.mjs salvage-chunk --shard SSS --chunk NNN --in <answer.txt> [--keep <settled.txt>] --expect-view-sha256 <hash>
  node scripts/relation/d4-cli.mjs apply --shard SSS
  node scripts/relation/d4-cli.mjs report --shard SSS [--out <file>]
  node scripts/relation/d4-cli.mjs decisions --shard SSS --base <sha> [--senses <id,...>] [--out <file>]
  node scripts/relation/d4-cli.mjs amend --shard SSS --base <sha> --in <delta.txt>
  node scripts/relation/d4-cli.mjs verify --shard SSS --base <sha> [--judgments <worktree>]   # the D4 plan of the kept judgments, nothing else

D4 (#13329) repairs the text-only Relations of this shard's own Relation file. A spaced text is dropped by the CLI. A chunk
answer is "chunk NNN" and then exactly one verdict for every shown row T<n>:
  L <n> <sense_id> [<form>]   bind to that Sense: a shown candidate, or a Sense of the official lookup of <form>
  X <n> [<n>...]              a mis-joined phrase (written as one word, several words in normal spacing): drop
  K <n> [<n>...]              keep the text-only row
apply settles a binding: a Sense of the source's own record or an existing ID pair drops the row; a binding the shared
rules refuse keeps it; any other binding converts it to an ID Link with the same type and tier.
An amend delta is "amend" and then L <source_sense_id> "<text>" <sense_id> [<form>] | X <source_sense_id> "<text>" |
K <source_sense_id> "<text>" lines.`;

// ---- lookup: the exact spelling and the product's generated search forms ---------------------------------------

// One projection per Canonical index: the build's surface-form projection with the same manifests.
const projections = new WeakMap();

async function surfaceForms(index) {
  if (!projections.has(index)) {
    projections.set(index, (async () => {
      const [exceptionManifest, reviewManifest] = await Promise.all([loadSurfaceFormExceptionManifest(), loadSurfaceFormReviewManifest()]);
      const { rows } = buildSurfaceFormProjection([...index.byId.values()], { exceptionManifest, reviewManifest });
      const forms = new Map();
      for (const row of rows) {
        const form = normalizeCandidate(row.form);
        if (!forms.has(form)) forms.set(form, []);
        forms.get(form).push(row.sense_id);
      }
      return forms;
    })());
  }
  return projections.get(index);
}

const candidateOf = (origin, found) => ({ origin, sense_id: found.sense.id, record_id: found.record.id,
  lemma: found.record.lemma, homograph: found.record.homograph_no ?? null, pos: found.sense.pos, gloss: found.sense.gloss });

/** Every Sense a form names: its exact Canonical spelling (`d`), then the generated search forms (`s`), each once. */
export async function candidatesFor(form, index) {
  const seen = new Set();
  const result = [];
  for (const record of sameSpellingTargets(index, form)) {
    for (const sense of record.senses) {
      if (seen.has(sense.sense_id)) continue;
      seen.add(sense.sense_id);
      result.push(candidateOf('d', index.senses.get(sense.sense_id)));
    }
  }
  for (const id of (await surfaceForms(index)).get(normalizeCandidate(form)) ?? []) {
    if (seen.has(id) || !index.senses.has(id)) continue;
    seen.add(id);
    result.push(candidateOf('s', index.senses.get(id)));
  }
  return result;
}

/** `lookup`: every candidate Sense of each form, as the chunk prompt shows them. */
export async function lookup(forms, root) {
  const { index } = await loadCanonical(root);
  const lines = [];
  for (const form of forms) {
    lines.push(`Q\t${escapeField(form)}`);
    for (const candidate of await candidatesFor(form, index)) lines.push(candidateLine(candidate));
  }
  return `${lines.join('\n')}\n`;
}

const candidateLine = (candidate) => ['C', candidate.origin, candidate.sense_id, candidate.lemma, candidate.pos, candidate.gloss]
  .map((field) => escapeField(String(field))).join('\t');

// ---- prepare -----------------------------------------------------------------------------------------------------

/**
 * One group per Canonical record whose Senses are the source of an own-file text-only row without an inner space. Each
 * row is one entry with its source Sense and candidates; a spaced row is the CLI's own drop and is never shown.
 */
export async function senseGroups(context) {
  const bySense = new Map();
  for (const row of context.ownRelations) {
    if (!('text' in row) || spacedTextOnly(row)) continue;
    if (!bySense.has(row.source_sense_id)) bySense.set(row.source_sense_id, []);
    bySense.get(row.source_sense_id).push(row);
  }
  const memo = new Map();
  const groups = [];
  for (const record of context.canonicalRows) {
    const senses = [];
    for (const sense of record.senses) {
      for (const row of bySense.get(sense.id) ?? []) {
        if (!memo.has(row.text)) memo.set(row.text, await candidatesFor(row.text, context.index));
        senses.push({ record, sense, row, candidates: memo.get(row.text) });
      }
    }
    if (senses.length) groups.push({ record, senses, relations: [], weight: senses.reduce((sum, entry) => sum + 1 + entry.candidates.length, 0) });
  }
  return groups;
}

export function renderChunk(groups, index, number, total) {
  let n = 0;
  const senses = groups.flatMap(({ senses: entries }) => entries.map(({ record, sense, row, candidates }) => ({
    n: ++n, record_id: record.id, sense_id: sense.id, lemma: record.lemma, homograph: record.homograph_no ?? null,
    pos: sense.pos, gloss: sense.gloss, text: row.text, type: row.type, tier: row.relevance,
    candidates: candidates.map(({ origin, sense_id, lemma, pos, gloss }) => ({ origin, sense_id, lemma, pos, gloss })),
    relations: [],
  })));
  return { chunk: String(number).padStart(3, '0'), total_chunks: total, sense_count: n, relation_count: 0, senses };
}

/**
 * Compact model input: `W` record (headword, homograph number or `-`) and `S` source Sense (POS, gloss) when they change,
 * `T<n>` a target row (text, type, tier), then its `C` candidates (origin `d`|`s`, Sense ID, headword, POS, gloss).
 */
export function renderPromptView(chunk) {
  const total = String(chunk.total_chunks).padStart(3, '0');
  const lines = [`chunk ${chunk.chunk}/${total} rows ${chunk.sense_count}`];
  const row = (...fields) => lines.push(fields.map((field) => escapeField(String(field))).join('\t'));
  let record = null;
  let sense = null;
  for (const entry of chunk.senses) {
    if (entry.record_id !== record) { record = entry.record_id; sense = null; row('W', entry.lemma, entry.homograph ?? '-'); }
    if (entry.sense_id !== sense) { sense = entry.sense_id; row('S', entry.pos, entry.gloss); }
    row(`T${entry.n}`, entry.text, entry.type, entry.tier);
    for (const candidate of entry.candidates) lines.push(candidateLine(candidate));
  }
  return lines.join('\n');
}

/** One record of a prepared chunk view (#10047), keeping the chunk's own row numbers. */
export function recordView(view, record) {
  if (!/^w\d+$/u.test(record ?? '')) fail('--record must be a Canonical record ID such as w123');
  const senses = view.senses.filter((entry) => entry.record_id === record);
  if (!senses.length) fail(`${label} chunk ${view.chunk} has no record ${record}`);
  return { ...view, sense_count: senses.length, senses };
}

// ---- decisions ---------------------------------------------------------------------------------------------------

/**
 * A saved decision: one shown row (`sense` its source Sense, `text`), its verdict (`L` bind, `X` mis-joined drop, `K`
 * keep, `P` Policy Skip of its record), the bound Sense, the form whose lookup gave it, its origin and the view digest.
 */
export function assertDecisionShape(decision) {
  const bound = decision.verdict === 'L';
  if (Object.keys(decision).sort().join(',') !== 'chunk,form,origin,sense,target,text,verdict,view'
      || typeof decision.sense !== 'string' || typeof decision.text !== 'string' || !VERDICTS.has(decision.verdict)
      || !/^[0-9a-f]{64}$/u.test(decision.view ?? '')
      || (bound ? !SENSE_ID.test(decision.target ?? '') || !['direct', 'search', 'restored'].includes(decision.origin)
        || (decision.form !== null && typeof decision.form !== 'string')
        : decision.target !== null || decision.origin !== null || decision.form !== null)) {
    fail(`${label} checkpoint has an invalid decision`);
  }
}

export const decisionIdentity = (decision) => [decision.sense, decision.text];

export function saveSummary(decisions, view) {
  const count = (verdict) => decisions.filter((decision) => decision.verdict === verdict).length;
  return { rows: view.sense_count, linked: count('L'), joined: count('X'), kept: count('K'), policy_skipped: count('P'), discarded: [] };
}

/**
 * The Sense an `L` binds to and its origin, or the reason it cannot: a shown candidate of the row (`direct`/`search`),
 * or a Sense of the official lookup of the restored `form` (`restored`). `lookupOf(form)` resolves forms.
 */
async function bindingOf(entry, target, form, lookupOf) {
  if (!SENSE_ID.test(target ?? '')) return { problem: `${target} is not a Sense ID` };
  const shown = entry.candidates.find((candidate) => candidate.sense_id === target);
  if (shown) return { origin: ORIGINS[shown.origin], form: form ?? null };
  if (form === null) return { problem: `${target} is not a shown candidate of "${entry.text}"; name the restored form whose lookup gives it` };
  const found = (await lookupOf(form)).find((candidate) => candidate.sense_id === target);
  if (!found) return { problem: `${target} is not in the official lookup of "${form}"` };
  return { origin: normalizeCandidate(form) === normalizeCandidate(entry.text) ? ORIGINS[found.origin] : 'restored', form };
}

/** Lazy `lookupOf(form)` over one Canonical load (only when an answer binds outside the shown candidates). */
function formLookup(root) {
  let index = null;
  const cache = new Map();
  return async (form) => {
    index ??= (await loadCanonical(root)).index;
    if (!cache.has(form)) cache.set(form, await candidatesFor(form, index));
    return cache.get(form);
  };
}

/** The verdict lines of an answer, each as `{ n, verdict, target, form, line }` (an `L` per row, `X`/`K` expanded). */
function verdictLines(lines, view, strict) {
  const found = [];
  const bad = (message) => { if (strict) fail(`${label} chunk ${view.chunk} ${message}`); };
  for (const line of lines) {
    const [verb, ...rest] = line.split(/\s+/u);
    if (verb === 'L') {
      // The restored form is the rest of the line: a spaced form is looked up as written (and then refused by #12401).
      if (rest.length < 2 || !/^[1-9]\d*$/u.test(rest[0])) { bad(`L must be "L <n> <sense_id> [<form>]" (${line.slice(0, 120)})`); continue; }
      found.push({ n: Number(rest[0]), verdict: 'L', target: rest[1], form: rest.length > 2 ? rest.slice(2).join(' ') : null, line });
    } else if (verb === 'X' || verb === 'K') {
      if (!rest.length || rest.some((raw) => !/^[1-9]\d*$/u.test(raw))) { bad(`${verb} names no row (${line.slice(0, 120)})`); continue; }
      for (const raw of rest) found.push({ n: Number(raw), verdict: verb, target: null, form: null, line });
    } else if (verb === 'P') {
      if (!rest.length) { bad('has a P line without a record'); continue; }
      for (const record of rest) {
        const owned = view.senses.filter((entry) => entry.record_id === record);
        if (!/^w\d+$/u.test(record) || !owned.length) { bad(`P names unknown record ${record}`); continue; }
        for (const entry of owned) found.push({ n: entry.n, verdict: 'P', target: null, form: null, line });
      }
    } else bad(`has an unknown line; use L, X or K (${line.slice(0, 120)})`);
  }
  return found;
}

/**
 * Parse one chunk answer strictly: every shown row gets exactly one verdict. A missing, repeated or unknown row, an
 * unbindable `L` or an unknown line refuses the whole answer; nothing is filled in.
 */
export async function parseDecisionText(text, view, checkpoint, { explicit = false, root } = {}) {
  if (typeof text !== 'string') fail(`${label} chunk decisions must be text`);
  const lines = text.split(/\r?\n/u).map((line) => line.trim()).filter(Boolean);
  const match = /^chunk\s+(\d{3})$/u.exec(lines[0] ?? '');
  if (!match || match[1] !== view.chunk) fail(`decision input must begin with "chunk ${view.chunk}"`);
  if (!explicit && checkpoint.completed_chunks.includes(view.chunk)) fail(`${label} chunk ${view.chunk} is already saved`);
  if (lines.length === 1) fail(`${label} chunk ${view.chunk} has no judgment`);
  const entries = new Map(view.senses.map((entry) => [entry.n, entry]));
  const verdicts = new Map();
  const lookupOf = formLookup(root);
  for (const found of verdictLines(lines.slice(1), view, true)) {
    const entry = entries.get(found.n);
    if (!entry) fail(`${label} chunk ${view.chunk} names unknown row ${found.n} (${found.line.slice(0, 120)})`);
    if (verdicts.has(found.n)) fail(`${label} chunk ${view.chunk} judges row ${found.n} more than once (${found.line.slice(0, 120)})`);
    let binding = { origin: null, form: null };
    if (found.verdict === 'L') {
      binding = await bindingOf(entry, found.target, found.form, lookupOf);
      if (binding.problem) fail(`${label} chunk ${view.chunk} L names a Sense outside the official lookup: row ${found.n}: ${binding.problem}`);
    }
    verdicts.set(found.n, { verdict: found.verdict, target: found.target, form: binding.form, origin: binding.origin });
  }
  const missing = view.senses.filter((entry) => !verdicts.has(entry.n)).map((entry) => entry.n);
  if (missing.length) fail(`${label} chunk ${view.chunk} has no verdict for row ${missing.slice(0, 20).join(', ')}`);
  const digest = viewDigest(view);
  const decisions = view.senses.map((entry) => ({ chunk: view.chunk, sense: entry.sense_id, text: entry.text,
    ...verdicts.get(entry.n), view: digest }));
  return { decisions, discarded: [] };
}

/**
 * Read-only partial recovery (#11365): the verdicts an answer settles for one view. A row with one bindable verdict is
 * settled (identical repeats collapse); a row with none, an unbindable `L` or conflicting verdicts stays unresolved.
 * `keepText` holds verdicts settled earlier on the same view; they win. Nothing is filled in.
 */
export async function salvageDecisions(text, view, keepText = null, { root } = {}) {
  const lookupOf = formLookup(root);
  const entries = new Map(view.senses.map((entry) => [entry.n, entry]));
  const read = async (answer) => {
    const lines = String(answer).split(/\r?\n/u).map((line) => line.trim()).filter(Boolean);
    if (lines[0]?.split(/\s+/u).join(' ') !== `chunk ${view.chunk}`) fail(`decision input must begin with "chunk ${view.chunk}"`);
    const settled = new Map();
    for (const found of verdictLines(lines.slice(1), view, false)) {
      const entry = entries.get(found.n);
      if (!entry || found.verdict === 'P') continue;
      if (found.verdict === 'L' && (await bindingOf(entry, found.target, found.form, lookupOf)).problem) continue;
      const verdict = found.verdict === 'L' ? `L ${found.n} ${found.target}${found.form ? ` ${found.form}` : ''}` : found.verdict;
      settled.set(found.n, (settled.get(found.n) ?? new Set()).add(verdict));
    }
    return settled;
  };
  const kept = keepText === null ? new Map() : await read(keepText);
  const answered = await read(text);
  const settled = [];
  const unresolved = [];
  const conflicts = [];
  for (const { n } of view.senses) {
    const verdicts = kept.get(n) ?? answered.get(n);
    if (verdicts?.size === 1) settled.push([n, [...verdicts][0]]);
    else {
      unresolved.push(n);
      if (verdicts) conflicts.push(n);
    }
  }
  const lines = [`chunk ${view.chunk}`];
  for (const [, verdict] of settled) if (verdict.startsWith('L ')) lines.push(verdict);
  for (const verb of ['X', 'K']) {
    const numbers = settled.filter(([, verdict]) => verdict === verb).map(([n]) => n);
    if (numbers.length) lines.push(`${verb} ${numbers.join(' ')}`);
  }
  return { text: `${lines.join('\n')}\n`, unresolved, conflicts };
}

// ---- kept judgments ----------------------------------------------------------------------------------------------

/**
 * Bind every saved decision to its prepared view: the view must still hash to the digest the decision was made on, and
 * every shown row has exactly one decision. Returns the decisions with the row each one was made on (type and tier).
 */
async function boundDecisions(checkpoint, readView) {
  if (checkpoint.completed_chunks.length !== checkpoint.chunk_total) fail(`${label} has ${checkpoint.completed_chunks.length}/${checkpoint.chunk_total} completed chunks`);
  const byRow = new Map(checkpoint.decisions.map((decision) => [textKey(decision.sense, decision.text), decision]));
  if (byRow.size !== checkpoint.decisions.length) fail(`${label} checkpoint judges a row more than once`);
  const shown = new Map();
  for (let number = 1; number <= checkpoint.chunk_total; number += 1) {
    const chunk = String(number).padStart(3, '0');
    const raw = await readView(chunk);
    const view = typeof raw === 'string' ? JSON.parse(raw) : raw;
    if (view?.chunk !== chunk || !Array.isArray(view.senses)) fail(`${label} prepared chunk ${chunk} is unavailable or does not match its name`);
    const digest = viewDigest(view);
    for (const entry of view.senses) {
      const key = textKey(entry.sense_id, entry.text);
      const decision = byRow.get(key);
      if (!decision || decision.chunk !== chunk || decision.view !== digest) {
        fail(`${label} decision of ${keyName(key)} is not bound to prepared chunk ${chunk}; the checkpoint and its views do not match`);
      }
      shown.set(key, entry);
    }
  }
  if (shown.size !== byRow.size) fail(`${label} checkpoint judges a row that no prepared view shows`);
  return checkpoint.decisions.map((decision) => ({ decision, entry: shown.get(textKey(decision.sense, decision.text)) }));
}

// ---- the plan: what the kept judgments do to one state of the data ------------------------------------------------

const FATES = ['spaced', 'joined', 'linked_direct', 'linked_search', 'linked_restored', 'self', 'duplicate', 'kept',
  'blocked_spacing', 'blocked_excluded', 'blocked_action', 'policy_skipped', 'withdrawn', 'unjudged'];

/** The confirmed selection value of any Sense, read from its owning shard's file once. */
function selectionLookup(root, canonical) {
  const files = new Map();
  return async (id) => {
    const shard = canonical.shardOfSense.get(id);
    if (!shard) return undefined;
    if (!files.has(shard)) files.set(shard, await loadSelection(root, shard, canonical.rowsByShard.get(shard), label));
    return files.get(shard).decisions.get(id);
  };
}

/** True when Canonical already holds an official STDICT relation between the two Senses (either direction). */
function officialPair(index, a, b) {
  const official = (from, to) => (index.senses.get(from)?.sense.relations ?? []).some((relation) => relation.target_sense === to);
  return official(a, b) || official(b, a);
}

/**
 * The D4 plan of the own file as `read` (relative path -> text | null) reads it, for `judged` (`{ decision, entry }`).
 * Returns the edits (a conversion is one drop and one add, `pair`), every own-file text row's fate, and the counts.
 * Pure for the same inputs, so apply, amend and verify reach the same result.
 */
export async function planLinks({ root, shard, read, canonical, judged }) {
  const { index } = canonical;
  const own = ownRelationFile(shard);
  const text = await read(own);
  const rows = (text ? parseRelationJsonl(text, own) : []).filter((row) => 'text' in row);
  const judgments = new Map(judged.map((item) => [textKey(item.decision.sense, item.decision.text), item]));
  // Every ID pair a binding names, looked up once in the two files that can store it (either end's shard).
  const bindings = [...judgments.values()].filter(({ decision }) => decision.verdict === 'L');
  const pairs = new Set(bindings.map(({ decision }) => pairKey(decision.sense, decision.target)));
  const files = new Set([own, ...bindings.map(({ decision }) => relationFile(canonical.shardOfSense.get(decision.target)))]);
  const ids = new Set(bindings.flatMap(({ decision }) => [decision.sense, decision.target]));
  const existing = new Set(pairs.size ? (await scanTouching(root, ids, new Map(), { reader: read, relationsOnly: true, keys: pairs, only: files }))
    .relations.map(({ row }) => keyOf(row)) : []);
  const selectionOf = selectionLookup(root, canonical);
  const ops = [];
  const fates = [];
  const claimed = new Set();
  for (const row of [...rows].sort((a, b) => byKey(keyOf(a), keyOf(b)))) {
    const key = keyOf(row);
    const drop = { op: 'drop', source_sense_id: row.source_sense_id, text: row.text };
    const fate = (name, extra = {}) => fates.push({ key, source_sense_id: row.source_sense_id, text: row.text, type: row.type,
      relevance: row.relevance, fate: name, ...extra });
    if (spacedTextOnly(row)) { ops.push({ ...drop, why: 'spaced' }); fate('spaced'); continue; }
    const item = judgments.get(key);
    if (!item) { fate('unjudged'); continue; }
    const { decision, entry } = item;
    // A row whose type or tier changed since it was judged keeps its latest approved value; it is judged again later.
    if (entry.type !== row.type || entry.tier !== row.relevance) { fate('withdrawn'); continue; }
    if (decision.verdict === 'P') { fate('policy_skipped'); continue; }
    if (decision.verdict === 'K') { fate('kept'); continue; }
    if (decision.verdict === 'X') { ops.push({ ...drop, why: 'joined' }); fate('joined'); continue; }
    const target = index.senses.get(decision.target);
    const source = index.senses.get(row.source_sense_id);
    if (!target || !source) throw new RefineInputError(`${label} binding ${keyName(key)} -> ${decision.target} names an unknown Canonical Sense`);
    const link = { target: decision.target, origin: decision.origin, form: decision.form };
    if (target.record.id === source.record.id) { ops.push({ ...drop, why: 'self' }); fate('self', link); continue; }
    const pair = pairKey(row.source_sense_id, decision.target);
    if (existing.has(pair) || claimed.has(pair) || officialPair(index, row.source_sense_id, decision.target)) {
      ops.push({ ...drop, why: 'duplicate' });
      fate('duplicate', link);
      continue;
    }
    const add = { op: 'add', source_sense_id: row.source_sense_id, target_sense_id: decision.target, type: row.type, relevance: row.relevance };
    const blocked = addSpacingProblem(add, index) ? 'blocked_spacing'
      : (await selectionOf(row.source_sense_id)) === 'e' || (await selectionOf(decision.target)) === 'e' ? 'blocked_excluded'
        : row.type === 'action' && !ACTION_TARGET_POS.includes(target.sense.pos) ? 'blocked_action' : null;
    if (blocked) { fate(blocked, link); continue; }
    claimed.add(pair);
    ops.push({ ...drop, why: 'link', pair }, { ...add, why: 'link', pair });
    fate(`linked_${decision.origin}`, link);
  }
  const counts = Object.fromEntries(FATES.map((name) => [name, fates.filter((item) => item.fate === name).length]));
  const summary = { text_only: rows.length, ...counts,
    linked: counts.linked_direct + counts.linked_search + counts.linked_restored,
    removed_relations: ops.filter((op) => op.op === 'drop').length, added_relations: ops.filter((op) => op.op === 'add').length };
  return { ops, fates, summary };
}

const polishOps = (ops) => ops.map(({ why, pair, ...op }) => ({ ...op, reason: `${label} ${why}` }));

async function canonicalAndJudged(root, saved, checkpoint = null) {
  const canonical = await loadCanonical(root);
  const judged = await boundDecisions(checkpoint ?? await saved.loadCheckpoint(), saved.readView);
  return { canonical, judged };
}

// ---- apply, report, decisions, amend, verify ---------------------------------------------------------------------

/** `apply`: the plan of the kept judgments over the own file at HEAD, written through the Relation-only Polish path. */
export async function applyCheckpoint({ shard, root, checkpoint, readView }) {
  gitHead(root);
  assertCleanSources(root, label);
  const canonical = await loadCanonical(root);
  const judged = await boundDecisions(checkpoint, readView);
  const differing = new Set(dataStatus(root));
  const { ops, summary } = await planLinks({ root, shard, read: revisionReader(root, 'HEAD', differing), canonical, judged });
  const planned = await planOps({ root, shard, ops: polishOps(ops), revision: 'HEAD', differing, canonical,
    reason: `${label} shard ${shard}`, only: new Set([ownRelationFile(shard)]) });
  const status = planned.files.length
    ? await writePlanned(root, planned.files, new Map(planned.files.map((file) => [file.path, file.original_sha256])), label)
    : 'no-change';
  return { status, senses: summary, removed_relations: summary.removed_relations, added_relations: summary.added_relations,
    affected_shards: [shard], changed_files: planned.files.map((file) => file.path).sort() };
}

/** Working tree against HEAD: the plan of the kept judgments and what `apply` changed. */
export async function reportWorktree({ shard, root, saved }) {
  const dirty = dataStatus(root).sort();
  const { canonical, judged } = await canonicalAndJudged(root, saved);
  const { summary } = await planLinks({ root, shard, read: revisionReader(root, 'HEAD', new Set(dirty)), canonical, judged });
  const ops = await opsBetween(revisionReader(root, 'HEAD', new Set(dirty)), revisionReader(root, 'HEAD', new Set()), dirty);
  return { senses: summary, removed_relations: ops.filter((op) => op.op === 'drop').length,
    added_relations: ops.filter((op) => op.op === 'add').length, other_edits: ops.filter((op) => op.op === 'set').length,
    changed_files: dirty, diff: diffSize(root, []) };
}

/** The PR's plan at its base; with `senses`, every base own-file text row of those source Senses and its fate. */
export async function listDecisions({ shard, root, base, head, senses = null, saved }) {
  const { canonical, judged } = await canonicalAndJudged(root, saved);
  const state = prState(root, base, head, label);
  const { fates, summary } = await planLinks({ root, shard, read: state.baseRead, canonical, judged });
  const ops = await opsBetween(state.baseRead, state.headRead, state.changed);
  const verdicts = new Map(judged.map(({ decision }) => [textKey(decision.sense, decision.text), decision]));
  // One entry per base own-file text row: its verdict, bound Sense and the fate the plan gives it (`sense` is its source).
  const decisions = fates.map(({ key, source_sense_id: sense, text, fate, target = null }) => ({ sense, text, fate,
    verdict: verdicts.get(key)?.verdict ?? null, target: target ?? verdicts.get(key)?.target ?? null }));
  const result = { shard, base, head, senses: summary, decisions, removed_relations: ops.filter((op) => op.op === 'drop').length,
    added_relations: ops.filter((op) => op.op === 'add').length, changed_files: state.changed, diff: diffSize(root, [base, head]) };
  if (senses) {
    // The named source Senses' rows with the type, tier and the bound Sense's headword, POS and gloss.
    const describe = (id) => {
      const found = id ? canonical.index.senses.get(id) : null;
      return found ? { sense_id: id, lemma: found.record.lemma, pos: found.sense.pos, gloss: found.sense.gloss } : null;
    };
    result.rows = fates.filter((item) => senses.has(item.source_sense_id)).map(({ key, target, origin, form, ...item }) => ({ ...item,
      verdict: verdicts.get(key)?.verdict ?? null, origin: origin ?? null, form: form ?? null,
      target: describe(target ?? verdicts.get(key)?.target) }));
  }
  return result;
}

/**
 * `amend <delta>`: change kept row verdicts — `L <source_sense_id> "<text>" <sense_id> [<form>]`, `X <source> "<text>"`,
 * `K <source> "<text>"`. A new `L` must bind like a chunk answer (a shown candidate or the official lookup of the form).
 * The PR is rebuilt from its base with the whole new judgment set; the latest approved keys stay at their base value;
 * the data file and the checkpoint are installed together, or neither is. A Policy Skip is not amended.
 */
export async function amendDecisions({ shard, root, base, head, text, saved }) {
  assertCleanSources(root, label);
  const lines = text.split(/\r?\n/u).map((line) => line.trim()).filter(Boolean);
  if (lines[0] !== 'amend' || lines.length < 2) throw new RefineInputError(`${label} amend input must be "amend" followed by L, X or K rows`);
  const checkpointText = await saved.checkpointText();
  const checkpoint = saved.parseCheckpoint(checkpointText);
  const { canonical, judged } = await canonicalAndJudged(root, saved, checkpoint);
  const byRow = new Map(judged.map((item) => [textKey(item.decision.sense, item.decision.text), item]));
  const lookupOf = async (form) => candidatesFor(form, canonical.index);
  const changes = new Map();
  for (const line of lines.slice(1)) {
    const match = /^([LXK])\s+(w\d+-s\d+)\s+"([^"]+)"(?:\s+(w\d+-s\d+)(?:\s+(\S.*))?)?$/u.exec(line);
    if (!match || (match[1] === 'L') !== Boolean(match[4])) throw new RefineInputError(`invalid ${label} amend line ${JSON.stringify(line)}`);
    const [, verdict, sense, rawText, target = null, form = null] = match;
    const key = textKey(sense, rawText);
    const item = byRow.get(key);
    if (!item) throw new RefineInputError(`${label} amend names ${keyName(key)}, which this PR did not judge`);
    if (item.decision.verdict === 'P') throw new RefineInputError(`${label} amend cannot change the Policy Skip of ${keyName(key)}`);
    if (changes.has(key)) throw new RefineInputError(`${label} amend names ${keyName(key)} twice`);
    let binding = { origin: null, form: null };
    if (verdict === 'L') {
      binding = await bindingOf(item.entry, target, form, lookupOf);
      if (binding.problem) throw new RefineInputError(`${label} amend ${keyName(key)}: ${binding.problem}`);
    }
    changes.set(key, { verdict, target, form: binding.form, origin: binding.origin });
  }
  const next = judged.map(({ decision, entry }) => {
    const change = changes.get(textKey(decision.sense, decision.text));
    return { decision: change ? { ...decision, ...change } : decision, entry };
  });
  const state = prState(root, base, head, label);
  // The latest approved keys (a replay's conflicts, keys master added after the work base): never re-edit them.
  const kept = latestKeys(root, shard, { base, prHead: head, heads: [head], baseRows: () => ownEntries(root, shard, base) });
  const { ops, summary } = await planLinks({ root, shard, read: state.baseRead, canonical, judged: next });
  const pairsKept = new Set(ops.filter((op) => op.pair && kept.has(keyOf(op))).map((op) => op.pair));
  const applied = ops.filter((op) => !kept.has(keyOf(op)) && !(op.pair && pairsKept.has(op.pair)));
  const planned = await planOps({ root, shard, ops: polishOps(applied), revision: base, differing: state.differing, canonical,
    reason: `${label} shard ${shard}`, only: new Set([ownRelationFile(shard)]) });
  const { files, expected } = await amendTargets(root, state, planned);
  try {
    files.push(await stageText(root, saved.checkpointRelative,
      `${JSON.stringify({ ...checkpoint, decisions: next.map(({ decision }) => decision) })}\n`));
  } catch (error) {
    await discardStaged(files);
    throw error;
  }
  expected.set(saved.checkpointRelative, sha256(checkpointText));
  const status = await writePlanned(root, files, expected, label);
  return { shard, base, head, status, amended: changes.size, senses: summary, removed_relations: applied.filter((op) => op.op === 'drop').length,
    added_relations: applied.filter((op) => op.op === 'add').length, affected_shards: [shard],
    outputs: Object.fromEntries(files.filter((file) => file.path !== saved.checkpointRelative).map((file) => [file.path, file.sha256])) };
}

/**
 * `verify`: the PR (base..head) does exactly the D4 plan of its kept judgments over the base own file, by relation key.
 * Only `relation-SSS.jsonl` changes; no Set; every drop and add is planned (an add only as the conversion of its own text
 * row, with the same type and tier); every planned edit is made. A latest approved key (`latestKeys`, #10338/#10517) stays
 * at its base value, and a conversion touching one is left out whole: neither its drop nor its add. Family `d4-scope`.
 */
export async function verifyDecisions({ shard, root, base, head, saved, history = null }) {
  const errors = [];
  const own = ownRelationFile(shard);
  const paths = execFileSync('git', ['diff', '--name-only', '--no-renames', base, head], { cwd: root, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 })
    .split('\n').filter(Boolean);
  for (const file of paths.filter((file) => file !== own)) errors.push(`${file}: a ${label} PR changes ${own} only`);
  const { canonical, judged } = await canonicalAndJudged(root, saved);
  const state = prState(root, base, head, label);
  const { ops: planned, summary } = await planLinks({ root, shard, read: state.baseRead, canonical, judged });
  const plan = new Map(planned.map((op) => [`${op.op}\u0000${keyOf(op)}`, op]));
  const ops = await opsBetween(state.baseRead, state.headRead, state.changed);
  const made = new Set();
  for (const op of ops) {
    const key = keyOf(op);
    const expected = plan.get(`${op.op}\u0000${key}`);
    if (op.op === 'set') errors.push(`${keyName(key)}: a ${label} PR never changes a type or tier`);
    else if (!expected) errors.push(`${keyName(key)}: ${op.op === 'add' ? 'added' : 'dropped'}, but no D4 plan ${op.op}s it`);
    else if (op.op === 'add' && (op.type !== expected.type || op.relevance !== expected.relevance)) {
      errors.push(`${keyName(key)}: the ID Link does not keep the text row's type and tier`);
    } else made.add(`${op.op}\u0000${key}`);
  }
  let baseRows = null;
  const readBase = () => (baseRows ??= ownEntries(root, shard, base));
  const latest = latestKeys(root, shard, { base, prHead: history ?? head, heads: [head, history], baseRows: readBase });
  if (latest.size) {
    const headRows = ownEntries(root, shard, head);
    for (const key of latest) {
      if ((readBase().get(key)?.value ?? null) !== (headRows.get(key)?.value ?? null)) errors.push(`${keyName(key)}: the latest approved value is not kept`);
    }
  }
  const pairsKept = new Set(planned.filter((op) => op.pair && latest.has(keyOf(op))).map((op) => op.pair));
  let keptLatest = 0;
  for (const [id, op] of plan) {
    if (made.has(id)) {
      if (op.pair && pairsKept.has(op.pair)) errors.push(`${keyName(keyOf(op))}: half of a conversion whose other key is a latest approved key`);
      continue;
    }
    if (latest.has(keyOf(op)) || (op.pair && pairsKept.has(op.pair))) keptLatest += 1;
    else errors.push(`${keyName(keyOf(op))}: planned by D4 (${op.why} ${op.op}) but not made`);
  }
  if (errors.length) throw new AdmissionVerifyError('d4-scope', errors, `${label} verify failed: ${errors.length} finding(s)`);
  return { version: 1, ok: true, shard, scope: 'd4-decisions', senses: summary,
    removed_relations: ops.filter((op) => op.op === 'drop').length, added_relations: ops.filter((op) => op.op === 'add').length,
    kept_latest: keptLatest, changed_files: state.changed.length };
}

export { FATES };
