/**
 * Relation-key 3-way merge of persisted Relation/Drop JSONL (#8784 PR-2).
 *
 * A batch (Stage 2 Part, Stage 3/refine PR) or a Polish edit changes approved data as a delta from its own baseline.
 * When that delta meets newer approved data, only the keys are compared, never line numbers or whole files:
 *
 * - Relation key: the direction-free exact Sense pair of an ID link, or source Sense + normalized text.
 * - Candidate Drop key: source Sense + normalized Candidate (`x/e/z/f`).
 * - Polish exclusion `p` key: its own Sense pair / source Sense + text, distinct from both of the above.
 *
 * For each key the delta changed (`base` → `ours`), the latest (`theirs`) value decides: still equal to `base` → the
 * delta applies; added, changed or removed since → the latest value is kept and the key is reported as a conflict.
 * An ID Relation's hidden search directions (D5, #13998) merge apart from its content, per "from" Sense: a direction one
 * side hid stays hidden, type/tier keep the latest-wins rule above, hiding both directions deletes the row, a delete of
 * this delta beats a direction the latest data hid, and a row the latest data deleted is never restored.
 *
 * Keys the delta did not change keep the latest value. Unchanged lines keep their exact bytes and order; added keys
 * are appended in the delta's order. The result is deterministic for the same three inputs.
 */
import { normalizeCandidate } from './candidate-contract.mjs';
import {
  deserializeDropRow, deserializeRelationRow, exclusionKey, hiddenFrom, isExclusionRow, serializeDropRow, serializeRelationRow,
  withHiddenFrom,
} from './persisted-jsonl.mjs';

const FAMILIES = new Set(['Relation', 'Drop']);

/** The key of one decoded in-memory row of `family` (see the module comment). */
export function deltaKey(row, family) {
  if (family === 'Relation') return `R\u0000${exclusionKey(row)}`;
  if (isExclusionRow(row)) return `P\u0000${exclusionKey(row)}`;
  return `D\u0000${row.source_sense_id}\u0000${normalizeCandidate(row.candidate)}`;
}

/** Readable form of a key for reports. */
export const deltaKeyText = (key) => key.replaceAll('\u0000', '|');

/** Key → `{ line, value }` of one JSONL file's rows (`value` is the canonical encoding used to compare rows). */
export function jsonlEntries(text, family, label = family) {
  return entries(text, family, label);
}

function entries(text, family, label) {
  const result = new Map();
  if (!text) return result;
  const decode = family === 'Relation' ? deserializeRelationRow : deserializeDropRow;
  const encode = family === 'Relation' ? serializeRelationRow : serializeDropRow;
  text.split(/\r?\n/u).forEach((line, index) => {
    if (!line.trim()) return;
    const location = `${label}:${index + 1}`;
    let row;
    try { row = decode(JSON.parse(line), location); } catch (error) { throw new Error(`${location}: ${error.message}`); }
    const key = deltaKey(row, family);
    if (result.has(key)) throw new Error(`${location}: key ${deltaKeyText(key)} is stored twice`);
    result.set(key, { line, value: JSON.stringify(encode(row)) });
  });
  return result;
}

const sameValue = (left, right) => (left?.value ?? null) === (right?.value ?? null);

/**
 * 3-way merge one JSONL file. Each input is the file text, or null for an absent file.
 * Returns `{ text, applied, conflicts }`: `text` is null when the result is an absent file; `applied` and
 * `conflicts` are the delta keys that were applied or left to the latest value.
 */
export function mergeJsonl({ base, ours, theirs, family, label = family, present = new Set() }) {
  if (!FAMILIES.has(family)) throw new Error(`unknown JSONL family ${family}`);
  const baseRows = entries(base, family, `${label} (base)`);
  const ourRows = entries(ours, family, `${label} (ours)`);
  const theirRows = entries(theirs, family, `${label} (theirs)`);
  const changed = [...new Set([...baseRows.keys(), ...ourRows.keys()])]
    .filter((key) => !sameValue(baseRows.get(key), ourRows.get(key)));
  if (theirs === base && !present.size) return { text: ours, applied: changed, conflicts: [], carried: [] };
  const applied = [];
  const conflicts = [];
  const take = new Map();
  for (const key of changed) {
    const latest = theirRows.get(key);
    if (sameValue(latest, ourRows.get(key))) continue;   // the latest data already has this exact change
    const directed = family === 'Relation' ? mergeDirections(baseRows.get(key), ourRows.get(key), latest) : null;
    if (directed) {
      if (directed.conflict) conflicts.push(key);
      if (!sameValue(latest, directed.entry)) {
        take.set(key, directed.entry);
        if (!directed.conflict) applied.push(key);
      }
      continue;
    }
    // `present`: an added ID pair the latest data already stores in another file (#13330): the existing link wins.
    if (sameValue(latest, baseRows.get(key)) && !(present.has(key) && !baseRows.has(key))) {
      take.set(key, ourRows.get(key) ?? null);
      applied.push(key);
    } else conflicts.push(key);
  }
  const carried = family === 'Relation' ? withholdConversions({ baseRows, ourRows, theirRows, take, applied, conflicts }) : [];
  const carry = family === 'Relation' ? carriedEdits({ baseRows, ourRows, theirRows, take, conflicts }) : new Map();
  carried.push(...carry.keys());
  if (!take.size && !carry.size) return { text: theirs, applied, conflicts, carried };
  // An added key keeps its place after the preceding base row of `ours` (a Link Repair replaces a text row in place);
  // keys added after the last base row of `ours` are appended after the latest rows.
  const ourList = [...ourRows];
  const lastBase = ourList.findLastIndex(([key]) => baseRows.has(key));
  const after = new Map();
  const tail = [];
  let anchor = '';
  ourList.forEach(([key, entry], position) => {
    if (baseRows.has(key)) { anchor = key; return; }
    if (!take.get(key)) return;
    if (position > lastBase) tail.push(entry.line);
    else after.set(anchor, [...(after.get(anchor) ?? []), entry.line]);
  });
  const lines = [...(after.get('') ?? [])];
  after.delete('');
  for (const [key, entry] of theirRows) {
    if (carry.has(key)) { if (carry.get(key)) lines.push(carry.get(key)); }
    else if (!take.has(key)) lines.push(entry.line);
    else if (take.get(key)) lines.push(take.get(key).line);
    lines.push(...(after.get(key) ?? []));
    after.delete(key);
  }
  for (const rest of after.values()) lines.push(...rest);
  lines.push(...tail);
  if (!lines.length) return { text: theirs === null ? null : '', applied, conflicts, carried };
  return { text: `${lines.join('\n')}\n`, applied, conflicts, carried };
}

// ---- hidden search directions (D5 #13998) ------------------------------------------------------------------------

const decodeEntry = (entry) => deserializeRelationRow(JSON.parse(entry.value));
const entryOf = (row) => {
  if (!row) return null;
  const value = JSON.stringify(serializeRelationRow(row));
  return { line: value, value };
};
const contentOf = (row) => JSON.stringify(serializeRelationRow(withHiddenFrom(row, new Set())));
const sameSet = (left, right) => left.size === right.size && [...left].every((item) => right.has(item));

/**
 * The merge of one ID key whose hidden directions matter: `{ entry, conflict }` (`entry` null: the row is deleted), or
 * null when no side hides a direction or the plain key rule decides (a text key, an added or latest-deleted row).
 */
function mergeDirections(base, ours, latest) {
  if (!base || !latest) return null;
  const rows = [base, ours, latest].map((entry) => (entry ? decodeEntry(entry) : null));
  const [before, mine, theirs] = rows;
  if ('text' in before || !rows.some((row) => row?.hidden)) return null;
  const content = contentOf(before);
  // Our delete beats a direction the latest data hid; a latest type/tier change keeps the latest row.
  if (!mine) return { entry: contentOf(theirs) === content ? null : latest, conflict: contentOf(theirs) !== content };
  const [b, o, t] = [before, mine, theirs].map(hiddenFrom);
  const from = new Set([...b, ...o, ...t].filter((id) => (o.has(id) !== b.has(id) ? o.has(id) : t.has(id))));
  const ourContent = contentOf(mine);
  const latestContent = contentOf(theirs);
  const chosen = latestContent === content ? mine : theirs;
  const conflict = latestContent !== content && ourContent !== content && ourContent !== latestContent;
  // The latest row's orientation is kept when its content wins, so an unchanged result keeps its bytes.
  if (sameSet(from, t) && contentOf(chosen) === latestContent) return { entry: latest, conflict };
  return { entry: entryOf(withHiddenFrom(chosen, from)), conflict };
}

// ---- Text -> ID conversions (D4 Link Repair #13330, an S4/S5 rebind) -----------------------------------------------

const compact = (entry) => JSON.parse(entry.value);
const tuple = (row) => `${row.sid}\u0000${row.tp}\u0000${row.rv}`;

/**
 * The conversions of one side's change of a Relation file: its removed text rows and added ID rows grouped by source
 * Sense, type and tier, for every tuple that has both. A group is the conservative unit of one or more conversions.
 */
function conversions(beforeRows, afterRows) {
  const groups = new Map();
  const put = (key, entry, side) => {
    const id = tuple(compact(entry));
    if (!groups.has(id)) groups.set(id, { texts: [], links: [] });
    groups.get(id)[side].push(key);
  };
  for (const [key, entry] of beforeRows) if (!afterRows.has(key) && 'tt' in compact(entry)) put(key, entry, 'texts');
  for (const [key, entry] of afterRows) if (!beforeRows.has(key) && 'tsid' in compact(entry)) put(key, entry, 'links');
  return [...groups.values()].filter((group) => group.texts.length && group.links.length);
}

/**
 * A conversion of `ours` is atomic: when the latest data removed or changed any of its text rows, none of its keys is
 * applied (the row the latest data deleted is never restored as an ID Link, and a changed type or tier never meets a
 * second link) and they are reported as conflicts. An ID Link the latest data already has (any value) is no reason to
 * withhold it: the text row is still dropped and the existing link stays. Returns nothing carried (always []).
 */
function withholdConversions({ baseRows, ourRows, theirRows, take, applied, conflicts }) {
  for (const { texts, links } of conversions(baseRows, ourRows)) {
    if (texts.every((key) => sameValue(theirRows.get(key), baseRows.get(key)))) continue;
    for (const key of [...texts, ...links]) {
      if (!take.has(key) && conflicts.includes(key)) continue;
      if (take.has(key)) { take.delete(key); applied.splice(applied.indexOf(key), 1); }
      if (!conflicts.includes(key)) conflicts.push(key);
    }
  }
  return [];
}

/**
 * Edits of `ours` to a text row the latest data converted (#13330): when the latest data's change has exactly one
 * conversion of that row's source, type and tier (one text row removed, one ID Link added), the drop or the new type and
 * tier of `ours` is carried to that ID Link (`key -> line | null`) and the text key is no longer a conflict. Anything
 * not uniquely identifiable stays a conflict for the Stage's own recovery; nothing is silently lost or overwritten.
 */
function carriedEdits({ baseRows, ourRows, theirRows, take, conflicts }) {
  const carry = new Map();
  const unique = conversions(baseRows, theirRows).filter(({ texts, links }) => texts.length === 1 && links.length === 1);
  for (const { texts: [text], links: [link] } of unique) {
    if (take.has(link) || conflicts.includes(link) || !baseRows.has(text)) continue;
    const mine = ourRows.get(text);
    if (sameValue(mine, baseRows.get(text))) continue;     // `ours` did not edit this row
    if (!mine) carry.set(link, null);                       // a drop of the row drops its link
    else {
      const row = JSON.parse(theirRows.get(link).line);
      const edited = compact(mine);
      carry.set(link, JSON.stringify({ ...row, tp: edited.tp, rv: edited.rv }));
    }
    if (conflicts.includes(text)) conflicts.splice(conflicts.indexOf(text), 1);
  }
  return carry;
}

/** Family of a repository-relative shard data path, or null. */
export function dataFileFamily(relative) {
  if (/^data\/relations\/relation-\d{3}\.jsonl$/u.test(relative)) return 'Relation';
  if (/^data\/relation-drops\/drop-\d{3}\.jsonl$/u.test(relative)) return 'Drop';
  return null;
}

/** The Candidate Drop key of one source Sense + Candidate. */
export const candidateDropKey = (senseId, candidate) => `D\u0000${senseId}\u0000${normalizeCandidate(candidate)}`;

/** `text` without the rows whose key is in `keys` (other lines keep their bytes and order). */
export function removeKeys(text, family, keys) {
  if (!text || !keys.size) return text;
  const decode = family === 'Relation' ? deserializeRelationRow : deserializeDropRow;
  const lines = text.split(/\r?\n/u).filter((line) => line.trim() && !keys.has(deltaKey(decode(JSON.parse(line)), family)));
  return lines.length ? `${lines.join('\n')}\n` : '';
}

/**
 * Candidate Drops this delta applied for Candidates the latest data now answers otherwise (an accounting error's
 * `answeredTwice`): the latest answer wins, so these Drops are left out as conflicts instead of double answers.
 */
export function supersededDrops(error, appliedKeys) {
  const keys = new Set();
  for (const { source_sense_id: senseId, candidate } of error?.answeredTwice ?? []) {
    const key = candidateDropKey(senseId, candidate);
    if (appliedKeys.has(key)) keys.add(key);
  }
  return keys;
}

/**
 * Polish exclusion `p` keys this delta applied although the rebuilt Relation file still holds the same relation (its
 * Drop was superseded by the latest value): the kept Relation wins and the stale exclusion is left out.
 */
export function keptRelationExclusions(relationText, appliedKeys) {
  const exclusions = [...appliedKeys].filter((key) => key.startsWith('P\u0000'));
  if (!exclusions.length || !relationText) return new Set();
  const relations = entries(relationText, 'Relation', 'Relation');
  return new Set(exclusions.filter((key) => relations.has(`R${key.slice(1)}`)));
}
