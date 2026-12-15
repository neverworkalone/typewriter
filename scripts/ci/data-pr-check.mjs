import { appendFileSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

import { classifyChangedPathDiff } from './changed-files.mjs';
import { canonicalShardPath } from '../lib/canonical-shards.mjs';
import { validateCandidatePaths } from '../relation/candidate-contract.mjs';

/*
 * Required check for pure production data PRs (#5807). It reads only the exact Git changed-path list: no data blob is
 * opened or fetched, so its cost does not grow with the size of the changed files. Data content is owned by the
 * production CLI, the independent PR review and Deep CI.
 */

const SCRIPT_PATH = fileURLToPath(import.meta.url);
const REPOSITORY_DIRECTORY = path.resolve(path.dirname(SCRIPT_PATH), '../..');
const RELATION_LANE_PATH = /^data\/(?:relations\/relation|relation-drops\/drop)-\d{3}\.jsonl$/u;

function checkCandidatePath(filePath) {
  const root = path.resolve('/typewriter');
  const shard = /^(\d{3})_/u.exec(path.posix.basename(filePath))?.[1] ?? '000';
  validateCandidatePaths(canonicalShardPath(root, shard), path.join(root, filePath), { repositoryDirectory: root });
}

/** Check the allowed changed-file scope of a pure data PR; throws with every rejected path. */
export function checkDataPr(changeBaseSha, changeHeadSha, { cwd = REPOSITORY_DIRECTORY, runGit } = {}) {
  const classification = classifyChangedPathDiff(changeBaseSha, changeHeadSha, { cwd, ...(runGit ? { runGit } : {}) });
  if (classification.runLevel !== 'data') {
    throw new Error(`changed paths are not a pure production data PR (classification: ${classification.runLevel})`);
  }
  const errors = [];
  for (const filePath of classification.changedPaths) {
    if (classification.dataLane === 'candidate') {
      try { checkCandidatePath(filePath); } catch (error) { errors.push(error.message); }
    } else if (!RELATION_LANE_PATH.test(filePath)) {
      errors.push(`${filePath} does not follow the relation-SSS.jsonl / drop-SSS.jsonl filename contract`);
    }
  }
  if (errors.length > 0) {
    throw new Error(`Data PR path scope check failed (${errors.length} problem(s)):\n${errors.map((line) => `- ${line}`).join('\n')}`);
  }
  return { lane: classification.dataLane, paths: classification.changedPaths };
}

function main() {
  const args = process.argv.slice(2);
  if (args.length !== 2) throw new TypeError('usage: node scripts/ci/data-pr-check.mjs <change-base-sha> <change-head-sha>');
  const result = checkDataPr(...args);
  const summary = [
    `## Data PR path scope check (${result.lane})`,
    `- ${result.paths.length} changed file(s) within the allowed ${result.lane} lane paths.`,
    '- Evidence scope: changed paths only. File contents were not read.',
    '',
  ].join('\n');
  process.stdout.write(`${summary}\n`);
  if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, `${summary}\n`, 'utf8');
}

if (path.resolve(process.argv[1] ?? '') === SCRIPT_PATH) {
  try {
    main();
  } catch (error) {
    process.stderr.write(`${error.message}\n`);
    process.exitCode = 1;
  }
}
