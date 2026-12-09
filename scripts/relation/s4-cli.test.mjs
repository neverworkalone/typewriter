import assert from 'node:assert/strict';
import { cp, mkdir, mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import { spawnSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { AdmissionVerifyError } from './admission.mjs';
import { parseRelationJsonl, serializeDropJsonl, serializeRelationJsonl } from './persisted-jsonl.mjs';
import { RefineInputError } from './refine/core.mjs';
import { run } from './s4-cli.mjs';
import { run as verifyRelations } from './verify-cli.mjs';

const jsonl = (rows) => rows.map((row) => JSON.stringify(row)).join('\n') + (rows.length ? '\n' : '');
const quiet = async (callback) => {
  const write = process.stdout.write;
  const log = console.log;
  process.stdout.write = () => true;
  console.log = () => {};
  try { return await callback(); } finally { process.stdout.write = write; console.log = log; }
};
const git = (root, ...args) => {
  const result = spawnSync('git', args, { cwd: root, encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr || result.stdout);
  return result.stdout.trim();
};
const sense = (id, pos, gloss) => ({ id, pos, gloss });
const filler = (prefix, from, count) => Array.from({ length: count }, (_, index) => {
  const id = `w${prefix}${String(from + index).padStart(4, '0')}`;
  return { id, lemma: `표제${id}`, search_forms: [`표제${id}`], senses: [sense(`${id}-s1`, 'noun', `뜻:${id}.`)] };
});
const idRow = (source, target, type, relevance, extra = {}) => ({
  source_record_id: source.split('-')[0], source_sense_id: source, target_record_id: target.split('-')[0], target_sense_id: target,
  type, relevance, reverse_type: type, reverse_relevance: relevance, ...extra,
});

// Shard 001: 고요 (two Senses), 물결, 흐르다, an idiom 물 뿌린 듯이 and 쓸쓸하다 with no Relation; shard 002: 별빛, 반짝이다.
const FAR = 'w10990-s1';   // a shard 001 filler in a later chunk, linked from 고요 s1
const EXCLUDED = 'w10994-s1';
const selection = (id) => id === 'w5-s1' ? 's' : id === EXCLUDED ? 'e' : 'p';
const RELATIONS_001 = [
  idRow('w1-s1', 'w3-s1', 'scene', 4, { candidate_assignment_version: 1, candidate_forms: ['물결'], reverse_candidate_forms: [] }),
  idRow('w1-s1', 'w2000-s1', 'mood', 3, { candidate_assignment_version: 1, candidate_forms: ['별빛'], reverse_candidate_forms: ['고요'] }),
  idRow('w1-s1', FAR, 'near', 5, { polish: true }),
  idRow('w4-s1', 'w5-s1', 'action', 5, { polish: true }),
  { source_record_id: 'w5', source_sense_id: 'w5-s1', text: '옛말', type: 'association', relevance: 6, polish: true },
];
const RELATIONS_002 = [idRow('w2001-s1', 'w1-s2', 'sensory', 5, { polish: true })];

async function repository(t, { select = selection, candidates: withCandidates = true, drops = {} } = {}) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-s4-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const own = [
    { id: 'w1', lemma: '고요', search_forms: ['고요'], senses: [sense('w1-s1', 'noun', '조용하고 잠잠한 상태.'), sense('w1-s2', 'noun', '바람이 없는 상태.')] },
    { id: 'w3', lemma: '물결', search_forms: ['물결'], senses: [sense('w3-s1', 'noun', '물이 움직여 오르내리는 모양.')] },
    { id: 'w4', lemma: '흐르다', search_forms: ['흐르다'], senses: [sense('w4-s1', 'verb', '물이 낮은 곳으로 내려가다.')] },
    { id: 'w5', lemma: '물 뿌린 듯이', search_forms: ['물 뿌린 듯이'], senses: [sense('w5-s1', 'expression', '매우 조용한 모양.')] },
    { id: 'w6', lemma: '쓸쓸하다', search_forms: ['쓸쓸하다'], senses: [sense('w6-s1', 'adjective', '외롭고 적적하다.')] },
  ];
  const shards = {
    '001': [...own, ...filler(1, 0, 1000 - own.length)],
    '002': [{ id: 'w2000', lemma: '별빛', search_forms: ['별빛'], senses: [sense('w2000-s1', 'noun', '별의 빛.')] },
      { id: 'w2001', lemma: '반짝이다', search_forms: ['반짝이다'], senses: [sense('w2001-s1', 'verb', '빛이 잠깐 나타나다.')] },
      ...filler(2, 0, 498)],
  };
  const candidates = { 'w1-s1': ['물결', '별빛'], 'w2000-s1': ['고요'] };
  // #9929: Stage 4 is Relation-only, so a repository without Candidate or Drop files is a valid input.
  const directories = withCandidates ? ['data/relation-candidates/001', 'data/relation-candidates/002', 'data/relation-drops'] : [];
  for (const directory of ['data/canonical', 'data/relations', 'data/relation-selection', ...directories]) {
    await mkdir(path.join(root, directory), { recursive: true });
  }
  for (const [shard, records] of Object.entries(shards)) {
    await writeFile(path.join(root, `data/canonical/stdict-0${shard}.jsonl`), jsonl(records));
    await writeFile(path.join(root, `data/relation-selection/selection-${shard}.jsonl`), jsonl(records.flatMap((record) =>
      record.senses.map((item) => ({ id: item.id, d: select(item.id) })))));
    const producers = !withCandidates ? [] : shard === '001' ? ['a_codex', 'a_claude', 'b_codex', 'b_claude', 'c_codex', 'd_codex'] : ['a_codex'];
    for (const batch of shard === '001' ? ['01', '02'] : ['01']) {
      const rows = records.slice((Number(batch) - 1) * 500, Number(batch) * 500);
      for (const producer of producers) {
        await writeFile(path.join(root, `data/relation-candidates/${shard}/${shard}_${batch}_${producer}.jsonl`), jsonl(rows.map((record) => ({
          record_id: record.id,
          senses: record.senses.map((item) => ({ sense_id: item.id, candidates: producer === 'a_codex' ? candidates[item.id] ?? [] : [] })),
        }))));
      }
    }
  }
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl(RELATIONS_001));
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl(RELATIONS_002));
  for (const [shard, text] of Object.entries(drops)) await writeFile(path.join(root, `data/relation-drops/drop-${shard}.jsonl`), text);
  git(root, 'init', '-q', '--initial-branch=master');
  git(root, 'config', 'user.name', 'Typewriter Test');
  git(root, 'config', 'user.email', 'test@example.invalid');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Stage 3 baseline');
  return root;
}

const cli = (root, ...argv) => quiet(() => run(argv, { root }));
const read = (root, relative) => readFile(path.join(root, relative), 'utf8').catch(() => '');
const relations = async (root, shard) => parseRelationJsonl(await read(root, `data/relations/relation-${shard}.jsonl`));
const find = (view, senseId, label) => {
  const item = view.senses.find((entry) => entry.sense_id === senseId);
  return { sense: item.n, relation: item.relations.find((relation) => (relation.lemma ?? relation.text) === label)?.n };
};

async function save(root, chunk, lines) {
  const view = await cli(root, 'read-chunk', '--shard', '001', '--chunk', chunk);
  const file = path.join(root, '.warroom-scratch', `answer-${chunk}.txt`);
  await mkdir(path.dirname(file), { recursive: true });
  await writeFile(file, `${[`chunk ${chunk}`, ...lines(view)].join('\n')}\n`);
  return cli(root, 'save-chunk', '--shard', '001', '--chunk', chunk, '--in', file, '--expect-view-sha256', view.view_sha256);
}

async function saveNone(root, from, total) {
  for (let number = from; number <= total; number += 1) await save(root, String(number).padStart(3, '0'), () => ['none']);
}

test('Stage 4 shows selected Polish Senses in both directions and applies Add/Drop/Set across shards through Polish', async (t) => {
  const root = await repository(t);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  assert.ok(prepared.chunk_count >= 2);

  const first = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001');
  const lines = first.prompt_view.split('\n');
  assert.match(lines[0], new RegExp(`^chunk 001/${String(prepared.chunk_count).padStart(3, '0')} senses \\d+ relations \\d+$`));
  assert.ok(lines.includes('W\t고요') && lines.includes('S5\tadjective\t외롭고 적적하다.'), 'selected Senses include one without Relations');
  assert.ok(!first.senses.some((entry) => entry.sense_id === 'w5-s1' || entry.sense_id === EXCLUDED));
  assert.ok(!lines.includes('W\t물 뿌린 듯이'));
  assert.ok(lines.some((line) => /^R\d+\t반짝이다\tverb\t/u.test(line)), 'the reverse row stored in shard 002 is shown');
  assert.ok(!first.prompt_view.includes('w2001'), 'no IDs in the model view');
  const lookup = await cli(root, 'lookup', '--text', '반짝이다');
  assert.match(lookup, /^Q\t반짝이다\nw2001-s1\t반짝이다\tverb\t/u);

  const saved = await save(root, '001', (view) => {
    const star = find(view, 'w1-s1', '별빛');
    const wave = find(view, 'w1-s1', '물결');
    const shine = find(view, 'w1-s2', '반짝이다');
    const flow = find(view, 'w4-s1', '물 뿌린 듯이');
    return [
      `D ${star.relation} ${shine.relation}`,                    // a forward cross-shard row and a reverse-only row
      `C ${wave.relation} mood 2`,
      `A ${find(view, 'w6-s1', '').sense} "적적함" mood 3`,        // a Sense without any Relation
      `A ${star.sense} w2001-s1 action 4`,
      `C ${flow.relation} action 7`,                              // the same row reviewed under 흐르다: kept
      `A ${star.sense} w1-s2 near 2`,                             // own record: discarded
      'D 9999',
    ];
  });
  assert.equal(saved.skipped, 0);
  assert.equal(saved.discarded.length, 2);
  await saveNone(root, 2, prepared.chunk_count);

  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.status, 'applied');
  assert.deepEqual(applied.senses.skipped, 1);
  assert.equal(applied.senses.excluded, 1);
  assert.deepEqual(applied.selection, { p: 999, s: 1, e: 1 });
  assert.deepEqual(applied.affected_shards, ['001', '002']);
  assert.deepEqual(applied.changed_files, ['data/relations/relation-001.jsonl', 'data/relations/relation-002.jsonl']);
  const own = await relations(root, '001');
  assert.equal(own.find((row) => row.target_sense_id === 'w3-s1').type, 'mood');
  assert.ok(!own.some((row) => row.target_sense_id === 'w2000-s1'));
  assert.equal(own.find((row) => row.target_sense_id === 'w5-s1').relevance, 7);
  assert.ok(own.some((row) => row.text === '적적함' && row.polish === true));
  assert.ok(own.some((row) => row.target_sense_id === 'w2001-s1' && row.polish === true && !('candidate_forms' in row)));
  assert.deepEqual(await relations(root, '002'), [], 'the reverse-only Drop edits the owning shard file');
  // #9929: Relation-only — orphaned Candidates get no `z` and dropped Relations no `p`; no Drop file is written.
  assert.equal(git(root, 'status', '--porcelain', '--', 'data/relation-drops'), '');
  assert.deepEqual(await readdir(path.join(root, 'data/relation-drops')), []);

  // The PR is its own state: decisions recover the edits, an unchanged amend reproduces the bytes, a K undoes one.
  const base = git(root, 'rev-parse', 'HEAD');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', '[S4/Sol] 001');
  const verified = await cli(root, 'verify', '--shard', '001', '--base', base);
  assert.deepEqual(verified.shards, ['001', '002']);
  assert.equal(verified.counts['002'].relations, 0);
  const listed = await cli(root, 'decisions', '--shard', '001', '--base', base, '--senses', 'w1-s2');
  assert.deepEqual(listed.counts, { add: 2, drop: 2, set: 2 });
  assert.deepEqual(listed.rows.map((row) => row.op), ['drop']);
  const delta = path.join(root, '.warroom-scratch', 'delta.txt');
  await writeFile(delta, 'amend\nK w6-s1 "없는말"\n');
  assert.equal((await cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta)).status, 'already-applied');
  await writeFile(delta, 'amend\nK w1-s1 w3-s1\n');
  const amended = await cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta);
  assert.equal(amended.status, 'applied');
  assert.equal((await relations(root, '001')).find((row) => row.target_sense_id === 'w3-s1').type, 'scene');
  assert.deepEqual(Object.keys(amended.outputs).sort(), applied.changed_files);
  // An amend may not reach a relation without an end in the produced shard.
  await writeFile(delta, 'amend\nA w2000-s1 w2001-s1 near 3\n');
  await assert.rejects(cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta), RefineInputError);

  // #10517: this PR's older Set of 흐르다↔물 뿌린 듯이 meets a newer D1 Drop of the same key. The replay keeps the Drop,
  // applies the other S4 edits, and S4 verify passes without any relaxed check.
  const s4Head = commitAll(root, 'amend');
  const isFlow = (row) => row.source_sense_id === 'w4-s1' && row.target_sense_id === 'w5-s1';
  git(root, 'switch', '-qc', 'latest-d1', base);
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl((await relations(root, '001')).filter((row) => !isFlow(row))));
  const theirs = commitAll(root, '[D1/Sol] 001');
  git(root, 'switch', '-qc', 's4-replay', s4Head);
  spawnSync('git', ['merge', '--no-commit', '--no-ff', theirs], { cwd: root });
  const { replay } = await import('./replay-cli.mjs');
  const replayed = await quiet(() => replay({ base, ours: s4Head, theirs, relationsOnly: true }, root));
  assert.ok(replayed.files.find((entry) => entry.path === 'data/relations/relation-001.jsonl').conflicts.includes('R|i|w4-s1|w5-s1'));
  const merged = await relations(root, '001');
  assert.ok(!merged.some(isFlow), 'the latest D1 Drop is kept');
  assert.ok(merged.some((row) => row.target_sense_id === 'w2001-s1' && row.polish === true), 'the other S4 edits apply');
  commitAll(root, 'replay');
  assert.equal((await cli(root, 'verify', '--shard', '001', '--base', theirs)).ok, true);
  // #10357: the public Relation integrity verify (CI's merge check) accepts the replayed shards.
  const integrity = await quiet(() => verifyRelations(['--shard', '001,002', '--json'], { root }));
  assert.deepEqual(integrity.map((entry) => [entry.shard, entry.ok, entry.scope]),
    [['001', true, 'relation-integrity'], ['002', true, 'relation-integrity']]);
});

test('#9928 conflicting chunk decisions resolve by key, whole decisions, independent of save order; a re-run apply is a no-op', async (t) => {
  const root = await repository(t);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  let farChunk = null;
  for (let number = 2; number <= prepared.chunk_count && !farChunk; number += 1) {
    const view = await cli(root, 'read-chunk', '--shard', '001', '--chunk', String(number).padStart(3, '0'));
    if (view.senses.some((entry) => entry.sense_id === FAR)) farChunk = view.chunk;
  }
  assert.ok(farChunk, 'the far filler is in a later chunk');
  // The later chunk is saved first: it rebinds and drops 고요→FAR while reviewing FAR (not the stored source).
  await save(root, farChunk, (view) => {
    const row = find(view, FAR, '고요');
    return [`B ${row.relation} "새말"`];
  });
  await save(root, '001', (view) => [`C ${find(view, 'w1-s1', `표제w10990`).relation} mood 2`]);
  for (let number = 2; number <= prepared.chunk_count; number += 1) {
    const chunk = String(number).padStart(3, '0');
    if (chunk !== farChunk) await save(root, chunk, () => ['none']);
  }
  const scratch = path.join(root, '.warroom-scratch');
  const backup = path.join(root, '..', `${path.basename(root)}-scratch`);
  t.after(() => rm(backup, { recursive: true, force: true }));
  await cp(scratch, backup, { recursive: true });

  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.conflicts.length, 1);
  assert.equal(applied.conflicts[0].action, 'rebind');
  const own = await relations(root, '001');
  assert.equal(own.find((row) => row.target_sense_id === FAR).type, 'mood', 'the stored source Sense\'s decision wins');
  assert.ok(!own.some((row) => row.text === '새말'), 'the losing rebind applies neither half');

  // An interrupted finalization re-runs the same checkpoint: the same bytes are already there.
  await rm(scratch, { recursive: true, force: true });
  await cp(backup, scratch, { recursive: true });
  assert.equal((await cli(root, 'apply', '--shard', '001')).status, 'already-applied');
});

test('selected Polish Senses can complete with no change, but skip and all-invalid answers cannot complete them', async (t) => {
  const root = await repository(t);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await assert.rejects(save(root, '001', () => ['D 9999', 'A 1 w999999-s1 near 3']), /no valid judgment/u);
  await assert.rejects(save(root, '001', () => ['skip 1']), /fixed selection decisions/u);
  await assert.rejects(save(root, '001', (view) => ['skip 1', `D ${find(view, 'w1-s1', '별빛').relation}`]), RefineInputError);
  await saveNone(root, 1, prepared.chunk_count);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.status, 'no-change');
  assert.deepEqual(applied.changed_files, []);
  assert.equal(git(root, 'status', '--porcelain', '--', 'data'), '');
});

test('#10047 a record Policy Skip covers only its selected Polish Senses and counts apart from fixed selection', async (t) => {
  const root = await repository(t, { select: (id) => id === 'w1-s2' ? 's' : selection(id) });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  const whole = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001');
  const record = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001', '--record', 'w1');
  assert.equal(record.view_sha256, whole.view_sha256, 'a record run binds to the whole chunk digest');
  assert.deepEqual(record.senses.map((entry) => [entry.n, entry.sense_id]),
    whole.senses.filter((entry) => entry.record_id === 'w1').map((entry) => [entry.n, entry.sense_id]));
  assert.match(record.prompt_view, new RegExp(`^chunk 001/\\d{3} senses 1 relations ${record.relation_count}\\n`, 'u'));
  await assert.rejects(cli(root, 'read-chunk', '--shard', '001', '--chunk', '001', '--record', 'w999'), /no record w999/u);

  // An invalid Policy Skip refuses the whole save; nothing is counted twice.
  await assert.rejects(save(root, '001', () => ['P w999']), /unknown record w999/u);
  await assert.rejects(save(root, '001', (view) => ['P w1', `D ${find(view, 'w1-s1', '별빛').relation}`]), /also has an edit/u);
  await assert.rejects(save(root, '001', () => ['P w1 w1']), /twice/u);
  const saved = await save(root, '001', (view) => ['P w1', `C ${find(view, 'w3-s1', '고요').relation} mood 2`]);
  assert.equal(saved.policy_skipped, 1);
  assert.equal(saved.skipped, 0);
  await saveNone(root, 2, prepared.chunk_count);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.senses.policy_skipped, 1);
  assert.equal(applied.senses.skipped, 2);
  assert.equal(applied.senses.polished, applied.selection.p - 1);
  // Another Sense's edit of the Policy Skip record's relation follows the common contract; its other rows stay.
  const own = await relations(root, '001');
  assert.equal(own.find((row) => row.target_sense_id === 'w3-s1').type, 'mood');
  assert.ok(own.some((row) => row.target_sense_id === 'w2000-s1') && own.some((row) => row.target_sense_id === FAR));
});

test('a shard without Polish Senses has no AI chunks and uses the existing no-change path', async (t) => {
  const root = await repository(t, { select: (id) => id === EXCLUDED ? 'e' : 's' });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  assert.equal(prepared.chunk_count, 0);
  assert.deepEqual(await cli(root, 'read-chunk', '--shard', '001'), { shard: '001', complete: true, remaining_chunks: 0 });
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.status, 'no-change');
  assert.deepEqual(applied.selection, { p: 0, s: 1000, e: 1 });
  assert.equal(applied.senses.polished, 0);
  assert.deepEqual(applied.changed_files, []);
  assert.equal(git(root, 'status', '--porcelain', '--', 'data'), '');
});

test('missing or invalid fixed selection refuses preparation without an AI selection fallback', async (t) => {
  const root = await repository(t);
  const file = path.join(root, 'data/relation-selection/selection-001.jsonl');
  const original = await readFile(file, 'utf8');
  await rm(file);
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Missing selection');
  await assert.rejects(cli(root, 'prepare', '--shard', '001'), /requires selection-001\.jsonl/u);
  await writeFile(file, original.replace('"d":"p"', '"d":"invalid"'));
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Invalid selection');
  await assert.rejects(cli(root, 'prepare', '--shard', '001'), /invalid selection-001\.jsonl/u);
});

test('#10174 an excluded Sense of another shard is checked against its own shard selection in save, apply and amend', async (t) => {
  // 반짝이다 (shard 002) is `e`, a shard 002 filler is `s`; shard 001 selection does not list either.
  const OTHER_S = 'w20005-s1';
  const root = await repository(t, { select: (id) => id === 'w2001-s1' ? 'e' : id === OTHER_S ? 's' : selection(id) });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  const saved = await save(root, '001', (view) => {
    const star = find(view, 'w1-s1', '별빛');
    return [
      `A ${star.sense} w2001-s1 action 4`,                  // other-shard e: discarded
      `B ${star.relation} w2001-s1 mood 3`,                 // rebind onto other-shard e: discarded
      `A ${star.sense} ${OTHER_S} near 4`,                  // other-shard s: a valid counterpart
      `A ${star.sense} "밤기운" scene 5`,                     // text-only Add needs no selection lookup
    ];
  });
  assert.deepEqual(saved.discarded.map((line) => line.replace(/^.*: /u, '')), ['target Sense is excluded', 'target Sense is excluded']);
  await saveNone(root, 2, prepared.chunk_count);

  // A submitted Add to the other-shard e is refused by apply itself, not only by save.
  const scratch = path.join(root, '.warroom-scratch');
  const [name] = (await readdir(scratch)).filter((file) => file.endsWith('.json') && file.includes('001'));
  const checkpoint = JSON.parse(await readFile(path.join(scratch, name), 'utf8'));
  const tampered = structuredClone(checkpoint);
  tampered.decisions.flatMap((decision) => decision.ops).find((op) => op.target_sense_id === OTHER_S).target_sense_id = 'w2001-s1';
  await writeFile(path.join(scratch, name), JSON.stringify(tampered));
  await assert.rejects(cli(root, 'apply', '--shard', '001'), /may not add a Relation to an excluded Sense/u);
  await writeFile(path.join(scratch, name), JSON.stringify(checkpoint));

  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.status, 'applied');
  const own = await relations(root, '001');
  assert.ok(own.some((row) => row.source_sense_id === 'w1-s1' && row.target_sense_id === OTHER_S));
  assert.ok(own.some((row) => row.source_sense_id === 'w1-s1' && row.text === '밤기운'));
  assert.ok(!own.some((row) => row.target_sense_id === 'w2001-s1' && row.source_sense_id === 'w1-s1'));

  const base = git(root, 'rev-parse', 'HEAD');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', '[S4/Sol] 001');
  const delta = path.join(scratch, 'delta.txt');
  await writeFile(delta, 'amend\nA w1-s1 w2001-s1 near 3\n');
  await assert.rejects(cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta), /may not add a Relation to an excluded Sense/u);
  await writeFile(delta, `amend\nA w1-s2 ${OTHER_S} near 3\n`);
  assert.equal((await cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta)).status, 'applied');
});

test('#10174 M moves only to a sibling Sense that is not excluded', async (t) => {
  const root = await repository(t, { select: (id) => id === 'w1-s2' ? 'e' : selection(id) });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await assert.rejects(save(root, '001', (view) => [`M ${find(view, 'w1-s1', '별빛').relation} w1-s2`]), /no valid judgment/u);
  const saved = await save(root, '001', (view) => [`M ${find(view, 'w1-s1', '별빛').relation} w1-s2`, `C ${find(view, 'w1-s1', '물결').relation} mood 2`]);
  assert.deepEqual(saved.discarded.map((line) => line.replace(/^.*: /u, '')), ['destination Sense is excluded']);
  await saveNone(root, 2, prepared.chunk_count);
});

test('#10174 a missing or invalid selection of a referenced other shard stops the answer', async (t) => {
  const root = await repository(t);
  await cli(root, 'prepare', '--shard', '001');
  const answer = (view) => [`A ${find(view, 'w1-s1', '별빛').sense} w2001-s1 action 4`];
  const file = path.join(root, 'data/relation-selection/selection-002.jsonl');
  const original = await readFile(file, 'utf8');
  await rm(file);
  await assert.rejects(save(root, '001', answer), (error) => error instanceof RefineInputError && /requires selection-002\.jsonl/u.test(error.message));
  await writeFile(file, original.replace('"d":"p"', '"d":"x"'));
  await assert.rejects(save(root, '001', answer), (error) => error instanceof RefineInputError && /invalid selection-002\.jsonl/u.test(error.message));
});

test('a selected Relation can move to an unselected sibling Sense without authorizing independent Skip edits', async (t) => {
  const root = await repository(t, { select: (id) => id === 'w1-s2' ? 's' : selection(id) });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  const first = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001');
  assert.ok(!first.senses.some((entry) => entry.sense_id === 'w1-s2'));
  await save(root, '001', (view) => [`M ${find(view, 'w1-s1', '별빛').relation} w1-s2`]);
  await saveNone(root, 2, prepared.chunk_count);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.status, 'applied');
  const own = await relations(root, '001');
  assert.ok(!own.some((row) => row.source_sense_id === 'w1-s1' && row.target_sense_id === 'w2000-s1'));
  assert.ok(own.some((row) => row.source_sense_id === 'w1-s2' && row.target_sense_id === 'w2000-s1'));
  const base = git(root, 'rev-parse', 'HEAD');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Move selected relation');
  const delta = path.join(root, '.warroom-scratch', 'delta.txt');
  await writeFile(delta, 'amend\nK w6-s1 "없는말"\n');
  assert.equal((await cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta)).status, 'already-applied');
  await writeFile(delta, 'amend\nA w5-s1 "독립편집" near 3\n');
  await assert.rejects(cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta), /neither end is a selected Polish Sense/u);
});

test('a move to an unshown sibling with an existing relation preserves the original whole decision', async (t) => {
  const root = await repository(t, { select: (id) => id === 'w1-s2' ? 's' : selection(id) });
  const file = path.join(root, 'data/relations/relation-002.jsonl');
  await writeFile(file, serializeRelationJsonl([...RELATIONS_002, idRow('w2000-s1', 'w1-s2', 'mood', 2, { polish: true })]));
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Existing sibling relation');
  const prepared = await cli(root, 'prepare', '--shard', '001');
  const saved = await save(root, '001', (view) => [`M ${find(view, 'w1-s1', '별빛').relation} w1-s2`,
    `C ${find(view, 'w1-s1', '물결').relation} mood 2`]);
  assert.ok(saved.discarded.some((line) => line.includes('this relation already exists')));
  // Model a checkpoint saved by the previous CLI before the check existed.
  const checkpointPath = path.join(root, '.warroom-scratch/relation-s4-001.json');
  const checkpoint = JSON.parse(await readFile(checkpointPath, 'utf8'));
  checkpoint.decisions.push({ chunk: '001', sense: 'w1-s1', action: 'rebind', ops: [
    { op: 'drop', source_sense_id: 'w1-s1', target_sense_id: 'w2000-s1' },
    { op: 'add', source_sense_id: 'w1-s2', target_sense_id: 'w2000-s1', type: 'mood', relevance: 3 },
  ] });
  await writeFile(checkpointPath, JSON.stringify(checkpoint));
  await saveNone(root, 2, prepared.chunk_count);
  const result = await cli(root, 'apply', '--shard', '001');
  assert.ok(result.discarded.some((decision) => decision.action === 'rebind'));
  assert.ok((await relations(root, '001')).some((row) => row.source_sense_id === 'w1-s1' && row.target_sense_id === 'w2000-s1'));
  assert.ok((await relations(root, '002')).some((row) => row.source_sense_id === 'w2000-s1' && row.target_sense_id === 'w1-s2' && row.relevance === 2));
});

// ---- #9929: Relation-only Stage 4 -------------------------------------------------------------------------------

const head = (root) => git(root, 'rev-parse', 'HEAD');
const commitAll = (root, message) => { git(root, 'add', '-A', 'data'); git(root, 'commit', '-qm', message); return head(root); };

test('saved Stage 4 decisions replay over newer relation keys without restoring a concurrent deletion', async (t) => {
  const root = await repository(t);
  const base = head(root);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await save(root, '001', (view) => [`C ${find(view, 'w1-s1', '물결').relation} mood 2`,
    `A ${find(view, 'w6-s1', '').sense} "적적함" mood 3`]);
  await saveNone(root, 2, prepared.chunk_count);
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl(RELATIONS_001.slice(1)));
  commitAll(root, 'Concurrent deletion');
  const result = await cli(root, 'apply', '--shard', '001', '--base', base);
  assert.equal(result.status, 'applied');
  assert.equal(result.replay_conflicts.length, 1);
  const rows = await relations(root, '001');
  assert.ok(!rows.some((row) => row.source_sense_id === 'w1-s1' && row.target_sense_id === 'w3-s1'));
  assert.ok(rows.some((row) => row.source_sense_id === 'w6-s1' && row.text === '적적함'));
});

test('saved rebind preserves its original when latest data adds its reverse destination', async (t) => {
  const root = await repository(t, { select: (id) => id === 'w1-s2' ? 's' : selection(id) });
  const base = head(root);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await save(root, '001', (view) => [`M ${find(view, 'w1-s1', '별빛').relation} w1-s2`,
    `A ${find(view, 'w6-s1', '').sense} "적적함" mood 3`]);
  await saveNone(root, 2, prepared.chunk_count);
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'),
    serializeRelationJsonl([...RELATIONS_002, idRow('w2000-s1', 'w1-s2', 'mood', 2, { polish: true })]));
  commitAll(root, 'Concurrent rebind destination');
  const result = await cli(root, 'apply', '--shard', '001', '--base', base);
  assert.ok(result.discarded.some((decision) => decision.action === 'rebind'));
  const own = await relations(root, '001');
  assert.ok(own.some((row) => row.source_sense_id === 'w1-s1' && row.target_sense_id === 'w2000-s1'));
  assert.ok(own.some((row) => row.source_sense_id === 'w6-s1' && row.text === '적적함'));
  assert.ok((await relations(root, '002')).some((row) => row.source_sense_id === 'w2000-s1' && row.target_sense_id === 'w1-s2'));
});

test('saved replay refuses a changed selection before writing any relation', async (t) => {
  const root = await repository(t);
  const base = head(root);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await save(root, '001', (view) => [`A ${find(view, 'w6-s1', '').sense} "적적함" mood 3`]);
  await saveNone(root, 2, prepared.chunk_count);
  const file = path.join(root, 'data/relation-selection/selection-002.jsonl');
  await writeFile(file, (await readFile(file, 'utf8')).replace('"d":"p"', '"d":"s"'));
  commitAll(root, 'Changed selection');
  const before = await read(root, 'data/relations/relation-001.jsonl');
  await assert.rejects(cli(root, 'apply', '--shard', '001', '--base', base), /Canonical or selection inputs changed/u);
  assert.equal(await read(root, 'data/relations/relation-001.jsonl'), before);
});

test('saved replay refuses a new cross-file duplicate before writing any relation', async (t) => {
  const root = await repository(t);
  const base = head(root);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await save(root, '001', (view) => [`A ${find(view, 'w6-s1', '').sense} w2001-s1 near 3`]);
  await saveNone(root, 2, prepared.chunk_count);
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'),
    serializeRelationJsonl([...RELATIONS_002, idRow('w2001-s1', 'w6-s1', 'near', 4, { polish: true })]));
  commitAll(root, 'Concurrent reverse addition');
  const before = await read(root, 'data/relations/relation-001.jsonl');
  await assert.rejects(cli(root, 'apply', '--shard', '001', '--base', base), /duplicate|duplicat|중복/iu);
  assert.equal(await read(root, 'data/relations/relation-001.jsonl'), before);
});

test('#9929 Stage 4 prepares, saves every chunk, applies and verifies without any Candidate or Drop file', async (t) => {
  const root = await repository(t, { candidates: false });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await save(root, '001', (view) => [`D ${find(view, 'w1-s1', '별빛').relation}`,
    `A ${find(view, 'w6-s1', '').sense} "적적함" mood 3`]);
  await saveNone(root, 2, prepared.chunk_count);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.status, 'applied');
  assert.deepEqual(applied.changed_files, ['data/relations/relation-001.jsonl']);
  const base = head(root);
  commitAll(root, '[S4/Sol] 001');
  assert.deepEqual((await cli(root, 'verify', '--shard', '001', '--base', base)).shards, ['001', '002']);
  assert.ok(!git(root, 'ls-files', 'data').split('\n').some((file) => file.startsWith('data/relation-')
    && !file.startsWith('data/relation-selection/')), 'only Canonical, selection and Relation files exist');
});

test('#9929 a Stage 4 Add keeps an earlier Drop of the same connection unchanged', async (t) => {
  // The Candidate 적적함 of 쓸쓸하다 was dropped as `x`, and 고요↔반짝이다 was removed by an earlier Polish (`p`).
  const drops = serializeDropJsonl([
    { source_record_id: 'w6', source_sense_id: 'w6-s1', candidate: '적적함', reason: 'x' },
    { source_record_id: 'w1', source_sense_id: 'w1-s1', target_record_id: 'w2001', target_sense_id: 'w2001-s1', reason: 'p' },
  ]);
  const root = await repository(t, { drops: { '001': drops } });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await save(root, '001', (view) => [`A ${find(view, 'w6-s1', '').sense} "적적함" mood 3`,
    `A ${find(view, 'w1-s1', '별빛').sense} w2001-s1 action 4`]);
  await saveNone(root, 2, prepared.chunk_count);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.deepEqual(applied.edits, { add: 2, drop: 0, set: 0 });
  assert.deepEqual(applied.changed_files, ['data/relations/relation-001.jsonl']);
  assert.equal(await read(root, 'data/relation-drops/drop-001.jsonl'), drops, 'the Drop file is byte-for-byte unchanged');
});

test('#9929 a Relation removed without `z` does not block later Stage 4 prepare or verify on Candidate accounting', async (t) => {
  const root = await repository(t);
  // 고요→별빛 answered the Candidate 별빛 of 고요 s1 (shard 001) and 고요 of 별빛 (shard 002); remove it with no `z`.
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'),
    serializeRelationJsonl(RELATIONS_001.filter((row) => row.target_sense_id !== 'w2000-s1')));
  const base = commitAll(root, 'earlier Stage 4 drop');
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await save(root, '001', (view) => [`C ${find(view, 'w1-s1', '물결').relation} mood 2`]);
  await saveNone(root, 2, prepared.chunk_count);
  assert.equal((await cli(root, 'apply', '--shard', '001')).status, 'applied');
  commitAll(root, '[S4/Sol] 001');
  assert.deepEqual((await cli(root, 'verify', '--shard', '001', '--base', base)).shards, ['001']);
});

test('#9929 Stage 4 verify still rejects Relation duplicates and wrong Sense bindings, and any Drop change', async (t) => {
  const root = await repository(t);
  const base = head(root);
  // A reverse duplicate stored in shard 002 of the approved 고요→별빛.
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl([...RELATIONS_002,
    idRow('w2000-s1', 'w1-s1', 'near', 2, { polish: true })]));
  commitAll(root, 'reverse duplicate');
  await assert.rejects(cli(root, 'verify', '--shard', '001', '--base', base), (error) => error instanceof AdmissionVerifyError
    && /reverse-duplicate/u.test(error.message));
  git(root, 'reset', '-q', '--hard', base);
  // A target Sense bound to the wrong record.
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([...RELATIONS_001,
    { ...idRow('w6-s1', 'w1-s2', 'mood', 3, { polish: true }), target_record_id: 'w3' }]));
  commitAll(root, 'wrong binding');
  await assert.rejects(cli(root, 'verify', '--shard', '001', '--base', base), /is not a sense of w3/u);
  git(root, 'reset', '-q', '--hard', base);
  // A Drop file change is outside a Relation-only Stage 4 PR, wherever it is stored.
  await writeFile(path.join(root, 'data/relation-drops/drop-002.jsonl'), serializeDropJsonl([
    { source_record_id: 'w2000', source_sense_id: 'w2000-s1', candidate: '고요', reason: 'z' }]));
  commitAll(root, 'drop side effect');
  await assert.rejects(cli(root, 'verify', '--shard', '001', '--base', base), /Relation-only/u);
  await assert.rejects(cli(root, 'decisions', '--shard', '001', '--base', base), /outside shard 001|Relation-only/u);
});

test('#10331 Stage 4 verify skips the structural re-check of a shard whose file only lost lines', async (t) => {
  const root = await repository(t);
  // A pre-existing reverse duplicate in shard 002 that a full re-check of shard 002 reports.
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl([...RELATIONS_002,
    idRow('w2000-s1', 'w1-s1', 'near', 2, { polish: true })]));
  const base = commitAll(root, 'earlier reverse duplicate');
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl([idRow('w2000-s1', 'w1-s1', 'near', 2, { polish: true })]));
  commitAll(root, '[S4/Sol] 001 drop only');
  const verified = await cli(root, 'verify', '--shard', '001', '--base', base);
  assert.deepEqual(verified.shards, ['001', '002']);
  assert.deepEqual(verified.validated, []);
  assert.deepEqual(verified.counts, { '001': { relations: RELATIONS_001.length, drops: 0 }, '002': { relations: 1, drops: 0 } });
});

test('#10331 Stage 4 verify re-checks a file that is not a pure deletion, even with no relation-key edit', async (t) => {
  const root = await repository(t);
  const base = head(root);
  // The same line twice: the relation keys do not change, but the file is not a pure deletion.
  const text = await read(root, 'data/relations/relation-001.jsonl');
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), `${text}${text.split('\n')[0]}\n`);
  commitAll(root, 'repeated line');
  await assert.rejects(cli(root, 'verify', '--shard', '001', '--base', base), (error) => error instanceof AdmissionVerifyError
    && /duplicate/u.test(error.message));
  git(root, 'reset', '-q', '--hard', base);
  // A stored field other than Type/Tier changed on the same key.
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([
    { ...RELATIONS_001[0], target_record_id: 'w4' }, ...RELATIONS_001.slice(1)]));
  commitAll(root, 'changed field');
  await assert.rejects(cli(root, 'verify', '--shard', '001', '--base', base), /is not a sense of w4/u);
});

test('#10331 Stage 4 verify checks both owner shards of an Add even when the other file only lost lines', async (t) => {
  const root = await repository(t);
  const base = head(root);
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([...RELATIONS_001,
    idRow('w6-s1', 'w2000-s1', 'mood', 3, { polish: true })]));
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl([]));
  commitAll(root, '[S4/Sol] 001 add and drop');
  const verified = await cli(root, 'verify', '--shard', '001', '--base', base);
  assert.deepEqual(verified.shards, ['001', '002']);
  assert.deepEqual(verified.validated, ['001', '002']);
  assert.deepEqual(verified.counts['001'], { relations: RELATIONS_001.length + 1, drops: 0 });
});

test('a Stage 4 verify over many shards checks every file in one corpus pass with the same findings', async (t) => {
  const corpus = (root, ...argv) => quiet(() => run(argv, { root, corpusVerifyMinShards: 1 }));
  const root = await repository(t);
  const base = head(root);
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([...RELATIONS_001,
    idRow('w6-s1', 'w2000-s1', 'mood', 3, { polish: true })]));
  commitAll(root, '[S4/Sol] 001 add');
  const verified = await corpus(root, 'verify', '--shard', '001', '--base', base);
  assert.deepEqual(verified.shards, ['001', '002']);
  assert.deepEqual(verified.validated, ['001', '002']);
  assert.deepEqual(verified.counts['001'], { relations: RELATIONS_001.length + 1, drops: 0 });
  git(root, 'reset', '-q', '--hard', base);
  // A reverse duplicate across two files stays a data finding (family + file), not a CLI crash.
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl([...RELATIONS_002,
    idRow('w2000-s1', 'w1-s1', 'near', 2, { polish: true })]));
  commitAll(root, 'reverse duplicate');
  await assert.rejects(corpus(root, 'verify', '--shard', '001', '--base', base), (error) => error instanceof AdmissionVerifyError
    && error.family === 'rows' && /relation-002\.jsonl: .*reverse-duplicate/u.test(error.errors[0]));
  git(root, 'reset', '-q', '--hard', base);
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([...RELATIONS_001,
    { ...idRow('w6-s1', 'w1-s2', 'mood', 3, { polish: true }), target_record_id: 'w3' }]));
  commitAll(root, 'wrong binding');
  await assert.rejects(corpus(root, 'verify', '--shard', '001', '--base', base), /is not a sense of w3/u);
});

test('#10331 one-pass cross-shard context equals the per-shard context', async (t) => {
  const root = await repository(t);
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl([...RELATIONS_002,
    idRow('w2000-s1', 'w3-s1', 'near', 2, { polish: true }), idRow('w2000-s1', 'w2001-s1', 'near', 2, { polish: true }),
    { source_record_id: 'w2001', source_sense_id: 'w2001-s1', text: '빛', type: 'association', relevance: 6, polish: true }]));
  const { loadCanonical } = await import('./polish-cli.mjs');
  const { loadShardTouchingRelations, shardSenseIds } = await import('./admission.mjs');
  const { touchingContexts } = await import('./refine/rules/s4.mjs');
  const { rowsByShard } = await loadCanonical(root);
  const senses = new Map(['001', '002'].map((shard) => [shard, shardSenseIds(rowsByShard.get(shard))]));
  const contexts = await touchingContexts(root, senses);
  for (const [shard, senseIds] of senses) {
    assert.deepEqual(contexts.get(shard), await loadShardTouchingRelations(root, { exceptShard: shard, senseIds }));
  }
  assert.equal(contexts.get('001').length, 2);
  assert.equal(contexts.get('002').length, RELATIONS_001.filter((row) => row.target_sense_id?.startsWith('w2')).length);
});

test('the one-pass context reads a planned, unwritten state in place of the checkout', async (t) => {
  const root = await repository(t);
  const { loadCanonical } = await import('./polish-cli.mjs');
  const { shardSenseIds } = await import('./admission.mjs');
  const { touchingContexts } = await import('./refine/rules/s4.mjs');
  const { rowsByShard } = await loadCanonical(root);
  const senses = new Map([['001', shardSenseIds(rowsByShard.get('001'))]]);
  const planned = idRow('w2000-s1', 'w3-s1', 'near', 2, { polish: true });
  const relative = 'data/relations/relation-002.jsonl';
  const text = serializeRelationJsonl([planned]);
  assert.equal((await touchingContexts(root, senses, { overrides: new Map([[relative, text]]) })).get('001').length, 1);
  assert.equal((await touchingContexts(root, senses, { overrides: new Map([[relative, null]]) })).get('001').length, 0);
  const reader = async (name) => (name === relative ? text : null);
  assert.equal((await touchingContexts(root, senses, { reader })).get('001').length, 1);
});

// #10345: the Relation-only replay checks the latest -> replayed change with the Stage 4 `verify` scope.
const BAD_002 = { ...idRow('w20001-s1', 'w20002-s1', 'near', 3, { polish: true }), target_record_id: 'w20003' };
const MOOD_002 = idRow('w2000-s1', 'w1-s2', 'mood', 4, { polish: true });

test('#10345 a pure-deletion Stage 4 replay is not blocked by an unrelated earlier error; the latest key wins', async (t) => {
  const root = await repository(t);
  const { replay } = await import('./replay-cli.mjs');
  const file = path.join(root, 'data/relations/relation-002.jsonl');
  await writeFile(file, serializeRelationJsonl([...RELATIONS_002, MOOD_002, BAD_002]));
  const base = commitAll(root, 'earlier unrelated binding error');
  git(root, 'switch', '-qc', 's4-001');
  const prepared = await cli(root, 'prepare', '--shard', '001');
  await save(root, '001', (view) => [`D ${find(view, 'w1-s2', '반짝이다').relation} ${find(view, 'w1-s2', '별빛').relation}`]);
  await saveNone(root, 2, prepared.chunk_count);
  assert.deepEqual((await cli(root, 'apply', '--shard', '001')).changed_files, ['data/relations/relation-002.jsonl']);
  const ours = commitAll(root, '[S4/Sol] 001');
  const verified = await cli(root, 'verify', '--shard', '001', '--base', base);
  assert.deepEqual([verified.ok, verified.validated], [true, []]);
  // Latest master retypes one of the dropped keys: the merge conflicts.
  git(root, 'switch', '-q', 'master');
  const latestMood = { ...MOOD_002, relevance: 6, reverse_relevance: 6 };
  await writeFile(file, serializeRelationJsonl([...RELATIONS_002, latestMood, BAD_002]));
  const theirs = commitAll(root, 'later retype');
  git(root, 'switch', '-q', 's4-001');
  assert.notEqual(spawnSync('git', ['merge', '--no-commit', '--no-ff', theirs], { cwd: root }).status, 0);
  const replayed = await quiet(() => replay({ base, ours, theirs, relationsOnly: true }, root));
  assert.deepEqual(replayed.files, [{ path: 'data/relations/relation-002.jsonl', applied: 1, conflicts: ['R|i|w1-s2|w2000-s1'] }]);
  assert.equal(await read(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl([latestMood, BAD_002]));
});

test('#10345 a Stage 4 replay Add checks the target shard from the merge checkout and rejects a new reverse duplicate', async (t) => {
  const root = await repository(t);
  const { replay } = await import('./replay-cli.mjs');
  const base = head(root);
  git(root, 'switch', '-qc', 's4-001');
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([...RELATIONS_001,
    idRow('w6-s1', 'w2001-s1', 'mood', 3, { polish: true })]));
  const ours = commitAll(root, '[S4/Sol] 001 add');
  const merge = async (rows002) => {
    git(root, 'switch', '-q', 'master');
    git(root, 'reset', '-q', '--hard', base);
    await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl(rows002));
    const theirs = commitAll(root, 'latest 002');
    git(root, 'switch', '-q', 's4-001');
    git(root, 'reset', '-q', '--hard', ours);
    git(root, 'merge', '--no-commit', '--no-ff', theirs);
    return theirs;
  };
  // Only 001 is rebuilt; 002 (the Add's target shard) is validated from the merged checkout and passes.
  let theirs = await merge([...RELATIONS_002, idRow('w2000-s1', 'w2001-s1', 'near', 2, { polish: true })]);
  const replayed = await quiet(() => replay({ base, ours, theirs, relationsOnly: true, dryRun: true }, root));
  assert.deepEqual(replayed.files.map((entry) => entry.path), ['data/relations/relation-001.jsonl']);
  git(root, 'merge', '--abort');
  // The latest data already stores the reverse of the PR's Add: the replay is refused before anything is written.
  theirs = await merge([...RELATIONS_002, idRow('w2001-s1', 'w6-s1', 'near', 2, { polish: true })]);
  await assert.rejects(replay({ base, ours, theirs, relationsOnly: true }, root), (error) => error instanceof AdmissionVerifyError
    && /reverse-duplicate/u.test(error.message));
});

test('reverse action Set checks the stored target and recovers older saved decisions', async (t) => {
  const root = await repository(t, { select: (id) => id === EXCLUDED ? 'e' : 'p' });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  const saved = await save(root, '001', (view) => {
    const reverse = find(view, 'w1-s2', '반짝이다');
    const validReverse = find(view, 'w5-s1', '흐르다');
    const forward = find(view, 'w1-s1', '물결');
    return [`C ${reverse.relation} action 2`, `C ${forward.relation} mood 2`, `C ${validReverse.relation} action 7`];
  });
  assert.equal(saved.discarded.length, 1);
  const checkpointPath = path.join(root, '.warroom-scratch/relation-s4-001.json');
  const checkpoint = JSON.parse(await readFile(checkpointPath, 'utf8'));
  checkpoint.decisions.push({ chunk: '001', sense: 'w1-s2', action: 'set', ops: [
    { op: 'set', source_sense_id: 'w2001-s1', target_sense_id: 'w1-s2', type: 'action', relevance: 2 },
  ] });
  await writeFile(checkpointPath, JSON.stringify(checkpoint));
  await saveNone(root, 2, prepared.chunk_count);
  const result = await cli(root, 'apply', '--shard', '001');
  assert.equal(result.discarded.length, 1);
  assert.equal((await relations(root, '002'))[0].type, 'sensory');
  assert.equal((await relations(root, '001')).find((row) => row.target_sense_id === 'w3-s1').type, 'mood');
  assert.equal((await relations(root, '001')).find((row) => row.target_sense_id === 'w5-s1').relevance, 7);
});

test('#12401 the CLI drops a spaced text-only Relation of the scope, refuses a spaced Add and keeps a spaced ID Link', async (t) => {
  const root = await repository(t);
  const spaced = { source_record_id: 'w1', source_sense_id: 'w1-s1', text: '깊은 밤', type: 'scene', relevance: 4, polish: true };
  const plain = { source_record_id: 'w1', source_sense_id: 'w1-s1', text: '정적', type: 'mood', relevance: 4, polish: true };
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([...RELATIONS_001, spaced, plain]));
  const base = commitAll(root, 'Spaced text-only Relation');
  const prepared = await cli(root, 'prepare', '--shard', '001');
  const saved = await save(root, '001', (view) => [
    `A ${find(view, 'w1-s1', '').sense} "고요한 밤" scene 5`,      // spaced text: refused
    `A ${find(view, 'w1-s1', '').sense} w5-s1 near 3`,             // spaced target lemma: refused
    `C ${find(view, 'w1-s1', '깊은 밤').relation} near 2`,          // the CLI drops it: not retyped
    `C ${find(view, 'w1-s1', '정적').relation} near 2`,             // an ordinary Set stays
  ]);
  assert.deepEqual(saved.discarded.map((line) => line.replace(/^.*: /u, '')),
    ['no new Add (#12401)', 'no new Add (#12401)', 'the CLI drops this spaced text-only Relation']);
  assert.match(saved.discarded[0], /the text has a space/u);
  assert.match(saved.discarded[1], /the target lemma has a space/u);
  await saveNone(root, 2, prepared.chunk_count);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.forced_text_drops, 1);
  const own = await relations(root, '001');
  assert.ok(!own.some((row) => row.text === '깊은 밤'));
  assert.equal(own.find((row) => row.text === '정적').type, 'near');
  assert.ok(own.some((row) => row.source_sense_id === 'w4-s1' && row.target_sense_id === 'w5-s1'), 'a spaced ID Link stays');
  commitAll(root, '[S4/Sol] 001');
  assert.equal((await cli(root, 'verify', '--shard', '001', '--base', base)).ok, true);
  // An amend may not keep the forced drop.
  const keep = path.join(root, '.warroom-scratch', 'keep.txt');
  await writeFile(keep, 'amend\nK w1-s1 "깊은 밤"\n');
  await assert.rejects(cli(root, 'amend', '--shard', '001', '--base', base, '--in', keep), /spaced text-only Relation the CLI drops/u);
  // A change that keeps the spaced text-only Relation, or adds a spaced one, fails verify.
  git(root, 'switch', '-qc', 'kept', base);
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([...RELATIONS_001, spaced, plain,
    { source_record_id: 'w6', source_sense_id: 'w6-s1', text: '쓸쓸한 밤', type: 'mood', relevance: 3, polish: true }]));
  commitAll(root, 'kept');
  await assert.rejects(cli(root, 'verify', '--shard', '001', '--base', base), (error) => error instanceof AdmissionVerifyError
    && error.family === 's4-spacing' && error.errors.length === 2);
});
