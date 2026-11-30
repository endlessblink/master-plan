// S2.123 phase 3, the git floor (R-37036): the layer that holds for ANY agent, also one with no hook system, because it sits in git
// itself (git's reference-transaction hook, shared by every worktree of the repository). It protects history, not files: a held
// branch cannot be moved or deleted, and nothing is stashed out of a held worktree, by anyone but the holder. Every test runs plain
// git, the way a person or a hookless agent would, against a throwaway repository and a throwaway home.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-home-'));
delete process.env.MASTER_PLAN_BOARD;
const HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-floor-home-'));
test.after(() => { fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }); fs.rmSync(HOME, { recursive: true, force: true }); });
const here = path.dirname(fileURLToPath(import.meta.url));
const dir = path.resolve(here, '../board');
const door = path.join(dir, 'door.mjs'), floor = path.join(dir, 'hooks/git-floor.mjs');
const board = await import(path.join(dir, 'board.mjs'));

// Plain git from outside any agent: no agent's session markers, a throwaway home (so the real machine-wide switch never decides a test).
const outside = (extra = {}) => {
  return { PATH: `${path.dirname(process.execPath)}:/usr/bin:/bin`, HOME,
    MASTER_PLAN_HOME: process.env.MASTER_PLAN_HOME, MASTER_PLAN_FLOOR: floor,
    GIT_CONFIG_NOSYSTEM: '1', GIT_CONFIG_GLOBAL: path.join(HOME, 'empty-gitconfig'), ...extra };
};
const raw = (cwd, args, extra) => spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8', env: outside(extra) });
const git = (cwd, ...args) => { const r = raw(cwd, args); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
const doorRun = (cwd, ...args) => spawnSync(process.execPath, [door, ...args], { encoding: 'utf8', cwd, env: outside() });
function project(t, { on = true } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-floor-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = fs.realpathSync(fs.mkdirSync(path.join(root, 'proj'), { recursive: true }) || path.join(root, 'proj'));
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n'); fs.writeFileSync(path.join(main, 'MASTER_PLAN.md'), '# plan\n');
  git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  const wt = path.join(main, '.worktrees', 'piece'), elsewhere = path.join(main, '.worktrees', 'other');
  git(main, 'worktree', 'add', '-q', '-b', 'piece', wt); git(main, 'worktree', 'add', '-q', '-b', 'other', elsewhere);
  if (on) { const r = doorRun(main, 'floor', 'on'); assert.equal(r.status, 0, r.stderr + r.stdout); }
  return { main, wt, elsewhere };
}
const hold = (p, fields) => { const b = board.openBoard({ cwd: p.main }); try { return b.claim({ now: Date.now(), ...fields }); } finally { b.close(); } };
const commitIn = (wt, extra) => { fs.writeFileSync(path.join(wt, 'a.txt'), `changed ${Math.random()}\n`); return raw(wt, ['commit', '-qam', 'theirs'], extra); };

test('a plain git commit into a worktree someone else holds is refused, naming the holder, and the branch does not move', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.123', owner: 'bot-core builder', session: 's-builder', worktree: p.wt, branch: 'piece' });
  const tip = git(p.main, 'rev-parse', 'piece');
  const r = commitIn(p.wt);
  assert.notEqual(r.status, 0, 'refused');
  assert.match(r.stderr, /Refused/); assert.match(r.stderr, /bot-core builder/); assert.match(r.stderr, /S2\.123/);
  assert.equal(git(p.main, 'rev-parse', 'piece'), tip, 'the held branch did not move');
  assert.equal(commitIn(p.elsewhere).status, 0, 'a worktree nobody holds is free');
});

test('the holder is known by its own session marker and commits as always', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.123', owner: 'bot-core builder', session: 's-builder', worktree: p.wt, branch: 'piece' });
  assert.equal(commitIn(p.wt, { CLAUDE_CODE_SESSION_ID: 's-builder' }).status, 0, 'Claude Code');
  assert.equal(commitIn(p.wt, { CODEX_THREAD_ID: 's-builder' }).status, 0, 'Codex');
  assert.equal(commitIn(p.wt, { MASTER_PLAN_SESSION: 's-builder' }).status, 0, 'any agent that names itself');
  assert.notEqual(commitIn(p.wt, { CLAUDE_CODE_SESSION_ID: 's-someone-else' }).status, 0, 'another session standing in that worktree is not its holder');
});

test('a held branch cannot be moved or deleted from another worktree, by any git command', (t) => {
  const p = project(t);
  hold(p, { task: 'T', owner: 'codex builder', session: 's-codex', worktree: p.wt, branch: 'piece' });
  git(p.elsewhere, 'commit', '-q', '--allow-empty', '-m', 'ahead');
  const tip = git(p.main, 'rev-parse', 'piece');
  // (git itself already refuses a push, fetch or branch -f onto a checked-out branch; these are the ways around that.)
  for (const args of [['update-ref', 'refs/heads/piece', 'other'], ['update-ref', '-d', 'refs/heads/piece']]) {
    const r = raw(p.elsewhere, args);
    assert.notEqual(r.status, 0, `git ${args.join(' ')} is refused`);
    assert.match(r.stderr, /codex builder/, `git ${args.join(' ')} names the holder`);
  }
  assert.equal(git(p.main, 'rev-parse', 'piece'), tip);
  git(p.main, 'branch', 'spare', 'piece');
  hold(p, { task: 'T2', owner: 'antigravity', branch: 'spare' });
  assert.notEqual(raw(p.main, ['branch', '-D', 'spare']).status, 0, 'deleting a held branch is refused');
  assert.notEqual(raw(p.main, ['branch', '-f', 'spare', 'main']).status, 0, 'forcing a held branch elsewhere is refused');
  assert.equal(git(p.main, 'rev-parse', 'spare'), tip);
});

test('a Codex child cannot use an inherited Claude marker to move its parents held branch', (t) => {
  const p = project(t);
  hold(p, { owner: 'parent', session: 'claude-parent', worktree: p.wt, branch: 'piece' });
  const tip = git(p.main, 'rev-parse', 'piece');
  const r = commitIn(p.wt, { CLAUDE_CODE_SESSION_ID: 'claude-parent', CODEX_THREAD_ID: 'codex-child' });
  assert.notEqual(r.status, 0);
  assert.equal(git(p.main, 'rev-parse', 'piece'), tip);
});

test('a stash out of a held worktree is refused and its files stay as they were', (t) => {
  const p = project(t);
  hold(p, { task: 'T', owner: 'bot-core builder', session: 's-builder', worktree: p.wt, branch: 'piece' });
  fs.writeFileSync(path.join(p.wt, 'a.txt'), 'the holder is in the middle of this\n');
  const r = raw(p.wt, ['stash', 'push', '-m', 'someone tidying up']);
  assert.notEqual(r.status, 0, 'refused');
  assert.match(r.stderr, /bot-core builder/);
  assert.equal(fs.readFileSync(path.join(p.wt, 'a.txt'), 'utf8'), 'the holder is in the middle of this\n', 'the uncommitted work is still there');
  fs.writeFileSync(path.join(p.elsewhere, 'a.txt'), 'mine\n');
  assert.equal(raw(p.elsewhere, ['stash', 'push']).status, 0, 'a stash in a free worktree works');
});

test('a sessionless reservation refuses commits until its named owner binds a session', (t) => {
  const p = project(t);
  hold(p, { task: 'T', owner: 'hookless agent', worktree: p.wt, branch: 'piece' });
  assert.notEqual(commitIn(p.wt).status, 0, 'standing in a reservation does not own it');
  hold(p, { owner: 'hookless agent', session: 'bound-helper', worktree: p.wt, branch: 'piece' });
  assert.equal(commitIn(p.wt, { MASTER_PLAN_SESSION: 'bound-helper' }).status, 0, 'the bound owner commits');
  const r = raw(p.elsewhere, ['update-ref', 'refs/heads/piece', 'other']);
  assert.notEqual(r.status, 0, 'from another worktree its branch is still protected');
  assert.match(r.stderr, /hookless agent/);
});

test('fail-open: a dead holder, the off switches, a missing or broken guard never stop git', (t) => {
  const p = project(t);
  hold(p, { task: 'T', owner: 'gone builder', session: 's-gone', worktree: p.wt, branch: 'piece', now: Date.now() - 31 * 60_000 });
  const stale = commitIn(p.wt);
  assert.equal(stale.status, 0, 'a claim with no sign of life for 30 minutes blocks nobody');
  assert.match(stale.stderr, /gone builder/, 'and git says so');
  hold(p, { task: 'T', owner: 'live builder', session: 's-live', worktree: p.elsewhere, branch: 'other' });
  assert.notEqual(commitIn(p.elsewhere).status, 0, 'a live claim refuses (control)');
  assert.equal(commitIn(p.elsewhere, { MASTER_PLAN_GATE: 'off' }).status, 0, 'off for one command');
  fs.mkdirSync(path.join(HOME, '.config', 'master-plan'), { recursive: true });
  fs.writeFileSync(path.join(HOME, '.config', 'master-plan', 'gate.off'), 'off\n');
  assert.equal(commitIn(p.elsewhere).status, 0, 'the machine-wide switch');
  fs.rmSync(path.join(HOME, '.config', 'master-plan', 'gate.off'));
  assert.notEqual(commitIn(p.elsewhere).status, 0, 'and on again');
  assert.equal(commitIn(p.elsewhere, { MASTER_PLAN_FLOOR: path.join(HOME, 'not-there.mjs') }).status, 0, 'the guard is not installed: git works');
  const broken = path.join(HOME, 'broken.mjs'); fs.writeFileSync(broken, 'this is not javascript (\n');
  assert.equal(commitIn(p.elsewhere, { MASTER_PLAN_FLOOR: broken }).status, 0, 'the guard itself is broken: git works');
  const junk = path.join(HOME, 'junk.db'); fs.writeFileSync(junk, 'not a database, not at all, '.repeat(200));
  const unread = commitIn(p.elsewhere, { MASTER_PLAN_BOARD: junk });
  assert.equal(unread.status, 0, 'an unreadable board lets it through');
  assert.match(unread.stderr, /could not check/, 'with one visible line');
  const slow = commitIn(p.elsewhere, { MASTER_PLAN_HOOK_TEST_STALL_MS: '900', MASTER_PLAN_HOOK_TIMEOUT_MS: '200' });
  assert.equal(slow.status, 0, 'slower than its limit lets it through');
  assert.match(slow.stderr, /could not check/);
});

test('the door installs the floor once for every worktree, never over someone else\'s hook, and takes only its own away', (t) => {
  const p = project(t, { on: false });
  const hooks = path.join(p.main, '.git', 'hooks'), file = path.join(hooks, 'reference-transaction');
  assert.match(doorRun(p.wt, 'floor', 'status').stdout, /not installed/);
  const on = doorRun(p.wt, 'floor', 'on');   // from a linked worktree: it lands in the shared git folder
  assert.equal(on.status, 0, on.stderr);
  assert.ok(fs.existsSync(file), 'one hook in the repository\'s shared hooks folder');
  assert.match(doorRun(p.elsewhere, 'floor', 'status').stdout, /^installed/m);
  assert.equal(doorRun(p.main, 'floor', 'on').status, 0, 'installing again is harmless');
  assert.equal(doorRun(p.main, 'floor', 'off').status, 0);
  assert.ok(!fs.existsSync(file), 'off removes it');
  fs.mkdirSync(hooks, { recursive: true }); fs.writeFileSync(file, '#!/bin/sh\n# the project\'s own hook\nexit 0\n', { mode: 0o755 });
  const refused = doorRun(p.main, 'floor', 'on');
  assert.notEqual(refused.status, 0, 'a hook that is not ours is never overwritten');
  assert.match(fs.readFileSync(file, 'utf8'), /the project's own hook/);
  assert.notEqual(doorRun(p.main, 'floor', 'off').status, 0, 'and never removed');
  assert.ok(fs.existsSync(file));
});

test('the holder\'s own git steps are its sign of life', (t) => {
  const p = project(t);
  const old = Date.now() - 20 * 60_000;
  hold(p, { task: 'T', owner: 'codex builder', session: 's-codex', worktree: p.wt, branch: 'piece', now: old });
  assert.equal(commitIn(p.wt, { CODEX_THREAD_ID: 's-codex' }).status, 0);
  const b = board.openBoard({ cwd: p.main });
  try { assert.ok(b.openClaims()[0].seen > old + 60_000, 'seen now'); } finally { b.close(); }
});
