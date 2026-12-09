// D1 rule (#10171): whole Drop of confirmed Skip Senses. The model judges only whether each confirmed `s` Sense
// (#10174) clearly falls in one of the 11 whole-Drop categories, from its headword, POS, full gloss and homograph
// number; it sees no Relation list. Code then drops every approved Relation stored in this shard's own Relation file
// (`relation-SSS.jsonl`, #10330) that touches a `D` Sense at either end, through the Relation-only Polish write path
// (#9929). No other shard's Relation file is read or written: a row another shard owns toward a `D` Sense stays for that
// shard's own later refinement, and one stored row still projects in both directions. No Candidate or Drop file is
// read or written.
//
// `createDropRule` is the one rule of every Drop Stage: D2 (#11943, `rules/d2.mjs`) only gives it a longer category
// list, a Mechanical Drop and the categories each POS allows. D1 is its profile at the end of this file.
//
// The judgments are the PR's own record: the checkpoint and the prepared views it is bound to stay after apply
// (`keepDecisions`), so report, decisions and amend read the same Sense verdicts. Nothing is committed for them.
import { execFileSync } from 'node:child_process';

import { AdmissionVerifyError, shardCanonicalPath } from '../../admission.mjs';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';

import { discardStaged, loadCanonical, scanTouching, stageText } from '../../polish-cli.mjs';
import { exclusionKey } from '../../persisted-jsonl.mjs';
import { jsonlEntries, mergeJsonl } from '../../relation-delta.mjs';
import { escapeField, fail, gitHead, jsonlLines, RefineInputError, viewDigest } from '../core.mjs';
import {
  amendTargets, assertCleanSources, dataStatus, loadSelection, opsBetween, planOps, prState, revisionReader,
  writePlanned,
} from './s4.mjs';

export const keyed = true;
export const crossShard = false;
export const relationsOnly = true;
export const keepDecisions = true;
export const inputPaths = ['data/relation-selection'];
// About 100 Sense judgments a chunk (a group weighs its Sense count); a record is never split.
export const chunkBounds = { minimum: 90, maximum: 100 };
// A keyed rule has no Stage 2 Part-scoped mode.
export const scopedRow = null;
export const scopedName = null;

const VERDICTS = new Set(['D', 'N', 'H', 'P']);
const keyOf = (row) => exclusionKey(row);
const touchedSenses = (rows, senses) => {
  const touched = new Set();
  for (const row of rows) {
    if (senses.has(row.source_sense_id)) touched.add(row.source_sense_id);
    if (!('text' in row) && senses.has(row.target_sense_id)) touched.add(row.target_sense_id);
  }
  return touched;
};
const describeMechanical = (senses) => [...senses].map((sense) => ({ sense, verdict: 'M', category: null }));
const sha256 = (text) => (text === null ? null : createHash('sha256').update(text, 'utf8').digest('hex'));
const touches = (row, senseIds) => senseIds.has(row.source_sense_id) || (!('text' in row) && senseIds.has(row.target_sense_id));
const ownRelationFile = (shard) => `data/relations/relation-${shard}.jsonl`;
const selectedSenses = (selection, value = 's') => new Set([...selection.decisions].filter(([, decision]) => decision === value).map(([id]) => id));

// ---- prepare --------------------------------------------------------------------------------------------------

export function renderChunk(groups, index, number, total) {
  let senseNumber = 0;
  const senses = groups.flatMap(({ record, senses: entries }) => entries.map(({ sense }) => ({
    n: ++senseNumber, lemma: record.lemma, homograph: record.homograph_no ?? null, pos: sense.pos, gloss: sense.gloss,
    record_id: record.id, sense_id: sense.id, relations: [],
  })));
  return { chunk: String(number).padStart(3, '0'), total_chunks: total, sense_count: senseNumber, relation_count: 0, senses };
}

/** Compact tab-separated model input: `W` headword and homograph number (`-` when none), `S<n>` POS and gloss. */
export function renderPromptView(chunk) {
  const total = String(chunk.total_chunks).padStart(3, '0');
  const lines = [`chunk ${chunk.chunk}/${total} senses ${chunk.sense_count}`];
  const row = (...fields) => lines.push(fields.map((field) => escapeField(String(field))).join('\t'));
  let record = null;
  for (const sense of chunk.senses) {
    if (sense.record_id !== record) {
      record = sense.record_id;
      row('W', sense.lemma, sense.homograph ?? '-');
    }
    row(`S${sense.n}`, sense.pos, sense.gloss);
  }
  return lines.join('\n');
}

// ---- decisions ------------------------------------------------------------------------------------------------

export const decisionIdentity = (decision) => [decision.sense, decision.verdict, decision.category];

export function saveSummary(decisions, view) {
  const count = (verdict) => decisions.filter((decision) => decision.verdict === verdict).length;
  return { senses: view.sense_count, dropped: count('D'), not_target: count('N'), held: count('H'), policy_skipped: count('P'),
    discarded: [] };
}

const shardsOf = (files) => [...new Set(files.map((file) => /relation-(\d{3})\.jsonl$/u.exec(file)?.[1]).filter(Boolean))].sort();

const dSenses = (decisions) => new Set(decisions.filter((decision) => decision.verdict === 'D').map((decision) => decision.sense));

/** The approved Relations of this shard's own file (as `reader` reads it) touching `senses`; no other file is read. */
const ownTouching = async (root, shard, senses, reader = null) => (senses.size
  ? (await scanTouching(root, senses, new Map(), { reader, relationsOnly: true, only: new Set([ownRelationFile(shard)]) })).relations
  : []);

/** One drop edit for every own-file Relation key touching a `D` Sense in the data `reader` reads; a key once. */
async function dropOps(root, shard, senses, reader = null) {
  const relations = await ownTouching(root, shard, senses, reader);
  const ops = new Map();
  for (const { row } of relations) {
    if (!touches(row, senses)) continue;
    ops.set(keyOf(row), { op: 'drop', source_sense_id: row.source_sense_id,
      ...('text' in row ? { text: row.text } : { target_sense_id: row.target_sense_id }) });
  }
  return [...ops.values()];
}

/**
 * Own-file keys a relation-key replay of this PR kept at the latest value (#10338). Every two-parent merge commit in
 * `base..<head>` (for each of `heads`) whose own Relation file is exactly the official 3-way merge of its parents
 * (`mergeJsonl`: merge base, first parent = the PR, second = the latest data) is a replay; its reported conflicts are
 * the exact keys the latest data changed after the PR's base. Nothing else is exempt, and no record is written.
 */
export function replayKept(root, shard, base, heads) {
  const run = (args) => {
    try { return execFileSync('git', args, { cwd: root, encoding: 'utf8', maxBuffer: 1 << 30, stdio: ['ignore', 'pipe', 'pipe'] }); }
    catch { return null; }
  };
  const own = ownRelationFile(shard);
  const blob = (revision) => run(['show', `${revision}:${own}`]);
  const kept = new Set();
  const merges = new Set(heads.filter(Boolean).flatMap((head) => (run(['rev-list', '--merges', '--parents', `${base}..${head}`]) ?? '')
    .split('\n').filter(Boolean)));
  for (const line of merges) {
    const [merge, ours, theirs, ...more] = line.split(' ');
    if (more.length || !theirs) continue;
    const common = run(['merge-base', ours, theirs])?.trim();
    if (!common) continue;
    const merged = mergeJsonl({ base: blob(common), ours: blob(ours), theirs: blob(theirs), family: 'Relation', label: own });
    if (merged.text !== blob(merge)) continue;
    for (const key of merged.conflicts) kept.add(key.slice(2));
  }
  return kept;
}

const git = (root, args) => execFileSync('git', args, { cwd: root, encoding: 'utf8', maxBuffer: 1 << 30, stdio: ['ignore', 'pipe', 'pipe'] });

/**
 * The PR's original work base (#10517): the first parent of the oldest commit on the PR head's first-parent chain that
 * `base` does not contain. A replay merge keeps the PR as its first parent, so this is the commit D1 was prepared on
 * before any replay; for a squash merge `prHead` is the kept judgments' PR head. A Git failure throws: it never
 * widens what is protected.
 */
export function workBase(root, base, prHead) {
  const own = git(root, ['rev-list', '--first-parent', prHead, `^${base}`]).split('\n').filter(Boolean);
  return own.length ? git(root, ['rev-parse', `${own.at(-1)}^1`]).trim() : base;
}

/** This shard's own Relation file at `revision` as exclusion key → row entry; an absent file (not a failure) is empty. */
export function ownEntries(root, shard, revision) {
  const own = ownRelationFile(shard);
  if (!git(root, ['ls-tree', '--name-only', revision, '--', own]).trim()) return new Map();
  const rows = jsonlEntries(git(root, ['show', `${revision}:${own}`]), 'Relation', `${own}@${revision.slice(0, 10)}`);
  return new Map([...rows].map(([key, entry]) => [key.slice(2), entry]));   // drop the `R\0` delta-key prefix
}

/**
 * The own-file keys whose latest approved value this PR must keep (#10338, #10517): the same-key conflicts a
 * relation-key replay kept (`replayKept`), and every key the approved master side added after the PR's work base
 * (absent there, present at `base`). A D1 prepared earlier never drops a newer Relation by its older D verdicts.
 * Verify and amend both use this set; the caller checks that each key is kept at its `base` value.
 */
export function latestKeys(root, shard, { base, prHead, heads, baseRows }) {
  const keys = replayKept(root, shard, base, heads);
  const work = workBase(root, base, prHead);
  if (work !== base) {
    const before = ownEntries(root, shard, work);
    for (const key of baseRows().keys()) if (!before.has(key)) keys.add(key);
  }
  return keys;
}

export function diffSize(root, args) {
  const numstat = execFileSync('git', ['diff', '--numstat', '--no-renames', ...args, '--', 'data/relations'], { cwd: root, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 })
    .split('\n').filter(Boolean).map((line) => line.split('\t'));
  const bytes = execFileSync('git', ['diff', '--no-renames', '--no-color', ...args, '--', 'data/relations'], { cwd: root, maxBuffer: 1024 * 1024 * 1024 }).length;
  return { files: numstat.length, insertions: numstat.reduce((sum, [added]) => sum + Number(added), 0),
    deletions: numstat.reduce((sum, [, removed]) => sum + Number(removed), 0), bytes };
}

/**
 * The whole-Drop rule of one Drop Stage. `categories` is the regular expression of a D category and `range` how the
 * grammar names them. `mechanical(record)`, when given, is the Stage's Mechanical Drop: its confirmed `s` Senses are D
 * by rule, kept apart from the model's judgments (`checkpoint.mechanical`) and never shown to it. `allows(pos,
 * category)`, when given, is whether a Sense of that POS may be D under that category; save, salvage, apply, amend and
 * verify all refuse a D it does not allow, and none turns it into N or H.
 */
export function createDropRule({ label, slug, categories, range, mechanical = null, allows = null, decision = 's' }) {
  const skipSenses = (selection) => selectedSenses(selection, decision);
  const category = new RegExp(`^(?:${categories})$`, 'u');
  /** The persisted value of a category token: a number for 1-11, the token itself otherwise; null when unknown. */
  const categoryOf = (raw) => (category.test(raw ?? '') ? (/^\d+$/u.test(raw) ? Number(raw) : raw) : null);
  const usage = `Usage:
  node scripts/relation/${slug}-cli.mjs prepare --shard SSS
  node scripts/relation/${slug}-cli.mjs read-chunk --shard SSS [--chunk NNN [--record <record_id>]] [--out <file>]
  node scripts/relation/${slug}-cli.mjs refresh-pending --shard SSS
  node scripts/relation/${slug}-cli.mjs save-chunk --shard SSS --in <decisions.txt>
  node scripts/relation/${slug}-cli.mjs save-chunk --shard SSS --chunk NNN --in <decisions.txt> --expect-view-sha256 <hash>
  node scripts/relation/${slug}-cli.mjs salvage-chunk --shard SSS --chunk NNN --in <answer.txt> [--keep <settled.txt>] --expect-view-sha256 <hash>
  node scripts/relation/${slug}-cli.mjs apply --shard SSS
  node scripts/relation/${slug}-cli.mjs report --shard SSS [--out <file>]
  node scripts/relation/${slug}-cli.mjs decisions --shard SSS --base <sha> [--senses <id,...>] [--out <file>]
  node scripts/relation/${slug}-cli.mjs amend --shard SSS --base <sha> --in <delta.txt>
  node scripts/relation/${slug}-cli.mjs verify --shard SSS --base <sha> [--judgments <worktree>]   # every own-file D Relation dropped (or a latest approved key kept at its value), nothing else

${mechanical ? 'Senses of a multi-word lemma are Mechanical Drops recorded by prepare; they are never shown or amended.\n' : ''}A chunk answer is "chunk NNN" and then exactly one verdict for every shown Sense:
  D <n> <${range}>    whole Drop, with its category number
  N <n> [<n>...]  not in a category
  H <n> [<n>...]  unclear: held; its Relations stay unchanged
${allows ? 'A verb or adjective Sense may be D under 9 or 11 only.\n' : ''}An amend delta is "amend" and then D <sense_id> <${range}> | N <sense_id> | H <sense_id> lines.`;

  /**
   * One group per Canonical record with confirmed `s` Senses that a Relation stored in this shard's own file touches
   * (either end, #10330). An `s` Sense with no such Relation has nothing for this shard to drop and is not judged.
   */
  async function senseGroups(context, { root, shard }) {
    const skipped = skipSenses(await loadSelection(root, shard, context.canonicalRows, label));
    const touched = touchedSenses(context.ownRelations, skipped);
    return context.canonicalRows.filter((record) => !mechanical?.(record)).map((record) => {
      const senses = record.senses.filter((sense) => touched.has(sense.id)).map((sense) => ({ sense, relations: [] }));
      return { record, senses, relations: [], weight: senses.length };
    }).filter((group) => group.senses.length);
  }

  /** The confirmed `s` Senses of the records the Stage drops by rule, recomputed from Canonical and the selection. */
  const ruledSenses = (records, skipped) => new Set(mechanical ? records.filter((record) => mechanical(record))
    .flatMap((record) => record.senses.map((sense) => sense.id)).filter((id) => skipped.has(id)) : []);

  async function shardRecords(root, shard) {
    if (!mechanical) return [];
    const file = shardCanonicalPath(shard, root);
    return jsonlLines(await readFile(file, 'utf8'), file).map((line) => JSON.parse(line));
  }

  /** `prepare`: the ruled Senses this shard's own file touches, recorded apart from the model's judgments. */
  async function mechanicalSenses(context, { root, shard }) {
    const skipped = skipSenses(await loadSelection(root, shard, context.canonicalRows, label));
    return [...touchedSenses(context.ownRelations, ruledSenses(context.canonicalRows, skipped))].sort();
  }

  /** The recorded Mechanical Drops: each must still be a ruled Sense, never a recorded fill-in. */
  function recordedMechanical(checkpoint, ruled) {
    const recorded = checkpoint.mechanical ?? [];
    for (const id of recorded) if (!ruled.has(id)) fail(`${label} checkpoint records ${id}, which is not a Mechanical Drop Sense`);
    return new Set(recorded);
  }

  /** One record of a prepared chunk view (#10047), keeping the chunk's own Sense numbers. */
  function recordView(view, record) {
    if (!/^w\d+$/u.test(record ?? '')) fail('--record must be a Canonical record ID such as w123');
    const senses = view.senses.filter((sense) => sense.record_id === record);
    if (!senses.length) fail(`${label} chunk ${view.chunk} has no record ${record}`);
    return { ...view, sense_count: senses.length, senses };
  }

  /**
   * A saved decision: one shown Sense, its verdict (`D` whole Drop, `N` not a category, `H` held, `P` a Policy Skip of
   * its record, #10047), the category of a `D` and the digest of the prepared view it was made on.
   */
  function assertDecisionShape(decision) {
    const category = decision.category;
    if (Object.keys(decision).sort().join(',') !== 'category,chunk,sense,verdict,view' || typeof decision.sense !== 'string'
        || !VERDICTS.has(decision.verdict) || !/^[0-9a-f]{64}$/u.test(decision.view ?? '')
        || (decision.verdict === 'D' ? categoryOf(String(category)) !== category : category !== null)) {
      fail(`${label} checkpoint has an invalid decision`);
    }
  }

  function assertSkipView(view, skipped) {
    for (const sense of view.senses) {
      if (!skipped.has(sense.sense_id)) throw new RefineInputError(`${label} prepared view contains non-Skip Sense ${sense.sense_id}`);
      if (mechanical?.(sense)) throw new RefineInputError(`${label} prepared view contains Mechanical Drop Sense ${sense.sense_id}`);
    }
  }

  /**
   * Parse one chunk answer strictly: every shown Sense gets exactly one verdict. A missing, repeated or conflicting
   * verdict, an unknown number, category or line refuses the whole answer — a missing verdict is never read as N, H or
   * P. The Supervisor's `P <record_id...>` covers every shown Sense of those records.
   */
  async function parseDecisionText(text, view, checkpoint, { explicit = false, root } = {}) {
    if (typeof text !== 'string') fail(`${label} chunk decisions must be text`);
    assertSkipView(view, skipSenses(await loadSelection(root, checkpoint.shard, null, label)));
    const lines = text.split(/\r?\n/u).map((line) => line.trim()).filter(Boolean);
    const match = /^chunk\s+(\d{3})$/u.exec(lines[0] ?? '');
    if (!match || match[1] !== view.chunk) fail(`decision input must begin with "chunk ${view.chunk}"`);
    if (!explicit && checkpoint.completed_chunks.includes(view.chunk)) fail(`${label} chunk ${view.chunk} is already saved`);
    if (lines.length === 1) fail(`${label} chunk ${view.chunk} has no judgment`);
    const senses = new Map(view.senses.map((sense) => [sense.n, sense]));
    const verdicts = new Map();
    const assign = (sense, verdict, category, line) => {
      if (verdicts.has(sense.n)) fail(`${label} chunk ${view.chunk} judges Sense ${sense.n} more than once (${line})`);
      verdicts.set(sense.n, { verdict, category });
    };
    const number = (raw, line) => {
      const sense = /^[1-9]\d*$/u.test(raw ?? '') ? senses.get(Number(raw)) : undefined;
      if (!sense) fail(`${label} chunk ${view.chunk} names unknown Sense ${raw} (${line})`);
      return sense;
    };
    for (const line of lines.slice(1)) {
      const [verb, ...rest] = line.split(/\s+/u);
      if (verb === 'D') {
        const category = categoryOf(rest[1]);
        if (rest.length !== 2 || category === null) fail(`${label} chunk ${view.chunk} D must be "D <n> <${range}>" (${line})`);
        const sense = number(rest[0], line);
        if (allows && !allows(sense.pos, category)) fail(`${label} chunk ${view.chunk} D must be 9 or 11 for a verb or adjective Sense (${line})`);
        assign(sense, 'D', category, line);
      } else if (verb === 'N' || verb === 'H') {
        if (!rest.length) fail(`${label} chunk ${view.chunk} ${verb} names no Sense (${line})`);
        for (const raw of rest) assign(number(raw, line), verb, null, line);
      } else if (verb === 'P') {
        if (!rest.length) fail(`${label} chunk ${view.chunk} has a P line without a record`);
        for (const record of rest) {
          const owned = view.senses.filter((sense) => sense.record_id === record);
          if (!/^w\d+$/u.test(record) || !owned.length) fail(`${label} chunk ${view.chunk} P names unknown record ${record}`);
          for (const sense of owned) assign(sense, 'P', null, line);
        }
      } else {
        fail(`${label} chunk ${view.chunk} has an unknown line; use D, N or H (${line.slice(0, 120)})`);
      }
    }
    const missing = view.senses.filter((sense) => !verdicts.has(sense.n)).map((sense) => sense.n);
    if (missing.length) fail(`${label} chunk ${view.chunk} has no verdict for Sense ${missing.slice(0, 20).join(', ')}`);
    const digest = viewDigest(view);
    const decisions = view.senses.map((sense) => ({ chunk: view.chunk, sense: sense.sense_id, ...verdicts.get(sense.n), view: digest }));
    return { decisions, discarded: [] };
  }

  // ---- partial recovery (#11365) ---------------------------------------------------------------------------------

  /**
   * Every well-formed verdict of an answer by shown Sense. A malformed line, or a D its Sense's POS does not allow, is
   * skipped whole: no token is salvaged.
   */
  function verdictLines(text, view) {
    const lines = String(text).split(/\r?\n/u).map((line) => line.trim()).filter(Boolean);
    if (lines[0]?.split(/\s+/u).join(' ') !== `chunk ${view.chunk}`) fail(`decision input must begin with "chunk ${view.chunk}"`);
    const shown = new Map(view.senses.map((sense) => [String(sense.n), sense]));
    const found = new Map();
    const add = (n, verdict) => { if (shown.has(n)) found.set(Number(n), (found.get(Number(n)) ?? new Set()).add(verdict)); };
    for (const line of lines.slice(1)) {
      const drop = /^D\s+([1-9]\d*)\s+(\S+)$/u.exec(line);
      const category = drop ? categoryOf(drop[2]) : null;
      if (category !== null) {
        if (!allows || !shown.has(drop[1]) || allows(shown.get(drop[1]).pos, category)) add(drop[1], `D ${drop[2]}`);
      }
      else if (/^[NH](?:\s+[1-9]\d*)+$/u.test(line)) {
        const [verb, ...numbers] = line.split(/\s+/u);
        for (const n of numbers) add(n, verb);
      }
    }
    return found;
  }

  /**
   * The verdicts an answer settles for one prepared view. Identical repeats collapse; a Sense with different verdicts is
   * unresolved (none is picked). `keepText` holds verdicts settled earlier on the same view: they win and the new answer
   * only fills the other Senses. Nothing is filled in; the strict save stays the authority.
   */
  function salvageDecisions(text, view, keepText = null) {
    const kept = keepText === null ? new Map() : verdictLines(keepText, view);
    const answered = verdictLines(text, view);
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
    for (const [n, verdict] of settled) if (verdict.startsWith('D ')) lines.push(`D ${n} ${verdict.slice(2)}`);
    for (const verb of ['N', 'H']) {
      const numbers = settled.filter(([, verdict]) => verdict === verb).map(([n]) => n);
      if (numbers.length) lines.push(`${verb} ${numbers.join(' ')}`);
    }
    return { text: `${lines.join('\n')}\n`, unresolved, conflicts };
  }

  // ---- kept judgments -------------------------------------------------------------------------------------------

  /**
   * Bind every saved decision to its prepared view: the view must still hash to the digest the decision was made on,
   * and every shown Sense has exactly one decision. A restored or edited checkpoint that does not match fails closed.
   */
  async function boundDecisions(checkpoint, readView, skipped) {
    if (checkpoint.completed_chunks.length !== checkpoint.chunk_total) fail(`${label} has ${checkpoint.completed_chunks.length}/${checkpoint.chunk_total} completed chunks`);
    const bySense = new Map(checkpoint.decisions.map((decision) => [decision.sense, decision]));
    if (bySense.size !== checkpoint.decisions.length) fail(`${label} checkpoint judges a Sense more than once`);
    const senses = new Map();
    for (let number = 1; number <= checkpoint.chunk_total; number += 1) {
      const chunk = String(number).padStart(3, '0');
      const raw = await readView(chunk);
      const view = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (view?.chunk !== chunk || !Array.isArray(view.senses)) fail(`${label} prepared chunk ${chunk} is unavailable or does not match its name`);
      assertSkipView(view, skipped);
      const digest = viewDigest(view);
      for (const sense of view.senses) {
        const decision = bySense.get(sense.sense_id);
        if (!decision || decision.chunk !== chunk || decision.view !== digest) {
          fail(`${label} decision of ${sense.sense_id} is not bound to prepared chunk ${chunk}; the checkpoint and its views do not match`);
        }
        senses.set(sense.sense_id, sense);
      }
    }
    if (senses.size !== bySense.size) fail(`${label} checkpoint judges a Sense that no prepared view shows`);
    return { decisions: checkpoint.decisions, senses };
  }

  /** The kept D verdicts the POS of their shown Sense does not allow, named: an older policy's judgments. */
  const forbidden = (decisions, senses) => (allows ? decisions
    .filter((decision) => decision.verdict === 'D' && !allows(senses.get(decision.sense).pos, decision.category))
    .map((decision) => `${decision.sense}: D ${decision.category} is not allowed for POS ${senses.get(decision.sense).pos}`) : []);

  /** A decision with its Sense as the prepared view showed it (no Canonical load). */
  const describe = (decision, senses) => {
    const shown = senses.get(decision.sense);
    return { sense: decision.sense, verdict: decision.verdict, category: decision.category, chunk: decision.chunk,
      lemma: shown.lemma, homograph: shown.homograph, pos: shown.pos, gloss: shown.gloss };
  };

  function summarize(decisions, skipped, ruled = new Set()) {
    const count = (verdict) => decisions.filter((decision) => decision.verdict === verdict).length;
    const byCategory = {};
    for (const decision of decisions) if (decision.verdict === 'D') byCategory[decision.category] = (byCategory[decision.category] ?? 0) + 1;
    return { skip_senses: skipped.size, judged: decisions.length, no_relations: skipped.size - decisions.length - ruled.size,
      ...(mechanical ? { mechanical: ruled.size } : {}),
      dropped: count('D'), not_target: count('N'), held: count('H'), policy_skipped: count('P'),
      by_category: Object.fromEntries(Object.entries(byCategory).sort(([a], [b]) => a.localeCompare(b, 'en', { numeric: true }))) };
  }

  // ---- apply, report, decisions, amend --------------------------------------------------------------------------

  /** `apply`: every own-file Relation touching a `D` Sense in the current data, dropped through one Polish plan. */
  async function applyCheckpoint({ shard, root, checkpoint, readView }) {
    gitHead(root);
    assertCleanSources(root, label);
    const canonical = await loadCanonical(root);
    const skipped = skipSenses(await loadSelection(root, shard, canonical.rowsByShard.get(shard), label));
    const { decisions, senses } = await boundDecisions(checkpoint, readView, skipped);
    const refused = forbidden(decisions, senses);
    if (refused.length) fail(`${label} apply refused; ${refused.join('; ')}`);
    const ruled = recordedMechanical(checkpoint, ruledSenses(canonical.rowsByShard.get(shard), skipped));
    const ops = await dropOps(root, shard, new Set([...dSenses(decisions), ...ruled]));
    const planned = await planOps({ root, shard, ops, revision: 'HEAD', differing: new Set(dataStatus(root)), canonical,
      reason: `${label} shard ${shard}`, only: new Set([ownRelationFile(shard)]) });
    const status = planned.files.length
      ? await writePlanned(root, planned.files, new Map(planned.files.map((file) => [file.path, file.original_sha256])), label)
      : 'no-change';
    return { status, senses: summarize(decisions, skipped, ruled), removed_relations: ops.length,
      affected_shards: planned.affected_shards, changed_files: planned.files.map((file) => file.path).sort() };
  }

  /** Working tree against HEAD: the kept judgments and what `apply` changed. */
  async function reportWorktree({ shard, root, saved }) {
    const skipped = skipSenses(await loadSelection(root, shard, null, label));
    const checkpoint = await saved.loadCheckpoint();
    const { decisions, senses } = await boundDecisions(checkpoint, saved.readView, skipped);
    const ruled = recordedMechanical(checkpoint, ruledSenses(await shardRecords(root, shard), skipped));
    const dirty = dataStatus(root).sort();
    const ops = await opsBetween(revisionReader(root, 'HEAD', new Set(dirty)), revisionReader(root, 'HEAD', new Set()), dirty);
    return { senses: summarize(decisions, skipped, ruled),
      decisions: [...decisions.map((decision) => describe(decision, senses)), ...describeMechanical(ruled)],
      removed_relations: ops.filter((op) => op.op === 'drop').length, other_edits: ops.filter((op) => op.op !== 'drop').length,
      changed_files: dirty, changed_shards: shardsOf(dirty), diff: diffSize(root, []) };
  }

  /** The PR's kept judgments; with `senses`, every base own-file Relation touching them and whether this PR drops it. */
  async function listDecisions({ shard, root, base, head, senses = null, saved }) {
    const skipped = skipSenses(await loadSelection(root, shard, null, label));
    const checkpoint = await saved.loadCheckpoint();
    const { decisions, senses: shown } = await boundDecisions(checkpoint, saved.readView, skipped);
    const ruled = recordedMechanical(checkpoint, ruledSenses(await shardRecords(root, shard), skipped));
    const state = prState(root, base, head, label);
    const ops = await opsBetween(state.baseRead, state.headRead, state.changed);
    const result = { shard, base, head, senses: summarize(decisions, skipped, ruled),
      decisions: [...decisions.map((decision) => describe(decision, shown)), ...describeMechanical(ruled)],
      removed_relations: ops.filter((op) => op.op === 'drop').length, other_edits: ops.filter((op) => op.op !== 'drop').length,
      changed_files: state.changed, changed_shards: shardsOf(state.changed), diff: diffSize(root, [base, head]) };
    if (senses) {
      const dropped = new Set(ops.filter((op) => op.op === 'drop').map((op) => keyOf(op)));
      const relations = await ownTouching(root, shard, senses, state.baseRead);
      result.rows = relations.map(({ row }) => ({ status: dropped.has(keyOf(row)) ? 'drop' : 'keep', source_sense_id: row.source_sense_id,
        ...('text' in row ? { text: row.text } : { target_sense_id: row.target_sense_id }), type: row.type, relevance: row.relevance }));
    }
    return result;
  }

  const SENSE_ID = /^w\d+-s\d+$/u;

  /**
   * `amend <delta>`: change kept Sense verdicts (`D <sense_id> <1-11>`, `N <sense_id>`, `H <sense_id>`). The new
   * judgments are computed in memory; the PR's data is rebuilt from the base with the whole new `D` set (a Relation
   * stays dropped while either end is still `D`), and the data files and the checkpoint are installed together, or
   * neither is. A Policy Skip is not amended.
   */
  async function amendDecisions({ shard, root, base, head, text, saved }) {
    assertCleanSources(root, label);
    const lines = text.split(/\r?\n/u).map((line) => line.trim()).filter(Boolean);
    if (lines[0] !== 'amend' || lines.length < 2) throw new RefineInputError(`${label} amend input must be "amend" followed by D, N or H rows`);
    const canonical = await loadCanonical(root);
    const skipped = skipSenses(await loadSelection(root, shard, canonical.rowsByShard.get(shard), label));
    const checkpointText = await saved.checkpointText();
    const checkpoint = saved.parseCheckpoint(checkpointText);
    const { decisions, senses } = await boundDecisions(checkpoint, saved.readView, skipped);
    const ruled = recordedMechanical(checkpoint, ruledSenses(canonical.rowsByShard.get(shard), skipped));
    const bySense = new Map(decisions.map((decision) => [decision.sense, decision]));
    const changes = new Map();
    for (const line of lines.slice(1)) {
      const [verb, sense, raw, ...extra] = line.split(/\s+/u);
      const category = verb === 'D' ? categoryOf(raw) : null;
      if (!['D', 'N', 'H'].includes(verb) || !SENSE_ID.test(sense ?? '') || extra.length
          || (verb === 'D' ? category === null : raw !== undefined)) throw new RefineInputError(`invalid ${label} amend line ${JSON.stringify(line)}`);
      if (ruled.has(sense)) throw new RefineInputError(`${label} amend cannot change the Mechanical Drop of ${sense}`);
      const current = bySense.get(sense);
      if (!current) throw new RefineInputError(`${label} amend names ${sense}, which this PR did not judge`);
      if (current.verdict === 'P') throw new RefineInputError(`${label} amend cannot change the Policy Skip of ${sense}`);
      if (changes.has(sense)) throw new RefineInputError(`${label} amend names ${sense} twice`);
      if (verb === 'D' && allows && !allows(senses.get(sense).pos, category)) {
        throw new RefineInputError(`${label} amend D must be 9 or 11 for a verb or adjective Sense (${line})`);
      }
      changes.set(sense, { verdict: verb, category });
    }
    const next = decisions.map((decision) => (changes.has(decision.sense) ? { ...decision, ...changes.get(decision.sense) } : decision))
      .sort((a, b) => a.chunk.localeCompare(b.chunk) || JSON.stringify(decisionIdentity(a)).localeCompare(JSON.stringify(decisionIdentity(b))));
    const refused = forbidden(next, senses);
    if (refused.length) throw new RefineInputError(`${label} amend must also correct ${refused.join('; ')}`);
    const state = prState(root, base, head, label);
    // The latest approved keys (a replay's conflicts, keys master added after the work base): never re-drop them.
    const kept = latestKeys(root, shard, { base, prHead: head, heads: [head], baseRows: () => ownEntries(root, shard, base) });
    const ops = (await dropOps(root, shard, new Set([...dSenses(next), ...ruled]), state.baseRead)).filter((op) => !kept.has(keyOf(op)));
    const planned = await planOps({ root, shard, ops, revision: base, differing: state.differing, canonical, reason: `${label} shard ${shard}`,
      only: new Set([ownRelationFile(shard)]) });
    const { files, expected } = await amendTargets(root, state, planned);
    try {
      files.push(await stageText(root, saved.checkpointRelative, `${JSON.stringify({ ...checkpoint, decisions: next })}\n`));
    } catch (error) {
      await discardStaged(files);
      throw error;
    }
    expected.set(saved.checkpointRelative, sha256(checkpointText));
    const status = await writePlanned(root, files, expected, label);
    return { shard, base, head, status, amended: changes.size, senses: summarize(next, skipped, ruled), removed_relations: ops.length,
      affected_shards: planned.affected_shards,
      outputs: Object.fromEntries(files.filter((file) => file.path !== saved.checkpointRelative).map((file) => [file.path, file.sha256])) };
  }

  /**
   * `verify`: the PR does exactly its judgments, checked on the relation-key diff base..head and nothing more.
   * 1. Every Relation of this shard's own file touching a kept `D` Sense at the base is dropped (#10330). A row another
   *    shard's file stores toward a `D` Sense is not this PR's and is never a finding.
   *    The one exception is a latest approved key (`latestKeys`): a key a relation-key replay of this PR kept at the
   *    latest value (#10338), proven by a merge commit in `base..head` or `base..history` (the PR head, when `head` is
   *    its squash merge), or a key the approved master side added after the PR's work base (#10517), with or without a
   *    replay. Such a key must stay exactly at its base value; dropping or changing it is a finding.
   * 2. Nothing else changed: only this shard's Relation file, only drops, and every dropped key touches a `D` Sense.
   * 3. No kept `D` is one the Sense's POS does not allow.
   * The dictionary-wide structural integrity of Relation files is the build's and Deep CI's job, not re-run per shard.
   * A failure throws `AdmissionVerifyError` (family `<stage>-scope`) with every finding.
   */
  async function verifyDecisions({ shard, root, base, head, saved, history = null }) {
    const skipped = skipSenses(await loadSelection(root, shard, null, label));
    const checkpoint = await saved.loadCheckpoint();
    const { decisions, senses: shown } = await boundDecisions(checkpoint, saved.readView, skipped);
    // The Mechanical condition is recomputed from Canonical, not taken from the record.
    const ruled = ruledSenses(await shardRecords(root, shard), skipped);
    recordedMechanical(checkpoint, ruled);
    const errors = forbidden(decisions, shown);
    const paths = execFileSync('git', ['diff', '--name-only', '--no-renames', base, head], { cwd: root, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 })
      .split('\n').filter(Boolean);
    const own = ownRelationFile(shard);
    for (const file of paths.filter((file) => file !== own)) errors.push(`${file}: a ${label} PR changes ${own} only`);
    const state = prState(root, base, head, label);
    const senses = new Set([...dSenses(decisions), ...ruled]);
    const ops = await opsBetween(state.baseRead, state.headRead, state.changed);
    const dropped = new Set();
    for (const op of ops) {
      const key = keyOf(op);
      const name = key.replaceAll('\u0000', '|');
      if (op.op !== 'drop') errors.push(`${name}: a ${label} PR only drops Relations (${op.op})`);
      else if (!touches(op, senses)) errors.push(`${name}: dropped, but neither end is a D Sense`);
      else dropped.add(key);
    }
    const expected = await ownTouching(root, shard, senses, state.baseRead);
    let baseRows = null;
    const readBase = () => (baseRows ??= ownEntries(root, shard, base));
    const latest = latestKeys(root, shard, { base, prHead: history ?? head, heads: [head, history], baseRows: readBase });
    // A latest approved key stays exactly at its base value: dropping or changing it is a finding (#10517).
    if (latest.size) {
      const headRows = ownEntries(root, shard, head);
      for (const key of latest) {
        if ((readBase().get(key)?.value ?? null) !== (headRows.get(key)?.value ?? null)) {
          errors.push(`${key.replaceAll('\u0000', '|')}: the latest approved value is not kept`);
        }
      }
    }
    const kept = new Set();
    let keptLatest = 0;
    for (const { row } of expected) {
      const key = keyOf(row);
      if (!touches(row, senses) || dropped.has(key) || kept.has(key)) continue;
      kept.add(key);
      if (latest.has(key)) keptLatest += 1;
      else {
        errors.push(`${key.replaceAll('\u0000', '|')}: touches a D Sense but is not dropped`);
      }
    }
    if (errors.length) throw new AdmissionVerifyError(`${slug}-scope`, errors, `${label} verify failed: ${errors.length} finding(s)`);
    // The Senses this PR drops: the model's D and the ruled Senses a base Relation touches.
    const dropping = dSenses(decisions).size + touchedSenses(expected.map(({ row }) => row), ruled).size;
    return { version: 1, ok: true, shard, scope: `${slug}-decisions`, d_senses: dropping, removed_relations: dropped.size,
      kept_latest: keptLatest, changed_files: state.changed.length };
  }

  return { label, scratch: `relation-${slug}`, keyed, crossShard, relationsOnly, keepDecisions, inputPaths, chunkBounds, usage,
    renderChunk, renderPromptView, decisionIdentity, saveSummary, scopedRow, scopedName,
    senseGroups, recordView, assertDecisionShape, parseDecisionText, salvageDecisions, applyCheckpoint, reportWorktree,
    listDecisions, amendDecisions, verifyDecisions,
    ...(mechanical ? { mechanicalSenses } : {}) };
}

export const { label, scratch, usage, senseGroups, recordView, assertDecisionShape, parseDecisionText, salvageDecisions,
  applyCheckpoint, reportWorktree, listDecisions, amendDecisions, verifyDecisions } = createDropRule({
  label: 'D1', slug: 'd1', categories: '[1-9]|1[01]', range: '1-11',
});
