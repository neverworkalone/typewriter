# Relation Factory D4 — one chunk of text-only Relations (Link Repair)

{{s3_policy_card}}

The D4 editor is `node scripts/relation/d4-cli.mjs`. Judge this chunk and return only the compact decision block. Do not edit repository files.

**One permitted command.** When no shown candidate fits a row and you restore its base form (원형), run once, with every form you need together:

```sh
node scripts/relation/d4-cli.mjs lookup --text 원형1,원형2,원형3
```

It prints `Q <form>` and then each candidate Sense of that form as `C`, origin (`d` exact Canonical spelling, `s` product search form), sense_id, lemma, POS, gloss. Do not run it for a chunk whose rows all have a fitting shown candidate or none to restore, and run no other command.

## Input

Rows are tab-separated; `\\`, `\t`, `\n`, `\r` in a field are escapes. `W` starts the source Canonical record (lemma, homograph number or `-`). `S` is its source Sense (POS, full gloss). `T<n>` is one approved text-only Relation of that Sense: the text, its type and its tier. The `C` rows after a `T` are its official lookup candidates: origin `d` (the exact Canonical spelling of the text, every homograph and Sense) or `s` (the product's search form of the text), then sense_id, lemma, POS and full gloss. A `T` without `C` rows has no candidate for its text as written. Spaced texts were already dropped by the CLI and are not shown.

## Output

```text
chunk {{chunk_id}}
L 1 w123-s2
L 4 w456-s1 쓸쓸하다
X 2
K 3 5
```

- `L <n> <sense_id>` bind row n to a shown candidate Sense of its text.
- `L <n> <sense_id> <form>` bind row n to a Sense of the restored base form `<form>`, from your `lookup` of exactly that form.
- `X <n...>` the text is a phrase of several words wrongly written as one (너따위, 혀차다) and no Canonical fits: drop.
- `K <n...>` keep the row text-only: no fitting base form or Sense, or the meaning is unclear.
- List each number separately with spaces; do not write ranges. Always include the `chunk` header.

Every displayed row gets exactly one verdict, in ascending row order; check before answering that no shown number was skipped. A missing, repeated or unknown row, or a Sense outside the official lookup, refuses the whole answer; nothing is filled in. The CLI drops self-references and rows whose ID pair already exists, keeps a binding the shared rules refuse, and converts every other `L` to an ID Link with the row's own type and tier. No prose, Markdown fences or other lines.

{{session_note}}This is one chunk of text-only Relations from shard {{shard}}, grouped without splitting a record.

{{chunk_input}}
