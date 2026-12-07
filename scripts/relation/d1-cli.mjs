// D1 CLI (#10171): whole Drop of confirmed Skip Senses — the Refinement Engine core with the keyed D1 rule. The model
// judges each `s` Sense's category; the Relation-only Polish write path (#9929) drops every approved Relation touching
// a `D` Sense. `verify` checks the PR's relation-key diff against those judgments (no Candidate or Drop file is read).
import { createDropCli } from './refine/drop-cli.mjs';
import * as d1 from './refine/rules/d1.mjs';

export const run = createDropCli(d1, import.meta.url);
