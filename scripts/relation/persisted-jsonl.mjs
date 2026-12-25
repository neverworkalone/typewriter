import { normalizeCandidate } from './candidate-contract.mjs';

const RELATION_ID_KEYS = 'id,rv,sid,tid,tp,tsid';
const ASSIGNED_RELATION_ID_KEYS = 'fm,id,rfm,rv,sid,tid,tp,tsid,ver';
const RELATION_TEXT_KEYS = 'id,rv,sid,tp,tt';
// #8784: a Relation authored directly by Polish carries `by:"p"`; it never carries Candidate assignment evidence.
const POLISH_RELATION_ID_KEYS = 'by,id,rv,sid,tid,tp,tsid';
const POLISH_RELATION_TEXT_KEYS = 'by,id,rv,sid,tp,tt';
const DROP_KEYS = 'by,cd,id,sid';
// #8784: a Polish exclusion `p` names one exact Sense pair or source Sense + text. It is soft editorial context stored
// in the Drop file, never a Stage 1 Candidate Drop, so it is kept apart from every Candidate accounting row.
const EXCLUSION_ID_KEYS = 'by,id,sid,tid,tsid';
const EXCLUSION_TEXT_KEYS = 'by,id,sid,tt';
export const POLISH_MARKER = 'p';

const LEGACY_RELATION_KEYS = new Set([
  'source_record_id', 'source_sense_id', 'target_record_id', 'target_sense_id', 'type', 'relevance',
  'reverse_type', 'reverse_relevance', 'candidate_assignment_version', 'candidate_forms', 'reverse_candidate_forms',
  'text',
]);
const LEGACY_DROP_KEYS = new Set(['source_record_id', 'source_sense_id', 'candidate', 'reason']);
const keysOf = (value) => Object.keys(value).sort().join(',');
// D5 (#13998): an ID row may hide one search direction: `hd:"f"` the forward one (sid -> tsid), `hd:"r"` the reverse one
// (tsid -> sid). A row without it is shown both ways; a row hidden both ways is never stored (the row is deleted), and a
// text-only row never carries it. In memory the field is `hidden`.
export const HIDDEN_DIRECTIONS = Object.freeze(['f', 'r']);
/** `row` without its optional direction state, for the exact key-set contracts. */
const withoutHidden = (row) => { const { hidden, ...rest } = row; return rest; };
const isPlainObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);

function assertCompactFields(row, expected, family, location) {
  if (!isPlainObject(row)) throw new Error(`${location} must be an object`);
  const actual = keysOf(row);
  if (actual === expected) return;
  const legacyKeys = family === 'Relation' ? LEGACY_RELATION_KEYS : LEGACY_DROP_KEYS;
  const legacy = Object.keys(row).filter((key) => legacyKeys.has(key));
  if (legacy.length > 0) {
    throw new Error(`${location} uses obsolete ${family} JSONL field(s) ${legacy.sort().join(', ')}; use the compact persisted schema`);
  }
  throw new Error(`${location} must have exactly ${expected}`);
}

/** Decode one compact persisted Relation into the descriptive in-memory contract. */
export function deserializeRelationRow(row, location = 'Relation JSONL row') {
  if (!isPlainObject(row)) throw new Error(`${location} must be an object`);
  const directed = Object.hasOwn(row, 'hd');
  if (directed && !HIDDEN_DIRECTIONS.includes(row.hd)) throw new Error(`${location} hd must be "f" or "r"`);
  let keys = keysOf(row);
  if (directed) keys = keys.split(',').filter((key) => key !== 'hd').join(',');
  const polish = keys === POLISH_RELATION_ID_KEYS || keys === POLISH_RELATION_TEXT_KEYS;
  if (polish) {
    if (row.by !== POLISH_MARKER) throw new Error(`${location} by must be ${JSON.stringify(POLISH_MARKER)} on a Relation`);
    keys = keys === POLISH_RELATION_ID_KEYS ? RELATION_ID_KEYS : RELATION_TEXT_KEYS;
  }
  if (keys === RELATION_TEXT_KEYS) {
    if (directed) throw new Error(`${location} a text-only Relation has no hd`);
    return {
      source_record_id: row.id,
      source_sense_id: row.sid,
      text: row.tt,
      type: row.tp,
      relevance: row.rv,
      ...(polish ? { polish: true } : {}),
    };
  }
  if (keys === RELATION_ID_KEYS || keys === ASSIGNED_RELATION_ID_KEYS) {
    const relation = {
      source_record_id: row.id,
      source_sense_id: row.sid,
      target_record_id: row.tid,
      target_sense_id: row.tsid,
      type: row.tp,
      relevance: row.rv,
      // Reverse product behavior is derived from the one persisted source judgment.
      reverse_type: row.tp,
      reverse_relevance: row.rv,
      ...(polish ? { polish: true } : {}),
      ...(directed ? { hidden: row.hd } : {}),
    };
    if (keys === ASSIGNED_RELATION_ID_KEYS) {
      relation.candidate_assignment_version = row.ver;
      relation.candidate_forms = row.fm;
      relation.reverse_candidate_forms = row.rfm;
    }
    return relation;
  }
  const hasAssignmentMarker = ['ver', 'fm', 'rfm'].some((key) => Object.hasOwn(row, key));
  assertCompactFields(row, hasAssignmentMarker ? ASSIGNED_RELATION_ID_KEYS : RELATION_ID_KEYS, 'Relation', location);
}

/** Encode one descriptive in-memory Relation with only the compact persisted fields. */
export function serializeRelationRow(row, location = 'Relation in-memory row') {
  if (!isPlainObject(row)) throw new Error(`${location} must be an object`);
  const polish = Object.hasOwn(row, 'polish');
  if (polish && row.polish !== true) throw new Error(`${location} polish must be true when present`);
  const by = polish ? { by: POLISH_MARKER } : {};
  const directed = Object.hasOwn(row, 'hidden');
  if (directed && (Object.hasOwn(row, 'text') || !HIDDEN_DIRECTIONS.includes(row.hidden))) {
    throw new Error(`${location} hidden must be "f" or "r" on an ID Relation`);
  }
  if (Object.hasOwn(row, 'text')) {
    const expected = polish ? POLISH_TEXT_ROW_KEYS : TEXT_ROW_KEYS;
    if (keysOf(row) !== expected) throw new Error(`${location} must have exactly ${expected}`);
    return { id: row.source_record_id, sid: row.source_sense_id, tt: row.text, tp: row.type, rv: row.relevance, ...by };
  }

  const hasAssignment = Object.hasOwn(row, 'candidate_assignment_version');
  const expected = polish ? POLISH_ID_ROW_KEYS : hasAssignment ? ASSIGNED_ID_ROW_KEYS : LEGACY_ID_ROW_KEYS;
  if (keysOf(withoutHidden(row)) !== expected) throw new Error(`${location} must have exactly ${expected}`);
  if (row.reverse_type !== row.type || row.reverse_relevance !== row.relevance) {
    throw new Error(`${location} has legacy reverse judgments; restart or finish this Stage 2 Part at the compact schema boundary`);
  }

  const compact = {
    id: row.source_record_id,
    sid: row.source_sense_id,
    tid: row.target_record_id,
    tsid: row.target_sense_id,
    tp: row.type,
    rv: row.relevance,
  };
  if (hasAssignment) {
    compact.ver = row.candidate_assignment_version;
    compact.fm = row.candidate_forms;
    compact.rfm = row.reverse_candidate_forms;
  }
  return { ...compact, ...by, ...(directed ? { hd: row.hidden } : {}) };
}

/** Decode one compact persisted Drop into the descriptive in-memory contract. */
export function deserializeDropRow(row, location = 'Drop JSONL row') {
  if (isExclusionShape(row)) return deserializeExclusionRow(row, location);
  assertCompactFields(row, DROP_KEYS, 'Drop', location);
  return { source_record_id: row.id, source_sense_id: row.sid, candidate: row.cd, reason: row.by };
}

/** Encode one descriptive in-memory Drop (or Polish exclusion) with only the compact persisted fields. */
export function serializeDropRow(row, location = 'Drop in-memory row') {
  if (isExclusionRow(row)) return serializeExclusionRow(row, location);
  const expected = 'candidate,reason,source_record_id,source_sense_id';
  if (!isPlainObject(row) || keysOf(row) !== expected) throw new Error(`${location} must have exactly ${expected}`);
  return { id: row.source_record_id, sid: row.source_sense_id, cd: row.candidate, by: row.reason };
}

const isExclusionShape = (row) => isPlainObject(row) && !Object.hasOwn(row, 'cd')
  && [EXCLUSION_ID_KEYS, EXCLUSION_TEXT_KEYS].includes(keysOf(row));
/** True for an in-memory Polish exclusion `p` row (never a Stage 1 Candidate Drop). */
export const isExclusionRow = (row) => isPlainObject(row) && row.reason === POLISH_MARKER && !Object.hasOwn(row, 'candidate');

function deserializeExclusionRow(row, location) {
  if (row.by !== POLISH_MARKER) throw new Error(`${location} Polish exclusion must have by ${JSON.stringify(POLISH_MARKER)}`);
  return Object.hasOwn(row, 'tt')
    ? { source_record_id: row.id, source_sense_id: row.sid, text: row.tt, reason: POLISH_MARKER }
    : { source_record_id: row.id, source_sense_id: row.sid, target_record_id: row.tid, target_sense_id: row.tsid, reason: POLISH_MARKER };
}

function serializeExclusionRow(row, location) {
  const expected = Object.hasOwn(row, 'text') ? EXCLUSION_TEXT_ROW_KEYS : EXCLUSION_ID_ROW_KEYS;
  if (keysOf(row) !== expected) throw new Error(`${location} must have exactly ${expected}`);
  return Object.hasOwn(row, 'text')
    ? { id: row.source_record_id, sid: row.source_sense_id, tt: row.text, by: POLISH_MARKER }
    : { id: row.source_record_id, sid: row.source_sense_id, tid: row.target_record_id, tsid: row.target_sense_id, by: POLISH_MARKER };
}

function parseJsonl(contents, file, decode) {
  if (typeof contents !== 'string') throw new Error(`${file} contents must be text`);
  return contents.split(/\r?\n/u).flatMap((line, index) => {
    if (!line.trim()) return [];
    const location = `${file}:${index + 1}`;
    let row;
    try { row = JSON.parse(line); } catch (error) { throw new Error(`${location} is not valid JSON: ${error.message}`); }
    return [decode(row, location)];
  });
}

export const parseRelationJsonl = (contents, file = 'Relation JSONL') => parseJsonl(contents, file, deserializeRelationRow);
/**
 * Stage 1 Candidate Drops of one Drop file. Polish exclusion `p` rows are skipped here so no Candidate accounting path
 * can mistake them for a Drop; `parseDropExclusionJsonl` reads them, and whole-file writers keep them
 * (`preservedExclusionLines`).
 */
export const parseDropJsonl = (contents, file = 'Drop JSONL') => parseJsonl(contents, file, deserializeDropRow).filter((row) => !isExclusionRow(row));
export const parseDropExclusionJsonl = (contents, file = 'Drop JSONL') => parseJsonl(contents, file, deserializeDropRow).filter(isExclusionRow);

/** The raw persisted Polish exclusion lines of one Drop file text, in file order. */
export function preservedExclusionLines(contents) {
  if (typeof contents !== 'string' || !contents.includes('"by":"p"')) return [];
  return contents.split(/\r?\n/u).filter((line) => line.trim() && isExclusionShape(JSON.parse(line)));
}

// Decode only the lines that contain a match of the global `pattern`, with the same locations and errors as the full
// parse. `position` is the row's index in the full parse result (blank lines skipped), so a caller can splice a changed
// row back. A text with any escape is decoded line by line in full, because an escaped token need not match `pattern`.
function parseJsonlLinesMatching(contents, file, decode, pattern) {
  if (typeof contents !== 'string') throw new Error(`${file} contents must be text`);
  const selected = [];
  const decodeLine = (line, lineNumber, position) => {
    const location = `${file}:${lineNumber}`;
    let row;
    try { row = JSON.parse(line); } catch (error) { throw new Error(`${location} is not valid JSON: ${error.message}`); }
    selected.push({ row: decode(row, location), position });
  };
  if (contents.includes('\\')) {
    let position = 0;
    contents.split(/\r?\n/u).forEach((line, index) => {
      if (!line.trim()) return;
      decodeLine(line, index + 1, position);
      position += 1;
    });
    return selected;
  }
  let lineStart = 0;
  let lineNumber = 1;
  let position = 0;
  const advanceTo = (offset) => {
    for (let newline = contents.indexOf('\n', lineStart); newline !== -1 && newline < offset; newline = contents.indexOf('\n', lineStart)) {
      if (contents.charCodeAt(lineStart) === 123 || contents.slice(lineStart, newline).trim()) position += 1;
      lineStart = newline + 1;
      lineNumber += 1;
    }
  };
  pattern.lastIndex = 0;
  for (let match = pattern.exec(contents); match !== null; match = pattern.exec(contents)) {
    advanceTo(match.index);
    const newline = contents.indexOf('\n', lineStart);
    const lineEnd = newline === -1 ? contents.length : newline;
    decodeLine(contents.slice(lineStart, lineEnd).replace(/\r$/u, ''), lineNumber, position);
    pattern.lastIndex = lineEnd;
    advanceTo(lineEnd + 1);
  }
  return selected;
}

export const parseRelationJsonlLinesMatching = (contents, file, pattern) => parseJsonlLinesMatching(contents, file, deserializeRelationRow, pattern);
export const parseDropJsonlLinesMatching = (contents, file, pattern) => parseJsonlLinesMatching(contents, file, deserializeDropRow, pattern)
  .filter(({ row }) => !isExclusionRow(row));
export const parseDropExclusionJsonlLinesMatching = (contents, file, pattern) => parseJsonlLinesMatching(contents, file, deserializeDropRow, pattern)
  .filter(({ row }) => isExclusionRow(row));

function serializeJsonl(rows, encode, family) {
  if (!Array.isArray(rows)) throw new Error(`${family} rows must be an array`);
  return rows.length ? `${rows.map((row, index) => JSON.stringify(encode(row, `${family} row ${index + 1}`))).join('\n')}\n` : '';
}

export const serializeRelationJsonl = (rows) => serializeJsonl(rows, serializeRelationRow, 'Relation');
export const serializeDropJsonl = (rows) => serializeJsonl(rows, serializeDropRow, 'Drop');

// Descriptive in-memory row contract shared by the official Stage 2/3 verifier (`admission.mjs::validateRelationRows`)
// and the lightweight data PR check. Only rules decidable from the row itself live here; Canonical Sense binding,
// target resolution and cross-shard checks stay with their index-backed callers.
export const ADMISSION_TYPES = Object.freeze(['near', 'mood', 'scene', 'sensory', 'action', 'association']);
export const DROP_REASONS = Object.freeze(['x', 'e', 'z', 'f']);
export const LEGACY_ID_ROW_KEYS = 'relevance,reverse_relevance,reverse_type,source_record_id,source_sense_id,target_record_id,target_sense_id,type';
export const ASSIGNED_ID_ROW_KEYS = 'candidate_assignment_version,candidate_forms,relevance,reverse_candidate_forms,reverse_relevance,reverse_type,source_record_id,source_sense_id,target_record_id,target_sense_id,type';
export const TEXT_ROW_KEYS = 'relevance,source_record_id,source_sense_id,text,type';
export const POLISH_ID_ROW_KEYS = 'polish,relevance,reverse_relevance,reverse_type,source_record_id,source_sense_id,target_record_id,target_sense_id,type';
export const POLISH_TEXT_ROW_KEYS = 'polish,relevance,source_record_id,source_sense_id,text,type';
export const DROP_ROW_KEYS = 'candidate,reason,source_record_id,source_sense_id';
export const EXCLUSION_ID_ROW_KEYS = 'reason,source_record_id,source_sense_id,target_record_id,target_sense_id';
export const EXCLUSION_TEXT_ROW_KEYS = 'reason,source_record_id,source_sense_id,text';
export const isTier = (value) => Number.isInteger(value) && value >= 1 && value <= 9;
export const isText = (value) => typeof value === 'string' && value.trim().length > 0;
const isIdString = (value) => typeof value === 'string' && value.length > 0;

/** Object/key-set failure of one descriptive Relation row, or undefined. */
export function relationRowShapeError(row, at) {
  if (!isPlainObject(row)) return `${at}: must be an object`;
  const isTextRow = 'text' in row;
  const assignedId = !isTextRow && Object.hasOwn(row, 'candidate_assignment_version');
  const shape = isTextRow ? row : withoutHidden(row);
  if (Object.hasOwn(row, 'polish')) {
    const polishExpected = isTextRow ? POLISH_TEXT_ROW_KEYS : POLISH_ID_ROW_KEYS;
    return keysOf(shape) === polishExpected && row.polish === true ? undefined : `${at}: Polish Relation must have exactly ${polishExpected} with polish true`;
  }
  const expected = isTextRow ? TEXT_ROW_KEYS : assignedId ? ASSIGNED_ID_ROW_KEYS : LEGACY_ID_ROW_KEYS;
  if (keysOf(shape) === expected) return undefined;
  return `${at}: must have exactly ${expected}${!isTextRow && !assignedId ? ` or ${ASSIGNED_ID_ROW_KEYS}` : ''}`;
}

/**
 * Row-local field value failures of a shape-valid descriptive Relation row. `resolvesForm(form, recordId)` is the
 * caller's optional index-backed candidate-form check; it is consulted in the same per-form order as before.
 */
export function relationRowFieldErrors(row, at, { resolvesForm } = {}) {
  const errors = [];
  const isTextRow = 'text' in row;
  const idFields = isTextRow
    ? ['source_record_id', 'source_sense_id']
    : ['source_record_id', 'source_sense_id', 'target_record_id', 'target_sense_id'];
  for (const field of idFields) if (!isIdString(row[field])) errors.push(`${at}: ${field} must be a non-empty string`);
  if (!ADMISSION_TYPES.includes(row.type)) errors.push(`${at}: type ${JSON.stringify(row.type)} is not one of ${ADMISSION_TYPES.join('/')}`);
  if (!isTier(row.relevance)) errors.push(`${at}: relevance must be an integer 1..9`);
  if (isTextRow) {
    if (!isText(row.text) || row.text !== normalizeCandidate(row.text)) errors.push(`${at}: text must be a non-empty normalized string`);
    return errors;
  }
  if (!ADMISSION_TYPES.includes(row.reverse_type)) errors.push(`${at}: reverse_type ${JSON.stringify(row.reverse_type)} is not one of ${ADMISSION_TYPES.join('/')}`);
  if (!isTier(row.reverse_relevance)) errors.push(`${at}: reverse_relevance must be an integer 1..9`);
  if (Object.hasOwn(row, 'hidden') && !HIDDEN_DIRECTIONS.includes(row.hidden)) errors.push(`${at}: hidden must be "f" or "r"`);
  if (row.reverse_type !== row.type || row.reverse_relevance !== row.relevance) {
    errors.push(`${at}: reverse_type and reverse_relevance must match type and relevance`);
  }
  if (Object.hasOwn(row, 'candidate_assignment_version')) {
    if (![0, 1].includes(row.candidate_assignment_version)) errors.push(`${at}: candidate_assignment_version must be 0 (legacy inferred) or 1 (selected)`);
    const checkForms = (forms, recordId, field, { allowEmpty = true } = {}) => {
      if (!Array.isArray(forms)) { errors.push(`${at}: ${field} must be an array of normalized candidate strings`); return; }
      if (!allowEmpty && forms.length === 0) errors.push(`${at}: ${field} must contain at least one candidate spelling`);
      const seen = new Set();
      for (const form of forms) {
        if (!isText(form) || form !== normalizeCandidate(form)) {
          errors.push(`${at}: ${field} must contain only non-empty normalized candidate strings`);
          continue;
        }
        if (seen.has(form)) errors.push(`${at}: ${field} repeats candidate ${JSON.stringify(form)}`);
        seen.add(form);
        if (resolvesForm && !resolvesForm(form, recordId)) {
          errors.push(`${at}: ${field} candidate ${JSON.stringify(form)} does not resolve to ${recordId}`);
        }
      }
    };
    checkForms(row.candidate_forms, row.target_record_id, 'candidate_forms', { allowEmpty: false });
    checkForms(row.reverse_candidate_forms, row.source_record_id, 'reverse_candidate_forms');
  }
  return errors;
}

/** Object/key-set failure of one descriptive Drop row, or undefined. */
export function dropRowShapeError(row, at) {
  return isPlainObject(row) && keysOf(row) === DROP_ROW_KEYS ? undefined : `${at}: must have exactly ${DROP_ROW_KEYS}`;
}

/** Row-local field value failures of a shape-valid descriptive Drop row. */
export function dropRowFieldErrors(row, at) {
  const errors = [];
  for (const field of ['source_record_id', 'source_sense_id']) if (!isIdString(row[field])) errors.push(`${at}: ${field} must be a non-empty string`);
  if (!isText(row.candidate) || row.candidate !== normalizeCandidate(row.candidate)) errors.push(`${at}: candidate must be a non-empty normalized string`);
  if (!DROP_REASONS.includes(row.reason)) errors.push(`${at}: reason must be one of ${DROP_REASONS.join('/')}`);
  return errors;
}

/** Object/key-set failure of one descriptive Polish exclusion row, or undefined. */
export function exclusionRowShapeError(row, at) {
  if (!isExclusionRow(row)) return `${at}: must be a Polish exclusion row`;
  const expected = Object.hasOwn(row, 'text') ? EXCLUSION_TEXT_ROW_KEYS : EXCLUSION_ID_ROW_KEYS;
  return keysOf(row) === expected ? undefined : `${at}: must have exactly ${expected}`;
}

/** Row-local field value failures of a shape-valid Polish exclusion row. */
export function exclusionRowFieldErrors(row, at) {
  const errors = [];
  const idFields = 'text' in row ? ['source_record_id', 'source_sense_id'] : ['source_record_id', 'source_sense_id', 'target_record_id', 'target_sense_id'];
  for (const field of idFields) if (!isIdString(row[field])) errors.push(`${at}: ${field} must be a non-empty string`);
  if ('text' in row && (!isText(row.text) || row.text !== normalizeCandidate(row.text))) errors.push(`${at}: text must be a non-empty normalized string`);
  return errors;
}

/** Direction-free key of one Polish exclusion: an exact Sense pair (either orientation) or source Sense + text. */
export const exclusionKey = (row) => ('text' in row
  ? `t\u0000${relationTextKey(row.source_sense_id, row.text)}`
  : `i\u0000${[row.source_sense_id, row.target_sense_id].sort().join('\u0000')}`);
/** The exclusion key a Relation would re-approve. */
export const relationExclusionKey = (row) => exclusionKey(row);

/** The source Senses whose search direction an ID row hides (orientation-independent: a set of "from" Senses). */
export const hiddenFrom = (row) => new Set(!row?.hidden ? [] : [row.hidden === 'f' ? row.source_sense_id : row.target_sense_id]);

/** True when the ID or text row is shown to a search of `senseId` (it is an end of the row). */
export const shownFrom = (row, senseId) => (row.source_sense_id === senseId ? row.hidden !== 'f' : row.hidden !== 'r');

/**
 * `row` with exactly the directions of the `from` Senses hidden: the row itself without `hidden`, with one of them, or
 * null when both are hidden (the row is deleted).
 */
export function withHiddenFrom(row, from) {
  const forward = from.has(row.source_sense_id);
  const reverse = from.has(row.target_sense_id);
  if (forward && reverse) return null;
  const shown = withoutHidden(row);
  return forward || reverse ? { ...shown, hidden: forward ? 'f' : 'r' } : shown;
}

/** Duplicate keys shared by the official verifier and the data PR check: ID pairs (both directions), text and Drop. */
export const relationPairKey = (sourceSense, targetRecord, targetSense) => `${sourceSense}\u0000${targetRecord}\u0000${targetSense}`;
export const relationTextKey = (sourceSense, text) => `${sourceSense}\u0000${normalizeCandidate(text)}`;
