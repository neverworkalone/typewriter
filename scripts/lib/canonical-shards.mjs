import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';

/*
 * Canonical shard naming (#13351). Every registered dictionary stores its records in `data/canonical/<prefix>-<NNNN>.jsonl`.
 * The number is one serial across all dictionaries: it names the shard (`SSS`) and pairs it with
 * `data/relations/relation-SSS.jsonl` and `data/relation-selection/selection-SSS.jsonl`, so a number is used once.
 * The dictionaries are listed in config/canonical-dictionaries.json; no prefix is fixed in code.
 */

const REGISTRY_URL = new URL('../../config/canonical-dictionaries.json', import.meta.url);

export const CANONICAL_DICTIONARIES = Object.freeze(
  JSON.parse(readFileSync(REGISTRY_URL, 'utf8')).dictionaries.map((dictionary) => Object.freeze({ ...dictionary })),
);

/** Every `source` value a converted licensed record may carry. */
export const CANONICAL_SOURCES = Object.freeze(CANONICAL_DICTIONARIES.map((dictionary) => dictionary.source));

const escape = (text) => text.replace(/[.*+?^${}()|[\]\\]/gu, '\\$&');
const SHARD_NAME = new RegExp(`^(${CANONICAL_DICTIONARIES.map((dictionary) => escape(dictionary.prefix)).join('|')})-(\\d{4})\\.jsonl$`, 'u');

/** `opendict-0429.jsonl` -> `{ name, prefix: 'opendict', number: 429, shard: '429' }`; null for any other name. */
export function parseCanonicalShardName(name) {
  const match = SHARD_NAME.exec(name ?? '');
  if (!match) return null;
  const number = Number(match[2]);
  if (number < 1) return null;
  return { name, prefix: match[1], number, shard: String(number).padStart(3, '0') };
}

/** Shard `SSS` of a Canonical shard file path or name, or null when the name is not a registered shard name. */
export function canonicalShardOfFile(filePath) {
  return parseCanonicalShardName(path.basename(filePath ?? ''))?.shard ?? null;
}

/**
 * The registered Canonical shard files among `names`, in shard-number order. A number named by two files (two
 * dictionaries, or one dictionary twice) is rejected: its Relation and selection files could not tell them apart.
 */
export function canonicalShardFiles(names) {
  const byShard = new Map();
  for (const name of names) {
    const parsed = parseCanonicalShardName(name);
    if (!parsed) continue;
    const other = byShard.get(parsed.shard);
    if (other) throw new Error(`Canonical shard number ${parsed.shard} is used by both ${other.name} and ${name}`);
    byShard.set(parsed.shard, parsed);
  }
  return [...byShard.values()].sort((left, right) => left.number - right.number);
}

/** The registered Canonical shard files of a directory, in shard-number order (see `canonicalShardFiles`). */
export function listCanonicalShardFiles(directory) {
  return canonicalShardFiles(readdirSync(directory));
}

/**
 * Path of shard `SSS`'s Canonical file under `root`: the registered file that holds that number. When no file holds it
 * yet, the first registered dictionary's name is returned so callers report the usual missing-file error.
 */
export function canonicalShardPath(root, shard) {
  const directory = path.join(root, 'data/canonical');
  let names = [];
  try { names = readdirSync(directory); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  const found = canonicalShardFiles(names).find((file) => file.shard === String(Number(shard)).padStart(3, '0'));
  return path.join(directory, found?.name ?? `${CANONICAL_DICTIONARIES[0].prefix}-${String(Number(shard)).padStart(4, '0')}.jsonl`);
}
