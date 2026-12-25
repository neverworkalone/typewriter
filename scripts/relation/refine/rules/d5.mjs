// D5 rule (#13998, criteria #13994): remove related words of the same root from one search Sense's whole list. Every
// shown direction relation of a shard Sense — its own file's forward and text-only rows and every file's reverse rows —
// is judged by the model: `D <relation> D5-01` (same root as the headword: the link goes both ways), `D <relation>
// D5-02` (a same-root duplicate inside the list: only this search direction is hidden) or `N <sense>` (keep all).
// Official STDICT direct/antonym relations are not approved Relations and are never shown. The CLI decides nothing about
// meaning or roots; it binds the answers, edits through the shared Relation-only Polish path and proves the PR does
// exactly its judgments (a latest approved key kept, #10338/#10517).

import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';

import { AdmissionVerifyError } from '../../admission.mjs';
import { exclusionKey, hiddenFrom, serializeRelationRow, shownFrom, withHiddenFrom } from '../../persisted-jsonl.mjs';
import { discardStaged, loadCanonical, scanTouching, stageText } from '../../polish-cli.mjs';
import { jsonlEntries, mergeJsonl } from '../../relation-delta.mjs';
import { escapeField, fail, gitHead, RefineInputError, viewDigest } from '../core.mjs';
import { diffSize, workBase } from './d1.mjs';
import {
  amendTargets, assertCleanSources, assertReplayBase, dataStatus, planOps, prState, revisionReader, writePlanned,
} from './s4.mjs';

export const label = 'D5';
export const scratch = 'relation-d5';
export const keyed = true;
export const crossShard = true;
export const relationsOnly = true;
export const keepDecisions = true;
export const inputPaths = [];
// A keyed rule has no Stage 2 Part-scoped mode.
export const scopedRow = null;
export const scopedName = null;

/** D5 covers every Canonical shard with Relations, the opendict shards 429 and 430 included. */
export const LAST_SHARD = 430;
export function checkShard(shard) {
  if (!/^\d{3}$/u.test(shard ?? '') || Number(shard) < 1 || Number(shard) > LAST_SHARD) throw new Error(`shard must be 001..${LAST_SHARD}`);
}

const CODES = new Set(['D5-01', 'D5-02']);
const VERDICTS = new Set(['D', 'N', 'P']);
const END = 'END';
const sha256 = (text) => (text === null ? null : createHash('sha256').update(text, 'utf8').digest('hex'));
const keyOf = (row) => exclusionKey(row);
const keyText = (key) => key.replaceAll('\u0000', '|');
// A decision names a relation by the other Sense, or by the text of a text-only row.
const refOf = (entry) => ('text' in entry ? entry.text : entry.to);
const relationKeyOf = (sense, entry) => keyOf('text' in entry
  ? { source_sense_id: sense, text: entry.text } : { source_sense_id: sense, target_sense_id: entry.to });

export const usage = `Usage:
  node scripts/relation/d5-cli.mjs prepare --shard SSS
  node scripts/relation/d5-cli.mjs read-chunk --shard SSS [--chunk NNN [--record <record_id>]] [--out <file>]
  node scripts/relation/d5-cli.mjs refresh-pending --shard SSS
  node scripts/relation/d5-cli.mjs save-chunk --shard SSS --in <decisions.txt>
  node scripts/relation/d5-cli.mjs save-chunk --shard SSS --chunk NNN --in <decisions.txt> --expect-view-sha256 <hash>
  node scripts/relation/d5-cli.mjs salvage-chunk --shard SSS --chunk NNN --in <answer.txt> [--keep <settled.txt>] --expect-view-sha256 <hash>
  node scripts/relation/d5-cli.mjs apply --shard SSS [--base <sha>]
  node scripts/relation/d5-cli.mjs report --shard SSS [--out <file>]
  node scripts/relation/d5-cli.mjs decisions --shard SSS --base <sha> [--senses <id,...>] [--out <file>]
  node scripts/relation/d5-cli.mjs amend --shard SSS --base <sha> --in <delta.txt>
  node scripts/relation/d5-cli.mjs verify --shard SSS --base <sha> [--judgments <worktree>]   # exactly the judged keys and directions

SSS is 001..${LAST_SHARD}. A chunk answer is "chunk NNN" and then, for every shown Sense, either D lines or one N entry:
  D <relation number> <D5-01|D5-02>   drop that relation
  N <Sense number> [<Sense number>...]   keep the Sense's whole list
and a last line "END". An answer with D lines and no END is refused; partial recovery then keeps only its N Senses.
A Sense with a D5-02 keeps at least one relation. An amend delta is "amend" and then, for every Sense it changes,
N <sense_id> or all of its D <sense_id> <D5-01|D5-02> <target sense_id | text> lines.`;

// ---- prepare --------------------------------------------------------------------------------------------------

/** One group per record; a Sense's list is never split, and a chunk holds about 350-500 shown relations. */
export function senseGroups(context) {
  const lists = new Map();
  for (const row of [...context.ownRelations, ...context.otherRelations]) {
    const ends = 'text' in row ? [row.source_sense_id] : [row.source_sense_id, row.target_sense_id];
    for (const sense of ends) {
      if (!context.shardSenseIds.has(sense) || !shownFrom(row, sense)) continue;
      const shown = { type: row.type, relevance: row.relevance,
        ...('text' in row ? { text: row.text } : { to: sense === row.source_sense_id ? row.target_sense_id : row.source_sense_id }) };
      if (!lists.has(sense)) lists.set(sense, []);
      lists.get(sense).push(shown);
    }
  }
  return context.canonicalRows.map((record) => {
    const senses = record.senses.filter((sense) => lists.has(sense.id)).map((sense) => ({ sense, relations: lists.get(sense.id) }));
    return { record, senses, relations: senses.flatMap((entry) => entry.relations) };
  }).filter((group) => group.senses.length);
}

export function renderChunk(groups, index, number, total) {
  let senseNumber = 0;
  let relationNumber = 0;
  const describe = (relation) => {
    if ('text' in relation) return { n: ++relationNumber, ...relation };
    const found = index.senses.get(relation.to);
    if (!found) fail(`${label} relation names unknown Sense ${relation.to}`);
    return { n: ++relationNumber, ...relation, lemma: found.record.lemma, pos: found.sense.pos, gloss: found.sense.gloss };
  };
  const senses = groups.flatMap(({ record, senses: entries }) => entries.map(({ sense, relations }) => ({
    n: ++senseNumber, lemma: record.lemma, homograph: record.homograph_no ?? null, pos: sense.pos, gloss: sense.gloss,
    record_id: record.id, sense_id: sense.id, relations: relations.map(describe),
  })));
  return { chunk: String(number).padStart(3, '0'), total_chunks: total, sense_count: senseNumber, relation_count: relationNumber, senses };
}

/**
 * Compact tab-separated model input: `W` headword and homograph number (`-` when none), `S<n>` POS and gloss, then one
 * row per shown relation: number, type, tier, related headword or text, its POS and gloss (`-` for a text-only row).
 */
export function renderPromptView(chunk) {
  const total = String(chunk.total_chunks).padStart(3, '0');
  const lines = [`chunk ${chunk.chunk}/${total} senses ${chunk.sense_count} relations ${chunk.relation_count}`];
  const row = (...fields) => lines.push(fields.map((field) => escapeField(String(field))).join('\t'));
  let record = null;
  for (const sense of chunk.senses) {
    if (sense.record_id !== record) {
      record = sense.record_id;
      row('W', sense.lemma, sense.homograph ?? '-');
    }
    row(`S${sense.n}`, sense.pos, sense.gloss);
    for (const relation of sense.relations) {
      row(relation.n, relation.type, relation.relevance, ...('text' in relation
        ? [relation.text, '-', '-'] : [relation.lemma, relation.pos, relation.gloss]));
    }
  }
  return lines.join('\n');
}

/** One record of a prepared chunk view (#10047), keeping the chunk's own Sense and relation numbers. */
export function recordView(view, record) {
  if (!/^w\d+$/u.test(record ?? '')) fail('--record must be a Canonical record ID such as w123');
  const senses = view.senses.filter((sense) => sense.record_id === record);
  if (!senses.length) fail(`${label} chunk ${view.chunk} has no record ${record}`);
  return { ...view, sense_count: senses.length, relation_count: senses.reduce((sum, sense) => sum + sense.relations.length, 0), senses };
}

// ---- decisions ------------------------------------------------------------------------------------------------

export const decisionIdentity = (decision) => [decision.sense, decision.verdict, decision.drops.map((drop) => [refOf(drop), drop.code])];

export function assertDecisionShape(decision) {
  const drops = decision.drops;
  const dropShape = (drop) => CODES.has(drop?.code) && Object.keys(drop).length === 2
    && (typeof drop.to === 'string' || typeof drop.text === 'string');
  if (Object.keys(decision).sort().join(',') !== 'chunk,drops,sense,verdict,view' || typeof decision.sense !== 'string'
      || !VERDICTS.has(decision.verdict) || !/^[0-9a-f]{64}$/u.test(decision.view ?? '') || !Array.isArray(drops)
      || (decision.verdict === 'D' ? !drops.length || !drops.every(dropShape) : drops.length !== 0)) {
    fail(`${label} checkpoint has an invalid decision`);
  }
}

export function saveSummary(decisions, view) {
  const drops = decisions.flatMap((decision) => decision.drops);
  return { senses: view.sense_count, relations: view.relation_count, d5_01: drops.filter((drop) => drop.code === 'D5-01').length,
    d5_02: drops.filter((drop) => drop.code === 'D5-02').length, not_target: decisions.filter((decision) => decision.verdict === 'N').length,
    policy_skipped: decisions.filter((decision) => decision.verdict === 'P').length, discarded: [] };
}

const answerLines = (text, view) => {
  const lines = String(text).split(/\r?\n/u).map((line) => line.trim()).filter(Boolean);
  if (lines[0]?.split(/\s+/u).join(' ') !== `chunk ${view.chunk}`) fail(`decision input must begin with "chunk ${view.chunk}"`);
  return lines.slice(1);
};
/** A last line `END` says the answer was written to its end; it is no judgment. */
const splitEnd = (lines) => (lines.at(-1) === END ? { body: lines.slice(0, -1), ended: true } : { body: lines, ended: false });

const relationIndex = (view) => new Map(view.senses.flatMap((sense) => sense.relations.map((relation) => [String(relation.n), { sense, relation }])));
const dropOf = (relation, code) => ('text' in relation ? { text: relation.text, code } : { to: relation.to, code });
/** A D5-02 names the list's duplicates: at least one relation of the Sense must stay. */
const keepsNone = (sense, codes) => codes.size === sense.relations.length && [...codes.values()].includes('D5-02');

/**
 * Parse one chunk answer strictly: every shown Sense has D lines or exactly one N (or a Supervisor `P <record_id...>`).
 * A missing, repeated or conflicting verdict, an unknown number, code or line, and a D5-02 that leaves nothing refuse
 * the whole answer; an unmentioned Sense is never read as a keep.
 */
export function parseDecisionText(text, view, checkpoint, { explicit = false } = {}) {
  if (typeof text !== 'string') fail(`${label} chunk decisions must be text`);
  const { body: lines, ended } = splitEnd(answerLines(text, view));
  if (!explicit && checkpoint.completed_chunks.includes(view.chunk)) fail(`${label} chunk ${view.chunk} is already saved`);
  if (!lines.length) fail(`${label} chunk ${view.chunk} has no judgment`);
  const at = `${label} chunk ${view.chunk}`;
  const senses = new Map(view.senses.map((sense) => [String(sense.n), sense]));
  const relations = relationIndex(view);
  const drops = new Map();
  const whole = new Map();
  const keepWhole = (sense, verdict, line) => {
    if (whole.has(sense.n) || drops.has(sense.n)) fail(`${at} judges Sense ${sense.n} more than once (${line})`);
    whole.set(sense.n, verdict);
  };
  for (const line of lines) {
    const [verb, ...rest] = line.split(/\s+/u);
    if (verb === 'D') {
      if (rest.length !== 2 || !CODES.has(rest[1])) fail(`${at} D must be "D <relation> <D5-01|D5-02>" (${line})`);
      const found = relations.get(rest[0]);
      if (!found) fail(`${at} names unknown relation ${rest[0]} (${line})`);
      const { n } = found.sense;
      if (whole.has(n)) fail(`${at} judges Sense ${n} more than once (${line})`);
      if (!drops.has(n)) drops.set(n, new Map());
      if (drops.get(n).has(found.relation.n)) fail(`${at} judges relation ${rest[0]} more than once (${line})`);
      drops.get(n).set(found.relation.n, rest[1]);
    } else if (verb === 'N') {
      if (!rest.length) fail(`${at} N names no Sense (${line})`);
      for (const raw of rest) {
        const sense = senses.get(raw);
        if (!sense) fail(`${at} names unknown Sense ${raw} (${line})`);
        keepWhole(sense, 'N', line);
      }
    } else if (verb === 'P') {
      if (!rest.length) fail(`${at} has a P line without a record`);
      for (const record of rest) {
        const owned = view.senses.filter((sense) => sense.record_id === record);
        if (!/^w\d+$/u.test(record) || !owned.length) fail(`${at} P names unknown record ${record}`);
        for (const sense of owned) keepWhole(sense, 'P', line);
      }
    } else {
      fail(`${at} has an unknown line; use D or N (${line.slice(0, 120)})`);
    }
  }
  const missing = view.senses.filter((sense) => !whole.has(sense.n) && !drops.has(sense.n)).map((sense) => sense.n);
  if (missing.length) fail(`${at} has no verdict for Sense ${missing.slice(0, 20).join(', ')}`);
  const empty = view.senses.filter((sense) => drops.has(sense.n) && keepsNone(sense, drops.get(sense.n))).map((sense) => sense.n);
  if (empty.length) fail(`${at} keeps no representative for Sense ${empty.slice(0, 20).join(', ')} with D5-02`);
  // A D list cut before its last line would silently keep the rest, so D lines count only in a closed answer.
  if (drops.size && !ended) fail(`${at} has D lines but no END line: the answer may be cut`);
  const digest = viewDigest(view);
  const decisions = view.senses.map((sense) => {
    const codes = drops.get(sense.n);
    return { chunk: view.chunk, sense: sense.sense_id, verdict: codes ? 'D' : whole.get(sense.n),
      drops: codes ? sense.relations.filter((relation) => codes.has(relation.n)).map((relation) => dropOf(relation, codes.get(relation.n))) : [],
      view: digest };
  });
  return { decisions, discarded: [] };
}

// ---- partial recovery (#11365) ---------------------------------------------------------------------------------

/**
 * The verdicts of an answer by shown Sense number: `{ N, codes: relation n -> Set of codes }`. `complete` is false when
 * a line is not D/N grammar over shown numbers. `lastKeeps` are the Senses of an `N` line the judgments end in.
 */
function verdictLines(text, view) {
  const senses = new Map(view.senses.map((sense) => [String(sense.n), sense]));
  const relations = relationIndex(view);
  const found = new Map(view.senses.map((sense) => [sense.n, { N: false, codes: new Map() }]));
  let complete = true;
  let lastKeeps = [];
  const { body, ended } = splitEnd(answerLines(text, view));
  for (const line of body) {
    const drop = /^D\s+(\d+)\s+(D5-0[12])$/u.exec(line);
    lastKeeps = [];
    if (drop && relations.has(drop[1])) {
      const { sense, relation } = relations.get(drop[1]);
      const codes = found.get(sense.n).codes;
      codes.set(relation.n, (codes.get(relation.n) ?? new Set()).add(drop[2]));
    } else if (/^N(?:\s+\d+)+$/u.test(line)) {
      for (const n of line.split(/\s+/u).slice(1)) {
        if (senses.has(n)) {
          found.get(Number(n)).N = true;
          lastKeeps.push(Number(n));
        } else complete = false;
      }
    } else complete = false;
  }
  return { found, complete, ended, lastKeeps };
}

const judged = (verdict) => Boolean(verdict && (verdict.N || verdict.codes.size));

/**
 * The verdicts an answer settles for one prepared view. D lines come in any number and order, so only an answer closed
 * by `END` proves a Sense's D list whole: without it, a first answer and a reply alike settle `N` Senses only, and a D
 * Sense is judged again. `keepText` holds the verdicts settled earlier on the same view: they win. Nothing is filled
 * in; the strict save stays the authority.
 */
export function salvageDecisions(text, view, keepText = null) {
  const kept = keepText === null ? null : verdictLines(keepText, view).found;
  const answered = verdictLines(text, view);
  // A cut answer may end inside a number: "N 1" cut from "N 12" settles nothing while Sense 12 is unanswered.
  const last = answered.lastKeeps.at(-1);
  const cut = !answered.ended && view.senses.some(({ n }) => n !== last && String(n).startsWith(String(last))
    && !judged(answered.found.get(n)) && !judged(kept?.get(n))) ? last : null;
  const settled = [];
  const unresolved = [];
  const conflicts = [];
  for (const sense of view.senses) {
    const before = kept?.get(sense.n);
    const verdict = judged(before) ? before : answered.found.get(sense.n);
    const codes = new Map([...verdict.codes].map(([n, set]) => [n, [...set][0]]));
    const conflicting = (verdict.N && codes.size > 0) || [...verdict.codes.values()].some((set) => set.size > 1)
      || keepsNone(sense, codes);
    const listed = codes.size > 0 && (judged(before) || (answered.ended && answered.complete));
    const whole = listed || (verdict.N && (judged(before) || sense.n !== cut));
    if (!conflicting && whole) settled.push({ sense, codes });
    else {
      unresolved.push(sense.n);
      if (conflicting) conflicts.push(sense.n);
    }
  }
  const lines = [`chunk ${view.chunk}`];
  for (const { codes } of settled) for (const [n, code] of codes) lines.push(`D ${n} ${code}`);
  const keeps = settled.filter(({ codes }) => !codes.size).map(({ sense }) => sense.n);
  if (keeps.length) lines.push(`N ${keeps.join(' ')}`);
  // What is settled is whole, so a later read of this text settles it again.
  return { text: `${[...lines, END].join('\n')}\n`, unresolved, conflicts };
}

// ---- kept judgments -------------------------------------------------------------------------------------------

/** Bind every saved decision to its prepared view: a restored or edited checkpoint that does not match fails closed. */
async function boundDecisions(checkpoint, readView) {
  if (checkpoint.completed_chunks.length !== checkpoint.chunk_total) fail(`${label} has ${checkpoint.completed_chunks.length}/${checkpoint.chunk_total} completed chunks`);
  const bySense = new Map(checkpoint.decisions.map((decision) => [decision.sense, decision]));
  if (bySense.size !== checkpoint.decisions.length) fail(`${label} checkpoint judges a Sense more than once`);
  const senses = new Map();
  for (let number = 1; number <= checkpoint.chunk_total; number += 1) {
    const chunk = String(number).padStart(3, '0');
    const raw = await readView(chunk);
    const view = typeof raw === 'string' ? JSON.parse(raw) : raw;
    if (view?.chunk !== chunk || !Array.isArray(view.senses)) fail(`${label} prepared chunk ${chunk} is unavailable or does not match its name`);
    const digest = viewDigest(view);
    for (const sense of view.senses) {
      const decision = bySense.get(sense.sense_id);
      const shown = new Set(sense.relations.map((relation) => refOf(relation)));
      if (!decision || decision.chunk !== chunk || decision.view !== digest || !decision.drops.every((drop) => shown.has(refOf(drop)))) {
        fail(`${label} decision of ${sense.sense_id} is not bound to prepared chunk ${chunk}; the checkpoint and its views do not match`);
      }
      senses.set(sense.sense_id, sense);
    }
  }
  if (senses.size !== bySense.size) fail(`${label} checkpoint judges a Sense that no prepared view shows`);
  return { decisions: checkpoint.decisions, senses };
}

/**
 * Every judgment rests on the headword, part of speech and whole gloss the model was shown, of the Sense and of each
 * related Sense: when the Canonical data says otherwise now, nothing is applied, amended or verified.
 */
function assertJudgedContext(senses, canonical) {
  const changed = new Set();
  const check = (id, shown) => {
    const found = canonical.index.senses.get(id);
    if (!found || found.record.lemma !== shown.lemma || found.sense.pos !== shown.pos || found.sense.gloss !== shown.gloss) changed.add(id);
  };
  for (const [id, sense] of senses) {
    check(id, sense);
    for (const relation of sense.relations) if ('to' in relation) check(relation.to, relation);
  }
  if (changed.size) fail(`${label} Canonical context changed since the judgments were made: ${[...changed].slice(0, 20).join(', ')}`);
}

/**
 * The judgments by relation key: a D5-01 from either end or a D on a text-only row deletes the row (`drop`); otherwise
 * `from` names the search Senses whose direction is hidden. `shown` are the type and tier the model saw.
 */
function planByKey(decisions, senses) {
  const plan = new Map();
  for (const decision of decisions) {
    for (const drop of decision.drops) {
      const key = relationKeyOf(decision.sense, drop);
      const { type, relevance } = senses.get(decision.sense).relations.find((relation) => refOf(relation) === refOf(drop));
      const entry = plan.get(key) ?? { key, sense: decision.sense, ...('text' in drop ? { text: drop.text } : { to: drop.to }), drop: false,
        from: new Set(), shown: { type, relevance } };
      if (drop.code === 'D5-01' || 'text' in drop) entry.drop = true;
      entry.from.add(decision.sense);
      plan.set(key, entry);
    }
  }
  return plan;
}

/**
 * A deletion of a row whose type or tier changed after it was shown is withheld: the latest approved value is kept
 * (#10338), as a relation-key replay keeps it. Hiding a direction merges apart from type and tier.
 */
const superseded = (entry, row) => entry.drop && (row.type !== entry.shown.type || row.relevance !== entry.shown.relevance);

/** What the plan makes of one stored row: null (deleted), or its set of hidden "from" Senses. */
function planned(entry, row) {
  if (superseded(entry, row)) return hiddenFrom(row);
  if (entry.drop) return null;
  const from = new Set([...hiddenFrom(row), ...entry.from]);
  return from.size === 2 ? null : from;
}

/** Approved rows touching any of `senses` in the data `reader` reads, by relation key. */
async function rowsTouching(root, senses, reader) {
  const found = senses.size ? (await scanTouching(root, senses, new Map(), { reader, relationsOnly: true })).relations : [];
  return new Map(found.map((entry) => [keyOf(entry.row), entry]));
}

const judgedSenses = (plan) => new Set([...plan.values()].flatMap((entry) => [entry.sense, ...('to' in entry ? [entry.to] : [])]));

/** The Polish edits of the plan over `rows`: a row already gone, or a direction already hidden, needs none. */
function editsOf(plan, rows, shard, skip = new Set()) {
  const ops = [];
  for (const entry of plan.values()) {
    const row = rows.get(entry.key)?.row;
    if (!row || skip.has(entry.key)) continue;
    const next = planned(entry, row);
    const pair = 'text' in row ? { source_sense_id: row.source_sense_id, text: row.text }
      : { source_sense_id: row.source_sense_id, target_sense_id: row.target_sense_id };
    if (!next) {
      ops.push({ op: 'drop', ...pair, reason: `${label} shard ${shard}` });
      continue;
    }
    const hidden = hiddenFrom(row);
    for (const from of next) {
      if (hidden.has(from)) continue;
      ops.push({ op: 'hide', source_sense_id: from, reason: `${label} shard ${shard} D5-02`,
        target_sense_id: from === row.source_sense_id ? row.target_sense_id : row.source_sense_id });
    }
  }
  return ops;
}

const editCounts = (ops) => ({ deleted_rows: ops.filter((op) => op.op === 'drop').length,
  hidden_directions: ops.filter((op) => op.op === 'hide').length });

/**
 * Links a D5-01 deletes whose other Sense may lose its representative: that Sense has a D5-02 in these judgments, or an
 * approved row already hides a direction from it. Reported only; nothing is restored or blocked.
 */
function lostRepresentatives(decisions, plan, rows) {
  const thinned = new Set(decisions.filter((decision) => decision.drops.some((drop) => drop.code === 'D5-02')).map((decision) => decision.sense));
  for (const { row } of rows.values()) for (const from of hiddenFrom(row)) thinned.add(from);
  const suspects = new Set();
  for (const decision of decisions) {
    for (const drop of decision.drops) {
      if (drop.code === 'D5-01' && 'to' in drop && thinned.has(drop.to)) suspects.add(relationKeyOf(decision.sense, drop));
    }
  }
  return suspects.size;
}

/** Counts of the judgments: Senses, shown direction relations and their verdicts. */
function summarize(decisions, senses) {
  const drops = decisions.flatMap((decision) => decision.drops);
  const count = (code) => drops.filter((drop) => drop.code === code).length;
  const relationsOf = (decision) => senses.get(decision.sense).relations.length;
  const sum = (list) => list.reduce((total, decision) => total + relationsOf(decision), 0);
  const skipped = decisions.filter((decision) => decision.verdict === 'P');
  return { target_senses: senses.size, shown_relations: sum(decisions), d5_01: count('D5-01'), d5_02: count('D5-02'),
    kept: sum(decisions) - sum(skipped) - drops.length, not_target: decisions.filter((decision) => decision.verdict === 'N').length,
    policy_skipped: skipped.length };
}

const describe = (decision, senses) => {
  const shown = senses.get(decision.sense);
  return { sense: decision.sense, verdict: decision.verdict, chunk: decision.chunk, lemma: shown.lemma, pos: shown.pos, gloss: shown.gloss,
    drops: decision.drops.map((drop) => ({ ...drop, lemma: shown.relations.find((relation) => refOf(relation) === refOf(drop))?.lemma })) };
};

// ---- apply, report, decisions, amend --------------------------------------------------------------------------

/**
 * `apply`: the edits of every judgment over the current data, through one Relation-only Polish plan. An integration
 * replay (`--base`) is the same plan over the integrated HEAD: a judgment names its key and direction, so a row the
 * latest data removed is not restored, a direction it hid stays hidden and a superseded deletion is withheld.
 */
export async function applyCheckpoint({ shard, root, checkpoint, readView, base = null }) {
  const head = gitHead(root);
  assertCleanSources(root, label);
  if (base !== null) assertReplayBase(root, base, head, label);
  const canonical = await loadCanonical(root);
  const { decisions, senses } = await boundDecisions(checkpoint, readView);
  assertJudgedContext(senses, canonical);
  const differing = new Set(dataStatus(root));
  const plan = planByKey(decisions, senses);
  const rows = await rowsTouching(root, judgedSenses(plan), revisionReader(root, 'HEAD', differing));
  const ops = editsOf(plan, rows, shard);
  const result = await planOps({ root, shard, ops, revision: 'HEAD', differing, canonical, reason: `${label} shard ${shard}` });
  const expected = new Map(result.files.map((file) => [file.path, file.original_sha256]));
  const replayConflicts = [...plan.values()].filter((entry) => rows.has(entry.key) && superseded(entry, rows.get(entry.key).row))
    .map((entry) => ({ path: rows.get(entry.key).file, key: keyText(entry.key) }));
  const changedFiles = result.files.map((file) => file.path).sort();
  const status = result.files.length ? await writePlanned(root, result.files, expected, label) : 'no-change';
  const counts = editCounts(ops);
  return { status, senses: summarize(decisions, senses), ...counts, removed_relations: counts.deleted_rows,
    unchanged: [...plan.values()].filter((entry) => !rows.has(entry.key)).length,
    lost_representative_suspects: lostRepresentatives(decisions, plan, rows), replay_conflicts: replayConflicts,
    affected_shards: result.affected_shards, changed_files: changedFiles };
}

/** Working tree against HEAD: the kept judgments and what `apply` changed. */
export async function reportWorktree({ root, saved }) {
  const checkpoint = await saved.loadCheckpoint();
  const { decisions, senses } = await boundDecisions(checkpoint, saved.readView);
  const dirty = dataStatus(root).sort();
  const diff = diffSize(root, []);
  return { senses: summarize(decisions, senses), decisions: decisions.map((decision) => describe(decision, senses)),
    changed_files: dirty, diff };
}

/** Changed keys of the data files `files` between two readers: key -> [base value, head value]. */
async function changedKeys(baseRead, headRead, files) {
  const sides = [new Map(), new Map()];
  for (const relative of files) {
    const texts = [await baseRead(relative), await headRead(relative)];
    const lines = texts.map((text) => new Set((text ?? '').split('\n').filter((line) => line.trim() !== '')));
    texts.forEach((text, side) => {
      const own = [...lines[side]].filter((line) => !lines[1 - side].has(line));
      for (const [key, entry] of jsonlEntries(own.join('\n'), 'Relation', relative)) sides[side].set(key.slice(2), entry.value);
    });
  }
  return new Map([...new Set(sides.flatMap((side) => [...side.keys()]))]
    .map((key) => [key, sides.map((side) => side.get(key) ?? null)])
    .filter(([, [before, after]]) => before !== after));
}

const git = (root, args) => execFileSync('git', args, { cwd: root, encoding: 'utf8', maxBuffer: 1 << 30, stdio: ['ignore', 'pipe', 'pipe'] });
const relationFilesBetween = (root, from, to) => git(root, ['diff', '--name-only', '--no-renames', from, to, '--', 'data/relations'])
  .split('\n').filter(Boolean);
const blobAt = (root, revision, relative) => (git(root, ['ls-tree', '--name-only', revision, '--', relative]).trim()
  ? git(root, ['show', `${revision}:${relative}`]) : null);

/** Keys a relation-key replay of this PR kept at the latest value (#10338), over every Relation file it changed. */
function replayKept(root, base, heads) {
  const kept = new Set();
  const merges = new Set(heads.filter(Boolean).flatMap((head) => git(root, ['rev-list', '--merges', '--parents', `${base}..${head}`])
    .split('\n').filter(Boolean)));
  for (const line of merges) {
    const [merge, ours, theirs, ...more] = line.split(' ');
    if (more.length || !theirs) continue;
    const common = git(root, ['merge-base', ours, theirs]).trim();
    for (const relative of relationFilesBetween(root, common, ours)) {
      const merged = mergeJsonl({ base: blobAt(root, common, relative), ours: blobAt(root, ours, relative),
        theirs: blobAt(root, theirs, relative), family: 'Relation', label: relative });
      if (merged.text !== blobAt(root, merge, relative)) continue;
      for (const key of merged.conflicts) kept.add(key.slice(2));
    }
  }
  return kept;
}

/**
 * The keys whose latest approved value this PR must keep (#10338, #10517): replay conflicts, and every key of `files`
 * the approved master side added after the PR's work base.
 */
function latestKeys(root, { base, prHead, heads, files }) {
  const keys = replayKept(root, base, heads);
  const work = workBase(root, base, prHead);
  if (work === base) return keys;
  for (const relative of files) {
    const entries = (revision) => jsonlEntries(blobAt(root, revision, relative), 'Relation', `${relative}@${revision.slice(0, 10)}`);
    const before = entries(work);
    for (const key of entries(base).keys()) if (!before.has(key)) keys.add(key.slice(2));
  }
  return keys;
}

const filesOf = (rows, plan, changed) => new Set([...changed, ...[...plan.keys()].map((key) => rows.get(key)?.file).filter(Boolean)]);

/** The judged rows of `senses` with what the judgments say of them (the review-fix context). */
const rowsOfSenses = (decisions, shown, senses) => decisions.filter((decision) => senses.has(decision.sense)).flatMap((decision) => {
  const codes = new Map(decision.drops.map((drop) => [refOf(drop), drop.code]));
  return shown.get(decision.sense).relations.map((relation) => ({ source_sense_id: decision.sense,
    ...('text' in relation ? { text: relation.text } : { target_sense_id: relation.to, lemma: relation.lemma }),
    type: relation.type, relevance: relation.relevance, status: codes.get(refOf(relation)) ?? 'keep' }));
});

export async function listDecisions({ shard, root, base, head, senses = null, saved }) {
  const checkpoint = await saved.loadCheckpoint();
  const { decisions, senses: shown } = await boundDecisions(checkpoint, saved.readView);
  const state = prState(root, base, head, label);
  const changes = [...(await changedKeys(state.baseRead, state.headRead, state.changed)).values()];
  const result = { shard, base, head, senses: summarize(decisions, shown), decisions: decisions.map((decision) => describe(decision, shown)),
    removed_relations: changes.filter(([, after]) => after === null).length,
    hidden_directions: changes.filter(([, after]) => after !== null).length, changed_files: state.changed, diff: diffSize(root, [base, head]) };
  if (senses) result.rows = rowsOfSenses(decisions, shown, senses);
  return result;
}

const AMEND_LINE = /^(?:N\s+(w\d+-s\d+)|D\s+(w\d+-s\d+)\s+(D5-0[12])\s+(.+))$/u;

/**
 * `amend <delta>`: replace the kept verdict of each named Sense. The data is rebuilt from the base with the whole new
 * judgments, and the data files and the checkpoint are installed together, or neither is. A Policy Skip is not amended.
 */
export async function amendDecisions({ shard, root, base, head, text, saved }) {
  assertCleanSources(root, label);
  const lines = text.split(/\r?\n/u).map((line) => line.trim()).filter(Boolean);
  if (lines[0] !== 'amend' || lines.length < 2) throw new RefineInputError(`${label} amend input must be "amend" followed by N or D rows`);
  const canonical = await loadCanonical(root);
  const checkpointText = await saved.checkpointText();
  const checkpoint = saved.parseCheckpoint(checkpointText);
  const { decisions, senses } = await boundDecisions(checkpoint, saved.readView);
  assertJudgedContext(senses, canonical);
  const bySense = new Map(decisions.map((decision) => [decision.sense, decision]));
  const changes = new Map();
  for (const line of lines.slice(1)) {
    const match = AMEND_LINE.exec(line);
    if (!match) throw new RefineInputError(`invalid ${label} amend line ${JSON.stringify(line)}`);
    const [, keep, sense = keep, code, ref] = match;
    const current = bySense.get(sense);
    if (!current) throw new RefineInputError(`${label} amend names ${sense}, which this PR did not judge`);
    if (current.verdict === 'P') throw new RefineInputError(`${label} amend cannot change the Policy Skip of ${sense}`);
    const codes = changes.get(sense);
    if (keep !== undefined) {
      if (codes) throw new RefineInputError(`${label} amend names ${sense} twice`);
      changes.set(sense, new Map());
      continue;
    }
    if (codes && !codes.size) throw new RefineInputError(`${label} amend names ${sense} twice`);
    const relation = senses.get(sense).relations.find((shown) => refOf(shown) === ref);
    if (!relation) throw new RefineInputError(`${label} amend names a relation ${sense} did not show: ${ref}`);
    if (codes?.has(relation.n)) throw new RefineInputError(`${label} amend names ${sense} ${ref} twice`);
    changes.set(sense, (codes ?? new Map()).set(relation.n, code));
  }
  for (const [sense, codes] of changes) {
    if (keepsNone(senses.get(sense), codes)) throw new RefineInputError(`${label} amend keeps no representative for ${sense} with D5-02`);
  }
  const next = decisions.map((decision) => {
    const codes = changes.get(decision.sense);
    if (!codes) return decision;
    return { ...decision, verdict: codes.size ? 'D' : 'N',
      drops: senses.get(decision.sense).relations.filter((relation) => codes.has(relation.n)).map((relation) => dropOf(relation, codes.get(relation.n))) };
  });
  const state = prState(root, base, head, label);
  const plan = planByKey(next, senses);
  const rows = await rowsTouching(root, judgedSenses(plan), state.baseRead);
  // The latest approved keys (a replay's conflicts, keys master added after the work base): never edit them.
  const kept = latestKeys(root, { base, prHead: head, heads: [head], files: filesOf(rows, plan, state.changed) });
  const ops = editsOf(plan, rows, shard, kept);
  const result = await planOps({ root, shard, ops, revision: base, differing: state.differing, canonical, reason: `${label} shard ${shard}` });
  const { files, expected } = await amendTargets(root, state, result);
  try {
    files.push(await stageText(root, saved.checkpointRelative, `${JSON.stringify({ ...checkpoint, decisions: next })}\n`));
  } catch (error) {
    await discardStaged(files);
    throw error;
  }
  expected.set(saved.checkpointRelative, sha256(checkpointText));
  const status = await writePlanned(root, files, expected, label);
  const counts = editCounts(ops);
  return { shard, base, head, status, amended: changes.size, senses: summarize(next, senses), ...counts,
    removed_relations: counts.deleted_rows, affected_shards: result.affected_shards,
    outputs: Object.fromEntries(files.filter((file) => file.path !== saved.checkpointRelative).map((file) => [file.path, file.sha256])) };
}

/**
 * `verify`: base..head makes exactly the judged changes, by relation key and direction. Every judged key ends as the
 * plan makes it from its base row; no other key, type, tier or file changes. A latest approved key (`latestKeys`) stays
 * exactly at its base value. A failure throws `AdmissionVerifyError` (family `d5-scope`) with every finding.
 */
export async function verifyDecisions({ shard, root, base, head, saved, history = null }) {
  const checkpoint = await saved.loadCheckpoint();
  const { decisions, senses } = await boundDecisions(checkpoint, saved.readView);
  assertCleanSources(root, label);
  assertJudgedContext(senses, await loadCanonical(root));
  const errors = git(root, ['diff', '--name-only', '--no-renames', base, head]).split('\n')
    .filter((file) => file && !/^data\/relations\/relation-\d{3}\.jsonl$/u.test(file))
    .map((file) => `${file}: a ${label} PR changes Relation files only`);
  const state = prState(root, base, head, label);
  const plan = planByKey(decisions, senses);
  const touched = judgedSenses(plan);
  const [before, after] = [await rowsTouching(root, touched, state.baseRead), await rowsTouching(root, touched, state.headRead)];
  const latest = latestKeys(root, { base, prHead: history ?? head, heads: [head, history], files: filesOf(before, plan, state.changed) });
  const changes = await changedKeys(state.baseRead, state.headRead, state.changed);
  for (const [key] of changes) if (!plan.has(key)) errors.push(`${keyText(key)}: changed, but no ${label} judgment names it`);
  const stored = (entry) => (entry ? JSON.stringify(serializeRelationRow(entry.row)) : null);
  let keptLatest = 0;
  for (const [key, entry] of plan) {
    const row = before.get(key)?.row;
    const next = row ? planned(entry, row) : null;
    const expected = !row ? null : latest.has(key) ? stored(before.get(key))
      : next && stored({ row: withHiddenFrom(row, next) });
    if (latest.has(key)) keptLatest += 1;
    if (stored(after.get(key)) !== expected) {
      errors.push(`${keyText(key)}: ${latest.has(key) ? 'the latest approved value is not kept' : `is not what the ${label} judgments make of it`}`);
    }
  }
  if (errors.length) throw new AdmissionVerifyError('d5-scope', errors, `${label} verify failed: ${errors.length} finding(s)`);
  return { version: 1, ok: true, shard, scope: 'd5-decisions', senses: summarize(decisions, senses),
    removed_relations: [...changes.values()].filter(([, value]) => value === null).length,
    hidden_directions: [...changes.values()].filter(([, value]) => value !== null).length,
    kept_latest: keptLatest, changed_files: state.changed.length };
}
