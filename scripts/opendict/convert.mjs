import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { listCanonicalShardFiles } from '../lib/canonical-shards.mjs';
import { cleanDefinition, mapPos, recordIdFor, serializeRecord, surfaceForms } from '../stdict/convert.mjs';

/**
 * Deterministic 우리말샘 (opendict) candidate -> Canonical conversion (#13354).
 *
 * Input: the reviewed candidates `data/opendict/opendict-NNNN.json` (one object per source Sense) and their confirmed
 * Policy `opendict-NNNN-policy.json` (`{target_code, d}` per Sense), joined by `target_code`.
 * Output per batch: `data/canonical/opendict-SSSS.jsonl`, `data/relation-selection/selection-SSS.jsonl` and
 * `data/provenance/opendict-SSSS.json`.
 *
 * Identity contract (config/canonical-dictionaries.json):
 *   record = one headword (`wordinfo.word`), in order of its first Sense in the candidate file, holding every
 *            Sense of that headword
 *   record id = `w<target_code of the headword's first Sense>`
 *   sense id  = `<record id>-s<n>`, n = 1-based source order of the Sense within its headword
 * The lemma drops the source's hyphen (`멍-때리다` -> `멍때리다`); 우리말샘 headwords carry no homograph number.
 * Examples, multimedia and `relation_info` are not converted; the source files stay as the Relation batches' input.
 */

export const OPENDICT_BATCHES = Object.freeze([
  Object.freeze({ input: 'opendict-0001', shard: 429 }),
  Object.freeze({ input: 'opendict-0002', shard: 430 }),
]);

const PROVENANCE_CONTRACT = 'opendict-shard-provenance-v1';
/** The only word unit the reviewed candidates carry; it maps like STDICT `단어`. */
const WORD_UNIT = new Map([['어휘', '단어']]);
// 우리말샘 marks a foreign title with `<FL>`; the angle brackets around it are the title's own, as in STDICT glosses.
const FL_TAG = /<\/?FL>/gu;

const sha256 = (text) => createHash('sha256').update(text).digest('hex');
const pad = (number, width) => String(number).padStart(width, '0');
const countBy = (values) => Object.fromEntries([...values.reduce((map, value) => map.set(value, (map.get(value) ?? 0) + 1), new Map())]
  .sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0)));

/** Plain gloss from a 우리말샘 `definition`, with every change it made named in `changes`. */
export function opendictGloss(definition) {
  const changes = [];
  const unwrapped = definition.replace(FL_TAG, (tag) => { if (!tag.startsWith('</')) changes.push('FL'); return ''; });
  const cleaned = cleanDefinition(unwrapped);
  if (cleaned.unknownMarkup) throw new Error(`unknown markup remains in definition: ${definition}`);
  changes.push(...cleaned.markup);
  if (cleaned.markup.length === 0 && cleaned.text !== unwrapped) changes.push('whitespace');
  if (!/\S/u.test(cleaned.text)) throw new Error(`empty definition after cleaning: ${definition}`);
  return { text: cleaned.text, changes };
}

/** Convert one candidate batch and its Policy; throws on any binding, duplicate or mapping error. */
export function convertBatch(candidates, policy) {
  const decisions = new Map();
  for (const row of policy) {
    if (decisions.has(row.target_code)) throw new Error(`duplicate Policy target_code ${row.target_code}`);
    if (row.d !== 'p' && row.d !== 's') throw new Error(`Policy target_code ${row.target_code} has d=${JSON.stringify(row.d)}`);
    decisions.set(row.target_code, row.d);
  }
  const headwords = new Map();
  const seen = new Set();
  for (const item of candidates) {
    const code = item.target_code;
    if (!Number.isInteger(code)) throw new Error(`candidate without an integer target_code: ${item.wordinfo?.word}`);
    if (seen.has(code)) throw new Error(`duplicate candidate target_code ${code}`);
    seen.add(code);
    if (!decisions.has(code)) throw new Error(`candidate target_code ${code} has no Policy decision`);
    const word = item.wordinfo.word;
    if (!headwords.has(word)) headwords.set(word, []);
    headwords.get(word).push(item);
  }
  const unbound = [...decisions.keys()].filter((code) => !seen.has(code));
  if (unbound.length > 0) throw new Error(`Policy target_code(s) without a candidate: ${unbound.join(', ')}`);

  const records = [];
  const selection = [];
  const provenance = [];
  const sourcePos = [];
  const changes = [];
  for (const [word, items] of headwords) {
    const id = recordIdFor(items[0].target_code);
    const senses = items.map((item, position) => {
      const senseId = `${id}-s${position + 1}`;
      const unit = WORD_UNIT.get(item.wordinfo.word_unit);
      const pos = unit === undefined ? null : mapPos(item.senseinfo.pos, unit);
      if (pos === null) throw new Error(`${senseId} (target_code ${item.target_code}) has unsupported word unit/POS ${item.wordinfo.word_unit}/${item.senseinfo.pos}`);
      const gloss = opendictGloss(item.senseinfo.definition);
      sourcePos.push(item.senseinfo.pos);
      changes.push(...gloss.changes);
      selection.push({ id: senseId, d: decisions.get(item.target_code) });
      return { id: senseId, pos, gloss: gloss.text };
    });
    const forms = surfaceForms(word, '단어');
    records.push({ id, record_type: 'entry', role: 'start', candidate_id: id, lemma: forms.lemma, search_forms: forms.search_forms, senses, source: 'opendict' });
    provenance.push({ id, target_codes: items.map((item) => item.target_code) });
  }
  return { records, selection, provenance, summary: { by_source_pos: countBy(sourcePos), definition_changes: countBy(changes) } };
}

/** The committed outputs of every batch, rebuilt from the committed inputs under `root`. */
export async function buildOpendict(root) {
  const outputs = [];
  const batches = [];
  for (const { input, shard } of OPENDICT_BATCHES) {
    const candidateFile = `data/opendict/${input}.json`;
    const policyFile = `data/opendict/${input}-policy.json`;
    const candidateText = await readFile(path.join(root, candidateFile), 'utf8');
    const policyText = await readFile(path.join(root, policyFile), 'utf8');
    const candidates = JSON.parse(candidateText);
    const converted = convertBatch(candidates, JSON.parse(policyText));
    const shardName = `opendict-${pad(shard, 4)}.jsonl`;
    const selectionName = `selection-${pad(shard, 3)}.jsonl`;
    const shardText = converted.records.map((record) => `${serializeRecord(record)}\n`).join('');
    const selectionText = converted.selection.map(({ id, d }) => `${JSON.stringify({ id, d })}\n`).join('');
    const decisions = countBy(converted.selection.map(({ d }) => d));
    const manifest = {
      contract: PROVENANCE_CONTRACT,
      source: {
        dictionary: '우리말샘 (opendict)',
        candidate_file: candidateFile,
        candidate_sha256: sha256(candidateText),
        policy_file: policyFile,
        policy_sha256: sha256(policyText),
        sense_count: candidates.length,
      },
      id_contract: {
        record: "w<target_code of the headword's first Sense>; one record per source headword (wordinfo.word), in order of its first Sense in the candidate file",
        sense: '<record id>-s<n>, n = 1-based source order of the Sense within its headword',
        target_codes: 'every source target_code of the headword in source order; the suffix n of a sense id indexes into it',
        lemma: 'the source headword without its hyphens; 우리말샘 headwords carry no homograph number',
      },
      shard: shardName,
      shard_sha256: sha256(shardText),
      record_count: converted.records.length,
      sense_count: converted.selection.length,
      selection: { file: selectionName, ...decisions },
      summary: converted.summary,
      records: converted.provenance,
    };
    outputs.push(
      [`data/canonical/${shardName}`, shardText],
      [`data/relation-selection/${selectionName}`, selectionText],
      [`data/provenance/opendict-${pad(shard, 4)}.json`, `${JSON.stringify(manifest, null, 1)}\n`],
    );
    batches.push({ shard: shardName, records: converted.records.length, senses: converted.selection.length, ...decisions, recordIds: converted.records.map(({ id }) => id), senseIds: converted.selection.map(({ id }) => id) });
  }
  return { outputs, batches };
}

/** Record or Sense IDs of the opendict batches that any other Canonical shard already uses (must be empty). */
export async function idCollisions(root, batches) {
  const own = new Set(batches.map(({ shard }) => shard));
  const ids = new Set(batches.flatMap(({ recordIds, senseIds }) => [...recordIds, ...senseIds]));
  if (ids.size !== batches.reduce((sum, { recordIds, senseIds }) => sum + recordIds.length + senseIds.length, 0)) {
    throw new Error('the opendict batches repeat a Record or Sense ID among themselves');
  }
  const collisions = [];
  for (const file of listCanonicalShardFiles(path.join(root, 'data/canonical'))) {
    if (own.has(file.name)) continue;
    const text = await readFile(path.join(root, 'data/canonical', file.name), 'utf8');
    for (const line of text.split('\n')) {
      if (!line) continue;
      const record = JSON.parse(line);
      for (const id of [record.id, ...record.senses.map((sense) => sense.id)]) if (ids.has(id)) collisions.push(`${id} (${file.name})`);
    }
  }
  return collisions;
}

async function main() {
  const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
  const verify = process.argv.includes('--verify');
  const { outputs, batches } = await buildOpendict(root);
  const collisions = await idCollisions(root, batches);
  if (collisions.length > 0) throw new Error(`Record/Sense ID collision with another Canonical shard: ${collisions.slice(0, 20).join(', ')}`);
  for (const [file, text] of outputs) {
    if (verify) {
      if (await readFile(path.join(root, file), 'utf8').catch(() => null) !== text) {
        throw new Error(`regenerated opendict output differs from the committed file: ${file}`);
      }
    } else {
      await writeFile(path.join(root, file), text);
    }
  }
  const total = (key) => batches.reduce((sum, batch) => sum + (batch[key] ?? 0), 0);
  const summary = batches.map(({ shard, records, senses, p, s }) => ({ shard, records, senses, p, s }));
  console.log(JSON.stringify({ [verify ? 'verified' : 'wrote']: outputs.length, batches: summary, total: { records: total('records'), senses: total('senses'), p: total('p'), s: total('s') }, id_collisions: 0 }));
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((error) => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
