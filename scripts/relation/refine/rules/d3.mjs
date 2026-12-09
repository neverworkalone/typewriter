// D3 rule (#12313, #12401): the mechanical Drop of confirmed Policy (`p`) Senses. No model is called and nothing is
// judged: code derives every deletion from Canonical, the confirmed selection and this shard's own approved Relation file
// (`relation-SSS.jsonl`). No other shard's Relation file and no Candidate or Drop file is read or written.
//
// 1. Spaced text-only Relations: every text-only row of the own file whose source is a `p` Sense and whose text has an
//    inner space is dropped on its own; the Sense's other Relations stay. An ID Link is never dropped for a space in a
//    Canonical lemma (the D2 lemma-space Mechanical whole Drop does not apply to D3).
// 2. Whole Drop by a deterministic category: a `p` Sense whose category the data proves loses every own-file Relation
//    touching it at either end. Of the D2 categories 8-11 only 11 (a reference-only Sense: the gloss is exactly one
//    `→ <headword>` reference, read with the build's own `parseArrowReference`) is decidable from Canonical. 8 (proverb,
//    idiom), 9 (pure grammar) and 10 (pure unit) have no structured source data and are disabled: those Senses are kept.
//    The D2 POS limits stay (a verb or adjective only 9 or 11).
//
// The engine is the shared Drop CLI and Refinement core: `prepare` writes a checkpoint with no chunk (no AI session),
// `apply` plans the drops through the Relation-only Polish write path, `verify` recomputes the same deletions from the PR
// base, so no judgment is kept or needed. The relation-key concurrency contract of D1 (`latestKeys`) is unchanged.
import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';

import { parseArrowReference } from '../../../build/gloss-arrow-reference.mjs';
import { AdmissionVerifyError, shardCanonicalPath } from '../../admission.mjs';
import { exclusionKey, parseRelationJsonl } from '../../persisted-jsonl.mjs';
import { loadCanonical, spacedTextOnly } from '../../polish-cli.mjs';
import { fail, gitHead, jsonlLines, RefineInputError } from '../core.mjs';
import { diffSize, latestKeys, ownEntries } from './d1.mjs';
import {
  assertCleanSources, dataStatus, loadSelection, opsBetween, planOps, prState, revisionReader, writePlanned,
} from './s4.mjs';

export const label = 'D3';
export const scratch = 'relation-d3';
export const keyed = true;
export const crossShard = false;
export const relationsOnly = true;
// The checkpoint (no chunk, no decision) stays after apply like every Drop Stage's, so the War Room treats D3 alike.
export const keepDecisions = true;
export const inputPaths = ['data/relation-selection'];
export const chunkBounds = { minimum: 90, maximum: 100 };
export const scopedRow = null;
export const scopedName = null;

const keyOf = (row) => exclusionKey(row);
const keyName = (key) => key.replaceAll('\u0000', '|');
const ownRelationFile = (shard) => `data/relations/relation-${shard}.jsonl`;

export const usage = `Usage:
  node scripts/relation/d3-cli.mjs prepare --shard SSS                   # no chunk: D3 calls no model
  node scripts/relation/d3-cli.mjs apply --shard SSS
  node scripts/relation/d3-cli.mjs report --shard SSS [--out <file>]
  node scripts/relation/d3-cli.mjs decisions --shard SSS --base <sha> [--senses <id,...>] [--out <file>]
  node scripts/relation/d3-cli.mjs verify --shard SSS --base <sha> [--judgments <worktree>]   # the deterministic D3 drops, nothing else

D3 (#12313) drops, in this shard's own Relation file only: every text-only Relation of a confirmed p Sense whose text has
a space, and every Relation touching a confirmed p Sense of a deterministic category (11: reference-only gloss).
Categories 8, 9 and 10 have no structured source data and are disabled. There is nothing to judge or amend.`;

// ---- the deterministic rule -------------------------------------------------------------------------------------

/** Category 11: the gloss is exactly one `→ <headword>` reference (optionally ending with a period), nothing else. */
export function referenceOnly(gloss) {
  const reference = parseArrowReference(gloss);
  return reference?.ok === true && /^\.?$/u.test(gloss.slice(reference.offset + reference.text.length));
}

/** The D3 categories decidable from Canonical: only 11. 8, 9 and 10 have no official structured data (#12313 §3.2). */
export const CATEGORIES = [{ category: 11, applies: (sense) => referenceOnly(sense.gloss) }];

/** The D2 POS limits, unchanged: a verb or adjective may only be 9 or 11. */
export const allows = (pos, category) => !(pos === 'verb' || pos === 'adjective') || category === 9 || category === 11;

/**
 * The D3 deletions of one shard: `records` its Canonical records, `targets` its confirmed `p` Senses, `rows` its own
 * approved Relation rows. Returns the drops by relation key (`why`: `text` or `category`, a key once) and the counts.
 */
export function d3Plan(records, targets, rows) {
  const touched = new Set();
  for (const row of rows) {
    if (targets.has(row.source_sense_id)) touched.add(row.source_sense_id);
    if (!('text' in row) && targets.has(row.target_sense_id)) touched.add(row.target_sense_id);
  }
  const whole = new Map();
  for (const record of records) {
    for (const sense of record.senses) {
      if (!touched.has(sense.id)) continue;
      const found = CATEGORIES.find(({ category, applies }) => allows(sense.pos, category) && applies(sense, record));
      if (found) whole.set(sense.id, found.category);
    }
  }
  const drops = new Map();
  for (const row of rows) {
    if (targets.has(row.source_sense_id) && spacedTextOnly(row)) drops.set(keyOf(row), { row, why: 'text' });
  }
  for (const row of rows) {
    const key = keyOf(row);
    if (!drops.has(key) && (whole.has(row.source_sense_id) || (!('text' in row) && whole.has(row.target_sense_id)))) {
      drops.set(key, { row, why: 'category' });
    }
  }
  const byCategory = {};
  for (const category of whole.values()) byCategory[category] = (byCategory[category] ?? 0) + 1;
  const senses = { policy_senses: targets.size, touched: touched.size, no_relations: targets.size - touched.size,
    forced_text_drops: [...drops.values()].filter((drop) => drop.why === 'text').length,
    whole_drop_senses: whole.size, by_category: byCategory, removed_relations: drops.size, ai_tokens: 0 };
  return { drops, whole, senses };
}

const dropOp = ({ row }) => ({ op: 'drop', source_sense_id: row.source_sense_id,
  ...('text' in row ? { text: row.text } : { target_sense_id: row.target_sense_id }) });

async function shardRecords(root, shard) {
  const file = shardCanonicalPath(shard, root);
  return jsonlLines(await readFile(file, 'utf8'), file).map((line) => JSON.parse(line));
}

/** The D3 plan of the own file as `read` (relative path -> text | null) reads it. */
async function planAt(root, shard, read, records = null) {
  const rows = records ?? await shardRecords(root, shard);
  const { targets } = await loadSelection(root, shard, rows, label, 'p');
  const own = ownRelationFile(shard);
  const text = await read(own);
  return d3Plan(rows, targets, text ? parseRelationJsonl(text, own) : []);
}

function describeWhole(whole, records) {
  const senses = new Map(records.flatMap((record) => record.senses.map((sense) => [sense.id, { record, sense }])));
  return [...whole].sort(([a], [b]) => a.localeCompare(b, 'en', { numeric: true })).map(([id, category]) => {
    const { record, sense } = senses.get(id);
    return { sense: id, verdict: 'D', category, lemma: record.lemma, homograph: record.homograph_no ?? null, pos: sense.pos, gloss: sense.gloss };
  });
}

// ---- the engine hooks: nothing is shown to a model -------------------------------------------------------------

export const senseGroups = async () => [];
export const renderChunk = () => fail('D3 has no chunk');
export const renderPromptView = () => fail('D3 has no chunk');
export const recordView = () => fail('D3 has no chunk');
export const decisionIdentity = (decision) => [decision.sense];
export const saveSummary = () => ({});
export function assertDecisionShape() { fail('D3 checkpoint has an invalid decision; D3 keeps no judgment'); }
export async function parseDecisionText() { fail('D3 has no chunk to judge (#12313)'); }

// ---- apply, report, decisions, amend, verify ---------------------------------------------------------------------

/** `apply`: the D3 drops of the own file at HEAD, through the Relation-only Polish write path. */
export async function applyCheckpoint({ shard, root }) {
  gitHead(root);
  assertCleanSources(root, label);
  const canonical = await loadCanonical(root);
  const records = canonical.rowsByShard.get(shard);
  const differing = new Set(dataStatus(root));
  const { drops, senses } = await planAt(root, shard, revisionReader(root, 'HEAD', differing), records);
  const ops = [...drops.values()].map(dropOp);
  const planned = await planOps({ root, shard, ops, revision: 'HEAD', differing, canonical, reason: `${label} shard ${shard}`,
    only: new Set([ownRelationFile(shard)]) });
  const status = planned.files.length
    ? await writePlanned(root, planned.files, new Map(planned.files.map((file) => [file.path, file.original_sha256])), label)
    : 'no-change';
  return { status, senses, removed_relations: ops.length, affected_shards: planned.affected_shards,
    changed_files: planned.files.map((file) => file.path).sort() };
}

/** Working tree against HEAD: the D3 plan of HEAD and what `apply` changed. */
export async function reportWorktree({ shard, root }) {
  const records = await shardRecords(root, shard);
  const dirty = dataStatus(root).sort();
  const { whole, senses } = await planAt(root, shard, revisionReader(root, 'HEAD', new Set(dirty)), records);
  const ops = await opsBetween(revisionReader(root, 'HEAD', new Set(dirty)), revisionReader(root, 'HEAD', new Set()), dirty);
  return { senses, decisions: describeWhole(whole, records), removed_relations: ops.filter((op) => op.op === 'drop').length,
    other_edits: ops.filter((op) => op.op !== 'drop').length, changed_files: dirty, diff: diffSize(root, []) };
}

/** The PR's deterministic plan at its base; with `senses`, every base own-file Relation touching them and its fate. */
export async function listDecisions({ shard, root, base, head, senses = null }) {
  const records = await shardRecords(root, shard);
  const state = prState(root, base, head, label);
  const { drops, whole, senses: counts } = await planAt(root, shard, state.baseRead, records);
  const ops = await opsBetween(state.baseRead, state.headRead, state.changed);
  const result = { shard, base, head, senses: counts, decisions: describeWhole(whole, records),
    removed_relations: ops.filter((op) => op.op === 'drop').length, other_edits: ops.filter((op) => op.op !== 'drop').length,
    changed_files: state.changed, diff: diffSize(root, [base, head]) };
  if (senses) {
    const dropped = new Set(ops.filter((op) => op.op === 'drop').map(keyOf));
    const own = await state.baseRead(ownRelationFile(shard));
    result.rows = (own ? parseRelationJsonl(own, ownRelationFile(shard)) : [])
      .filter((row) => senses.has(row.source_sense_id) || (!('text' in row) && senses.has(row.target_sense_id)))
      .map((row) => ({ status: dropped.has(keyOf(row)) ? 'drop' : 'keep', rule: drops.get(keyOf(row))?.why ?? null,
        source_sense_id: row.source_sense_id, ...('text' in row ? { text: row.text } : { target_sense_id: row.target_sense_id }),
        type: row.type, relevance: row.relevance }));
  }
  return result;
}

/** D3 keeps no judgment: its drops follow from the data, so there is nothing to amend. */
export async function amendDecisions() {
  throw new RefineInputError('D3 has no judgment to amend: its drops are deterministic (#12313). '
    + 'A defect of the rule or the CLI goes to the shared-defect path.');
}

/**
 * `verify`: the PR (base..head) drops exactly the D3 plan of its base, recomputed from Canonical, the selection and the
 * own Relation file: only that file changes, only by drops, every dropped key is planned, and every planned key is
 * dropped — except a latest approved key (`latestKeys`, #10338/#10517), which must stay at its base value. A spaced ID
 * Link dropped for its space alone is an unplanned drop and fails. `saved` and `history` keep the Drop CLI's shape.
 */
export async function verifyDecisions({ shard, root, base, head, history = null }) {
  const errors = [];
  const own = ownRelationFile(shard);
  const paths = execFileSync('git', ['diff', '--name-only', '--no-renames', base, head], { cwd: root, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 })
    .split('\n').filter(Boolean);
  for (const file of paths.filter((file) => file !== own)) errors.push(`${file}: a ${label} PR changes ${own} only`);
  const state = prState(root, base, head, label);
  const { drops, senses } = await planAt(root, shard, state.baseRead);
  const ops = await opsBetween(state.baseRead, state.headRead, state.changed);
  const dropped = new Set();
  for (const op of ops) {
    const key = keyOf(op);
    if (op.op !== 'drop') errors.push(`${keyName(key)}: a ${label} PR only drops Relations (${op.op})`);
    else if (!drops.has(key)) errors.push(`${keyName(key)}: dropped, but no D3 rule drops it`);
    else dropped.add(key);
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
  let keptLatest = 0;
  for (const key of drops.keys()) {
    if (dropped.has(key)) continue;
    if (latest.has(key)) keptLatest += 1;
    else errors.push(`${keyName(key)}: planned by D3 (${drops.get(key).why}) but not dropped`);
  }
  if (errors.length) throw new AdmissionVerifyError('d3-scope', errors, `${label} verify failed: ${errors.length} finding(s)`);
  return { version: 1, ok: true, shard, scope: 'd3-rule', senses, removed_relations: dropped.size, kept_latest: keptLatest,
    changed_files: state.changed.length };
}
