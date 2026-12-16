import { readFile } from 'node:fs/promises';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { canonicalShardPath, listCanonicalShardFiles } from '../lib/canonical-shards.mjs';

export const CANDIDATE_BATCH_SIZE = 500;
const REPOSITORY_DIRECTORY = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

/**
 * Candidate comparison form shared by Stage 1 validation and Stage 2 admission: NFC, trimmed, internal whitespace
 * collapsed. Exact-duplicate and source lemma checks must use it so a candidate that Stage 2 would treat as the same
 * string can never pass Stage 1 as a different one.
 */
export const normalizeCandidate = (text) => text.normalize('NFC').trim().replace(/\s+/gu, ' ');

/**
 * A source lemma followed by a single parenthetical gloss ("공탁(供托)", "공안 위원회(1960)") is still the source
 * headword with an annotation, not a distinct writer-facing expression. A candidate with further text after the
 * parenthetical ("공탁(供托) 금액") is a real phrase and stays allowed.
 */
const TRAILING_PARENTHETICAL = /^\s*\([^()]*\)$/u;

export function isSourceLemmaProjection(candidate, lemma) {
  const normalized = normalizeCandidate(candidate);
  const normalizedLemma = normalizeCandidate(lemma ?? '');
  if (!normalizedLemma) return false;
  if (normalized === normalizedLemma) return true;
  if (!normalized.startsWith(normalizedLemma)) return false;
  return TRAILING_PARENTHETICAL.test(normalized.slice(normalizedLemma.length));
}

/** A Stage 1 hard exclusion when either normalized surface contains the other after spacing/hyphen removal. */
export function sourceLemmaContainmentMessage(candidate, source) {
  const normalized = normalizeCandidate(candidate);
  const normalizedLemma = normalizeCandidate(source.lemma ?? '');
  if (!normalizedLemma) return undefined;
  if (normalized === normalizedLemma) {
    return `candidate repeats source lemma ${JSON.stringify(source.lemma)}`;
  }
  if (isSourceLemmaProjection(normalized, source.lemma)) {
    return `candidate ${JSON.stringify(candidate)} repeats source lemma ${JSON.stringify(source.lemma)} with a parenthetical annotation`;
  }
  const candidateSurface = normalized.replace(/[\s-]/gu, '');
  const lemmaSurface = normalizedLemma.replace(/[\s-]/gu, '');
  if (candidateSurface && lemmaSurface
    && (candidateSurface.includes(lemmaSurface) || lemmaSurface.includes(candidateSurface))) {
    return `candidate ${JSON.stringify(candidate)} has normalized source-lemma containment with ${JSON.stringify(source.lemma)}`;
  }
  return undefined;
}

/**
 * Identify an exact spacing/hyphen spelling alias from Canonical search_forms. Candidate validation applies the
 * unconditional source-lemma containment gate before consulting this diagnostic helper, so another Canonical entry
 * cannot make a contained spelling eligible.
 */
export function matchingSourceOrthographicForm(candidate, lemma, searchForms, canonicalLemmaForms) {
  if (!Array.isArray(searchForms)) return undefined;
  const normalized = normalizeCandidate(candidate);
  const sourceSurface = normalizeCandidate(lemma ?? '').replace(/[\s-]/gu, '');
  if (!sourceSurface || normalized.replace(/[\s-]/gu, '') !== sourceSurface) return undefined;
  // A search spelling can also be the exact lemma of a separate Canonical entry (including in another shard).
  // Preserve that independent lexical target; Stage 2 can bind it to its own record/sense.
  if (canonicalLemmaForms.has(normalized)) return undefined;
  return searchForms.find((searchForm) => typeof searchForm === 'string'
    && normalizeCandidate(searchForm) === normalized);
}

/** Read the exact Canonical lemmas used to distinguish independent lexical targets from source spelling aliases. */
export async function loadCanonicalLemmaForms(repositoryDirectory = REPOSITORY_DIRECTORY) {
  const canonicalDirectory = path.resolve(repositoryDirectory, 'data/canonical');
  const names = listCanonicalShardFiles(canonicalDirectory).map((file) => file.name);
  if (names.length === 0) fail(`${canonicalDirectory} contains no Canonical shards`);

  const forms = new Set();
  for (const name of names) {
    const filePath = path.join(canonicalDirectory, name);
    const contents = await readFile(filePath, 'utf8');
    for (const [index, line] of contents.split(/\r?\n/u).entries()) {
      if (line.length === 0) continue;
      let row;
      try {
        row = JSON.parse(line);
      } catch (error) {
        fail(`${filePath}:${index + 1} is not valid Canonical JSON: ${error.message}`);
      }
      if (typeof row?.lemma !== 'string') fail(`${filePath}:${index + 1} has no string Canonical lemma`);
      forms.add(normalizeCandidate(row.lemma));
    }
  }
  return forms;
}

function fail(message) {
  throw new Error(message);
}

/**
 * True when a candidate is only a piece of a number the source gloss writes with thousands commas ("7,460미터" cut
 * into "7" and "460미터"). Every occurrence of the candidate in the gloss is classified by its digit-side boundaries:
 * cut (it starts right after, or ends right before, a comma inside a thousands group), inside (it starts or ends in the
 * middle of a longer digit run, e.g. "1" in "15속"; ignored), or intact (clean token boundaries). The candidate is a
 * fragment when at least one occurrence is cut and none is intact.
 */
export function isThousandsCommaFragment(candidate, gloss) {
  if (typeof gloss !== 'string' || candidate.length === 0 || !/^\d|\d$/u.test(candidate)) return false;
  const groups = [...gloss.matchAll(/(?<![\d,])\d{1,3}(?:,\d{3})+(?!\d)/gu)]
    .map((match) => ({ start: match.index, end: match.index + match[0].length }));
  if (groups.length === 0) return false;
  const commaInsideGroup = (at) => groups.some((group) => at > group.start && at < group.end - 1) && gloss[at] === ',';
  const isDigit = (at) => at >= 0 && at < gloss.length && /\d/u.test(gloss[at]);

  let cut = 0;
  let intact = 0;
  for (let at = gloss.indexOf(candidate); at !== -1; at = gloss.indexOf(candidate, at + 1)) {
    const end = at + candidate.length;
    const sides = [];
    if (/^\d/u.test(candidate)) sides.push(commaInsideGroup(at - 1) ? 'cut' : isDigit(at - 1) ? 'inside' : 'intact');
    if (/\d$/u.test(candidate)) sides.push(commaInsideGroup(end) ? 'cut' : isDigit(end) ? 'inside' : 'intact');
    const state = sides.includes('cut') ? 'cut' : sides.includes('inside') ? 'inside' : 'intact';
    if (state === 'cut') cut += 1;
    else if (state === 'intact') intact += 1;
  }
  return cut > 0 && intact === 0;
}

const GLOSS_WORD_SPLIT = /[\s,.;:()·‘’“”<>≪≫]+/u;
const TRAILING_ENDING = /(?:하다|되다|이다|다|[을를은는이가의에로으도과와])$/u;

/**
 * Method A hard form gate: a multi-word candidate whose every word is a gloss word (or its inflected stem), in the same
 * order, only re-packages the source gloss ("한평생을 지낼 계획" -> "평생 계획", "잡가에서, 앉아서 부르다" -> "앉아 부르다").
 * Independent lexicalized compounds that are themselves Canonical lemmas ("동위 원소") are exempt; the caller supplies
 * that lemma test so the shared Canonical lemma set is read at most once.
 */
export function isGlossRestatementShape(candidate, gloss) {
  if (typeof gloss !== 'string') return false;
  const words = normalizeCandidate(candidate).split(' ');
  if (words.length < 2) return false;
  const glossWords = gloss.normalize('NFC').split(GLOSS_WORD_SPLIT).filter(Boolean);
  let from = 0;
  for (const word of words) {
    const stem = word.replace(TRAILING_ENDING, '') || word;
    const at = glossWords.findIndex((glossWord, index) => index >= from && (stem.length >= 2 ? glossWord.includes(stem) : glossWord.startsWith(stem)));
    if (at < 0) return false;
    from = at;
  }
  return true;
}

const lemmaSurfaceCache = new WeakMap();
function lemmaSurfaces(forms) {
  let surfaces = lemmaSurfaceCache.get(forms);
  if (!surfaces) {
    surfaces = new Set([...forms].map((lemma) => normalizeCandidate(lemma).replace(/[\s-]/gu, '')));
    lemmaSurfaceCache.set(forms, surfaces);
  }
  return surfaces;
}

export function isGlossRestatement(candidate, gloss, canonicalLemmaForms) {
  if (!isGlossRestatementShape(candidate, gloss)) return false;
  const surface = normalizeCandidate(candidate).replace(/[\s-]/gu, '');
  return !(canonicalLemmaForms && lemmaSurfaces(canonicalLemmaForms).has(surface));
}

function hasExactKeys(value, keys) {
  return value && typeof value === 'object' && !Array.isArray(value)
    && Object.keys(value).sort().join('\0') === [...keys].sort().join('\0');
}

/** Validate one Candidate JSONL batch against its complete Canonical shard. */
/** Why a candidate repeats or contains its own source lemma, if it does. */
export function sourceLemmaRepeatMessage(candidate, source, independentLemmaForms, { enforceSourceLemmaContainment = true } = {}) {
  const containment = enforceSourceLemmaContainment
    ? sourceLemmaContainmentMessage(candidate, source)
    : isSourceLemmaProjection(candidate, source.lemma)
      ? sourceLemmaContainmentMessage(candidate, source)
      : undefined;
  if (containment !== undefined) return containment;
  const sourceSearchForm = matchingSourceOrthographicForm(candidate, source.lemma, source.search_forms, independentLemmaForms);
  if (sourceSearchForm !== undefined) {
    return `candidate ${JSON.stringify(candidate)} repeats source lemma ${JSON.stringify(source.lemma)} in orthographic search form ${JSON.stringify(sourceSearchForm)}`;
  }
  return undefined;
}

/** Candidate v1 content-only failures that can be removed from an exact, source-bound sense. */
export function candidateV1ContentIssue(candidate, source, sourceSense, independentLemmaForms, { enforceSourceLemmaContainment = true, enforceGlossRestatement = false, restatementLemmaForms = independentLemmaForms } = {}) {
  const repeat = sourceLemmaRepeatMessage(candidate, source, independentLemmaForms, { enforceSourceLemmaContainment });
  if (repeat !== undefined) return { kind: 'source_lemma_repeat', message: repeat };
  if (isThousandsCommaFragment(candidate, sourceSense.gloss)) {
    return {
      kind: 'thousands_comma_fragment',
      message: `candidate ${JSON.stringify(candidate)} is a fragment of a number written with a thousands comma in the source gloss`,
    };
  }
  if (enforceGlossRestatement && isGlossRestatement(candidate, sourceSense.gloss, restatementLemmaForms)) {
    return {
      kind: 'gloss_restatement',
      message: `candidate ${JSON.stringify(candidate)} only restates the source gloss words in order`,
    };
  }
  return undefined;
}

export function validateCandidateBatch(canonicalRows, candidateRows, {
  batch,
  sourceName = 'Canonical',
  candidateName = 'Candidate',
  canonicalLemmaForms,
  enforceSourceLemmaContainment = true,
  enforceGlossRestatement = false,
  restatementLemmaForms,
} = {}) {
  const batchNumber = Number(batch);
  if (!Number.isInteger(batchNumber) || ![1, 2].includes(batchNumber)) {
    fail('batch must be 01 or 02');
  }
  if (!Array.isArray(canonicalRows) || !Array.isArray(candidateRows)) {
    fail('Canonical and Candidate rows must be arrays');
  }
  const independentLemmaForms = canonicalLemmaForms
    ?? new Set(canonicalRows.map((row) => normalizeCandidate(row.lemma ?? '')));

  const offset = (batchNumber - 1) * CANDIDATE_BATCH_SIZE;
  const expectedRows = canonicalRows.slice(offset, offset + CANDIDATE_BATCH_SIZE);
  if (expectedRows.length === 0) fail(`${sourceName} has no records for batch ${String(batchNumber).padStart(2, '0')}`);
  if (candidateRows.length !== expectedRows.length) {
    fail(`${candidateName} has ${candidateRows.length} records; expected ${expectedRows.length} from ${sourceName} batch ${String(batchNumber).padStart(2, '0')}`);
  }

  let senseCount = 0;
  let candidateCount = 0;
  let emptySenseCount = 0;
  const candidateIssues = [];

  for (const [index, source] of expectedRows.entries()) {
    const row = candidateRows[index];
    const line = index + 1;
    if (!hasExactKeys(row, ['record_id', 'senses'])) {
      fail(`${candidateName}:${line} must contain only record_id and senses`);
    }
    if (row.record_id !== source.id) {
      fail(`${candidateName}:${line} record_id ${JSON.stringify(row.record_id)} does not match ${sourceName} batch record ${JSON.stringify(source.id)}`);
    }
    if (!Array.isArray(row.senses) || row.senses.length !== source.senses.length) {
      fail(`${candidateName}:${line} must preserve all ${source.senses.length} senses of ${source.id}`);
    }

    for (const [senseIndex, sourceSense] of source.senses.entries()) {
      const candidateSense = row.senses[senseIndex];
      const senseLine = `${candidateName}:${line}:${senseIndex + 1}`;
      if (!hasExactKeys(candidateSense, ['sense_id', 'candidates'])) {
        fail(`${senseLine} must contain only sense_id and candidates`);
      }
      if (candidateSense.sense_id !== sourceSense.id) {
        fail(`${senseLine} sense_id does not match ${source.id} source sense ${sourceSense.id}`);
      }
      if (!Array.isArray(candidateSense.candidates)) {
        fail(`${senseLine} candidates must be an array`);
      }

      const seen = new Set();
      for (const [candidateIndex, candidate] of candidateSense.candidates.entries()) {
        if (typeof candidate !== 'string' || candidate.length === 0 || candidate.trim() !== candidate) {
          fail(`${senseLine} candidates must be non-empty trimmed strings`);
        }
        const normalized = normalizeCandidate(candidate);
        if (seen.has(normalized)) {
          candidateIssues.push({
            record_id: source.id,
            canonical_record_id: source.id,
            sense_id: sourceSense.id,
            candidate,
            candidate_index: candidateIndex,
            kind: 'duplicate_candidate',
            message: `${senseLine} contains duplicate candidate ${JSON.stringify(candidate)}`,
          });
          continue;
        }
        const issue = candidateV1ContentIssue(candidate, source, sourceSense, independentLemmaForms, {
          enforceSourceLemmaContainment,
          enforceGlossRestatement: enforceGlossRestatement && enforceSourceLemmaContainment,
          restatementLemmaForms,
        });
        if (issue !== undefined) {
          candidateIssues.push({
            record_id: source.id,
            canonical_record_id: source.id,
            sense_id: sourceSense.id,
            candidate,
            candidate_index: candidateIndex,
            kind: issue.kind,
            message: issue.message,
          });
          seen.add(normalized);
          continue;
        }
        seen.add(normalized);
      }

      senseCount += 1;
      candidateCount += candidateSense.candidates.length;
      if (candidateSense.candidates.length === 0) emptySenseCount += 1;
    }
  }

  if (candidateIssues.length > 0) {
    const error = new Error(candidateIssues.map((issue) => {
      const rowIndex = expectedRows.findIndex((row) => row.id === issue.record_id);
      const source = expectedRows[rowIndex];
      const senseIndex = source.senses.findIndex((sense) => sense.id === issue.sense_id);
      return `${candidateName}:${rowIndex + 1}:${senseIndex + 1} ${issue.message}`;
    }).join('\n'));
    error.candidateIssues = candidateIssues;
    throw error;
  }

  return {
    recordCount: expectedRows.length,
    senseCount,
    candidateCount,
    emptySenseCount,
  };
}

export function parseCandidateJsonl(contents, filePath = 'Candidate') {
  if (typeof contents !== 'string') fail(`${filePath} contents must be text`);
  return contents.split(/\r?\n/u).filter((line) => line.length > 0).map((line, index) => {
    try {
      return JSON.parse(line);
    } catch (error) {
      fail(`${filePath}:${index + 1} is not valid JSON: ${error.message}`);
    }
  });
}

/** Serialize only Candidate v1 rows, with one stable JSON object per line. */
export function serializeCandidateJsonl(candidateRows) {
  if (!Array.isArray(candidateRows)) fail('Candidate rows must be an array');
  return `${candidateRows.map((row) => JSON.stringify(row)).join('\n')}\n`;
}

/** Patch one exact Candidate tuple while preserving every other row and sense. */
export function patchCandidateRows(candidateRows, { recordId, senseId, action, candidate, replacement } = {}) {
  if (!Array.isArray(candidateRows)) fail('Candidate rows must be an array');
  if (typeof recordId !== 'string' || recordId.length === 0 || typeof senseId !== 'string' || senseId.length === 0) {
    fail('record_id and sense_id are required for a Candidate patch');
  }
  if (!['remove', 'replace'].includes(action)) fail('Candidate patch action must be remove or replace');
  if (typeof candidate !== 'string' || candidate.length === 0) fail('exact Candidate text is required for a patch');
  if (action === 'replace' && (typeof replacement !== 'string' || replacement.length === 0)) fail('replacement Candidate text is required');
  if (action === 'replace' && candidateRows.some((row) => row?.record_id === recordId
    && row.senses?.some((sense) => sense?.sense_id === senseId
    && sense.candidates?.some((value) => normalizeCandidate(value) === normalizeCandidate(replacement))))) {
    fail('replacement Candidate already exists in the same source sense');
  }

  const rowIndexes = candidateRows.flatMap((row, index) => row?.record_id === recordId ? [index] : []);
  if (rowIndexes.length !== 1) fail(`record_id ${JSON.stringify(recordId)} must identify exactly one Candidate row`);
  const rowIndex = rowIndexes[0];
  const row = candidateRows[rowIndex];
  const senses = Array.isArray(row?.senses) ? row.senses : [];
  const senseIndexes = senses.flatMap((sense, index) => sense?.sense_id === senseId ? [index] : []);
  if (senseIndexes.length !== 1) fail(`sense_id ${JSON.stringify(senseId)} must identify exactly one Candidate sense in ${JSON.stringify(recordId)}`);
  const senseIndex = senseIndexes[0];
  const candidates = Array.isArray(senses[senseIndex]?.candidates) ? senses[senseIndex].candidates : [];
  const exactIndexes = candidates.flatMap((value, index) => value === candidate ? [index] : []);
  if (exactIndexes.length !== 1) fail('exact Candidate text must occur exactly once in the specified record and sense');

  const patchedRows = candidateRows.map((item, index) => index === rowIndex
    ? { ...item, senses: item.senses.map((sense, currentSenseIndex) => currentSenseIndex === senseIndex
      ? { ...sense, candidates: action === 'remove'
        ? sense.candidates.filter((value, currentIndex) => currentIndex !== exactIndexes[0])
        : sense.candidates.map((value, currentIndex) => currentIndex === exactIndexes[0] ? replacement : value) }
      : sense) }
    : item);
  return { rows: patchedRows, patched: { record_id: recordId, sense_id: senseId, action, candidate, replacement: action === 'replace' ? replacement : null } };
}

async function readJsonl(filePath) {
  return parseCandidateJsonl(await readFile(filePath, 'utf8'), filePath);
}

export function validateCandidatePaths(canonicalPath, candidatePath, { repositoryDirectory = REPOSITORY_DIRECTORY,
  resolveCanonicalPath = (shard) => canonicalShardPath(repositoryDirectory, shard) } = {}) {
  const candidateName = path.basename(candidatePath);
  const match = /^(\d{3})_(01|02)_[a-d]_[a-z0-9_-]+\.jsonl$/u.exec(candidateName);
  if (!match) fail(`${candidateName} does not follow the Candidate v1 filename contract`);
  const [, shard, batch] = match;
  const expectedCanonicalPath = path.resolve(resolveCanonicalPath(shard));
  if (path.resolve(canonicalPath) !== expectedCanonicalPath) {
    fail(`${candidateName} must be checked against ${path.relative(repositoryDirectory, expectedCanonicalPath)}`);
  }
  const expectedCandidatePath = path.resolve(repositoryDirectory, 'data/relation-candidates', shard, candidateName);
  if (path.resolve(candidatePath) !== expectedCandidatePath) {
    fail(`${candidateName} must be stored at ${path.relative(repositoryDirectory, expectedCandidatePath)}`);
  }
  return { shard, batch };
}

export async function validateCandidateFiles(canonicalPath, candidatePath, options = {}) {
  const { batch } = validateCandidatePaths(canonicalPath, candidatePath, options);
  const isMethodA = /^\d{3}_0[12]_a_/u.test(path.basename(candidatePath));
  const { repositoryDirectory = REPOSITORY_DIRECTORY, canonicalLemmaForms, shardLocalLemmaForms = false } = options;
  const [canonicalRows, candidateRows] = await Promise.all([
    readJsonl(canonicalPath),
    readJsonl(candidatePath),
  ]);
  // shardLocalLemmaForms leaves validateCandidateBatch on its bound-shard default.
  const independentLemmaForms = canonicalLemmaForms
    ?? (shardLocalLemmaForms ? undefined : await loadCanonicalLemmaForms(repositoryDirectory));
  // The gloss-restatement exemption is "any Canonical lemma", independent of the shard-local source-lemma path, so read the
  // full lemma set (once, lazily) only when a Method A candidate actually has the restatement shape.
  let restatementLemmaForms = independentLemmaForms;
  if (isMethodA && shardLocalLemmaForms && canonicalLemmaForms === undefined) {
    const glossBySense = new Map(canonicalRows.flatMap((row) => row.senses.map((sense) => [sense.id, sense.gloss])));
    const shaped = candidateRows.some((row) => row?.senses?.some((sense) => sense?.candidates?.some((candidate) => typeof candidate === 'string'
      && isGlossRestatementShape(candidate, glossBySense.get(sense.sense_id)))));
    if (shaped) restatementLemmaForms = await loadCanonicalLemmaForms(repositoryDirectory);
  }
  return validateCandidateBatch(canonicalRows, candidateRows, {
    restatementLemmaForms,
    batch,
    canonicalLemmaForms: independentLemmaForms,
    enforceGlossRestatement: isMethodA,
    sourceName: canonicalPath,
    candidateName: candidatePath,
  });
}

async function main() {
  const [, , canonicalPath, candidatePath, ...extra] = process.argv;
  if (!canonicalPath || !candidatePath || extra.length > 0) {
    fail('usage: node scripts/relation/candidate-contract.mjs <canonical-shard.jsonl> <candidate-batch.jsonl>');
  }
  const result = await validateCandidateFiles(canonicalPath, candidatePath);
  console.log(`Candidate v1 valid: ${result.recordCount} records, ${result.senseCount} senses, ${result.candidateCount} candidates, ${result.emptySenseCount} empty senses, 0 source-lemma candidates.`);
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  main().catch((error) => {
    console.error(error.message);
    process.exitCode = 1;
  });
}

