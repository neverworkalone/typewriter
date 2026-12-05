import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { checkDataPr } from './data-pr-check.mjs';

const git = (cwd, args) => execFileSync('git', args, { cwd, encoding: 'utf8' }).trim();
async function fixture() {
  const cwd = await mkdtemp(path.join(os.tmpdir(), 'typewriter-data-pr-'));
  git(cwd, ['init', '-q', '--initial-branch=master']);
  git(cwd, ['config', 'user.name', 'CI fixture']);
  git(cwd, ['config', 'user.email', 'ci-fixture@example.invalid']);
  await write(cwd, 'README.md', 'fixture\n');
  git(cwd, ['add', '-A']);
  git(cwd, ['commit', '-qm', 'base']);
  return { cwd, base: git(cwd, ['rev-parse', 'HEAD']) };
}

async function write(cwd, filePath, contents) {
  await mkdir(path.dirname(path.join(cwd, filePath)), { recursive: true });
  await writeFile(path.join(cwd, filePath), contents, 'utf8');
}

async function check({ cwd, base }, files) {
  git(cwd, ['switch', '-q', '--detach', base]);
  for (const [filePath, contents] of Object.entries(files)) await write(cwd, filePath, contents);
  git(cwd, ['add', '-A']);
  git(cwd, ['commit', '-qm', 'change']);
  const head = git(cwd, ['rev-parse', 'HEAD']);
  return () => checkDataPr(base, head, { cwd });
}

test('pure data PR check accepts lane paths without reading contents and rejects out-of-scope paths', async () => {
  const repo = await fixture();
  try {
    // Contents are deliberately not JSONL: this gate judges paths only.
    const candidatePath = 'data/relation-candidates/007/007_01_c_claude.jsonl';
    assert.equal((await check(repo, { [candidatePath]: 'unread' }))().lane, 'candidate');
    const relationPaths = ['data/relation-drops/drop-007.jsonl', 'data/relations/relation-007.jsonl'];
    assert.deepEqual((await check(repo, Object.fromEntries(relationPaths.map((file) => [file, 'unread']))))().paths, relationPaths);

    const rejected = [
      [{ 'data/relation-candidates/007/007_1_c.jsonl': 'x' }, /filename contract/u],
      [{ 'data/relation-candidates/008/007_01_c_claude.jsonl': 'x' }, /must be stored at/u],
      [{ 'data/relations/relation-7.jsonl': 'x' }, /filename contract/u],
      [{ [relationPaths[1]]: 'x', 'data/canonical/stdict-0007.jsonl': 'x' }, /not a pure production data PR/u],
      [{ [relationPaths[1]]: 'x', [candidatePath]: 'x' }, /not a pure production data PR/u],
    ];
    for (const [files, pattern] of rejected) assert.throws(await check(repo, files), pattern);
  } finally {
    await rm(repo.cwd, { recursive: true, force: true });
  }
});
