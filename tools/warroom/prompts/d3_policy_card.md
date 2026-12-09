## D3 — mechanical Drop of confirmed Policy Senses (#12313, #12401)

D3 calls no model. `node scripts/relation/d3-cli.mjs` drops, in the shard's own Relation file only, every text-only Relation of a confirmed `p` Sense whose text has a space, and every Relation touching a confirmed `p` Sense of category 11 (a gloss that is exactly one `→ <headword>` reference). Categories 8, 9 and 10 have no structured source data and are disabled; an ID Link is never dropped for a space in a lemma.
