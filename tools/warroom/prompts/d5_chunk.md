# Relation Factory D5 — one chunk of Sense relation lists

{{s3_policy_card}}

Judge this chunk and return only the compact decision block. Do not edit repository files and run no command.

## Input

Rows are tab-separated; `\\`, `\t`, `\n`, `\r` in a field are escapes. `W` starts a Canonical record (lemma, homograph number or `-`). `S<n>` is one search Sense (POS, full gloss). The numbered rows below it are its whole related-word list: relation number, type, tier, related headword or text, then the POS and full gloss of the related Sense (`-` `-` for a text-only row, which is only its string).

## Output

```text
chunk {{chunk_id}}
D 2 D5-01
D 5 D5-02
N 2 3
END
```

- `D <relation number> <D5-01|D5-02>` drop that relation under that criterion. One line per relation.
- `N <Sense number...>` nothing in these Senses' lists is dropped.
- Every shown Sense has either `D` lines or appears exactly once in `N`, never both. A Sense with a `D5-02` keeps at least one relation.
- List each number separately with spaces; do not write ranges. Always include the `chunk` header.
- The last line is `END`, written only after every judgment.

Check before answering that no shown Sense was skipped. A missing, repeated or unknown number refuses the whole answer; nothing is filled in. No prose, Markdown fences or other lines.

{{session_note}}This is one chunk of relation lists from shard {{shard}}, grouped without splitting a Sense.

{{chunk_input}}
