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
  CANONICAL_DICTIONARIES, CANONICAL_SOURCES, assertRegisteredCanonicalShard, canonicalShardFiles, canonicalShardPath,
  canonicalShardPathResolver, parseCanonicalShardName,
} from '../scripts/lib/canonical-shards.mjs';
import { assertShard, loadAllCanonical, loadShard } from '../scripts/relation/admission.mjs';
import { run as d1 } from '../scripts/relation/d1-cli.mjs';
import { relink } from '../scripts/relation/relink-cli.mjs';
import { run as verifyRelations } from '../scripts/relation/verify-cli.mjs';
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

// PR #13356 review: Relation integrity tools take every shard that has a registered Canonical file, while the War Room
// S/D line keeps its 001..428 range.
test('verify-cli and relink-cli take a registered opendict shard; the S/D line still stops at 428', async (t) => {
  const root = await canonical(t, {
    'stdict-0428.jsonl': [record('w536223', '가다', 'stdict')],
    'opendict-0429.jsonl': [record('w616531', '멍때리다', 'opendict')],
  });
  await mkdir(path.join(root, 'data/relations'), { recursive: true });
  await writeFile(path.join(root, 'data/relations/relation-429.jsonl'), '');
  const quiet = async (action) => {
    const log = console.log;
    console.log = () => {};
    try { return await action(); } finally { console.log = log; }
  };

  assert.equal(assertRegisteredCanonicalShard(root, '429'), '429');
  assert.throws(() => assertRegisteredCanonicalShard(root, '430'), /shard 430 has no registered Canonical shard file/u);
  assert.throws(() => assertRegisteredCanonicalShard(root, '1'), /shard must be SSS/u);
  const resolve = canonicalShardPathResolver(root);
  for (const shard of ['428', '429', '430']) assert.equal(resolve(shard), canonicalShardPath(root, shard));

  assert.deepEqual(await quiet(() => verifyRelations(['--shard', '429', '--json'], { root })),
    { version: 1, ok: true, scope: 'relation-integrity', shard: '429', counts: { relations: 0, drops: 0 } });
  await assert.rejects(quiet(() => verifyRelations(['--shard', '430', '--json'], { root })), /shard 430 has no registered Canonical shard file/u);

  // relink passes the shard check for 429 and stops at its own Stage 1 input requirement; 430 has no Canonical file.
  await assert.rejects(relink({ shard: '429', corrections: [] }, { root, dryRun: true }), /shard 429 Stage 1 inputs are incomplete/u);
  await assert.rejects(relink({ shard: '430', corrections: [] }, { root, dryRun: true }), /shard 430 has no registered Canonical shard file/u);

  assert.throws(() => assertShard('429'), /shard must be 001\.\.428/u);
  await assert.rejects(loadShard('429', root, { candidates: false }), /shard must be 001\.\.428/u);
  await assert.rejects(quiet(() => d1(['prepare', '--shard', '429'], { root })), /shard must be 001\.\.428/u);
});
