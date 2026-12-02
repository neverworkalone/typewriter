/** Source-bound plan for a merged Stage 3 Link Repair collision. Never changes a production checkout. */
import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadShardTouchingRelations, selectShardRelationRows } from './admission.mjs';
import { parseRelationJsonl } from './persisted-jsonl.mjs';
import { decisionsFromDiff, planMergedLinkCollisions } from './refine/rules/s3.mjs';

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
  for (const [older, newer] of [[base, sourceHead], [merged, 'HEAD']]) {
    if (!git(root, ['merge-base', '--is-ancestor', older, newer], true) &&
        !git(root, ['merge-base', older, newer]).trim().startsWith(older)) throw new Error('commit ancestry does not match');
  }
  const relation = `data/relations/relation-${shard}.jsonl`;
  const drop = `data/relation-drops/drop-${shard}.jsonl`;
  const changed = git(root, ['diff', '--name-only', '--no-renames', base, sourceHead]).trim().split('\n').filter(Boolean);
  if (!changed.length || changed.some((file) => file !== relation && file !== drop)) throw new Error('source PR scope is not the Stage 3 shard');
  const blob = (sha, file) => git(root, ['show', `${sha}:${file}`]);
  const sourceRelations = blob(sourceHead, relation);
  if (blob(merged, relation) !== sourceRelations || blob(merged, drop) !== blob(sourceHead, drop)) {
    throw new Error('merged shard does not match the source PR');
  }
  if (git(root, ['status', '--porcelain=v1', '--untracked-files=all']).trim()) throw new Error('checkout must be clean');
  const baseRelations = blob(base, relation);
  const baseDrops = blob(base, drop);
  const sourceDrops = blob(sourceHead, drop);
  const baseRows = parseRelationJsonl(baseRelations, relation);
  const decisions = decisionsFromDiff({ baseRelations: baseRows, baseLines: lines(baseRelations), headLines: lines(sourceRelations),
    baseDropLines: lines(baseDrops), headDropLines: lines(sourceDrops) });
  const senses = new Set(decisions.filter((decision) => decision.action === 'repair')
    .map((decision) => baseRows[decision.row - 1].source_sense_id));
  const query = [...senses].flatMap((sense) => ['-e', JSON.stringify(sense)]);
  const names = (query.length ? git(root, ['grep', '-l', '-F', ...query, sourceHead, '--', 'data/relations'], true) : '')
    .split('\n').map((line) => line.startsWith(`${sourceHead}:`) ? line.slice(sourceHead.length + 1) : '')
    .filter((name) => /^data\/relations\/relation-\d{3}\.jsonl$/u.test(name) && name !== relation);
  const priorOtherRelations = [];
  for (const name of names) {
    const content = blob(sourceHead, name);
    priorOtherRelations.push(...selectShardRelationRows(content, name, senses).map(({ row }) => row));
  }
  const currentOtherRelations = await loadShardTouchingRelations(root, { exceptShard: shard, senseIds: senses });
  const currentText = await readFile(path.join(root, relation), 'utf8');
  const result = planMergedLinkCollisions({ baseLines: lines(baseRelations), headLines: lines(sourceRelations),
    baseDropLines: lines(baseDrops), headDropLines: lines(sourceDrops), currentLines: lines(currentText),
    priorOtherRelations, currentOtherRelations });
  return { shard, base, sourceHead, merged, currentHead: git(root, ['rev-parse', 'HEAD']).trim(),
    relation, restored: result.restored, text: result.lines.length ? `${result.lines.join('\n')}\n` : '' };
}
