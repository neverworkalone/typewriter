import assert from 'node:assert/strict';
import { access, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { spawnSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { chunkSenseGroups, escapeField, parsePromptView, renderPromptView, run } from './edit-cli.mjs';
import { parseDropJsonl, parseRelationJsonl, serializeDropJsonl, serializeRelationJsonl } from './persisted-jsonl.mjs';
import { RefineInputError } from './refine/core.mjs';
import { planMergedLinkCollisions } from './refine/rules/s3.mjs';
import { applyMergedCollision } from './s3-merged-collision.mjs';

const jsonl = (rows) => rows.map((row) => JSON.stringify(row)).join('\n') + (rows.length ? '\n' : '');

test('merged Link Repair collision restores only unchanged proven repairs', () => {
  const text = '{"id":"w1","sid":"w1-s1","tt":"물결","tp":"near","rv":3}';
  const linked = '{"id":"w1","sid":"w1-s1","tid":"w2","tsid":"w2-s1","tp":"near","rv":3,"ver":1,"fm":["물결"],"rfm":[]}';
  const other = '{"id":"w3","sid":"w3-s1","tt":"빛","tp":"mood","rv":4}';
  const reverse = parseRelationJsonl('{"id":"w2","sid":"w2-s1","tid":"w1","tsid":"w1-s1","tp":"near","rv":2}\n', 'other');
  const args = { baseLines: [text, other], headLines: [linked, other], baseDropLines: [], headDropLines: [],
    currentLines: [linked, other], priorOtherRelations: [], currentOtherRelations: reverse };
  assert.deepEqual(planMergedLinkCollisions(args), { lines: [text, other], restored: [1] });
  assert.deepEqual(planMergedLinkCollisions({ ...args, priorOtherRelations: reverse }).restored, []);
  const assignedReverse = linked.replace('"rfm":[]', '"rfm":["차분하다"]');
  assert.deepEqual(planMergedLinkCollisions({ ...args, headLines: [assignedReverse, other],
    currentLines: [assignedReverse, other] }).restored, []);
  const changed = linked.replace('"rv":3', '"rv":4');
  assert.deepEqual(planMergedLinkCollisions({ ...args, currentLines: [changed, other] }).lines, [changed, other]);
});

test('merged collision correction preserves the concurrent row and passes official shard verify', async (t) => {
  const root = await repository(t, { crossShardTarget: true });
  const rel = path.join(root, 'data/relations/relation-001.jsonl');
  const rows = parseRelationJsonl(await readFile(rel, 'utf8'));
  const linked = { ...rows[0], reverse_candidate_forms: [] };
  rows[0] = { source_record_id: 'w1', source_sense_id: 'w1-s1', text: '반짝', type: 'sensory', relevance: 7 };
  await writeFile(rel, serializeRelationJsonl(rows));
  git(root, 'add', 'data'); git(root, 'commit', '-qm', 'text baseline');
  const sha = () => spawnSync('git', ['rev-parse', 'HEAD'], { cwd: root, encoding: 'utf8' }).stdout.trim();
  const base = sha();
  git(root, 'switch', '-qc', 'source');
  rows[0] = linked;
  await writeFile(rel, serializeRelationJsonl(rows));
  git(root, 'add', 'data'); git(root, 'commit', '-qm', 'link repair');
  const sourceHead = sha();
  git(root, 'switch', '-q', 'master');
  const reverse = { source_record_id: 'w2', source_sense_id: 'w2-s1', target_record_id: 'w1', target_sense_id: 'w1-s1',
    type: 'near', relevance: 3, reverse_type: 'near', reverse_relevance: 3, candidate_assignment_version: 1,
    candidate_forms: ['차분하다'], reverse_candidate_forms: [] };
  const other = path.join(root, 'data/relations/relation-002.jsonl');
  await writeFile(other, serializeRelationJsonl([reverse]));
  git(root, 'add', 'data'); git(root, 'commit', '-qm', 'concurrent relation');
  git(root, 'cherry-pick', sourceHead);
  const merged = sha();
  const result = await quiet(() => applyMergedCollision({ root, shard: '001', base, sourceHead, merged }));
  assert.equal(result.status, 'applied');
  assert.deepEqual(result.restored, [1]);
  assert.equal((await readFile(other, 'utf8')), serializeRelationJsonl([reverse]));
  assert.equal(parseRelationJsonl(await readFile(rel, 'utf8'))[0].text, '반짝');

  // Missing source inputs must fail before the planned correction changes any bytes.
  await writeFile(rel, serializeRelationJsonl(rows));
  const before = await readFile(rel, 'utf8');
  await rm(path.join(root, 'data/relation-candidates/001/001_01_a_codex.jsonl'));
  git(root, 'add', '-A'); git(root, 'commit', '-qm', 'missing input');
  await assert.rejects(() => quiet(() => applyMergedCollision({ root, shard: '001', base, sourceHead, merged })),
    /Stage 1 inputs are incomplete/u);
  assert.equal(await readFile(rel, 'utf8'), before);
  assert.equal(await readFile(other, 'utf8'), serializeRelationJsonl([reverse]));
});
const quiet = async (callback) => {
  const log = console.log;
  const write = process.stdout.write;
  console.log = () => {};
  process.stdout.write = () => true;
  try { return await callback(); } finally { console.log = log; process.stdout.write = write; }
};

function git(root, ...args) {
  const result = spawnSync('git', args, { cwd: root, encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr || result.stdout);
}

function stageCandidates(record) {
  if (record.id === 'w1') return { 'w1-s1': ['반짝', '물결', '어렴풋이', '유영'] };
  if (record.id === 'w2') return { 'w2-s1': ['차분하다'] };
  if (record.id === 'w3') return { 'w3-s2': ['차분하다'] };
  return {};
}

async function repository(t, { crossShardTarget = false } = {}) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-relation-edit-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const source = { id: 'w1', lemma: '차분하다', senses: [{ id: 'w1-s1', pos: 'verb', gloss: '마음이 가라앉아 조용하다.' }] };
  const deletedTarget = { id: 'w2', lemma: '반짝', senses: [
    { id: 'w2-s1', pos: 'noun', gloss: '작고 강한 빛이 잠깐 빛나다.' },
    { id: 'w2-s2', pos: 'noun', gloss: '눈에 띄게 두드러지는 모양.' },
  ] };
  const repairTarget = { id: 'w3', lemma: '물결', senses: [
    { id: 'w3-s1', pos: 'noun', gloss: '물이 이루는 잔물결.' },
    { id: 'w3-s2', pos: 'noun', gloss: '바다에서 물이 높아졌다 낮아지는 모양.' },
  ] };
  const keptTarget = { id: 'w4', lemma: '유영', senses: [{ id: 'w4-s1', pos: 'noun', gloss: '물속에서 헤엄침.' }] };
  const owned = crossShardTarget ? [source, repairTarget, keptTarget] : [source, deletedTarget, repairTarget, keptTarget];
  const fillers = Array.from({ length: 1000 - owned.length }, (_, index) => {
    const serial = String(index + 5).padStart(4, '0');
    return { id: `w${serial}`, lemma: `표제${serial}`, senses: [{ id: `w${serial}-s1`, pos: 'noun', gloss: `뜻${serial}.` }] };
  });
  const canonical = [...owned, ...fillers];
  const external = crossShardTarget ? [deletedTarget] : [];
  for (const directory of [
    'data/canonical', 'data/relation-candidates/001', 'data/relations', 'data/relation-drops',
  ]) await mkdir(path.join(root, directory), { recursive: true });
  if (external.length) await mkdir(path.join(root, 'data/canonical'), { recursive: true });
  await writeFile(path.join(root, 'data/canonical/stdict-0001.jsonl'), jsonl(canonical));
  if (external.length) await writeFile(path.join(root, 'data/canonical/stdict-0002.jsonl'), jsonl(external));

  const relations = [
    { source_record_id: 'w1', source_sense_id: 'w1-s1', target_record_id: 'w2', target_sense_id: 'w2-s1',
      type: 'sensory', relevance: 7, reverse_type: 'sensory', reverse_relevance: 7,
      candidate_assignment_version: 1, candidate_forms: ['반짝'], reverse_candidate_forms: ['차분하다'] },
    { source_record_id: 'w1', source_sense_id: 'w1-s1', text: '물결', type: 'scene', relevance: 4 },
    { source_record_id: 'w1', source_sense_id: 'w1-s1', text: '어렴풋이', type: 'mood', relevance: 3 },
    { source_record_id: 'w1', source_sense_id: 'w1-s1', target_record_id: 'w4', target_sense_id: 'w4-s1',
      type: 'association', relevance: 5, reverse_type: 'association', reverse_relevance: 5,
      candidate_assignment_version: 1, candidate_forms: ['유영'], reverse_candidate_forms: [] },
  ];
  const drops = [{ source_record_id: 'w3', source_sense_id: 'w3-s2', candidate: '차분하다', reason: 'z' }];
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl(relations));
  await writeFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), serializeDropJsonl(drops));

  const producers = ['a_codex', 'a_claude', 'b_codex', 'b_claude', 'c_codex', 'd_codex'];
  for (const batch of ['01', '02']) {
    const offset = (Number(batch) - 1) * 500;
    const batchRows = canonical.slice(offset, offset + 500);
    for (const producer of producers) {
      const assigned = producer === 'a_codex';
      const rows = batchRows.map((record) => ({
        record_id: record.id,
        senses: record.senses.map((sense) => ({ sense_id: sense.id, candidates: assigned ? stageCandidates(record)[sense.id] ?? [] : [] })),
      }));
      await writeFile(path.join(root, `data/relation-candidates/001/001_${batch}_${producer}.jsonl`), jsonl(rows));
    }
  }

  git(root, 'init', '-q', '--initial-branch=master');
  git(root, 'config', 'user.name', 'Typewriter Test');
  git(root, 'config', 'user.email', 'test@example.invalid');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Stage 2 baseline');
  return root;
}

function recordForSenseIds(senseIds) {
  const byRecord = new Map();
  for (const senseId of senseIds) {
    const match = /^(w\d+)-s(\d+)$/u.exec(senseId);
    assert.ok(match, `invalid fixture Sense ID ${senseId}`);
    const [, recordId, suffix] = match;
    byRecord.set(recordId, Math.max(byRecord.get(recordId) ?? 0, Number(suffix)));
  }
  return [...byRecord].map(([id, count]) => {
    const lemma = `말${id.slice(1)}`;
    return { id, lemma, search_forms: [lemma], senses: Array.from({ length: count }, (_, index) => ({
      id: `${id}-s${index + 1}`, pos: 'noun', gloss: `뜻:${id}-s${index + 1}.`,
    })) };
  });
}

async function repositoryFromRows(t, { localSenseIds, externalSenseIds = [], relations, externalRelations = [], drops = [], extraCandidates = [] }) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-relation-edit-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const local = recordForSenseIds(localSenseIds);
  const external = recordForSenseIds(externalSenseIds);
  const fillers = Array.from({ length: 1000 - local.length }, (_, index) => {
    const serial = String(index + 1).padStart(6, '0');
    return { id: `w${serial}`, lemma: `표제${serial}`, search_forms: [`표제${serial}`],
      senses: [{ id: `w${serial}-s1`, pos: 'noun', gloss: `뜻:${serial}.` }] };
  });
  const canonical = [...local, ...fillers];
  const candidatesBySense = new Map();
  const addCandidate = (senseId, candidate) => {
    const candidates = candidatesBySense.get(senseId) ?? new Set();
    candidates.add(candidate);
    candidatesBySense.set(senseId, candidates);
  };
  for (const row of relations) {
    if ('text' in row) addCandidate(row.source_sense_id, row.text);
    else {
      for (const candidate of row.candidate_forms ?? []) addCandidate(row.source_sense_id, candidate);
      for (const candidate of row.reverse_candidate_forms ?? []) addCandidate(row.target_sense_id, candidate);
    }
  }
  for (const row of drops) addCandidate(row.source_sense_id, row.candidate);
  for (const { sense_id, candidate } of extraCandidates) addCandidate(sense_id, candidate);

  for (const directory of [
    'data/canonical', 'data/relation-candidates/001', 'data/relations', 'data/relation-drops',
  ]) await mkdir(path.join(root, directory), { recursive: true });
  await writeFile(path.join(root, 'data/canonical/stdict-0001.jsonl'), jsonl(canonical));
  if (external.length) await writeFile(path.join(root, 'data/canonical/stdict-0002.jsonl'), jsonl(external));
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl(relations));
  if (externalRelations.length) {
    await writeFile(path.join(root, 'data/relations/relation-002.jsonl'), serializeRelationJsonl(externalRelations));
  }
  if (drops.length) await writeFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), serializeDropJsonl(drops));

  const producers = ['a_codex', 'a_claude', 'b_codex', 'b_claude', 'c_codex', 'd_codex'];
  for (const batch of ['01', '02']) {
    const offset = (Number(batch) - 1) * 500;
    const batchRows = canonical.slice(offset, offset + 500);
    for (const producer of producers) {
      const assigned = producer === 'a_codex';
      const rows = batchRows.map((record) => ({
        record_id: record.id,
        senses: record.senses.map((sense) => ({
          sense_id: sense.id,
          candidates: assigned ? [...(candidatesBySense.get(sense.id) ?? [])] : [],
        })),
      }));
      await writeFile(path.join(root, `data/relation-candidates/001/001_${batch}_${producer}.jsonl`), jsonl(rows));
    }
  }

  git(root, 'init', '-q', '--initial-branch=master');
  git(root, 'config', 'user.name', 'Typewriter Test');
  git(root, 'config', 'user.email', 'test@example.invalid');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Stage 2 baseline');
  return root;
}

async function repositoryForScopedRepair(t) {
  const root = await mkdtemp(path.join(tmpdir(), 'typewriter-relation-edit-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const outside = { id: 'w1', lemma: '바깥말', senses: [{ id: 'w1-s1', pos: 'noun', gloss: '범위 밖 출발 의미.' }] };
  const targets = [
    { id: 'w2', lemma: '가장', senses: [
      { id: 'w2-s1', pos: 'adverb', gloss: '여럿 가운데 어느 것보다 정도가 높거나 세게.' },
      { id: 'w2-s2', pos: 'noun', gloss: '한 가정을 이끌어 나가는 사람.' },
    ] },
    { id: 'w3', lemma: '가장', senses: [{ id: 'w3-s1', pos: 'noun', gloss: '임시로 장사 지냄. 또는 그 장사.' }] },
    { id: 'w4', lemma: '가장', senses: [{ id: 'w4-s1', pos: 'noun', gloss: '태도를 거짓으로 꾸밈.' }] },
  ];
  const source = { id: 'w600', lemma: '가식적', senses: [
    { id: 'w600-s1', pos: 'noun', gloss: '말이나 행동 따위를 거짓으로 꾸미는 것.' },
  ] };
  const canonical = [outside, ...targets];
  while (canonical.length < 600) {
    const serial = 10_000 + canonical.length;
    canonical.push({ id: `w${serial}`, lemma: `표제${serial}`, senses: [{ id: `w${serial}-s1`, pos: 'noun', gloss: `뜻${serial}.` }] });
  }
  canonical.push(source);
  while (canonical.length < 1000) {
    const serial = 10_000 + canonical.length;
    canonical.push({ id: `w${serial}`, lemma: `표제${serial}`, senses: [{ id: `w${serial}-s1`, pos: 'noun', gloss: `뜻${serial}.` }] });
  }
  for (const directory of ['data/canonical', 'data/relation-candidates/001', 'data/relations', 'data/relation-drops']) {
    await mkdir(path.join(root, directory), { recursive: true });
  }
  await writeFile(path.join(root, 'data/canonical/stdict-0001.jsonl'), jsonl(canonical));
  const relations = [
    { source_record_id: 'w1', source_sense_id: 'w1-s1', text: '가장', type: 'association', relevance: 3 },
    { source_record_id: 'w600', source_sense_id: 'w600-s1', text: '가장', type: 'near', relevance: 4 },
    { source_record_id: 'w600', source_sense_id: 'w600-s1', text: '미등록어', type: 'scene', relevance: 2 },
  ];
  await writeFile(path.join(root, 'data/relations/relation-001.jsonl'), serializeRelationJsonl(relations));
  const candidatesBySense = new Map([['w1-s1', ['가장']], ['w600-s1', ['가장', '미등록어']]]);
  const producers = ['a_codex', 'a_claude', 'b_codex', 'b_claude', 'c_codex', 'd_codex'];
  for (const batch of ['01', '02']) {
    const offset = (Number(batch) - 1) * 500;
    for (const producer of producers) {
      const batchRows = canonical.slice(offset, offset + 500);
      const rows = batchRows.map((record) => ({ record_id: record.id,
        senses: record.senses.map((sense) => ({ sense_id: sense.id,
          candidates: producer === 'a_codex' ? candidatesBySense.get(sense.id) ?? [] : [] })) }));
      await writeFile(path.join(root, `data/relation-candidates/001/001_${batch}_${producer}.jsonl`), jsonl(rows));
    }
  }
  git(root, 'init', '-q', '--initial-branch=master');
  git(root, 'config', 'user.name', 'Typewriter Test');
  git(root, 'config', 'user.email', 'test@example.invalid');
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Scoped Stage 3 baseline');
  return root;
}

function textRelation(sourceSenseId, targetSenseId) {
  const sourceRecordId = sourceSenseId.replace(/-s\d+$/u, '');
  const targetRecordId = targetSenseId.replace(/-s\d+$/u, '');
  return { source_record_id: sourceRecordId, source_sense_id: sourceSenseId,
    text: `말${targetRecordId.slice(1)}`, type: 'scene', relevance: 4 };
}

async function save(root, text) {
  const input = path.join(root, '.warroom-scratch', 'decisions.txt');
  await mkdir(path.dirname(input), { recursive: true });
  await writeFile(input, text, 'utf8');
  return quiet(() => run(['save-chunk', '--shard', '001', '--in', input], { root }));
}

function decisionTextForView(view, { linkTargets = new Map(), dropTexts = new Set(), dropIds = new Set() } = {}) {
  const lines = [`chunk ${view.chunk}`];
  for (const sense of view.senses) {
    const sourceSenseId = /^뜻:(w\d+-s\d+)\.$/u.exec(sense.source.gloss)?.[1];
    assert.ok(sourceSenseId, `fixture source gloss does not identify a Sense: ${sense.source.gloss}`);
    for (const relation of sense.relations) {
      if ('text' in relation) {
        const key = `${sourceSenseId}\u0000${relation.text}`;
        if (dropTexts.has(key)) {
          lines.push(`D ${relation.n}`);
          continue;
        }
        const targetSenseId = linkTargets.get(key);
        if (!targetSenseId) throw new Error(`fixture has no Link Repair target for ${sourceSenseId} -> ${relation.text}`);
        const target = relation.targets.find((candidate) => candidate.sense_id === targetSenseId);
        assert.ok(target, `prepared view has no exact target ${targetSenseId} for ${relation.text}`);
        lines.push(`L ${relation.n} ${target.alias}`);
      } else if (dropIds.has(`${sourceSenseId}\u0000${relation.target_sense_id}`)) {
        lines.push(`D ${relation.n}`);
      }
    }
  }
  return `${lines.join('\n')}\n`;
}

async function addSecondSenseTextRelation(root) {
  const canonicalPath = path.join(root, 'data/canonical/stdict-0001.jsonl');
  const canonicalRows = (await readFile(canonicalPath, 'utf8')).trimEnd().split('\n').map(JSON.parse);
  const source = canonicalRows.find((record) => record.id === 'w1');
  source.senses.push({ id: 'w1-s2', pos: 'verb', gloss: '첫째 뜻과 구별되는 둘째 뜻.' });
  await writeFile(canonicalPath, jsonl(canonicalRows));

  for (const producer of ['a_codex', 'a_claude', 'b_codex', 'b_claude', 'c_codex', 'd_codex']) {
    const candidatePath = path.join(root, `data/relation-candidates/001/001_01_${producer}.jsonl`);
    const candidateRows = (await readFile(candidatePath, 'utf8')).trimEnd().split('\n').map(JSON.parse);
    const candidateSource = candidateRows.find((record) => record.record_id === 'w1');
    candidateSource.senses.push({ sense_id: 'w1-s2', candidates: producer === 'a_codex' ? ['물결'] : [] });
    await writeFile(candidatePath, jsonl(candidateRows));
  }

  const relationPath = path.join(root, 'data/relations/relation-001.jsonl');
  const relations = parseRelationJsonl(await readFile(relationPath, 'utf8'));
  relations.push({ source_record_id: 'w1', source_sense_id: 'w1-s2', text: '물결', type: 'scene', relevance: 4 });
  await writeFile(relationPath, serializeRelationJsonl(relations));
  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Add a second source Sense for stale edit regression');
}

async function swapRelationRows(root, left, right, message) {
  const relationPath = path.join(root, 'data/relations/relation-001.jsonl');
  const relations = parseRelationJsonl(await readFile(relationPath, 'utf8'));
  [relations[left - 1], relations[right - 1]] = [relations[right - 1], relations[left - 1]];
  await writeFile(relationPath, serializeRelationJsonl(relations));
  git(root, 'add', 'data/relations/relation-001.jsonl');
  git(root, 'commit', '-qm', message);
}

async function updateSourceGloss(root, gloss) {
  const canonicalPath = path.join(root, 'data/canonical/stdict-0001.jsonl');
  const canonicalRows = (await readFile(canonicalPath, 'utf8')).trimEnd().split('\n').map(JSON.parse);
  canonicalRows.find((record) => record.id === 'w1').senses[0].gloss = gloss;
  await writeFile(canonicalPath, jsonl(canonicalRows));
  git(root, 'add', 'data/canonical/stdict-0001.jsonl');
  git(root, 'commit', '-qm', 'Correct the prepared source Sense gloss');
}

async function updateTargetGloss(root, gloss) {
  const canonicalPath = path.join(root, 'data/canonical/stdict-0001.jsonl');
  const canonicalRows = (await readFile(canonicalPath, 'utf8')).trimEnd().split('\n').map(JSON.parse);
  canonicalRows.find((record) => record.id === 'w3').senses.find((sense) => sense.id === 'w3-s2').gloss = gloss;
  await writeFile(canonicalPath, jsonl(canonicalRows));
  git(root, 'add', 'data/canonical/stdict-0001.jsonl');
  git(root, 'commit', '-qm', 'Correct the prepared Link Repair target gloss');
}

async function addTargetCompetitor(root) {
  const canonicalPath = path.join(root, 'data/canonical/stdict-0001.jsonl');
  const canonicalRows = (await readFile(canonicalPath, 'utf8')).trimEnd().split('\n').map(JSON.parse);
  canonicalRows.find((record) => record.id === 'w3').senses.push({
    id: 'w3-s3', pos: 'noun', gloss: '같은 표기의 새 경쟁 Sense.',
  });
  await writeFile(canonicalPath, jsonl(canonicalRows));

  for (const producer of ['a_codex', 'a_claude', 'b_codex', 'b_claude', 'c_codex', 'd_codex']) {
    const candidatePath = path.join(root, `data/relation-candidates/001/001_01_${producer}.jsonl`);
    const candidateRows = (await readFile(candidatePath, 'utf8')).trimEnd().split('\n').map(JSON.parse);
    candidateRows.find((record) => record.record_id === 'w3').senses.push({ sense_id: 'w3-s3', candidates: [] });
    await writeFile(candidatePath, jsonl(candidateRows));
  }

  git(root, 'add', 'data');
  git(root, 'commit', '-qm', 'Add a competing target Sense after Link Repair review');
}

test('Sense grouping targets 350–500 Relation rows without splitting any source Sense', () => {
  const groups = [200, 200, 100, 70].map((size, index) => ({ sense: String(index), relations: Array(size).fill(index) }));
  const chunks = chunkSenseGroups(groups);
  assert.deepEqual(chunks.map((chunk) => chunk.reduce((sum, group) => sum + group.relations.length, 0)), [500, 70]);
  assert.deepEqual(chunks.map((chunk) => chunk.map((group) => group.sense)), [['0', '1', '2'], ['3']]);
});

test('prepare, compact read, exact Link Repair, local orphan Drops, apply, and Git-diff report compose', async (t) => {
  const root = await repository(t);
  const dropPath = path.join(root, 'data/relation-drops/drop-001.jsonl');
  const exclusion = '{"id":"w1","sid":"w1-s1","tt":"먼 풍경","by":"p"}\n';
  await writeFile(dropPath, exclusion + await readFile(dropPath, 'utf8'));
  git(root, 'add', 'data/relation-drops/drop-001.jsonl');
  git(root, 'commit', '-qm', 'Add Polish exclusion');
  const prepared = await quiet(() => run(['prepare', '--shard', '001'], { root }));
  assert.deepEqual(prepared, { shard: '001', chunk_count: 1, relation_count: 4, resumed: false });
  const checkpointPath = path.join(root, '.warroom-scratch/relation-edit-001.json');
  const checkpointBefore = await readFile(checkpointPath, 'utf8');
  const checkpoint = JSON.parse(checkpointBefore);
  assert.deepEqual(Object.keys(checkpoint).sort(), ['chunk_total', 'completed_chunks', 'decisions', 'shard', 'version', 'view_policy']);
  assert.equal(checkpoint.view_policy, 'skip-sense-v1');

  const view = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  assert.equal(view.relation_count, 4);
  assert.equal(view.senses.length, 1);
  assert.equal(view.senses[0].source.gloss, '마음이 가라앉아 조용하다.');
  assert.equal(view.senses[0].relations[0].target_gloss, '작고 강한 빛이 잠깐 빛나다.');
  const repair = view.senses[0].relations.find((row) => row.text === '물결');
  assert.deepEqual(repair.targets.map((target) => target.alias), ['T1', 'T2']);
  assert.deepEqual(repair.targets.map((target) => target.gloss), ['물이 이루는 잔물결.', '바다에서 물이 높아졌다 낮아지는 모양.']);
  assert.equal(view.senses[0].relations.find((row) => row.text === '어렴풋이').targets.length, 0);

  await assert.rejects(save(root, 'chunk 001\nL 2 T99\n'), /not an exact Canonical target/u);
  assert.equal(await readFile(checkpointPath, 'utf8'), checkpointBefore, 'a rejected alias does not complete or alter a chunk');
  const saved = await save(root, 'chunk 001\nD 1\nL 2 T2\n');
  assert.deepEqual({ dropped: saved.dropped, repaired: saved.repaired, kept: saved.kept }, { dropped: 1, repaired: 1, kept: 2 });
  const completedCheckpoint = await readFile(checkpointPath, 'utf8');
  assert.deepEqual((await quiet(() => run(['read-chunk', '--shard', '001'], { root }))).complete, true);

  const beforeRelationBytes = await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8');
  const beforeDropBytes = await readFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), 'utf8');
  const result = await quiet(() => run(['apply', '--shard', '001'], { root }));
  assert.equal(result.status, 'applied');
  await assert.rejects(access(checkpointPath));
  const relationText = await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8');
  const outputRelations = parseRelationJsonl(relationText);
  assert.equal(outputRelations.length, 3);
  assert.deepEqual(outputRelations[0], {
    source_record_id: 'w1', source_sense_id: 'w1-s1', target_record_id: 'w3', target_sense_id: 'w3-s2',
    type: 'scene', relevance: 4, reverse_type: 'scene', reverse_relevance: 4,
    candidate_assignment_version: 1, candidate_forms: ['물결'], reverse_candidate_forms: [],
  });
  assert.ok(relationText.includes(JSON.stringify(JSON.parse(beforeRelationBytes.split('\n')[3]))),
    'an unchanged Relation row keeps its original compact JSON text');
  const outputDrops = parseDropJsonl(await readFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), 'utf8'));
  assert.deepEqual(outputDrops.map((row) => [row.source_sense_id, row.candidate, row.reason]), [
    ['w3-s2', '차분하다', 'z'], ['w1-s1', '반짝', 'z'], ['w2-s1', '차분하다', 'z'],
  ]);
  assert.equal(beforeDropBytes.split('\n').filter(Boolean).length, 2);
  assert.ok((await readFile(dropPath, 'utf8')).startsWith(exclusion), 'apply preserves the exclusion byte for byte');

  // Simulate a process stopping after the two data files were written but before apply removed its checkpoint.
  await writeFile(checkpointPath, completedCheckpoint);
  const reapplied = await quiet(() => run(['apply', '--shard', '001'], { root }));
  assert.equal(reapplied.status, 'already-applied');
  await assert.rejects(access(checkpointPath));
  assert.equal(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'), relationText);
  assert.equal(parseDropJsonl(await readFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), 'utf8')).length, 3);

  const report = await quiet(() => run(['report', '--shard', '001'], { root }));
  assert.equal(report.deleted_relations.length, 1);
  assert.equal(report.deleted_relations[0].target.sense_id, 'w2-s1');
  assert.equal(report.deleted_relations[0].type, 'sensory');
  assert.equal(report.deleted_relations[0].tier, 7);
  assert.equal(report.link_repairs.length, 1);
  assert.equal(report.link_repairs[0].before.text, '물결');
  assert.equal(report.link_repairs[0].after.target.sense_id, 'w3-s2');
  assert.equal(report.link_repairs[0].after.type, 'scene');
  assert.equal(report.added_drops.length, 2);
  assert.notEqual(beforeRelationBytes, relationText);
});

test('scoped Link Repair uses the exact Stage 2 Part, checks homographs, and leaves unresolved text-only rows intact', async (t) => {
  const root = await repositoryForScopedRepair(t);
  const scope = ['--shard', '001', '--batch', '02', '--part', '02'];
  const prepared = await quiet(() => run(['prepare', ...scope], { root }));
  assert.deepEqual(prepared, { shard: '001', batch: '02', part: '02', source_record_count: 100,
    chunk_count: 1, relation_count: 2, resumed: false });

  const view = await quiet(() => run(['read-chunk', ...scope], { root }));
  assert.deepEqual(view.senses.map((sense) => sense.source), [{ lemma: '가식적', pos: 'noun', gloss: '말이나 행동 따위를 거짓으로 꾸미는 것.' }]);
  const homograph = view.senses[0].relations.find((relation) => relation.text === '가장');
  assert.deepEqual(homograph.targets.map(({ alias, sense_id, gloss }) => [alias, sense_id, gloss]), [
    ['T1', 'w2-s1', '여럿 가운데 어느 것보다 정도가 높거나 세게.'],
    ['T2', 'w2-s2', '한 가정을 이끌어 나가는 사람.'],
    ['T3', 'w3-s1', '임시로 장사 지냄. 또는 그 장사.'],
    ['T4', 'w4-s1', '태도를 거짓으로 꾸밈.'],
  ]);

  const input = path.join(root, '.warroom-scratch/scoped-decisions.txt');
  await mkdir(path.dirname(input), { recursive: true });
  await writeFile(input, 'chunk 001\nD 2\n');
  await assert.rejects(quiet(() => run(['save-chunk', ...scope, '--in', input], { root })), /scoped Stage 3 Link Repair does not allow Drops/u);
  await writeFile(input, 'chunk 001\nL 1 T4\n');
  await quiet(() => run(['save-chunk', ...scope, '--in', input], { root }));
  const applied = await quiet(() => run(['apply', ...scope], { root }));
  assert.equal(applied.repaired, 1);
  assert.equal(applied.removed, 0);

  const relations = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  assert.deepEqual(relations[0], { source_record_id: 'w1', source_sense_id: 'w1-s1', text: '가장', type: 'association', relevance: 3 });
  assert.deepEqual(relations[1], { source_record_id: 'w600', source_sense_id: 'w600-s1', target_record_id: 'w4',
    target_sense_id: 'w4-s1', type: 'near', relevance: 4, reverse_type: 'near', reverse_relevance: 4,
    candidate_assignment_version: 1, candidate_forms: ['가장'], reverse_candidate_forms: [] });
  assert.equal(relations[2].text, '미등록어', 'a candidate with no Canonical target remains text-only');
  await assert.rejects(access(path.join(root, 'data/relation-drops/drop-001.jsonl')), { code: 'ENOENT' });
  git(root, 'add', 'data/relations/relation-001.jsonl');
  git(root, 'commit', '-qm', 'Merge the scoped Link Repair fixture');

  const resumed = await quiet(() => run(['prepare', ...scope], { root }));
  assert.equal(resumed.relation_count, 1, 'already repaired rows are excluded from another scoped run');
  const remaining = await quiet(() => run(['read-chunk', ...scope], { root }));
  assert.deepEqual(remaining.senses[0].relations.map((relation) => [relation.text, relation.targets.length]), [['미등록어', 0]]);
  await writeFile(input, 'chunk 001\nnone\n');
  await quiet(() => run(['save-chunk', ...scope, '--in', input], { root }));
  const repeated = await quiet(() => run(['apply', ...scope], { root }));
  assert.equal(repeated.status, 'already-applied');
  assert.deepEqual(parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8')), relations);
});

test('scoped Link Repair rejects a Part outside the Shard layout (new-layout shards have only Parts 01-02)', async (t) => {
  const root = await repositoryForScopedRepair(t);
  await assert.rejects(quiet(() => run(['prepare', '--shard', '006', '--batch', '01', '--part', '03'], { root })), /part must be 01, 02 for shard 006 \(Part size 250\)/u);
  await assert.rejects(quiet(() => run(['prepare', '--shard', '001', '--batch', '01', '--part', '06'], { root })), /part must be 01, 02, 03, 04, 05 for shard 001/u);
});

test('scoped Link Repair failure preserves its checkpoint and Relation baseline', async (t) => {
  const root = await repositoryForScopedRepair(t);
  const scope = ['--shard', '001', '--batch', '02', '--part', '02'];
  await quiet(() => run(['prepare', ...scope], { root }));
  const input = path.join(root, '.warroom-scratch/scoped-decisions.txt');
  await mkdir(path.dirname(input), { recursive: true });
  await writeFile(input, 'chunk 001\nL 1 T4\n');
  await quiet(() => run(['save-chunk', ...scope, '--in', input], { root }));
  const checkpointPath = path.join(root, '.warroom-scratch/relation-edit-001-02-02.json');
  const checkpointBefore = await readFile(checkpointPath, 'utf8');
  const relationPath = path.join(root, 'data/relations/relation-001.jsonl');
  const relationBefore = await readFile(relationPath, 'utf8');

  const canonicalPath = path.join(root, 'data/canonical/stdict-0001.jsonl');
  const canonical = (await readFile(canonicalPath, 'utf8')).trimEnd().split('\n').map(JSON.parse);
  canonical.find((record) => record.id === 'w4').senses[0].gloss = '거짓과 무관한 다른 뜻.';
  await writeFile(canonicalPath, jsonl(canonical));
  git(root, 'add', canonicalPath);
  git(root, 'commit', '-qm', 'Change an exact target meaning after review');

  await assert.rejects(quiet(() => run(['apply', ...scope], { root })), /target meanings or same-spelling choices changed after prepare/u);
  assert.equal(await readFile(checkpointPath, 'utf8'), checkpointBefore);
  assert.equal(await readFile(relationPath, 'utf8'), relationBefore);
  await assert.rejects(access(path.join(root, 'data/relation-drops/drop-001.jsonl')), { code: 'ENOENT' });
});

test('apply deterministically keeps only Link Repairs that do not duplicate the five reported ID pairs', async (t) => {
  const pairs = [
    ['w170946-s1', 'w205046-s1'],
    ['w170946-s1', 'w444566-s1'],
    ['w170946-s1', 'w179646-s4'],
    ['w221831-s1', 'w227676-s1'],
    ['w225185-s1', 'w64134-s1'],
  ];
  const rows = [];
  const linkTargets = new Map();
  const localSenseIds = new Set(['w900001-s1', 'w900002-s1', 'w900003-s1']);
  for (const [left, right] of pairs) {
    localSenseIds.add(left);
    localSenseIds.add(right);
    rows.push(textRelation(left, right), textRelation(right, left));
    linkTargets.set(`${left}\u0000${textRelation(left, right).text}`, right);
    linkTargets.set(`${right}\u0000${textRelation(right, left).text}`, left);
  }
  const extraRepair = textRelation('w900001-s1', 'w900002-s1');
  const editedDrop = { source_record_id: 'w900003', source_sense_id: 'w900003-s1',
    text: '연상 후보', type: 'association', relevance: 2 };
  rows.push(extraRepair, editedDrop);
  linkTargets.set(`w900001-s1\u0000${extraRepair.text}`, 'w900002-s1');
  const baselineDrops = [{ source_record_id: 'w900002', source_sense_id: 'w900002-s1',
    candidate: '말900001', reason: 'z' }];
  const root = await repositoryFromRows(t, {
    localSenseIds: [...localSenseIds], relations: rows, drops: baselineDrops,
  });

  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const view = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  const dropKey = `w900003-s1\u0000${editedDrop.text}`;
  await save(root, decisionTextForView(view, { linkTargets, dropTexts: new Set([dropKey]) }));

  const result = await quiet(() => run(['apply', '--shard', '001'], { root }));
  assert.equal(result.repaired, 6, 'the five first-in-order repairs and the unrelated repair all apply');
  assert.equal(result.removed, 1, 'the unrelated Drop decision still applies');
  assert.deepEqual(result.repair_conflicts.map(({ relation_row, source_sense_id, target_sense_id, conflict }) => ({
    relation_row, source_sense_id, target_sense_id, conflict_row: conflict.relation_row, conflict_kind: conflict.kind,
  })), [
    { relation_row: 2, source_sense_id: 'w205046-s1', target_sense_id: 'w170946-s1', conflict_row: 1, conflict_kind: 'earlier_link_repair' },
    { relation_row: 4, source_sense_id: 'w444566-s1', target_sense_id: 'w170946-s1', conflict_row: 3, conflict_kind: 'earlier_link_repair' },
    { relation_row: 6, source_sense_id: 'w179646-s4', target_sense_id: 'w170946-s1', conflict_row: 5, conflict_kind: 'earlier_link_repair' },
    { relation_row: 8, source_sense_id: 'w227676-s1', target_sense_id: 'w221831-s1', conflict_row: 7, conflict_kind: 'earlier_link_repair' },
    { relation_row: 10, source_sense_id: 'w64134-s1', target_sense_id: 'w225185-s1', conflict_row: 9, conflict_kind: 'earlier_link_repair' },
  ]);

  const applied = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  assert.equal(applied.length, 11, 'only the Drop row is removed');
  assert.equal(applied.filter((row) => !('text' in row)).length, 6);
  assert.deepEqual(applied.filter((row) => 'text' in row).map((row) => [row.source_sense_id, row.text]), [
    ['w205046-s1', '말170946'], ['w444566-s1', '말170946'], ['w179646-s4', '말170946'],
    ['w227676-s1', '말221831'], ['w64134-s1', '말225185'],
  ]);
  for (const row of applied.filter((relation) => !('text' in relation) && pairs.some(([left, right]) =>
    relation.source_sense_id === left && relation.target_sense_id === right))) {
    const sourceRecord = row.source_record_id;
    assert.equal(row.reverse_candidate_forms.includes(`말${sourceRecord.slice(1)}`), false,
      'kept reverse text relations reserve their candidate before reverse forms are materialized');
  }
  const drops = parseDropJsonl(await readFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), 'utf8'));
  assert.ok(drops.some((row) => row.source_sense_id === 'w900002-s1' && row.candidate === '말900001'),
    'the pre-existing reverse candidate Drop remains part of accounting');
  assert.ok(drops.some((row) => row.source_sense_id === 'w900003-s1' && row.candidate === '연상 후보'),
    'the unrelated Drop decision is materialized');
});

test('apply keeps a cross-shard duplicate Link Repair text-only and reports its existing Relation', async (t) => {
  const text = textRelation('w170946-s1', 'w205046-s1');
  const external = { source_record_id: 'w205046', source_sense_id: 'w205046-s1',
    target_record_id: 'w170946', target_sense_id: 'w170946-s1', type: 'scene', relevance: 4,
    reverse_type: 'scene', reverse_relevance: 4, candidate_assignment_version: 1,
    candidate_forms: ['말170946'], reverse_candidate_forms: [] };
  const root = await repositoryFromRows(t, {
    localSenseIds: ['w170946-s1'], externalSenseIds: ['w205046-s1'], relations: [text], externalRelations: [external],
  });
  const linkTargets = new Map([[`w170946-s1\u0000${text.text}`, 'w205046-s1']]);

  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const view = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  await save(root, decisionTextForView(view, { linkTargets }));
  const result = await quiet(() => run(['apply', '--shard', '001'], { root }));

  assert.equal(result.repaired, 0);
  assert.equal(result.repair_conflicts.length, 1);
  assert.deepEqual(result.repair_conflicts[0], {
    relation_row: 1, source_sense_id: 'w170946-s1', target_sense_id: 'w205046-s1',
    conflict: { kind: 'other_shard_relation', source_sense_id: 'w205046-s1', target_sense_id: 'w170946-s1' },
  });
  const applied = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  assert.deepEqual(applied, [text], 'the source Relation remains byte-for-byte text-only');
});

test('apply keeps a duplicate Link Repair text-only when a same-shard ID Relation survives', async (t) => {
  const existingId = { source_record_id: 'w205046', source_sense_id: 'w205046-s1',
    target_record_id: 'w170946', target_sense_id: 'w170946-s1', type: 'scene', relevance: 4,
    reverse_type: 'scene', reverse_relevance: 4, candidate_assignment_version: 1,
    candidate_forms: ['말170946'], reverse_candidate_forms: [] };
  const text = textRelation('w170946-s1', 'w205046-s1');
  const root = await repositoryFromRows(t, {
    localSenseIds: ['w170946-s1', 'w205046-s1'], relations: [existingId, text],
  });
  const linkTargets = new Map([[`w170946-s1\u0000${text.text}`, 'w205046-s1']]);

  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const view = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  await save(root, decisionTextForView(view, { linkTargets }));
  const result = await quiet(() => run(['apply', '--shard', '001'], { root }));

  assert.equal(result.repaired, 0);
  assert.deepEqual(result.repair_conflicts, [{
    relation_row: 2, source_sense_id: 'w170946-s1', target_sense_id: 'w205046-s1',
    conflict: { kind: 'surviving_relation', relation_row: 1,
      source_sense_id: 'w205046-s1', target_sense_id: 'w170946-s1' },
  }]);
  const applied = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  assert.deepEqual(applied, [existingId, text]);
});

test('apply excludes a same-shard ID pair removed by a saved Drop before choosing repairs', async (t) => {
  const existingId = { source_record_id: 'w205046', source_sense_id: 'w205046-s1',
    target_record_id: 'w170946', target_sense_id: 'w170946-s1', type: 'scene', relevance: 4,
    reverse_type: 'scene', reverse_relevance: 4, candidate_assignment_version: 1,
    candidate_forms: ['말170946'], reverse_candidate_forms: [] };
  const repair = textRelation('w170946-s1', 'w205046-s1');
  const root = await repositoryFromRows(t, {
    localSenseIds: ['w170946-s1', 'w205046-s1'], relations: [existingId, repair],
  });
  const linkTargets = new Map([[`w170946-s1\u0000${repair.text}`, 'w205046-s1']]);
  const dropIds = new Set([`w205046-s1\u0000w170946-s1`]);

  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const view = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  await save(root, decisionTextForView(view, { linkTargets, dropIds }));
  const result = await quiet(() => run(['apply', '--shard', '001'], { root }));

  assert.equal(result.repair_conflicts.length, 0);
  assert.equal(result.repaired, 1);
  assert.equal(result.removed, 1);
  const applied = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  assert.equal(applied.length, 1);
  assert.equal(applied[0].source_sense_id, 'w170946-s1');
  assert.equal(applied[0].target_sense_id, 'w205046-s1');
});

test('deleting an ID Relation from shard 001 never writes a foreign shard Drop', async (t) => {
  const root = await repository(t, { crossShardTarget: true });
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nD 1\n');
  await quiet(() => run(['apply', '--shard', '001'], { root }));
  const drops = parseDropJsonl(await readFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), 'utf8'));
  assert.ok(drops.some((row) => row.source_sense_id === 'w1-s1' && row.candidate === '반짝' && row.reason === 'z'));
  assert.equal(drops.some((row) => row.source_sense_id === 'w2-s1'), false);
  await assert.rejects(access(path.join(root, 'data/relation-drops/drop-002.jsonl')), { code: 'ENOENT' });
});

test('deleting a text-only Relation creates only its local orphan Drop', async (t) => {
  const root = await repository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nD 3\n');
  const result = await quiet(() => run(['apply', '--shard', '001'], { root }));
  assert.equal(result.removed, 1);
  const relations = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  assert.equal(relations.some((row) => row.text === '어렴풋이'), false);
  const drops = parseDropJsonl(await readFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), 'utf8'));
  assert.ok(drops.some((row) => row.source_sense_id === 'w1-s1' && row.candidate === '어렴풋이' && row.reason === 'z'));
});

test('invalid saved Link Repair fails before either Relation or Drop file changes', async (t) => {
  const root = await repository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nL 2 T2\n');
  const checkpointPath = path.join(root, '.warroom-scratch/relation-edit-001.json');
  const checkpoint = JSON.parse(await readFile(checkpointPath, 'utf8'));
  checkpoint.decisions[0].target_record_id = 'w9999';
  checkpoint.decisions[0].target_sense_id = 'w9999-s1';
  await writeFile(checkpointPath, `${JSON.stringify(checkpoint)}\n`);
  const relationPath = path.join(root, 'data/relations/relation-001.jsonl');
  const dropPath = path.join(root, 'data/relation-drops/drop-001.jsonl');
  const relationBefore = await readFile(relationPath, 'utf8');
  const dropBefore = await readFile(dropPath, 'utf8');
  await assert.rejects(quiet(() => run(['apply', '--shard', '001'], { root })), /does not target an exact same-spelling Canonical sense/u);
  assert.equal(await readFile(relationPath, 'utf8'), relationBefore);
  assert.equal(await readFile(dropPath, 'utf8'), dropBefore);
});

test('refresh-pending renders current target glosses and aliases without changing the checkpoint', async (t) => {
  const root = await repository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const checkpointPath = path.join(root, '.warroom-scratch/relation-edit-001.json');
  const checkpointBefore = await readFile(checkpointPath, 'utf8');
  const stale = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  const staleRepair = stale.senses[0].relations.find((row) => row.text === '물결');
  assert.deepEqual(staleRepair.targets.map((target) => target.alias), ['T1', 'T2']);

  await updateTargetGloss(root, '물이 끓으며 거품이 일어나는 모양.');
  await addTargetCompetitor(root);
  const stillStale = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  assert.deepEqual(stillStale, stale, 'resume alone keeps the original prepared view until refresh');

  const refreshed = await quiet(() => run(['refresh-pending', '--shard', '001'], { root }));
  assert.equal(refreshed.current_chunk, '001');
  assert.equal(refreshed.active_changed, true);
  assert.equal(await readFile(checkpointPath, 'utf8'), checkpointBefore);
  const current = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  const currentRepair = current.senses[0].relations.find((row) => row.text === '물결');
  assert.deepEqual(currentRepair.targets.map((target) => target.alias), ['T1', 'T2', 'T3']);
  assert.equal(currentRepair.targets[1].gloss, '물이 끓으며 거품이 일어나는 모양.');
  assert.equal(refreshed.current_view.senses[0].relations.find((row) => row.text === '물결').targets.length, 3);
});

test('refresh-pending detects Relation row rebinding and ignores unrelated Git changes', async (t) => {
  const root = await repository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const checkpointPath = path.join(root, '.warroom-scratch/relation-edit-001.json');
  const checkpointBefore = await readFile(checkpointPath, 'utf8');
  const stale = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  await swapRelationRows(root, 1, 4, 'Reorder rows before resuming a pending Stage 3 chunk');
  const refreshed = await quiet(() => run(['refresh-pending', '--shard', '001'], { root }));
  assert.equal(refreshed.active_changed, true, 'hidden persisted row bindings must be refreshed too');
  assert.equal(await readFile(checkpointPath, 'utf8'), checkpointBefore);
  const current = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  assert.notDeepEqual(current, stale);
  assert.equal(current.senses[0].relations[0].target, '유영');

  await writeFile(path.join(root, 'unrelated-notes.md'), 'Documentation-only maintainer change.\n');
  git(root, 'add', 'unrelated-notes.md');
  git(root, 'commit', '-qm', 'Update unrelated documentation');
  const afterDocs = await quiet(() => run(['refresh-pending', '--shard', '001'], { root }));
  assert.equal(afterDocs.active_changed, false);
  assert.equal(afterDocs.current_view.senses[0].relations[0].target, '유영');
  assert.equal(await readFile(checkpointPath, 'utf8'), checkpointBefore);
});

test('refresh-pending refuses to rebind a completed chunk after its rendered input changes', async (t) => {
  const root = await repository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nD 1\n');
  const checkpointPath = path.join(root, '.warroom-scratch/relation-edit-001.json');
  const viewPath = path.join(root, '.warroom-scratch/relation-edit-001/chunk-001.json');
  const checkpointBefore = await readFile(checkpointPath, 'utf8');
  const completedViewBefore = await readFile(viewPath, 'utf8');
  await updateSourceGloss(root, '물이 깊고 차갑게 흐르는 모양.');

  await assert.rejects(quiet(() => run(['refresh-pending', '--shard', '001'], { root })), /completed chunk 001 inputs changed/u);
  assert.equal(await readFile(checkpointPath, 'utf8'), checkpointBefore);
  assert.equal(await readFile(viewPath, 'utf8'), completedViewBefore);
});

test('apply refuses Drop and Link Repair decisions after their prepared Relation rows change', async (t) => {
  const root = await repository(t);
  await addSecondSenseTextRelation(root);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nD 1\n');

  await swapRelationRows(root, 1, 4, 'Reorder ID Relations after a saved Drop');
  let relationPath = path.join(root, 'data/relations/relation-001.jsonl');
  let dropPath = path.join(root, 'data/relation-drops/drop-001.jsonl');
  let relationBefore = await readFile(relationPath, 'utf8');
  let dropBefore = await readFile(dropPath, 'utf8');
  await assert.rejects(quiet(() => run(['apply', '--shard', '001'], { root })), /no longer matches its prepared Relation input/u);
  assert.equal(await readFile(relationPath, 'utf8'), relationBefore);
  assert.equal(await readFile(dropPath, 'utf8'), dropBefore);

  await rm(path.join(root, '.warroom-scratch'), { recursive: true, force: true });
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nL 2 T2\n');
  await swapRelationRows(root, 2, 5, 'Move a Link Repair candidate to a different source Sense');
  relationBefore = await readFile(relationPath, 'utf8');
  dropBefore = await readFile(dropPath, 'utf8');
  await assert.rejects(quiet(() => run(['apply', '--shard', '001'], { root })), /no longer matches its prepared Relation input/u);
  assert.equal(await readFile(relationPath, 'utf8'), relationBefore);
  assert.equal(await readFile(dropPath, 'utf8'), dropBefore);
});

test('apply refuses saved decisions when the prepared source Sense gloss changes', async (t) => {
  const root = await repository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nD 1\n');
  await updateSourceGloss(root, '물이 깊고 차갑게 흐르는 모양.');

  const relationPath = path.join(root, 'data/relations/relation-001.jsonl');
  const dropPath = path.join(root, 'data/relation-drops/drop-001.jsonl');
  const relationBefore = await readFile(relationPath, 'utf8');
  const dropBefore = await readFile(dropPath, 'utf8');
  await assert.rejects(quiet(() => run(['apply', '--shard', '001'], { root })), /source Sense changed after prepare/u);
  assert.equal(await readFile(relationPath, 'utf8'), relationBefore);
  assert.equal(await readFile(dropPath, 'utf8'), dropBefore);
});

test('apply refuses Link Repair when a selected target Sense gloss changes after preparation', async (t) => {
  const root = await repository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nL 2 T2\n');
  await updateTargetGloss(root, '물이 끓으며 거품이 일어나는 모양.');

  const relationPath = path.join(root, 'data/relations/relation-001.jsonl');
  const dropPath = path.join(root, 'data/relation-drops/drop-001.jsonl');
  const relationBefore = await readFile(relationPath, 'utf8');
  const dropBefore = await readFile(dropPath, 'utf8');
  await assert.rejects(quiet(() => run(['apply', '--shard', '001'], { root })), /target meanings or same-spelling choices changed after prepare/u);
  assert.equal(await readFile(relationPath, 'utf8'), relationBefore);
  assert.equal(await readFile(dropPath, 'utf8'), dropBefore);
});

test('apply refuses Link Repair when a new same-spelling target Sense appears after preparation', async (t) => {
  const root = await repository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nL 2 T2\n');
  await addTargetCompetitor(root);

  const relationPath = path.join(root, 'data/relations/relation-001.jsonl');
  const dropPath = path.join(root, 'data/relation-drops/drop-001.jsonl');
  const relationBefore = await readFile(relationPath, 'utf8');
  const dropBefore = await readFile(dropPath, 'utf8');
  await assert.rejects(quiet(() => run(['apply', '--shard', '001'], { root })), /target meanings or same-spelling choices changed after prepare/u);
  assert.equal(await readFile(relationPath, 'utf8'), relationBefore);
  assert.equal(await readFile(dropPath, 'utf8'), dropBefore);
});

const judgmentView = (view) => ({
  ...Object.fromEntries(['chunk', 'total_chunks', 'relation_count'].map((key) => [key, view[key]])),
  senses: view.senses.map(({ source, relations }) => ({ source, relations: relations.map((relation) => 'text' in relation
    ? { n: relation.n, text: relation.text, type: relation.type, tier: relation.tier,
      targets: relation.targets.map(({ alias, lemma, pos, gloss }) => ({ alias, lemma, pos, gloss })) }
    : { n: relation.n, target: relation.target, type: relation.type, tier: relation.tier,
      ...('target_pos' in relation ? { target_pos: relation.target_pos, target_gloss: relation.target_gloss } : {}),
      ...(relation.target_skip === true ? { target_skip: true } : {}) }) })),
});

test('compact prompt view round-trips every judgment field, including delimiter-like text', () => {
  const awkward = 'tab\there\nline\rcr \\ back\\t | "quote" 😀 \u2028';
  const view = { chunk: '007', total_chunks: 99, relation_count: 5, senses: [
    { source: { lemma: '가', pos: 'noun', gloss: awkward }, relations: [
      { n: 1, target: '나', target_record_id: 'r', target_sense_id: 's', type: 'near', tier: 1 },
      { n: 2, text: awkward, type: 'mood', tier: 9, targets: [
        { alias: 'T1', record_id: 'a', lemma: '다', sense_id: 'b', pos: 'noun', gloss: awkward },
        { alias: 'T2', record_id: 'c', lemma: '다', sense_id: 'd', pos: 'verb', gloss: 'g' }] },
      { n: 3, text: '없음', type: 'scene', tier: 2, targets: [] }] },
    { source: { lemma: '라', pos: 'verb', gloss: '' }, relations: [
      { n: 4, target: awkward, target_record_id: 'r', target_sense_id: 's', target_pos: 'noun', target_gloss: awkward,
        type: 'action', tier: 5 },
      { n: 51, text: '하나', type: 'sensory', tier: 4, targets: [
        { alias: 'T1', record_id: 'e', lemma: '하나', sense_id: 'f', pos: 'noun', gloss: 'x' }] }] }] };
  const prompt = renderPromptView(view);
  assert.equal(prompt.split('\n').length, 1 + 10, 'delimiters inside fields never add rows');
  assert.equal(prompt.split('\n')[0], 'chunk 007/099 relations 5');
  assert.doesNotMatch(prompt, /record_id|sense_id/u);
  assert.deepEqual(parsePromptView(prompt), judgmentView(view));
  assert.equal(escapeField('\\\t\n\r'), '\\\\\\t\\n\\r');
  for (const bad of ['chunk 1', 'chunk 001/001 relations 0\nX1\ta\tnear\t1', 'chunk 001/001 relations 1\nS\ta\tb\\q\tc',
    'chunk 001/001 relations 1\nS\ta\tb\tc\nT1\ta\tb\tc', 'chunk 001/001 relations 1\nS\ta\tb\tc\nI1\ta\tnear\tx']) {
    assert.throws(() => parsePromptView(bad), undefined, bad);
  }
});

test('#5745 a single-Sense unique ID target shows its gloss so a proper-noun target can be judged and deleted', async (t) => {
  const root = await repository(t);
  const canonicalPath = path.join(root, 'data/canonical/stdict-0001.jsonl');
  const canonicalRows = (await readFile(canonicalPath, 'utf8')).trimEnd().split('\n').map(JSON.parse);
  const bookGloss = '영국의 철학자 흄이 지은 책.';
  canonicalRows.find((record) => record.id === 'w4').senses[0].gloss = bookGloss;
  await writeFile(canonicalPath, jsonl(canonicalRows));
  git(root, 'add', 'data/canonical/stdict-0001.jsonl');
  git(root, 'commit', '-qm', 'Single-Sense proper-noun target');

  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const { prompt_view: prompt, ...view } = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  const row = view.senses[0].relations.find((relation) => relation.target === '유영');
  assert.deepEqual([row.target_pos, row.target_gloss], ['noun', bookGloss]);
  assert.ok(prompt.split('\n').includes(`I${row.n}\t유영\tassociation\t5\tnoun\t${bookGloss}`));
  assert.deepEqual(parsePromptView(prompt), judgmentView(view));

  await save(root, `chunk 001\nD ${row.n}\n`);
  await quiet(() => run(['apply', '--shard', '001'], { root }));
  const relations = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  assert.equal(relations.some((relation) => relation.target_sense_id === 'w4-s1'), false);
  const drops = parseDropJsonl(await readFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), 'utf8'));
  assert.ok(drops.some((drop) => drop.source_sense_id === 'w1-s1' && drop.candidate === '유영' && drop.reason === 'z'));
});

test('read-chunk and refresh-pending expose prompt_view beside the unchanged JSON view only', async (t) => {
  const root = await repository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const prepared = await readFile(path.join(root, '.warroom-scratch/relation-edit-001/chunk-001.json'), 'utf8');
  assert.doesNotMatch(prepared, /prompt_view/u);
  const { prompt_view: prompt, ...view } = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  assert.equal(typeof prompt, 'string');
  assert.deepEqual(parsePromptView(prompt), judgmentView(view));
  const refreshed = await quiet(() => run(['refresh-pending', '--shard', '001'], { root }));
  assert.equal(refreshed.prompt_view, prompt);
  assert.deepEqual(refreshed.current_view, view);
  assert.equal(await readFile(path.join(root, '.warroom-scratch/relation-edit-001/chunk-001.json'), 'utf8'), prepared);
  await save(root, 'chunk 001\nnone\n');
  const done = await quiet(() => run(['refresh-pending', '--shard', '001'], { root }));
  assert.equal(done.prompt_view, null);
  assert.equal(done.current_view, null);
});

// ---- explicit chunk API (#3149 PR 1) ----
async function threeChunkRepository(t) {
  const ids = ['w900001-s1', 'w900002-s1', 'w900003-s1'];
  const rows = [];
  ids.forEach((id, index) => {
    for (let i = 0; i < 360; i += 1) {
      rows.push({ source_record_id: id.replace(/-s\d+$/u, ''), source_sense_id: id, text: `미등록${index}x${i}`, type: 'scene', relevance: 4 });
    }
  });
  // Competing ID pair across chunks 001 and 002.
  rows.splice(0, 0, textRelation('w900001-s1', 'w900002-s1'));
  rows.splice(361, 0, textRelation('w900002-s1', 'w900001-s1'));
  return repositoryFromRows(t, { localSenseIds: ids, relations: rows });
}

function viewRow(view, text) {
  for (const sense of view.senses) for (const relation of sense.relations) if (relation.text === text) return relation;
  throw new Error(`no relation ${text}`);
}

async function saveExplicit(root, chunk, text, sha) {
  const input = path.join(root, '.warroom-scratch', `decisions-${chunk}.txt`);
  await mkdir(path.dirname(input), { recursive: true });
  await writeFile(input, text, 'utf8');
  return quiet(() => run(['save-chunk', '--shard', '001', '--chunk', chunk, '--in', input, '--expect-view-sha256', sha], { root }));
}

async function chunkDecisions(root) {
  const views = {};
  for (const chunk of ['001', '002', '003']) views[chunk] = await quiet(() => run(['read-chunk', '--shard', '001', '--chunk', chunk], { root }));
  const texts = {
    '001': `chunk 001\nD ${viewRow(views['001'], '미등록0x5').n}\nL ${viewRow(views['001'], '말900002').n} T1\n`,
    '002': `chunk 002\nL ${viewRow(views['002'], '말900001').n} T1\nD ${viewRow(views['002'], '미등록1x7').n} ${viewRow(views['002'], '미등록1x3').n}\n`,
    '003': 'chunk 003\nnone\n',
  };
  return { views, texts };
}

test('explicit chunk saves in any completion order give identical checkpoint and apply results', async (t) => {
  const outcomes = [];
  for (const order of [['001', '002', '003'], ['003', '001', '002'], 'serial']) {
    const root = await threeChunkRepository(t);
    assert.equal((await quiet(() => run(['prepare', '--shard', '001'], { root }))).chunk_count, 3);
    const { views, texts } = await chunkDecisions(root);
    assert.equal(views['001'].completed, false);
    if (order === 'serial') {
      for (const chunk of ['001', '002', '003']) await save(root, texts[chunk]);
    } else {
      for (const chunk of order) await saveExplicit(root, chunk, texts[chunk], views[chunk].view_sha256);
    }
    const checkpoint = JSON.parse(await readFile(path.join(root, '.warroom-scratch/relation-edit-001.json'), 'utf8'));
    assert.deepEqual(checkpoint.completed_chunks, ['001', '002', '003']);
    const result = await quiet(() => run(['apply', '--shard', '001'], { root }));
    outcomes.push({
      checkpoint: JSON.stringify(checkpoint),
      result: JSON.stringify(result),
      relations: await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'),
      drops: await readFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), 'utf8'),
    });
  }
  assert.deepEqual(outcomes[1], outcomes[0], 'completion order does not change checkpoint or apply bytes');
  const { checkpoint: _serialCheckpoint, ...serialRest } = outcomes[2];
  const { checkpoint: _explicitCheckpoint, ...explicitRest } = outcomes[0];
  assert.deepEqual(serialRest, explicitRest, 'explicit saves apply identically to the serial path (whose append order is unchanged)');
});

test('explicit chunk save is idempotent and rejects different, stale, partial, and malformed input', async (t) => {
  const root = await threeChunkRepository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const { views, texts } = await chunkDecisions(root);
  const checkpointPath = path.join(root, '.warroom-scratch/relation-edit-001.json');
  const sha = (chunk) => views[chunk].view_sha256;

  await assert.rejects(saveExplicit(root, '001', texts['001'], 'f'.repeat(64)), /view changed since it was launched/u);
  await assert.rejects(saveExplicit(root, '001', 'chunk 001\nL 1 T99\n', sha('001')), /not an exact Canonical target|unknown|text-only/u);
  await assert.rejects(saveExplicit(root, '001', 'chunk 002\nnone\n', sha('001')), /must begin with "chunk 001"/u);
  await assert.rejects(saveExplicit(root, '001', 'chunk 001\nD 1\nD 1\n', sha('001')), /unknown or repeated/u);
  const empty = await readFile(checkpointPath, 'utf8');
  assert.deepEqual(JSON.parse(empty).completed_chunks, []);

  const first = await saveExplicit(root, '001', texts['001'], sha('001'));
  assert.equal(first.already_saved, false);
  await saveExplicit(root, '003', texts['003'], sha('003'));
  const saved = await readFile(checkpointPath, 'utf8');

  const again = await saveExplicit(root, '001', texts['001'], sha('001'));
  assert.equal(again.already_saved, true);
  const [header, ...lines] = texts['001'].trim().split('\n');
  const reordered = await saveExplicit(root, '001', [header, ...lines.reverse()].join('\n'), sha('001'));
  assert.equal(reordered.already_saved, true, 'row order alone is the same decision set');
  assert.equal((await saveExplicit(root, '003', 'chunk 003\nnone\n', sha('003'))).already_saved, true);
  assert.equal(await readFile(checkpointPath, 'utf8'), saved, 'idempotent re-save leaves the checkpoint untouched');

  await assert.rejects(saveExplicit(root, '001', `chunk 001\nD ${viewRow(views['001'], '미등록0x5').n}\n`, sha('001')), /already saved with different decisions/u);
  await assert.rejects(saveExplicit(root, '001', 'chunk 001\nnone\n', sha('001')), /already saved with different decisions/u);
  await assert.rejects(saveExplicit(root, '003', `chunk 003\nD ${viewRow(views['003'], '미등록2x1').n}\n`, sha('003')), /already saved with different decisions/u);
  assert.equal(await readFile(checkpointPath, 'utf8'), saved);

  // Partial/corrupt: decisions exist for a chunk that is not completed.
  const corrupt = JSON.parse(saved);
  corrupt.decisions.push({ chunk: '002', row: corrupt.decisions[0].row, action: 'drop' });
  await writeFile(checkpointPath, `${JSON.stringify(corrupt)}\n`);
  await assert.rejects(saveExplicit(root, '002', texts['002'], sha('002')), /incomplete or unknown chunk/u);
});

test('explicit chunk options are validated and refresh-pending reports per-chunk digests', async (t) => {
  const root = await threeChunkRepository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await assert.rejects(quiet(() => run(['read-chunk', '--shard', '001', '--chunk', '001', '--batch', '01', '--part', '01'], { root })), /cannot be combined/u);
  await assert.rejects(quiet(() => run(['read-chunk', '--shard', '001', '--chunk', '9'], { root })), /three-digit/u);
  await assert.rejects(quiet(() => run(['read-chunk', '--shard', '001', '--chunk', '004'], { root })), /outside 001/u);
  await assert.rejects(quiet(() => run(['save-chunk', '--shard', '001', '--chunk', '001', '--in', 'x'], { root })), /requires --expect-view-sha256/u);
  const { views, texts } = await chunkDecisions(root);

  const before = await quiet(() => run(['refresh-pending', '--shard', '001'], { root }));
  assert.deepEqual(before.pending_view_sha256, { '001': views['001'].view_sha256, '002': views['002'].view_sha256, '003': views['003'].view_sha256 });

  // Change only the source gloss of chunk 003's Sense.
  const canonicalPath = path.join(root, 'data/canonical/stdict-0001.jsonl');
  const rows = (await readFile(canonicalPath, 'utf8')).trimEnd().split('\n').map(JSON.parse);
  rows.find((record) => record.id === 'w900003').senses[0].gloss = '바뀐 뜻.';
  await writeFile(canonicalPath, jsonl(rows));
  git(root, 'add', 'data/canonical/stdict-0001.jsonl');
  git(root, 'commit', '-qm', 'Change chunk 003 gloss');
  const after = await quiet(() => run(['refresh-pending', '--shard', '001'], { root }));
  assert.equal(after.pending_view_sha256['001'], before.pending_view_sha256['001']);
  assert.equal(after.pending_view_sha256['002'], before.pending_view_sha256['002']);
  assert.notEqual(after.pending_view_sha256['003'], before.pending_view_sha256['003']);
  await assert.rejects(saveExplicit(root, '003', texts['003'], views['003'].view_sha256), /view changed since it was launched/u);

  // A completed chunk whose input changes is refused by refresh.
  await saveExplicit(root, '001', texts['001'], views['001'].view_sha256);
  rows.find((record) => record.id === 'w900001').senses[0].gloss = '또 바뀐 뜻.';
  await writeFile(canonicalPath, jsonl(rows));
  git(root, 'add', 'data/canonical/stdict-0001.jsonl');
  git(root, 'commit', '-qm', 'Change completed chunk 001 gloss');
  await assert.rejects(quiet(() => run(['refresh-pending', '--shard', '001'], { root })), /completed chunk 001 inputs changed/u);
});

test('#6555 projected other-shard rows give the full-path views, apply results, report, and files', async (t) => {
  const idRelation = (source, target, forms) => ({ source_record_id: source.replace(/-s\d+$/u, ''), source_sense_id: source,
    target_record_id: target.replace(/-s\d+$/u, ''), target_sense_id: target, type: 'scene', relevance: 4,
    reverse_type: 'scene', reverse_relevance: 4, candidate_assignment_version: 1, candidate_forms: forms,
    reverse_candidate_forms: [] });
  const conflicting = textRelation('w170946-s1', 'w205046-s1');
  const localRepair = textRelation('w170947-s1', 'w170948-s1');
  const build = async () => {
    const root = await repositoryFromRows(t, {
      localSenseIds: ['w170946-s1', 'w170947-s1', 'w170948-s1'], externalSenseIds: ['w205046-s1', 'w205047-s1'],
      relations: [conflicting, idRelation('w170947-s1', 'w205046-s1', ['말205046']), localRepair],
      // One other-shard row touches this shard (an ID pair conflict); the other names no Sense of it.
      externalRelations: [idRelation('w205046-s1', 'w170946-s1', ['말170946']),
        idRelation('w205047-s1', 'w205046-s1', ['말205046'])],
    });
    await writeFile(path.join(root, 'data/relation-drops/drop-002.jsonl'), serializeDropJsonl([
      { source_record_id: 'w205047', source_sense_id: 'w205047-s1', candidate: '무관', reason: 'x' },
    ]));
    git(root, 'add', 'data');
    git(root, 'commit', '-qm', 'Add an unrelated other-shard Drop');
    return root;
  };
  const linkTargets = new Map([[`w170946-s1\u0000${conflicting.text}`, 'w205046-s1'],
    [`w170947-s1\u0000${localRepair.text}`, 'w170948-s1']]);
  const outcome = async (root, fullOtherRows) => {
    const cli = (args) => quiet(() => run([...args, '--shard', '001'], { root, fullOtherRows }));
    const prepared = await cli(['prepare']);
    const view = await cli(['read-chunk']);
    await save(root, decisionTextForView(view, { linkTargets, dropIds: new Set(['w170947-s1\u0000w205046-s1']) }));
    const applied = await cli(['apply']);
    const files = await Promise.all(['data/relations/relation-001.jsonl', 'data/relation-drops/drop-001.jsonl']
      .map((file) => readFile(path.join(root, file), 'utf8')));
    return { prepared, view, applied, report: await cli(['report']), files };
  };
  const projected = await outcome(await build(), false);
  assert.deepEqual(projected, await outcome(await build(), true));
  assert.equal(projected.applied.repaired, 1);
  assert.equal(projected.applied.repair_conflicts[0].conflict.kind, 'other_shard_relation');
});

test('#6555 amend recovers a PR\'s decisions from its diff and rebuilds it from base like apply would', async (t) => {
  const files = ['data/relations/relation-001.jsonl', 'data/relation-drops/drop-001.jsonl'];
  const read = (root) => Promise.all(files.map((file) => readFile(path.join(root, file), 'utf8')));
  const head = (root) => spawnSync('git', ['rev-parse', 'HEAD'], { cwd: root, encoding: 'utf8' }).stdout.trim();
  const applied = async (decisions) => {
    const root = await repository(t);
    await quiet(() => run(['prepare', '--shard', '001'], { root }));
    await save(root, decisions);
    await quiet(() => run(['apply', '--shard', '001'], { root }));
    return root;
  };
  const root = await applied('chunk 001\nD 1\nL 2 T2\n');
  const base = head(root);
  git(root, 'commit', '-qam', 'Stage 3 edits');
  const cli = (args) => quiet(() => run([...args, '--shard', '001', '--base', base], { root }));
  assert.deepEqual((await cli(['decisions'])).decisions.map(({ row, action, target_sense_id }) => [row, action, target_sense_id]),
    [[1, 'drop', undefined], [2, 'repair', 'w3-s2']]);

  const input = path.join(root, '.warroom-scratch', 'delta.txt');
  await writeFile(input, 'amend\nK 1\nD 3\n');
  const first = await cli(['amend', '--in', input]);
  assert.equal(first.status, 'applied');
  assert.deepEqual(await read(root), await read(await applied('chunk 001\nL 2 T2\nD 3\n')),
    'the amended PR equals a fresh apply of the amended decisions');
  const again = await cli(['amend', '--in', input]);
  assert.deepEqual([again.status, again.outputs], ['already-applied', first.outputs], 'the same delta replays to the same bytes');
  const listed = await cli(['decisions', '--senses', 'w1-s1']);
  assert.deepEqual(listed.rows.map(({ row, action }) => [row, action]), [[1, 'drop'], [2, 'repair'], [3, 'keep'], [4, 'keep']],
    'decisions read the committed PR, and --senses lists every base row of those Senses');
  for (const delta of ['amend\nD 9\n', 'amend\nL 3 w3-s2\n', 'drop 1\n']) {
    await writeFile(input, delta);
    await assert.rejects(cli(['amend', '--in', input]), (error) => error instanceof RefineInputError, delta);
  }

  await writeFile(path.join(root, files[0]), `${(await readFile(path.join(root, files[0]), 'utf8'))}${JSON.stringify({
    id: 'w1', sid: 'w1-s1', tt: '새말', tp: 'mood', rv: 1 })}\n`);
  git(root, 'commit', '-qam', 'Add a Relation by hand');
  await assert.rejects(cli(['decisions']), /adds or reorders Relation rows/u);
});

// #8784 PR-2: a Stage 3 PR replayed by relation key onto a newer Polish master keeps its row-based review amend.
test('#8784 a replayed Stage 3 PR still lists and amends its own decisions from the latest base', async (t) => {
  const { apply: polish } = await import('./polish-cli.mjs');
  const { replay } = await import('./replay-cli.mjs');
  const root = await repository(t);
  const out = (...args) => spawnSync('git', args, { cwd: root, encoding: 'utf8' }).stdout.trim();
  const base = out('rev-parse', 'HEAD');
  git(root, 'switch', '-qc', 's3');
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  await save(root, 'chunk 001\nD 1\nL 2 T2\n');
  await quiet(() => run(['apply', '--shard', '001'], { root }));
  git(root, 'commit', '-qam', 'Stage 3 edits');
  const ours = out('rev-parse', 'HEAD');
  git(root, 'switch', '-q', 'master');
  await polish({ edits: [
    { op: 'set', source_sense_id: 'w1-s1', text: '어렴풋이', type: 'sensory', relevance: 2, reason: 'Polish' },
    { op: 'add', source_sense_id: 'w1-s1', text: '고요한 호수', type: 'scene', relevance: 3, reason: 'Polish' },
  ] }, { root });
  git(root, 'commit', '-qam', 'Polish');
  const theirs = out('rev-parse', 'HEAD');
  git(root, 'switch', '-q', 's3');
  spawnSync('git', ['merge', '-q', '--no-edit', theirs], { cwd: root });
  const replayed = await replay({ base, ours, theirs }, root);
  assert.deepEqual(replayed.files.map((file) => [file.path, file.conflicts]),
    [['data/relation-drops/drop-001.jsonl', []], ['data/relations/relation-001.jsonl', []]]);
  git(root, 'add', '-A', 'data');
  git(root, 'commit', '-qm', 'Replay Stage 3 onto Polish');
  const relations = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  assert.deepEqual(relations.map((row) => [row.target_sense_id ?? row.text, row.type]),
    [['w3-s2', 'scene'], ['어렴풋이', 'sensory'], ['w4-s1', 'association'], ['고요한 호수', 'scene']]);

  const cli = (args) => quiet(() => run([...args, '--shard', '001', '--base', theirs], { root }));
  assert.deepEqual((await cli(['decisions'])).decisions.map(({ row, action, target_sense_id }) => [row, action, target_sense_id]),
    [[1, 'drop', undefined], [2, 'repair', 'w3-s2']]);
  const input = path.join(root, '.warroom-scratch', 'delta.txt');
  await writeFile(input, 'amend\nK 1\n');
  assert.equal((await cli(['amend', '--in', input])).status, 'applied');
  const amended = parseRelationJsonl(await readFile(path.join(root, 'data/relations/relation-001.jsonl'), 'utf8'));
  assert.deepEqual(amended.map((row) => [row.target_sense_id ?? row.text, row.type]),
    [['w2-s1', 'sensory'], ['w3-s2', 'scene'], ['어렴풋이', 'sensory'], ['w4-s1', 'association'], ['고요한 호수', 'scene']]);
});

// ---- #10265 confirmed Skip markers ----
async function commitSelection(root, skip, shard = '001') {
  const canonical = (await readFile(path.join(root, `data/canonical/stdict-0${shard}.jsonl`), 'utf8')).trimEnd().split('\n').map(JSON.parse);
  await mkdir(path.join(root, 'data/relation-selection'), { recursive: true });
  await writeFile(path.join(root, `data/relation-selection/selection-${shard}.jsonl`), jsonl(canonical.flatMap((record) =>
    record.senses.map((sense) => ({ id: sense.id, d: skip.includes(sense.id) ? 's' : 'p' })))));
  git(root, 'add', 'data/relation-selection');
  git(root, 'commit', '-qm', `Selection ${shard}`);
}

test('#10265 a formal prepare marks Skip sources and exact ID targets; a target shard without selection stays unmarked', async (t) => {
  const root = await repository(t, { crossShardTarget: true });
  await commitSelection(root, ['w1-s1', 'w4-s1']);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const { prompt_view: prompt, ...view } = await quiet(() => run(['read-chunk', '--shard', '001'], { root }));
  assert.equal(view.senses[0].source.skip, true);
  const kept = view.senses[0].relations.find((relation) => relation.target === '유영');
  const external = view.senses[0].relations.find((relation) => relation.target === '반짝');
  assert.equal(kept.target_skip, true);
  assert.equal(external.target_skip, undefined, 'shard 002 has no selection file: no guess');
  const lines = prompt.split('\n');
  assert.ok(lines.includes('S\t차분하다\tverb\t마음이 가라앉아 조용하다.\ts'));
  assert.ok(lines.includes(`I${kept.n}\t유영\tassociation\t5\tnoun\t물속에서 헤엄침.\ts`));
  assert.ok(lines.filter((line) => /^[XT]\d+\t/u.test(line)).every((line) => !line.endsWith('\ts')), 'Link Repair rows are unchanged');
  assert.deepEqual(parsePromptView(prompt), judgmentView(view));
  for (const bad of ['chunk 001/001 relations 1\nS\ta\tb\tc\tx\nI1\ta\tnear\t1',
    'chunk 001/001 relations 1\nS\ta\tb\tc\nI1\ta\tnear\t1\tn\tg\tp', 'chunk 001/001 relations 1\nS\ta\tb\tc\nI1\ta\tnear\t1\ts']) {
    assert.throws(() => parsePromptView(bad), undefined, bad);
  }
  // The Drop of a marked row still runs the ordinary apply, orphan `z` accounting and verify.
  await save(root, `chunk 001\nD ${kept.n}\n`);
  await quiet(() => run(['apply', '--shard', '001'], { root }));
  const drops = parseDropJsonl(await readFile(path.join(root, 'data/relation-drops/drop-001.jsonl'), 'utf8'));
  assert.ok(drops.some((drop) => drop.source_sense_id === 'w1-s1' && drop.candidate === '유영' && drop.reason === 'z'));
});

test('#10265 refresh of a checkpoint prepared before the policy injects no marker into completed or pending chunks', async (t) => {
  const root = await threeChunkRepository(t);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const checkpointPath = path.join(root, '.warroom-scratch/relation-edit-001.json');
  const legacy = JSON.parse(await readFile(checkpointPath, 'utf8'));
  delete legacy.view_policy;
  await writeFile(checkpointPath, `${JSON.stringify(legacy)}\n`);
  const viewDir = path.join(root, '.warroom-scratch/relation-edit-001');
  const before = await Promise.all(['001', '002', '003'].map((chunk) => readFile(path.join(viewDir, `chunk-${chunk}.json`), 'utf8')));
  await saveExplicit(root, '001', 'chunk 001\nnone\n', (await quiet(() => run(['read-chunk', '--shard', '001', '--chunk', '001'], { root }))).view_sha256);
  await commitSelection(root, ['w900001-s1', 'w900002-s1', 'w900003-s1']);
  const refreshed = await quiet(() => run(['refresh-pending', '--shard', '001'], { root }));
  assert.equal(refreshed.current_chunk, '002');
  assert.equal(refreshed.active_changed, false);
  assert.doesNotMatch(refreshed.prompt_view, /\ts$/mu);
  const after = await Promise.all(['001', '002', '003'].map((chunk) => readFile(path.join(viewDir, `chunk-${chunk}.json`), 'utf8')));
  assert.deepEqual(after, before, 'every prepared view keeps its pre-policy bytes');
  const checkpoint = JSON.parse(await readFile(checkpointPath, 'utf8'));
  assert.equal(checkpoint.view_policy, undefined);
  assert.deepEqual(checkpoint.completed_chunks, ['001']);
});

test('#10265 a policy checkpoint keeps the same markers and bindings across refresh; scoped Link Repair has none', async (t) => {
  const root = await threeChunkRepository(t);
  await commitSelection(root, ['w900002-s1']);
  await quiet(() => run(['prepare', '--shard', '001'], { root }));
  const chunk001 = await quiet(() => run(['read-chunk', '--shard', '001', '--chunk', '001'], { root }));
  const chunk002 = await quiet(() => run(['read-chunk', '--shard', '001', '--chunk', '002'], { root }));
  assert.ok(chunk002.senses.every((sense) => sense.source.skip === true));
  assert.ok(chunk001.senses.every((sense) => sense.source.skip === undefined));
  await saveExplicit(root, '001', 'chunk 001\nnone\n', chunk001.view_sha256);
  const refreshed = await quiet(() => run(['refresh-pending', '--shard', '001'], { root }));
  assert.equal(refreshed.current_chunk, '002');
  assert.equal(refreshed.active_changed, false);
  assert.equal(refreshed.pending_view_sha256['002'], chunk002.view_sha256);
  assert.match(refreshed.prompt_view, /^S\t[^\n]*\ts$/mu);

  const scopedRoot = await repositoryForScopedRepair(t);
  await commitSelection(scopedRoot, ['w600-s1']);
  await quiet(() => run(['prepare', '--shard', '001', '--batch', '02', '--part', '02'], { root: scopedRoot }));
  const scopedCheckpoint = JSON.parse(await readFile(path.join(scopedRoot, '.warroom-scratch/relation-edit-001-02-02.json'), 'utf8'));
  assert.equal(scopedCheckpoint.view_policy, undefined);
  const scoped = await quiet(() => run(['read-chunk', '--shard', '001', '--batch', '02', '--part', '02'], { root: scopedRoot }));
  assert.deepEqual(scoped.senses.map((sense) => sense.source), [{ lemma: '가식적', pos: 'noun', gloss: '말이나 행동 따위를 거짓으로 꾸미는 것.' }]);
});
