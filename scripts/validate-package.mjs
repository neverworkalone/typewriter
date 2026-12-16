import { execFileSync } from 'node:child_process';
import {
  closeSync,
  existsSync,
  lstatSync,
  mkdtempSync,
  openSync,
  readFileSync,
  readSync,
  readdirSync,
  realpathSync,
  rmSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { parseAst } from 'vite';
import { isDeepStrictEqual } from 'node:util';
import { DatabaseSync } from 'node:sqlite';
import {
  buildSurfaceFormProjection,
  DEFAULT_SURFACE_FORM_EXCEPTION_MANIFEST,
  DEFAULT_SURFACE_FORM_REVIEW_MANIFEST,
  SURFACE_FORM_PROJECTION_VERSION,
} from './inflection/surface-form-projection.mjs';
import { DEFAULT_CANONICAL_DIRECTORY } from './validate/canonical-jsonl.mjs';
import {
  DICTIONARY_VERSION,
  BUILD_ONLY_TABLES_QUERY,
  LAYOUT_TABLES_QUERY,
  MEANING_INTEGRITY_QUERIES,
  layoutFromMetadata,
  layoutTableMismatches,
  SQLITE_SCHEMA_VERSION,
} from '../src/runtime/dictionary-contract.js';
import { readForeignKeyViolations, validatePackedStorage } from '../src/runtime/dictionary-validation.js';
import { createPackageReleaseInfo } from './build/release-info.mjs';

const FORBIDDEN_PACKAGE_PATHS = [
  /^(src|tests|node_modules|\.git)(\/|$)/,
  /(^|\/)(package\.json|package-lock\.json|pnpm-lock\.yaml|vite\.config\.js|pack\.sh|pack\.py)$/,
  /(^|\/)\.DS_Store$/,
  /(^|\/)favicon\.ico$/,
  /\.map$/,
];

const LEGAL_FILES = new Set([
  'Apache-2.0.txt',
  'THIRD-PARTY-NOTICES.txt',
]);

const EXPECTED_FILE_MODE = 0o644;

const REQUIRED_PRODUCT_FILES = Object.freeze([
  'dictionary.sqlite',
  'release-info.json',
  'logo.png',
  'runtime/dictionary-worker.mjs',
  'runtime/dictionary-background.mjs',
  'runtime/dictionary-host.js',
  'runtime/dictionary-build-info.js',
  'runtime/dictionary-contract.js',
  'runtime/dictionary-validation.js',
  'runtime/meaning-order.js',
  'runtime/packed-relations.js',
  'runtime/protocol.js',
  'runtime/query-adapter.js',
  'runtime/search-query.js',
  'runtime/sqlite-query.js',
  'runtime/vendor/sqlite3.mjs',
  'runtime/vendor/sqlite3.wasm',
  'Apache-2.0.txt',
  'THIRD-PARTY-NOTICES.txt',
]);

const EXPECTED_METADATA = Object.freeze({
  dictionary_version: DICTIONARY_VERSION,
  schema_version: SQLITE_SCHEMA_VERSION,
  normalization_version: '1',
  build_contract: `canonical-jsonl -> normalized-v1 -> sqlite-v${SQLITE_SCHEMA_VERSION}`,
  build_tool_version: '1',
  surface_form_projection_version: SURFACE_FORM_PROJECTION_VERSION,
});

const CODE_FILE_PATTERN = /\.(?:css|html|js|json|mjs)$/i;
const FULL_REVISION_PATTERN = /^[0-9a-f]{40}$/i;
const REMOTE_CODE_PATTERNS = [
  /(?:import|export)\s*(?:[^'"\n]+from\s*)?['"]https?:\/\//i,
  /(?:fetch|importScripts|sharedWorker|worker|new\s+URL)\s*\(\s*['"`]https?:\/\//i,
  /<(?:script|iframe|link)\b[^>]+(?:src|href)=["']https?:\/\//i,
  /url\(\s*["']?https?:\/\//i,
];

export function normalizeEntry(value) {
  return String(value).replaceAll('\\', '/').replace(/^\.\//, '');
}

function hasUnsafePath(value) {
  const normalized = normalizeEntry(value);
  return normalized.startsWith('/')
    || normalized.split('/').includes('..')
    || normalized.startsWith('-')
    || normalized.includes('\0');
}

function addManifestPath(paths, value) {
  if (typeof value === 'string' && value && !value.includes('*')) {
    paths.add(normalizeEntry(value));
  }
}

export function collectManifestFiles(manifest) {
  const files = new Set(['manifest.json']);

  Object.values(manifest.icons || {}).forEach((value) => addManifestPath(files, value));
  addManifestPath(files, manifest.options_page);
  addManifestPath(files, manifest.options_ui?.page);
  addManifestPath(files, manifest.action?.default_popup);
  addManifestPath(files, manifest.background?.service_worker);

  for (const contentScript of manifest.content_scripts || []) {
    for (const file of contentScript.js || []) addManifestPath(files, file);
    for (const file of contentScript.css || []) addManifestPath(files, file);
  }

  for (const ruleResource of manifest.declarative_net_request?.rule_resources || []) {
    addManifestPath(files, ruleResource.path);
  }

  for (const resourceGroup of manifest.web_accessible_resources || []) {
    for (const file of resourceGroup.resources || []) addManifestPath(files, file);
  }

  return files;
}

function listFiles(root, current = root) {
  const files = [];
  for (const entry of readdirSync(current, { withFileTypes: true })) {
    const absolutePath = path.join(current, entry.name);
    if (entry.isDirectory()) {
      files.push(...listFiles(root, absolutePath));
    } else if (entry.isFile() || entry.isSymbolicLink()) {
      files.push(normalizeEntry(path.relative(root, absolutePath)));
    }
  }
  return files;
}

function expectedMetadataForCanonical(
  canonicalDirectory,
  { requireSurfaceFormClassifications } = {},
) {
  if (!existsSync(canonicalDirectory)) {
    throw new Error(`Canonical directory is missing: ${canonicalDirectory}`);
  }
  const canonicalFiles = listFiles(canonicalDirectory)
    .filter((file) => file.endsWith('.jsonl'))
    .sort();
  if (canonicalFiles.length === 0) {
    throw new Error(`No canonical JSONL files found in ${canonicalDirectory}`);
  }

  const records = canonicalFiles.flatMap((file) => readFileSync(
    path.join(canonicalDirectory, file),
    'utf8',
  ).split(/\r?\n/u)
    .filter((line) => line.trim())
    .map((line) => JSON.parse(line)));
  const relationCount = records.reduce(
    (total, record) => total + (record.senses ?? []).reduce(
      (senseTotal, sense) => senseTotal + (sense.relations ?? []).length,
      0,
    ),
    0,
  );
  const requireExceptionTargets = path.resolve(canonicalDirectory)
    === path.resolve(DEFAULT_CANONICAL_DIRECTORY);
  const requireClassDispositions = requireSurfaceFormClassifications
    ?? requireExceptionTargets;
  const surfaceProjection = buildSurfaceFormProjection(records, {
    exceptionManifest: readJson(DEFAULT_SURFACE_FORM_EXCEPTION_MANIFEST),
    reviewManifest: requireClassDispositions
      ? readJson(DEFAULT_SURFACE_FORM_REVIEW_MANIFEST)
      : undefined,
    requireExceptionTargets,
    requireClassDispositions,
    requireCollisionReview: requireClassDispositions,
  });

  return {
    ...EXPECTED_METADATA,
    record_count: String(records.length),
    start_count: String(records.filter((record) => record.role === 'start').length),
    reference_only_count: String(records.filter((record) => record.role === 'reference-only').length),
    candidate_count: String(records.filter((record) => typeof record.candidate_id === 'string').length),
    search_form_count: String(records.reduce(
      (total, record) => total + (record.search_forms ?? []).length,
      0,
    )),
    sense_count: String(records.reduce(
      (total, record) => total + (record.senses ?? []).length,
      0,
    )),
    relation_count: String(relationCount),
    expression_count: String(records.filter((record) => record.record_type === 'expression').length),
    generated_surface_form_count: String(surfaceProjection.rows.length),
    surface_form_eligible_sense_count: String(surfaceProjection.coverage.eligible_sense_count),
    surface_form_exclusion_count: String(surfaceProjection.exclusions.length),
    generatedSurfaceForms: surfaceProjection.rows,
  };
}

function missingAndExtra(expected, actual) {
  const expectedSet = new Set(expected);
  const actualSet = new Set(actual);
  return {
    missing: [...expectedSet].filter((file) => !actualSet.has(file)).sort(),
    extra: [...actualSet].filter((file) => !expectedSet.has(file)).sort(),
  };
}

function packageForbiddenFiles(files) {
  return files
    .filter((file) => FORBIDDEN_PACKAGE_PATHS.some((pattern) => pattern.test(file)))
    .sort();
}

function readJson(filePath) {
  return JSON.parse(readFileSync(filePath, 'utf8'));
}

function collectBuildReferences(packageDir, actualFiles) {
  const references = new Set();
  const buildPathPattern = /(?:^|[/'"`])((?:assets|chunks|_locales)\/[A-Za-z0-9._/-]+)/g;
  for (const file of actualFiles) {
    if (!CODE_FILE_PATTERN.test(file)) continue;
    const source = readFileSync(path.join(packageDir, file), 'utf8');
    for (const match of source.matchAll(buildPathPattern)) {
      references.add(normalizeEntry(match[1]));
    }
  }
  return references;
}

function addBuildFiles(files, packageDir, actualFiles) {
  for (const file of collectBuildReferences(packageDir, actualFiles)) {
    files.add(file);
  }
}

function validateManifest(manifest) {
  const errors = [];
  if (manifest.manifest_version !== 3) {
    errors.push(`manifest_version must be 3, received ${JSON.stringify(manifest.manifest_version)}.`);
  }
  if (typeof manifest.version !== 'string' || !/^\d+\.\d+(?:\.\d+)?(?:[-+].*)?$/.test(manifest.version)) {
    errors.push(`Manifest version is invalid: ${JSON.stringify(manifest.version)}.`);
  }
  if (JSON.stringify(manifest.permissions) !== JSON.stringify(['storage'])) {
    errors.push('Product permissions must be exactly ["storage"].');
  }
  if (manifest.host_permissions !== undefined
    && (!Array.isArray(manifest.host_permissions) || manifest.host_permissions.length > 0)) {
    errors.push('Host permissions are not allowed in the product package.');
  }
  if (manifest.optional_permissions !== undefined
    && (!Array.isArray(manifest.optional_permissions) || manifest.optional_permissions.length > 0)) {
    errors.push('Optional permissions are not allowed in the product package.');
  }
  if (manifest.optional_host_permissions !== undefined
    && (!Array.isArray(manifest.optional_host_permissions)
      || manifest.optional_host_permissions.length > 0)) {
    errors.push('Optional host permissions are not allowed in the product package.');
  }
  if (manifest.externally_connectable !== undefined) {
    errors.push('externally_connectable is not allowed in the product package.');
  }
  if (manifest.web_accessible_resources !== undefined
    && (!Array.isArray(manifest.web_accessible_resources)
      || manifest.web_accessible_resources.length > 0)) {
    errors.push('web_accessible_resources must not expose product files.');
  }
  if (manifest.action?.default_popup !== 'popup.html') {
    errors.push('The action popup must be popup.html.');
  }
  if (manifest.options_ui?.page !== 'options.html') {
    errors.push('The options page must be options.html.');
  }
  if (Object.keys(manifest.content_security_policy ?? {}).join(',') !== 'extension_pages'
    || manifest.content_security_policy.extension_pages
      !== "script-src 'self' 'wasm-unsafe-eval'; object-src 'self'") {
    errors.push('The extension-pages CSP must allow only local code and SQLite WASM evaluation.');
  }
  return errors;
}

function validateRemoteCode(packageDir, files) {
  const errors = [];
  for (const file of files) {
    if (!CODE_FILE_PATTERN.test(file) || LEGAL_FILES.has(file)) continue;
    try {
      const source = readFileSync(path.join(packageDir, file), 'utf8');
      if (REMOTE_CODE_PATTERNS.some((pattern) => pattern.test(source))) {
        errors.push(`Remote code or CDN reference found in executable package file: ${file}`);
      }
    } catch (error) {
      errors.push(`Package file could not be read as UTF-8: ${file} (${error.message})`);
    }
  }
  return errors;
}

function validateFileModes(packageDir, files) {
  const errors = [];
  for (const file of files) {
    const filePath = path.join(packageDir, file);
    try {
      const stats = lstatSync(filePath);
      const mode = stats.mode & 0o777;
      if (!stats.isFile() || stats.isSymbolicLink() || mode !== EXPECTED_FILE_MODE) {
        errors.push(
          `Package file must be a regular 0644 file: ${file} (received ${stats.isSymbolicLink() ? 'symbolic link' : mode.toString(8)}).`,
        );
      }
    } catch (error) {
      errors.push(`Package file mode could not be read: ${file} (${error.message})`);
    }
  }
  return errors;
}

// Relative module references of a runtime file, collected from the parsed syntax tree (Vite's `parseAst`), so text
// in strings, templates, regular expressions and comments is never mistaken for code:
// import/export declarations with a source, dynamic `import(…)`, and `new URL('…', import.meta.url |
// self.location.href)`. A dynamic `import(…)` must take a string or a template literal without `${}`; any other
// argument cannot be checked against the package, so it is reported.
const isRelativeSpecifier = (value) => typeof value === 'string' && /^\.{1,2}\//.test(value);

function staticString(node) {
  if (node?.type === 'Literal' && typeof node.value === 'string') return node.value;
  if (node?.type === 'TemplateLiteral' && node.expressions.length === 0) return node.quasis[0].value.cooked;
  return null;
}

function isUrlBase(node) {
  if (node?.type !== 'MemberExpression' || node.computed) return false;
  const property = node.property?.name;
  const object = node.object;
  return (property === 'url' && object?.type === 'MetaProperty')
    || (property === 'href' && object?.type === 'MemberExpression' && object.object?.name === 'self'
      && object.property?.name === 'location');
}

function collectModuleReferences(source) {
  const specifiers = new Set();
  let uncheckable = 0;
  const visit = (node) => {
    if (!node || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      node.forEach(visit);
      return;
    }
    if (node.source && ['ImportDeclaration', 'ExportAllDeclaration', 'ExportNamedDeclaration'].includes(node.type)) {
      specifiers.add(staticString(node.source));
    } else if (node.type === 'ImportExpression') {
      const specifier = staticString(node.source);
      if (specifier === null) uncheckable += 1;
      else specifiers.add(specifier);
    } else if (node.type === 'NewExpression' && node.callee?.name === 'URL' && isUrlBase(node.arguments?.[1])) {
      specifiers.add(staticString(node.arguments[0]));
    }
    for (const key of Object.keys(node)) {
      if (key !== 'type' && key !== 'start' && key !== 'end') visit(node[key]);
    }
  };
  visit(parseAst(source));
  return { specifiers: [...specifiers].filter(isRelativeSpecifier), uncheckable };
}

// Every runtime module is copied file by file, so each relative import must resolve to a packaged file;
// otherwise the service worker/worker fails at load time ("Service worker registration failed. Status code: 3").
export function validateRuntimeImports(packageDir, files) {
  const errors = [];
  const present = new Set(files);
  for (const file of files) {
    if (!/^runtime\/.+\.(?:js|mjs)$/.test(file)) continue;
    let source;
    try {
      source = readFileSync(path.join(packageDir, file), 'utf8');
    } catch {
      continue;
    }
    let references;
    try {
      references = collectModuleReferences(source);
    } catch (error) {
      errors.push(`Packaged runtime module ${file} could not be parsed: ${String(error.message).split('\n')[0]}`);
      continue;
    }
    if (references.uncheckable > 0) {
      errors.push(`Packaged runtime module ${file} has a dynamic import() whose target cannot be checked statically.`);
    }
    for (const specifier of references.specifiers) {
      const resolved = path.posix.normalize(path.posix.join(path.posix.dirname(file), specifier));
      if (!present.has(resolved)) {
        errors.push(`Packaged runtime module ${file} imports ${specifier}, which is not in the package.`);
      }
    }
  }
  return errors;
}

function validateRuntimeAssets(packageDir, files) {
  const errors = validateRuntimeImports(packageDir, files);
  for (const file of REQUIRED_PRODUCT_FILES) {
    if (!files.includes(file)) continue;
    try {
      const contents = readFileSync(path.join(packageDir, file));
      if (contents.length === 0) {
        errors.push(`Packaged runtime asset is empty: ${file}`);
      }
      if (file === 'runtime/vendor/sqlite3.wasm'
        && !contents.subarray(0, 4).equals(Buffer.from([0x00, 0x61, 0x73, 0x6d]))) {
        errors.push('runtime/vendor/sqlite3.wasm is not a WebAssembly binary.');
      }
    } catch (error) {
      errors.push(`Packaged runtime asset could not be read: ${file} (${error.message})`);
    }
  }
  return errors;
}

function readCurrentHead(projectRoot) {
  try {
    return execFileSync('git', ['rev-parse', '--verify', 'HEAD'], {
      cwd: projectRoot,
      encoding: 'utf8',
    }).trim();
  } catch {
    return null;
  }
}

function validateDictionaryMetadata({
  packageDir,
  projectRoot,
  expectedMetadata = EXPECTED_METADATA,
  expectedGeneratedSurfaceForms = null,
}) {
  const errors = [];
  const databasePath = path.join(packageDir, 'dictionary.sqlite');
  if (!existsSync(databasePath)) return errors;

  let database;
  try {
    database = new DatabaseSync(databasePath, { readOnly: true });
    const metadata = Object.fromEntries(
      database.prepare('SELECT key, value FROM metadata ORDER BY key').all()
        .map(({ key, value }) => [key, value]),
    );

    for (const [key, expected] of Object.entries(expectedMetadata)) {
      if (metadata[key] !== expected) {
        errors.push(`Dictionary metadata ${key} must be ${JSON.stringify(expected)}, received ${JSON.stringify(metadata[key])}.`);
      }
    }
    if (!FULL_REVISION_PATTERN.test(metadata.source_revision || '')) {
      errors.push(`Dictionary source_revision is not a full Git SHA: ${JSON.stringify(metadata.source_revision)}.`);
    }
    if (metadata.source_revision_source !== 'git-head' || metadata.source_revision_verified !== 'true') {
      errors.push('Dictionary source revision must be verified from the current Git HEAD.');
    }
    const runtimeBuildInfoPath = path.join(packageDir, 'runtime/dictionary-build-info.js');
    if (existsSync(runtimeBuildInfoPath)) {
      const runtimeBuildInfo = readFileSync(runtimeBuildInfoPath, 'utf8');
      const expectedRuntimeRevision = `export const EXPECTED_DICTIONARY_SOURCE_REVISION = ${JSON.stringify(metadata.source_revision)};`;
      if (!runtimeBuildInfo.split(/\r?\n/u).includes(expectedRuntimeRevision)) {
        errors.push('Runtime build info must match the packaged dictionary source revision.');
      }
    }
    if (!['clean', 'dirty-allowed'].includes(metadata.worktree_state)) {
      errors.push(`Dictionary worktree_state is invalid: ${JSON.stringify(metadata.worktree_state)}.`);
    }
    if (!/^v?\d+\.\d+\.\d+/.test(metadata.node_version || '')) {
      errors.push(`Dictionary node_version is invalid: ${JSON.stringify(metadata.node_version)}.`);
    }
    if (!/^\d+\.\d+\.\d+$/.test(metadata.sqlite_version || '')) {
      errors.push(`Dictionary sqlite_version is invalid: ${JSON.stringify(metadata.sqlite_version)}.`);
    }

    const currentHead = readCurrentHead(projectRoot);
    if (currentHead && metadata.source_revision !== currentHead) {
      errors.push(`Dictionary source_revision ${metadata.source_revision} does not match current Git HEAD ${currentHead}.`);
    }

    const userVersion = database.prepare('PRAGMA user_version').get()?.user_version;
    if (userVersion !== Number.parseInt(SQLITE_SCHEMA_VERSION, 10)) {
      errors.push(`Dictionary SQLite user_version must be ${SQLITE_SCHEMA_VERSION}, received ${JSON.stringify(userVersion)}.`);
    }
    const generatedSurfaceForms = database.prepare(
      `SELECT generated_surface_forms.form,
              generated_surface_forms.record_id,
              generated_surface_forms.sense_id,
              generated_surface_forms.rule_id
       FROM generated_surface_forms
       ORDER BY generated_surface_forms.record_id, generated_surface_forms.sense_position,
                generated_surface_forms.form, generated_surface_forms.rule_id`,
    ).all();
    if (metadata.generated_surface_form_count !== String(generatedSurfaceForms.length)) {
      errors.push('Dictionary generated_surface_form_count does not match its SQLite table.');
    }
    if (expectedGeneratedSurfaceForms && JSON.stringify(generatedSurfaceForms) !== JSON.stringify(expectedGeneratedSurfaceForms)) {
      errors.push('Dictionary generated surface forms do not match the supplied canonical projection.');
    }
    if (metadata.database_kind !== 'lite') {
      errors.push(`Dictionary must be a Lite product database, found database_kind ${JSON.stringify(metadata.database_kind ?? null)}.`);
    }
    const buildOnlyTables = database.prepare(BUILD_ONLY_TABLES_QUERY).all().map(({ name }) => name);
    if (buildOnlyTables.length > 0) {
      errors.push(`Dictionary ships build-only STDICT source table(s): ${buildOnlyTables.join(', ')}.`);
    }
    for (const [name, sql] of Object.entries(MEANING_INTEGRITY_QUERIES)) {
      const violations = Number(Object.values(database.prepare(sql).get())[0]);
      if (violations !== 0) {
        errors.push(`Dictionary meaning layer check ${name} found ${violations} violation(s).`);
      }
    }
    // Lite storage layout (Issue #4761): metadata flags must match the tables, and every packed relation must decode and
    // satisfy the constraints SQLite cannot enforce inside a BLOB. Logical totals equal table rows plus decoded rows.
    try {
      const layout = layoutFromMetadata(metadata);
      const mismatched = layoutTableMismatches(layout, database.prepare(LAYOUT_TABLES_QUERY).all().map(({ name }) => name));
      if (mismatched.length > 0) {
        errors.push(`Dictionary storage layout does not match its tables: ${mismatched.join(', ')}.`);
      } else {
        const packed = validatePackedStorage(database, layout);
        const count = (table) => Number(database.prepare(`SELECT COUNT(*) AS count FROM ${table}`).get().count);
        const relations = count('meaning_relations') + packed.idRelations;
        const textRelations = (layout.textCompression ? 0 : count('meaning_text_relations')) + packed.textRelations;
        if (metadata.meaning_relation_count !== String(relations)) {
          errors.push('Dictionary meaning_relation_count does not match its stored and packed relations.');
        }
        if (metadata.meaning_text_relation_count !== String(textRelations)) {
          errors.push('Dictionary meaning_text_relation_count does not match its stored and packed text relations.');
        }
      }
    } catch (error) {
      errors.push(`Dictionary packed relations are invalid: ${error.message}`);
    }
    const integrity = database.prepare('PRAGMA integrity_check').get()?.integrity_check;
    if (integrity !== 'ok') {
      errors.push(`Dictionary SQLite integrity_check failed: ${JSON.stringify(integrity)}.`);
    }
    const foreignKeyViolations = readForeignKeyViolations(database);
    if (foreignKeyViolations.length > 0) {
      errors.push(`Dictionary SQLite foreign_key_check found ${foreignKeyViolations.length} violation(s).`);
    }
  } catch (error) {
    errors.push(`Packaged dictionary could not be read: ${error.message}`);
  } finally {
    database?.close();
  }

  return errors;
}

function validatePackageReleaseInfo({ packageDir, projectRoot }) {
  const errors = [];
  const releaseInfoPath = path.join(packageDir, 'release-info.json');
  if (!existsSync(releaseInfoPath)) {
    return ['Packaged release identity is missing release-info.json.'];
  }

  try {
    const actualReleaseInfo = readJson(releaseInfoPath);
    const expectedReleaseInfo = createPackageReleaseInfo({ projectRoot, packageDirectory: packageDir });
    if (!isDeepStrictEqual(actualReleaseInfo, expectedReleaseInfo)) {
      errors.push('Packaged release identity does not match application, extension, dictionary, source, and build-input digests.');
    }
  } catch (error) {
    errors.push(`Packaged release identity could not be verified: ${error.message}`);
  }
  return errors;
}

function validateVueRuntimeNotice(projectRoot, notice) {
  const errors = [];
  const packageJsonPath = path.join(projectRoot, 'package.json');
  const lockfilePath = path.join(projectRoot, 'pnpm-lock.yaml');
  if (!existsSync(packageJsonPath) || !existsSync(lockfilePath)) {
    return ['Vue runtime notice cannot be checked without package.json and pnpm-lock.yaml.'];
  }

  const packageJson = readJson(packageJsonPath);
  const lockfile = readFileSync(lockfilePath, 'utf8');
  if (!packageJson.dependencies?.vue) {
    errors.push('Vue must be declared as a direct runtime dependency.');
    return errors;
  }

  // Root importer's resolved Vue version (pnpm-lock.yaml importers["."].dependencies.vue).
  const vueVersion = /^ {6}vue:\n {8}specifier: .+\n {8}version: (\d+\.\d+\.\d+)/mu.exec(lockfile)?.[1];
  const vuePackages = [
    'vue',
    '@vue/runtime-core',
    '@vue/runtime-dom',
    '@vue/reactivity',
    '@vue/shared',
  ];
  if (!vueVersion) {
    errors.push('pnpm-lock.yaml does not pin the Vue runtime dependency.');
    return errors;
  }

  // pnpm only links direct dependencies at the top level; resolve each transitive Vue package
  // from the real location of its dependent, as Node would (vue -> runtime-dom -> runtime-core -> reactivity).
  const resolveFrom = (dependentRoot, packageName) => {
    const modules = dependentRoot.slice(0, dependentRoot.lastIndexOf(`${path.sep}node_modules${path.sep}`) + '/node_modules'.length);
    const candidate = path.join(modules, packageName);
    return existsSync(candidate) ? realpathSync(candidate) : undefined;
  };
  const vueRoot = path.join(projectRoot, 'node_modules/vue');
  const installedRoots = new Map();
  if (existsSync(vueRoot)) {
    const vueReal = realpathSync(vueRoot);
    installedRoots.set('vue', vueReal);
    installedRoots.set('@vue/runtime-dom', resolveFrom(vueReal, '@vue/runtime-dom'));
    installedRoots.set('@vue/shared', resolveFrom(vueReal, '@vue/shared'));
    const runtimeCore = installedRoots.get('@vue/runtime-dom') && resolveFrom(installedRoots.get('@vue/runtime-dom'), '@vue/runtime-core');
    installedRoots.set('@vue/runtime-core', runtimeCore);
    installedRoots.set('@vue/reactivity', runtimeCore && resolveFrom(runtimeCore, '@vue/reactivity'));
  }
  for (const packageName of vuePackages) {
    const lockedKey = lockfile.split('\n').some((line) => line === `  ${packageName}@${vueVersion}:` || line === `  '${packageName}@${vueVersion}':`);
    const installedManifest = installedRoots.get(packageName)
      ? path.join(installedRoots.get(packageName), 'package.json')
      : undefined;
    const installed = installedManifest && existsSync(installedManifest) ? readJson(installedManifest) : undefined;
    if (!lockedKey || !installed || installed.version !== vueVersion || installed.license !== 'MIT') {
      errors.push(`Locked ${packageName} must be Vue ${vueVersion} under MIT.`);
      continue;
    }
    if (!notice.includes(`${packageName} ${vueVersion}`) && packageName !== 'vue') {
      errors.push(`THIRD-PARTY-NOTICES.txt does not identify ${packageName} ${vueVersion}.`);
    }
  }

  if (!notice.includes(`Vue ${vueVersion}`)) {
    errors.push(`THIRD-PARTY-NOTICES.txt does not identify Vue ${vueVersion}.`);
  }

  const vueLicensePath = path.join(projectRoot, 'node_modules/vue/LICENSE');
  if (!existsSync(vueLicensePath)) {
    errors.push('The locked Vue MIT license text is unavailable from node_modules/vue/LICENSE.');
  } else {
    const vueLicense = readFileSync(vueLicensePath, 'utf8').trim();
    if (!notice.includes(vueLicense)) {
      errors.push('THIRD-PARTY-NOTICES.txt does not include the full locked Vue MIT license text.');
    }
  }

  return errors;
}

function validateLegalFiles(packageDir, files, projectRoot) {
  const errors = [];
  if (!files.includes('Apache-2.0.txt') || !files.includes('THIRD-PARTY-NOTICES.txt')) {
    return errors;
  }
  for (const file of LEGAL_FILES) {
    const sourcePath = path.join(projectRoot, file);
    const packagedPath = path.join(packageDir, file);
    if (!existsSync(sourcePath) || !existsSync(packagedPath)) {
      errors.push(`Legal package file is missing from the project or package: ${file}.`);
      continue;
    }
    if (!readFileSync(sourcePath).equals(readFileSync(packagedPath))) {
      errors.push(`Packaged legal file differs from the repository source: ${file}.`);
    }
  }
  const license = readFileSync(path.join(packageDir, 'Apache-2.0.txt'), 'utf8');
  const notice = readFileSync(path.join(packageDir, 'THIRD-PARTY-NOTICES.txt'), 'utf8');
  if (!license.includes('TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION')) {
    errors.push('Apache-2.0.txt does not contain the full Apache license text.');
  }
  if (!notice.includes('@sqlite.org/sqlite-wasm 3.53.0-build1') || !notice.includes('Apache-2.0.txt')) {
    errors.push('THIRD-PARTY-NOTICES.txt does not describe the packaged SQLite WASM dependency.');
  }
  errors.push(...validateVueRuntimeNotice(projectRoot, notice));
  return errors;
}

export function validatePackageDirectory({
  packageDir,
  projectRoot = path.resolve(packageDir, '..'),
  canonicalDirectory = path.join(projectRoot, 'data/canonical'),
  expectedMetadata = undefined,
  requireSurfaceFormClassifications,
}) {
  const errors = [];
  const actualFiles = existsSync(packageDir) ? listFiles(packageDir) : [];
  const manifestPath = path.join(packageDir, 'manifest.json');

  if (!existsSync(manifestPath)) {
    return {
      errors: [`Missing ${path.relative(packageDir, manifestPath)}.`],
      actualFiles,
      expectedFiles: [],
    };
  }

  let manifest;
  try {
    manifest = readJson(manifestPath);
  } catch (error) {
    return {
      errors: [`Manifest is not valid JSON: ${error.message}`],
      actualFiles,
      expectedFiles: [],
    };
  }

  errors.push(...validateManifest(manifest));
  errors.push(...validateRemoteCode(packageDir, actualFiles));
  errors.push(...validateFileModes(packageDir, actualFiles));
  errors.push(...validateRuntimeAssets(packageDir, actualFiles));
  if (actualFiles.includes('dictionary.sqlite')) {
    let dictionaryMetadata = expectedMetadata;
    let expectedGeneratedSurfaceForms = null;
    if (!dictionaryMetadata) {
      try {
        const canonicalExpectation = expectedMetadataForCanonical(canonicalDirectory, {
          requireSurfaceFormClassifications,
        });
        expectedGeneratedSurfaceForms = canonicalExpectation.generatedSurfaceForms;
        dictionaryMetadata = Object.fromEntries(
          Object.entries(canonicalExpectation).filter(([key]) => key !== 'generatedSurfaceForms'),
        );
      } catch (error) {
        errors.push(`Current canonical metadata could not be derived: ${error.message}`);
      }
    }
    if (dictionaryMetadata) {
      errors.push(...validateDictionaryMetadata({
        packageDir,
        projectRoot,
        expectedMetadata: dictionaryMetadata,
        expectedGeneratedSurfaceForms,
      }));
    }
    errors.push(...validatePackageReleaseInfo({ packageDir, projectRoot }));
  }
  errors.push(...validateLegalFiles(packageDir, actualFiles, projectRoot));

  const expectedFiles = new Set(REQUIRED_PRODUCT_FILES);
  expectedFiles.add('manifest.json');
  expectedFiles.add('popup.html');
  expectedFiles.add('options.html');
  expectedFiles.add('tab.html');
  for (const file of collectManifestFiles(manifest)) expectedFiles.add(file);
  addBuildFiles(expectedFiles, packageDir, actualFiles);

  const differences = missingAndExtra(expectedFiles, actualFiles);
  if (differences.missing.length > 0) {
    errors.push(`Manifest/build files missing from package: ${differences.missing.join(', ')}`);
  }
  if (differences.extra.length > 0) {
    errors.push(`Unexpected files found in package: ${differences.extra.join(', ')}`);
  }

  const unsafe = actualFiles.filter(hasUnsafePath);
  if (unsafe.length > 0) {
    errors.push(`Unsafe package paths found: ${unsafe.join(', ')}`);
  }
  const forbidden = packageForbiddenFiles(actualFiles);
  if (forbidden.length > 0) {
    errors.push(`Development or unnecessary files found in package: ${forbidden.join(', ')}`);
  }

  return {
    errors,
    actualFiles,
    expectedFiles: [...expectedFiles].sort(),
    manifest,
  };
}

function listZipFiles(zipPath) {
  execFileSync('unzip', ['-t', zipPath], { stdio: 'ignore' });
  return execFileSync('unzip', ['-Z1', zipPath], { encoding: 'utf8' })
    .split(/\r?\n/)
    .map(normalizeEntry)
    .filter((file) => file && !file.endsWith('/'));
}

function filesEqualStreaming(leftPath, rightPath) {
  let leftDescriptor;
  let rightDescriptor;
  try {
    leftDescriptor = openSync(leftPath, 'r');
    rightDescriptor = openSync(rightPath, 'r');
    const leftBuffer = Buffer.allocUnsafe(1024 * 1024);
    const rightBuffer = Buffer.allocUnsafe(1024 * 1024);
    while (true) {
      const leftBytes = readSync(leftDescriptor, leftBuffer, 0, leftBuffer.length, null);
      const rightBytes = readSync(rightDescriptor, rightBuffer, 0, rightBuffer.length, null);
      if (leftBytes !== rightBytes) return false;
      if (leftBytes === 0) return true;
      if (!leftBuffer.subarray(0, leftBytes).equals(rightBuffer.subarray(0, rightBytes))) return false;
    }
  } finally {
    if (leftDescriptor !== undefined) closeSync(leftDescriptor);
    if (rightDescriptor !== undefined) closeSync(rightDescriptor);
  }
}

export function validatePackageZip({ packageDir, zipPath, packageFiles, manifestVersion }) {
  const errors = [];
  let zipFiles;
  try {
    zipFiles = listZipFiles(zipPath);
  } catch (error) {
    return { errors: [`ZIP could not be read or tested: ${error.message}`], zipFiles: [] };
  }

  const differences = missingAndExtra(packageFiles, zipFiles);
  if (differences.missing.length > 0) {
    errors.push(`ZIP is missing files from the unpacked build: ${differences.missing.join(', ')}`);
  }
  if (differences.extra.length > 0) {
    errors.push(`ZIP has files not present in the unpacked build: ${differences.extra.join(', ')}`);
  }
  const unsafe = zipFiles.filter(hasUnsafePath);
  if (unsafe.length > 0) {
    errors.push(`Unsafe ZIP paths found: ${unsafe.join(', ')}`);
  }
  const duplicateFiles = zipFiles.filter((file, index) => zipFiles.indexOf(file) !== index);
  if (duplicateFiles.length > 0) {
    errors.push(`Duplicate files found in ZIP: ${[...new Set(duplicateFiles)].sort().join(', ')}`);
  }
  const extractionDirectory = mkdtempSync(path.join(tmpdir(), 'typewriter-package-entry-'));
  const extractionPath = path.join(extractionDirectory, 'entry.bin');
  try {
    for (const file of new Set(packageFiles)) {
      if (!zipFiles.includes(file) || hasUnsafePath(file)) continue;
      let descriptor;
      try {
        descriptor = openSync(extractionPath, 'w');
        execFileSync('unzip', ['-p', zipPath, file], {
          stdio: ['ignore', descriptor, 'ignore'],
        });
        closeSync(descriptor);
        descriptor = undefined;
        if (!filesEqualStreaming(path.join(packageDir, file), extractionPath)) {
          errors.push(`ZIP file content differs from the unpacked package: ${file}`);
        }
      } catch (error) {
        errors.push(`ZIP file content could not be verified: ${file} (${error.message})`);
      } finally {
        if (descriptor !== undefined) closeSync(descriptor);
      }
    }
  } finally {
    rmSync(extractionDirectory, { recursive: true, force: true });
  }
  const forbidden = packageForbiddenFiles(zipFiles);
  if (forbidden.length > 0) {
    errors.push(`Development or unnecessary files found in ZIP: ${forbidden.join(', ')}`);
  }

  const expectedName = `${path.basename(path.dirname(path.resolve(packageDir)))}_${manifestVersion}.zip`;
  if (path.basename(zipPath) !== expectedName) {
    errors.push(`ZIP name mismatch: expected ${expectedName}, received ${path.basename(zipPath)}.`);
  }

  return { errors, zipFiles };
}

export function validatePackage({
  projectRoot,
  packageDir,
  canonicalDirectory,
  zipPath = null,
  expectedMetadata = undefined,
  requireSurfaceFormClassifications,
}) {
  const directoryResult = validatePackageDirectory({
    packageDir,
    projectRoot,
    canonicalDirectory,
    expectedMetadata,
    requireSurfaceFormClassifications,
  });
  const errors = [...directoryResult.errors];
  let zipResult = { errors: [], zipFiles: [] };

  if (zipPath && directoryResult.errors.length === 0) {
    zipResult = validatePackageZip({
      packageDir,
      zipPath,
      packageFiles: directoryResult.actualFiles,
      manifestVersion: directoryResult.manifest.version,
    });
    errors.push(...zipResult.errors);
  }

  return { ...directoryResult, ...zipResult, errors };
}

function optionValue(args, name, fallback) {
  const index = args.indexOf(name);
  return index === -1 ? fallback : args[index + 1];
}

export function main(args = process.argv.slice(2)) {
  const projectRoot = path.resolve(optionValue(args, '--project-root', process.cwd()));
  const packageDir = path.resolve(optionValue(args, '--dir', path.join(projectRoot, 'dist')));
  const zipOption = optionValue(args, '--zip', '');
  const result = validatePackage({
    projectRoot,
    packageDir,
    zipPath: zipOption ? path.resolve(zipOption) : null,
  });

  if (result.errors.length > 0) {
    console.error(result.errors.map((error) => `- ${error}`).join('\n'));
    process.exitCode = 1;
    return result;
  }

  const zipSummary = zipOption ? ` and ZIP (${result.zipFiles.length} files)` : '';
  console.log(`Package validation passed: ${result.actualFiles.length} unpacked files${zipSummary}.`);
  return result;
}

if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(new URL(import.meta.url).pathname)) {
  main();
}
