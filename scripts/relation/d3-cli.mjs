// D3 CLI (#12313, #12401): the Drop CLI with the deterministic D3 rule — no model call; spaced text-only Relations and
// deterministic-category (11) whole Drops of confirmed Policy Senses, own Relation file only.
import { createDropCli } from './refine/drop-cli.mjs';
import * as d3 from './refine/rules/d3.mjs';

export const run = createDropCli(d3, import.meta.url);
