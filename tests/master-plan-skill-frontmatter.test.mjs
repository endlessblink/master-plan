import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync, existsSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const skillsDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'skills');
const skills = readdirSync(skillsDir, { withFileTypes: true }).filter((d) => d.isDirectory());

test('there is at least one skill', () => {
  assert.ok(skills.length > 0);
});

for (const dir of skills) {
  test(`skill ${dir.name} has name and description frontmatter`, () => {
    const file = join(skillsDir, dir.name, 'SKILL.md');
    assert.ok(existsSync(file), 'SKILL.md is missing');
    const m = readFileSync(file, 'utf8').match(/^---\r?\n([\s\S]*?)\r?\n---/);
    assert.ok(m, 'frontmatter block is missing');
    const fm = m[1];
    const name = fm.match(/^name:\s*(.+)$/m);
    const desc = fm.match(/^description:\s*(.+)$/m);
    assert.ok(name && name[1].trim(), 'name is missing or empty');
    assert.equal(name[1].trim(), dir.name, 'name must match the folder');
    assert.ok(desc && desc[1].trim(), 'description is missing or empty');
  });
}
