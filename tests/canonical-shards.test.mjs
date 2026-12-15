// Canonical shard naming across dictionaries (#13351): `<dictionary>-NNNN.jsonl` from the registry, one shard number
// across all dictionaries, and record/Sense IDs unique across every Canonical file.
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { buildShardSenseIdsFromCanonicalRecords, loadShardSenseIds } from '../scripts/build/authored-relations.mjs';
import {
  CANONICAL_DICTIONARIES, CANONICAL_SOURCES, canonicalShardFiles, canonicalShardPath, parseCanonicalShardName,
} from '../scripts/lib/canonical-shards.mjs';
import { loadAllCanonical } from '../scripts/relation/admission.mjs';
import { readCanonicalRecords } from '../scripts/validate/canonical-jsonl.mjs';
import { validateDatasetDirectory } from '../scripts/validate/dataset-integrity.mjs';
import { isLicensedSourceRecord } from '../scripts/validate/licensed-source.mjs';

const require = createRequire(import.meta.url);
const jsonl = (rows) => rows.map((row) => JSON.stringify(row)).join('\n') + '\n';
const record = (id, lemma, source) => ({
  id, record_type: 'entry', role: 'start', candidate_id: id, lemma, search_forms: [lemma],
  senses: [{ id: `${id}-s1`, pos: 'verb', gloss: `${lemma}의 뜻.` }], source,
});

async function canonical(t, files) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-canonical-shards-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  await mkdir(path.join(root, 'data/canonical'), { recursive: true });
  for (const [name, rows] of Object.entries(files)) await writeFile(path.join(root, 'data/canonical', name), jsonl(rows));
  return root;
}

test('the registry names stdict and opendict, and the schema allows exactly their source values', () => {
  assert.deepEqual(CANONICAL_DICTIONARIES.map((dictionary) => dictionary.prefix), ['stdict', 'opendict']);
  assert.deepEqual(require('../schema/canonical-record.schema.json').properties.source.enum, CANONICAL_SOURCES);
  assert.equal(isLicensedSourceRecord({ source: 'opendict' }), true);
  assert.equal(isLicensedSourceRecord({ source: 'krdict' }), false);
  assert.deepEqual(parseCanonicalShardName('opendict-0429.jsonl'), { name: 'opendict-0429.jsonl', prefix: 'opendict', number: 429, shard: '429' });
  assert.equal(parseCanonicalShardName('krdict-0431.jsonl'), null);
  assert.deepEqual(canonicalShardFiles(['opendict-0429.jsonl', 'stdict-0428.jsonl', 'notes.jsonl']).map((file) => file.shard), ['428', '429']);
});

test('an opendict shard is read in shard-number order and owns its Relation shard', async (t) => {
  const root = await canonical(t, {
    'stdict-0428.jsonl': [record('w536223', '가다', 'stdict')],
    'opendict-0429.jsonl': [record('w616531', '멍때리다', 'opendict')],
  });
  const directory = path.join(root, 'data/canonical');
  assert.equal(canonicalShardPath(root, '429'), path.join(directory, 'opendict-0429.jsonl'));
  assert.deepEqual((await loadAllCanonical(root)).map((row) => row.id), ['w536223', 'w616531']);
  assert.deepEqual([...(await loadShardSenseIds(directory))].map(([shard, ids]) => [shard, [...ids]]),
    [['428', ['w536223-s1']], ['429', ['w616531-s1']]]);
  const context = await readCanonicalRecords(directory, { useSharedContext: false });
  assert.deepEqual(context.records.map((info) => info.record.id), ['w536223', 'w616531']);
  assert.deepEqual([...buildShardSenseIdsFromCanonicalRecords(context.records).keys()], ['428', '429']);
  assert.equal((await validateDatasetDirectory(directory)).recordCount, 2);
});

test('a shard number used by two dictionaries is rejected', async (t) => {
  const root = await canonical(t, {
    'stdict-0429.jsonl': [record('w536224', '오다', 'stdict')],
    'opendict-0429.jsonl': [record('w616531', '멍때리다', 'opendict')],
  });
  const directory = path.join(root, 'data/canonical');
  const duplicate = /shard number 429 is used by both/u;
  await assert.rejects(() => readCanonicalRecords(directory, { useSharedContext: false }), duplicate);
  await assert.rejects(() => loadAllCanonical(root), duplicate);
  assert.throws(() => canonicalShardPath(root, '429'), duplicate);
  assert.throws(() => buildShardSenseIdsFromCanonicalRecords([
    { record: record('w1', '오다', 'stdict'), filePath: '/x/stdict-0429.jsonl' },
    { record: record('w2', '가다', 'opendict'), filePath: '/x/opendict-0429.jsonl' },
  ]), duplicate);
});

test('a record or Sense ID repeated in another dictionary\'s shard is rejected', async (t) => {
  const root = await canonical(t, {
    'stdict-0428.jsonl': [record('w616531', '가다', 'stdict')],
    'opendict-0429.jsonl': [record('w616531', '멍때리다', 'opendict')],
  });
  await assert.rejects(() => validateDatasetDirectory(path.join(root, 'data/canonical')), /duplicate record id w616531/u);
});
