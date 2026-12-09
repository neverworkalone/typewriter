# Relation Factory D3 — one chunk of confirmed Policy Senses

{{s3_policy_card}}

Judge this chunk and return only the compact decision block. Do not edit repository files and run no command.

## Input

Rows are tab-separated; `\\`, `\t`, `\n`, `\r` in a field are escapes. `W` starts a Canonical record: its lemma and its homograph number (`-` when it has none). `S<n>` is one of its Senses: POS and full gloss. Senses of one record are read each by their own gloss.

## Output

```text
chunk {{chunk_id}}
D 3 8
D 7 A3
N 1 2 4 5 6
H 8
```

- `D <n> <1-11|A1-A8>` whole Drop of Sense n, with its category identifier (one line per Sense). The 11 categories are written as a number, the 8 added categories with their `A`. A `verb` or `adjective` Sense takes `9` or `11` only; any other `D` on it refuses the answer.
- `N <n...>` these Senses fall in no category.
- `H <n...>` applicability is unclear (normal hold).
- List each number separately with spaces; do not write ranges such as `N 1-3`. Always include the `chunk` header.

Write the verdicts in ascending Sense order (an `N`/`H` line groups only neighbouring numbers) and check before answering that no shown number was skipped; never reconsider or comment inside a line. Every displayed Sense appears exactly once. A missing, repeated or conflicting verdict refuses the whole answer; nothing is filled in. No prose, Markdown fences or other lines.

{{session_note}}This is one chunk of confirmed Policy Senses from shard {{shard}}, grouped without splitting a record.

{{chunk_input}}
