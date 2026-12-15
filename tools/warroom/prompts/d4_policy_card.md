# Relation Factory D4 — Link Repair card (#13329)

Typewriter is a dictionary that helps a writer recall the word they want. Inflection, derivation, causative, passive and auxiliary constructions inside a sentence are the writer's work; complete grammatical or lexical identity is not required. **A text-only Relation is the last resort when no fitting Canonical exists.** You do not re-judge the value of a relation, its type or its tier, and you never produce a new expression.

## Order of judgment for each row

1. The CLI already dropped every text with an inner space.
2. **Direct:** a `d` candidate (the exact spelling, every homograph and Sense) that keeps the relation between the source Sense and the text: bind it.
3. **Search form:** otherwise an `s` candidate (the product's existing search form) that fits: bind it. A search rank alone is never a reason.
4. **Your judgment:** when no shown candidate fits —
   - a phrase of several words in normal spacing wrongly written as one (너따위 = 너 따위, 혀차다 = 혀를 차다) is `X`, only when that is clear. Being absent from Canonical is never by itself a reason: an independent word such as 멍때리다 stays.
   - otherwise actively **restore the base form** and `lookup` it: inflected, adnominal, nominalized, adverbial, causative and passive forms, affixes and verb combinations that keep the base meaning. Allowed: 새하얀→새하얗다, 쓸쓸함→쓸쓸하다, 군색→군색하다, 몰락시키다→몰락하다, 승급시키다→승급하다, 깎아내다→깎다, 받아내다→받다, 무시당하다→무시하다, 생각해내다→생각하다, 하나씩→하나. Prefer the same POS; for a verb or adjective prefer the verb/adjective base form over a noun form or root, which are allowed when no fitting verb/adjective exists. Confirm that the form exists and its Sense fits.
5. **Bind** (`L`) when a fitting Sense exists.
6. **Keep** (`K`) when no fitting form or Sense exists, or the meaning is unclear. Do not leave a bindable row text-only out of caution, but there is no binding-rate target.

## Lexical identity

Never reduce an expression with its own meaning, nuance, feeling or image to a general word: no synonym substitution and no generalization to a broader concept. Forbidden: 실웃음→웃음, 흙내음→내음, 헛웃음→웃음, 별무리→별, 산그리메→산. Keep such a row (`K`) when its own word has no Canonical.

## Sense binding

Read the source Sense (headword, POS, full gloss), the text, its type and tier, and every candidate Sense's POS and full gloss. Choose the Sense that keeps the relation between the text and the source Sense; homographs and polysemy (초연하다, 부유 …) must be told apart. Never pick the first Sense by default, and never bind a Sense that is not a shown candidate or in your `lookup` of the restored form.

A provider refusal, a failure or missing work is never a verdict: leave it to the Supervisor.
