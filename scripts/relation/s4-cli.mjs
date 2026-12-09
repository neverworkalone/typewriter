// Stage 4 CLI (#9928): selective whole-shard Polish — the Polish Stage CLI with the keyed Stage 4 rule.
import { createPolishStageCli } from './refine/polish-stage-cli.mjs';
import * as stage4 from './refine/rules/s4.mjs';

export const run = createPolishStageCli(stage4, import.meta.url);
