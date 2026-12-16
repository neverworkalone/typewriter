// D4 (#13329, #13330): Link Repair of the shard's own text-only Relations. The CLI drops spaced texts; the model binds a
// row to an exact Sense (a shown candidate or the official lookup of a restored form), drops a mis-joined phrase or keeps
// it; apply settles self-references, duplicates and blocked bindings and converts the rest (same type and tier), own file
// only. The shared relation-key contract (latest approved keys, replay) is covered by `d1-cli.test.mjs`.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { AdmissionVerifyError } from './admission.mjs';
import { run } from './d4-cli.mjs';
import { RefineInputError } from './refine/core.mjs';
import { parseRelationJsonl, serializeRelationJsonl } from './persisted-jsonl.mjs';
import { loadCanonical } from './polish-cli.mjs';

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
const record = (id, lemma, pos = ['noun'], glosses = [], extra = {}) => ({ id, record_type: 'entry', lemma, search_forms: [lemma],
  senses: (glosses.length ? glosses : [`${lemma}의 뜻.`]).map((gloss, index) => ({ id: `${id}-s${index + 1}`, pos: pos[index] ?? pos[0], gloss })),
  ...extra });
const idRow = (source, target, type = 'near', relevance = 3) => ({ source_record_id: source.split('-')[0], source_sense_id: source,
  target_record_id: target.split('-')[0], target_sense_id: target, type, relevance, reverse_type: type, reverse_relevance: relevance, polish: true });
const textRow = (source, text, type = 'association', relevance = 5) => ({ source_record_id: source.split('-')[0], source_sense_id: source,
  text, type, relevance, polish: true });

const OWN = [
  record('w1', '고요'), record('w2', '쓸쓸하다', ['adjective'], ['외롭고 적적하다.', '날씨가 으스스하고 차갑다.']),
  record('w3', '새벽'), record('w4', '고요하다', ['adjective']), record('w5', '침묵'), record('w6', '읽다', ['verb'], ['글을 보다.']),
  record('w7', '가을 하늘'),
];
const OTHER = [record('w2000', '별빛'), record('w2001', '달빛')];
const EXCLUDED = new Set(['w5-s1']);
const ID = idRow('w1-s1', 'w4-s1');
const ROWS = {
  spaced: textRow('w1-s1', '고요한 밤'),
  direct: textRow('w1-s1', '새벽', 'scene', 4),
  restored: textRow('w1-s1', '쓸쓸함', 'mood', 2),
  search: textRow('w3-s1', '읽는', 'action', 3),
  joined: textRow('w1-s1', '너따위'),
  kept: textRow('w1-s1', '멍때리다'),
  self: textRow('w2-s1', '쓸쓸함'),
  duplicate: textRow('w1-s1', '별빛'),
  excluded: textRow('w1-s1', '침묵'),
  action: textRow('w3-s1', '달빛', 'action', 2),
  spacing: textRow('w1-s1', '가을하늘'),
};
const OUTSIDE = idRow('w2000-s1', 'w1-s1');   // the reverse of the duplicate binding, stored in shard 002

async function repository(t, { relations = [ID, ...Object.values(ROWS)], outside = [OUTSIDE] } = {}) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-d4-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const filler = (prefix, count) => Array.from({ length: count }, (_, index) => record(`w${prefix}${String(index).padStart(4, '0')}`, `표제${prefix}${index}`));
  const shards = { '001': [...OWN, ...filler(1, 1000 - OWN.length)], '002': [...OTHER, ...filler(2, 500 - OTHER.length)] };
  for (const directory of ['data/canonical', 'data/relations', 'data/relation-selection']) await mkdir(path.join(root, directory), { recursive: true });
  for (const [shard, records] of Object.entries(shards)) {
    await writeFile(path.join(root, `data/canonical/stdict-0${shard}.jsonl`), jsonl(records));
    await writeFile(path.join(root, `data/relation-selection/selection-${shard}.jsonl`), jsonl(records.flatMap((item) =>
      item.senses.map((sense) => ({ id: sense.id, d: EXCLUDED.has(sense.id) ? 'e' : 's' })))));
  }
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl(relations));
  await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl(outside));
  git(root, 'init', '-q', '--initial-branch=master');
  git(root, 'config', 'user.name', 'Typewriter Test');
  git(root, 'config', 'user.email', 'test@example.invalid');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'baseline');
  return root;
}

const cli = (root, ...argv) => quiet(() => run(argv, { root }));
const label = (row) => `${row.source_sense_id}>${row.target_sense_id ?? row.text}:${row.type}:${row.relevance}`;
const rows = async (root, shard = '001') => parseRelationJsonl(await readFile(path.join(root, `data/relations/relation-${shard}.jsonl`), 'utf8'))
  .map(label).sort();
const commit = (root, message = 'D4 001') => {
  const base = git(root, 'rev-parse', 'HEAD');
  git(root, 'switch', '-qc', `d4-${Date.now()}-${Math.random().toString(36).slice(2)}`);
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', message);
  return base;
};
const scratch = (root, name) => path.join(root, '.warroom-scratch', name);

/** The chunk answer: `verdicts` maps `<source>|<text>` to a verdict line with `#` for the shown row number. */
async function answer(root, verdicts) {
  const view = await cli(root, 'read-chunk', '--shard', '001', '--chunk', '001');
  const lines = view.senses.map((entry) => verdicts[`${entry.sense_id}|${entry.text}`].replaceAll('#', String(entry.n)));
  const file = scratch(root, 'answer.txt');
  await writeFile(file, `chunk 001\n${lines.join('\n')}\n`);
  return { view, file };
}

const VERDICTS = {
  'w1-s1|새벽': 'L # w3-s1',
  'w1-s1|쓸쓸함': 'L # w2-s1 쓸쓸하다',
  'w3-s1|읽는': 'L # w6-s1',
  'w1-s1|너따위': 'X #',
  'w1-s1|멍때리다': 'K #',
  'w2-s1|쓸쓸함': 'L # w2-s2 쓸쓸하다',
  'w1-s1|별빛': 'L # w2000-s1',
  'w1-s1|침묵': 'L # w5-s1',
  'w3-s1|달빛': 'L # w2001-s1',
  'w1-s1|가을하늘': 'L # w7-s1 가을 하늘',
};

test('D4 drops spaced texts, binds by the official lookup and settles every row of its own file', async (t) => {
  const root = await repository(t);
  const prepared = await cli(root, 'prepare', '--shard', '001');
  assert.equal(prepared.chunk_count, 1);
  const { view, file } = await answer(root, VERDICTS);
  assert.equal(view.sense_count, 10, 'the spaced row is the CLI drop and is never shown');
  const shown = Object.fromEntries(view.senses.map((entry) => [`${entry.sense_id}|${entry.text}`,
    entry.candidates.map((candidate) => `${candidate.origin}:${candidate.sense_id}`)]));
  assert.deepEqual(shown['w1-s1|새벽'], ['d:w3-s1']);
  assert.deepEqual(shown['w3-s1|읽는'], ['s:w6-s1'], 'the product generated search form');
  assert.deepEqual(shown['w1-s1|쓸쓸함'], [], 'a restored form is looked up by the model, not shown');
  assert.match(view.prompt_view, /^chunk 001\/001 rows 10\nW\t고요\t-\nS\tnoun\t고요의 뜻\.\nT1\t/u);

  const lookup = await cli(root, 'lookup', '--text', '쓸쓸하다');
  assert.match(lookup, /^Q\t쓸쓸하다\nC\td\tw2-s1\t쓸쓸하다\tadjective\t외롭고 적적하다\.\nC\td\tw2-s2\t/u);
  const saved = await cli(root, 'save-chunk', '--shard', '001', '--chunk', '001', '--in', file, '--expect-view-sha256', view.view_sha256);
  assert.deepEqual([saved.linked, saved.joined, saved.kept], [8, 1, 1]);

  const applied = await cli(root, 'apply', '--shard', '001');
  assert.equal(applied.status, 'applied');
  assert.deepEqual(applied.senses, { text_only: 11, spaced: 1, joined: 1, linked_direct: 1, linked_search: 1, linked_restored: 1,
    self: 1, duplicate: 1, kept: 1, blocked_spacing: 1, blocked_excluded: 1, blocked_action: 1, policy_skipped: 0, withdrawn: 0,
    unjudged: 0, linked: 3, removed_relations: 7, added_relations: 3 });
  assert.deepEqual(await rows(root), [ID, ROWS.kept, ROWS.excluded, ROWS.action, ROWS.spacing,
    idRow('w1-s1', 'w3-s1', 'scene', 4), idRow('w1-s1', 'w2-s1', 'mood', 2), idRow('w3-s1', 'w6-s1', 'action', 3)].map(label).sort(),
  'conversions keep the type and tier; blocked and kept rows stay text-only');
  assert.deepEqual(await rows(root, '002'), [label(OUTSIDE)], 'another shard is read, never written');

  const base = commit(root);
  const verified = await cli(root, 'verify', '--shard', '001', '--base', base);
  assert.deepEqual([verified.ok, verified.removed_relations, verified.added_relations, verified.kept_latest], [true, 7, 3, 0]);
  const listed = await cli(root, 'decisions', '--shard', '001', '--base', base, '--senses', 'w3-s1');
  assert.deepEqual(listed.rows.map((row) => [row.text, row.fate, row.verdict, row.target.lemma]).sort(),
    [['달빛', 'blocked_action', 'L', '달빛'], ['읽는', 'linked_search', 'L', '읽다']]);
  assert.equal(listed.decisions.length, 11);
});

test('D4 refuses an unbindable answer whole and recovers the settled rows', async (t) => {
  const root = await repository(t);
  await cli(root, 'prepare', '--shard', '001');
  const { view, file } = await answer(root, { ...VERDICTS, 'w1-s1|쓸쓸함': 'L # w2-s1', 'w1-s1|멍때리다': 'K #\nX #' });
  await assert.rejects(cli(root, 'save-chunk', '--shard', '001', '--chunk', '001', '--in', file, '--expect-view-sha256', view.view_sha256),
    /D4 chunk 001 (?:L names a Sense outside the official lookup|judges row \d+ more than once)/u);
  const salvaged = await cli(root, 'salvage-chunk', '--shard', '001', '--chunk', '001', '--in', file, '--expect-view-sha256', view.view_sha256);
  const open = view.senses.filter((entry) => ['쓸쓸함', '멍때리다'].includes(entry.text) && entry.sense_id === 'w1-s1').map((entry) => entry.n);
  assert.deepEqual(salvaged.unresolved, open.sort((a, b) => a - b));
  assert.match(salvaged.prompt_view, /rows 2\n/u);
});

test('D4 verify refuses an unplanned edit and a changed type; amend rebuilds from the base', async (t) => {
  const root = await repository(t);
  await cli(root, 'prepare', '--shard', '001');
  const { view, file } = await answer(root, VERDICTS);
  await cli(root, 'save-chunk', '--shard', '001', '--chunk', '001', '--in', file, '--expect-view-sha256', view.view_sha256);
  await cli(root, 'apply', '--shard', '001');
  const base = commit(root);

  const delta = scratch(root, 'amend.txt');
  await writeFile(delta, 'amend\nK w1-s1 "새벽"\nX w1-s1 "멍때리다"\n');
  const amended = await cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta);
  assert.equal(amended.amended, 2);
  const current = await rows(root);
  assert.ok(current.includes(label(ROWS.direct)) && !current.includes(label(ROWS.kept)));
  git(root, 'commit', '-qam', 'amend');
  assert.equal((await cli(root, 'verify', '--shard', '001', '--base', base)).ok, true);

  const own = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl([...own.filter((row) => row.text !== '침묵'),
    idRow('w1-s1', 'w2001-s1')].map((row) => (row.target_sense_id === 'w3-s1' ? { ...row, type: 'near' } : row))));
  git(root, 'commit', '-qam', 'tamper');
  await assert.rejects(cli(root, 'verify', '--shard', '001', '--base', base), (error) => error instanceof AdmissionVerifyError
    && error.family === 'd4-scope' && error.errors.some((line) => /침묵: dropped, but no D4 plan/u.test(line))
    && error.errors.some((line) => /w2001-s1: added, but no D4 plan/u.test(line)));

  await writeFile(delta, 'amend\nL w1-s1 "새벽" w2-s1\n');
  await assert.rejects(cli(root, 'amend', '--shard', '001', '--base', base, '--in', delta), RefineInputError);
});

test('D4 with nothing to change completes through the no-change path without a chunk', async (t) => {
  const root = await repository(t, { relations: [ID, ROWS.spaced].slice(0, 1) });
  const prepared = await cli(root, 'prepare', '--shard', '001');
  assert.equal(prepared.chunk_count, 0);
  const applied = await cli(root, 'apply', '--shard', '001');
  assert.deepEqual([applied.status, applied.senses.text_only], ['no-change', 0]);
});

// ---- S5 running alongside (#13330 §4): the shared relation-key replay keeps a conversion atomic ----------------------

const CONVERTED = idRow('w1-s1', 'w3-s1', 'scene', 4);   // ROWS.direct bound to w3-s1
const PAIR = [ROWS.direct, ROWS.kept];

/** Base `PAIR`; `ours` and `theirs` are two branches from it; returns the replay of `ours` onto `theirs`. */
async function race(t, { start = [ID, ...PAIR], ours, theirs, theirs002 = [], dryRun = true }) {
  const { replay } = await import('./replay-cli.mjs');
  const root = await repository(t, { relations: start, outside: [] });
  const base = git(root, 'rev-parse', 'HEAD');
  const write = (shard, relations) => writeFile(path.join(root, `data/relations/relation-${shard}.jsonl`), serializeRelationJsonl(relations));
  await write('001', theirs);
  await write('002', theirs002);
  commit(root, 'latest');
  const latest = git(root, 'rev-parse', 'HEAD');
  git(root, 'switch', '-q', '--detach', base);
  await write('001', ours);
  commit(root, 'ours');
  const mine = git(root, 'rev-parse', 'HEAD');
  git(root, 'merge', '-q', '--no-commit', '--no-ff', '-s', 'ours', latest);
  const result = await quiet(() => replay({ base, ours: mine, theirs: latest, relationsOnly: true, dryRun }, root));
  return { root, result, rows: () => rows(root) };
}

test('a D4 conversion whose text row S5 deleted or re-typed is not replayed; an existing pair only drops the text', async (t) => {
  const d4 = [ID, CONVERTED, ROWS.kept];
  let { result, rows: now } = await race(t, { ours: d4, theirs: [ID, ROWS.kept], dryRun: false });
  assert.deepEqual(await now(), [ID, ROWS.kept].map(label).sort(), 'the row S5 deleted is never restored as an ID Link');
  assert.equal(result.files[0].conflicts.length, 2);

  const retyped = { ...ROWS.direct, type: 'mood' };
  ({ result, rows: now } = await race(t, { ours: d4, theirs: [ID, retyped, ROWS.kept], dryRun: false }));
  assert.deepEqual(await now(), [ID, retyped, ROWS.kept].map(label).sort(), 'no text and ID pair for one relation');

  const start = [ID, ROWS.duplicate, ROWS.kept];
  const linked = [ID, idRow('w1-s1', 'w2000-s1', 'association', 5), ROWS.kept];
  ({ result, rows: now } = await race(t, { start, ours: linked, theirs: start, theirs002: [idRow('w2000-s1', 'w3-s1')], dryRun: false }));
  assert.deepEqual(await now(), linked.map(label).sort(), 'a new pair converts');
  ({ result, rows: now } = await race(t, { start, ours: linked, theirs: start, theirs002: [OUTSIDE], dryRun: false }));
  assert.deepEqual(await now(), [ID, ROWS.kept].map(label).sort(), 'the reverse pair S5 stored in 002 stays; the text is dropped');
});

test('an S5 edit of a text row D4 converted is carried to its ID Link', async (t) => {
  const d4 = [ID, CONVERTED, ROWS.kept];
  let { result, rows: now } = await race(t, { ours: [ID, { ...ROWS.direct, relevance: 2 }, ROWS.kept], theirs: d4, dryRun: false });
  assert.deepEqual(await now(), [ID, { ...CONVERTED, relevance: 2 }, ROWS.kept].map(label).sort());
  assert.deepEqual([result.files[0].conflicts, result.files[0].carried], [[], ['R|i|w1-s1|w3-s1']]);

  ({ rows: now } = await race(t, { ours: [ID, ROWS.kept], theirs: d4, dryRun: false }));
  assert.deepEqual(await now(), [ID, ROWS.kept].map(label).sort(), 'an S5 drop of the row drops its link');
});

test('D4 lookup and the shared Canonical load include another dictionary\'s shard (#13351)', async (t) => {
  const root = await repository(t);
  await writeFile(path.join(root, 'data/canonical/opendict-0429.jsonl'),
    jsonl([record('w616531', '멍때리다', ['verb'], ['정신을 놓고 가만히 있다.'], { source: 'opendict' })]));
  const lookup = await cli(root, 'lookup', '--text', '멍때리다');
  assert.equal(lookup, 'Q\t멍때리다\nC\td\tw616531-s1\t멍때리다\tverb\t정신을 놓고 가만히 있다.\n');
  const { shardOfSense, rowsByShard } = await loadCanonical(root);
  assert.equal(shardOfSense.get('w616531-s1'), '429');
  assert.deepEqual([...rowsByShard.keys()], ['001', '002', '429']);
});
