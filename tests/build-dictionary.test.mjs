import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { DatabaseSync } from 'node:sqlite';

import { BuildError, buildDictionary } from '../scripts/build/dictionary.mjs';
import { extractLiteDictionary } from '../scripts/build/lite-dictionary.mjs';
import { createDictionaryProgress } from '../scripts/build/dictionary-progress.mjs';
import { PLAIN_LAYOUT, SQLITE_SCHEMA_VERSION } from '../src/runtime/dictionary-contract.js';
import {
  findRecordsByExactTerm,
  findRecordsBySearchTerm,
  getMetadata,
  getMeaningRecord,
} from '../scripts/build/query.mjs';

const REPOSITORY_DIRECTORY = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  '..',
);
const PILOT_DIRECTORY = path.join(
  REPOSITORY_DIRECTORY,
  'tests/fixtures/canonical-sample',
);

async function createOutputDirectory() {
  return mkdtemp(path.join(tmpdir(), 'typewriter-build-'));
}

function countRows(database, table) {
  return database.prepare(`SELECT COUNT(*) AS count FROM ${table}`).get().count;
}

test('builds a read-only SQLite dictionary with representative lookups', async () => {
  const outputDirectory = await createOutputDirectory();
  const outputPath = path.join(outputDirectory, 'dictionary.sqlite');

  try {
    const events = [];
    const summary = await buildDictionary({
      onProgress: (event) => { events.push(event); throw new Error('logging failure'); },
      inputDirectory: PILOT_DIRECTORY,
      outputPath,
      allowDirty: true,
    });

    // A fixture without approved Relations or a meaning layer reports no relation sub-stage.
    assert.deepEqual(events.filter(({ type }) => type === 'start' || type === 'complete').map(({ type }) => type), ['start', 'complete', 'start', 'complete', 'start', 'complete', 'start', 'complete']);
    assert.deepEqual(events.find(({ type }) => type === 'count'), { type: 'count', stage: 'Full SQLite records', count: 6, total: 6 });
    // Every insert phase after the records reports a final count, then the commit is announced before the stage completes.
    const writeEnd = events.findIndex(({ type, stage }) => type === 'complete' && stage === 'Full SQLite writing');
    assert.deepEqual(events[writeEnd - 1], { type: 'count', stage: 'Full SQLite commit', count: undefined, total: undefined });
    assert.ok(events.some(({ stage, count, total }) => stage === 'Full SQLite STDICT relations' && count === 3 && total === 3));
    assert.equal(summary.outputPath, outputPath);
    assert.equal(summary.metadata.database_kind, 'full');
    assert.equal(existsSync(`${outputPath}.staging`), false);
    assert.equal(summary.recordCount, 6);
    assert.equal(summary.searchFormCount, 7);
    assert.equal(summary.senseCount, 7);
    assert.equal(summary.relationCount, 3);
    assert.match(summary.metadata.canonical_revision, /^[0-9a-f]{64}$/);
    assert.equal(summary.metadata.schema_version, SQLITE_SCHEMA_VERSION);
    assert.equal(summary.metadata.normalization_version, '1');
    assert.equal(summary.metadata.generated_surface_form_count, String(summary.generatedSurfaceFormCount));

    // The Full database keeps the STDICT source senses/relations/provenance next to the product tables.
    const full = new DatabaseSync(outputPath, { readOnly: true });
    try {
      assert.equal(countRows(full, 'senses'), 7);
      assert.equal(countRows(full, 'relations'), 3);
      assert.deepEqual(
        full.prepare("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").all().map(({ name }) => name),
        [
          'generated_surface_forms', 'meaning_members', 'meaning_relation_authored_sources',
          'meaning_relation_gloss_sources', 'meaning_relation_reverse_sources', 'meaning_relation_sources',
          'meaning_relations', 'meaning_text_relations', 'meanings', 'metadata', 'records', 'relations', 'search_forms', 'sense_adjudications', 'senses',
        ],
      );
      const relation = full.prepare(
        "SELECT target_record_id, target_sense_id, type, note FROM relations WHERE source_sense_id = 'w001-s1'",
      ).get();
      assert.equal(relation.target_record_id, 'r001');
      assert.equal(relation.target_sense_id, 'r001-s1');
      assert.equal(relation.type, 'direct');
      assert.match(relation.note, /바꿔 쓸/);
    } finally {
      full.close();
    }

    // The Lite product database is extracted from the verified Full database and ships no source layer.
    const litePath = path.join(outputDirectory, 'lite.sqlite');
    const liteEvents = [];
    await extractLiteDictionary({
      fullPath: outputPath,
      litePath,
      optimization: PLAIN_LAYOUT,
      verifyInput: false,
      onProgress: (event) => { liteEvents.push(event); throw new Error('logging failure'); },
    });
    // The skipped input verification adds no steps; comparison counts end at the real row count.
    assert.deepEqual(liteEvents.filter(({ type }) => type === 'step').map(({ step }) => step), ['table copy', 'Lite verification', 'VACUUM']);
    assert.ok(liteEvents.some(({ stage, count, total }) => stage === 'Lite comparison records (Full)' && count === 6 && total === 6));
    const database = new DatabaseSync(litePath, { readOnly: true });
    try {
      assert.equal(countRows(database, 'records'), 6);
      assert.equal(countRows(database, 'search_forms'), 7);
      assert.deepEqual(
        database.prepare("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").all().map(({ name }) => name),
        [
          'generated_surface_forms', 'meaning_members', 'meaning_relations', 'meaning_text_relations', 'meanings',
          'metadata', 'records', 'search_forms', 'sense_adjudications',
        ],
      );
      assert.equal(countRows(database, 'generated_surface_forms'), summary.generatedSurfaceFormCount);
      assert.deepEqual(getMetadata(database), { ...summary.metadata, database_kind: 'lite', lite_id_compression: 'false', lite_text_compression: 'false' });

      assert.deepEqual(findRecordsByExactTerm(database, '기쁨'), [
        {
          id: 'w001',
          record_type: 'entry',
          role: 'start',
          candidate_id: 'w001',
          lemma: '기쁨',
        },
      ]);
      assert.deepEqual(
        findRecordsByExactTerm(database, '마음이 놓이다').map(({ id, lemma }) => ({
          id,
          lemma,
        })),
        [{ id: 'w003', lemma: '마음이 놓이다' }],
      );
      assert.deepEqual(findRecordsByExactTerm(database, '환희'), []);
      assert.equal(getMeaningRecord(database, 'w999'), null);

      const expression = getMeaningRecord(database, 'w003');
      assert.equal(expression.record_type, 'expression');
      assert.equal(expression.role, 'start');
      assert.equal(expression.view, 'meaning');

      const reference = getMeaningRecord(database, 'r001');
      assert.equal(reference.role, 'reference-only');
      assert.equal(reference.candidate_id, null);

      const indexes = database
        .prepare("SELECT name FROM sqlite_master WHERE type = 'index' ORDER BY name")
        .all()
        .map(({ name }) => name);
      assert.deepEqual(indexes.filter((name) => name.startsWith('idx_')), [
        'idx_generated_surface_forms_form',
        'idx_meaning_members_record',
        'idx_meaning_relations_target',
        'idx_meanings_lemma',
        'idx_meanings_record',
        'idx_records_lemma',
        'idx_search_forms_form',
        'idx_sense_adjudications_record',
      ]);
      assert.deepEqual(database.prepare('PRAGMA foreign_key_check').all(), []);

      assert.throws(
        () =>
          database.exec(
            "INSERT INTO records (id, record_type, role, lemma) VALUES ('w999', 'entry', 'start', '쓰기 금지')",
          ),
        /readonly|read-only/i,
      );
    } finally {
      database.close();
    }

    const reopened = new DatabaseSync(outputPath, { readOnly: true });
    try {
      assert.equal(countRows(reopened, 'records'), 6);
      assert.equal(getMeaningRecord(reopened, 'w999'), null);
    } finally {
      reopened.close();
    }
  } finally {
    await rm(outputDirectory, { recursive: true, force: true });
  }
});

test('preserves adverb POS in the canonical-to-SQLite build', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-adverb-build-'));
  const canonicalDirectory = path.join(temporaryDirectory, 'canonical');
  const outputPath = path.join(temporaryDirectory, 'dictionary.sqlite');
  await mkdir(canonicalDirectory);
  await writeFile(path.join(canonicalDirectory, 'adverb.jsonl'), `${JSON.stringify({
    id: 'w990',
    record_type: 'entry',
    role: 'start',
    candidate_id: 'w990',
    lemma: '불현듯',
    search_forms: ['불현듯'],
    senses: [{ id: 'w990-s1', pos: 'adverb', gloss: '생각이 뜻밖의 순간에 갑자기 떠오르는 모양.' }],
  })}\n`);

  try {
    await buildDictionary({
      inputDirectory: canonicalDirectory,
      outputPath,
      allowDirty: true,
      repositoryDirectory: REPOSITORY_DIRECTORY,
    });
    const database = new DatabaseSync(outputPath, { readOnly: true });
    try {
      assert.equal(database.prepare('SELECT pos FROM senses WHERE id = ?').get('w990-s1').pos, 'adverb');
    } finally {
      database.close();
    }
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('rebuilds from an empty output and protects canonical input', async () => {
  const outputDirectory = await createOutputDirectory();
  const outputPath = path.join(outputDirectory, 'dictionary.sqlite');
  const canonicalPath = path.join(PILOT_DIRECTORY, 'sample.jsonl');

  try {
    const before = await readFile(canonicalPath);
    await buildDictionary({
      inputDirectory: PILOT_DIRECTORY,
      outputPath,
      allowDirty: true,
    });

    const staleDatabase = new DatabaseSync(outputPath);
    staleDatabase.exec('CREATE TABLE stale_build_state (value TEXT NOT NULL);');
    staleDatabase.close();

    await buildDictionary({
      inputDirectory: PILOT_DIRECTORY,
      outputPath,
      allowDirty: true,
    });
    assert.deepEqual(await readFile(canonicalPath), before);

    const freshDatabase = new DatabaseSync(outputPath, { readOnly: true });
    try {
      assert.equal(
        freshDatabase
          .prepare(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'stale_build_state'",
          )
          .get(),
        undefined,
      );
      assert.equal(countRows(freshDatabase, 'records'), 6);
    } finally {
      freshDatabase.close();
    }

    await assert.rejects(
      buildDictionary({
        inputDirectory: PILOT_DIRECTORY,
        outputPath: path.join(PILOT_DIRECTORY, 'not-generated.sqlite'),
        allowDirty: true,
      }),
      (error) => {
        assert.ok(error instanceof BuildError);
        assert.equal(error.code, 'OUTPUT_INSIDE_CANONICAL');
        return true;
      },
    );
  } finally {
    await rm(outputDirectory, { recursive: true, force: true });
  }
});

test('builds the canonical-only meaning layer and projected meaning relations with provenance', async () => {
  const outputDirectory = await createOutputDirectory();
  const outputPath = path.join(outputDirectory, 'dictionary.sqlite');

  try {
    // The fixture's reference-only record uses an r-prefixed id; the meaning layer needs canonical w-ids.
    const canonicalDirectory = path.join(outputDirectory, 'canonical');
    await mkdir(canonicalDirectory);
    for (const name of (await readdir(PILOT_DIRECTORY)).filter((item) => item.endsWith('.jsonl'))) {
      const text = (await readFile(path.join(PILOT_DIRECTORY, name), 'utf8')).replaceAll('r001', 'w006');
      await writeFile(path.join(canonicalDirectory, name), text);
    }
    const summary = await buildDictionary({
      inputDirectory: canonicalDirectory,
      outputPath,
      allowDirty: true,
      recordMeanings: true,
    });
    assert.equal(summary.meaningCount, 6);
    // 3 original direct/antonym projections plus the derived reverse of each verified direct (Issue #797).
    assert.equal(summary.meaningRelationCount, 4);
    assert.equal(summary.metadata.meaning_relation_count, '4');
    assert.equal(summary.metadata.meaning_projection_source_relation_count, '3');

    const litePath = path.join(path.dirname(outputPath), 'lite.sqlite');
    await extractLiteDictionary({ fullPath: outputPath, litePath, optimization: PLAIN_LAYOUT });
    const database = new DatabaseSync(litePath, { readOnly: true });
    try {
      assert.equal(countRows(database, 'meanings'), 6);
      assert.equal(countRows(database, 'meaning_members'), 7);
      assert.equal(countRows(database, 'meaning_relations'), 4);
      assert.deepEqual(
        database.prepare("SELECT name FROM sqlite_master WHERE name IN ('senses', 'relations', 'meaning_relation_sources', 'meaning_relation_gloss_sources', 'meaning_relation_reverse_sources')").all(),
        [],
      );
      assert.deepEqual(
        database.prepare('SELECT id FROM meanings ORDER BY id').all().map((row) => ({ ...row })).slice(0, 1),
        [{ id: 'm001' }],
      );
      assert.deepEqual(database.prepare("SELECT sense_id, record_id FROM meaning_members WHERE meaning_id = 'm001'").all().map((row) => ({ ...row })),
        [{ sense_id: 'w001-s1', record_id: 'w001' }]);
      const { getMeaningRelations, getMeaningsByLemma } = await import('../src/runtime/sqlite-query.js');
      assert.deepEqual(getMeaningsByLemma(database, '기쁨').map((m) => [m.id, m.sense_ids]), [['m001', ['w001-s1']]]);
      const relations = getMeaningRelations(database, 'm001');
      assert.ok(relations.length > 0);
      for (const relation of relations) {
        assert.ok(['stdict-sense-projection', 'direct-reverse-projection', 'stdict-gloss-reference'].includes(relation.origin), relation.origin);
        assert.equal(relation.sources, undefined);
      }
      // The only ordering metadata is the source homograph number; the record owner is derived from the ID.
      const stored = database.prepare('SELECT id, record_id, homograph_no FROM meanings').all().map((row) => ({ ...row }));
      assert.ok(stored.every(({ id, record_id: recordId }) => recordId === `w${id.slice(1).split('_')[0]}`));
      assert.ok(stored.every(({ homograph_no: no }) => no === null || (Number.isInteger(no) && no >= 1 && no <= 99)));
      assert.deepEqual(database.prepare('PRAGMA foreign_key_check').all(), []);
    } finally {
      database.close();
    }
  } finally {
    await rm(outputDirectory, { recursive: true, force: true });
  }
});


test('dictionary progress uses one updating TTY line and concise non-TTY output', () => {
  for (const isTTY of [false, true]) {
    let output = '';
    const progress = createDictionaryProgress({ isTTY, write: (text) => { output += text; } });
    progress({ type: 'start', stage: 'Full SQLite writing' });
    progress({ type: 'count', stage: 'Full SQLite records', count: 5000, total: 6000 });
    progress({ type: 'count', stage: 'Full SQLite records', count: 6000, total: 6000 });
    progress({ type: 'count', stage: 'Full SQLite meaning relations', count: 3, total: 10 });
    progress({ type: 'count', stage: 'Full SQLite authored sources', count: 7 });
    progress({ type: 'count', stage: 'Full SQLite commit' });
    progress({ type: 'complete', stage: 'Full SQLite writing', elapsedMs: 1000 });
    progress({ type: 'start', stage: 'Lite extraction' });
    progress({ type: 'step', step: 'table copy', index: 1, total: 4 });
    progress.fail();
    assert.match(output, /completed \(1\.0s; Full SQLite records: 6000 \/ 6000\)/);
    assert.match(output, /Lite extraction: failed \(/);
    assert.equal(output.includes('started'), false);
    assert.equal(output.includes('table copy (1 / 4)'), isTTY);
    assert.equal(output.includes('meaning relations: 3 / 10'), isTTY);
    assert.equal(output.includes('authored sources: 7'), isTTY);
    assert.equal(output.includes('commit: in progress'), isTTY);
    assert.equal(output.includes('5000 / 6000'), isTTY);
    assert.equal(/[\r\x1b]/.test(output), isTTY);
    if (!isTTY) assert.equal(output.trim().split('\n').length, 2);
  }
});
