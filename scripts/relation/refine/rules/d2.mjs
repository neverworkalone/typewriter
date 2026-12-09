// D2 rule (#11941): the D1 whole-Drop rule (`rules/d1.mjs`) with the 8 added categories `A1`-`A8` and the Mechanical
// Drop — a confirmed `s` Sense whose Canonical lemma contains a space is D without the model (`search_forms` and the
// gloss are never read for it). A verb or adjective Sense may be D under category 9 or 11 only (#11963).
import { createDropRule } from './d1.mjs';

// The categories and POS limits of the D2 whole Drop. D3 (#12313, #12401) has its own deterministic rule (`rules/d3.mjs`).
export const D2_CATEGORIES = {
  categories: '[1-9]|1[01]|A[1-8]', range: '1-11|A1-A8',
  mechanical: (record) => /\s/u.test(record.lemma.trim()),
  allows: (pos, category) => !(pos === 'verb' || pos === 'adjective') || category === 9 || category === 11,
};

export const { keyed, crossShard, relationsOnly, keepDecisions, inputPaths, chunkBounds, renderChunk, renderPromptView,
  decisionIdentity, saveSummary, scopedRow, scopedName, label, scratch, usage, senseGroups, mechanicalSenses, recordView,
  assertDecisionShape, parseDecisionText, salvageDecisions, applyCheckpoint, reportWorktree, listDecisions,
  amendDecisions, verifyDecisions } = createDropRule({
  label: 'D2', slug: 'd2', ...D2_CATEGORIES });
