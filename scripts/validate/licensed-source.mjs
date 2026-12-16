import { CANONICAL_SOURCES } from '../lib/canonical-shards.mjs';

/**
 * Records converted deterministically from an official, licensed dictionary
 * (표준국어대사전 `stdict`, 우리말샘 `opendict`, ...) carry that dictionary's
 * `source` value from config/canonical-dictionaries.json (#13351). Their
 * definitions are source text, not Typewriter-authored lexical candidates, so
 * authoring-time semantic review and editorial gloss heuristics do not apply to
 * them. Structural, identity, relation and surface-form checks still do. The
 * marker is on the record, not on a file name, so every flow that handles plain
 * records agrees on it.
 */
export const LICENSED_SOURCES = CANONICAL_SOURCES;

export function isLicensedSourceRecord(record) {
  return LICENSED_SOURCES.includes(record?.source);
}

export function isLicensedSourceRecordInfo(recordInfo) {
  return isLicensedSourceRecord(recordInfo?.record ?? recordInfo);
}

const reviewableCache = new WeakMap();
const completeSetOf = new WeakMap();

/**
 * Records that still require authored semantic review. The same array is
 * returned when nothing is exempt, and a stable filtered array otherwise, so
 * identity-keyed audit caches keep working.
 */
export function reviewableRecordInfos(recordInfos) {
  if (!Array.isArray(recordInfos)) return recordInfos;
  let reviewable = reviewableCache.get(recordInfos);
  if (!reviewable) {
    reviewable = recordInfos.some(isLicensedSourceRecordInfo)
      ? recordInfos.filter((recordInfo) => !isLicensedSourceRecordInfo(recordInfo))
      : recordInfos;
    reviewableCache.set(recordInfos, reviewable);
    if (reviewable !== recordInfos) completeSetOf.set(reviewable, recordInfos);
  }
  return reviewable;
}

/**
 * The complete record set a reviewable subset was taken from. The admission ledger also names licensed-source records
 * and is therefore checked against the complete set.
 */
export function completeRecordInfos(recordInfos) {
  return completeSetOf.get(recordInfos) ?? recordInfos;
}
