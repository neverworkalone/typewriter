/** Source-bound plan for a merged Stage 3 Link Repair collision. Never changes a production checkout. */
import { execFileSync } from 'node:child_process';
import { mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadOptionalDropJsonl, loadOptionalExclusionJsonl, loadShard, loadShardTouchingRelations,
  selectShardRelationRows, shardDropPath, shardSenseIds, validateRelationRows, verifyAccounting } from './admission.mjs';
import { parseRelationJsonl } from './persisted-jsonl.mjs';
import { decisionsFromDiff, planMergedLinkCollisions } from './refine/rules/s3.mjs';
import { idSensePairKey } from './refine/core.mjs';
import { run as admission } from './admission-cli.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const SHA = /^[a-f0-9]{40}$/u;
const lines = (text) => text ? text.split(/\r?\n/u).filter((line) => line.trim()) : [];
function git(root, args, allowMissing = false) {
  try { return execFileSync('git', args, { cwd: root, encoding: 'utf8', maxBuffer: 256 * 1024 * 1024, stdio: ['ignore', 'pipe', 'pipe'] }); }
  catch (error) { if (allowMissing && error.status === 1) return ''; throw error; }
}

/** Return a validated plan only; caller owns the eventual official save/verify and review boundary. */
export async function planMergedCollision({ shard, base, sourceHead, merged, root = ROOT }) {
  if (!/^\d{3}$/u.test(shard) || ![base, sourceHead, merged].every((sha) => SHA.test(sha ?? ''))) {
    throw new Error('shard and full commit IDs are required');
  }
  const currentHead = git(root, ['rev-parse', 'HEAD']).trim();
  if (git(root, ['status', '--porcelain=v1', '--untracked-files=all']).trim()) throw new Error('checkout must be clean');
  for (const [older, newer] of [[base, sourceHead], [merged, 'HEAD']]) {
    if (git(root, ['merge-base', older, newer]).trim() !== older) throw new Error('commit ancestry does not match');
  }
  const relation = `data/relations/relation-${shard}.jsonl`;
  const drop = `data/relation-drops/drop-${shard}.jsonl`;
  const changed = git(root, ['diff', '--name-only', '--no-renames', base, sourceHead]).trim().split('\n').filter(Boolean);
  if (!changed.length || changed.some((file) => file !== relation && file !== drop)) throw new Error('source PR scope is not the Stage 3 shard');
  const mergedChanges = git(root, ['diff', '--name-only', '--no-renames', `${merged}^1`, merged]).trim().split('\n').filter(Boolean);
  if (!mergedChanges.length || mergedChanges.some((file) => file !== relation && file !== drop)) {
    throw new Error('merged commit scope is not the Stage 3 shard');
  }
  const blob = (sha, file) => git(root, ['show', `${sha}:${file}`]);
  const sourceRelations = blob(sourceHead, relation);
  if (blob(merged, relation) !== sourceRelations || blob(merged, drop) !== blob(sourceHead, drop)) {
    throw new Error('merged shard does not match the source PR');
  }
  const baseRelations = blob(base, relation);
  const baseDrops = blob(base, drop);
  const sourceDrops = blob(sourceHead, drop);
  const baseRows = parseRelationJsonl(baseRelations, relation);
  const decisions = decisionsFromDiff({ baseRelations: baseRows, baseLines: lines(baseRelations), headLines: lines(sourceRelations),
    baseDropLines: lines(baseDrops), headDropLines: lines(sourceDrops) });
  const senses = new Set(decisions.filter((decision) => decision.action === 'repair')
    .map((decision) => baseRows[decision.row - 1].source_sense_id));
  const currentOtherRelations = await loadShardTouchingRelations(root, { exceptShard: shard, senseIds: senses });
  const pairs = new Set(currentOtherRelations.filter((row) => !('text' in row))
    .map((row) => idSensePairKey(row.source_sense_id, row.target_sense_id)));
  const collisionSenses = new Set(decisions.filter((decision) => decision.action === 'repair'
      && pairs.has(idSensePairKey(baseRows[decision.row - 1].source_sense_id, decision.target_sense_id)))
    .map((decision) => baseRows[decision.row - 1].source_sense_id));
  const query = [...collisionSenses].flatMap((sense) => ['-e', JSON.stringify(sense)]);
  const names = (query.length ? git(root, ['grep', '-l', '-F', ...query, sourceHead, '--', 'data/relations'], true) : '')
    .split('\n').map((line) => line.startsWith(`${sourceHead}:`) ? line.slice(sourceHead.length + 1) : '')
    .filter((name) => /^data\/relations\/relation-\d{3}\.jsonl$/u.test(name) && name !== relation);
  const priorOtherRelations = [];
  for (const name of names) {
    const content = blob(sourceHead, name);
    priorOtherRelations.push(...selectShardRelationRows(content, name, collisionSenses).map(({ row }) => row));
  }
  const currentText = await readFile(path.join(root, relation), 'utf8');
  const result = planMergedLinkCollisions({ baseLines: lines(baseRelations), headLines: lines(sourceRelations),
    baseDropLines: lines(baseDrops), headDropLines: lines(sourceDrops), currentLines: lines(currentText),
    priorOtherRelations, currentOtherRelations });
  if (git(root, ['rev-parse', 'HEAD']).trim() !== currentHead
      || git(root, ['status', '--porcelain=v1', '--untracked-files=all']).trim()) throw new Error('checkout changed while planning');
  return { shard, base, sourceHead, merged, currentHead,
    relation, restored: result.restored, originalText: currentText,
    text: result.lines.length ? `${result.lines.join('\n')}\n` : '' };
}

/** Apply a proven plan in an owned clean correction checkout, and roll it back if the official shard verify fails. */
export async function applyMergedCollision(options) {
  const root = options.root ?? ROOT;
  const plan = await planMergedCollision({ ...options, root });
  if (!plan.restored.length) return { ...plan, text: undefined, originalText: undefined, status: 'no-change' };
  // Check the proposed bytes through the shared row/accounting validators before replacing any file. The official
  // CLI is still run after installation; a crash before that run cannot leave an unvalidated proposed Relation set.
  const loaded = await loadShard(plan.shard, root);
  if (loaded.inventory.missing.length) throw new Error(`Stage 1 inputs are incomplete: ${loaded.inventory.missing.join(', ')}`);
  const senses = shardSenseIds(loaded.canonicalRows);
  const otherRelationRows = await loadShardTouchingRelations(root, { exceptShard: plan.shard, senseIds: senses });
  const relationRows = parseRelationJsonl(plan.text, plan.relation);
  const dropPath = shardDropPath(plan.shard, root);
  const [dropRows, exclusionRows] = await Promise.all([loadOptionalDropJsonl(dropPath), loadOptionalExclusionJsonl(dropPath)]);
  validateRelationRows({ relationRows, dropRows, exclusionRows, index: loaded.index, shardSenseIds: senses, otherRelationRows });
  verifyAccounting({ canonicalRows: loaded.canonicalRows, candidateFiles: loaded.candidateFiles, relationRows, dropRows,
    otherRelationRows, index: loaded.index, scopeRows: loaded.canonicalRows });
  const target = path.join(root, plan.relation);
  const original = await readFile(target, 'utf8');
  const scratch = path.join(root, '.warroom-scratch');
  await mkdir(scratch, { recursive: true });
  const temp = path.join(scratch, `s3-collision-${randomUUID()}.tmp`);
  try {
    await writeFile(temp, plan.text, { encoding: 'utf8', flag: 'wx' });
    if (original !== plan.originalText || git(root, ['rev-parse', 'HEAD']).trim() !== plan.currentHead || await readFile(target, 'utf8') !== original
        || git(root, ['status', '--porcelain=v1', '--untracked-files=all', '--', 'data/canonical', 'data/relations', 'data/relation-drops', 'data/relation-candidates']).trim()) {
      throw new Error('correction inputs changed before installation');
    }
    await rename(temp, target);
    try {
      await admission(['verify', '--shard', plan.shard, '--json'], { root });
    } catch (error) {
      if (await readFile(target, 'utf8') !== plan.text) throw new Error('correction changed during verification; manual recovery required');
      await writeFile(temp, original, { encoding: 'utf8', flag: 'wx' });
      await rename(temp, target);
      throw error;
    }
    return { ...plan, text: undefined, originalText: undefined, status: 'applied' };
  } finally {
    await rm(temp, { force: true });
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [shard, base, sourceHead, merged, action] = process.argv.slice(2);
  if (process.argv.length !== 7 || !['--plan', '--apply'].includes(action)) {
    console.error('usage: node scripts/relation/s3-merged-collision.mjs <shard> <base> <source-head> <merge-commit> --plan|--apply');
    process.exitCode = 1;
  } else {
    const task = action === '--apply' ? applyMergedCollision : planMergedCollision;
    task({ shard, base, sourceHead, merged }).then(({ text, originalText, ...result }) => console.log(JSON.stringify(result)))
      .catch((error) => { console.error(error.message); process.exitCode = 1; });
  }
}
