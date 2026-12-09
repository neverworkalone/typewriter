// D3 rule (#12313): the D2 whole Drop (Mechanical Drop, 11 + 8 categories, verb/adjective limits) applied to the
// confirmed Policy (`p`) Senses. Only the target decision differs; the categories are not widened for `p`.
import { createDropRule } from './d1.mjs';
import { D2_CATEGORIES } from './d2.mjs';

export const { keyed, crossShard, relationsOnly, keepDecisions, inputPaths, chunkBounds, renderChunk, renderPromptView,
  decisionIdentity, saveSummary, scopedRow, scopedName, label, scratch, usage, senseGroups, mechanicalSenses, recordView,
  assertDecisionShape, parseDecisionText, salvageDecisions, applyCheckpoint, reportWorktree, listDecisions,
  amendDecisions, verifyDecisions } = createDropRule({ label: 'D3', slug: 'd3', decision: 'p', ...D2_CATEGORIES });
