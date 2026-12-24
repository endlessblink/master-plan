import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const readManifest = (name) => JSON.parse(readFileSync(new URL(`../${name}`, import.meta.url), 'utf8'));

test('package, plugin, and marketplace versions match', () => {
  const pkg = readManifest('package.json');
  const plugin = readManifest('.claude-plugin/plugin.json');
  const marketplace = readManifest('.claude-plugin/marketplace.json');
  const entries = marketplace.plugins.filter((entry) => entry.name === 'master-plan');

  assert.equal(typeof pkg.version, 'string', 'package.json must declare a version');
  assert.ok(pkg.version.length > 0, 'package.json version must not be empty');
  assert.equal(entries.length, 1, 'marketplace must contain exactly one master-plan entry');
  assert.equal(plugin.version, pkg.version, 'plugin.json version must match package.json');
  assert.equal(entries[0].version, pkg.version, 'marketplace master-plan version must match package.json');
});
