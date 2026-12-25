import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { run } from './d5-cli.mjs';
import { salvageDecisions } from './refine/rules/d5.mjs';

// #13994 examples: 웃다/기쁘다 families (same root) and 회복, with a reverse row in an opendict shard (430).
const record = (id, lemma, senses) => ({ id, lemma, search_forms: [lemma],
  senses: senses.map(([pos, gloss], index) => ({ id: `${id}-s${index + 1}`, pos, gloss })) });
const SHARDS = {
  'stdict-0001': [record('w1', '조롱하다', [['verb', '비웃거나 깔보면서 놀리다.']]), record('w2', '즐겁다', [['adjective', '마음이 흐뭇하다.']])],
  'stdict-0002': [record('w3', '웃다', [['verb', '웃음을 짓다.']]), record('w4', '웃음', [['noun', '웃는 일.']]),
    record('w5', '비웃음', [['noun', '비웃는 일.']]), record('w6', '기쁘다', [['adjective', '흐뭇하다.']]), record('w7', '기쁨', [['noun', '기쁜 마음.']])],
  'opendict-0430': [record('w8', '헛웃음', [['noun', '어이없는 웃음.']])],
};
const link = (a, b, extra = {}) => ({ id: a, sid: `${a}-s1`, tid: b, tsid: `${b}-s1`, tp: 'near', rv: 2, ...extra });
const text = (id, tt) => ({ id, sid: `${id}-s1`, tt, tp: 'scene', rv: 4 });
// 조롱하다 sees 웃다, 웃음, 비웃음, text 비웃다 and (reverse, from 430) 헛웃음; 즐겁다 sees 기쁘다, 기쁨.
const RELATIONS = {
  '001': [link('w1', 'w3'), link('w1', 'w4'), link('w1', 'w5'), text('w1', '비웃다'), link('w2', 'w6'), link('w2', 'w7', { hd: 'r' })],
  '430': [link('w8', 'w1')],
};
const jsonl = (rows) => rows.map((row) => `${JSON.stringify(row)}\n`).join('');
const file = (shard) => `data/relations/relation-${shard}.jsonl`;

async function repository(t) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-d5-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  for (const directory of ['data/canonical', 'data/relations', 'data/relation-drops']) await mkdir(path.join(root, directory), { recursive: true });
  for (const [name, rows] of Object.entries(SHARDS)) await writeFile(path.join(root, `data/canonical/${name}.jsonl`), jsonl(rows));
  for (const [shard, rows] of Object.entries(RELATIONS)) await writeFile(path.join(root, file(shard)), jsonl(rows));
  await writeFile(path.join(root, '.gitignore'), '.warroom-scratch/\n');
  const git = (...args) => execFileSync('git', args, { cwd: root, encoding: 'utf8' }).trim();
  git('init', '-q', '-b', 'master');
  git('config', 'user.email', 'd5@example.test');
  git('config', 'user.name', 'd5');
  const commit = (message) => { git('add', '-A'); git('commit', '-q', '-m', message); return git('rev-parse', 'HEAD'); };
  const base = commit('base');
  const cli = async (...argv) => {
    // The CLI prints its result as a string; the test runner's own binary events still go through.
    const { write } = process.stdout;
    process.stdout.write = (chunk, ...rest) => (typeof chunk === 'string' ? true : write.call(process.stdout, chunk, ...rest));
    try { return await run(argv, { root }); } finally { process.stdout.write = write; }
  };
  const input = async (name, body) => {
    const target = path.join(root, '.warroom-scratch', name);
    await mkdir(path.dirname(target), { recursive: true });
    await writeFile(target, body);
    return target;
  };
  const read = (shard) => readFile(path.join(root, file(shard)), 'utf8');
  return { root, git, commit, base, cli, input, read };
}

// The answer by related headword or text: D5-01 for the same root as the headword, D5-02 for the list's other duplicates.
async function answer(repo, { keep = false } = {}) {
  const view = await repo.cli('read-chunk', '--shard', '001', '--chunk', '001');
  const relations = view.senses.flatMap((sense) => sense.relations);
  const n = (name) => relations.find((relation) => (relation.lemma ?? relation.text) === name).n;
  return { view, n, body: keep ? `chunk 001\nN ${view.senses.map((sense) => sense.n).join(' ')}\n`
    : `chunk 001\nD ${n('웃음')} D5-02\nD ${n('비웃음')} D5-02\nD ${n('비웃다')} D5-02\nD ${n('헛웃음')} D5-02\nD ${n('기쁨')} D5-02\nEND\n` };
}

test('D5 shows every approved direction of a Sense and refuses a partial or empty judgment', async (t) => {
  const repo = await repository(t);
  assert.equal((await repo.cli('prepare', '--shard', '001')).relation_count, 7);
  const { view, n } = await answer(repo);
  assert.deepEqual(view.senses.map((sense) => sense.relations.map((relation) => relation.lemma ?? relation.text)),
    [['웃다', '웃음', '비웃음', '비웃다', '헛웃음'], ['기쁘다', '기쁨']]);
  assert.match(view.prompt_view, /\tnear\t2\t헛웃음\tnoun\t어이없는 웃음\./u);
  const save = async (body) => repo.cli('save-chunk', '--shard', '001', '--in', await repo.input('answer.txt', body));
  const all = [1, 2, 3, 4, 5].map((index) => `D ${index} D5-02`).join('\n');
  for (const [body, refusal] of [
    ['chunk 001\nN 1\n', /no verdict for Sense 2/u],
    ['chunk 001\nN 1 2\nN 1\n', /more than once/u],
    [`chunk 001\nD ${n('웃음')} D5-02\nN 1 2\n`, /more than once/u],
    [`chunk 001\n${all}\nN 2\n`, /keeps no representative/u],
    ['chunk 001\nD 99 D5-01\nN 1 2\n', /unknown relation/u],
  ]) await assert.rejects(save(body), refusal);
  // Every Sense shown, but no END: the D lists may be cut, so the save refuses and only the N Sense is kept.
  const open = `chunk 001\nD ${n('웃음')} D5-02\nN 2\n`;
  await assert.rejects(save(open), /has D lines but no END/u);
  // D lines come in any order, so only a closing END proves a D list whole, for a first answer and for a reply.
  const salvage = async (body, keep = null) => repo.cli('salvage-chunk', '--shard', '001', '--chunk', '001',
    '--expect-view-sha256', view.view_sha256, '--in', await repo.input('cut.txt', body),
    ...(keep === null ? [] : ['--keep', await repo.input('kept.txt', keep)]));
  const cut = await salvage(`chunk 001\nD ${n('웃음')} D5-02\n`);
  assert.deepEqual([cut.text, cut.unresolved], ['chunk 001\nEND\n', [1, 2]]);
  const first = await salvage(`chunk 001\nD ${n('웃음')} D5-02\nN 2\n`);
  assert.deepEqual([first.text, first.unresolved], ['chunk 001\nN 2\nEND\n', [1]]);
  // The reply for Sense 1 stops before its second D line: nothing of Sense 1 is joined, and the save refuses.
  const short = await salvage(`chunk 001\nD ${n('웃음')} D5-02\n`, first.text);
  assert.deepEqual([short.text, short.unresolved], ['chunk 001\nN 2\nEND\n', [1]]);
  await assert.rejects(save(short.text), /no verdict for Sense 1/u);
  // The whole reply is joined and saved; its text settles the same again.
  const joined = await salvage(`chunk 001\nD ${n('웃음')} D5-02\nD ${n('비웃음')} D5-02\nEND\n`, first.text);
  assert.deepEqual([joined.text, joined.unresolved], [`chunk 001\nD ${n('웃음')} D5-02\nD ${n('비웃음')} D5-02\nN 2\nEND\n`, []]);
  assert.equal((await salvage(joined.text)).text, joined.text);
  // An answer cut inside a Sense number settles nothing for the shorter number.
  const many = { chunk: '001', senses: Array.from({ length: 12 }, (_, index) => ({ n: index + 1, relations: [] })) };
  assert.equal(salvageDecisions('chunk 001\nN 2 1\n', many).text, 'chunk 001\nN 2\nEND\n');
  assert.equal((await save(joined.text)).d5_02, 2);
  // A closed answer is saved as it is, its P line included.
  const other = await repository(t);
  await other.cli('prepare', '--shard', '001');
  const closed = await other.input('closed.txt', `chunk 001\nD ${n('웃음')} D5-02\nP w2\nEND\n`);
  assert.equal((await other.cli('save-chunk', '--shard', '001', '--in', closed)).policy_skipped, 1);

  await repo.cli('prepare', '--shard', '430');
  assert.equal((await repo.cli('read-chunk', '--shard', '430', '--chunk', '001')).relation_count, 1);
});

test('D5 apply: D5-01 deletes the link, D5-02 hides one direction; verify, amend and replay keep exactly the judgments', async (t) => {
  const repo = await repository(t);
  const { base, cli, git, read } = repo;
  await cli('prepare', '--shard', '001');
  const { view, n } = await answer(repo);
  // 조롱하다 keeps 웃다; its other duplicates go from this search only. 즐겁다 drops 기쁨 (already one-way: deleted).
  const body = (await answer(repo)).body.replace(`D ${n('헛웃음')} D5-02`, `D ${n('헛웃음')} D5-01`);
  await cli('save-chunk', '--shard', '001', '--in', await repo.input('answer.txt', body));
  const applied = await cli('apply', '--shard', '001');
  assert.equal(view.senses.length, 2);
  assert.deepEqual([applied.senses.d5_01, applied.senses.d5_02, applied.senses.kept], [1, 4, 2]);
  // 헛웃음 (D5-01), text 비웃다 and the already one-way 기쁨 row are deleted; 웃음 and 비웃음 keep their reverse search.
  assert.deepEqual([applied.deleted_rows, applied.hidden_directions], [3, 2]);
  assert.equal(await read('001'), jsonl([link('w1', 'w3'), link('w1', 'w4', { hd: 'f' }), link('w1', 'w5', { hd: 'f' }), link('w2', 'w6')]));
  assert.equal(await read('430'), '');
  const data = repo.commit('D5 001');
  assert.equal((await cli('verify', '--shard', '001', '--base', base)).removed_relations, 3);

  // A change no judgment names fails verify.
  await writeFile(path.join(repo.root, file('001')), (await read('001')).replace('"rv":2', '"rv":3'));
  repo.commit('unrelated edit');
  await assert.rejects(cli('verify', '--shard', '001', '--base', base), /verify failed/u);
  git('reset', '-q', '--hard', data);

  // A gloss the model was shown changed afterwards: neither verify nor amend trusts the judgments.
  await regloss(repo);
  const reworded = repo.commit('gloss edit');
  for (const argv of [['verify', '--shard', '001', '--base', reworded],
    ['amend', '--shard', '001', '--base', reworded, '--in', await repo.input('amend.txt', 'amend\nN w1-s1\n')]]) {
    await assert.rejects(cli(...argv), /Canonical context changed[^]*w4-s1/u);
  }
  git('reset', '-q', '--hard', data);

  // amend: keep 조롱하다's whole list after all; the data is rebuilt from the base.
  await cli('amend', '--shard', '001', '--base', base, '--in', await repo.input('amend.txt', 'amend\nN w1-s1\n'));
  assert.equal(await read('430'), jsonl([link('w8', 'w1')]));
  assert.equal(await read('001'), jsonl(RELATIONS['001'].filter((row) => row.tsid !== 'w7-s1')));
  repo.commit('amend');
  assert.equal((await cli('verify', '--shard', '001', '--base', base)).ok, true);
});

// 웃음's gloss, shown as a related Sense of 조롱하다, is reworded.
async function regloss({ root }) {
  const target = path.join(root, 'data/canonical/stdict-0002.jsonl');
  await writeFile(target, (await readFile(target, 'utf8')).replace('웃는 일.', '소리 내어 웃는 일.'));
}

test('D5 apply stops when the judged Canonical context changed', async (t) => {
  const repo = await repository(t);
  const { base, cli, read } = repo;
  await cli('prepare', '--shard', '001');
  await cli('save-chunk', '--shard', '001', '--in', await repo.input('answer.txt', (await answer(repo)).body));
  await regloss(repo);
  repo.commit('gloss edit');
  const before = await read('001');
  for (const extra of [[], ['--base', base]]) {
    await assert.rejects(cli('apply', '--shard', '001', ...extra), /Canonical context changed[^]*w4-s1/u);
  }
  await assert.rejects(cli('apply', '--shard', '001', '--base', 'a'.repeat(40)), /not an ancestor/u);
  assert.equal(await read('001'), before);
});

test('D5 replay merges both DROPs of one pair and restores nothing the latest data removed', async (t) => {
  const repo = await repository(t);
  const { base, cli, git, read } = repo;
  await cli('prepare', '--shard', '001');
  await cli('save-chunk', '--shard', '001', '--in', await repo.input('answer.txt', (await answer(repo)).body));
  // Meanwhile 웃음's own search hid 조롱하다 (the other direction of one pair), 웃다's link was deleted.
  await writeFile(path.join(repo.root, file('001')), jsonl(RELATIONS['001']
    .filter((row) => row.tsid !== 'w3-s1').map((row) => (row.tsid === 'w4-s1' ? { ...row, hd: 'r' }
      : row.tsid === 'w5-s1' ? { ...row, rv: 6 } : row.tt ? { ...row, rv: 5 } : row))));
  const latest = repo.commit('latest approved');
  const applied = await cli('apply', '--shard', '001', '--base', base);
  // 웃음 is hidden both ways, so deleted; 비웃음 is hidden at its latest tier; the retiered text row is not deleted.
  assert.equal(await read('001'), jsonl([link('w1', 'w5', { rv: 6, hd: 'f' }), { ...text('w1', '비웃다'), rv: 5 }, link('w2', 'w6')]));
  assert.equal(await read('430'), jsonl([link('w8', 'w1', { hd: 'r' })]));
  assert.deepEqual(applied.replay_conflicts.map((conflict) => conflict.key), ['t|w1-s1|비웃다']);
  repo.commit('D5 001 replayed');
  assert.equal((await cli('verify', '--shard', '001', '--base', latest)).ok, true);
  assert.equal(git('diff', '--name-only', latest, 'HEAD'), [file('001'), file('430')].join('\n'));
});
