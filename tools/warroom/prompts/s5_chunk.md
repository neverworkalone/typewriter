# Relation Factory Stage 5 — one chunk of confirmed Skip Senses (value judgment, then Polish)

{{s3_policy_card}}

The Stage 5 editor is `node scripts/relation/s5-cli.mjs`. Judge this chunk and return only the compact decision block. Do not edit repository files.

**One permitted command.** When you want to Add or rebind to a Canonical word, run once, with every word you need together:

```sh
node scripts/relation/s5-cli.mjs lookup --text 낱말1,낱말2,낱말3
```

It prints `Q <word>` and then each exact same-spelling Canonical Sense as `sense_id, lemma, POS, gloss`. Choose the Sense whose gloss means what you intend. Do not run it for a chunk where you add nothing, and run no other command.

## Input

Rows are tab-separated; `\\`, `\t`, `\n`, `\r` in a field are escapes. `W` starts a Canonical record (lemma). `S<j>` is one of its Senses (POS, gloss). The rows after an `S` are that Sense's approved Relations:
- `F<n>` forward ID Relation (target lemma, POS, gloss, type, tier),
- `X<n>` text-only Relation (text, type, tier),
- `R<n>` reverse ID Relation stored from another word (that word's lemma, POS, gloss, type, tier).
Every displayed `S` is a confirmed `s` Sense of the shard's selection file that still has at least one approved Relation (a Sense without any is excluded by the CLI). Do not classify it again. Counterparts may be `p` or `s`; their presence does not make them independent editing targets. A Relation between two displayed Senses is shown under both.

## Two steps for every displayed Sense, in one pass

1. **Value:** is this exact Sense worth a new Add — would a novelist use this word, or does its meaning carry a scene, feeling, sensation or mood image? Answer `V <j> Y` (clearly valuable) or `V <j> N` (no value, or unclear). Write exactly one `V` line for every displayed Sense.
2. **Edit** its Relations. `Y`: Add allowed (sparingly), Drop actively, Set and rebind allowed. `N`: **no Add**, Drop actively, Set and rebind allowed. `N` is not an order to delete everything: keep every useful existing Relation.

## Output

```text
chunk {{chunk_id}}
V 1 Y
V 2 N
D 1 5 9
C 4 mood 3
A 2 w123-s1 sensory 4
A 2 "물 뿌린 듯이" scene 5
B 6 w456-s2
M 11 12
M 13 w123-s2
```

- `V <j> Y|N` the value of Sense j: one line for every displayed Sense, no exception.
- `D <n...>` Drop these Relations.
- `C <n> <type> <tier>` Set Type/Tier of Relation n.
- `A <j> <sense_id|"text"> <type> <tier>` Add a Relation from Sense j, only when Sense j is `V j Y`: a `sense_id` from `lookup`, or a quoted text when no Canonical Sense fits. The other end may be any eligible Sense, whatever its own value.
- `B <n> <sense_id|"text"> [<type> <tier>]` rebind Relation n to another counterpart (keeps Type/Tier unless given). For a Sense that is `N` the new counterpart must be the **same expression** (same spelling, another Sense of that word, or text instead of ID): rebinding to a different word is a new Add and is refused.
- `M <n> <j|sense_id>` move Relation n to another Sense of the same record (wrong Sense of this word). Use `lookup` to obtain an exact sibling Sense ID when that Sense is not displayed. This corrects the existing Relation; it does not start an independent edit of the sibling Sense.
- `none` as the only edit line when every displayed Sense has been judged and needs no edit (the `V` lines stay).

Write the `V` lines and then only changes: no `skip`, Keep rows, prose or Markdown fences. Every Relation left unlisted is kept after your judgment. Never use `none` to hide missing work or a provider refusal. A missing, repeated or unknown `V` line refuses the whole answer; nothing is filled in. The CLI checks numbers, Sense IDs, the selected scope, the Add authority and existing relations and applies everything.

{{session_note}}This is one chunk of confirmed Skip Senses with Relations from shard {{shard}}, grouped without splitting a record.

{{chunk_input}}
