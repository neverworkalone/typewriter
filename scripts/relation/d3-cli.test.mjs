// D3 (#12313, #12401): the deterministic Drop of confirmed Policy (`p`) Senses — no chunk, no model, no judgment. Spaced
// text-only Relations of a `p` source are dropped one by one; a `p` Sense of category 11 (reference-only gloss) loses every
// own-file Relation; a spaced lemma alone drops nothing. The shared relation-key contract is covered by `d1-cli.test.mjs`.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { AdmissionVerifyError } from './admission.mjs';
import { run } from './d3-cli.mjs';
import { RefineInputError } from './refine/core.mjs';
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
const record = (id, lemma, senses = 1, forms = [lemma], pos = ['noun'], glosses = []) => ({ id, lemma, search_forms: forms,
  senses: Array.from({ length: senses }, (_, index) => ({ id: `${id}-s${index + 1}`, pos: pos[index] ?? pos[0],
    gloss: glosses[index] ?? `${lemma} 뜻 ${index + 1}.` })) });
const idRow = (source, target) => ({ source_record_id: source.split('-')[0], source_sense_id: source,
  target_record_id: target.split('-')[0], target_sense_id: target, type: 'mood', relevance: 4, reverse_type: 'mood',
  reverse_relevance: 4, polish: true });
const textRow = (source, text) => ({ source_record_id: source.split('-')[0], source_sense_id: source, text,
  type: 'association', relevance: 5, polish: true });

// Confirmed `p` (POLICY): w1-s1 가공 비용 (spaced lemma), w2 가교마 (space in search_forms only), w3 가을것, w5 건축 면적
// (no Relation), w6 갈신스럽다 (reference-only gloss: category 11), w7 가락제지 (a reference with more text: kept).
const OWN = [record('w1', '가공 비용', 2), record('w2', '가교마', 1, ['가교마', '가교 마']), record('w3', '가을것'), record('w4', '물결'),
  record('w5', '건축 면적'), record('w6', '갈신스럽다', 1, ['갈신스럽다'], ['adjective'], ['→ 걸신스럽다.']),
  record('w7', '가락제지', 1, ['가락제지'], ['noun'], ['→ 가락덜이. ‘가락덜이’를 한자를 빌려서 쓴 말이다.'])];
const POLICY = new Set(['w1-s1', 'w2-s1', 'w3-s1', 'w5-s1', 'w6-s1', 'w7-s1']);
const A = idRow('w1-s1', 'w4-s1');          // spaced source lemma: an ID Link stays
const B = idRow('w3-s1', 'w1-s1');          // spaced target lemma: stays
const C = textRow('w1-s1', '비용');
const F = textRow('w3-s1', '가을 하늘');     // spaced text of a p source: dropped
const H = textRow('w4-s1', '물 위');         // spaced text of an s source: out of scope
const I = idRow('w4-s1', 'w6-s1');          // touches a category-11 Sense: dropped
const J = textRow('w6-s1', '걸신');          // category-11 source: dropped
const L = textRow('w6-s1', '걸신 들림');     // both rules: one drop, counted as text
const K = idRow('w7-s1', 'w4-s1');          // a reference with its own text: kept
const OUTSIDE = idRow('w2000-s1', 'w6-s1'); // another shard's own file: never read or changed
const ALL = [A, B, C, F, H, I, J, L, K];

async function repository(t, { relations = ALL, own = OWN, policy = POLICY } = {}) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-d3-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const filler = (prefix, count) => Array.from({ length: count }, (_, index) =>
    record(`w${prefix}${String(index).padStart(4, '0')}`, `표제${prefix}${index}`));
  const shards = { '001': [...own, ...filler(1, 1000 - own.length)], '002': [record('w2000', '별빛'), ...filler(2, 499)] };
  for (const directory of ['data/canonical', 'data/relations', 'data/relation-selection']) await mkdir(path.join(root, directory), { recursive: true });
  for (const [shard, records] of Object.entries(shards)) {
    await writeFile(path.join(root, `data/canonical/stdict-0${shard}.jsonl`), jsonl(records));
    await writeFile(path.join(root, `data/relation-selection/selection-${shard}.jsonl`), jsonl(records.flatMap((item) =>
      item.senses.map((sense) => ({ id: sense.id, d: policy.has(sense.id) ? 'p' : 's' })))));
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
const label = (row) => `${row.source_sense_id}>${row.target_sense_id ?? row.text}`;
const rows = async (root, shard = '001') => parseRelationJsonl(await readFile(path.join(root, `data/relations/relation-${shard}.jsonl`), 'utf8'))
  .map(label).sort();
const commit = (root, message = 'D3 001') => {
  const base = git(root, 'rev-parse', 'HEAD');
  git(root, 'switch', '-qc', `d3-${Date.now()}-${Math.random().toString(36).slice(2)}`);
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', message);
  return base;
};
const verify = (root, base) => cli(root, 'verify', '--shard', '001', '--base', base);
const writeOwn = (root, relations) => writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl(relations));

test('D3 drops spaced text-only Relations and category-11 Senses without a chunk, and keeps spaced ID Links', async (t) => {
  const root = await repository(t);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  assert.equal(prepared.chunk_count, 0, 'no chunk: D3 calls no model');
  assert.equal((await cli(root, 'read-chunk', '--shard', '001')).complete, true);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.deepEqual(applied.senses, { policy_senses: 6, touched: 4, no_relations: 2, forced_text_drops: 2, whole_drop_senses: 1,
    by_category: { 11: 1 }, removed_relations: 4, ai_tokens: 0 });
  assert.equal(applied.status, 'applied');
  assert.deepEqual(await rows(root), [A, B, C, H, K].map(label).sort());
  assert.deepEqual(await rows(root, '002'), [label(OUTSIDE)]);

  const report = await cli(root, 'report', '--shard', '001');
  assert.deepEqual([report.removed_relations, report.other_edits], [4, 0]);
  const base = commit(root);
  const verified = await verify(root, base);
  assert.deepEqual([verified.ok, verified.removed_relations, verified.kept_latest], [true, 4, 0]);
  const listed = await cli(root, 'decisions', '--shard', '001', '--base', base, '--senses', 'w6-s1,w3-s1');
  assert.deepEqual(listed.decisions.map((row) => [row.sense, row.verdict, row.category]), [['w6-s1', 'D', 11]]);
  assert.deepEqual(listed.rows.map((row) => [row.status, row.rule]).sort(),
    [['drop', 'category'], ['drop', 'category'], ['drop', 'text'], ['drop', 'text'], ['keep', null]]);
  const delta = path.join(root, '.warroom-scratch', 'amend.txt');
  await writeFile(delta, 'amend\nN w6-s1\n');
  await assert.rejects(cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta), (error) => error instanceof RefineInputError
    && /no judgment to amend/u.test(error.message));
});

test('D3 without anything to drop completes through the no-change path', async (t) => {
  const root = await repository(t, { relations: [A, B, C, H, K] });
  assert.equal((await cli(root, 'prepare', '--shard', '001')).chunk_count, 0);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.deepEqual([applied.status, applied.removed_relations, applied.senses.forced_text_drops], ['no-change', 0, 0]);
  assert.equal(git(root, 'status', '--porcelain', '--', 'data'), '');
});

test('D3 verify recomputes the rule from the base: a missing, unrelated or non-drop change fails', async (t) => {
  for (const [name, relations, expected] of [
    ['a spaced ID Link dropped for its space', [B, C, H, K], /w1-s1\|w4-s1: dropped, but no D3 rule drops it/u],
    ['a spaced text-only Relation kept', [A, B, C, F, H, K], /가을 하늘: planned by D3 \(text\) but not dropped/u],
    ['a category-11 Relation kept', [A, B, C, H, I, K], /w4-s1\|w6-s1: planned by D3 \(category\) but not dropped/u],
    ['a retyped Relation', [A, B, { ...C, relevance: 2 }, H, K], /only drops Relations \(set\)/u],
  ]) {
    const root = await repository(t);
    await writeOwn(root, relations);
    const base = commit(root, name);
    await assert.rejects(verify(root, base), (error) => error instanceof AdmissionVerifyError && error.family === 'd3-scope'
      && error.errors.some((line) => expected.test(line)), name);
  }
});

test('D3 only reads the own Relation file and changes no other file', async (t) => {
  const root = await repository(t);
  await cli(root, 'prepare', '--shard', '001');
  await cli(root, 'apply', '--shard', '001');
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl([]));
  const base = commit(root);
  await assert.rejects(verify(root, base), (error) => error instanceof AdmissionVerifyError
    && error.errors.some((line) => /relation-002\.jsonl: a D3 PR changes data\/relations\/relation-001\.jsonl only/u.test(line)));
});
