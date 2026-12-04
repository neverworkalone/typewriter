import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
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
