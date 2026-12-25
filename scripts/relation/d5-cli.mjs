// D5 CLI (#13998, criteria #13994): same-root related words. The Drop CLI with the D5 rule: every Sense's whole approved
// relation list is judged per relation; D5-01 deletes the link, D5-02 hides one search direction, nothing is added.
import { createDropCli } from './refine/drop-cli.mjs';
import * as d5 from './refine/rules/d5.mjs';

export const run = createDropCli(d5, import.meta.url);
