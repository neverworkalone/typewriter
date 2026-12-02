import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { access, cp, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { classifyChangedFiles, classifyChangedPathDiff, resolveChangeRange } from './changed-files.mjs';
import { classifyDeepGateDiff, classifyDeepGatePaths, routePrDeepGate } from './deep-gate.mjs';
import { runCli } from './run-category.mjs';

function git(directory, args) {
  return execFileSync('git', args, { cwd: directory, encoding: 'utf8' }).trim();
}

async function writeRepoFile(directory, filePath, contents) {
  const absolutePath = path.join(directory, filePath);
  await mkdir(path.dirname(absolutePath), { recursive: true });
  await writeFile(absolutePath, contents, 'utf8');
}

async function commit(directory, message) {
  git(directory, ['add', '-A']);
  git(directory, ['commit', '-qm', message]);
  return git(directory, ['rev-parse', 'HEAD']);
}

async function makePrWithAdvancedBase() {
  const directory = await mkdtemp(path.join(os.tmpdir(), 'typewriter-changed-paths-'));
  git(directory, ['init', '-q', '--initial-branch=master']);
  git(directory, ['config', 'user.name', 'CI fixture']);
  git(directory, ['config', 'user.email', 'ci-fixture@example.invalid']);
  const candidatePath = 'data/relation-candidates/152/152_02_a_codex.jsonl';
  const warRoomPath = 'tools/warroom/tests/test_issue_1555.py';

  await writeRepoFile(directory, candidatePath, '{"records":[]}\n');
  const commonSha = await commit(directory, 'common ancestor');

  git(directory, ['switch', '-q', '-c', 'candidate-pr']);
  await writeRepoFile(directory, candidatePath, '{"records":["candidate"]}\n');
  const pullRequestHeadSha = await commit(directory, 'candidate change');

  git(directory, ['switch', '-q', 'master']);
  // The target branch independently reaches the same Candidate tree after
  // the PR event. The PR diff still contains the Candidate change from its
  // merge-base, while the integration result no longer shows that path as a
  // change relative to the event base.
  await writeRepoFile(directory, candidatePath, '{"records":["candidate"]}\n');
  const pullRequestBaseSha = await commit(directory, 'event base catches up');

  await writeRepoFile(directory, warRoomPath, 'def test_unrelated_issue_1555():\n    pass\n');
  const integrationBaseSha = await commit(directory, 'unrelated War Room update');

  git(directory, ['merge', '--no-ff', '-q', 'candidate-pr', '-m', 'synthetic integration candidate']);
  const integrationHeadSha = git(directory, ['rev-parse', 'HEAD']);

  return {
    directory,
    candidatePath,
    warRoomPath,
    commonSha,
    pullRequestBaseSha,
    pullRequestHeadSha,
    integrationBaseSha,
    integrationHeadSha,
  };
}

test('PR path selection excludes unrelated changes present only in the synthetic merge base update', async () => {
  const fixture = await makePrWithAdvancedBase();
  try {
    const integrationRange = classifyChangedPathDiff(
      fixture.pullRequestBaseSha,
      fixture.integrationHeadSha,
      { cwd: fixture.directory },
    );
    assert.deepEqual(integrationRange.changedPaths, [fixture.warRoomPath]);
    assert.equal(integrationRange.runLevel, 'warroom');
    assert.equal(integrationRange.runWarRoomTests, true);

    const exactRange = resolveChangeRange({
      eventName: 'pull_request',
      integrationBaseSha: fixture.pullRequestBaseSha,
      integrationHeadSha: fixture.integrationHeadSha,
      pullRequestBaseSha: fixture.pullRequestBaseSha,
      pullRequestHeadSha: fixture.pullRequestHeadSha,
    }, {
      runGit: (args) => git(fixture.directory, args),
    });
    assert.equal(exactRange.changeBaseSha, fixture.commonSha);
    assert.equal(exactRange.changeHeadSha, fixture.pullRequestHeadSha);

    const prRange = classifyChangedPathDiff(
      exactRange.changeBaseSha,
      exactRange.changeHeadSha,
      { cwd: fixture.directory },
    );
    assert.deepEqual(prRange.changedPaths, [fixture.candidatePath]);
    assert.equal(prRange.runLevel, 'data');
    assert.equal(prRange.dataLane, 'candidate');
    assert.equal(prRange.runWarRoomTests, false);

    const deep = routePrDeepGate(classifyDeepGateDiff(
      exactRange.changeBaseSha,
      exactRange.changeHeadSha,
      { cwd: fixture.directory },
    ));
    assert.equal(deep.deepMode, 'none');
    assert.deepEqual(deep.selectedDeepChecks, []);
  } finally {
    await rm(fixture.directory, { recursive: true, force: true });
  }
});

test('merge-group path selection keeps the integration-candidate comparison', async () => {
  const fixture = await makePrWithAdvancedBase();
  try {
    const range = resolveChangeRange({
      eventName: 'merge_group',
      integrationBaseSha: fixture.pullRequestBaseSha,
      integrationHeadSha: fixture.integrationHeadSha,
    }, {
      runGit: (args) => git(fixture.directory, args),
    });
    assert.equal(range.changeBaseSha, fixture.pullRequestBaseSha);
    assert.equal(range.changeHeadSha, fixture.integrationHeadSha);

    const result = classifyChangedPathDiff(range.changeBaseSha, range.changeHeadSha, {
      cwd: fixture.directory,
    });
    assert.deepEqual(result.changedPaths, [fixture.warRoomPath]);
    assert.equal(result.runWarRoomTests, true);
  } finally {
    await rm(fixture.directory, { recursive: true, force: true });
  }
});

test('ci:pr classifies the source head while requiring the synthetic integration checkout', async () => {
  const fixture = await makePrWithAdvancedBase();
  try {
    const range = resolveChangeRange({
      eventName: 'pull_request',
      integrationBaseSha: fixture.pullRequestBaseSha,
      integrationHeadSha: fixture.integrationHeadSha,
      pullRequestBaseSha: fixture.pullRequestBaseSha,
      pullRequestHeadSha: fixture.pullRequestHeadSha,
    }, {
      runGit: (args) => git(fixture.directory, args),
    });

    await assert.rejects(runCli([
      'pr',
      '--base', range.changeBaseSha,
      '--head', range.changeHeadSha,
      '--validation-head', fixture.integrationHeadSha,
    ], {
      getCurrentHead: () => fixture.integrationHeadSha,
      classify: (baseSha, headSha) => {
        assert.equal(baseSha, range.changeBaseSha);
        assert.equal(headSha, fixture.pullRequestHeadSha);
        return {
          ...classifyDeepGatePaths(['scripts/ci/changed-files.mjs']),
          changedPaths: ['scripts/ci/changed-files.mjs'],
        };
      },
      executeLevel: async (level, options) => {
        assert.equal(level, 'pr');
        assert.equal(options.changedPaths.includes('scripts/ci/changed-files.mjs'), true);
        assert.equal(process.env.BASE_SHA, range.changeBaseSha);
        assert.equal(process.env.HEAD_SHA, fixture.pullRequestHeadSha);
        throw new Error('source-path classifier and validation checkout separated');
      },
    }), /source-path classifier and validation checkout separated/u);
  } finally {
    await rm(fixture.directory, { recursive: true, force: true });
  }
});

test('actual War Room and Stage 2 paths retain their existing validation selection', () => {
  const warRoom = classifyChangedFiles([
    { status: 'M', path: 'tools/warroom/warroom/stage2.py' },
  ]);
  assert.equal(warRoom.runLevel, 'warroom');
  assert.equal(warRoom.runWarRoomTests, true);

  const stage2 = classifyDeepGatePaths(['scripts/relation/admission.mjs']);
  assert.equal(stage2.deepMode, 'selective');
  assert.ok(stage2.selectedDeepChecks.length > 0);
});

test('only pure single-lane production data PRs use the lightweight data lane', () => {
  const lane = (changes, renames = []) => {
    const result = classifyChangedFiles(changes, renames);
    return `${result.runLevel}/${result.dataLane}`;
  };
  const candidate = { status: 'A', path: 'data/relation-candidates/271/271_01_a_claude.jsonl' };
  const relation = { status: 'M', path: 'data/relations/relation-055.jsonl' };
  const drop = { status: 'M', path: 'data/relation-drops/drop-055.jsonl' };
  assert.equal(lane([candidate]), 'data/candidate');
  assert.equal(lane([relation, drop]), 'data/relation');
  assert.equal(lane([{ status: 'A', path: 'data/relations/relation-429.jsonl' }]), 'data/relation');
  assert.equal(lane([candidate, relation]), 'normal/none');
  assert.equal(lane([relation, { status: 'M', path: 'scripts/relation/admission.mjs' }]), 'normal/none');
  assert.equal(lane([relation, { status: 'M', path: 'docs/relation-factory.md' }]), 'normal/none');
  assert.equal(lane([{ status: 'D', path: 'data/relations/relation-055.jsonl' }]), 'normal/none');
  assert.equal(lane([{ status: 'M', path: 'data/canonical/stdict-0055.jsonl' }]), 'normal/none');
  assert.equal(lane([{ status: 'A', path: 'data/relations/notes.txt' }]), 'normal/none');
  assert.equal(lane([candidate], [{ status: 'R100', oldPath: 'data/relation-candidates/271/x.jsonl', newPath: candidate.path }]), 'normal/none');
  assert.equal(lane([]), 'normal/none');
});

test('CI classifier and workflow changes select this regression test in PR Deep validation', () => {
  for (const changedPath of ['scripts/ci/changed-files.mjs', '.github/workflows/ci.yml']) {
    const classification = routePrDeepGate(classifyDeepGatePaths([changedPath]));
    assert.equal(classification.deepMode, 'selective', changedPath);
    assert.ok(classification.selectedDeepChecks.some((id) => (
      id.includes('Test exact PR changed-path selection and integration validation range')
    )), changedPath);
  }
});

test('pure Relation data integration candidates run the cross-shard verifier', async () => {
  const workflow = await readFile(new URL('../../.github/workflows/ci.yml', import.meta.url), 'utf8');
  assert.match(workflow, /name: Restore data for Relation integration validation\n\s+if: \$\{\{[^\n]*steps\.paths\.outputs\.data_lane == 'relation'[^\n]*\}\}\n\s+run: git sparse-checkout set --no-cone [^\n]*'\/data\/canonical\/'[^\n]*'\/data\/relations\/'/u);
  assert.match(workflow, /name: Validate Relation data on the integration candidate\n\s+if: \$\{\{[^\n]*steps\.paths\.outputs\.data_lane == 'relation'[^\n]*\}\}\n\s+run: node scripts\/ci\/relation-merge-check\.mjs "\$INTEGRATION_BASE_SHA" "\$INTEGRATION_HEAD_SHA"/u);
});

test('Relation integration checkout includes verifier inputs without restoring Candidate batches', async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), 'typewriter-relation-sparse-'));
  try {
    git(directory, ['init', '-q', '--initial-branch=master']);
    git(directory, ['config', 'user.name', 'CI fixture']);
    git(directory, ['config', 'user.email', 'ci-fixture@example.invalid']);
    const included = ['scripts/relation/admission-cli.mjs', 'config/test.json', 'schema/test.json',
      'data/canonical/stdict-0001.jsonl', 'data/relations/relation-001.jsonl', 'data/provenance/stage2-root-references.json'];
    const excluded = ['data/relation-candidates/001/001_01_a_codex.jsonl', 'data/relation-drops/drop-001.jsonl'];
    await cp(new URL('../../scripts/', import.meta.url), path.join(directory, 'scripts'), { recursive: true });
    await cp(new URL('../../config/', import.meta.url), path.join(directory, 'config'), { recursive: true });
    await cp(new URL('../../src/runtime/', import.meta.url), path.join(directory, 'src/runtime'), { recursive: true });
    await cp(new URL('../../package.json', import.meta.url), path.join(directory, 'package.json'));
    for (const file of [...included.filter((name) => !name.startsWith('scripts/')), ...excluded]) await writeRepoFile(directory, file, 'fixture\n');
    await writeRepoFile(directory, 'data/provenance/stage2-root-references.json', '[]\n');
    await writeRepoFile(directory, 'data/canonical/stdict-0001.jsonl', '{"id":"w1","lemma":"가나","senses":[{"id":"w1-s1","pos":"noun","gloss":"뜻"}]}\n');
    await writeRepoFile(directory, 'data/canonical/stdict-0002.jsonl', '{"id":"w2","lemma":"다라","senses":[{"id":"w2-s1","pos":"noun","gloss":"뜻"}]}\n');
    await writeRepoFile(directory, 'data/relations/relation-001.jsonl', '{"id":"w1","sid":"w1-s1","tid":"w2","tsid":"w2-s1","tp":"near","rv":3}\n');
    await writeRepoFile(directory, 'data/relations/relation-002.jsonl', '{"id":"w2","sid":"w2-s1","tid":"w1","tsid":"w1-s1","tp":"near","rv":3}\n');
    await commit(directory, 'fixture');
    git(directory, ['sparse-checkout', 'set', '--no-cone', '/.github/', '/scripts/', '/config/', '/schema/', '/src/runtime/', '/package.json',
      '/data/canonical/', '/data/relations/', '/data/provenance/stage2-root-references.json']);
    for (const file of included) await access(path.join(directory, file));
    for (const file of excluded) await assert.rejects(access(path.join(directory, file)), { code: 'ENOENT' });
    const check = spawnSync(process.execPath, ['scripts/relation/admission-cli.mjs', 'verify', '--shard', '001', '--relations-only', '--json'],
      { cwd: directory, encoding: 'utf8' });
    assert.equal(check.status, 2, check.stderr);
    assert.match(check.stdout, /duplicate or reverse-duplicate ID relation/u);
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});
