import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const done = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', 'skills', 'done', 'SKILL.md'), 'utf8');
const steps = [...done.matchAll(/^### Step (\d+): (.+)$/gm)].map((m) => ({ n: Number(m[1]), title: m[2], at: m.index }));

test('/done asks for regression tests after running the tests and before the commit', () => {
  const at = (words) => steps.findIndex((s) => words.test(s.title));
  const [run, write, commit] = [at(/^Run Tests/), at(/Regression Tests/), at(/^Commit/)];
  assert.ok(run >= 0 && write > run && commit > write, steps.map((s) => s.title).join(' | '));
  const body = done.slice(steps[write].at, steps[write + 1].at);
  assert.match(body, /fails against the old behavior and passes with the fix/);
  assert.match(body, /never commit red tests/);
});

test('the steps of /done are numbered in order, and every part belongs to its step', () => {
  assert.deepEqual(steps.map((s) => s.n), steps.map((_, i) => i + 1));
  steps.forEach((s, i) => {
    const body = done.slice(s.at, steps[i + 1]?.at);
    const parts = [...body.matchAll(/^#### (\d+)([a-z])\./gm)];
    parts.forEach((p, k) => assert.equal(p[1] + p[2], `${s.n}${String.fromCharCode(97 + k)}`));
  });
  for (const m of done.matchAll(/\(Step (\d+)\)/g)) assert.ok(Number(m[1]) <= steps.length);
});
