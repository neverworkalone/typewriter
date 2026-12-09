// S5 rule (#12314): the last Refinement Stage — the Stage 4 Polish rule applied to the confirmed `s` Senses that still
// have a Relation (a Sense without one is `no_relations`, never shown), with a value judgment (`V <n> Y|N`) per shown
// Sense that decides whether a new Add is allowed (`addAuthorityErrors` in `s4.mjs`: save, apply, amend and verify).
import { createPolishRule } from './s4.mjs';

export default createPolishRule({ label: 'Stage 5', slug: 's5', decision: 's', values: true });
