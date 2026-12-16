import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';
import LEGACY_CHECK_IDENTITIES from './legacy-check-identities.json' with { type: 'json' };
import LEGACY_CHECK_TIERS from './legacy-check-tiers.json' with { type: 'json' };

const SCRIPT_DIRECTORY = path.dirname(fileURLToPath(import.meta.url));
export const REPOSITORY_DIRECTORY = path.resolve(SCRIPT_DIRECTORY, '../..');

const PNPM_EXECUTABLE = process.platform === 'win32' ? 'pnpm.cmd' : 'pnpm';

function nodeCommand(args) {
  return {
    executable: process.execPath,
    args,
  };
}

export function pnpmCommand(script, args = []) {
  return {
    executable: PNPM_EXECUTABLE,
    // pnpm forwards arguments after the script name as-is, and passes a literal `--` through to the script.
    args: ['run', script, ...args],
  };
}

function commandCheck(label, args, testFiles = []) {
  return {
    label,
    command: () => nodeCommand(args),
    testFiles,
  };
}

function inProcessCheck(label, inProcess, testFiles = []) {
  return {
    label,
    inProcess,
    command: () => ({ executable: '[in-process]', args: [inProcess] }),
    testFiles,
  };
}

function globalCanonicalAuditCheck() {
  return {
    ...inProcessCheck('Run single-pass global canonical audit', 'global-canonical-audit'),
    oncePerCanonicalSession: 'global-canonical-audit',
  };
}

function testCheck(file, label = `Run ${file}`) {
  return commandCheck(label, ['--test', file], [file]);
}

function affectedTestCheck(file, label, paths) {
  return {
    ...testCheck(file, label),
    tier: 'deep',
    schedule: 'affected',
    paths: [...new Set([file, ...paths])],
  };
}

export const CI_CATEGORY_ORDER = Object.freeze([
  'canonical',
  'toolchain',
  'relations',
  'product',
  'artifacts',
]);

export const CI_FAST_CATEGORY_ORDER = Object.freeze([
  'canonical',
  'toolchain',
]);

export const CI_NORMAL_CATEGORY_ORDER = Object.freeze([
  ...CI_FAST_CATEGORY_ORDER,
  ...CI_CATEGORY_ORDER.filter(
    (categoryName) => !CI_FAST_CATEGORY_ORDER.includes(categoryName),
  ),
]);
export const CI_DEEP_CATEGORY_ORDER = Object.freeze(['deep']);
export const CI_ALL_CATEGORY_ORDER = Object.freeze([
  ...CI_NORMAL_CATEGORY_ORDER,
  ...CI_DEEP_CATEGORY_ORDER,
]);

export const CI_LEVEL_CATEGORY_ORDER = Object.freeze({
  fast: CI_FAST_CATEGORY_ORDER,
  normal: CI_ALL_CATEGORY_ORDER,
  all: CI_ALL_CATEGORY_ORDER,
  pr: CI_ALL_CATEGORY_ORDER,
  deep: CI_ALL_CATEGORY_ORDER,
});

export const CI_EXECUTION_TIERS = Object.freeze([
  'normal',
  'deep',
]);

export const CI_CHECK_SCHEDULES = Object.freeze([
  'always',
  'affected',
  'manual',
]);


// Execution tier is intentionally separate from scope.
export const CI_TIER_CATEGORY_ORDER = Object.freeze({
  normal: CI_ALL_CATEGORY_ORDER,
  deep: CI_ALL_CATEGORY_ORDER,
});

// `all` runs the current Normal and Deep tiers;
// `deep` selects current-system Deep checks across every domain scope.
export const CI_LEVEL_EXECUTION_POLICY = Object.freeze({
  fast: Object.freeze({ tiers: Object.freeze(['normal']), includeManual: false }),
  normal: Object.freeze({ tiers: Object.freeze(['normal']), includeManual: false }),
  all: Object.freeze({ tiers: Object.freeze(['normal', 'deep']), includeManual: false }),
  pr: Object.freeze({ tiers: Object.freeze(['normal', 'deep']), includeManual: false }),
  deep: Object.freeze({ tiers: Object.freeze(['deep']), includeManual: false }),
});

const RAW_CI_CATEGORIES = Object.freeze({
  canonical: {
    label: 'Core canonical and dataset validation',
    checks: [
      commandCheck('Validate manifest version', ['scripts/ci/validate-manifest.mjs']),
      inProcessCheck('Validate canonical JSONL', 'canonical-jsonl'),
      globalCanonicalAuditCheck(),
      inProcessCheck('Validate M6-3 surface-form projection coverage', 'surface-form-projection'),
      affectedTestCheck('tests/validate-canonical-jsonl.test.mjs', 'Test canonical JSONL validator', [
        'scripts/validate/canonical-jsonl.mjs',
        'schema/canonical-record.schema.json',
      ]),
      affectedTestCheck('tests/canonical-context.test.mjs', 'Test shared canonical context', [
        'scripts/validate/canonical-context.mjs',
        'scripts/validate/canonical-jsonl.mjs',
      ]),
      affectedTestCheck('tests/stdict-import.test.mjs', 'Test STDICT canonical conversion, licensed-source gate and pilot shard', [
        'scripts/build/dictionary.mjs',
        'scripts/stdict/convert.mjs',
        'scripts/stdict/build-shard.mjs',
        'scripts/stdict/policy.mjs',
        'scripts/validate/canonical-jsonl.mjs',
        'scripts/validate/dataset-integrity.mjs',
        'scripts/validate/lexical-quality.mjs',
        'scripts/validate/licensed-source.mjs',
        'src/domain/search-session.js',
      ]),
      affectedTestCheck('tests/canonical-shards.test.mjs', 'Test Canonical shard names across dictionaries, shard-number and ID uniqueness', [
        'config/canonical-dictionaries.json',
        'schema/canonical-record.schema.json',
        'scripts/build/authored-relations.mjs',
        'scripts/lib/canonical-shards.mjs',
        'scripts/relation/admission.mjs',
        'scripts/relation/d1-cli.mjs',
        'scripts/relation/refine/core.mjs',
        'scripts/relation/relink-cli.mjs',
        'scripts/relation/verify-cli.mjs',
        'scripts/validate/canonical-jsonl.mjs',
        'scripts/validate/dataset-integrity.mjs',
        'scripts/validate/licensed-source.mjs',
      ]),
      affectedTestCheck('tests/validate-dataset-integrity.test.mjs', 'Test dataset validator', [
        'scripts/validate/canonical-jsonl.mjs',
        'scripts/validate/dataset-integrity.mjs',
        'schema/canonical-record.schema.json',
      ]),
      {
        ...testCheck('tests/canonical-record-meanings.test.mjs', 'Test Issue #820 canonical-only record meanings (corpus coverage, no Meaning input, record candidates)'),
        tier: 'normal',
      },
      affectedTestCheck('tests/meaning-search.test.mjs', 'Test meaning search candidates, stored ranking and 더보기 partition', [
        'scripts/build/dictionary.mjs',
        'scripts/build/sqlite-schema.mjs',
        'src/domain/exact-search-candidates.js',
        'src/domain/projection.js',
        'src/domain/search-session.js',
        'src/runtime/sqlite-query.js',
      ]),
      affectedTestCheck('tests/sharded-json.test.mjs', 'Test shared sharded source writer', [
        'scripts/lib/sharded-json.mjs',
        'scripts/lib/sharded-json-sources.mjs',
        'scripts/validate/apply-semantic-corrections.mjs',
      ]),
      {
        ...affectedTestCheck(
          'scripts/ci/sqlite-schema-change.test.mjs',
          'Test exact SQL schema change classification and fail-closed owner detection',
          ['scripts/ci/sqlite-schema-change.mjs'],
        ),
      },
    ],
  },

  relations: {
    label: 'Canonical relation authoring and apply validation',
    checks: [
      {
        ...commandCheck(
          'Test Canonical relation backfill queue, apply, and correction paths',
          ['--test', 'scripts/relation/backfill-queue.test.mjs', 'scripts/relation/backfill-queue-cli.test.mjs', 'scripts/relation/backfill-apply.test.mjs', 'scripts/relation/relation-correction.test.mjs'],
        ),
        schedule: 'affected',
        paths: [
          'scripts/relation/backfill-apply.mjs',
          'scripts/relation/backfill-queue.mjs',
          'scripts/relation/backfill-queue-cli.mjs',
          'scripts/relation/candidate-retrieval.mjs',
          'scripts/relation/plan.mjs',
          'scripts/relation/relation-corrections.mjs',
          'scripts/relation/relation-amendments.mjs',
          'scripts/relation/semantic-authority.mjs',
          'scripts/batch/authored-semantic-decision-source.mjs',
          'scripts/validate/canonical-context.mjs',
          'scripts/validate/dataset-integrity.mjs',
          'scripts/validate/semantic-audit.mjs',
          'tests/helpers/sharded-authority.mjs',
          'tests/helpers/synthetic-canonical-base.mjs',
          'scripts/relation/backfill-queue.test.mjs',
          'scripts/relation/backfill-queue-cli.test.mjs',
          'scripts/relation/backfill-apply.test.mjs',
          'scripts/relation/relation-correction.test.mjs',
        ],
        deepInputs: [
          'data/canonical/',
          'data/relation-backfill/',
          'data/validation/canonical-semantic-decision-source.json',
          'data/validation/canonical-semantic-decision-source.shards/',
        ],
      },
      {
        ...commandCheck('Validate changed relation Candidate batches', ['scripts/relation/validate-candidate-changes.mjs']),
        tier: 'normal',
        schedule: 'always',
      },
      {
        ...inProcessCheck('Validate approved Relation files against the full Canonical index', 'approved-relations'),
        tier: 'normal',
      },
      {
        ...inProcessCheck('Validate every stored Drop and Candidate file against the full Canonical index', 'stored-relation-inputs'),
        tier: 'deep',
        schedule: 'affected',
        paths: [
          'scripts/validate/stored-relation-inputs.mjs',
          'scripts/relation/admission.mjs',
          'scripts/relation/candidate-contract.mjs',
          'scripts/relation/persisted-jsonl.mjs',
          'scripts/ci/run-category.mjs',
        ],
      },
      {
        ...affectedTestCheck('scripts/relation/candidate-contract.test.mjs', 'Test relation Candidate v1 batch contract', [
          'scripts/relation/candidate-contract.mjs',
          'scripts/relation/validate-candidate-changes.mjs',
        ]),
      },
      {
        ...affectedTestCheck('scripts/relation/admission.test.mjs', 'Test Relation Admission rules, preparation and accounting', [
          'scripts/validate/stored-relation-inputs.mjs',
          'scripts/relation/admission.mjs',
          'scripts/relation/candidate-contract.mjs',
          'scripts/relation/persisted-jsonl.mjs',
        ]),
      },
      {
        ...affectedTestCheck('tests/authored-relations.test.mjs', 'Test approved Relations build projection and text-only product path', [
          'scripts/build/authored-relations.mjs',
          'scripts/build/dictionary.mjs',
          'scripts/build/lite-dictionary.mjs',
          'scripts/normalize/canonical.mjs',
          'src/domain/projection.js',
          'scripts/build/dictionary-config.mjs',
          'src/runtime/dictionary-validation.js',
          'src/runtime/packed-relations.js',
          'src/runtime/sqlite-query.js',
          'scripts/relation/persisted-jsonl.mjs',
        ]),
      },
      {
        ...affectedTestCheck('scripts/relation/polish-cli.test.mjs', 'Test Polish direct Relation Add/Drop, accounting and relation-key replay', [
          'scripts/relation/polish-cli.mjs',
          'scripts/relation/replay-cli.mjs',
          'scripts/relation/relation-delta.mjs',
          'scripts/relation/admission.mjs',
          'scripts/relation/candidate-contract.mjs',
          'scripts/relation/persisted-jsonl.mjs',
        ]),
      },
      {
        ...affectedTestCheck('scripts/relation/s4-cli.test.mjs', 'Test Stage 4 selective Polish CLI, key resolution and amend', [
          'scripts/relation/s4-cli.mjs',
          'scripts/relation/refine/polish-stage-cli.mjs',
          'scripts/relation/refine/rules/s4.mjs',
          'scripts/relation/refine/core.mjs',
          'scripts/relation/polish-cli.mjs',
          'scripts/relation/verify-cli.mjs',
          'scripts/relation/admission.mjs',
          'scripts/relation/persisted-jsonl.mjs',
          'scripts/relation/selection-cli.mjs',
        ]),
      },
      {
        ...affectedTestCheck('scripts/relation/s5-cli.test.mjs', 'Test S5 value judgment, Add authority and final Polish', [
          'scripts/relation/s5-cli.mjs',
          'scripts/relation/refine/rules/s5.mjs',
          'scripts/relation/refine/polish-stage-cli.mjs',
          'scripts/relation/refine/rules/s4.mjs',
          'scripts/relation/refine/core.mjs',
          'scripts/relation/polish-cli.mjs',
          'scripts/relation/verify-cli.mjs',
          'scripts/relation/admission.mjs',
          'scripts/relation/persisted-jsonl.mjs',
          'scripts/relation/selection-cli.mjs',
        ]),
      },
      {
        ...affectedTestCheck('scripts/relation/d1-cli.test.mjs', 'Test D1 whole-Drop CLI, deletion verify, amend and replay', [
          'scripts/relation/d1-cli.mjs',
          'scripts/relation/refine/drop-cli.mjs',
          'scripts/relation/refine/rules/d1.mjs',
          'scripts/relation/refine/rules/s4.mjs',
          'scripts/relation/refine/core.mjs',
          'scripts/relation/polish-cli.mjs',
          'scripts/relation/relation-delta.mjs',
          'scripts/relation/admission.mjs',
          'scripts/relation/persisted-jsonl.mjs',
          'scripts/relation/selection-cli.mjs',
          'scripts/relation/s4-cli.mjs',
          'scripts/relation/replay-cli.mjs',
        ]),
      },
      {
        ...affectedTestCheck('scripts/relation/d2-cli.test.mjs', 'Test D2 Mechanical Drop, added categories and deletion verify', [
          'scripts/relation/d2-cli.mjs',
          'scripts/relation/refine/rules/d2.mjs',
          'scripts/relation/refine/drop-cli.mjs',
          'scripts/relation/refine/rules/d1.mjs',
          'scripts/relation/refine/rules/s4.mjs',
          'scripts/relation/refine/core.mjs',
          'scripts/relation/polish-cli.mjs',
          'scripts/relation/relation-delta.mjs',
          'scripts/relation/admission.mjs',
          'scripts/relation/persisted-jsonl.mjs',
          'scripts/relation/selection-cli.mjs',
        ]),
      },
      {
        ...affectedTestCheck('scripts/relation/d3-cli.test.mjs', 'Test D3 mechanical Drop of confirmed Policy Senses', [
          'scripts/relation/d3-cli.mjs',
          'scripts/relation/refine/rules/d3.mjs',
          'scripts/build/gloss-arrow-reference.mjs',
          'scripts/relation/refine/rules/d2.mjs',
          'scripts/relation/refine/drop-cli.mjs',
          'scripts/relation/refine/rules/d1.mjs',
          'scripts/relation/refine/rules/s4.mjs',
          'scripts/relation/refine/core.mjs',
          'scripts/relation/polish-cli.mjs',
          'scripts/relation/relation-delta.mjs',
          'scripts/relation/admission.mjs',
          'scripts/relation/persisted-jsonl.mjs',
          'scripts/relation/selection-cli.mjs',
        ]),
      },
      {
        ...affectedTestCheck('scripts/relation/d4-cli.test.mjs', 'Test D4 Link Repair CLI, atomic conversions and S5 replay', [
          'scripts/relation/d4-cli.mjs',
          'scripts/lib/canonical-shards.mjs',
          'scripts/relation/refine/rules/d4.mjs',
          'scripts/inflection/surface-form-projection.mjs',
          'scripts/relation/refine/drop-cli.mjs',
          'scripts/relation/refine/rules/d1.mjs',
          'scripts/relation/refine/rules/s4.mjs',
          'scripts/relation/refine/core.mjs',
          'scripts/relation/polish-cli.mjs',
          'scripts/relation/relation-delta.mjs',
          'scripts/relation/replay-cli.mjs',
          'scripts/relation/admission.mjs',
          'scripts/relation/persisted-jsonl.mjs',
          'scripts/relation/selection-cli.mjs',
        ]),
      },
      affectedTestCheck('scripts/relation/selection-cli.test.mjs', 'Test common pre-selection view/save/check binding', [
        'scripts/relation/selection-cli.mjs',
        'scripts/relation/selection-run.mjs',
      ]),
      affectedTestCheck('tests/relation-relevance.test.mjs', 'Test exploratory relation relevance contract', [
        'scripts/build/dictionary.mjs',
        'scripts/build/query.mjs',
        'scripts/validate/canonical-jsonl.mjs',
        'scripts/validate/dataset-integrity.mjs',
        'src/runtime/dictionary-contract.js',
      ]),
    ],
  },

  toolchain: {
    label: 'Normalization and integrated data audit',
    checks: [
      globalCanonicalAuditCheck(),
      inProcessCheck('Normalize canonical data', 'normalize-canonical'),
      affectedTestCheck('tests/normalize-canonical.test.mjs', 'Test canonical normalization', [
        'scripts/normalize/canonical.mjs',
        'scripts/validate/canonical-jsonl.mjs',
        'scripts/validate/dataset-integrity.mjs',
      ]),
      {
        ...inProcessCheck('Run database-free M2 source and model audit', 'm2-data-audit'),
        tier: 'normal',
      },
      {
        ...inProcessCheck('Verify current surface-form projection reuse', 'surface-form-projection-reuse'),
        tier: 'normal',
      },
      affectedTestCheck('tests/build-dictionary.test.mjs', 'Test SQLite dictionary build', [
        'scripts/build/dictionary.mjs',
        'scripts/build/lite-dictionary.mjs',
        'scripts/build/query.mjs',
        'src/runtime/dictionary-contract.js',
        'src/runtime/sqlite-query.js',
      ]),
      {
        ...affectedTestCheck('tests/lite-dictionary.test.mjs', 'Test Full dictionary to Lite product extraction', [
          'scripts/build/dictionary.mjs',
          'scripts/build/lite-dictionary.mjs',
          'scripts/build/query.mjs',
          'scripts/ci/validate-shared-dictionary.mjs',
          'scripts/build/dictionary-config.mjs',
          'src/runtime/dictionary-contract.js',
          'src/runtime/dictionary-validation.js',
          'src/runtime/packed-relations.js',
        ]),
      },
      {
        ...affectedTestCheck('tests/direct-lite.test.mjs', 'Test Static Base, Direct Lite build and build cache', [
          'scripts/build/authored-relations.mjs',
          'scripts/build/build-cache.mjs',
          'scripts/build/build-inputs.mjs',
          'scripts/build/dictionary.mjs',
          'scripts/build/direct-lite.mjs',
          'scripts/build/lite-dictionary.mjs',
          'scripts/build/static-base.mjs',
          'scripts/verify/direct-lite-equivalence.mjs',
          'src/runtime/dictionary-validation.js',
          'src/runtime/packed-relations.js',
        ]),
      },
      {
        ...affectedTestCheck('tests/build-provenance.test.mjs', 'Test source revision provenance and dirty-build safeguards', [
          'scripts/build/provenance.mjs',
        ]),
      },
      {
        ...affectedTestCheck('tests/meaning-provenance.test.mjs', 'Test meaning relation provenance completeness and source binding', [
          'scripts/build/direct-reverse.mjs',
          'scripts/build/gloss-arrow-reference.mjs',
          'scripts/build/lite-dictionary.mjs',
          'scripts/build/meaning-source-checks.mjs',
          'scripts/build/record-meanings.mjs',
          'scripts/build/dictionary.mjs',
          'src/runtime/dictionary-contract.js',
          'src/runtime/dictionary-validation.js',
        ]),
      },
    ],
  },

  product: {
    label: 'Product runtime contract regressions',
    checks: [
      affectedTestCheck('tests/dictionary-validation.test.mjs', 'Test packaged dictionary runtime guards', [
        'scripts/build/sqlite-schema.mjs',
        'src/runtime/dictionary-contract.js',
        'src/runtime/dictionary-validation.js',
      ]),
      affectedTestCheck('tests/search-query.test.mjs', 'Test shared search query contract', [
        'src/runtime/search-query.js',
      ]),
      affectedTestCheck('tests/runtime-query-adapter.test.mjs', 'Test shared native and WASM SQLite query adapter', [
        'scripts/benchmark/sqlite-runtime.mjs',
        'scripts/build/sqlite-schema.mjs',
        'src/runtime/dictionary-contract.js',
        'src/runtime/search-query.js',
        'src/runtime/sqlite-query.js',
      ]),
      affectedTestCheck('tests/surface-form-projection.test.mjs', 'Test M6-3 surface-form projection and search', [
        'scripts/batch/historical-canonical.mjs',
        'scripts/build/query.mjs',
        'scripts/build/sqlite-schema.mjs',
        'scripts/inflection/surface-form-projection.mjs',
        'scripts/validate/canonical-context.mjs',
        'scripts/validate/canonical-jsonl.mjs',
        'scripts/validate/dataset-integrity.mjs',
        'scripts/validate/semantic-audit.mjs',
        'scripts/validate/surface-form-projection.mjs',
        'src/domain/projection.js',
      ]),
    ],
  },

  artifacts: {
    label: 'Generated-artifact and clean-checkout enforcement',
    checks: [
      {
        ...testCheck('tests/artifact-policy.test.mjs', 'Test artifact policy'),
        schedule: 'affected',
        paths: [
          'scripts/validate/artifact-policy.mjs',
          'config/artifact-policy.json',
          'tests/artifact-policy.test.mjs',
        ],
        deepInputs: [
          'data/validation/canonical-semantic-decision-source.json',
          'data/validation/canonical-semantic-decision-source.shards/',
        ],
      },
      affectedTestCheck('tests/pages-artifact.test.mjs', 'Test Pages artifact publication boundary', [
        'scripts/validate/pages-artifact.mjs',
        'scripts/validate/product-output-contract.mjs',
      ]),
      affectedTestCheck('tests/validate-package.test.mjs', 'Test package validation', [
        'scripts/build/release-info.mjs',
        'scripts/build/sqlite-schema.mjs',
        'scripts/build/stage-release-candidate.mjs',
        'scripts/validate-package.mjs',
        'src/runtime/dictionary-contract.js',
      ]),
      commandCheck('Enforce generated-artifact policy and clean checkout', [
        'scripts/validate/artifact-policy.mjs',
        '--clean',
      ]),
    ],
  },

  deep: {
    label: 'Selective implementation regressions and full-data reproducibility',
    checks: [
      affectedTestCheck('scripts/ci/relation-merge-check.test.mjs', 'Test integration Relation change detection', [
        '.github/workflows/ci.yml',
        'scripts/ci/changed-files.mjs',
        'scripts/ci/relation-merge-check.mjs',
      ]),
      affectedTestCheck(
        'scripts/ci/changed-files.test.mjs',
        'Test exact PR changed-path selection and integration validation range',
        [
          '.github/workflows/ci.yml',
          'scripts/ci/changed-files.mjs',
          'scripts/ci/deep-gate.mjs',
          'scripts/ci/registry.mjs',
          'scripts/ci/run-category.mjs',
        ],
      ),
      affectedTestCheck('scripts/ci/data-pr-check.test.mjs', 'Test pure data PR path scope check', [
        '.github/workflows/ci.yml',
        'scripts/ci/changed-files.mjs',
        'scripts/ci/data-pr-check.mjs',
        'scripts/relation/candidate-contract.mjs',
      ]),
      {
        ...globalCanonicalAuditCheck(),
        schedule: 'affected',
        paths: [
          'scripts/ci/global-canonical-audit.mjs',
          'scripts/validate/canonical-context.mjs',
          'scripts/validate/canonical-jsonl.mjs',
          'scripts/validate/dataset-integrity.mjs',
          'scripts/validate/lexical-quality.mjs',
          'scripts/validate/semantic-audit.mjs',
          'scripts/validate/surface-form-projection.mjs',
          'schema/canonical-record.schema.json',
        ],
        deepInputs: [
          'data/canonical/',
          'data/validation/canonical-semantic-decision-source.json',
          'data/validation/canonical-semantic-decision-source.shards/',
        ],
      },
      {
        ...inProcessCheck('Run canonical data projection reproducibility audit', 'deep-data-projection-reproducibility'),
        schedule: 'affected',
        paths: [
          'scripts/normalize',
          'scripts/build/record-meanings.mjs',
          'scripts/validate/canonical-context.mjs',
          'scripts/validate/canonical-jsonl.mjs',
        ],
        deepInputs: ['data/canonical/'],
      },
    ],
  },
});

/**
 * Register one check with the shared execution policy.
 * New checks default to Deep so they cannot silently increase per-PR work.
 */
export function registerCheck(check, {
  owner,
  tier = 'deep',
  schedule = 'always',
  paths = [],
  deepInputs = check?.deepInputs ?? [],
  protectedContract = check?.label,
} = {}) {
  if (!check || typeof check !== 'object' || typeof check.command !== 'function') {
    throw new TypeError('A CI check must define a command function.');
  }
  if (typeof check.label !== 'string' || check.label.trim().length === 0) {
    throw new TypeError('A CI check must define a non-empty label.');
  }
  if (typeof owner !== 'string' || owner.trim().length === 0) {
    throw new TypeError('A CI check must define its domain owner.');
  }
  if (!CI_EXECUTION_TIERS.includes(tier)) {
    throw new TypeError(`Unknown CI execution tier: ${tier}`);
  }
  if (!CI_CHECK_SCHEDULES.includes(schedule)) {
    throw new TypeError(`Unknown CI check schedule: ${schedule}`);
  }
  if (!Array.isArray(paths)) {
    throw new TypeError('CI check paths must be an array.');
  }
  const uniquePaths = [...new Set(paths)];
  if (uniquePaths.some((pathValue) => (
    typeof pathValue !== 'string'
    || pathValue.length === 0
    || pathValue.startsWith('/')
    || pathValue.includes('\\')
    || pathValue.split('/').some((part) => part === '' || part === '.' || part === '..')
  ))) {
    throw new TypeError('CI check paths must be normalized repository-relative paths.');
  }
  if (uniquePaths.length !== paths.length) {
    throw new TypeError('CI check paths must not contain duplicates.');
  }
  if (!Array.isArray(deepInputs)) {
    throw new TypeError('CI check Deep input paths must be an array.');
  }
  const uniqueDeepInputs = [...new Set(deepInputs)];
  if (uniqueDeepInputs.some((pathValue) => (
    typeof pathValue !== 'string'
    || pathValue.length === 0
    || pathValue.startsWith('/')
    || pathValue.includes('\\')
    || (pathValue.endsWith('/') ? pathValue.slice(0, -1) : pathValue)
      .split('/').some((part) => part === '' || part === '.' || part === '..')
  ))) {
    throw new TypeError('CI check Deep inputs must be normalized repository-relative paths or directory prefixes.');
  }
  if (uniqueDeepInputs.length !== deepInputs.length) {
    throw new TypeError('CI check Deep inputs must not contain duplicates.');
  }
  if (tier !== 'deep' && uniqueDeepInputs.length > 0) {
    throw new TypeError('Only Deep CI checks may declare Deep input paths.');
  }
  if (schedule === 'affected' && uniquePaths.length === 0) {
    throw new TypeError('Affected CI checks must declare at least one dependency path.');
  }
  if (schedule !== 'affected' && uniquePaths.length > 0) {
    throw new TypeError('Only affected CI checks may declare dependency paths.');
  }
  if (typeof protectedContract !== 'string' || protectedContract.trim().length === 0) {
    throw new TypeError('A CI check must name the contract it protects.');
  }

  return Object.freeze({
    ...check,
    owner: owner.trim(),
    tier,
    schedule,
    paths: Object.freeze(uniquePaths),
    deepInputs: Object.freeze(uniqueDeepInputs),
    protectedContract: protectedContract.trim(),
    registration: 'explicit',
  });
}

export function registerCategory(owner, category, {
  legacyIdentities = LEGACY_CHECK_IDENTITIES,
  legacyTiers = LEGACY_CHECK_TIERS,
} = {}) {
  const knownLegacyLabels = legacyIdentities[owner] ?? [];
  const legacyTierByLabel = legacyTiers[owner] ?? {};
  const labels = category.checks.map((check) => check.label);
  const labelSet = new Set(labels);
  if (labelSet.size !== labels.length) {
    throw new TypeError(`CI scope ${owner} contains duplicate check labels.`);
  }
  if (!Array.isArray(knownLegacyLabels) || new Set(knownLegacyLabels).size !== knownLegacyLabels.length) {
    throw new TypeError(`CI scope ${owner} has an invalid legacy identity inventory.`);
  }
  const knownLegacyLabelSet = new Set(knownLegacyLabels);
  const staleIdentities = knownLegacyLabels.filter((label) => !labelSet.has(label));
  const staleTierEntries = Object.keys(legacyTierByLabel).filter((label) => !labelSet.has(label));
  const unboundTierEntries = Object.keys(legacyTierByLabel).filter((label) => !knownLegacyLabelSet.has(label));
  if (
    staleIdentities.length > 0
    || staleTierEntries.length > 0
    || unboundTierEntries.length > 0
  ) {
    throw new TypeError(
      `CI scope ${owner} has stale legacy registrations: ${[
        ...staleIdentities,
        ...staleTierEntries,
        ...unboundTierEntries,
      ].join(', ')}`,
    );
  }
  return Object.freeze({
    ...category,
    owner,
    checks: Object.freeze(category.checks.map((check) => {
      const isKnownLegacyCheck = knownLegacyLabelSet.has(check.label);
      const legacyTier = legacyTierByLabel[check.label];
      if (isKnownLegacyCheck && legacyTier === undefined && check.tier === undefined) {
        throw new TypeError(
          `Known legacy CI check ${owner}/${check.label} has no tier mapping or explicit migration tier.`,
        );
      }
      if (legacyTier !== undefined && check.tier !== undefined && check.tier !== legacyTier) {
        throw new TypeError(
          `CI check ${owner}/${check.label} must remove its legacy tier mapping before an explicit tier migration.`,
        );
      }
      const tier = legacyTier ?? check.tier ?? 'deep';
      const registered = registerCheck(check, {
        owner,
        tier,
        schedule: check.schedule ?? 'always',
        paths: check.paths ?? [],
        deepInputs: check.deepInputs ?? [],
        protectedContract: check.protectedContract ?? check.label,
      });
      return Object.freeze({
        ...registered,
        registration: legacyTier !== undefined ? 'legacy-policy' : 'explicit',
      });
    })),
  });
}

export const CI_CATEGORIES = Object.freeze(Object.fromEntries(
  Object.entries(RAW_CI_CATEGORIES).map(([owner, category]) => [
    owner,
    registerCategory(owner, category),
  ]),
));

const staleLegacyOwners = [...new Set([
  ...Object.keys(LEGACY_CHECK_IDENTITIES),
  ...Object.keys(LEGACY_CHECK_TIERS),
])].filter((owner) => !Object.hasOwn(RAW_CI_CATEGORIES, owner));
if (staleLegacyOwners.length > 0) {
  throw new TypeError(`Legacy CI tier map has stale scopes: ${staleLegacyOwners.join(', ')}`);
}

export function collectCheckRegistrations() {
  return CI_ALL_CATEGORY_ORDER.flatMap((owner) => (
    CI_CATEGORIES[owner].checks.map((check) => ({
      owner: check.owner,
      tier: check.tier,
      schedule: check.schedule,
      paths: check.paths,
      deepInputs: check.deepInputs,
      protectedContract: check.protectedContract,
      registration: check.registration,
      check: check.label,
    }))
  ));
}
