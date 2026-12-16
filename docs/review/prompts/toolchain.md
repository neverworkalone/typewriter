> Specialized PR-review card; root `REVIEW.md` owns shared gates and final CI status. Load for affected validator, build, CI or toolchain source, not for routine Candidate-only batches.

# Toolchain Review

Use this guidance for canonical validation, database builds, package output, and CI changes.

## Current data and product boundary

- **Use current, real gates:** persisted Relation/Drop rows have shared validation and Relation Factory Part/shard verification; check the actual registered workflow and affected contract instead of assuming those paths are unimplemented. For `data/headword-candidates/pr-*.jsonl`, apply only its current lightweight schema/source review contract; do not claim a separate CI or product-build validator exists without verifying its registration. Retired lexical-factory documents remain historical.

- Canonical JSONL is the editable dictionary source. A record is one search candidate; its ordered senses are the candidate's definitions.
- Full SQLite, Lite SQLite, and the extension package are generated from Canonical inputs. Never hand-edit generated databases.
- Mechanical checks protect source shape and provenance, record/sense ownership, relation references, deterministic builds, Full/Lite contents, package boundaries, and actual search/runtime behavior.
- Do not use an automated test to re-judge STDICT's lexical identity, sense split, or gloss content. Preserve source evidence and test the conversion contract.

## CI routing and execution

`.github/workflows/ci.yml` runs the applicable gate on the exact PR head:

- Documentation-only changes under `docs/**`, `README.md`, `REVIEW.md`, or `tools/warroom/prompts/**` skip Normal and must report that skip.
- **Isolated War Room implementation/tests:** when every changed path is in `tools/warroom/warroom/**`, `tools/warroom/tests/**`, `tools/warroom/run-tests.mjs`, `tools/warroom/requirements.txt`, `war` or the documentation-only paths above **and at least one executable War Room path changes**, run the exact-HEAD `node tools/warroom/run-tests.mjs` gate and explicitly skip product `ci:normal`. The PR check must show successful War Room tests, not merely a skipped product gate.
- **Everything else** (Candidate/Canonical/Relation/product changes, War Room mixed with product or CI changes, unclassified paths, any other `tools/warroom/**` file, and empty/incomplete diffs) keeps `ci:normal` and the applicable fail-closed check evidence. Moving a code file into docs does not turn a deletion into a docs-only change.
- A changed dependency of a registered Deep contract still adds its affected check through `ci:pr` (which includes Normal). CI registry, runner, classifier, workflow, or package changes retain Normal and their independently matched Deep checks.
- `ci:fast` is a checkpoint inside the same Normal session. `ci:all` runs Normal followed by current-system Deep checks; `ci:deep` selects Deep checks only. Full Deep is a weekly/manual audit, not an automatic PR fallback.
- Fast, Normal, Deep, All, PR and selective-Deep automatic paths must report zero current-Canonical Full/Lite SQLite builds. Normal still runs Canonical validation, Candidate/Relation admission checks, fixture-only SQLite tests, product unit tests, a database-free extension UI build, and the static Pages checks. The UI build does not claim to validate the packaged dictionary or full product output.
- A separate exact `BASE_SHA...HEAD_SHA` schema classifier selects the `ci:schema` PR gate only when a registered SQL schema owner changes. The current SQL DDL owner is `scripts/build/sqlite-schema.mjs`, which defines the Full and Lite schemas. The classifier disables rename detection, includes additions/deletions, and rejects changed SQL DDL paths outside its owner list. The schema gate runs Full/Lite logical reproducibility and the product Lite build on the small `tests/fixtures/canonical-sample` input; full-Canonical builds belong to the release flow. Normal product or database code changes use DB-free tests and release validation; they do not broaden the schema-only trigger.
- Connection-local temporary table creation and explicitly `temp`-qualified ALTER/DROP operations do not alter the persisted Full/Lite schema and do not select the `ci:schema` gate. Unqualified ALTER/DROP and explicitly persistent `main` operations remain fail-closed schema changes.

CI separates a check's domain owner and protected contract from its execution tier and schedule. Each check has one owner, one contract, one tier (`normal` or `deep`), and one schedule (`always`, `affected`, or `manual`). New checks default to Deep. An `affected` check must list normalized repository-relative dependency paths. `deepInputs` describe data consumed by a check and do not alone select it.

For new or changed paths:

1. Reuse a real always-on Normal regression only when it covers the changed behavior. Bind the exact path and protected contract in `scripts/ci/deep-gate-coverage.json`; that file is append-only and independently checked against the PR base.
2. Register every affected Deep dependency and select the union of those checks. Do not lower an existing trigger.
3. If an invariant lacks a test, add a generalized old-fails/new-passes regression at the common producer, validator, builder, or consumer boundary. Use Normal for merge-critical contracts and affected Deep for independent expensive proofs.
4. If the ownership or impact is unresolved, keep the diagnostic and run Normal. Do not use an unrelated full Deep run as a substitute for missing regression coverage.

## Durable test registration

An automatic test belongs in CI only when both conditions hold:

1. It covers a current product feature or an approved Canonical, database, relation, search, or release path.
2. Its failure identifies a plausible recurring product, data-integrity, or build-contract regression that another registered check does not already detect.

Before registering a test, ask whether its future failure would reveal a user-facing or data/build regression, or only report that a one-time implementation or design choice changed. The latter stays task-local. Delete its test file when it has no lasting regression value; do not preserve it as Manual or let a broad test glob run it indirectly.

The owner manually validates product UI behavior, including keyboard interaction, candidate selection, relation navigation, settings, and visual presentation. Keep automatic checks focused on production data and the registered implementation contracts that have a recurring failure value.

Implementation regression tests are registered with `tier: 'deep'`, `schedule: 'affected'`, and the narrow source/test paths they protect. A path match selects only its affected checks; the weekly Full Deep run includes every Deep check. Normal retains source and production-data validators, not tests of CI registration or runner mechanics.

Each active test has one CI registry owner. The audit inventory in `docs/test-inventory-823.md` is a historical snapshot of the earlier suite and is not the current registration map.

## Validation evidence

Validator changes need a representative invalid input that fails and a valid input that passes. A test should prove the shared rule for existing and future applicable records; do not encode a list of particular words or old batches in place of a general invariant. Do not replace source-bound editorial judgment with a brittle lexical heuristic.

Every automatic CI run uses the shared build ledger to enforce zero SQLite builds for the exact current Canonical revision across the runner and child commands, in both Normal and Deep phases. Isolated fixture builds are counted separately and remain allowed. The Full/Lite reproducibility build runs only in `ci:schema` when the classifier identifies a schema-owner change, or in an explicit product release flow.

Report only checks actually run. A Normal or Deep result proves only the properties its checks exercise; a skipped check is not evidence that the check passed. For local Normal CI (`ci:normal`, `pnpm test`, `ci:pr`, or `ci:all`), first commit intended changes and require an empty worktree.
