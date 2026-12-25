// The Drop Stage CLI (D1 #10171, D2 #11943, D3 #12401, D4 #13330): the Refinement Engine core with a keyed Drop-line rule, plus `verify`
// (and the rule's read-only `lookup` when it has one),
// which checks the PR's relation-key diff against the Stage's judgments (no Candidate or Drop file is read).
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

import { AdmissionVerifyError, assertShard } from '../admission.mjs';
import { createRefineCli, fail, gitHead, REPOSITORY_DIRECTORY, RefineInputError, runAsScript } from './core.mjs';

function option(argv, flag) {
  const position = argv.indexOf(flag);
  const value = position >= 0 ? argv[position + 1] : null;
  return value && !value.startsWith('--') ? value : null;
}

/** `run(argv, { root })` of the Drop Stage `rule`; when `moduleUrl` is the executed script, it also runs it. */
export function createDropCli(rule, moduleUrl) {
  const refine = createRefineCli(rule);

  async function run(argv, { root = REPOSITORY_DIRECTORY, fullOtherRows = false } = {}) {
    if (argv[0] === 'lookup' && rule.lookup) {
      // D4 (#13330): the read-only official lookup of the forms a model restored, as the chunk prompt shows candidates.
      const text = option(argv, '--text');
      if (argv.length !== 3 || !text) fail(`lookup requires --text <form>[,<form>...]\n${rule.usage}`);
      const output = await rule.lookup(text.split(',').map((form) => form.trim()).filter(Boolean), root);
      process.stdout.write(output);
      return output;
    }
    if (argv[0] === 'verify') {
      // The PR against its kept judgments (#10171): every Relation of a D Sense dropped, nothing else changed. The
      // judgments are read from `--judgments <worktree>` (the batch worktree) or this checkout.
      const shard = option(argv, '--shard');
      const base = option(argv, '--base');
      const judgments = option(argv, '--judgments');
      if (![5, 7].includes(argv.length) || !shard || !/^[a-f0-9]{40}$/u.test(base ?? '') || (argv.length === 7) !== Boolean(judgments)) {
        fail(`verify requires --shard SSS --base <sha> [--judgments <worktree>]\n${rule.usage}`);
      }
      (rule.checkShard ?? assertShard)(shard);
      // The judgments worktree's HEAD is the PR head: after a squash merge its replay merges prove the keys a
      // relation-key replay kept at the latest value (#10338).
      const payload = await rule.verifyDecisions({ shard, root, base, head: gitHead(root),
        history: judgments ? gitHead(path.resolve(judgments)) : null,
        saved: refine.savedDecisions(shard, judgments ? path.resolve(judgments) : root) });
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
