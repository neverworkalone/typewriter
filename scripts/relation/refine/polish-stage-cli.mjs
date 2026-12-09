// The Polish Stage CLI (S4 #9928, S5 #12314): the Refinement Engine core with a keyed Polish rule, whose data changes go
// through the Relation-only Polish write path (#9929). `lookup` and `verify` are the two Stage-specific read-only
// commands; `verify` checks Relation integrity only (no Candidate or Drop file is read). A rule with value judgments
// (S5) also takes `verify --judgments <worktree>`: every Add of the PR must be permitted by the saved judgments.
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

import { AdmissionVerifyError, assertShard, shardSenseIds, verifyRelationIntegrity } from '../admission.mjs';
import { loadCanonical } from '../polish-cli.mjs';
import { createRefineCli, fail, gitHead, REPOSITORY_DIRECTORY, RefineInputError, runAsScript } from './core.mjs';

function option(argv, flag) {
  const position = argv.indexOf(flag);
  const value = position >= 0 ? argv[position + 1] : null;
  return value && !value.startsWith('--') ? value : null;
}

/** `run(argv, { root, ... })` of the Polish Stage `rule`; when `moduleUrl` is the executed script, it also runs it. */
export function createPolishStageCli(rule, moduleUrl) {
  const refine = createRefineCli(rule);

  async function run(argv, { root = REPOSITORY_DIRECTORY, fullOtherRows = false,
    corpusVerifyMinShards = rule.CORPUS_VERIFY_MIN_SHARDS } = {}) {
    if (argv[0] === 'lookup') {
      const text = option(argv, '--text');
      if (argv.length !== 3 || !text) fail(`lookup requires --text <form>[,<form>...]\n${rule.usage}`);
      const output = await rule.lookup(text.split(',').map((form) => form.trim()).filter(Boolean), root);
      process.stdout.write(output);
      return output;
    }
    if (argv[0] === 'verify') {
      // Relation integrity of every shard this PR's edits affect, in one run: Canonical is loaded once; no Candidate or
      // Drop file is read and no Candidate accounting runs (#9929).
      const shard = option(argv, '--shard');
      const base = option(argv, '--base');
      const judgments = rule.values ? option(argv, '--judgments') : null;
      if (![5, ...(rule.values ? [7] : [])].includes(argv.length) || !shard || !/^[a-f0-9]{40}$/u.test(base ?? '')
          || (argv.length === 7) !== Boolean(judgments)) {
        fail(`verify requires --shard SSS --base <sha>${rule.values ? ' [--judgments <worktree>]' : ''}\n${rule.usage}`);
      }
      assertShard(shard);
      const canonical = await loadCanonical(root);
      const { index, rowsByShard } = canonical;
      // `shards`: every affected shard. `validated`: those whose Relation file is not a proven pure deletion or that own
      // an end of an Add/Set; only they get the full structural check (#10331). Their cross-shard context is read in
      // one pass over the Relation files.
      const head = gitHead(root);
      const plan = await rule.verifyPlan({ shard, root, base, head, canonical });
      const { shards } = plan;
      // S5: every Add must be permitted by the saved value judgments (the batch worktree's, or this checkout's).
      const judged = rule.values ? await rule.verifyJudgments({ shard, root, base, head, canonical,
        saved: refine.savedDecisions(shard, judgments ? path.resolve(judgments) : root) }) : null;
      const extra = judged ? { adds: judged.adds } : {};
      if (plan.validated.length >= corpusVerifyMinShards) {
        const validated = await rule.verifyCorpus(root, canonical);
        const counts = {};
        for (const name of [...new Set([...shards, ...validated])].sort()) counts[name] = { relations: await rule.relationLineCount(root, name), drops: 0 };
        const payload = { version: 1, ok: true, shards, validated, counts, ...extra };
        console.log(JSON.stringify(payload));
        return payload;
      }
      const { validated } = plan;
      const contexts = await rule.touchingContexts(root, new Map(validated.map((name) => [name, shardSenseIds(rowsByShard.get(name) ?? [])])));
      const counts = {};
      for (const name of [...new Set([...shards, ...validated])].sort()) {
        // One output line: the combined success, or (thrown) the first failing shard's `--json` failure.
        counts[name] = validated.includes(name)
          ? (await verifyRelationIntegrity({ shard: name, root, canonicalRows: rowsByShard.get(name) ?? [], index,
            otherRelationRows: contexts.get(name) })).counts
          : { relations: await rule.relationLineCount(root, name), drops: 0 };
      }
      const payload = { version: 1, ok: true, shards, validated, counts, ...extra };
      console.log(JSON.stringify(payload));
      return payload;
    }
    return refine.run(argv, { root, fullOtherRows });
  }

  const isScript = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(moduleUrl);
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
    runAsScript(moduleUrl, run);
  }
  return run;
}
