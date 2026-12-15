// D4 CLI (#13329, #13330): Link Repair of the shard's own text-only Relations — the Drop CLI with the D4 rule. The model
// binds each shown row to an exact Canonical Sense, drops a mis-joined phrase or keeps it; the CLI drops spaced texts,
// settles self-references and duplicates, and converts the rest to ID Links (same type and tier), own Relation file only.
import { createDropCli } from './refine/drop-cli.mjs';
import * as d4 from './refine/rules/d4.mjs';

export const run = createDropCli(d4, import.meta.url);
