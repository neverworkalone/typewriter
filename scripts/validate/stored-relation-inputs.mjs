import { readFile, readdir } from 'node:fs/promises';
import path from 'node:path';

import { canonicalShardPathResolver } from '../lib/canonical-shards.mjs';
import { validateRelationRows } from '../relation/admission.mjs';
import { parseCandidateJsonl, validateCandidateBatch, validateCandidatePaths } from '../relation/candidate-contract.mjs';
import { parseDropExclusionJsonl, parseDropJsonl } from '../relation/persisted-jsonl.mjs';

/*
 * Deep CI storage contract of the persisted data the product build never reads: every Stage 1 Candidate batch and every
 * Drop file (Candidate Drops and Polish `p` exclusions). Approved Relations are owned by the `approved-relations` check.
 * Canonical rows come from the caller's already loaded context; data files are read once, one at a time.
 */

// A BOM is kept so it fails JSON parsing here exactly as it does for the readers of these files.
const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });

async function readUtf8(filePath, name) {
  const bytes = await readFile(filePath);
  try { return decoder.decode(bytes); }
  catch { throw new Error(`${name} is not valid UTF-8`); }
}

const entries = async (directory) => (await readdir(directory).catch((error) => {
  if (error.code === 'ENOENT') return [];
  throw error;
})).filter((name) => !name.startsWith('.')).sort();

/** `canonicalShards` maps shard `SSS` to its Canonical records in file order; `index` resolves `senses.get(id)`. */
export async function validateStoredRelationInputs({ repositoryDirectory, canonicalShards, index }) {
  const errors = [];
  const counts = { dropFiles: 0, candidateFiles: 0 };
  const shardRows = (shard) => {
    const rows = canonicalShards.get(shard);
    if (!rows) throw new Error(`no Canonical shard ${shard} file owns this file`);
    return rows;
  };

  const dropDirectory = path.join(repositoryDirectory, 'data/relation-drops');
  for (const name of await entries(dropDirectory)) {
    const relative = `data/relation-drops/${name}`;
    try {
      const shard = /^drop-(\d{3})\.jsonl$/u.exec(name)?.[1];
      if (!shard) throw new Error('does not follow the drop-SSS.jsonl filename contract');
      const text = await readUtf8(path.join(dropDirectory, name), relative);
      validateRelationRows({
        relationRows: [],
        dropRows: parseDropJsonl(text, relative),
        exclusionRows: parseDropExclusionJsonl(text, relative),
        index,
        shardSenseIds: new Set(shardRows(shard).flatMap((record) => record.senses.map((sense) => sense.id))),
      });
      counts.dropFiles += 1;
    } catch (error) {
      errors.push(`${relative}: ${error.message}`);
    }
  }

  const candidateDirectory = path.join(repositoryDirectory, 'data/relation-candidates');
  const resolveCanonicalPath = canonicalShardPathResolver(repositoryDirectory);   // one data/canonical listing for every file
  for (const shard of await entries(candidateDirectory)) {
    for (const name of await entries(path.join(candidateDirectory, shard))) {
      const relative = `data/relation-candidates/${shard}/${name}`;
      try {
        const filePath = path.join(repositoryDirectory, relative);
        const { batch } = validateCandidatePaths(resolveCanonicalPath(shard), filePath, { repositoryDirectory, resolveCanonicalPath });
        validateCandidateBatch(shardRows(shard), parseCandidateJsonl(await readUtf8(filePath, relative), relative), {
          // Merged Candidates keep the contract they were produced under (relation-factory.md §3): no retroactive containment rule.
          batch, candidateName: relative, enforceSourceLemmaContainment: false,
        });
        counts.candidateFiles += 1;
      } catch (error) {
        errors.push(`${relative}: ${error.message}`);
      }
    }
  }

  if (errors.length > 0) {
    const shown = errors.slice(0, 50);
    throw new Error(`Stored Drop/Candidate contract failed in ${errors.length} file(s):\n${shown.join('\n')}`);
  }
  return counts;
}
