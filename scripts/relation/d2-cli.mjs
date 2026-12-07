// D2 CLI (#11941, #11943): the second whole Drop of confirmed Skip Senses — the D1 Drop CLI with the D2 rule: the
// Senses of a multi-word lemma are Mechanical Drops, the model judges the rest by 11 + 8 categories.
import { createDropCli } from './refine/drop-cli.mjs';
import * as d2 from './refine/rules/d2.mjs';

export const run = createDropCli(d2, import.meta.url);
