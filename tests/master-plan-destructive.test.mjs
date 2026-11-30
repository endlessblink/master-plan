import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-destructive-home-'));
test.after(() => fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }));
const base = process.env.MASTER_PLAN_TEST_BOARD || path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../board');
const { openBoard } = await import(path.join(base, 'board.mjs'));
const git = (cwd, ...args) => {
  const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr); return r.stdout.trim();
};
function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-destructive-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = path.join(root, 'project'), home = path.join(root, 'home');
  fs.mkdirSync(main); fs.mkdirSync(home);
  git(main, 'init', '-qb', 'main'); git(main, 'config', 'user.name', 'Test'); git(main, 'config', 'user.email', 'test@example.invalid');
  fs.writeFileSync(path.join(main, 'tracked.txt'), 'keep\n'); git(main, 'add', '.'); git(main, 'commit', '-qm', 'initial');
  const own = path.join(root, 'own'); git(main, 'worktree', 'add', '-qb', 'own', own);
  const b = openBoard({ cwd: own }); b.claim({ owner: 'builder', session: 'mine', worktree: own, task: 'S2.123' }); b.close();
  const run = (tool, input, cwd = own) => spawnSync(process.execPath, [path.join(base, 'hooks/pre-tool.mjs')], {
    encoding: 'utf8', env: { ...process.env, HOME: home, MASTER_PLAN_GATE: 'on' },
    input: JSON.stringify({ hook_event_name: 'PreToolUse', session_id: 'mine', cwd, tool_name: tool, tool_input: input }),
  });
  return { root, main, own, run };
}

test('destructive git commands are refused everywhere while dry runs and quoted text stay readable', (t) => {
  const p = fixture(t);
  for (const cwd of [p.own, p.main, p.root]) {
    for (const command of ['git reset --hard', 'git clean -fd', 'git clean -f -- -notes', 'git clean --force', 'git push --force', 'git push -f origin own', 'git push --force-with-lease', 'git push origin +HEAD:main', '/usr/bin/git reset --hard', 'env git clean -df', 'bash -lc "git reset --hard"']) {
      const r = p.run('Bash', { command }, cwd);
      assert.equal(r.status, 2, `${cwd}: ${command}: ${r.stdout}`);
      assert.match(r.stderr, /destructive|discard|force/i);
    }
    for (const command of ['git status', 'git clean -nd', 'git clean -nfd', 'git push --dry-run --force', 'echo "git reset --hard"']) {
      assert.equal(p.run('Bash', { command }, cwd).status, 0, command);
    }
  }
});

test('recursive force removal cannot remove tracked work or a project parent', (t) => {
  const p = fixture(t);
  for (const target of [p.own, path.join(p.own, 'tracked.txt'), p.root]) {
    const r = p.run('exec_command', { cmd: `rm -rf '${target}'` });
    assert.equal(r.status, 2, target); assert.match(r.stderr, /tracked|destructive/i);
  }
  assert.equal(fs.readFileSync(path.join(p.own, 'tracked.txt'), 'utf8'), 'keep\n');
  assert.equal(p.run('Bash', { command: 'rm -rf build-cache' }).status, 0);
});

test('claimed agents may use scratch while repository writes stay confined without symlink escapes', (t) => {
  const p = fixture(t);
  fs.symlinkSync(p.main, path.join(p.own, 'escape'), 'dir');
  for (const file of [path.join(p.main, 'new.txt'), path.join(p.own, 'escape', 'new.txt')]) {
    const r = p.run('Write', { file_path: file });
    assert.equal(r.status, 2, file); assert.match(r.stderr, /claimed folder|own folder/i);
  }
  for (const cmd of [`touch '${p.main}/new.txt'`, `cp tracked.txt '${p.main}/new.txt'`, `cd '${p.main}' && touch new.txt`, `printf x >'${p.main}/new.txt'`]) {
    assert.equal(p.run('Bash', { command: cmd }).status, 2, cmd);
  }
  assert.equal(p.run('Write', { file_path: path.join(p.own, 'new', 'file.txt') }).status, 0);
  assert.equal(p.run('Write', { file_path: path.join(p.root, 'scratch.txt') }).status, 0, 'non-repository scratch is allowed');
  assert.equal(p.run('Bash', { command: `printf x > '${p.root}/scratch.txt'` }).status, 0);
  fs.symlinkSync(p.main, path.join(p.root, 'scratch-link'), 'dir');
  assert.equal(p.run('Write', { file_path: path.join(p.root, 'scratch-link', 'new.txt') }).status, 2, 'scratch symlink cannot enter another repository');
  assert.equal(p.run('Bash', { command: `cp '${p.main}/tracked.txt' local.txt` }).status, 0);
  assert.equal(p.run('Bash', { command: `cat '${p.main}/tracked.txt'` }).status, 0);
  assert.equal(p.run('Bash', { command: `echo '>' '${p.main}/new.txt'` }).status, 0, 'quoted redirect is text');
  assert.equal(p.run('Bash', { command: `git -C '${p.main}' commit -am change` }).status, 2, 'git writes outside the claim too');
  assert.equal(p.run('Bash', { command: `cp -t'${p.main}' tracked.txt` }).status, 2, 'attached target-directory option');
  assert.equal(p.run('Write', { file_path: path.join(p.main, 'new.txt') }, p.root).status, 2, 'claim follows the session outside git');
});

test('connected shell names and nested env wrappers keep the same destructive checks', (t) => {
  const p = fixture(t);
  for (const command of ['env -u FOO git reset --hard', 'env --unset=FOO git clean -fd', 'command env git push --force', "lean-ctx -c 'git reset --hard'", 'rtk git clean -fd']) {
    assert.equal(p.run('mcp__lean_ctx__ctx_shell', { command }).status, 2, command);
  }
});
