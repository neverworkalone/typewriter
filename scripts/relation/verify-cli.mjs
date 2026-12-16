// Public Relation integrity verify (#10357): the one entry point that replaced the retired Stage 2 production CLI's
// `admission-cli verify --relations-only`. It reads Canonical and the approved Relations only (no Stage 1 Candidate,
// Drop or exclusion file), so it holds for every shard after Stage 3. CI (`scripts/ci/relation-merge-check.mjs`) and
// the operator use it; each refinement Stage CLI keeps its own `verify` for its PR.
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath, pathToFileURL } from 'node:url';

import {
  AdmissionVerifyError,
  loadAllCanonical,
  loadShard,
  loadShardTouchingRelations,
  shardSenseIds,
  verifyRelationIntegrity,
} from './admission.mjs';
import { assertRegisteredCanonicalShard } from '../lib/canonical-shards.mjs';

const REPOSITORY_DIRECTORY = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

export const USAGE = `usage:
  node scripts/relation/verify-cli.mjs --shard 001[,002...] [--json]`;

function parseArgs(argv, root) {
  const options = { shards: null, json: false };
  for (let index = 0; index < argv.length; index += 1) {
    const flag = argv[index];
    if (flag === '--json' && !options.json) options.json = true;
    else if (flag === '--shard' && options.shards === null && argv[index + 1] && !argv[index + 1].startsWith('--')) {
      options.shards = argv[index + 1].split(',');
      index += 1;
    } else {
      throw new Error(USAGE);
    }
  }
  if (options.shards === null) throw new Error(USAGE);
  // Any shard with a registered Canonical file (#13351): integrity holds for every dictionary, not only the S/D line range.
  for (const shard of options.shards) assertRegisteredCanonicalShard(root, shard);
  if (new Set(options.shards).size !== options.shards.length) throw new Error(`duplicate shard\n${USAGE}`);
  return options;
}

/** Verify each shard's approved Relations against Canonical; returns one `relation-integrity` payload per shard. */
export async function run(argv, { root = REPOSITORY_DIRECTORY } = {}) {
  const options = parseArgs(argv, root);
  const allCanonical = await loadAllCanonical(root);   // one Canonical load for every shard of the run
  const results = [];
  for (const shard of options.shards) {
    const { canonicalRows, index } = await loadShard(shard, root, { candidates: false, allCanonical,
      checkShard: (key) => assertRegisteredCanonicalShard(root, key) });
    const payload = await verifyRelationIntegrity({ shard, root, canonicalRows, index,
      otherRelationRows: await loadShardTouchingRelations(root, { exceptShard: shard, senseIds: shardSenseIds(canonicalRows) }) });
    console.log(options.json ? JSON.stringify(payload)
      : `Relation integrity valid for shard ${shard}: ${payload.counts.relations} relations`);
    results.push(payload);
  }
  return results.length === 1 ? results[0] : results;
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  const argv = process.argv.slice(2);
  run(argv).catch((error) => {
    // `--json`: a deterministic row failure is machine-classifiable (exit 2, one JSON line); anything else is exit 1.
    if (argv.includes('--json') && error instanceof AdmissionVerifyError) {
      console.log(JSON.stringify({ version: 1, ok: false, family: error.family, errors: error.errors, total: error.total }));
      process.exitCode = 2;
      return;
    }
    console.error(error.message);
    process.exitCode = 1;
  });
}
