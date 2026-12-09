// S5 CLI (#12314): the final Refinement Stage — the Polish Stage CLI with the S5 rule (value judgment, then edits).
import { createPolishStageCli } from './refine/polish-stage-cli.mjs';
import s5 from './refine/rules/s5.mjs';

export const run = createPolishStageCli(s5, import.meta.url);
