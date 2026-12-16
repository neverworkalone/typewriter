import { execFileSync } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { performance } from 'node:perf_hooks';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

import { buildProductDictionary } from '../build/direct-lite.mjs';
import { runM2Pipeline } from '../verify/m2-pipeline.mjs';

const SCRIPT_PATH = fileURLToPath(import.meta.url);
const REPOSITORY_DIRECTORY = path.resolve(path.dirname(SCRIPT_PATH), '../..');
/** The gate proves the build paths on a small fixture; full-Canonical builds belong to the release flow. */
const FIXTURE_DIRECTORY = path.join(REPOSITORY_DIRECTORY, 'tests/fixtures/schema-gate');
const CANONICAL_DIRECTORY = path.join(FIXTURE_DIRECTORY, 'canonical');

function git(...args) {
  return execFileSync('git', args, {
    cwd: REPOSITORY_DIRECTORY,
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'pipe'],
  }).trim();
}

export async function runSchemaBuildGate() {
  if (git('status', '--porcelain=v1', '--untracked-files=all')) {
    throw new Error('The SQL schema build gate requires an exact, clean PR HEAD checkout.');
  }
  const startedAt = performance.now();

  // Two independent Full builds plus a Lite extraction must agree.
  const reproducibility = await runM2Pipeline({
    inputDirectory: CANONICAL_DIRECTORY,
    repositoryDirectory: REPOSITORY_DIRECTORY,
    allowDirty: false,
    databaseMode: 'reproducible',
  });
  if (reproducibility.databaseBuilds !== 2
    || reproducibility.databaseVerification !== 'full-lite-reproducible') {
    throw new Error('The SQL schema gate did not complete both independent Full/Lite reproducibility builds.');
  }

  // The product path (Static Base, then direct Lite) with the shipped storage layout.
  const directory = await mkdtemp(path.join(tmpdir(), 'typewriter-schema-gate-'));
  try {
    await buildProductDictionary({
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory: CANONICAL_DIRECTORY,
      relationsDirectory: path.join(FIXTURE_DIRECTORY, 'relations'),
      recordMeanings: true,
      outputPath: path.join(directory, 'dictionary.sqlite'),
      cache: false,
    });
  } finally {
    await rm(directory, { recursive: true, force: true });
  }

  const summary = {
    contract_version: 'sqlite-schema-build-gate-v2',
    exact_head: git('rev-parse', 'HEAD'),
    fixture: path.relative(REPOSITORY_DIRECTORY, FIXTURE_DIRECTORY),
    database_verification: reproducibility.databaseVerification,
    wall_clock_ms: Math.round((performance.now() - startedAt) * 100) / 100,
  };
  console.log('\n=== SQL schema-only Full/Lite build evidence ===');
  console.log(JSON.stringify(summary, null, 2));
  return summary;
}

if (path.resolve(process.argv[1] ?? '') === SCRIPT_PATH) {
  runSchemaBuildGate().catch((error) => {
    console.error(`SQL schema build gate failed: ${error.message}`);
    process.exitCode = 1;
  });
}
