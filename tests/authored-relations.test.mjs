import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { DatabaseSync } from 'node:sqlite';

import { buildDictionary } from '../scripts/build/dictionary.mjs';
import { extractLiteDictionary } from '../scripts/build/lite-dictionary.mjs';
import { serializeRelationJsonl } from '../scripts/relation/persisted-jsonl.mjs';
import {
  buildShardSenseIdsFromCanonicalRecords,
  loadApprovedRelationFiles,
  validateApprovedRelationRows,
} from '../scripts/build/authored-relations.mjs';
import { normalizeRecords } from '../scripts/normalize/canonical.mjs';
import { projectRelation } from '../src/domain/projection.js';
import { getMeaningRecord, getMeaningRelations } from '../src/runtime/sqlite-query.js';
import { PLAIN_LAYOUT } from '../src/runtime/dictionary-contract.js';
import { inspectRuntimeDictionary, validatePackagedDictionary } from '../src/runtime/dictionary-validation.js';

const record = (n, lemma, senses) => ({
  id: `w00${n}`, record_type: 'entry', role: 'start', candidate_id: `w00${n}`, lemma, search_forms: [lemma],
  senses: senses.map(([gloss, relations], index) => ({
    id: `w00${n}-s${index + 1}`, pos: 'noun', gloss, ...(relations ? { relations } : {}),
  })),
});
const RECORDS = [
  record(1, '가나', [['가나의 뜻.', [{ target: 'w002', target_sense: 'w002-s1', type: 'direct', note: '표준국어대사전 동의어' }]]]),
  record(2, '다라', [['다라의 뜻.']]),
  record(3, '마바', [['마바의 뜻.']]),
  record(4, '사아', [['사아의 첫째 뜻.'], ['사아의 둘째 뜻.']]),
  record(5, '자차', [['자차의 첫째 뜻.'], ['자차의 둘째 뜻.']]),
];
const idRow = (over = {}) => {
  const row = {
    source_record_id: 'w001', source_sense_id: 'w001-s1', target_record_id: 'w003', target_sense_id: 'w003-s1',
    type: 'near', relevance: 2, ...over,
  };
  return {
    ...row,
    reverse_type: Object.hasOwn(over, 'reverse_type') ? over.reverse_type : row.type,
    reverse_relevance: Object.hasOwn(over, 'reverse_relevance') ? over.reverse_relevance : row.relevance,
  };
};
const textRow = (over = {}) => ({ source_record_id: 'w001', source_sense_id: 'w001-s1', text: '새 말', type: 'scene', relevance: 4, ...over });
const relationJsonl = (rows) => serializeRelationJsonl(rows);

test('the product loader reads exact approved Relation filenames and ignores Stage 2 backups', async (t) => {
  const directory = await mkdtemp(path.join(tmpdir(), 'typewriter-relation-backup-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  await writeFile(path.join(directory, 'relation-001.jsonl'), relationJsonl([idRow()]));
  await writeFile(path.join(directory, 'relation-001-backup.jsonl'), '{historical backup is not JSON');
  await writeFile(path.join(directory, 'relation-001.jsonl.bak'), '{not a Relation input');

  const files = await loadApprovedRelationFiles(directory);
  assert.deepEqual(files.map((file) => file.shard), ['001']);
  assert.deepEqual(files[0].rows.map(({ row }) => row), [idRow()]);

  await writeFile(path.join(directory, 'relation-001.jsonl'), `${JSON.stringify(idRow())}\n`);
  await assert.rejects(loadApprovedRelationFiles(directory), /obsolete Relation JSONL field/u);
});

test('DB-free approved Relation validation reads all exact files against the Canonical index', async (t) => {
  const directory = await mkdtemp(path.join(tmpdir(), 'typewriter-relation-validation-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const canonical = path.join(directory, 'canonical');
  const relations = path.join(directory, 'relations');
  await mkdir(canonical);
  await mkdir(relations);
  const recordInfos = [];
  for (const [shard, records] of Object.entries(SHARDS)) {
    const filePath = path.join(canonical, `stdict-0${shard}.jsonl`);
    await writeFile(filePath, `${records.map((item) => JSON.stringify(item)).join('\n')}\n`);
    recordInfos.push(...records.map((record) => ({ record, filePath })));
  }

  const link = idRow({ target_record_id: 'w004', target_sense_id: 'w004-s1' });
  const text = textRow({ source_record_id: 'w004', source_sense_id: 'w004-s1', text: '겨울 장면' });
  const writeRelations = async (shard, rows) => writeFile(
    path.join(relations, `relation-${shard}.jsonl`),
    relationJsonl(rows),
  );
  await writeRelations('001', [link]);
  await writeRelations('002', [text]);
  await writeFile(path.join(relations, 'relation-001-backup.jsonl'), '{historical backup is not JSON');

  const canonicalModel = normalizeRecords(RECORDS);
  const shardSenseIds = buildShardSenseIdsFromCanonicalRecords(recordInfos);
  const validateSavedFiles = async () => validateApprovedRelationRows({
    files: await loadApprovedRelationFiles(relations),
    records: canonicalModel.records,
    shardSenseIds,
  });
  assert.deepEqual(await loadApprovedRelationFiles(relations).then((files) => files.map((file) => file.shard)), ['001', '002']);
  const accepted = await validateSavedFiles();
  assert.deepEqual({ fileCount: accepted.fileCount, rowCount: accepted.rowCount }, { fileCount: 2, rowCount: 2 });

  await writeRelations('001', [textRow({ source_record_id: 'missing', source_sense_id: 'missing-s1' })]);
  await assert.rejects(validateSavedFiles, /source_sense_id missing-s1 is not a sense of missing/u);

  await writeRelations('001', [idRow({ target_sense_id: 'missing-s1' })]);
  await assert.rejects(validateSavedFiles, /target_sense_id missing-s1 is not a sense/u);

  await writeRelations('001', [link]);
  await writeRelations('002', [textRow()]);
  await assert.rejects(validateSavedFiles, /source sense w001-s1 is outside this shard/u);

  await writeRelations('001', [link]);
  await writeRelations('002', [idRow({
    source_record_id: 'w004', source_sense_id: 'w004-s1',
    target_record_id: 'w001', target_sense_id: 'w001-s1',
    type: 'mood', reverse_type: 'mood',
  })]);
  await assert.rejects(validateSavedFiles, /duplicate or reverse-duplicate ID relation/u);

  await writeRelations('002', [textRow({
    source_record_id: 'w004', source_sense_id: 'w004-s1', type: 'direct',
  })]);
  await assert.rejects(validateSavedFiles, /type "direct" is not one of/u);

  await writeRelations('002', [textRow({
    source_record_id: 'w004', source_sense_id: 'w004-s1', relevance: 10,
  })]);
  await assert.rejects(validateSavedFiles, /relevance must be an integer 1\.\.9/u);
});

test('DB-free approved validation finds a reverse duplicate between non-adjacent shards', async (t) => {
  const directory = await mkdtemp(path.join(tmpdir(), 'typewriter-relation-cross-shard-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const relations = path.join(directory, 'relations');
  await mkdir(relations);
  const shards = { '001': RECORDS.slice(0, 2), '002': RECORDS.slice(2, 3), '003': RECORDS.slice(3) };
  const recordInfos = Object.entries(shards).flatMap(([shard, records]) => records.map((item) => ({ record: item, filePath: `stdict-0${shard}.jsonl` })));
  const write = (shard, rows) => writeFile(path.join(relations, `relation-${shard}.jsonl`), relationJsonl(rows));
  await write('001', [idRow({ target_record_id: 'w004', target_sense_id: 'w004-s1' })]);
  await write('002', [idRow({ source_record_id: 'w003', source_sense_id: 'w003-s1', target_record_id: 'w002', target_sense_id: 'w002-s1' })]);
  await write('003', [idRow({ source_record_id: 'w004', source_sense_id: 'w004-s1', target_record_id: 'w005', target_sense_id: 'w005-s1' })]);
  const validate = async () => validateApprovedRelationRows({
    files: await loadApprovedRelationFiles(relations),
    records: normalizeRecords(RECORDS).records,
    shardSenseIds: buildShardSenseIdsFromCanonicalRecords(recordInfos),
  });
  assert.equal((await validate()).rowCount, 3);

  await write('003', [idRow({ source_record_id: 'w004', source_sense_id: 'w004-s1', target_record_id: 'w001', target_sense_id: 'w001-s1', type: 'mood' })]);
  await assert.rejects(validate, (error) => {
    assert.equal(error.message, 'relation-003.jsonl: Relation Admission rows are invalid:\n'
      + '- relation:1: duplicate or reverse-duplicate ID relation w004-s1 <-> w001-s1 '
      + '(other shard Relation w001/w001-s1 -> w004/w004-s1 [near/2; ver:legacy; fm:[]; rfm:[]])');
    return true;
  });
});

// Shard 001 holds w001..w003 and shard 002 holds w004: a relation file may only name sources its own shard stores.
const SHARDS = { '001': RECORDS.slice(0, 3), '002': RECORDS.slice(3) };

// The Lite layout defaults to plain tables so the projection tests below read `meaning_relations` directly; the
// packed layouts are covered by the four-mode test at the end.
async function build(rows, { files = {}, shards = SHARDS, optimization = PLAIN_LAYOUT } = {}) {
  const directory = await mkdtemp(path.join(tmpdir(), 'typewriter-authored-'));
  const canonical = path.join(directory, 'canonical');
  const relations = path.join(directory, 'relations');
  await mkdir(canonical);
  await mkdir(relations);
  for (const [shard, records] of Object.entries(shards)) {
    await writeFile(path.join(canonical, `stdict-0${shard}.jsonl`), `${records.map((item) => JSON.stringify(item)).join('\n')}\n`);
  }
  const all = { ...(rows.length > 0 ? { '001': rows } : {}), ...files };
  const full = path.join(directory, 'dictionary.sqlite');
  try {
    for (const [shard, list] of Object.entries(all)) {
      await writeFile(path.join(relations, `relation-${shard}.jsonl`), relationJsonl(list));
    }
    await buildDictionary({ inputDirectory: canonical, outputPath: full, relationsDirectory: relations, allowDirty: true, recordMeanings: true });
    const lite = path.join(directory, 'lite.sqlite');
    await extractLiteDictionary({ fullPath: full, litePath: lite, optimization });
    return { directory, full, lite };
  } catch (error) {
    await rm(directory, { recursive: true, force: true });
    throw error;
  }
}

test('an authored ID relation projects the persisted type/tier in both directions; text-only stays plain text', async () => {
  const built = await build([idRow(), textRow()]);
  try {
    const lite = new DatabaseSync(built.lite, { readOnly: true });
    const rows = lite.prepare("SELECT source_meaning_id, target_meaning_id, type, relevance, origin, note FROM meaning_relations WHERE origin LIKE 'typewriter-authored%' ORDER BY source_meaning_id").all().map((row) => ({ ...row }));
    assert.deepEqual(rows, [
      { source_meaning_id: 'm001', target_meaning_id: 'm003', type: 'near', relevance: 2, origin: 'typewriter-authored', note: '' },
      { source_meaning_id: 'm003', target_meaning_id: 'm001', type: 'near', relevance: 2, origin: 'typewriter-authored-reverse', note: '' },
    ]);
    assert.deepEqual(lite.prepare('SELECT source_meaning_id, text, type, relevance FROM meaning_text_relations').all().map((row) => ({ ...row })), [
      { source_meaning_id: 'm001', text: '새 말', type: 'scene', relevance: 4 },
    ]);
    // STDICT direct (and its derived reverse) are untouched.
    assert.equal(lite.prepare("SELECT COUNT(*) AS c FROM meaning_relations WHERE type = 'direct'").get().c, 2);

    // Forward and reverse use the same runtime query path; text-only is listed without a target and has no reverse.
    const forward = getMeaningRecord(lite, 'w001').senses[0].relations;
    const reverse = getMeaningRecord(lite, 'w003').senses[0].relations;
    assert.ok(forward.some((r) => r.target === 'w003' && r.type === 'near' && r.relevance === 2));
    assert.ok(reverse.some((r) => r.target === 'w001' && r.type === 'near' && r.relevance === 2));
    const text = forward.find((r) => r.target === null);
    assert.equal(text.target_lemma, '새 말');
    assert.equal(projectRelation(text, 'm001', text.position).action, null);
    assert.equal(projectRelation(forward.find((r) => r.target === 'w003'), 'm001', 0).action.targetRecordId, 'w003');
    assert.equal(getMeaningRecord(lite, 'w002').senses[0].relations.some((r) => r.target_lemma === '새 말'), false);
    assert.doesNotThrow(() => validatePackagedDictionary(lite, { expectedSourceRevision: undefined }));
    lite.close();

    const full = new DatabaseSync(built.full, { readOnly: true });
    assert.equal(full.prepare('SELECT COUNT(*) AS c FROM meaning_relation_authored_sources').get().c, 2);
    full.close();
  } finally {
    await rm(built.directory, { recursive: true, force: true });
  }
});

test('#13998 a hidden search direction is not projected; the other direction builds and validates', async () => {
  for (const [hidden, expected] of [
    ['f', { source_meaning_id: 'm003', target_meaning_id: 'm001', origin: 'typewriter-authored-reverse' }],
    ['r', { source_meaning_id: 'm001', target_meaning_id: 'm003', origin: 'typewriter-authored' }],
  ]) {
    const built = await build([idRow({ hidden })]);
    try {
      const lite = new DatabaseSync(built.lite, { readOnly: true });
      const rows = lite.prepare("SELECT source_meaning_id, target_meaning_id, origin FROM meaning_relations WHERE origin LIKE 'typewriter-authored%'").all().map((row) => ({ ...row }));
      assert.deepEqual(rows, [expected]);
      assert.doesNotThrow(() => validatePackagedDictionary(lite, { expectedSourceRevision: undefined }));
      lite.close();
    } finally {
      await rm(built.directory, { recursive: true, force: true });
    }
  }
});

test('the same approved Relations reproduce the same relation rows', async () => {
  const rows = [textRow(), idRow()];
  const files = { '002': [idRow({ source_sense_id: 'w004-s2', source_record_id: 'w004', target_record_id: 'w002', target_sense_id: 'w002-s1', type: 'sensory', relevance: 3 })] };
  const dump = async () => {
    const built = await build(rows, { files });
    try {
      const db = new DatabaseSync(built.lite, { readOnly: true });
      const value = JSON.stringify([
        db.prepare('SELECT * FROM meaning_relations ORDER BY source_meaning_id, position').all(),
        db.prepare('SELECT * FROM meaning_text_relations ORDER BY source_meaning_id, position').all(),
      ]);
      db.close();
      return value;
    } finally {
      await rm(built.directory, { recursive: true, force: true });
    }
  };
  assert.equal(await dump(), await dump());
});

test('#8784 Polish `by:"p"` Relations load and build exactly like the same unmarked Relations', async () => {
  const dump = async (rows) => {
    const built = await build(rows);
    try {
      const db = new DatabaseSync(built.lite, { readOnly: true });
      const value = JSON.stringify([
        db.prepare('SELECT * FROM meaning_relations ORDER BY source_meaning_id, position').all(),
        db.prepare('SELECT * FROM meaning_text_relations ORDER BY source_meaning_id, position').all(),
      ]);
      db.close();
      return value;
    } finally {
      await rm(built.directory, { recursive: true, force: true });
    }
  };
  assert.equal(await dump([idRow({ polish: true }), textRow({ polish: true })]), await dump([idRow(), textRow()]));
});

test('a second sense of the same meaning reaching the same pair/type keeps the best tier once', async () => {
  const built = await build([idRow({ relevance: 5 })], { files: { '002': [
    idRow({ source_record_id: 'w004', source_sense_id: 'w004-s1', target_record_id: 'w003', target_sense_id: 'w003-s1', relevance: 2 }),
    idRow({ source_record_id: 'w004', source_sense_id: 'w004-s2', target_record_id: 'w003', target_sense_id: 'w003-s1', relevance: 1 }),
  ] } });
  try {
    const db = new DatabaseSync(built.lite, { readOnly: true });
    const rows = db.prepare("SELECT relevance FROM meaning_relations WHERE source_meaning_id = 'm004' AND origin = 'typewriter-authored'").all();
    assert.deepEqual(rows.map((row) => row.relevance), [1]);
    db.close();
  } finally {
    await rm(built.directory, { recursive: true, force: true });
  }
});

test('invalid approved Relations fail the build (no row is silently dropped)', async () => {
  const cases = [
    [[idRow({ type: 'direct' })], /type "direct"/],
    [[idRow({ type: 'antonym' })], /type "antonym"/],
    [[idRow({ relevance: 10 })], /relevance/],
    [[idRow({ reverse_relevance: 0 })], /legacy reverse judgments/],
    [[idRow({ target_sense_id: 'w999-s1' })], /not a sense/],
    [[idRow({ target_record_id: 'w004', target_sense_id: 'w003-s1' })], /not a sense of w004/],
    [[{ ...textRow(), reverse_type: 'near', reverse_relevance: 3 }], /exactly/],
    [[textRow(), textRow()], /duplicate text/],
    [[idRow(), idRow({ source_record_id: 'w003', source_sense_id: 'w003-s1', target_record_id: 'w001', target_sense_id: 'w001-s1' })], /reverse-duplicate/],
    [[idRow({ target_record_id: 'w002', target_sense_id: 'w002-s1', type: 'near' })], null],
  ];
  for (const [rows, pattern] of cases) {
    if (pattern === null) {
      // near is a different type than the STDICT direct for the same pair: allowed.
      const built = await build(rows);
      await rm(built.directory, { recursive: true, force: true });
      continue;
    }
    await assert.rejects(() => build(rows), pattern, JSON.stringify(rows));
  }
  // A file owns only the sources its Canonical shard stores, whichever way the wrong file is reached.
  await assert.rejects(() => build([], { files: { '002': [idRow()] } }), /outside this shard/);
  await assert.rejects(() => build([idRow({ source_record_id: 'w004', source_sense_id: 'w004-s1', target_record_id: 'w003', target_sense_id: 'w003-s1' })]), /outside this shard/);
  await assert.rejects(() => build([textRow({ source_record_id: 'w004', source_sense_id: 'w004-s1' })]), /outside this shard/);
  await assert.rejects(() => build([idRow()], { files: { '009': [textRow()] } }), /no Canonical shard/);
});

test('the same text reached with different types by senses of one meaning keeps each type', async () => {
  const built = await build([], { files: { '002': [
    textRow({ source_record_id: 'w004', source_sense_id: 'w004-s1', text: '공통 말', type: 'near', relevance: 3 }),
    textRow({ source_record_id: 'w004', source_sense_id: 'w004-s2', text: '공통 말', type: 'scene', relevance: 5 }),
    textRow({ source_record_id: 'w004', source_sense_id: 'w004-s2', text: '다른 말', type: 'mood', relevance: 4 }),
  ] } });
  try {
    const db = new DatabaseSync(built.lite, { readOnly: true });
    assert.deepEqual(
      db.prepare("SELECT text, type, relevance FROM meaning_text_relations WHERE source_meaning_id = 'm004' ORDER BY text, type").all().map((row) => ({ ...row })),
      [{ text: '공통 말', type: 'near', relevance: 3 }, { text: '공통 말', type: 'scene', relevance: 5 }, { text: '다른 말', type: 'mood', relevance: 4 }],
    );
    const groups = getMeaningRecord(db, 'w004').senses[0].relations.filter((r) => r.target === null).map((r) => r.type).sort();
    assert.deepEqual(groups, ['mood', 'near', 'scene']);
    db.close();
  } finally {
    await rm(built.directory, { recursive: true, force: true });
  }
});

test('independent approved rows in opposite directions between different senses of the same two meanings build and keep every contributor', async () => {
  // Row 1 (w004-s1 -> w005-s1) and row 2 (w005-s2 -> w004-s2) reach the same two meanings from opposite sides.
  const built = await build([], { files: { '002': [
    { source_record_id: 'w004', source_sense_id: 'w004-s1', target_record_id: 'w005', target_sense_id: 'w005-s1', type: 'near', relevance: 1, reverse_type: 'near', reverse_relevance: 1 },
    { source_record_id: 'w005', source_sense_id: 'w005-s2', target_record_id: 'w004', target_sense_id: 'w004-s2', type: 'mood', relevance: 1, reverse_type: 'mood', reverse_relevance: 1 },
  ] } });
  try {
    const lite = new DatabaseSync(built.lite, { readOnly: true });
    assert.deepEqual(
      lite.prepare("SELECT source_meaning_id, target_meaning_id, type, relevance, origin FROM meaning_relations WHERE origin LIKE 'typewriter-authored%' ORDER BY source_meaning_id").all().map((row) => ({ ...row })),
      [
        { source_meaning_id: 'm004', target_meaning_id: 'm005', type: 'near', relevance: 1, origin: 'typewriter-authored' },
        { source_meaning_id: 'm004', target_meaning_id: 'm005', type: 'mood', relevance: 1, origin: 'typewriter-authored-reverse' },
        { source_meaning_id: 'm005', target_meaning_id: 'm004', type: 'near', relevance: 1, origin: 'typewriter-authored-reverse' },
        { source_meaning_id: 'm005', target_meaning_id: 'm004', type: 'mood', relevance: 1, origin: 'typewriter-authored' },
      ],
    );
    assert.ok(getMeaningRecord(lite, 'w004').senses[0].relations.some((r) => r.target === 'w005' && r.type === 'near'));
    assert.ok(getMeaningRecord(lite, 'w005').senses[0].relations.some((r) => r.target === 'w004' && r.type === 'mood'));
    lite.close();
    const full = new DatabaseSync(built.full, { readOnly: true });
    // The lower-tier contributor of each shown row stays traceable.
    assert.deepEqual(
      full.prepare('SELECT source_meaning_id, position, source_sense_id, target_sense_id, line FROM meaning_relation_authored_sources ORDER BY source_meaning_id, position').all().map((row) => ({ ...row })),
      [
        { source_meaning_id: 'm004', position: 0, source_sense_id: 'w004-s1', target_sense_id: 'w005-s1', line: 1 },
        { source_meaning_id: 'm004', position: 0, source_sense_id: 'w005-s2', target_sense_id: 'w004-s2', line: 2 },
        { source_meaning_id: 'm005', position: 0, source_sense_id: 'w004-s1', target_sense_id: 'w005-s1', line: 1 },
        { source_meaning_id: 'm005', position: 0, source_sense_id: 'w005-s2', target_sense_id: 'w004-s2', line: 2 },
      ],
    );
    full.close();
  } finally {
    await rm(built.directory, { recursive: true, force: true });
  }
});

// Issue #4761: every combination of the two independent Lite flags returns exactly what Full returns, in the same order,
// with STDICT and packed authored relations interleaved by position and text relations appended after the links.
test('all four Lite layouts return the Full output for links, interleaved positions and text relations', async () => {
  const rows = [
    idRow(),
    idRow({ target_record_id: 'w005', target_sense_id: 'w005-s2', type: 'mood', relevance: 7 }),
    textRow(), textRow({ text: '공통 말', type: 'mood', relevance: 9 }),
  ];
  const files = { '002': [
    idRow({ source_record_id: 'w004', source_sense_id: 'w004-s1', target_record_id: 'w003', target_sense_id: 'w003-s1', type: 'sensory', relevance: 3 }),
    textRow({ source_record_id: 'w004', source_sense_id: 'w004-s1', text: '공통 말', type: 'near', relevance: 2 }),
    textRow({ source_record_id: 'w004', source_sense_id: 'w004-s2', text: '공통 말', type: 'scene', relevance: 5 }),
  ] };
  for (const idCompression of [false, true]) {
    for (const textCompression of [false, true]) {
      const optimization = { idCompression, textCompression };
      const built = await build(rows, { files, optimization });
      try {
        const full = new DatabaseSync(built.full, { readOnly: true });
        const lite = new DatabaseSync(built.lite, { readOnly: true });
        try {
          const { layout } = inspectRuntimeDictionary(lite);
          assert.deepEqual({ ...layout }, optimization);
          assert.doesNotThrow(() => validatePackagedDictionary(lite));
          let links = 0;
          let texts = 0;
          for (const { id } of full.prepare('SELECT id FROM records ORDER BY id').all()) {
            const expected = getMeaningRecord(full, id);
            assert.deepEqual(getMeaningRecord(lite, id, layout), expected, `${JSON.stringify(optimization)} ${id}`);
            for (const sense of expected.senses) {
              assert.deepEqual(getMeaningRelations(lite, sense.id, layout), getMeaningRelations(full, sense.id), `${JSON.stringify(optimization)} ${sense.id}`);
              links += sense.relations.filter((relation) => relation.target !== null).length;
              texts += sense.relations.filter((relation) => relation.target === null).length;
              for (const relation of sense.relations) {
                if (relation.target === null) continue;
                assert.equal(typeof relation.target_gloss, 'string');
                relation.target_gloss = null;
              }
            }
            // List reads differ only in the related words' glosses, even with mixed plain and packed links.
            assert.deepEqual(getMeaningRecord(lite, id, layout, { omitTargetGloss: true }), expected);
          }
          assert.ok(links >= 7 && texts === 4, `${JSON.stringify(optimization)} saw ${links} links and ${texts} texts`);
        } finally {
          lite.close();
          full.close();
        }
      } finally {
        await rm(built.directory, { recursive: true, force: true });
      }
    }
  }
});
