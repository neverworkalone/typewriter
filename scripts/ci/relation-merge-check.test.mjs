import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { resolveChangeRange } from './changed-files.mjs';
import { changedRelationShards } from './relation-merge-check.mjs';

test('detects Relation changes in the integration candidate independently of PR paths', () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'relation-integration-'));
  const git = (...args) => execFileSync('git', args, { cwd: dir, encoding: 'utf8' }).trim();
  try {
    git('init', '-q');
    git('config', 'user.email', 'test@example.invalid');
    git('config', 'user.name', 'Test');
    writeFileSync(path.join(dir, 'base'), 'base');
    git('add', '.');
    git('commit', '-qm', 'base');
    const base = git('rev-parse', 'HEAD');
    mkdirSync(path.join(dir, 'data/relations'), { recursive: true });
    writeFileSync(path.join(dir, 'data/relations/relation-011.jsonl'), '{}\n');
    git('add', '.');
    git('commit', '-qm', 'concurrent relation change');
    assert.deepEqual(changedRelationShards(base, git('rev-parse', 'HEAD'), dir), ['011']);
    assert.deepEqual(changedRelationShards(base, base, dir), []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

// PR #13356 took 23 minutes on this step: its event base lagged three S5 merges behind the base the integration
// candidate was built on, so the PR (which changes no Relation file) re-verified the 306 shards those merges changed.
test('a PR verifies only its own changed Relation shards when its event base lags behind master', () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'relation-pr-range-'));
  const git = (...args) => execFileSync('git', args, { cwd: dir, encoding: 'utf8' }).trim();
  const relation = (shard) => {
    mkdirSync(path.join(dir, 'data/relations'), { recursive: true });
    writeFileSync(path.join(dir, `data/relations/relation-${shard}.jsonl`), `{"shard":"${shard}"}\n`);
    git('add', '.');
    git('commit', '-qm', `relation ${shard}`);
    return git('rev-parse', 'HEAD');
  };
  try {
    git('init', '-q', '--initial-branch=master');
    git('config', 'user.email', 'test@example.invalid');
    git('config', 'user.name', 'Test');
    const eventBase = relation('010');
    git('switch', '-q', '-c', 'pr');
    const pullRequestHead = relation('011');
    git('switch', '-q', 'master');
    relation('012');   // merged to master after the PR event
    git('merge', '--no-ff', '-q', 'pr', '-m', 'integration candidate');
    const integrationHead = git('rev-parse', 'HEAD');

    assert.deepEqual(changedRelationShards(eventBase, integrationHead, dir), ['011', '012']);
    const range = resolveChangeRange({
      eventName: 'pull_request', integrationBaseSha: eventBase, integrationHeadSha: integrationHead,
      pullRequestBaseSha: eventBase, pullRequestHeadSha: pullRequestHead,
    }, { runGit: (args) => execFileSync('git', args, { cwd: dir }) });
    assert.deepEqual(changedRelationShards(range.changeBaseSha, range.changeHeadSha, dir), ['011']);

    const workflow = readFileSync(new URL('../../.github/workflows/ci.yml', import.meta.url), 'utf8');
    const calls = workflow.match(/relation-merge-check\.mjs[^\n]*/gu);
    assert.equal(calls.length, 2);
    for (const call of calls) assert.match(call, /"\$CHANGE_BASE_SHA" "\$CHANGE_HEAD_SHA"/u);
    assert.equal(workflow.match(/CHANGE_BASE_SHA: \$\{\{ steps\.revisions\.outputs\.change_base_sha \}\}/gu).length >= 2, true);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
