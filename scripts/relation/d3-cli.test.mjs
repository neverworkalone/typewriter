// D3 (#12313, #12318): the D3 rule on confirmed Policy (`p`) Senses. Only the target differs: `p` is selected, `s` and `e`
// are never judged. The shared Drop contract is covered by `d1-cli.test.mjs`, the categories by `d3-cli.test.mjs`.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { run } from './d3-cli.mjs';
import { parseRelationJsonl, serializeRelationJsonl } from './persisted-jsonl.mjs';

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
const record = (id, lemma, senses = 1, forms = [lemma], pos = ['noun']) => ({ id, lemma, search_forms: forms,
  senses: Array.from({ length: senses }, (_, index) => ({ id: `${id}-s${index + 1}`, pos: pos[index] ?? pos[0],
    gloss: `${lemma} 뜻 ${index + 1}.` })) });
const idRow = (source, target) => ({ source_record_id: source.split('-')[0], source_sense_id: source,
  target_record_id: target.split('-')[0], target_sense_id: target, type: 'mood', relevance: 4, reverse_type: 'mood',
  reverse_relevance: 4, polish: true });
const textRow = (source, text) => ({ source_record_id: source.split('-')[0], source_sense_id: source, text,
  type: 'association', relevance: 5, polish: true });

// The target set (named SKIP) is confirmed `p`; every other Sense is `s`.
// w1 가공 비용: two multi-word Senses (`p` and `s`). w2 가교마: a space in `search_forms` only. w3 가을것: judged.
// w4 물결: `s`. w5 건축 면적: multi-word `p` without a Relation.
const OWN = [record('w1', '가공 비용', 2), record('w2', '가교마', 1, ['가교마', '가교 마']), record('w3', '가을것'), record('w4', '물결'),
  record('w5', '건축 면적')];
const SKIP = new Set(['w1-s1', 'w2-s1', 'w3-s1', 'w5-s1']);
const A = idRow('w1-s1', 'w4-s1');       // multi-word source
const B = idRow('w3-s1', 'w1-s1');       // multi-word ID target; D at both ends when w3 is D
const C = textRow('w1-s1', '비용');
const E = idRow('w4-s1', 'w2-s1');
const F = textRow('w3-s1', '가을');
const G = idRow('w4-s1', 'w1-s2');       // the `p` Sense of the multi-word record stays
const OUTSIDE = idRow('w2000-s1', 'w1-s1'); // another shard's own file

async function repository(t, { relations = [A, B, C, E, F, G], own = OWN, skip = SKIP, excluded = new Set() } = {}) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-d3-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const filler = (prefix, count) => Array.from({ length: count }, (_, index) =>
    record(`w${prefix}${String(index).padStart(4, '0')}`, `표제${prefix}${index}`));
  const shards = { '001': [...own, ...filler(1, 1000 - own.length)], '002': [record('w2000', '별빛'), ...filler(2, 499)] };
  for (const directory of ['data/canonical', 'data/relations', 'data/relation-selection']) await mkdir(path.join(root, directory), { recursive: true });
  for (const [shard, records] of Object.entries(shards)) {
    await writeFile(path.join(root, `data/canonical/stdict-0${shard}.jsonl`), jsonl(records));
    await writeFile(path.join(root, `data/relation-selection/selection-${shard}.jsonl`), jsonl(records.flatMap((item) =>
      item.senses.map((sense) => ({ id: sense.id, d: skip.has(sense.id) ? 'p' : (excluded.has(sense.id) ? 'e' : 's') })))));
  }
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl(relations));
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl([OUTSIDE]));
  git(root, 'init', '-q', '--initial-branch=master');
  git(root, 'config', 'user.name', 'Typewriter Test');
  git(root, 'config', 'user.email', 'test@example.invalid');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'baseline');
  return root;
}

const cli = (root, ...argv) => quiet(() => run(argv, { root }));
const rows = async (root, shard = '001') => parseRelationJsonl(await readFile(path.join(root, `data/relations/relation-${shard}.jsonl`), 'utf8'))
  .map((row) => `${row.source_sense_id}>${row.target_sense_id ?? row.text}`).sort();
const file = async (root, name, lines) => {
  const target = path.join(root, '.warroom-scratch', name);
  await mkdir(path.dirname(target), { recursive: true });
  await writeFile(target, `${lines.join('\n')}\n`);
  return target;
};
const save = async (root, verdicts) => {
  const view = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001');
  const n = (id) => view.senses.find((sense) => sense.sense_id === id).n;
  const answer = await file(root, 'answer.txt', ['chunk 001', ...verdicts(n)]);
  return cli(root, 'save-chunk', '--shard', '001', '--chunk', '001', '--in', answer, '--expect-view-sha256', view.view_sha256);
};
const commit = (root) => {
  const base = git(root, 'rev-parse', 'HEAD');
  git(root, 'switch', '-qc', 'd3-001');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'D3 001');
  return base;
};
const verify = (root, base) => cli(root, 'verify', '--shard', '001', '--base', base);

test('D3 drops multi-word Skip Senses by rule, judges the rest and deletes their union once', async (t) => {
  const root = await repository(t);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  assert.deepEqual([prepared.chunk_count, prepared.mechanical_senses], [1, 1]);
  const view = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001');
  assert.deepEqual(view.senses.map((sense) => sense.sense_id), ['w2-s1', 'w3-s1']);
  await save(root, (n) => [`N ${n('w2-s1')}`, `D ${n('w3-s1')} A4`]);
  // A restart resumes the saved judgments and the recorded Mechanical Drop.
  assert.equal((await cli(root, 'prepare', '--shard', '001')).resumed, true);

  const applied = await cli(root, 'apply', '--shard', '001');
  assert.deepEqual(applied.senses, { skip_senses: 4, judged: 2, no_relations: 1, mechanical: 1, dropped: 1, not_target: 1,
    held: 0, policy_skipped: 0, by_category: { A4: 1 } });
  assert.equal(applied.removed_relations, 4);
  assert.deepEqual(await rows(root), ['w4-s1>w1-s2', 'w4-s1>w2-s1']);
  assert.deepEqual(await rows(root, '002'), ['w2000-s1>w1-s1']);
  const base = commit(root);
  assert.equal((await verify(root, base)).removed_relations, 4);
  const listed = await cli(root, 'decisions', '--shard', '001', '--base', base);
  assert.deepEqual(listed.decisions.filter((decision) => decision.verdict === 'M').map((decision) => decision.sense), ['w1-s1']);

  await assert.rejects(cli(root, 'amend', '--shard', '001', '--base', base, '--in', await file(root, 'amend.txt', ['amend', 'N w1-s1'])),
    /Mechanical Drop/u);
  await cli(root, 'amend', '--shard', '001', '--base', base, '--in', await file(root, 'amend.txt', ['amend', 'H w3-s1']));
  assert.deepEqual(await rows(root), ['w3-s1>가을', 'w4-s1>w1-s2', 'w4-s1>w2-s1']);
  git(root, 'commit', '-qam', 'amend');
  await verify(root, base);

  // A Mechanical row left in place fails verify, whatever the record says.
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([C, E, F, G]));
  git(root, 'commit', '-qam', 'keep a Mechanical row');
  await assert.rejects(verify(root, base), (error) => error.family === 'd3-scope' && /not dropped/u.test(error.errors.join()));
});

test('D3 with only Mechanical Drops prepares no chunk and applies them', async (t) => {
  const root = await repository(t, { relations: [A, C, G] });
  assert.equal((await cli(root, 'prepare', '--shard', '001')).chunk_count, 0);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.deepEqual([applied.status, applied.senses.judged, applied.senses.mechanical, applied.removed_relations], ['applied', 0, 1, 2]);
  assert.deepEqual(await rows(root), ['w4-s1>w1-s2']);
  await verify(root, commit(root));
});

test('D3 with an AI-only chunk and no D verdict, or nothing to judge, changes nothing', async (t) => {
  for (const [relations, chunks] of [[[E, G], 1], [[G], 0]]) {
    const root = await repository(t, { relations });
    assert.equal((await cli(root, 'prepare', '--shard', '001')).chunk_count, chunks);
    if (chunks) await save(root, (n) => [`H ${n('w2-s1')}`]);
    const applied = await cli(root, 'apply', '--shard', '001');
    assert.deepEqual([applied.status, applied.senses.mechanical, applied.removed_relations], ['no-change', 0, 0]);
    assert.equal(git(root, 'status', '--porcelain', '--', 'data'), '');
  }
});

test('D3 never judges or drops a Relation of a confirmed s or e Sense', async (t) => {
  // w3-s1 is `s`, w2-s1 is `e`: neither is shown; only the `p` Senses are targets.
  const root = await repository(t, { relations: [E, F, A], skip: new Set(['w1-s1', 'w5-s1']), excluded: new Set(['w2-s1']) });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  assert.deepEqual([prepared.chunk_count, prepared.mechanical_senses], [0, 1]);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.deepEqual([applied.status, applied.senses.skip_senses, applied.senses.judged, applied.removed_relations], ['applied', 2, 0, 1]);
  assert.deepEqual(await rows(root), ['w3-s1>가을', 'w4-s1>w2-s1']);
  await verify(root, commit(root));
});

test('D3 salvage-chunk and save accept exactly the categories 1-11 and A1-A8', async (t) => {
  const root = await repository(t);
  await cli(root, 'prepare', '--shard', '001');
  const view = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001');
  const salvage = async (lines) => cli(root, 'salvage-chunk', '--shard', '001', '--chunk', '001',
    '--in', await file(root, 'partial.txt', ['chunk 001', ...lines]), '--expect-view-sha256', view.view_sha256);
  for (const category of ['1', '11', 'A1', 'A8']) assert.equal((await salvage([`D 1 ${category}`])).text, `chunk 001\nD 1 ${category}\n`);
  for (const category of ['12', 'A0', 'A9', 'a1']) assert.deepEqual((await salvage([`D 1 ${category}`])).unresolved, [1, 2]);
  await assert.rejects(save(root, () => ['D 1 A9', 'N 2']), /D3 chunk 001 D must be/u);
});

test('D3 allows a verb or adjective Sense only 9 and 11, in save, salvage, apply, verify and amend', async (t) => {
  // w1 has a noun and a verb Sense, w2 is an auxiliary adjective, w3 a multi-word verb, w6 an auxiliary verb.
  const own = [record('w1', '가결', 2, ['가결'], ['noun', 'verb']), record('w2', '성싶다', 1, ['성싶다'], ['adjective']),
    record('w3', '되돌아 뜨다', 1, ['되돌아 뜨다'], ['verb']), record('w4', '물결'), record('w5', '가공비'),
    record('w6', '쌓다', 1, ['쌓다'], ['verb'])];
  const skip = new Set(['w1-s1', 'w1-s2', 'w2-s1', 'w3-s1', 'w5-s1', 'w6-s1']);
  const relations = [textRow('w1-s1', '명사'), textRow('w1-s2', '동사'), idRow('w1-s2', 'w5-s1'), textRow('w2-s1', '추측'),
    textRow('w3-s1', '뜨개'), textRow('w6-s1', '반복')];
  const root = await repository(t, { own, skip, relations });
  assert.equal((await cli(root, 'prepare', '--shard', '001')).mechanical_senses, 1);
  const verdicts = (verb) => (n) => [`D ${n('w1-s1')} A3`, verb(n('w1-s2')), `D ${n('w2-s1')} 11`, `D ${n('w5-s1')} A4`,
    `D ${n('w6-s1')} 9`];
  for (const category of ['A3', '1', '10']) {
    await assert.rejects(save(root, verdicts((n) => `D ${n} ${category}`)), /D3 chunk 001 D must be 9 or 11/u);
  }
  const view = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001');
  const n = (id) => view.senses.find((sense) => sense.sense_id === id).n;
  const salvaged = await cli(root, 'salvage-chunk', '--shard', '001', '--chunk', '001', '--expect-view-sha256', view.view_sha256,
    '--in', await file(root, 'partial.txt', ['chunk 001', ...verdicts((sense) => `D ${sense} A3`)(n)]));
  assert.deepEqual(salvaged.unresolved, [n('w1-s2')]);
  await save(root, verdicts((sense) => `N ${sense}`));

  // A checkpoint saved under the old policy is never applied.
  const checkpoint = path.join(root, '.warroom-scratch/relation-d3-001.json');
  const allowed = await readFile(checkpoint, 'utf8');
  const old = JSON.parse(allowed);
  Object.assign(old.decisions.find((decision) => decision.sense === 'w1-s2'), { verdict: 'D', category: 'A3' });
  await writeFile(checkpoint, `${JSON.stringify(old)}\n`);
  await assert.rejects(cli(root, 'apply', '--shard', '001'), /w1-s2: D A3 is not allowed for POS verb/u);

  await writeFile(checkpoint, allowed);
  await cli(root, 'apply', '--shard', '001');
  // The noun D end still drops the Relation of the verb Sense judged N.
  assert.deepEqual(await rows(root), ['w1-s2>동사']);
  const base = commit(root);
  await verify(root, base);

  // The committed PR of an old-policy checkpoint fails verify until amend corrects it.
  await writeFile(checkpoint, `${JSON.stringify(old)}\n`);
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), '');
  git(root, 'commit', '-qam', 'old policy');
  await assert.rejects(verify(root, base),
    (error) => error.family === 'd3-scope' && /w1-s2: D A3 is not allowed/u.test(error.errors.join()));
  const amend = async (line) => cli(root, 'amend', '--shard', '001', '--base', base, '--in', await file(root, 'amend.txt', ['amend', line]));
  await assert.rejects(amend('D w1-s2 A3'), /D must be 9 or 11/u);
  await assert.rejects(amend('H w5-s1'), /must also correct w1-s2/u);
  await amend('N w1-s2');
  assert.deepEqual(await rows(root), ['w1-s2>동사']);
  git(root, 'commit', '-qam', 'amend');
  await verify(root, base);
});
