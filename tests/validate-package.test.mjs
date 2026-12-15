import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import {
  closeSync,
  existsSync,
  openSync,
  readdirSync,
  readFileSync,
  writeSync,
  writeFileSync,
} from 'node:fs';
import { chmod, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { SQLITE_SCHEMA_VERSION } from '../src/runtime/dictionary-contract.js';
import { fileURLToPath } from 'node:url';
import { SQLITE_SCHEMA_SQL } from '../scripts/build/sqlite-schema.mjs';
import { createPackageReleaseInfo } from '../scripts/build/release-info.mjs';
import { withStagedReleaseCandidate } from '../scripts/build/stage-release-candidate.mjs';

import {
  collectManifestFiles,
  validatePackageDirectory,
  validatePackageZip,
} from '../scripts/validate-package.mjs';

const REPOSITORY_DIRECTORY = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  '..',
);

test('derives dictionary metadata from the supplied canonical directory and rejects a stale package', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-package-canonical-metadata-'));
  const packageDirectory = path.join(temporaryDirectory, 'dist');
  const canonicalDirectory = path.join(temporaryDirectory, 'prospective-canonical');
  const canonicalFile = path.join(canonicalDirectory, 'fixture.jsonl');
  const databasePath = path.join(packageDirectory, 'dictionary.sqlite');
  try {
    await mkdir(canonicalDirectory, { recursive: true });
    await mkdir(path.join(packageDirectory, 'runtime/vendor'), { recursive: true });

    const records = [
      {
        record_type: 'entry',
        role: 'start',
        candidate_id: 'candidate-1',
        search_forms: ['alpha'],
        senses: [{ relations: [] }],
      },
      {
        record_type: 'entry',
        role: 'reference-only',
        candidate_id: null,
        search_forms: ['beta'],
        senses: [{ relations: [] }],
      },
      {
        record_type: 'expression',
        role: 'start',
        candidate_id: 'candidate-2',
        search_forms: ['gamma', 'gamma phrase'],
        senses: [{ relations: [{}] }],
      },
    ];
    const serializedRecords = records.map((record) => JSON.stringify(record)).join('\n');
    await writeFile(canonicalFile, `${serializedRecords}\n`);

    const manifest = {
      manifest_version: 3,
      version: '1.0',
      permissions: ['storage'],
      action: { default_popup: 'popup.html' },
      options_ui: { page: 'options.html' },
      content_security_policy: {
        extension_pages: "script-src 'self' 'wasm-unsafe-eval'; object-src 'self'",
      },
    };
    const packageFiles = new Map([
      ['manifest.json', JSON.stringify(manifest)],
      ['release-info.json', '{}\n'],
      ['popup.html', '<main>fixture popup</main>'],
      ['options.html', '<main>fixture options</main>'],
      ['tab.html', '<main>fixture tab</main>'],
      ['logo.png', 'fixture logo'],
      ['runtime/dictionary-worker.mjs', '// fixture worker\n'],
      ['runtime/dictionary-background.mjs', '// fixture background\n'],
      ['runtime/dictionary-host.js', '// fixture host\n'],
      ['runtime/dictionary-build-info.js', 'export const EXPECTED_DICTIONARY_SOURCE_REVISION = "fixture";\n'],
      ['runtime/dictionary-contract.js', '// fixture dictionary contract\n'],
      ['runtime/dictionary-validation.js', '// fixture dictionary validation\n'],
      ['runtime/meaning-order.js', '// fixture meaning ranking\n'],
      ['runtime/packed-relations.js', '// fixture packed relations\n'],
      ['runtime/protocol.js', '// fixture protocol\n'],
      ['runtime/query-adapter.js', '// fixture adapter\n'],
      ['runtime/search-query.js', '// fixture search\n'],
      ['runtime/sqlite-query.js', '// fixture SQLite adapter\n'],
      ['runtime/vendor/sqlite3.mjs', '// fixture sqlite loader\n'],
      ['runtime/vendor/sqlite3.wasm', Buffer.from([0x00, 0x61, 0x73, 0x6d])],
      ['Apache-2.0.txt', readFileSync(path.join(REPOSITORY_DIRECTORY, 'Apache-2.0.txt'), 'utf8')],
      ['THIRD-PARTY-NOTICES.txt', readFileSync(
        path.join(REPOSITORY_DIRECTORY, 'THIRD-PARTY-NOTICES.txt'),
        'utf8',
      )],
    ]);
    for (const [relativePath, contents] of packageFiles) {
      const filePath = path.join(packageDirectory, relativePath);
      await mkdir(path.dirname(filePath), { recursive: true });
      await writeFile(filePath, contents);
      await chmod(filePath, 0o644);
    }

    const sourceRevision = execFileSync('git', ['rev-parse', '--verify', 'HEAD'], {
      cwd: REPOSITORY_DIRECTORY,
      encoding: 'utf8',
    }).trim();
    const metadata = {
      dictionary_version: 'm2-pilot-1',
      schema_version: SQLITE_SCHEMA_VERSION,
      normalization_version: '1',
      build_contract: `canonical-jsonl -> normalized-v1 -> sqlite-v${SQLITE_SCHEMA_VERSION}`,
      build_tool_version: '1',
      surface_form_projection_version: '1',
      generated_surface_form_count: '0',
      surface_form_eligible_sense_count: '0',
      surface_form_exclusion_count: '0',
      record_count: '3',
      start_count: '2',
      reference_only_count: '1',
      candidate_count: '2',
      search_form_count: '4',
      sense_count: '3',
      relation_count: '1',
      expression_count: '1',
      source_revision: sourceRevision,
      source_revision_source: 'git-head',
      source_revision_verified: 'true',
      database_kind: 'lite',
      lite_id_compression: 'false',
      lite_text_compression: 'false',
      meaning_relation_count: '0',
      meaning_text_relation_count: '0',
      worktree_state: 'clean',
      node_version: process.version,
      sqlite_version: '3.53.0',
    };
    await writeFile(
      path.join(packageDirectory, 'runtime/dictionary-build-info.js'),
      `export const EXPECTED_DICTIONARY_SOURCE_REVISION = ${JSON.stringify(sourceRevision)};\n`,
    );
    await chmod(path.join(packageDirectory, 'runtime/dictionary-build-info.js'), 0o644);
    const database = new DatabaseSync(databasePath);
    database.exec(`PRAGMA user_version = ${SQLITE_SCHEMA_VERSION}; ${SQLITE_SCHEMA_SQL}`);
    const insertMetadata = database.prepare('INSERT INTO metadata (key, value) VALUES (?, ?)');
    for (const [key, value] of Object.entries(metadata)) insertMetadata.run(key, value);
    database.close();
    await chmod(databasePath, 0o644);
    await writeFile(
      path.join(packageDirectory, 'release-info.json'),
      `${JSON.stringify(createPackageReleaseInfo({
        projectRoot: REPOSITORY_DIRECTORY,
        packageDirectory,
      }), null, 2)}\n`,
    );
    await chmod(path.join(packageDirectory, 'release-info.json'), 0o644);

    const matchingPackage = validatePackageDirectory({
      packageDir: packageDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory,
    });
    assert.deepEqual(matchingPackage.errors, []);

    for (const repositoryOnlyDocument of ['LICENSE.md', 'DATA-LICENSE.md', 'BRAND.md', 'PRIVACY.md']) {
      const documentPath = path.join(packageDirectory, repositoryOnlyDocument);
      await writeFile(
        documentPath,
        readFileSync(path.join(REPOSITORY_DIRECTORY, repositoryOnlyDocument), 'utf8'),
      );
      await chmod(documentPath, 0o644);
      const packageWithRepositoryDocument = validatePackageDirectory({
        packageDir: packageDirectory,
        projectRoot: REPOSITORY_DIRECTORY,
        canonicalDirectory,
      });
      assert.ok(packageWithRepositoryDocument.errors.includes(
        `Unexpected files found in package: ${repositoryOnlyDocument}`,
      ));
      await rm(documentPath);
    }

    const releaseInfoPath = path.join(packageDirectory, 'release-info.json');
    await writeFile(releaseInfoPath, '{}\n');
    const changedReleaseInfo = validatePackageDirectory({
      packageDir: packageDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory,
    });
    assert.ok(changedReleaseInfo.errors.includes(
      'Packaged release identity does not match application, extension, dictionary, source, and build-input digests.',
    ));
    await writeFile(
      releaseInfoPath,
      `${JSON.stringify(createPackageReleaseInfo({
        projectRoot: REPOSITORY_DIRECTORY,
        packageDirectory,
      }), null, 2)}\n`,
    );
    await chmod(releaseInfoPath, 0o644);

    const foreignKeyDatabase = new DatabaseSync(databasePath);
    foreignKeyDatabase.exec('PRAGMA foreign_keys = OFF');
    foreignKeyDatabase.prepare(`
      INSERT INTO search_forms (record_id, position, form)
      VALUES ('missing-record', 0, 'orphan')
    `).run();
    foreignKeyDatabase.close();
    const danglingForeignKey = validatePackageDirectory({
      packageDir: packageDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory,
    });
    assert.ok(danglingForeignKey.errors.includes(
      'Dictionary SQLite foreign_key_check found 1 violation(s).',
    ));
    const repairedFixture = new DatabaseSync(databasePath);
    repairedFixture.prepare("DELETE FROM search_forms WHERE form = 'orphan'").run();
    repairedFixture.close();

    const sourceTableFixture = new DatabaseSync(databasePath);
    sourceTableFixture.exec('CREATE TABLE senses (id TEXT PRIMARY KEY)');
    sourceTableFixture.close();
    const shippedSourceTable = validatePackageDirectory({
      packageDir: packageDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory,
    });
    assert.ok(shippedSourceTable.errors.includes(
      'Dictionary ships build-only STDICT source table(s): senses.',
    ));
    const withoutSourceTable = new DatabaseSync(databasePath);
    withoutSourceTable.exec('DROP TABLE senses');
    withoutSourceTable.close();

    const runtimeBuildInfoPath = path.join(packageDirectory, 'runtime/dictionary-build-info.js');
    await writeFile(
      runtimeBuildInfoPath,
      `export const EXPECTED_DICTIONARY_SOURCE_REVISION = ${JSON.stringify('b'.repeat(40))};\n`,
    );
    const mismatchedRuntimeBuildInfo = validatePackageDirectory({
      packageDir: packageDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory,
    });
    assert.ok(mismatchedRuntimeBuildInfo.errors.includes(
      'Runtime build info must match the packaged dictionary source revision.',
    ));
    await writeFile(
      runtimeBuildInfoPath,
      `export const EXPECTED_DICTIONARY_SOURCE_REVISION = ${JSON.stringify(sourceRevision)};\n`,
    );
    await chmod(runtimeBuildInfoPath, 0o644);

    const licensePath = path.join(packageDirectory, 'Apache-2.0.txt');
    const validLicense = readFileSync(path.join(REPOSITORY_DIRECTORY, 'Apache-2.0.txt'), 'utf8');
    const alteredLicenseContents = validLicense.replace('Apache License', 'Altered License');
    assert.notEqual(alteredLicenseContents, validLicense);
    await writeFile(licensePath, alteredLicenseContents);
    const alteredLicense = validatePackageDirectory({
      packageDir: packageDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory,
    });
    assert.ok(alteredLicense.errors.includes(
      'Packaged legal file differs from the repository source: Apache-2.0.txt.',
    ));

    await writeFile(licensePath, validLicense);
    await chmod(licensePath, 0o644);

    const noticesPath = path.join(packageDirectory, 'THIRD-PARTY-NOTICES.txt');
    await writeFile(noticesPath, '@sqlite.org/sqlite-wasm 3.53.0-build1\nApache-2.0.txt');
    const missingVueNotice = validatePackageDirectory({
      packageDir: packageDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory,
    });
    assert.ok(missingVueNotice.errors.some((error) => /does not identify Vue 3\.5\.42/.test(error)));
    await writeFile(noticesPath, readFileSync(
      path.join(REPOSITORY_DIRECTORY, 'THIRD-PARTY-NOTICES.txt'),
      'utf8',
    ));

    const additionalStart = {
      record_type: 'entry',
      role: 'start',
      candidate_id: 'candidate-3',
      search_forms: ['delta'],
      senses: [{ relations: [] }],
    };
    await writeFile(canonicalFile, `${serializedRecords}\n${JSON.stringify(additionalStart)}\n`);
    const stalePackage = validatePackageDirectory({
      packageDir: packageDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory,
    });
    assert.ok(stalePackage.errors.includes(
      'Dictionary metadata record_count must be "4", received "3".',
    ));
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('failed release validation removes staged ZIPs without publishing a final candidate', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-release-failure-'));
  const outputDirectory = path.join(temporaryDirectory, 'release');
  const packageName = 'typewriter_1.0.zip';
  const finalPackagePath = path.join(outputDirectory, packageName);
  try {
    assert.throws(() => withStagedReleaseCandidate({
      outputDirectory,
      packageName,
      validateCandidate: ({ candidatePackagePath, repeatedPackagePath }) => {
        writeFileSync(candidatePackagePath, 'candidate ZIP');
        writeFileSync(repeatedPackagePath, 'repeat ZIP');
        throw new Error('Chrome for Testing validation failed');
      },
    }), /Chrome for Testing validation failed/);

    assert.equal(existsSync(finalPackagePath), false);
    assert.deepEqual(readdirSync(outputDirectory), []);
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('successful release validation publishes one final ZIP after both staged builds pass', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-release-success-'));
  const outputDirectory = path.join(temporaryDirectory, 'release');
  const packageName = 'typewriter_1.0.zip';
  const expectedBytes = Buffer.from('validated package bytes');
  try {
    const finalPackagePath = withStagedReleaseCandidate({
      outputDirectory,
      packageName,
      validateCandidate: ({ candidatePackagePath, repeatedPackagePath }) => {
        writeFileSync(candidatePackagePath, expectedBytes);
        writeFileSync(repeatedPackagePath, expectedBytes);
        assert.deepEqual(readFileSync(candidatePackagePath), readFileSync(repeatedPackagePath));
      },
    });

    assert.equal(path.basename(finalPackagePath), packageName);
    assert.deepEqual(readFileSync(finalPackagePath), expectedBytes);
    assert.deepEqual(readdirSync(outputDirectory), [packageName]);
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('collects manifest entrypoints without treating wildcard resources as files', () => {
  const files = collectManifestFiles({
    icons: { 16: 'icon16.png' },
    options_ui: { page: 'options.html' },
    action: { default_popup: 'popup.html' },
    background: { service_worker: 'background.js' },
    web_accessible_resources: [{ resources: ['runtime/*', 'public.txt'] }],
  });

  assert.deepEqual(
    [...files].sort(),
    ['background.js', 'icon16.png', 'manifest.json', 'options.html', 'popup.html', 'public.txt'],
  );
});

test('allows independent product and package versions', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-package-version-'));
  try {
    await writeFile(path.join(temporaryDirectory, 'package.json'), JSON.stringify({ version: '1.0.0' }));
    await writeFile(
      path.join(temporaryDirectory, 'manifest.json'),
      JSON.stringify({
        manifest_version: 3,
        version: '1.0',
        permissions: ['storage'],
        action: { default_popup: 'popup.html' },
        options_ui: { page: 'options.html' },
        content_security_policy: {
          extension_pages: "script-src 'self' 'wasm-unsafe-eval'; object-src 'self'",
        },
      }),
    );

    const result = validatePackageDirectory({
      packageDir: temporaryDirectory,
      projectRoot: temporaryDirectory,
    });

    assert.equal(result.errors.some((error) => /version/i.test(error)), false);
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('rejects remote code, permissions, exposed resources, source maps, and missing package assets', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-package-validator-'));
  try {
    await writeFile(
      path.join(temporaryDirectory, 'manifest.json'),
      JSON.stringify({
        manifest_version: 3,
        version: '0.3.0',
        permissions: ['storage', 'tabs'],
        host_permissions: ['<all_urls>'],
        optional_host_permissions: ['https://example.invalid/*'],
        externally_connectable: { matches: ['https://example.invalid/*'] },
        web_accessible_resources: [{ resources: ['dictionary.sqlite'], matches: ['<all_urls>'] }],
        action: { default_popup: 'popup.html' },
        options_ui: { page: 'options.html' },
        content_security_policy: {
          extension_pages: "script-src 'self' 'wasm-unsafe-eval'; object-src 'self'",
        },
      }),
    );
    await writeFile(
      path.join(temporaryDirectory, 'popup.html'),
      '<script src="https://cdn.example.invalid/remote.js"></script>',
    );
    await chmod(path.join(temporaryDirectory, 'popup.html'), 0o600);
    await writeFile(path.join(temporaryDirectory, 'stale.js.map'), '{}');
    await mkdir(path.join(temporaryDirectory, 'assets'));
    await writeFile(path.join(temporaryDirectory, 'assets', 'unneeded.js'), 'export default true;');

    const result = validatePackageDirectory({
      packageDir: temporaryDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
    });
    const errors = result.errors.join('\n');

    assert.match(errors, /Product permissions must be exactly/);
    assert.match(errors, /Host permissions are not allowed/);
    assert.match(errors, /Optional host permissions are not allowed/);
    assert.match(errors, /externally_connectable is not allowed/);
    assert.match(errors, /web_accessible_resources must not expose/);
    assert.match(errors, /Remote code or CDN reference/);
    assert.match(errors, /regular 0644 file/);
    assert.match(errors, /Development or unnecessary files found/);
    assert.match(errors, /Unexpected files found in package: assets\/unneeded\.js/);
    assert.match(errors, /runtime\/vendor\/sqlite3\.wasm/);
    assert.match(errors, /dictionary\.sqlite/);
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('rejects corrupt SQLite and WASM runtime fixtures', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-package-runtime-'));
  try {
    await writeFile(
      path.join(temporaryDirectory, 'manifest.json'),
      JSON.stringify({
        manifest_version: 3,
        version: '0.3.0',
        permissions: ['storage'],
        action: { default_popup: 'popup.html' },
        options_ui: { page: 'options.html' },
        content_security_policy: {
          extension_pages: "script-src 'self' 'wasm-unsafe-eval'; object-src 'self'",
        },
      }),
    );
    await writeFile(path.join(temporaryDirectory, 'popup.html'), '<main></main>');
    await writeFile(path.join(temporaryDirectory, 'options.html'), '<main></main>');
    await writeFile(path.join(temporaryDirectory, 'dictionary.sqlite'), 'not sqlite');
    await mkdir(path.join(temporaryDirectory, 'runtime/vendor'), { recursive: true });
    await writeFile(path.join(temporaryDirectory, 'runtime/vendor/sqlite3.wasm'), 'not wasm');

    const result = validatePackageDirectory({
      packageDir: temporaryDirectory,
      projectRoot: REPOSITORY_DIRECTORY,
      canonicalDirectory: path.join(REPOSITORY_DIRECTORY, 'tests/fixtures/canonical-sample'),
    });
    const errors = result.errors.join('\n');

    assert.match(errors, /Packaged dictionary could not be read/);
    assert.match(errors, /sqlite3\.wasm is not a WebAssembly binary/);
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('compares ZIP contents with the validated unpacked package and filename', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-package-zip-'));
  const projectDirectory = path.join(temporaryDirectory, 'typewriter');
  const packageDirectory = path.join(projectDirectory, 'dist');
  const zipPath = path.join(projectDirectory, 'typewriter_0.3.0.zip');
  const zipSourceDirectory = path.join(temporaryDirectory, 'zip-source');
  const archiverPath = path.join(REPOSITORY_DIRECTORY, 'scripts/build/create-package-zip.py');
  try {
    await mkdir(packageDirectory, { recursive: true });
    await mkdir(zipSourceDirectory, { recursive: true });
    await writeFile(path.join(packageDirectory, 'manifest.json'), '{}');
    await writeFile(path.join(packageDirectory, 'popup.html'), '<main></main>');
    await writeFile(path.join(zipSourceDirectory, 'manifest.json'), '{}');
    execFileSync('python3', [archiverPath, zipSourceDirectory, zipPath]);

    const result = validatePackageZip({
      packageDir: packageDirectory,
      zipPath,
      packageFiles: ['manifest.json', 'popup.html'],
      manifestVersion: '0.3.0',
    });

    assert.match(result.errors.join('\n'), /ZIP is missing files from the unpacked build: popup\.html/);
    assert.equal(result.errors.some((error) => /ZIP name mismatch/.test(error)), false);

    await writeFile(path.join(zipSourceDirectory, 'popup.html'), '<main></main>');
    execFileSync('python3', [archiverPath, zipSourceDirectory, zipPath]);
    const matchingContents = validatePackageZip({
      packageDir: packageDirectory,
      zipPath,
      packageFiles: ['manifest.json', 'popup.html'],
      manifestVersion: '0.3.0',
    });
    assert.deepEqual(matchingContents.errors, []);

    await writeFile(path.join(packageDirectory, 'popup.html'), '<main>tampered</main>');
    const modifiedZipContents = validatePackageZip({
      packageDir: packageDirectory,
      zipPath,
      packageFiles: ['manifest.json', 'popup.html'],
      manifestVersion: '0.3.0',
    });
    assert.ok(modifiedZipContents.errors.includes(
      'ZIP file content differs from the unpacked package: popup.html',
    ));
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('streams exact ZIP-entry comparison for files larger than 64 MiB', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-package-large-entry-'));
  const projectDirectory = path.join(temporaryDirectory, 'typewriter');
  const packageDirectory = path.join(projectDirectory, 'dist');
  const zipPath = path.join(projectDirectory, 'typewriter_0.3.0.zip');
  const entryPath = path.join(packageDirectory, 'large.bin');
  const archiverPath = path.join(REPOSITORY_DIRECTORY, 'scripts/build/create-package-zip.py');
  const entrySize = 64 * 1024 * 1024 + 1024;
  const block = Buffer.alloc(1024 * 1024, 0x61);
  await mkdir(packageDirectory, { recursive: true });
  try {
    const descriptor = openSync(entryPath, 'w');
    try {
      let offset = 0;
      while (offset < entrySize) {
        const bytesToWrite = Math.min(block.length, entrySize - offset);
        offset += writeSync(descriptor, block, 0, bytesToWrite, offset);
      }
    } finally {
      closeSync(descriptor);
    }

    execFileSync('python3', [archiverPath, packageDirectory, zipPath]);
    const matchingPackage = validatePackageZip({
      packageDir: packageDirectory,
      zipPath,
      packageFiles: ['large.bin'],
      manifestVersion: '0.3.0',
    });
    assert.deepEqual(matchingPackage.errors, []);

    const tamperDescriptor = openSync(entryPath, 'r+');
    try {
      writeSync(tamperDescriptor, Buffer.from([0x62]), 0, 1, entrySize - 1);
    } finally {
      closeSync(tamperDescriptor);
    }
    const modifiedPackage = validatePackageZip({
      packageDir: packageDirectory,
      zipPath,
      packageFiles: ['large.bin'],
      manifestVersion: '0.3.0',
    });
    assert.ok(modifiedPackage.errors.includes(
      'ZIP file content differs from the unpacked package: large.bin',
    ));
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('creates byte-identical package ZIPs with normalized archive metadata', async () => {
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-package-deterministic-'));
  const sourceDirectory = path.join(temporaryDirectory, 'dist');
  const firstZipPath = path.join(temporaryDirectory, 'first.zip');
  const secondZipPath = path.join(temporaryDirectory, 'second.zip');
  const archiverPath = path.join(REPOSITORY_DIRECTORY, 'scripts/build/create-package-zip.py');
  try {
    await mkdir(path.join(sourceDirectory, 'assets'), { recursive: true });
    await writeFile(path.join(sourceDirectory, 'assets/main.js'), 'export default 1;\n');
    await writeFile(path.join(sourceDirectory, 'manifest.json'), '{"version":"1.0"}\n');
    await writeFile(path.join(sourceDirectory, '.DS_Store'), 'development metadata');

    execFileSync('python3', [archiverPath, sourceDirectory, firstZipPath]);
    await writeFile(path.join(sourceDirectory, 'assets/main.js'), 'export default 1;\n');
    execFileSync('python3', [archiverPath, sourceDirectory, secondZipPath]);

    assert.deepEqual(readFileSync(firstZipPath), readFileSync(secondZipPath));
    assert.deepEqual(
      execFileSync('unzip', ['-Z1', firstZipPath], { encoding: 'utf8' }).trim().split(/\r?\n/u),
      ['assets/main.js', 'manifest.json'],
    );
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});

test('packaged runtime modules only import packaged files (service worker load failure)', async () => {
  const { validateRuntimeImports } = await import('../scripts/validate-package.mjs');
  const temporaryDirectory = await mkdtemp(path.join(tmpdir(), 'typewriter-runtime-imports-'));
  try {
    // Reproduce the product copy list from the real plugin, plus the files it generates or vendors.
    const pluginSource = readFileSync(path.join(REPOSITORY_DIRECTORY, 'scripts/build/product-runtime-plugin.mjs'), 'utf8');
    const copied = [...pluginSource.matchAll(/'src\/runtime\/([\w.-]+\.(?:js|mjs))'/g)].map((match) => match[1]);
    assert.ok(copied.includes('dictionary-host.js'));
    await mkdir(path.join(temporaryDirectory, 'runtime/vendor'), { recursive: true });
    for (const name of copied) {
      await writeFile(
        path.join(temporaryDirectory, 'runtime', name),
        readFileSync(path.join(REPOSITORY_DIRECTORY, 'src/runtime', name)),
      );
    }
    await writeFile(path.join(temporaryDirectory, 'runtime/dictionary-build-info.js'), 'export const X = 1;\n');
    await writeFile(path.join(temporaryDirectory, 'runtime/vendor/sqlite3.mjs'), 'export default 1;\n');
    const files = [...copied.map((name) => `runtime/${name}`), 'runtime/dictionary-build-info.js', 'runtime/vendor/sqlite3.mjs', 'dictionary.sqlite'];

    // Every module the extension copies must have all of its relative imports copied too.
    assert.deepEqual(validateRuntimeImports(temporaryDirectory, files), []);

    // Control: a module whose import is not packaged is rejected.
    const missing = files.filter((file) => file !== 'runtime/dictionary-contract.js');
    assert.ok(validateRuntimeImports(temporaryDirectory, missing).some((error) => error.includes('./dictionary-contract.js')));
    await writeFile(path.join(temporaryDirectory, 'runtime/sqlite-query.js'), "import x from '../domain/relation-groups.js';\n");
    assert.ok(validateRuntimeImports(temporaryDirectory, files).some((error) => error.includes('../domain/relation-groups.js')));

    // Every reference form is checked, for a packaged target (pass) and a missing one (fail).
    const forms = {
      'static default': (target) => `import value from '${target}';\n`,
      'multi-line named': (target) => `import {\n  a,\n  b,\n} from '${target}';\n`,
      'side effect': (target) => `import '${target}';\n`,
      'export from': (target) => `export { a } from '${target}';\n`,
      'export star': (target) => `export * from "${target}";\n`,
      'dynamic': (target) => `const module = await import("${target}");\n`,
      'dynamic template literal': (target) => `const module = await import(\`${target}\`);\n`,
      'dynamic with options': (target) => `const module = await import('${target}', { with: { type: 'json' } });\n`,
      'dynamic spaced': (target) => `const module = await import( '${target}' );\n`,
      'new URL': (target) => `const url = new URL('${target}', import.meta.url);\n`,
      'new URL location': (target) => `const url = new URL('${target}', self.location.href);\n`,
    };
    for (const [name, write] of Object.entries(forms)) {
      await writeFile(path.join(temporaryDirectory, 'runtime/sqlite-query.js'), write('./protocol.js'));
      assert.deepEqual(validateRuntimeImports(temporaryDirectory, files), [], `${name}: packaged target`);
      await writeFile(path.join(temporaryDirectory, 'runtime/sqlite-query.js'), write('./missing.js'));
      assert.ok(
        validateRuntimeImports(temporaryDirectory, files).some((error) => error.includes('./missing.js')),
        `${name}: missing target`,
      );
    }
    // A dynamic import whose target is computed cannot be verified, so it is rejected.
    for (const code of ["await import(name);", "await import('./' + name);", "await import(`./${name}.js`);"]) {
      await writeFile(path.join(temporaryDirectory, 'runtime/sqlite-query.js'), `${code}\n`);
      assert.ok(
        validateRuntimeImports(temporaryDirectory, files).some((error) => error.includes('cannot be checked statically')),
        code,
      );
    }
    // Comment markers inside strings, templates and regular expressions must not hide real references.
    for (const [name, code] of Object.entries({
      'string with /*': 'const marker = "/*";\nawait import("./missing.js");\n/* */\n',
      'template with /*': 'const marker = `/*`;\nawait import("./missing.js");\n/* */\n',
      'regex with /*': 'const marker = /\\/\\*/;\nawait import("./missing.js");\n/* */\n',
      'string with //': 'const url = "https://example.invalid/";\nawait import("./missing.js");\n',
      'after line comment': '// note\nawait import("./missing.js"); // trailing\n',
    })) {
      await writeFile(path.join(temporaryDirectory, 'runtime/sqlite-query.js'), code);
      assert.ok(
        validateRuntimeImports(temporaryDirectory, files).some((error) => error.includes('./missing.js')),
        name,
      );
    }
    // Reference-shaped text in strings, templates and regular expressions is not a reference.
    await writeFile(
      path.join(temporaryDirectory, 'runtime/sqlite-query.js'),
      [
        'const a = "예: import(\'./missing.js\')";',
        "const b = 'from \"./missing.js\"';",
        'const c = `import("./missing.js") new URL("./missing.js", import.meta.url)`;',
        'const d = /import\\(.\\/missing.js.\\)/;',
        'const e = "// import(\'./missing.js\') /* ./missing.js */";',
        '',
      ].join('\n'),
    );
    assert.deepEqual(validateRuntimeImports(temporaryDirectory, files), []);
    // ...while a real reference next to such text is still found.
    await writeFile(path.join(temporaryDirectory, 'runtime/sqlite-query.js'), 'const a = "import(\'./ok.js\')";\nawait import("./missing.js");\n');
    assert.ok(validateRuntimeImports(temporaryDirectory, files).some((error) => error.includes('./missing.js')));
    // Unparseable runtime code is reported, not silently skipped.
    await writeFile(path.join(temporaryDirectory, 'runtime/sqlite-query.js'), 'const = ;\n');
    assert.ok(validateRuntimeImports(temporaryDirectory, files).some((error) => error.includes('could not be parsed')));
    // Commented-out references are ignored.
    await writeFile(path.join(temporaryDirectory, 'runtime/sqlite-query.js'), "// import x from './missing.js';\n/* import('./missing.js') */\n");
    assert.deepEqual(validateRuntimeImports(temporaryDirectory, files), []);
  } finally {
    await rm(temporaryDirectory, { recursive: true, force: true });
  }
});
