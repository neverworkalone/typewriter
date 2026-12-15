import { execFileSync } from 'node:child_process';
import { appendFileSync, existsSync } from 'node:fs';
import process from 'node:process';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

import {
  CI_CATEGORIES,
  CI_ALL_CATEGORY_ORDER,
  REPOSITORY_DIRECTORY,
} from './registry.mjs';
import { validateCanonicalRecord } from '../validate/canonical-jsonl.mjs';
import { relationAmendmentErrors } from '../relation/relation-amendments.mjs';
import { relationCorrectionErrors } from '../relation/relation-corrections.mjs';
import KNOWN_NON_DEEP_PATHS from './deep-gate-known-non-deep-paths.json' with { type: 'json' };
import NORMAL_COVERAGE from './deep-gate-coverage.json' with { type: 'json' };
import NORMAL_COVERAGE_RETIREMENTS from './deep-gate-coverage-retirements.json' with { type: 'json' };
import { GIT_MAX_BUFFER } from './git-limits.mjs';

const SCRIPT_PATH = fileURLToPath(import.meta.url);

// Production inventories already exceed Node's 1 MiB default. Allow room for
// complete inventories/authority files and multi-file canonical patches while
// keeping each subprocess output bounded. Exceeding this limit still fails closed.

class SafeDiagnosticError extends Error {}

function failureDetail(error, stage) {
  // Only diagnostics constructed here from allowlisted metadata are public.
  // Parser/schema/packet validators may quote input in arbitrary error messages.
  return `${stage}: ${error instanceof SafeDiagnosticError ? error.message : 'validation-failed'}`;
}

function validateWithDiagnostic(validate, pathValue, kind) {
  try {
    return validate();
  } catch {
    throw new SafeDiagnosticError(`${pathValue}: ${kind}`);
  }
}

function readGit(args, runGit) {
  try {
    return runGit(args);
  } catch (error) {
    // execFileSync's message may include arbitrary stdout/stderr. Report only
    // command and process metadata, never the failed file's contents.
    const metadata = [];
    if (['ENOBUFS', 'ENOENT', 'EACCES', 'EPERM', 'EIO', 'EINVAL', 'E2BIG', 'ENOMEM'].includes(error?.code)) metadata.push(`code=${error.code}`);
    for (const key of ['errno', 'status']) {
      if (Number.isSafeInteger(error?.[key])) metadata.push(`${key}=${error[key]}`);
    }
    if (['SIGTERM', 'SIGKILL', 'SIGABRT', 'SIGSEGV', 'SIGINT'].includes(error?.signal)) metadata.push(`signal=${error.signal}`);
    throw new SafeDiagnosticError(`git-command-failed: git ${args.map((arg) => JSON.stringify(arg)).join(' ')} failed (${metadata.join(', ') || 'process-failure'}; maxBuffer=${GIT_MAX_BUFFER})`);
  }
}

// These paths affect the classifier or the mechanism that selects checks. The
// only safe response is the complete current-system Deep suite.
const FULL_DEEP_PATHS = Object.freeze([
  '.github/workflows/',
  'scripts/ci/changed-files.mjs',
  'scripts/ci/data-pr-check.mjs',
  'scripts/ci/deep-gate.mjs',
  'scripts/ci/registry.mjs',
  'scripts/ci/legacy-check-identities.json',
  'scripts/ci/legacy-check-tiers.json',
  'scripts/ci/run-category.mjs',
  'scripts/ci/sqlite-build-ledger.mjs',
  'scripts/ci/sqlite-schema-change.mjs',
  'scripts/ci/schema-build-gate.mjs',
  'scripts/ci/sqlite-schema-change.test.mjs',
  'package.json',
  'pnpm-lock.yaml',
]);

const KNOWN_NON_DEEP_ROOT_PATHS = Object.freeze([
  'README.md',
  'REVIEW.md',
  'AGENTS.md',
  'tools/warroom/run-tests.mjs',
  'tools/warroom/requirements.txt',
  'war',
  'dashboard',
  'popup.html',
  'options.html',
  'tab.html',
  'vite.config.js',
  'vite.web.config.js',
  'pack.py',
  'pack.sh',
]);

// Isolated War Room runtime/tests are not product Deep dependencies. The
// workflow's stricter whole-diff classifier decides whether to skip Normal;
// knowing a path is non-Deep never grants a Normal exemption on its own.
const KNOWN_NON_DEEP_PREFIXES = Object.freeze([
  'tools/warroom/prompts/',
  'tools/warroom/warroom/',
  'tools/warroom/tests/',
]);

if (KNOWN_NON_DEEP_PATHS.version !== 1 || !Array.isArray(KNOWN_NON_DEEP_PATHS.paths)) {
  throw new TypeError('Deep Gate known non-Deep path contract has an unsupported shape.');
}

const knownNonDeepPaths = [
  ...KNOWN_NON_DEEP_PATHS.paths,
  ...KNOWN_NON_DEEP_ROOT_PATHS,
];
if (new Set(knownNonDeepPaths).size !== knownNonDeepPaths.length) {
  throw new TypeError('Deep Gate known non-Deep path contract contains duplicates.');
}
if (knownNonDeepPaths.some((knownPath) => !validRepositoryPath(knownPath))) {
  throw new TypeError('Deep Gate known non-Deep paths must be normalized repository-relative files.');
}
const KNOWN_NON_DEEP_PATH_SET = new Set(knownNonDeepPaths);
const NORMAL_COVERAGE_PATH = 'scripts/ci/deep-gate-coverage.json';

// This exact-file manifest retains its historical `normal_tests` key, but
// tests may now be always-on Normal checks or source-bound affected Deep checks.
// Deep bindings must name the changed implementation path, not only the test.
export function validateNormalCoverage(manifest = NORMAL_COVERAGE, {
  categories = CI_CATEGORIES,
  repositoryDirectory = REPOSITORY_DIRECTORY,
  retirements = NORMAL_COVERAGE_RETIREMENTS,
} = {}) {
  if (manifest?.version !== 1 || !Array.isArray(manifest.bindings)) {
    throw new TypeError('Regression coverage registry has an unsupported shape.');
  }
  if (retirements?.version !== 1 || !Array.isArray(retirements.retirements)) {
    throw new TypeError('Normal coverage retirement registry has an unsupported shape.');
  }
  const retired = new Map();
  for (const retirement of retirements.retirements) {
    const tests = retirement?.normal_tests;
    if (
      !validRepositoryPath(retirement?.path)
      || typeof retirement?.reason !== 'string' || !retirement.reason.trim()
      || !Array.isArray(tests) || tests.length === 0
      || tests.some((test) => typeof test !== 'string' || !new RegExp('^(?:tests|scripts)/.+[.]test[.]mjs$', 'u').test(test))
      || new Set(tests).size !== tests.length
      || retired.has(retirement.path)
      || existsSync(path.join(repositoryDirectory, retirement.path))
    ) {
      throw new TypeError('Invalid or reintroduced regression coverage retirement: ' + JSON.stringify(retirement));
    }
    retired.set(retirement.path, retirement);
  }
  const bindings = new Map();
  for (const binding of manifest.bindings) {
    const tests = binding?.normal_tests;
    if (
      !validRepositoryPath(binding?.path)
      || typeof binding?.protected_contract !== 'string'
      || !binding.protected_contract.trim()
      || !Array.isArray(tests) || tests.length === 0
      || tests.some((test) => typeof test !== 'string' || !new RegExp('^(?:tests|scripts)/.+[.]test[.]mjs$', 'u').test(test))
      || new Set(tests).size !== tests.length
      || bindings.has(binding.path)
      || FULL_DEEP_PATHS.some((rule) => matchesPath(binding.path, rule))
      || binding.path === NORMAL_COVERAGE_PATH
    ) {
      throw new TypeError('Unsafe or duplicate regression coverage binding: ' + JSON.stringify(binding));
    }
    const retirement = retired.get(binding.path);
    if (retirement) {
      if (JSON.stringify(retirement.normal_tests) !== JSON.stringify(tests)) {
        throw new TypeError('Regression coverage retirement does not match its append-only binding: ' + binding.path);
      }
    } else {
      for (const test of tests) {
        const covered = Object.values(categories).some((category) => category.checks.some((check) => (
          (check.testFiles ?? []).includes(test)
          && (
            (check.tier === 'normal' && check.schedule === 'always')
            || (
              check.tier === 'deep'
              && check.schedule === 'affected'
              && deepPathMatches(binding.path, check)
            )
          )
        )));
      if (!covered) throw new TypeError('Coverage test is neither always-on in Normal CI nor registered for its affected Deep path: ' + test);
      }
    }
    bindings.set(binding.path, binding);
  }
  for (const [pathValue, retirement] of retired) {
    const binding = bindings.get(pathValue);
    if (!binding || JSON.stringify(binding.normal_tests) !== JSON.stringify(retirement.normal_tests)) {
      throw new TypeError('Retired Normal coverage binding is missing or changed: ' + pathValue);
    }
  }
  return bindings;
}

// Extend coverage without silently narrowing a previous accepted mapping.
// Replacing/removing a binding is a genuine CI contract change and falls
// back to the full Deep gate. A test can be added or replaced only in a new
// explicitly registered binding for a new path.
export function validateAdditiveNormalCoverage(previous, next, options) {
  const before = validateNormalCoverage(previous, options);
  const after = validateNormalCoverage(next, options);
  for (const [pathValue, binding] of before) {
    if (JSON.stringify(after.get(pathValue)) !== JSON.stringify(binding)) {
      throw new Error('Normal coverage change removes or alters existing protection: ' + pathValue);
    }
  }
  return after;
}
const RELATION_BACKFILL_PATH = /^data\/relation-backfill\/(R\d{6})\.json$/u;

function matchesPath(pathValue, rule) {
  return rule.endsWith('/') || rule.endsWith('-')
    ? pathValue.startsWith(rule)
    : pathValue === rule;
}

function registeredTestTiers() {
  const tiersByFile = new Map();
  for (const categoryName of CI_ALL_CATEGORY_ORDER) {
    for (const check of CI_CATEGORIES[categoryName].checks) {
      const files = new Set(check.testFiles ?? []);
      let command;
      try {
        command = check.command({});
      } catch {
        command = undefined;
      }
      for (const argument of command?.args ?? []) {
        if (
          typeof argument === 'string'
          && /^(?:tests|scripts)\/.+\.test\.(?:mjs|js)$/u.test(argument)
        ) files.add(argument);
      }
      for (const file of files) {
        const tiers = tiersByFile.get(file) ?? new Set();
        tiers.add(check.tier);
        tiersByFile.set(file, tiers);
      }
    }
  }
  return tiersByFile;
}

function registeredDeepChecks() {
  return CI_ALL_CATEGORY_ORDER.flatMap((categoryName) => (
    CI_CATEGORIES[categoryName].checks
  )).filter((check) => check.tier === 'deep');
}

function checkId(check) {
  return `${check.owner}/${check.label}`;
}

function deepCheckMap(deepChecks) {
  for (const check of deepChecks) {
    if (check.schedule !== 'affected' || !Array.isArray(check.paths) || check.paths.length === 0) {
      throw new TypeError(`Deep check ${checkId(check)} must register affected contract paths.`);
    }
  }
  return deepChecks;
}

function normalDataKind(pathValue) {
  if (/^data\/canonical\/.+\.jsonl$/u.test(pathValue)) return 'canonical-jsonl';
  if (RELATION_BACKFILL_PATH.test(pathValue)) return 'relation-backfill';
  if (
    pathValue === 'data/validation/canonical-semantic-decision-source.json'
    || /^data\/validation\/canonical-semantic-decision-source\.shards\/[^/]+\.json$/u.test(pathValue)
    || pathValue === 'data/validation/canonical-semantic-correction-manifest.json'
    || pathValue === 'data/validation/canonical-semantic-boundary-decisions.json'
    || pathValue === 'data/validation/canonical-non-batch-baseline.json'
    || /^data\/validation\/issue-\d+-.+-report\.json$/u.test(pathValue)
  ) return 'json';
  if (/^data\/inventory\/[^/]+\.(?:json|jsonl)$/u.test(pathValue)) {
    return pathValue.endsWith('.jsonl') ? 'jsonl' : 'json';
  }
  return undefined;
}

function decodeUtf8(bytes, label) {
  const decoder = new TextDecoder('utf-8', { fatal: true });
  try {
    return decoder.decode(bytes);
  } catch (error) {
    throw new SafeDiagnosticError(`${label}: invalid UTF-8`);
  }
}

function parseJsonlRecords(text, filePath) {
  const rows = text.split('\n');
  if (rows.at(-1) === '') rows.pop();
  if (rows.length === 0 || rows.some((row) => row.trim().length === 0)) {
    throw new SafeDiagnosticError(`${filePath}: jsonl-empty-or-blank-row`);
  }
  return rows.map((row, index) => {
    let value;
    try {
      value = JSON.parse(row);
    } catch (error) {
      throw new SafeDiagnosticError(`${filePath}:${index + 1}: invalid JSON`);
    }
    if (value === null || typeof value !== 'object' || Array.isArray(value)) {
      throw new SafeDiagnosticError(`${filePath}:${index + 1}: jsonl-row-not-object`);
    }
    return value;
  });
}

function validateCanonicalPatch(pathValue, baseSha, headSha, runGit) {
  const patch = decodeUtf8(runGit([
    'diff', '--no-ext-diff', '--no-color', '--no-renames', '--unified=0',
    `${baseSha}...${headSha}`, '--', pathValue,
  ]), pathValue);
  let changedRowCount = 0;
  for (const line of patch.split('\n')) {
    if (!line.startsWith('+') && !line.startsWith('-')) continue;
    if (line.startsWith('+++') || line.startsWith('---')) continue;
    const jsonLine = line.slice(1);
    let record;
    try {
      record = JSON.parse(jsonLine);
    } catch (error) {
      throw new SafeDiagnosticError(`${pathValue}: changed canonical row is invalid JSON`);
    }
    validateWithDiagnostic(() => validateCanonicalRecord(record, pathValue, 1), pathValue, 'canonical-record-validation-failed');
    changedRowCount += 1;
  }
  if (changedRowCount === 0) throw new SafeDiagnosticError(`${pathValue}: canonical-patch-no-changed-records`);
}

function readFileAtRevision(pathValue, baseSha, headSha, runGit) {
  let bytes;
  try {
    bytes = runGit(['show', `${headSha}:${pathValue}`]);
  } catch (headError) {
    let deletedAtHead = false;
    try {
      const deletedPaths = runGit([
        'diff', '--no-ext-diff', '--no-color', '--no-renames', '--diff-filter=D',
        '--name-only', '-z', `${baseSha}...${headSha}`, '--', pathValue,
      ]);
      deletedAtHead = Buffer.from(deletedPaths).toString('utf8').split('\0').includes(pathValue);
    } catch (diffError) {
      throw new SafeDiagnosticError(`${pathValue}: deletion-check: ${failureDetail(diffError, 'git-read')}`);
    }
    if (!deletedAtHead) {
      throw new SafeDiagnosticError(`${pathValue}: HEAD-read: ${failureDetail(headError, 'git-read')}`);
    }
    bytes = runGit(['show', `${baseSha}:${pathValue}`]);
  }
  return decodeUtf8(bytes, pathValue);
}

function validateRoutineDataFile(pathValue, kind, baseSha, headSha, runGit) {
  if (kind === 'canonical-jsonl') {
    validateCanonicalPatch(pathValue, baseSha, headSha, runGit);
    return;
  }

  const text = readFileAtRevision(pathValue, baseSha, headSha, runGit);
  if (kind === 'jsonl') {
    // Keep the changed-file gate strict even if another consumer tolerates blank lines.
    parseJsonlRecords(text, pathValue);
    return;
  }

  let value;
  try {
    value = JSON.parse(text);
  } catch (error) {
    throw new SafeDiagnosticError(`${pathValue}: invalid JSON`);
  }
  if (kind === 'relation-backfill') {
    const [, packetId] = pathValue.match(RELATION_BACKFILL_PATH) ?? [];
    if (value?.packet_id !== packetId) throw new SafeDiagnosticError(`${pathValue}: relation-packet-id-mismatch`);
    const errors = validateWithDiagnostic(() => [
      ...relationAmendmentErrors(value, pathValue),
      ...relationCorrectionErrors(value, pathValue),
    ], pathValue, 'relation-packet-validation-failed');
    if (errors.length > 0) throw new SafeDiagnosticError(`${pathValue}: relation-packet-validation-failed`);
    if (!Array.isArray(value.relation_amendments) && !Array.isArray(value.relation_corrections)) {
      throw new SafeDiagnosticError(`${pathValue}: relation-packet-contract-missing`);
    }
  }
}

function deepPathMatches(changedPath, check) {
  return check.paths.some((dependencyPath) => (
    changedPath === dependencyPath
    || (dependencyPath.endsWith('-')
      ? changedPath.startsWith(dependencyPath)
      : changedPath.startsWith(`${dependencyPath}/`))
  ));
}

export function classifyDeepGatePaths(changedPaths, {
  testTiers = registeredTestTiers(),
  deepChecks = deepCheckMap(registeredDeepChecks()),
  validatedDataPaths = new Set(),
  coverage = validateNormalCoverage(),
  coverageChangeValidated = false,
} = {}) {
  if (!Array.isArray(changedPaths) || changedPaths.length === 0) {
    return { runDeep: true, deepMode: 'full', reason: 'missing-or-empty-path-evidence', changeClass: 'unclassifiable' };
  }
  if (changedPaths.some((changedPath) => !validRepositoryPath(changedPath))) {
    return { runDeep: true, deepMode: 'full', reason: 'unclassifiable-path-evidence', changeClass: 'unclassifiable' };
  }

  const selectedDeepChecks = new Set();
  const matchedTriggers = [];
  const normalDataPaths = [];
  const knownNonDeepPaths = [];

  for (const changedPath of changedPaths) {
    if (FULL_DEEP_PATHS.some((rule) => matchesPath(changedPath, rule))) {
      return {
        runDeep: true,
        deepMode: 'full',
        reason: 'classifier-or-ci-contract-path',
        changeClass: 'ci-contract',
        path: changedPath,
        selectedDeepChecks: deepChecks.map(checkId),
        matchedTriggers: [{ path: changedPath, checks: deepChecks.map(checkId) }],
      };
    }

    const pathChecks = deepChecks.filter((check) => deepPathMatches(changedPath, check));
    if (pathChecks.length > 0) {
      const checkIds = pathChecks.map(checkId);
      for (const id of checkIds) selectedDeepChecks.add(id);
      matchedTriggers.push({ path: changedPath, checks: checkIds });
      continue;
    }

    if (/\.test\.(?:mjs|js)$/u.test(changedPath)) {
      const tiers = testTiers.get(changedPath);
      if (!tiers || tiers.has('deep')) {
        return {
          runDeep: true,
          deepMode: 'full',
          reason: 'unregistered-or-unmapped-deep-test',
          changeClass: 'unclassifiable',
          path: changedPath,
          selectedDeepChecks: deepChecks.map(checkId),
        };
      }
      knownNonDeepPaths.push(changedPath);
      continue;
    }

    const dataKind = normalDataKind(changedPath);
    if (dataKind) {
      if (!validatedDataPaths.has(changedPath)) {
        return {
          runDeep: true,
          deepMode: 'full',
          reason: 'routine-data-shape-unverified',
          changeClass: 'unclassifiable',
          path: changedPath,
          selectedDeepChecks: deepChecks.map(checkId),
        };
      }
      normalDataPaths.push(changedPath);
      continue;
    }

    if (changedPath === NORMAL_COVERAGE_PATH && !coverageChangeValidated) {
      return { runDeep: true, deepMode: 'full', reason: 'unvalidated-normal-coverage-change', changeClass: 'ci-contract', path: changedPath };
    }
    if (
      changedPath.startsWith('docs/')
      || KNOWN_NON_DEEP_PREFIXES.some((prefix) => changedPath.startsWith(prefix))
      || KNOWN_NON_DEEP_PATH_SET.has(changedPath)
      || coverage.has(changedPath)
      || (changedPath === NORMAL_COVERAGE_PATH && coverageChangeValidated)
    ) {
      knownNonDeepPaths.push(changedPath);
      continue;
    }

    return {
      runDeep: true,
      deepMode: 'full',
      reason: 'unclassified-path',
      changeClass: 'unclassifiable',
      path: changedPath,
      selectedDeepChecks: deepChecks.map(checkId),
    };
  }

  if (selectedDeepChecks.size > 0) {
    const selected = [...selectedDeepChecks].sort();
    return {
      runDeep: true,
      deepMode: 'selective',
      reason: 'registered-deep-contract-dependency',
      changeClass: normalDataPaths.length > 0 || knownNonDeepPaths.length > 0
        ? 'mixed-normal-and-deep-contract'
        : 'deep-contract',
      selectedDeepChecks: selected,
      matchedTriggers,
      normalDataPaths,
      knownNonDeepPaths,
    };
  }

  return {
    runDeep: false,
    deepMode: 'none',
    reason: normalDataPaths.length > 0 ? 'validated-routine-data' : 'known-non-deep-paths-only',
    changeClass: normalDataPaths.length > 0 ? 'routine-data' : 'non-deep',
    selectedDeepChecks: [],
    matchedTriggers: [],
    normalDataPaths,
    knownNonDeepPaths,
  };
}

export function classifyDeepGateDiff(baseSha, headSha, {
  cwd = REPOSITORY_DIRECTORY,
  runGit: executeGit = (args) => execFileSync('git', args, {
    cwd,
    encoding: 'buffer',
    maxBuffer: GIT_MAX_BUFFER,
    stdio: ['ignore', 'pipe', 'pipe'],
  }),
} = {}) {
  const runGit = (args) => readGit(args, executeGit);
  if (typeof baseSha !== 'string' || !baseSha || typeof headSha !== 'string' || !headSha) {
    return { runDeep: true, deepMode: 'full', reason: 'missing-revision-evidence', changeClass: 'unclassifiable' };
  }
  try {
    const result = runGit(['diff', '--no-renames', '--name-only', '-z', `${baseSha}...${headSha}`]);
    const changedPaths = Buffer.from(result).toString('utf8').split('\0').filter(Boolean);
    const validatedDataPaths = new Set();
    let coverageChangeValidated = false;
    let coverage = validateNormalCoverage();
    if (changedPaths.includes(NORMAL_COVERAGE_PATH)) {
      try {
        const base = decodeUtf8(runGit(['show', baseSha + ':' + NORMAL_COVERAGE_PATH]), NORMAL_COVERAGE_PATH);
        const head = decodeUtf8(runGit(['show', headSha + ':' + NORMAL_COVERAGE_PATH]), NORMAL_COVERAGE_PATH);
        coverage = validateWithDiagnostic(
          () => validateAdditiveNormalCoverage(JSON.parse(base), JSON.parse(head)),
          NORMAL_COVERAGE_PATH,
          'coverage-registration-validation-failed',
        );
        coverageChangeValidated = true;
      } catch (error) {
        return {
          runDeep: true,
          deepMode: 'full',
          reason: 'normal-coverage-registration-unverified',
          changeClass: 'ci-contract',
          path: NORMAL_COVERAGE_PATH,
          detail: failureDetail(error, 'normal-coverage-validation'),
          changedPaths,
          selectedDeepChecks: deepCheckMap(registeredDeepChecks()).map(checkId),
        };
      }
    }
    for (const changedPath of changedPaths) {
      const kind = normalDataKind(changedPath);
      if (!kind) continue;
      try {
        validateRoutineDataFile(changedPath, kind, baseSha, headSha, runGit);
      } catch (error) {
        return {
          runDeep: true,
          deepMode: 'full',
          reason: 'routine-data-validation-failed',
          changeClass: 'unclassifiable',
          path: changedPath,
          detail: failureDetail(error, 'routine-data-validation'),
          changedPaths,
          selectedDeepChecks: deepCheckMap(registeredDeepChecks()).map(checkId),
        };
      }
      validatedDataPaths.add(changedPath);
    }
    return {
      ...classifyDeepGatePaths(changedPaths, { validatedDataPaths, coverage, coverageChangeValidated }),
      changedPaths,
    };
  } catch (error) {
    return { runDeep: true, deepMode: 'full', reason: 'diff-command-failed', changeClass: 'unclassifiable', detail: failureDetail(error, 'diff-classification') };
  }
}

// Full Deep is a scheduled/manual audit, never a PR merge gate. Preserve the
// raw classifier's diagnostic (including unverified or unclassified paths), but
// run Normal on PRs and retain only genuinely affected Deep checks in mixed diffs.
export function routePrDeepGate(classification, { deepChecks = deepCheckMap(registeredDeepChecks()) } = {}) {
  if (classification.deepMode !== 'full') return classification;

  const changedPaths = classification.changedPaths ?? (classification.path ? [classification.path] : []);
  const selected = new Set();
  const matchedTriggers = [];
  for (const changedPath of changedPaths) {
    if (!validRepositoryPath(changedPath)) continue;
    const checks = deepChecks.filter((check) => deepPathMatches(changedPath, check)).map(checkId);
    if (checks.length === 0) continue;
    for (const id of checks) selected.add(id);
    matchedTriggers.push({ path: changedPath, checks });
  }
  const selectedDeepChecks = [...selected].sort();
  return {
    ...classification,
    runDeep: selectedDeepChecks.length > 0,
    deepMode: selectedDeepChecks.length > 0 ? 'selective' : 'none',
    reason: 'pr-normal-fallback',
    prFallbackReason: classification.reason,
    selectedDeepChecks,
    matchedTriggers,
  };
}

function main() {
  const [baseSha, headSha] = process.argv.slice(2);
  const result = routePrDeepGate(classifyDeepGateDiff(baseSha, headSha));
  const deepChecks = deepCheckMap(registeredDeepChecks());
  const selectedLabels = result.selectedDeepChecks ?? [];
  const selected = new Set(selectedLabels);
  const skippedLabels = deepChecks.map(checkId).filter((id) => !selected.has(id));
  const runLevel = process.env.TYPEWRITER_CI_RUN_LEVEL ?? 'normal';
  const baseGate = runLevel === 'none'
    ? 'ci:normal skipped (documentation-only)'
    : runLevel === 'warroom' && result.deepMode !== 'selective'
      ? 'ci:normal skipped (War Room-only; War Room Python tests required)'
      : 'ci:normal';
  const triggerEvidence = (result.matchedTriggers ?? []).length > 0
    ? result.matchedTriggers.map(({ path: changedPath, checks }) => (
      `\`${changedPath}\` -> ${checks.map((id) => `\`${id}\``).join(', ')}`
    )).join('; ')
    : result.path
      ? `\`${result.path}\` -> PR Normal fallback (${result.prFallbackReason ?? result.reason})`
      : `none (${result.reason})`;
  const output = [
    `run_deep=${result.runDeep}`,
    `deep_mode=${result.deepMode}`,
    `reason=${result.reason}`,
  ].join('\n') + '\n';
  if (process.env.GITHUB_OUTPUT) appendFileSync(process.env.GITHUB_OUTPUT, output, 'utf8');

  const summary = [
    '## PR CI change coverage',
    '',
    `- Path-selection base: \`${baseSha ?? 'missing'}\``,
    `- Path-selection head: \`${headSha ?? 'missing'}\``,
    `- Integration validation checkout: \`${process.env.TYPEWRITER_CI_VALIDATION_HEAD ?? 'current checkout'}\``,
    `- Change class: \`${result.changeClass ?? 'unclassifiable'}\``,
    `- Base PR gate: \`${baseGate}\``,
    `- Classification: \`${result.deepMode}\` (${result.reason})`,
    ...(result.prFallbackReason ? [`- Original classifier finding: ${result.prFallbackReason} (weekly Full Deep only; PR uses Normal/affected Deep)`] : []),
    ...(result.detail ? [`- Failure detail: ${result.detail}`] : []),
    `- Changed paths: ${(result.changedPaths ?? []).length > 0 ? result.changedPaths.map((value) => `\`${value}\``).join(', ') : 'unavailable'}`,
    `- Matched contract triggers: ${triggerEvidence}`,
    `- Deep checks selected (${selectedLabels.length}/${deepChecks.length}): ${selectedLabels.length > 0 ? selectedLabels.map((value) => `\`${value}\``).join(', ') : 'none'}`,
    `- Deep checks skipped: ${skippedLabels.length > 0 ? skippedLabels.map((value) => `\`${value}\``).join(', ') : 'none'}${skippedLabels.length > 0 ? ` (reason: no registered dependency matched this change; classifier: ${result.reason})` : ''}`,
    `- PR command: \`${result.deepMode === 'selective' ? 'ci:pr' : runLevel === 'warroom' ? 'node tools/warroom/run-tests.mjs' : runLevel === 'none' ? 'docs-only skip' : 'ci:normal'}\``,
  ].join('\n') + '\n';
  if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, summary, 'utf8');
  process.stdout.write(`${JSON.stringify({
    ...result,
    path_base_sha: baseSha ?? null,
    path_head_sha: headSha ?? null,
    validation_head_sha: process.env.TYPEWRITER_CI_VALIDATION_HEAD ?? null,
  })}\n`);
}

function validRepositoryPath(pathValue) {
  return typeof pathValue === 'string'
    && pathValue.length > 0
    && !pathValue.startsWith('/')
    && !pathValue.includes('\\')
    && !pathValue.split('/').some((part) => part === '' || part === '.' || part === '..');
}

if (path.resolve(process.argv[1] ?? '') === SCRIPT_PATH) main();
