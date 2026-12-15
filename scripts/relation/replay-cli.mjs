/**
 * Relation delta replay (#8784 PR-2): re-apply one PR's approved Relation/Drop delta onto newer approved data.
 *
 *   node scripts/relation/replay-cli.mjs --base <rev> --ours <rev> --theirs <rev> [--path <data file>]... [--relations-only [--drops-only]] [--dry-run]
 *
 * `base` is the data the PR started from (normally the merge base), `ours` the PR result and `theirs` the latest
 * approved data (for example the latest master). Each shard Relation/Drop file the PR changed (or each named `--path`)
 * is rebuilt by the relation-key 3-way merge of `relation-delta.mjs` and written to the working tree. Files only the
 * latest data changed are left to Git. Before anything is written, the shared row validator runs for every rebuilt
 * shard and its Candidate accounting must show no problem the latest data did not already have. The PR's own judgments
 * are replayed key by key; nothing is re-judged, and an unchanged result is a no-op.
 *
 * `--relations-only` replays a Relation-only Stage PR (Stage 4 onward, #9929): only Relation files are rebuilt and they
 * pass the shared row validator; no Candidate or Drop file is read and no Candidate accounting runs. A Drop file the PR
 * changed (base -> ours) or named with `--path` is a scope error before anything is written. Drop changes only the
 * latest data made are left to Git, like any file the PR did not change. Its check has the Stage 4 `verify` scope over the
 * latest -> replayed change (#10345): a file that only lost latest lines is not re-checked; every other rebuilt file and
 * both owner shards of every Add/Set are.
 *
 * `--drops-only` (with `--relations-only`) replays a D1 PR (#10338), which only removes existing rows of its own shard's
 * Relation file. Every rebuilt file's base -> ours change must remove keys only (an Add or Set is a scope error before
 * anything is written). The merge is the same relation-key 3-way merge: a key the latest data changed keeps its latest
 * value and is reported as a conflict. Only the rebuilt file itself is row-validated; no other shard's Relation file is
 * read, since removing rows cannot create a cross-file problem.
 *
 * A text -> ID conversion (D4 Link Repair #13330, an S4/S5 rebind) is replayed atomically by `mergeJsonl`: none of it
 * applies when the latest data removed or changed its text row, and an ID pair the latest data already stores (here also
 * in the other end's shard file) stays as it is while the text row is dropped. An edit of a text row the latest data
 * converted is carried to that ID Link when the conversion is unique (`carried`); otherwise it stays a conflict.
 */
import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { readFile, rename, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

import {
  AdmissionVerifyError, loadShardCandidateFiles, mergeCandidates, normalizeCandidate, relationTouchesSenses,
  validateRelationRows, verifyAccounting,
} from './admission.mjs';
import { loadCanonical, scanTouching } from './polish-cli.mjs';
import { exclusionKey, parseDropExclusionJsonl, parseDropJsonl, parseRelationJsonl } from './persisted-jsonl.mjs';
import {
  dataFileFamily, deltaKeyText, keptRelationExclusions, mergeJsonl, removeKeys, supersededDrops,
} from './relation-delta.mjs';
import { opsBetween, pureDeletion, structuralShards, touchingContexts } from './refine/rules/s4.mjs';

const REPOSITORY_DIRECTORY = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const RELATION_FILE = (shard) => `data/relations/relation-${shard}.jsonl`;
const DROP_FILE = (shard) => `data/relation-drops/drop-${shard}.jsonl`;

export class ReplayInputError extends Error {}

function git(root, args, { allowMissing = false } = {}) {
  try {
    return execFileSync('git', args, { cwd: root, encoding: 'utf8', maxBuffer: 1 << 30, stdio: ['ignore', 'pipe', 'pipe'] });
  } catch (error) {
    if (allowMissing) return null;
    throw new Error(`git ${args.join(' ')} failed: ${String(error.stderr || error.message).trim()}`);
  }
}

function commit(root, revision, flag) {
  const sha = git(root, ['rev-parse', '--verify', `${revision}^{commit}`], { allowMissing: true })?.trim();
  if (!sha) throw new ReplayInputError(`${flag} ${revision} is not a commit in this repository`);
  return sha;
}

const blob = (root, revision, relative) => git(root, ['show', `${revision}:${relative}`], { allowMissing: true });
const changedData = (root, from, to) => new Set(git(root, ['diff', '--name-only', '--no-renames', from, to, '--',
  'data/relations', 'data/relation-drops']).split('\n').filter((relative) => dataFileFamily(relative)));

async function writeTexts(root, texts) {
  const staged = [];
  try {
    for (const [relative, text] of texts) {
      const target = path.join(root, relative);
      if (text === null) { staged.push({ target, temporary: null }); continue; }
      const temporary = `${target}.${randomUUID()}.tmp`;
      await writeFile(temporary, text, { encoding: 'utf8', flag: 'wx' });
      staged.push({ target, temporary });
    }
    for (const { target, temporary } of staged) {
      if (temporary) await rename(temporary, target);
      else await rm(target, { force: true });
    }
  } catch (error) {
    await Promise.all(staged.filter(({ temporary }) => temporary).map(({ temporary }) => rm(temporary, { force: true })));
    throw error;
  }
}

function accounting(args) {
  try { verifyAccounting(args); return { problems: [], error: null }; } catch (error) {
    if (!(error instanceof AdmissionVerifyError)) throw error;
    return { problems: error.errors.map((message) => message.replace(/^(?:relation|drop):\d+: /u, '')), error };
  }
}

/**
 * Row validation of each rebuilt shard, and no Candidate accounting problem the latest data did not already have. A
 * replayed Candidate Drop whose Candidate the latest data already answers is left out (latest wins) and reported.
 */
/**
 * Relation-only check (#9929): the shared row validator over the shards the latest -> replayed change needs, the same
 * scope as Stage 4 `verify` (#10345). A rebuilt file that only lost lines of the latest file is not re-checked, so a
 * pure-deletion replay reads no Canonical or other Relation file. Every other rebuilt file's shard and the owner shards
 * of both ends of every Add/Set are checked against the final state: a rebuilt file is read from `after`, any other from
 * the merge checkout, and the cross-shard context the same way.
 */
export async function checkRelationShards(root, before, after, { reader = null } = {}) {
  const changed = [...after.keys()];
  if (changed.every((relative) => pureDeletion(before.get(relative), after.get(relative)))) return;
  const read = (texts) => async (relative) => texts.get(relative) ?? null;
  const ops = await opsBetween(read(before), read(after), changed);
  const canonical = await loadCanonical(root);
  const { index, rowsByShard } = canonical;
  const shards = await structuralShards({ ops, changed, baseRead: read(before), headRead: read(after), canonical });
  if (!shards.length) return;
  const sensesByShard = new Map(shards.map((shard) => [shard, new Set((rowsByShard.get(shard) ?? [])
    .flatMap((record) => record.senses.map((sense) => sense.id)))]));
  // One pass over the Relation files, as Stage 4 `verify` does: filtering one corpus-wide row list again for every
  // shard is quadratic and outran the Supervisor's replay timeout on a PR that changed hundreds of files.
  const contexts = await touchingContexts(root, sensesByShard, { overrides: after, reader });
  for (const shard of shards) {
    if (!rowsByShard.get(shard)) throw new ReplayInputError(`shard ${shard} has no Canonical file`);
    const senseIds = sensesByShard.get(shard);
    const relationText = after.has(RELATION_FILE(shard)) ? after.get(RELATION_FILE(shard))
      : reader ? await reader(RELATION_FILE(shard))
      : existsSync(path.join(root, RELATION_FILE(shard))) ? await readFile(path.join(root, RELATION_FILE(shard)), 'utf8') : null;
    validateRelationRows({ relationRows: relationText ? parseRelationJsonl(relationText, RELATION_FILE(shard)) : [], index,
      shardSenseIds: senseIds, otherRelationRows: contexts.get(shard) });
  }
}

/** `--drops-only` (#10338): the base -> ours change of every rebuilt Relation file removes existing keys only. */
function assertDropsOnly(relative, baseText, ourText) {
  const rows = (text, side) => new Map((text ? parseRelationJsonl(text, `${relative} (${side})`) : [])
    .map((row) => [exclusionKey(row), JSON.stringify(row)]));
  const [baseRows, ourRows] = [rows(baseText, 'base'), rows(ourText, 'ours')];
  const changed = [...ourRows].filter(([key, value]) => baseRows.get(key) !== value).map(([key]) => key.replaceAll('\u0000', '|'));
  if (changed.length) throw new ReplayInputError(`--drops-only replay: ${relative} adds or changes ${changed.slice(0, 10).join(', ')}`);
}

/** `--drops-only` check: each rebuilt Relation file alone through the shared row validator. */
async function checkOwnFiles(root, shards, after) {
  const { index, rowsByShard } = await loadCanonical(root);
  for (const shard of [...shards].sort()) {
    const canonicalRows = rowsByShard.get(shard);
    if (!canonicalRows) throw new ReplayInputError(`shard ${shard} has no Canonical file`);
    const text = after.get(RELATION_FILE(shard));
    validateRelationRows({ relationRows: text ? parseRelationJsonl(text, RELATION_FILE(shard)) : [], index,
      shardSenseIds: new Set(canonicalRows.flatMap((record) => record.senses.map((sense) => sense.id))) });
  }
}

async function checkShards(root, shards, before, after, report) {
  const { index, rowsByShard } = await loadCanonical(root);
  const lemmaForms = new Set([...index.byLemma.keys()].map(normalizeCandidate));
  const shardSenses = new Set([...shards].flatMap((shard) => (rowsByShard.get(shard) ?? [])
    .flatMap((record) => record.senses.map((sense) => sense.id))));
  const [beforeAll, afterAll] = await Promise.all([scanTouching(root, shardSenses, before), scanTouching(root, shardSenses, after)]);
  const textOf = async (texts, relative) => (texts.has(relative) ? texts.get(relative)
    : existsSync(path.join(root, relative)) ? readFile(path.join(root, relative), 'utf8') : null);
  for (const shard of [...shards].sort()) {
    const canonicalRows = rowsByShard.get(shard);
    if (!canonicalRows) throw new ReplayInputError(`shard ${shard} has no Canonical file`);
    const senseIds = new Set(canonicalRows.flatMap((record) => record.senses.map((sense) => sense.id)));
    const state = async (texts, scanned) => {
      const relationText = await textOf(texts, RELATION_FILE(shard));
      const dropText = await textOf(texts, DROP_FILE(shard));
      return {
        relationRows: relationText ? parseRelationJsonl(relationText, RELATION_FILE(shard)) : [],
        dropRows: dropText ? parseDropJsonl(dropText, DROP_FILE(shard)) : [],
        exclusionRows: dropText ? parseDropExclusionJsonl(dropText, DROP_FILE(shard)) : [],
        otherRelationRows: scanned.relations.filter((entry) => entry.file !== RELATION_FILE(shard)
          && relationTouchesSenses(entry.row, senseIds)).map(({ row }) => row),
      };
    };
    const { files } = await loadShardCandidateFiles(shard, root);
    const common = files.length ? { canonicalRows, candidateFiles: files, index,
      candidateMerge: mergeCandidates(canonicalRows, files, { canonicalLemmaForms: lemmaForms }) } : null;
    const previous = common ? await state(before, beforeAll) : null;
    const old = common ? new Set(accounting({ ...common, relationRows: previous.relationRows, dropRows: previous.dropRows,
      otherRelationRows: previous.otherRelationRows }).problems) : null;
    const dropReport = report.get(DROP_FILE(shard));
    // Rows left out return the file to the latest state; a file the latest data does not have stays absent.
    const dropWithout = (keys) => {
      const text = removeKeys(after.get(DROP_FILE(shard)), 'Drop', keys);
      after.set(DROP_FILE(shard), text === '' && before.get(DROP_FILE(shard)) === null ? null : text);
    };
    if (dropReport) {
      const stale = keptRelationExclusions(await textOf(after, RELATION_FILE(shard)), dropReport.applied);
      if (stale.size) {
        dropWithout(stale);
        for (const key of stale) { dropReport.applied.delete(key); dropReport.conflicts.push(key); }
      }
    }
    for (;;) {
      const next = await state(after, afterAll);
      validateRelationRows({ relationRows: next.relationRows, dropRows: next.dropRows, exclusionRows: next.exclusionRows,
        index, shardSenseIds: senseIds, otherRelationRows: next.otherRelationRows });
      if (!common) break;
      const result = accounting({ ...common, relationRows: next.relationRows, dropRows: next.dropRows,
        otherRelationRows: next.otherRelationRows });
      const introduced = result.problems.filter((problem) => !old.has(problem));
      if (!introduced.length) break;
      const superseded = dropReport ? supersededDrops(result.error, dropReport.applied) : new Set();
      if (!superseded.size) {
        throw new Error(`replay would introduce Candidate accounting problems in shard ${shard}; nothing was written:\n`
          + introduced.slice(0, 20).map((problem) => `- ${problem}`).join('\n'));
      }
      dropWithout(superseded);
      for (const key of superseded) { dropReport.applied.delete(key); dropReport.conflicts.push(key); }
    }
  }
}

/**
 * Conversion ID Links this PR adds to `relative` whose pair the latest data already stores in the other end's shard file (#13330):
 * the existing link stays (a conversion still drops its text row), so the replay never writes a reverse duplicate.
 * Only that other file, at the latest revision, is read.
 */
async function storedElsewhere(root, theirSha, relative, baseText, ourText, canonical) {
  const tuple = (row) => `${row.source_sense_id}\u0000${row.type}\u0000${row.relevance}`;
  const baseRows = baseText ? parseRelationJsonl(baseText, `${relative} (base)`) : [];
  const ourRows = ourText ? parseRelationJsonl(ourText, `${relative} (ours)`) : [];
  const [before, after] = [new Set(baseRows.map(exclusionKey)), new Set(ourRows.map(exclusionKey))];
  // Only the ID Link of a conversion (a text row of the same source, type and tier removed): a plain Add whose pair the
  // latest data stores stays a validation error, as before (#10345).
  const converted = new Set(baseRows.filter((row) => 'text' in row && !after.has(exclusionKey(row))).map(tuple));
  const added = ourRows.filter((row) => 'target_sense_id' in row && !before.has(exclusionKey(row)) && converted.has(tuple(row)));
  if (!added.length) return new Set();
  const { shardOfSense } = await canonical();
  const files = new Map();
  for (const row of added) {
    const other = RELATION_FILE(shardOfSense.get(row.target_sense_id));
    if (other === relative) continue;
    if (!files.has(other)) files.set(other, new Set());
    files.get(other).add(exclusionKey(row));
  }
  const present = new Set();
  for (const [other, keys] of files) {
    const text = blob(root, theirSha, other);
    for (const row of text ? parseRelationJsonl(text, `${other} (theirs)`) : []) {
      if (keys.has(exclusionKey(row))) present.add(`R\u0000${exclusionKey(row)}`);
    }
  }
  return present;
}

export async function replay({ base, ours, theirs, paths = [], dryRun = false, relationsOnly = false, dropsOnly = false },
  root = REPOSITORY_DIRECTORY) {
  if (dropsOnly && !relationsOnly) throw new ReplayInputError('--drops-only needs --relations-only');
  const [baseSha, ourSha, theirSha] = [commit(root, base, '--base'), commit(root, ours, '--ours'), commit(root, theirs, '--theirs')];
  for (const relative of paths) if (!dataFileFamily(relative)) throw new ReplayInputError(`--path ${relative} is not a shard Relation/Drop file`);
  const ourChanges = changedData(root, baseSha, ourSha);
  if (relationsOnly) {
    // Paths only: a Relation-only replay never reads a Drop file, and never silently drops part of the PR.
    const drops = [...new Set([...paths, ...ourChanges])].filter((relative) => dataFileFamily(relative) !== 'Relation').sort();
    if (drops.length) throw new ReplayInputError(`--relations-only replay cannot rebuild Drop files: ${drops.slice(0, 10).join(', ')}`);
  }
  // Every data file the PR changed is rebuilt and checked, so its other-shard side effects (for example a reverse `z`)
  // are re-validated against the latest data too; files only the latest data changed stay as they are.
  const selected = paths.length ? [...new Set(paths)].sort() : [...ourChanges].sort();
  const before = new Map();
  const after = new Map();
  const report = new Map();
  let loaded = null;
  const canonical = () => (loaded ??= loadCanonical(root));
  for (const relative of selected) {
    const family = dataFileFamily(relative);
    const [baseText, ourText, theirText] = [blob(root, baseSha, relative), blob(root, ourSha, relative), blob(root, theirSha, relative)];
    if (dropsOnly) assertDropsOnly(relative, baseText, ourText);
    const present = family === 'Relation' && relationsOnly && !dropsOnly
      ? await storedElsewhere(root, theirSha, relative, baseText, ourText, canonical) : new Set();
    const merged = mergeJsonl({ base: baseText, ours: ourText, theirs: theirText, family, label: relative, present });
    before.set(relative, theirText);
    after.set(relative, merged.text);
    report.set(relative, { applied: new Set(merged.applied), conflicts: merged.conflicts, carried: merged.carried ?? [] });
  }
  const shards = new Set(selected.map((relative) => /-(\d{3})\.jsonl$/u.exec(relative)[1]));
  if (shards.size) {
    await (dropsOnly ? checkOwnFiles(root, shards, after)
      : relationsOnly ? checkRelationShards(root, before, after) : checkShards(root, shards, before, after, report));
  }
  if (!dryRun && after.size) await writeTexts(root, after);
  const files = [...report].map(([relative, { applied, conflicts, carried }]) => ({ path: relative, applied: applied.size,
    conflicts: conflicts.map(deltaKeyText), ...(carried.length ? { carried: carried.map(deltaKeyText) } : {}) }));
  return { version: 1, ok: true, dry_run: dryRun, base: baseSha, ours: ourSha, theirs: theirSha,
    status: files.length ? (dryRun ? 'planned' : 'replayed') : 'no-op', files };
}

function parseArgs(argv) {
  const options = { base: null, ours: null, theirs: null, paths: [], dryRun: false, relationsOnly: false, dropsOnly: false };
  for (let position = 0; position < argv.length; position += 1) {
    const flag = argv[position];
    if (flag === '--dry-run') { options.dryRun = true; continue; }
    if (flag === '--relations-only') { options.relationsOnly = true; continue; }
    if (flag === '--drops-only') { options.dropsOnly = true; continue; }
    const value = argv[position + 1];
    if (value === undefined || value.startsWith('--')) throw new ReplayInputError(`${flag} needs a value`);
    position += 1;
    if (flag === '--base') options.base = value;
    else if (flag === '--ours') options.ours = value;
    else if (flag === '--theirs') options.theirs = value;
    else if (flag === '--path') options.paths.push(value);
    else throw new ReplayInputError(`unknown option ${flag}`);
  }
  if (!options.base || !options.ours || !options.theirs) {
    throw new ReplayInputError('usage: replay-cli.mjs --base <rev> --ours <rev> --theirs <rev> [--path <data file>]... [--relations-only [--drops-only]] [--dry-run]');
  }
  return options;
}

export async function run(argv, { root = REPOSITORY_DIRECTORY } = {}) {
  const result = await replay(parseArgs(argv), root);
  process.stdout.write(`${JSON.stringify(result)}\n`);
  return result;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  run(process.argv.slice(2)).catch((error) => {
    process.stderr.write(`${error.message}\n`);
    process.exitCode = error instanceof ReplayInputError ? 2 : 1;
  });
}
