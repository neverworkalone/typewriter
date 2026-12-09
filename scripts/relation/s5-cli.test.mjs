// S5 (#12314, #12318): only what differs from Stage 4 — the confirmed `s` targets with a Relation, the per-Sense value
// judgment (`V <n> Y|N`) and its ADD authority in save, apply, amend and verify. The shared Polish contract (keys,
// replay, no-change, verify) is covered by `s4-cli.test.mjs`.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { AdmissionVerifyError } from './admission.mjs';
import { parseRelationJsonl, serializeRelationJsonl } from './persisted-jsonl.mjs';
import { RefineInputError } from './refine/core.mjs';
import { run } from './s5-cli.mjs';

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
const filler = (prefix, count) => Array.from({ length: count }, (_, index) => {
  const id = `w${prefix}${String(index).padStart(4, '0')}`;
  return { id, lemma: `표제${id}`, search_forms: [`표제${id}`], senses: [sense(`${id}-s1`, 'noun', `뜻:${id}.`)] };
});
const idRow = (source, target, type, relevance) => ({ source_record_id: source.split('-')[0], source_sense_id: source,
  target_record_id: target.split('-')[0], target_sense_id: target, type, relevance, reverse_type: type, reverse_relevance: relevance, polish: true });
const textRow = (source, text, type, relevance) => ({ source_record_id: source.split('-')[0], source_sense_id: source, text, type,
  relevance, polish: true });

// Shard 001: 고요 (s1 `s`, s2 `p`), 물결 (`s`, only a reverse Relation), 흐르다 (`s`), 잔잔하다 (`p`), 쓸쓸하다 (`s`, no Relation),
// 파도 (`s` with a Relation of shard 002 only), 고요함 (`e`). Shard 002: 별빛 (`p`).
const SELECT = { 'w1-s1': 's', 'w3-s1': 's', 'w4-s1': 's', 'w6-s1': 's', 'w7-s1': 's', 'w8-s1': 'e' };
const RELATIONS_001 = [
  idRow('w1-s1', 'w3-s1', 'scene', 4),
  idRow('w1-s1', 'w2000-s1', 'mood', 3),
  idRow('w4-s1', 'w5-s1', 'action', 5),
  textRow('w4-s1', '흘러감', 'association', 6),
  idRow('w1-s2', 'w5-s1', 'near', 5),
];
const RELATIONS_002 = [idRow('w2000-s1', 'w7-s1', 'sensory', 5)];

async function repository(t, { select = SELECT, relations = RELATIONS_001 } = {}) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-s5-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const own = [
    { id: 'w1', lemma: '고요', search_forms: ['고요'], senses: [sense('w1-s1', 'noun', '조용하고 잠잠한 상태.'), sense('w1-s2', 'noun', '바람이 없는 상태.')] },
    { id: 'w3', lemma: '물결', search_forms: ['물결'], senses: [sense('w3-s1', 'noun', '물이 움직여 오르내리는 모양.')] },
    { id: 'w4', lemma: '흐르다', search_forms: ['흐르다'], senses: [sense('w4-s1', 'verb', '물이 낮은 곳으로 내려가다.')] },
    { id: 'w5', lemma: '잔잔하다', search_forms: ['잔잔하다'], senses: [sense('w5-s1', 'adjective', '물결이 일지 않고 조용하다.')] },
    { id: 'w6', lemma: '쓸쓸하다', search_forms: ['쓸쓸하다'], senses: [sense('w6-s1', 'adjective', '외롭고 적적하다.')] },
    { id: 'w7', lemma: '파도', search_forms: ['파도'], senses: [sense('w7-s1', 'noun', '바다의 큰 물결.')] },
    { id: 'w8', lemma: '고요함', search_forms: ['고요함'], senses: [sense('w8-s1', 'noun', '고요한 상태.')] },
  ];
  const shards = { '001': [...own, ...filler(1, 1000 - own.length)],
    '002': [{ id: 'w2000', lemma: '별빛', search_forms: ['별빛'], senses: [sense('w2000-s1', 'noun', '별의 빛.')] }, ...filler(2, 499)] };
  for (const directory of ['data/canonical', 'data/relations', 'data/relation-selection']) await mkdir(path.join(root, directory), { recursive: true });
  for (const [shard, records] of Object.entries(shards)) {
    await writeFile(path.join(root, `data/canonical/stdict-0${shard}.jsonl`), jsonl(records));
    await writeFile(path.join(root, `data/relation-selection/selection-${shard}.jsonl`), jsonl(records.flatMap((record) =>
      record.senses.map((item) => ({ id: item.id, d: select[item.id] ?? 'p' })))));
  }
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl(relations));
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl(RELATIONS_002));
  git(root, 'init', '-q', '--initial-branch=master');
  git(root, 'config', 'user.name', 'Typewriter Test');
  git(root, 'config', 'user.email', 'test@example.invalid');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'baseline');
  return root;
}

const cli = (root, ...argv) => quiet(() => run(argv, { root }));
const relations = async (root, shard = '001') => parseRelationJsonl(await readFile(path.join(root, `data/relations/relation-${shard}.jsonl`), 'utf8'));
const keys = async (root, shard = '001') => (await relations(root, shard)).map((row) => `${row.source_sense_id}>${row.target_sense_id ?? row.text}`).sort();
const num = (view, senseId) => view.senses.find((entry) => entry.sense_id === senseId).n;
const rel = (view, senseId, label) => view.senses.find((entry) => entry.sense_id === senseId)
  .relations.find((relation) => (relation.lemma ?? relation.text) === label).n;

async function answer(root, lines, { chunk = '001' } = {}) {
  const view = await cli(root, 'read-chunk', '--shard', '001', '--chunk', chunk);
  const file = path.join(root, '.warroom-scratch', `answer-${chunk}.txt`);
  await mkdir(path.dirname(file), { recursive: true });
  await writeFile(file, `${[`chunk ${chunk}`, ...lines(view)].join('\n')}\n`);
  return cli(root, 'save-chunk', '--shard', '001', '--chunk', chunk, '--in', file, '--expect-view-sha256', view.view_sha256);
}
// The default values: 고요 Y, 물결 N, 흐르다 N.
const values = (view, yes = ['w1-s1']) => ['w1-s1', 'w3-s1', 'w4-s1'].map((id) => `V ${num(view, id)} ${yes.includes(id) ? 'Y' : 'N'}`);
const finish = async (root) => {
  const applied = await cli(root, 'apply', '--shard', '001');
  const base = git(root, 'rev-parse', 'HEAD');
  git(root, 'switch', '-qc', 's5-001');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'S5 001');
  return { applied, base };
};

test('S5 shows only confirmed s Senses with a Relation, reverse-only ones included, and counts the rest as no_relations', async (t) => {
  const root = await repository(t);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  assert.equal(prepared.chunk_count, 1);
  const view = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001');
  // 고요 s1 (forward), 물결 (reverse only), 흐르다, 파도 (a Relation of shard 002 only); not 쓸쓸하다 (none), p or e.
  assert.deepEqual(view.senses.map((entry) => entry.sense_id), ['w1-s1', 'w3-s1', 'w4-s1', 'w7-s1']);
  assert.deepEqual(view.senses.find((entry) => entry.sense_id === 'w3-s1').relations.map((relation) => relation.dir), ['R']);
  await answer(root, (current) => [...values(current), `V ${num(current, 'w7-s1')} N`]);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.status, 'no-change');
  assert.deepEqual(applied.selection, { p: 995, s: 5, e: 1 });
  assert.deepEqual([applied.senses.targets, applied.senses.no_relations, applied.senses.value], [4, 1, { yes: 1, no: 3 }]);
});

test('S5 refuses an answer without exactly one value judgment per shown Sense', async (t) => {
  const root = await repository(t);
  await cli(root, 'prepare', '--shard', '001');
  await assert.rejects(answer(root, () => ['none']), /has no value judgment for Sense 1/u);
  await assert.rejects(answer(root, (view) => [...values(view).slice(1), 'none']), /no value judgment for Sense 1/u);
  await assert.rejects(answer(root, (view) => [...values(view), 'V 1 N', 'none']), /more than once/u);
  await assert.rejects(answer(root, (view) => [...values(view), 'V 9 Y']), /invalid value line/u);
  await assert.rejects(answer(root, (view) => [...values(view), 'V 1 maybe']), /invalid value line/u);
  await assert.rejects(answer(root, (view) => [...values(view), `V ${num(view, 'w7-s1')} N`, `P w1`]), /also has a value line/u);
});

test('S5 allows an Add only from a Sense judged Y, whatever the other end is, and never blocks Drop or Set', async (t) => {
  const root = await repository(t);
  await cli(root, 'prepare', '--shard', '001');
  const saved = await answer(root, (view) => [...values(view, ['w1-s1', 'w4-s1']), `V ${num(view, 'w7-s1')} N`,
    `A ${num(view, 'w1-s1')} w4-s1 near 4`,                          // Y source, other end a Sense judged Y or N: allowed
    `A ${num(view, 'w4-s1')} w3-s1 scene 4`,                         // Y source to a N Sense: allowed
    `A ${num(view, 'w3-s1')} "잔물결" near 3`,                       // N source: discarded
    `A ${num(view, 'w7-s1')} "너울" near 3`,                         // N source: discarded
    `C ${rel(view, 'w1-s1', '물결')} mood 2`,                        // Set: always
    `D ${rel(view, 'w4-s1', '흘러감')}`]);
  assert.equal(saved.added, 2);
  assert.equal(saved.discarded.length, 2);
  assert.ok(saved.discarded.every((line) => /needs a Sense judged Y/u.test(line)));
  const { applied, base } = await finish(root);
  assert.deepEqual(applied.edits, { add: 2, drop: 1, set: 1 });
  assert.deepEqual(applied.senses.value, { yes: 2, no: 2 });
  assert.deepEqual(await keys(root), ['w1-s1>w2000-s1', 'w1-s1>w3-s1', 'w1-s1>w4-s1', 'w1-s2>w5-s1', 'w4-s1>w3-s1', 'w4-s1>w5-s1']);
  const verified = await cli(root, 'verify', '--shard', '001', '--base', base);
  assert.equal(verified.adds, 2);
  // The judgments may come from the batch worktree.
  assert.equal((await cli(root, 'verify', '--shard', '001', '--base', base, '--judgments', root)).ok, true);
});

test('S5 lets a Sense judged N rebind or move a Relation to the same expression, but not to another one', async (t) => {
  const root = await repository(t);
  await cli(root, 'prepare', '--shard', '001');
  const saved = await answer(root, (view) => [...values(view, []), `V ${num(view, 'w7-s1')} N`,
    `B ${rel(view, 'w1-s1', '물결')} "물결"`,                          // ID -> text of the same surface: allowed
    `B ${rel(view, 'w4-s1', '잔잔하다')} "파도" action 5`,             // another expression: a new Add in disguise
    `M ${rel(view, 'w1-s1', '별빛')} w1-s2`]);                         // same Relation, sibling Sense of the record: allowed
  assert.deepEqual([saved.rebound, saved.discarded.length], [2, 1]);
  assert.match(saved.discarded[0], /must keep the same expression/u);
  const { applied, base } = await finish(root);
  assert.equal(applied.edits.add, 2);
  assert.deepEqual(await keys(root), ['w1-s1>물결', 'w1-s2>w2000-s1', 'w1-s2>w5-s1', 'w4-s1>w5-s1', 'w4-s1>흘러감']);
  assert.equal((await cli(root, 'verify', '--shard', '001', '--base', base)).adds, 2);
});

test('S5 apply, amend and verify refuse an Add the judgments do not permit', async (t) => {
  const root = await repository(t);
  await cli(root, 'prepare', '--shard', '001');
  await answer(root, (view) => [...values(view), `V ${num(view, 'w7-s1')} N`, `A ${num(view, 'w1-s1')} "고즈넉" near 4`]);
  const checkpoint = path.join(root, '.warroom-scratch/relation-s5-001.json');
  const saved = await readFile(checkpoint, 'utf8');

  // apply: the judgment of the adding Sense turned to N after the save (a hand-edited checkpoint).
  const edited = JSON.parse(saved);
  Object.assign(edited.decisions.find((decision) => decision.sense === 'w1-s1' && decision.action === 'value_yes'), { action: 'value_no' });
  await writeFile(checkpoint, `${JSON.stringify(edited)}\n`);
  await assert.rejects(cli(root, 'apply', '--shard', '001'), (error) => error instanceof RefineInputError && /Add without value authority/u.test(error.message));
  await writeFile(checkpoint, saved);

  const { base } = await finish(root);
  await cli(root, 'verify', '--shard', '001', '--base', base);
  const amend = async (...lines) => {
    const file = path.join(root, '.warroom-scratch/amend.txt');
    await writeFile(file, `${['amend', ...lines].join('\n')}\n`);
    return cli(root, 'amend', '--shard', '001', '--base', base, '--in', file);
  };
  // amend: a new Add from a Sense judged N is refused; from the Y Sense it is allowed.
  await assert.rejects(amend('A w4-s1 "흐름" near 3'), (error) => error instanceof RefineInputError && /Add without value authority/u.test(error.message));
  await amend('A w1-s1 "고요함" near 3');
  git(root, 'commit', '-qam', 'amend');
  await cli(root, 'verify', '--shard', '001', '--base', base);

  // verify: a PR Add the saved judgments do not permit, committed by hand.
  const rows = await relations(root);
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([...rows, textRow('w4-s1', '여울', 'near', 3)]));
  git(root, 'commit', '-qam', 'hand edit');
  await assert.rejects(cli(root, 'verify', '--shard', '001', '--base', base),
    (error) => error instanceof AdmissionVerifyError && error.family === 's5-judgments' && /w4-s1: N/u.test(error.errors.join()));
});

test('S5 with no target that still has a Relation prepares no chunk and uses the no-change path', async (t) => {
  const root = await repository(t, { select: { 'w6-s1': 's', 'w8-s1': 'e' } });
  assert.equal((await cli(root, 'prepare', '--shard', '001')).chunk_count, 0);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.status, 'no-change');
  assert.deepEqual([applied.senses.targets, applied.senses.no_relations], [0, 1]);
  assert.equal(git(root, 'status', '--porcelain', '--', 'data'), '');
});
