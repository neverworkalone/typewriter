// D3 CLI (#12313): the Drop CLI with the D3 rule — the whole Drop of confirmed Policy Senses.
import { createDropCli } from './refine/drop-cli.mjs';
import * as d3 from './refine/rules/d3.mjs';

export const run = createDropCli(d3, import.meta.url);
