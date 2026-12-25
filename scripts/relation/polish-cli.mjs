/**
 * Polish CLI (#8784): direct, word-level Add/Drop/Set of approved Relations, independent of Stage/batch progress.
 *
 * The AI decides only which Relations to add, drop or retype and why. This CLI owns everything else against the
 * current approved JSONL (the source of truth even when a generated DB is stale):
 *
 * - `show` lists, for a word/record/Sense, every approved Relation touching it in both directions with the exact
 *   counterpart Sense, POS, gloss, Type/Tier, owning shard file/line, relation key and provenance (`p`, `ver`, legacy),
 *   STDICT `direct/antonym` links and earlier Polish exclusions.
 * - `apply` validates an edit list, writes `by:"p"` Relations, `z` Drops for real orphaned Stage 1 Candidates (in the
 *   Candidate's owning shard), removes Drops a Polish Add now covers, records/clears `p` exclusions, re-runs the shared
 *   row validator and the Candidate accounting of every affected shard (no new accounting problem may appear), and
 *   saves all changed files together. No change is a no-op.
 *
 * `relationsOnly` (Stage 4 onward, #9929/#10171) is the Relation-only mode of the same editor: it reads Canonical and
 * the approved Relations only, writes only Relation files and validates each changed file that gains or retypes a row
 * with the shared row validator (a drop-only file is not re-checked). It reads
 * no Candidate or Drop file, computes no orphan, writes no `p`/`z`, removes no Drop an Add covers and runs no Candidate
 * accounting. The default mode (single-word Polish, #8777) is unchanged. A whole-shard edit list (S4, D1 #10171) stays
 * in bounded memory: only the rows of the edited keys are read as context, and each changed file is built, validated
 * and staged one at a time before all of them are installed together (`installStaged`).
 */
import { createHash, randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { readFile, readdir, rename, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

import {
  ACTION_TARGET_POS,
  ADMISSION_TYPES,
  AdmissionVerifyError,
  buildCanonicalIndex,
  loadShardCandidateFiles,
  mergeCandidates,
  normalizeCandidate,
  orphanedCandidateDrops,
  relationCandidateKeys,
  relationTouchesSenses,
  senseTokenPattern,
  validateRelationRows,
  verifyAccounting,
} from './admission.mjs';
import { listCanonicalShardFiles } from '../lib/canonical-shards.mjs';
import { parseCandidateJsonl } from './candidate-contract.mjs';
import {
  deserializeDropRow, deserializeRelationRow, exclusionKey, hiddenFrom, isExclusionRow, parseDropExclusionJsonlLinesMatching,
  parseDropJsonlLinesMatching, parseRelationJsonlLinesMatching, serializeDropRow, serializeRelationRow, shownFrom, withHiddenFrom,
} from './persisted-jsonl.mjs';
import { writeFilesAtomically } from './refine/core.mjs';

const REPOSITORY_DIRECTORY = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const RELATION_FILE = (shard) => `data/relations/relation-${shard}.jsonl`;
const DROP_FILE = (shard) => `data/relation-drops/drop-${shard}.jsonl`;
const EDIT_KEYS = {
  add: ['op', 'reason', 'relevance', 'source_sense_id', 'type'],
  set: ['op', 'reason', 'relevance', 'source_sense_id', 'type'],
  drop: ['op', 'reason', 'source_sense_id'],
  // D5 (#13998), Relation-only: hide the ID Relation's search direction from `source_sense_id` to `target_sense_id`.
  hide: ['op', 'reason', 'source_sense_id'],
  deduplicate: ['op', 'reason', 'source_sense_id', 'drop_sha256', 'keep_sha256'],
};
const sha256 = (text) => createHash('sha256').update(text, 'utf8').digest('hex');
const isPlainObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);

export class PolishInputError extends Error {}

/** Direction-free relation key: exact Sense pair for ID links, source Sense + normalized text for text-only. */
export const relationKey = (row) => exclusionKey(row);

// ---- spacing policy (#12401; #9929, #12314, #12313, #8777) ----------------------------------------------------
// One deterministic definition for every editing Stage. Only the exact Canonical lemma and the stored `tt` (`text`) are
// read: `search_forms`, glosses and Candidate strings never are. An existing text-only Relation whose text has an inner
// space is dropped by the CLI within the edit scope; an existing ID Link is never dropped for a space; a new (or
// restored) Relation may not be added when its source lemma, its ID target lemma or its text has one. A Set of an
// existing key is no Add.

/** The value, trimmed, still contains whitespace. */
export const hasInternalSpace = (value) => /\s/u.test(String(value ?? '').trim());

/** An existing text-only Relation the CLI drops within its edit scope. */
export const spacedTextOnly = (row) => 'text' in row && hasInternalSpace(row.text);

/** Why a new Relation `row` ({ source_sense_id, target_sense_id | text }) may not be added, or null. */
export function addSpacingProblem(row, index) {
  const lemma = (senseId) => index.senses.get(senseId)?.record.lemma;
  if (hasInternalSpace(lemma(row.source_sense_id))) return `the source lemma ${JSON.stringify(lemma(row.source_sense_id))} has a space`;
  if ('text' in row) return hasInternalSpace(row.text) ? `the text ${JSON.stringify(row.text)} has a space` : null;
  return hasInternalSpace(lemma(row.target_sense_id)) ? `the target lemma ${JSON.stringify(lemma(row.target_sense_id))} has a space` : null;
}

/** The reason recorded on a drop the spacing policy makes. */
export const SPACED_TEXT_REASON = 'spaced text-only Relation (#12401)';

// ---- repository state ---------------------------------------------------------------------------------------

export async function loadCanonical(root) {
  const directory = path.join(root, 'data/canonical');
  const rows = [];
  const shardOfSense = new Map();
  const rowsByShard = new Map();
  for (const { name, shard } of listCanonicalShardFiles(directory)) {
    const shardRows = parseCandidateJsonl(await readFile(path.join(directory, name), 'utf8'), name);
    rowsByShard.set(shard, shardRows);
    for (const record of shardRows) {
      rows.push(record);
      for (const sense of record.senses) shardOfSense.set(sense.id, shard);
    }
  }
  return { index: buildCanonicalIndex(rows), shardOfSense, rowsByShard };
}

async function readText(root, relative) {
  const file = path.join(root, relative);
  return existsSync(file) ? readFile(file, 'utf8') : null;
}

const linesOf = (text) => (text ? text.split(/\r?\n/u).filter((line) => line.trim() !== '') : []);

const SCAN_FAMILIES = [['data/relations', /^relation-(\d{3})\.jsonl$/u, 'relation'], ['data/relation-drops', /^drop-(\d{3})\.jsonl$/u, 'drop']];

/**
 * Every persisted row of all Relation and Drop files that names one of `senseIds`, with its file and line.
 * `relationsOnly` scans the Relation files only: no Drop file is read. `keys` (a Set of relation keys) keeps only the
 * Relation rows of those keys.
 */
export async function scanTouching(root, senseIds, overrides = new Map(), { only = null, reader = null, relationsOnly = false, keys = null } = {}) {
  const pattern = senseTokenPattern(senseIds);
  const relations = [];
  const drops = [];
  for (const [directory, namePattern, family] of relationsOnly ? SCAN_FAMILIES.slice(0, 1) : SCAN_FAMILIES) {
    const absolute = path.join(root, directory);
    const names = new Set(existsSync(absolute) ? (await readdir(absolute)).filter((name) => namePattern.test(name)) : []);
    for (const key of overrides.keys()) if (key.startsWith(`${directory}/`)) names.add(path.posix.basename(key));
    for (const name of [...names].sort()) {
      const relative = `${directory}/${name}`;
      if (only && !only.has(relative)) continue;
      const text = overrides.has(relative) ? overrides.get(relative) : reader ? await reader(relative)
        : existsSync(path.join(root, relative)) ? await readFile(path.join(root, relative), 'utf8') : null;
      if (!text) continue;
      const shard = namePattern.exec(name)[1];
      if (family === 'relation') {
        for (const { row, position } of parseRelationJsonlLinesMatching(text, relative, pattern)) {
          if (relationTouchesSenses(row, senseIds) && (!keys || keys.has(relationKey(row)))) relations.push({ shard, file: relative, line: position + 1, row });
        }
        continue;
      }
      const entries = [...parseDropJsonlLinesMatching(text, relative, pattern), ...parseDropExclusionJsonlLinesMatching(text, relative, pattern)];
      for (const { row, position } of entries.sort((left, right) => left.position - right.position)) {
        const touches = senseIds.has(row.source_sense_id) || (isExclusionRow(row) && 'target_sense_id' in row && senseIds.has(row.target_sense_id));
        if (touches) drops.push({ shard, file: relative, line: position + 1, row });
      }
    }
  }
  return { relations, drops };
}

/** `scanTouching` after the planned edits, re-reading only the files the plan touched. */
async function rescan(root, senseIds, base, plan, { relationsOnly = false } = {}) {
  const overrides = plan.overrides();
  const fresh = await scanTouching(root, senseIds, overrides, { only: new Set(overrides.keys()), reader: plan.reader, relationsOnly });
  const order = (left, right) => left.file.localeCompare(right.file) || left.line - right.line;
  return {
    relations: [...base.relations.filter((entry) => !overrides.has(entry.file)), ...fresh.relations].sort(order),
    drops: [...base.drops.filter((entry) => !overrides.has(entry.file)), ...fresh.drops].sort(order),
  };
}

// ---- show ---------------------------------------------------------------------------------------------------

function provenanceOf(row) {
  if (row.polish === true) return 'p';
  if (Object.hasOwn(row, 'candidate_assignment_version')) return `ver:${row.candidate_assignment_version}`;
  return 'legacy';
}

function describeSense(index, senseId) {
  const found = index.senses.get(senseId);
  return found ? { record_id: found.record.id, sense_id: senseId, lemma: found.record.lemma, pos: found.sense.pos, gloss: found.sense.gloss } : { sense_id: senseId, missing: true };
}

function selectSenses(index, { word, record, sense }) {
  if ([word, record, sense].filter((value) => value !== null).length !== 1) throw new PolishInputError('show needs exactly one of --word, --record or --sense');
  if (sense) {
    if (!index.senses.has(sense)) throw new PolishInputError(`unknown Sense ${sense}`);
    return [sense];
  }
  const records = record ? [index.byId.get(record)].filter(Boolean)
    : [...index.byId.values()].filter((entry) => normalizeCandidate(entry.lemma) === normalizeCandidate(word));
  if (records.length === 0) throw new PolishInputError(`no Canonical record for ${record ?? JSON.stringify(word)}`);
  return records.flatMap((entry) => entry.senses.map((item) => item.id));
}

export async function show(options, root = REPOSITORY_DIRECTORY) {
  const { index, shardOfSense } = await loadCanonical(root);
  const senseIds = selectSenses(index, options);
  const selected = new Set(senseIds);
  const { relations, drops } = await scanTouching(root, selected);
  const stdictReverse = new Map();
  for (const { record, sense } of index.senses.values()) {
    for (const link of sense.relations ?? []) {
      if (selected.has(link.target_sense)) stdictReverse.set(link.target_sense, [...(stdictReverse.get(link.target_sense) ?? []), { from: sense.id, record: record.id, type: link.type }]);
    }
  }
  const senses = senseIds.map((senseId) => {
    const found = index.senses.get(senseId);
    const touching = relations.filter(({ row }) => row.source_sense_id === senseId || (!('text' in row) && row.target_sense_id === senseId));
    return {
      ...describeSense(index, senseId),
      shard: shardOfSense.get(senseId),
      stdict: [
        ...(found.sense.relations ?? []).map((link) => ({ direction: 'forward', type: link.type, ...describeSense(index, link.target_sense) })),
        ...(stdictReverse.get(senseId) ?? []).map((link) => ({ direction: 'reverse', type: link.type, ...describeSense(index, link.from) })),
      ],
      relations: touching.map(({ file, line, row }) => {
        const forward = row.source_sense_id === senseId;
        return {
          key: relationKey(row).replaceAll('\u0000', '|'),
          direction: 'text' in row ? 'text' : forward ? 'forward' : 'reverse',
          ...('text' in row ? { text: row.text } : { counterpart: describeSense(index, forward ? row.target_sense_id : row.source_sense_id) }),
          type: row.type,
          relevance: row.relevance,
          by: provenanceOf(row),
          // D5 (#13998): whether a search of this Sense, or of the counterpart, no longer shows the Relation.
          ...(row.hidden ? { hidden: shownFrom(row, senseId) ? 'counterpart' : 'this' } : {}),
          stored: `${file}:${line}`,
          row_sha256: sha256(JSON.stringify(serializeRelationRow(row))),
        };
      }),
      polish_exclusions: drops.filter(({ row }) => isExclusionRow(row)
        && (row.source_sense_id === senseId || row.target_sense_id === senseId)).map(({ file, line, row }) => ({
        ...('text' in row ? { text: row.text } : { counterpart: describeSense(index, row.source_sense_id === senseId ? row.target_sense_id : row.source_sense_id) }),
        stored: `${file}:${line}`,
      })),
    };
  });
  return { version: 1, senses };
}

function renderShow(result) {
  const lines = [];
  for (const sense of result.senses) {
    lines.push(`S\t${sense.sense_id}\t${sense.record_id}\t${sense.lemma}\t${sense.pos}\t${sense.gloss}\tshard ${sense.shard}`);
    for (const link of sense.stdict) lines.push(`  STDICT\t${link.type}\t${link.direction}\t${link.sense_id}\t${link.lemma}\t${link.pos}\t${link.gloss}`);
    for (const link of sense.relations) {
      const target = link.text !== undefined ? `text ${JSON.stringify(link.text)}`
        : `${link.counterpart.sense_id}\t${link.counterpart.lemma}\t${link.counterpart.pos}\t${link.counterpart.gloss}`;
      lines.push(`  R\t${link.type}\t${link.relevance}\t${link.direction}\t${target}\t${link.by}\t${link.stored}${link.hidden ? `\thidden:${link.hidden}` : ''}`);
    }
    for (const exclusion of sense.polish_exclusions) {
      const target = exclusion.text !== undefined ? `text ${JSON.stringify(exclusion.text)}` : `${exclusion.counterpart.sense_id}\t${exclusion.counterpart.lemma}`;
      lines.push(`  X\t${target}\t${exclusion.stored}`);
    }
  }
  return `${lines.join('\n')}\n`;
}

// ---- apply --------------------------------------------------------------------------------------------------

function parseEdits(input, index, { allowEmpty = false } = {}) {
  if (!isPlainObject(input) || !Array.isArray(input.edits) || (input.edits.length === 0 && !allowEmpty) || Object.keys(input).join() !== 'edits') {
    throw new PolishInputError('input must be {"edits":[...]} with at least one edit');
  }
  const seen = new Set();
  return input.edits.map((edit, position) => {
    const at = `edits[${position}]`;
    if (!isPlainObject(edit) || !Object.hasOwn(EDIT_KEYS, edit.op)) throw new PolishInputError(`${at}: op must be add, set or drop`);
    const targetKeys = Object.hasOwn(edit, 'text') ? ['text'] : ['target_sense_id'];
    const expected = [...EDIT_KEYS[edit.op], ...targetKeys].sort().join(',');
    if (Object.keys(edit).sort().join(',') !== expected) throw new PolishInputError(`${at}: ${edit.op} must have exactly ${expected}`);
    if (typeof edit.reason !== 'string' || !edit.reason.trim()) throw new PolishInputError(`${at}: reason must be a non-empty editorial note`);
    const source = index.senses.get(edit.source_sense_id);
    if (!source) throw new PolishInputError(`${at}: unknown source Sense ${edit.source_sense_id}`);
    const row = { source_record_id: source.record.id, source_sense_id: edit.source_sense_id };
    if (targetKeys[0] === 'text') {
      if (typeof edit.text !== 'string' || !edit.text.trim()) throw new PolishInputError(`${at}: text must be a non-empty string`);
      row.text = normalizeCandidate(edit.text);
      if (row.text === normalizeCandidate(source.record.lemma)) throw new PolishInputError(`${at}: text repeats the source lemma`);
    } else {
      const target = index.senses.get(edit.target_sense_id);
      if (!target) throw new PolishInputError(`${at}: unknown target Sense ${edit.target_sense_id}`);
      if (target.record.id === source.record.id) throw new PolishInputError(`${at}: a Relation cannot target its own record`);
      Object.assign(row, { target_record_id: target.record.id, target_sense_id: edit.target_sense_id });
    }
    if (edit.op === 'deduplicate') {
      if ('text' in row || ![edit.drop_sha256, edit.keep_sha256].every((hash) => /^[a-f0-9]{64}$/u.test(hash ?? ''))) {
        throw new PolishInputError(`${at}: deduplicate needs an ID pair and both exact row SHA-256 values`);
      }
    } else if (edit.op === 'hide') {
      if ('text' in row) throw new PolishInputError(`${at}: a text-only Relation has one direction; drop it`);
    } else if (edit.op !== 'drop') {
      if (!ADMISSION_TYPES.includes(edit.type)) throw new PolishInputError(`${at}: type must be one of ${ADMISSION_TYPES.join('/')}`);
      if (!Number.isInteger(edit.relevance) || edit.relevance < 1 || edit.relevance > 9) throw new PolishInputError(`${at}: relevance must be an integer 1..9`);
      if (edit.type === 'action' && !('text' in row) && !ACTION_TARGET_POS.includes(index.senses.get(row.target_sense_id).sense.pos)) {
        throw new PolishInputError(`${at}: action must target a ${ACTION_TARGET_POS.join(' or ')} Sense`);
      }
    }
    const key = relationKey(row);
    if (seen.has(key)) throw new PolishInputError(`${at}: the same relation key is edited twice`);
    seen.add(key);
    return { position, op: edit.op, reason: edit.reason.trim(), row, key, type: edit.type, relevance: edit.relevance,
      drop_sha256: edit.drop_sha256, keep_sha256: edit.keep_sha256 };
  });
}

const stripPosition = (message) => message.replace(/^(?:relation|drop|exclusion):\d+: /u, '');

export function accountingProblems(args) {
  try { verifyAccounting(args); return []; } catch (error) {
    if (error instanceof AdmissionVerifyError) return error.errors.map(stripPosition);
    throw error;
  }
}

/** File-level plan: per relative path, the original text and the edited line list. */
class FilePlan {
  // A `lazy` plan (Relation-only mode) holds only each file's edits; its text is read once, when the file is built.
  constructor(reader, { lazy = false } = {}) { this.files = new Map(); this.reader = reader; this.lazy = lazy; }
  async open(root, relative) {
    if (!this.files.has(relative)) {
      const text = this.lazy ? undefined : await this.reader(relative);
      this.files.set(relative, { original: text, lines: this.lazy ? null : linesOf(text), removed: new Set(), replaced: new Map(), hidden: new Set(), appended: [] });
    }
    return this.files.get(relative);
  }
  text(relative) {
    const file = this.files.get(relative);
    if (!file) return undefined;
    const lines = [...file.lines.flatMap((line, position) => (file.removed.has(position + 1) ? [] : [file.replaced.get(position + 1) ?? line])), ...file.appended];
    return lines.length ? `${lines.join('\n')}\n` : (file.original === null ? null : '');
  }
  overrides() { return new Map([...this.files.keys()].map((relative) => [relative, this.text(relative)])); }
  changed() { return [...this.files.keys()].filter((relative) => (this.text(relative) ?? null) !== file(this, relative).original); }
}
const file = (plan, relative) => plan.files.get(relative);

/** The text of `original` with one plan file's edits applied (`null`: a file that never existed and gains no row). */
function editedText(original, edits) {
  const lines = [...linesOf(original).flatMap((line, position) => (edits.removed.has(position + 1) ? [] : [edits.replaced.get(position + 1) ?? line])), ...edits.appended];
  return lines.length ? `${lines.join('\n')}\n` : (original === null ? null : '');
}

/** Remove staged temporaries (an installed one is already gone). */
export async function discardStaged(files) {
  await Promise.all(files.filter((entry) => entry.temporary).map((entry) => rm(entry.temporary, { force: true })));
}

/** Stage `text` next to `relative` as a temporary file; `null` (remove the file) stages nothing. */
export async function stageText(root, relative, text) {
  if (text === null) return { path: relative, sha256: null, temporary: null };
  const temporary = `${path.join(root, relative)}.${randomUUID()}.tmp`;
  await writeFile(temporary, text, { encoding: 'utf8', flag: 'wx' });
  return { path: relative, sha256: sha256(text), temporary };
}

/**
 * Install staged files ({ path, sha256, temporary }) over working-tree files whose content must still hash to
 * `expected` (path -> sha256 | null). Same bytes everywhere already is `already-applied`; any other difference fails
 * before writing. One file at a time is read to hash it; the install backs up and restores (`writeFilesAtomically`).
 * Every staged temporary is gone afterwards, whatever happens.
 */
export async function installStaged(root, files, expected, { label = 'Polish apply' } = {}) {
  try {
    const current = new Map();
    for (const relative of new Set([...files.map((entry) => entry.path), ...expected.keys()])) {
      const absolute = path.join(root, relative);
      current.set(relative, existsSync(absolute) ? sha256(await readFile(absolute, 'utf8')) : null);
    }
    const target = new Map(files.map((entry) => [entry.path, entry.sha256]));
    const wanted = (relative) => (target.has(relative) ? target.get(relative) : expected.get(relative) ?? null);
    if ([...current.keys()].every((relative) => current.get(relative) === wanted(relative))) return 'already-applied';
    const mismatch = [...current.keys()].filter((relative) => current.get(relative) !== (expected.get(relative) ?? null));
    if (mismatch.length) throw new Error(`${label} data files changed from both the baseline and this result; nothing was written: ${mismatch.slice(0, 10).join(', ')}`);
    await writeFilesAtomically(files.filter((entry) => entry.sha256 !== current.get(entry.path)).map((entry) => ({
      file: path.join(root, entry.path), current: { exists: current.get(entry.path) !== null },
      next: { exists: entry.sha256 !== null, temporary: entry.temporary } })));
    return 'applied';
  } finally {
    await discardStaged(files);
  }
}

async function writeAll(root, plan, changed) {
  const staged = [];
  try {
    const expected = new Map([...plan.files].map(([relative, entry]) =>
      [relative, entry.original === null ? null : sha256(entry.original)]));
    for (const relative of changed) {
      staged.push(await stageText(root, relative, plan.text(relative)));
    }
    await installStaged(root, staged, expected);
  } catch (error) {
    await discardStaged(staged);
    throw error;
  }
}

/**
 * `reader` (relative path -> text or null) binds every read — scan, file plan, validation and accounting — to one
 * data state (default: the working tree); a caller that rebuilds from a Git base passes that base. `returnTexts` adds
 * each changed file's planned text to a dry run, so the caller can write it itself.
 */
export async function apply(input, { root = REPOSITORY_DIRECTORY, dryRun = false, reader = null, canonical = null,
  returnTexts = false, relationsOnly = false, stage = false, only = null, scope = null } = {}) {
  if (stage && !(relationsOnly && dryRun)) throw new Error('Polish apply stages files only in a Relation-only dry run');
  // `only` (#10330): a Relation-only caller that owns one Relation file reads and edits that file alone.
  if (only && !relationsOnly) throw new Error('Polish apply limits its files only in Relation-only mode');
  const read = reader ?? ((relative) => readText(root, relative));
  const { index, shardOfSense, rowsByShard } = canonical ?? await loadCanonical(root);
  const edits = parseEdits(input, index, { allowEmpty: Boolean(scope) });
  // `scope` (single-word Polish, #8777/#12401): the Senses of the word. Its spaced text-only Relations are dropped by
  // the CLI, whatever the edit list says; an edit that would keep or retype one is refused.
  const forcedTextDrops = [];
  if (scope) {
    const scopeIds = new Set(scope);
    const { relations } = await scanTouching(root, scopeIds, new Map(), { reader: read, relationsOnly: true });
    const byEditKey = new Map(edits.map((edit) => [edit.key, edit]));
    for (const { row } of relations) {
      if (!scopeIds.has(row.source_sense_id) || !spacedTextOnly(row)) continue;
      const key = relationKey(row);
      const named = byEditKey.get(key);
      if (named && named.op !== 'drop') throw new PolishInputError(`edits[${named.position}]: ${key.replaceAll('\u0000', '|')} is a spaced text-only Relation; the CLI drops it`);
      if (named || forcedTextDrops.some((edit) => edit.key === key)) continue;
      forcedTextDrops.push({ position: edits.length + forcedTextDrops.length, op: 'drop', reason: SPACED_TEXT_REASON, key,
        row: { source_record_id: row.source_record_id, source_sense_id: row.source_sense_id, text: row.text } });
    }
    edits.push(...forcedTextDrops);
  }
  if (!edits.length) return { version: 1, ok: true, dry_run: dryRun, status: 'no-op', edits: [], files: [], affected_shards: [], forced_text_drops: 0 };
  const editSenses = new Set(edits.flatMap(({ row }) => [row.source_sense_id, ...('text' in row ? [] : [row.target_sense_id])]));
  // One scan of every row touching a Sense of an affected shard; edited Senses are a subset of it.
  const affectedShards = [...new Set([...editSenses].map((senseId) => shardOfSense.get(senseId)))].sort();
  // The accounting scope: every record owning an edited Sense (#9928). Rows of other records cannot change.
  const scopeRecordsByShard = new Map();
  for (const record of new Set([...editSenses].map((senseId) => index.senses.get(senseId).record))) {
    const shard = shardOfSense.get(record.senses[0].id);
    if (!scopeRecordsByShard.has(shard)) scopeRecordsByShard.set(shard, []);
    scopeRecordsByShard.get(shard).push(record);
  }
  const scopeSenses = new Set([...scopeRecordsByShard.values()].flat().flatMap((record) => record.senses.map((sense) => sense.id)));
  // Relation-only mode has no record-wide accounting, and its context is only the rows of the edited keys: an edit
  // finds its row by key, and a changed file can gain a duplicate only of an added key (no other row changes key). All
  // rows touching the edited Senses would be millions for a whole-shard edit list (#10171).
  const scanSenses = relationsOnly ? editSenses : scopeSenses;
  const beforeAll = await scanTouching(root, scanSenses, new Map(), { reader: read, relationsOnly, only,
    keys: relationsOnly ? new Set(edits.map((edit) => edit.key)) : null });
  const touchesEdit = (entry) => editSenses.has(entry.row.source_sense_id) || editSenses.has(entry.row.target_sense_id);
  const before = { relations: beforeAll.relations.filter(touchesEdit), drops: beforeAll.drops.filter(touchesEdit) };
  const plan = new FilePlan(read, { lazy: relationsOnly });
  const replacedRows = new Map();   // `${file}\u0000${line}` -> the row a Set writes there (Relation-only settlement)
  const results = [];
  const removedRows = [];
  const addedRows = [];

  // Key indexes built once: a whole-shard edit list (Stage 4) must not rescan every row per edit.
  const byKey = (entries) => entries.reduce((map, entry) => (map.has(entry.key) ? map.get(entry.key).push(entry) : map.set(entry.key, [entry]), map), new Map());
  const relationsByKey = byKey(before.relations.map((entry) => ({ ...entry, key: relationKey(entry.row) })));
  const exclusionsByKey = byKey(before.drops.filter(({ row }) => isExclusionRow(row)).map((entry) => ({ ...entry, key: exclusionKey(entry.row) })));
  const findRelation = (key) => relationsByKey.get(key) ?? [];
  const findExclusions = (key) => exclusionsByKey.get(key) ?? [];
  for (const edit of edits) {
    const [existing, ...extra] = findRelation(edit.key);
    if (edit.op === 'deduplicate') {
      if (relationsOnly) throw new PolishInputError('deduplicate requires Candidate accounting');
      const rows = [existing, ...extra].filter(Boolean);
      const drop = rows.filter(({ row }) => row.source_sense_id === edit.row.source_sense_id && row.target_sense_id === edit.row.target_sense_id);
      const keep = rows.filter(({ row }) => row.source_sense_id === edit.row.target_sense_id && row.target_sense_id === edit.row.source_sense_id);
      const hash = (entry) => sha256(JSON.stringify(serializeRelationRow(entry.row)));
      if (rows.length !== 2 || drop.length !== 1 || keep.length !== 1 || hash(drop[0]) !== edit.drop_sha256 || hash(keep[0]) !== edit.keep_sha256) {
        throw new PolishInputError(`relation key ${edit.key.replaceAll('\u0000', '|')}: duplicate rows or expected hashes changed`);
      }
      if (drop[0].row.candidate_assignment_version !== 1 || keep[0].row.candidate_assignment_version !== 1) {
        throw new PolishInputError('deduplicate requires explicit version 1 Candidate assignments on both rows');
      }
      (await plan.open(root, drop[0].file)).removed.add(drop[0].line);
      // Preserve both rows' explicit Candidate evidence while retaining the chosen row's type and relevance.
      const kept = { ...keep[0].row,
        candidate_forms: [...new Set([...keep[0].row.candidate_forms, ...drop[0].row.reverse_candidate_forms])],
        reverse_candidate_forms: [...new Set([...keep[0].row.reverse_candidate_forms, ...drop[0].row.candidate_forms])] };
      (await plan.open(root, keep[0].file)).replaced.set(keep[0].line, JSON.stringify(serializeRelationRow(kept)));
      // The pair remains; never manufacture an orphan `z` Drop for this operation.
      results.push({ op: edit.op, key: edit.key.replaceAll('\u0000', '|'), removed: `${drop[0].file}:${drop[0].line}`,
        kept: `${keep[0].file}:${keep[0].line}`, reason: edit.reason });
      continue;
    }
    if (extra.length) throw new Error(`relation key ${edit.key.replaceAll('\u0000', '|')} is stored more than once (${[existing, ...extra].map((entry) => `${entry.file}:${entry.line}`).join(', ')})`);
    const exclusions = findExclusions(edit.key);
    const keyText = edit.key.replaceAll('\u0000', '|');
    // D5 (#13998): an Add never "succeeds" on, or restores, a pair with a hidden search direction.
    if (edit.op === 'add' && existing?.row.hidden) {
      throw new PolishInputError(`edits[${edit.position}]: ${keyText} exists at ${existing.file}:${existing.line} with a hidden search direction (D5); an Add may not restore it — use set or drop`);
    }
    if (edit.op === 'hide' && !relationsOnly) throw new PolishInputError('hide is a Relation-only edit');
    if (edit.op === 'add' && existing && existing.row.type === edit.type && existing.row.relevance === edit.relevance) {
      results.push({ op: 'add', key: keyText, status: 'unchanged', stored: `${existing.file}:${existing.line}`, reason: edit.reason });
      continue;
    }
    if (edit.op === 'drop' && !existing && exclusions.length) {
      results.push({ op: 'drop', key: keyText, status: 'unchanged', exclusion: `${exclusions[0].file}:${exclusions[0].line}`, reason: edit.reason });
      continue;
    }
    if (edit.op === 'add') {
      if (existing) throw new PolishInputError(`edits[${edit.position}]: relation already exists at ${existing.file}:${existing.line}; use set or drop`);
      const spacing = addSpacingProblem(edit.row, index);
      if (spacing) throw new PolishInputError(`edits[${edit.position}]: ${keyText} cannot be added: ${spacing} (#12401)`);
      const shard = shardOfSense.get(edit.row.source_sense_id);
      const row = 'text' in edit.row
        ? { ...edit.row, type: edit.type, relevance: edit.relevance, polish: true }
        : { ...edit.row, type: edit.type, relevance: edit.relevance, reverse_type: edit.type, reverse_relevance: edit.relevance, polish: true };
      (await plan.open(root, RELATION_FILE(shard))).appended.push(JSON.stringify(serializeRelationRow(row)));
      for (const exclusion of exclusions) (await plan.open(root, exclusion.file)).removed.add(exclusion.line);
      addedRows.push(row);
      results.push({ op: 'add', key: edit.key.replaceAll('\u0000', '|'), stored: RELATION_FILE(shard), reason: edit.reason,
        ...(exclusions.length ? { cleared_exclusions: exclusions.map((entry) => `${entry.file}:${entry.line}`) } : {}) });
      continue;
    }
    if (!existing) throw new PolishInputError(`edits[${edit.position}]: no approved relation ${edit.key.replaceAll('\u0000', '|')} to ${edit.op}`);
    const relationFile = await plan.open(root, existing.file);
    if (edit.op === 'hide') {
      const from = hiddenFrom(existing.row);
      if (from.has(edit.row.source_sense_id)) {
        results.push({ op: 'hide', key: keyText, status: 'unchanged', stored: `${existing.file}:${existing.line}`, reason: edit.reason });
        continue;
      }
      const row = withHiddenFrom(existing.row, from.add(edit.row.source_sense_id));
      if (row) {
        relationFile.replaced.set(existing.line, JSON.stringify(serializeRelationRow(row)));
        relationFile.hidden.add(existing.line);
        replacedRows.set(`${existing.file}\u0000${existing.line}`, row);
      } else {
        relationFile.removed.add(existing.line);
        removedRows.push(existing.row);
      }
      results.push({ op: 'hide', key: keyText, stored: `${existing.file}:${existing.line}`, deleted: !row, reason: edit.reason });
      continue;
    }
    if (edit.op === 'set') {
      if (existing.row.type === edit.type && existing.row.relevance === edit.relevance) {
        results.push({ op: 'set', key: edit.key.replaceAll('\u0000', '|'), status: 'unchanged', stored: `${existing.file}:${existing.line}`, reason: edit.reason });
        continue;
      }
      const row = { ...existing.row, type: edit.type, relevance: edit.relevance, ...('text' in existing.row ? {} : { reverse_type: edit.type, reverse_relevance: edit.relevance }) };
      relationFile.replaced.set(existing.line, JSON.stringify(serializeRelationRow(row)));
      replacedRows.set(`${existing.file}\u0000${existing.line}`, row);
      results.push({ op: 'set', key: edit.key.replaceAll('\u0000', '|'), stored: `${existing.file}:${existing.line}`, reason: edit.reason,
        before: { type: existing.row.type, relevance: existing.row.relevance }, after: { type: edit.type, relevance: edit.relevance } });
      continue;
    }
    relationFile.removed.add(existing.line);
    removedRows.push(existing.row);
    const exclusion = 'text' in existing.row
      ? { source_record_id: existing.row.source_record_id, source_sense_id: existing.row.source_sense_id, text: existing.row.text, reason: 'p' }
      : { source_record_id: existing.row.source_record_id, source_sense_id: existing.row.source_sense_id,
        target_record_id: existing.row.target_record_id, target_sense_id: existing.row.target_sense_id, reason: 'p' };
    const dropRelative = DROP_FILE(existing.shard);
    if (relationsOnly) {
      results.push({ op: 'drop', key: edit.key.replaceAll('\u0000', '|'), removed: `${existing.file}:${existing.line}`, by: provenanceOf(existing.row), reason: edit.reason });
      continue;
    }
    if (!exclusions.length) (await plan.open(root, dropRelative)).appended.push(JSON.stringify(serializeDropRow(exclusion)));
    results.push({ op: 'drop', key: edit.key.replaceAll('\u0000', '|'), removed: `${existing.file}:${existing.line}`, by: provenanceOf(existing.row),
      exclusion: exclusions.length ? `${exclusions[0].file}:${exclusions[0].line}` : dropRelative, reason: edit.reason });
  }

  const forced = scope ? { forced_text_drops: forcedTextDrops.length } : {};
  if (relationsOnly) return { ...await settleRelationsOnly({ root, plan, read, index, rowsByShard, before, replacedRows, addedRows,
    shardOfSense, dryRun, returnTexts, stage, results, affectedShards }), ...forced };

  // Every Relation edit is planned. Each affected shard is now settled once, in turn, and its Candidate data released:
  // Drops an Add now covers go, real orphans get `z`, then its changed files pass the shared row validator and its
  // accounting gains no new problem. Only the edited records can change: rows and accounting are scoped to them.
  const sideEffects = { z_added: [], drops_removed: [] };
  const shardsOf = (row) => new Set([shardOfSense.get(row.source_sense_id), 'target_sense_id' in row ? shardOfSense.get(row.target_sense_id) : null].filter(Boolean));
  const byShard = (entries) => {
    const buckets = new Map();
    for (const entry of entries) {
      for (const shard of shardsOf(entry.row)) {
        if (!buckets.has(shard)) buckets.set(shard, []);
        buckets.get(shard).push(entry);
      }
    }
    return buckets;
  };
  const afterAll = await rescan(root, scopeSenses, beforeAll, plan);
  const removedByShard = byShard(removedRows.map((row) => ({ row })));
  const addedByShard = byShard(addedRows.map((row) => ({ row })));
  const afterRelations = byShard(afterAll.relations);
  const beforeRelations = byShard(beforeAll.relations);
  const canonicalLemmaForms = new Set([...index.byLemma.keys()].map(normalizeCandidate));
  const parseRelations = (text, relative) => linesOf(text).map((line, position) => deserializeRelationRow(JSON.parse(line), `${relative}:${position + 1}`));
  const parseDrops = (text, relative) => linesOf(text).map((line, position) => deserializeDropRow(JSON.parse(line), `${relative}:${position + 1}`));
  for (const shard of affectedShards) {
    const relationRelative = RELATION_FILE(shard);
    const dropRelative = DROP_FILE(shard);
    const { files } = await loadShardCandidateFiles(shard, root);
    const canonicalRows = rowsByShard.get(shard);
    const candidateMerge = mergeCandidates(canonicalRows, files, { canonicalLemmaForms });
    const shardSenseIds = new Set(canonicalRows.flatMap((record) => record.senses.map((sense) => sense.id)));
    const dropFile = await plan.open(root, dropRelative);
    const ownDropEntries = new Map();
    for (const entry of beforeAll.drops) {
      if (entry.file !== dropRelative || isExclusionRow(entry.row)) continue;
      const dropKey = `${entry.row.source_sense_id}\u0000${entry.row.candidate}`;
      if (!ownDropEntries.has(dropKey)) ownDropEntries.set(dropKey, []);
      ownDropEntries.get(dropKey).push(entry);
    }
    for (const { row } of addedByShard.get(shard) ?? []) {
      const keys = relationCandidateKeys(row, candidateMerge.merged, index);
      for (const key of [...keys.forward, ...keys.reverse]) {
        if (!shardSenseIds.has(key.senseId) || !candidateMerge.merged.get(key.senseId)?.candidates.has(key.candidate)) continue;
        for (const entry of ownDropEntries.get(`${key.senseId}\u0000${key.candidate}`) ?? []) {
          if (dropFile.removed.has(entry.line)) continue;
          dropFile.removed.add(entry.line);
          sideEffects.drops_removed.push({ stored: `${entry.file}:${entry.line}`, source_sense_id: key.senseId, candidate: key.candidate, by: entry.row.reason });
        }
      }
    }
    if (removedByShard.has(shard)) {   // only a removed row reaching this shard's Senses can orphan its Candidates
      const orphans = orphanedCandidateDrops({ canonicalRows, candidateFiles: files,
        removedRelationRows: removedByShard.get(shard).map(({ row }) => row),
        relationRows: (afterRelations.get(shard) ?? []).map(({ row }) => row),
        dropRows: parseDrops(plan.text(dropRelative) ?? '', dropRelative).filter((row) => !isExclusionRow(row)),
        index, candidateMerge, includeText: true });
      for (const row of orphans) {
        dropFile.appended.push(JSON.stringify(serializeDropRow(row)));
        sideEffects.z_added.push({ stored: dropRelative, source_sense_id: row.source_sense_id, candidate: row.candidate });
      }
    }

    const ownText = plan.files.has(relationRelative) ? plan.text(relationRelative) : await read(relationRelative);
    const ownRows = parseRelations(ownText, relationRelative);
    const ownDropAll = parseDrops(plan.text(dropRelative), dropRelative);
    const ownDrops = ownDropAll.filter((row) => !isExclusionRow(row));
    const others = (afterRelations.get(shard) ?? []).filter((entry) => entry.file !== relationRelative).map(({ row }) => row);
    const shardChanged = [relationRelative, dropRelative].some((relative) => plan.files.has(relative)
      && (plan.text(relative) ?? null) !== plan.files.get(relative).original);
    // Other-shard rows serve only duplicate detection, so the rows touching the edited records find every new one.
    if (shardChanged) {
      validateRelationRows({ relationRows: ownRows, dropRows: ownDrops, exclusionRows: ownDropAll.filter(isExclusionRow), index, shardSenseIds, otherRelationRows: others });
    }
    if (files.length === 0) continue;
    const scopeRows = scopeRecordsByShard.get(shard);
    const beforeOwnRows = parseRelations(await read(relationRelative), relationRelative);
    const beforeOwnDrops = parseDrops(await read(dropRelative), dropRelative).filter((row) => !isExclusionRow(row));
    const beforeOthers = (beforeRelations.get(shard) ?? []).filter((entry) => entry.file !== relationRelative).map(({ row }) => row);
    const common = { canonicalRows, candidateFiles: files, index, candidateMerge, scopeRows };
    const old = new Set(accountingProblems({ ...common, relationRows: beforeOwnRows, dropRows: beforeOwnDrops, otherRelationRows: beforeOthers }));
    const introduced = accountingProblems({ ...common, relationRows: ownRows, dropRows: ownDrops, otherRelationRows: others }).filter((problem) => !old.has(problem));
    if (introduced.length) throw new Error(`Polish edit would introduce Candidate accounting problems in shard ${shard}:\n${introduced.slice(0, 20).map((problem) => `- ${problem}`).join('\n')}`);
  }
  return { ...await finish({ root, plan, read, dryRun, returnTexts, results, sideEffects, affectedShards }), ...forced };
}

/**
 * Relation-only settlement (#9929, #10171): each changed Relation file is read once, built, checked with the shared
 * row validator and released before the next one — no file's text outlives its turn, so memory stays near one file
 * plus the rows of the edited keys. Those rows after the edits (the duplicate context of every file) come from the scan
 * and the planned edits, without re-reading. A file whose only edits are drops is not re-checked: removing lines
 * cannot give its remaining, unchanged rows a new problem (whole-dictionary integrity stays with the build and Deep CI). A dry run returns hashes (and the text with `returnTexts`, or a
 * staged temporary with `stage`); a real run stages every file and installs them together (`installStaged`).
 */
async function settleRelationsOnly({ root, plan, read, index, rowsByShard, before, replacedRows, addedRows, shardOfSense,
  dryRun, returnTexts, stage, results, affectedShards }) {
  // A hidden direction (D5) adds only the serializer-checked `hd` to an unchanged row, so like a drop it needs no re-check.
  const dropsOnly = (edits) => [...edits.replaced.keys()].every((line) => edits.hidden.has(line)) && edits.appended.length === 0;
  let after = null;   // built only if some changed file gains or retypes a row
  const context = () => {
    if (after) return after;
    after = [];
    for (const entry of before.relations) {
      const edits = plan.files.get(entry.file);
      if (edits?.removed.has(entry.line)) continue;
      after.push({ file: entry.file, row: replacedRows.get(`${entry.file}\u0000${entry.line}`) ?? entry.row });
    }
    for (const row of addedRows) after.push({ file: RELATION_FILE(shardOfSense.get(row.source_sense_id)), row });
    return after;
  };
  const files = [];
  const expected = new Map();
  try {
    for (const relative of [...plan.files.keys()].sort()) {
      const shard = /^data\/relations\/relation-(\d{3})\.jsonl$/u.exec(relative)?.[1];
      if (!shard) throw new Error(`Relation-only Polish apply planned a non-Relation file ${relative}`);
      const original = await read(relative);
      const edits = plan.files.get(relative);
      const text = editedText(original, edits);
      if ((text ?? null) === original) continue;
      if (!dropsOnly(edits)) {
        const canonicalRows = rowsByShard.get(shard) ?? [];
        const shardSenseIds = new Set(canonicalRows.flatMap((record) => record.senses.map((sense) => sense.id)));
        const ownRows = linesOf(text).map((line, position) => deserializeRelationRow(JSON.parse(line), `${relative}:${position + 1}`));
        validateRelationRows({ relationRows: ownRows, index, shardSenseIds,
          otherRelationRows: context().filter((entry) => entry.file !== relative).map(({ row }) => row) });
      }
      expected.set(relative, original === null ? null : sha256(original));
      const entry = stage || !dryRun ? await stageText(root, relative, text) : { path: relative, sha256: text === null ? null : sha256(text) };
      files.push({ ...entry, original_sha256: expected.get(relative), ...(returnTexts ? { text } : {}) });
    }
    const status = files.length ? (dryRun ? 'planned' : 'applied') : 'no-op';
    if (files.length && !dryRun) await installStaged(root, files, expected);
    return { version: 1, ok: true, dry_run: dryRun, status, edits: results,
      files: files.map(({ temporary, ...entry }) => (stage ? { ...entry, temporary } : entry)), affected_shards: affectedShards };
  } catch (error) {
    await discardStaged(files);
    throw error;
  }
}

async function finish({ root, plan, read, dryRun, returnTexts, results, sideEffects, affectedShards }) {
  const changed = plan.changed();
  if (changed.length && !dryRun) await writeAll(root, plan, changed);
  return {
    version: 1,
    ok: true,
    dry_run: dryRun,
    status: changed.length ? (dryRun ? 'planned' : 'applied') : 'no-op',
    edits: results,
    ...sideEffects,
    files: changed.map((relative) => ({ path: relative, sha256: plan.text(relative) === null ? null : sha256(plan.text(relative)),
      ...(returnTexts ? { text: plan.text(relative) } : {}) })),
    affected_shards: affectedShards,
  };
}

// ---- CLI ----------------------------------------------------------------------------------------------------

function parseArgs(argv) {
  const [command, ...rest] = argv;
  const options = { command, word: null, record: null, sense: null, input: null, dryRun: false, json: false };
  for (let position = 0; position < rest.length; position += 1) {
    const flag = rest[position];
    const value = () => {
      const next = rest[position + 1];
      if (next === undefined) throw new PolishInputError(`${flag} needs a value`);
      position += 1;
      return next;
    };
    if (flag === '--word') options.word = value();
    else if (flag === '--record') options.record = value();
    else if (flag === '--sense') options.sense = value();
    else if (flag === '--input') options.input = value();
    else if (flag === '--dry-run') options.dryRun = true;
    else if (flag === '--json') options.json = true;
    else throw new PolishInputError(`unknown option ${flag}`);
  }
  return options;
}

export async function run(argv, { root = REPOSITORY_DIRECTORY } = {}) {
  const options = parseArgs(argv);
  if (options.command === 'show') {
    const result = await show(options, root);
    process.stdout.write(options.json ? `${JSON.stringify(result)}\n` : renderShow(result));
    return result;
  }
  if (options.command === 'apply') {
    if (!options.input) throw new PolishInputError('apply needs --input <edits.json>');
    const input = JSON.parse(options.input === '-' ? await new Promise((resolve) => {
      let text = '';
      process.stdin.setEncoding('utf8').on('data', (chunk) => { text += chunk; }).on('end', () => resolve(text));
    }) : await readFile(options.input, 'utf8'));
    // #12401: a formal single-word Polish names its word, whose spaced text-only Relations the CLI drops.
    if ([options.word, options.record, options.sense].filter((value) => value !== null).length !== 1) {
      throw new PolishInputError('apply needs exactly one of --word, --record or --sense (the Polish scope)');
    }
    const canonical = await loadCanonical(root);
    const result = await apply(input, { root, dryRun: options.dryRun, canonical, scope: selectSenses(canonical.index, options) });
    process.stdout.write(`${JSON.stringify(result)}\n`);
    return result;
  }
  throw new PolishInputError('usage: polish-cli.mjs show (--word <lemma>|--record <id>|--sense <sense id>) [--json] | apply (--word <lemma>|--record <id>|--sense <sense id>) --input <edits.json|-> [--dry-run]');
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  run(process.argv.slice(2)).catch((error) => {
    process.stderr.write(`${error.message}\n`);
    process.exitCode = error instanceof PolishInputError ? 2 : 1;
  });
}
