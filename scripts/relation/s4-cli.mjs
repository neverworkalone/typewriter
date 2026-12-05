// Stage 4 CLI (#9928): selective whole-shard Polish — the Refinement Engine core with the keyed Stage 4 rule, whose
// data changes go through the Relation-only Polish write path (#9929). `lookup` and `verify` are the two
// Stage-specific read-only commands; `verify` checks Relation integrity only (no Candidate or Drop file is read).
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

import { AdmissionVerifyError, assertShard, shardSenseIds, verifyRelationIntegrity } from './admission.mjs';
import { loadCanonical } from './polish-cli.mjs';
import { createRefineCli, fail, gitHead, REPOSITORY_DIRECTORY, RefineInputError, runAsScript } from './refine/core.mjs';
import * as stage4 from './refine/rules/s4.mjs';

const refine = createRefineCli(stage4);

function option(argv, flag) {
  const position = argv.indexOf(flag);
  const value = position >= 0 ? argv[position + 1] : null;
  return value && !value.startsWith('--') ? value : null;
}

export async function run(argv, { root = REPOSITORY_DIRECTORY, fullOtherRows = false,
  corpusVerifyMinShards = stage4.CORPUS_VERIFY_MIN_SHARDS } = {}) {
  if (argv[0] === 'lookup') {
    const text = option(argv, '--text');
    if (argv.length !== 3 || !text) fail(`lookup requires --text <form>[,<form>...]\n${stage4.usage}`);
    const output = await stage4.lookup(text.split(',').map((form) => form.trim()).filter(Boolean), root);
    process.stdout.write(output);
    return output;
  }
  if (argv[0] === 'verify') {
    // Relation integrity of every shard this PR's edits affect, in one run: Canonical is loaded once; no Candidate or
    // Drop file is read and no Candidate accounting runs (#9929).
    const shard = option(argv, '--shard');
    const base = option(argv, '--base');
    if (argv.length !== 5 || !shard || !/^[a-f0-9]{40}$/u.test(base ?? '')) fail(`verify requires --shard SSS --base <sha>\n${stage4.usage}`);
    assertShard(shard);
    const canonical = await loadCanonical(root);
    const { index, rowsByShard } = canonical;
    // `shards`: every affected shard. `validated`: those whose Relation file is not a proven pure deletion or that own
    // an end of an Add/Set; only they get the full structural check (#10331). Their cross-shard context is read in
    // one pass over the Relation files.
    const plan = await stage4.verifyPlan({ shard, root, base, head: gitHead(root), canonical });
    const { shards } = plan;
    if (plan.validated.length >= corpusVerifyMinShards) {
      const validated = await stage4.verifyCorpus(root, canonical);
      const counts = {};
      for (const name of [...new Set([...shards, ...validated])].sort()) counts[name] = { relations: await stage4.relationLineCount(root, name), drops: 0 };
      const payload = { version: 1, ok: true, shards, validated, counts };
      console.log(JSON.stringify(payload));
      return payload;
    }
    const { validated } = plan;
    const contexts = await stage4.touchingContexts(root, new Map(validated.map((name) => [name, shardSenseIds(rowsByShard.get(name) ?? [])])));
    const counts = {};
    for (const name of [...new Set([...shards, ...validated])].sort()) {
      // One output line: the combined success, or (thrown) the first failing shard's `--json` failure.
      counts[name] = validated.includes(name)
        ? (await verifyRelationIntegrity({ shard: name, root, canonicalRows: rowsByShard.get(name) ?? [], index,
          otherRelationRows: contexts.get(name) })).counts
        : { relations: await stage4.relationLineCount(root, name), drops: 0 };
    }
    const payload = { version: 1, ok: true, shards, validated, counts };
    console.log(JSON.stringify(payload));
    return payload;
  }
  return refine.run(argv, { root, fullOtherRows });
}

const isScript = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isScript && process.argv[2] === 'verify') {
  run(process.argv.slice(2)).catch((error) => {
    if (error instanceof AdmissionVerifyError) {
      console.log(JSON.stringify({ version: 1, ok: false, family: error.family, errors: error.errors, total: error.total }));
      process.exitCode = 2;
      return;
    }
    console.error(error?.message ?? String(error));
    process.exitCode = error instanceof RefineInputError ? 2 : 1;
  });
} else {
  runAsScript(import.meta.url, run);
}
