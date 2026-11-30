import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { openBoard } from '../board/board.mjs';

const code = fileURLToPath(new URL('../board/', import.meta.url));
function fixture(t) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'board-session-safety-'));
  const env = { PATH: `${path.dirname(process.execPath)}:/usr/bin:/bin`, HOME: home, MASTER_PLAN_HOME: path.join(home, 'board'), GIT_CONFIG_GLOBAL: '/dev/null', GIT_CONFIG_NOSYSTEM: '1' };
  const repo = path.join(home, 'repo'); fs.mkdirSync(repo);
  assert.equal(spawnSync('git', ['init', '-q', '-b', 'main', repo], { env }).status, 0);
  const old = process.env.MASTER_PLAN_HOME; process.env.MASTER_PLAN_HOME = env.MASTER_PLAN_HOME;
  t.after(() => { if (old === undefined) delete process.env.MASTER_PLAN_HOME; else process.env.MASTER_PLAN_HOME = old; fs.rmSync(home, { recursive: true, force: true }); });
  const b = openBoard({ cwd: repo }); t.after(() => b.close());
  const run = (file, args = [], options = {}) => spawnSync(process.execPath, [path.join(code, file), ...args], { cwd: repo, env, encoding: 'utf8', timeout: 10000, ...options });
  const pre = (session, file, cwd = repo) => run('hooks/pre-tool.mjs', [], { input: JSON.stringify({ cwd, session_id: session, tool_name: 'Write', tool_input: { file_path: file } }) });
  return { home, env, repo, b, run, pre };
}

test('an owner label alone cannot bind a delegated claim to the manager session', t => {
  const f = fixture(t), env = { ...f.env, CLAUDE_CODE_SESSION_ID: 'manager-session' };
  const r = f.run('door.mjs', ['claim', '--owner', 'codex builder'], { env });
  assert.notEqual(r.status, 0, 'ambiguous claim must be refused before storing it');
  assert.match(r.stderr, /--self/);
  assert.equal(f.b.openClaims().length, 0);
  const own = f.run('door.mjs', ['claim', '--self', '--owner', 'manager'], { env });
  assert.equal(own.status, 0, own.stderr);
  assert.equal(f.b.openClaims()[0].session, 'manager-session');
});

test('a claim cannot name another session, and no marker never grants ownership', t => {
  const f = fixture(t);
  const delegated = f.run('door.mjs', ['claim', '--owner', 'worker', '--session', 'worker-session', '--self'], { env: { ...f.env, CLAUDE_CODE_SESSION_ID: 'manager-session' } });
  assert.notEqual(delegated.status, 0); assert.match(delegated.stderr, /calling session/);
  const unbound = f.run('door.mjs', ['claim', '--self', '--owner', 'worker']);
  assert.notEqual(unbound.status, 0); assert.match(unbound.stderr, /session marker/);
  assert.equal(f.b.openClaims().length, 0);
});

test('a sessionless reservation owns nobody and is not refreshed by visiting sessions', t => {
  const f = fixture(t), since = Date.now() - 1000;
  const claim = f.b.claim({ owner: 'reserved worker', worktree: f.repo, branch: 'main', now: since });
  const scratch = f.pre('visitor', path.join(f.home, 'private.log'));
  assert.equal(scratch.status, 0, scratch.stderr);
  assert.equal(f.pre('visitor', path.join(f.repo, 'code.mjs')).status, 2);
  assert.equal(f.b.openClaims()[0].seen, since);
  f.run('hooks/post-tool.mjs', [], { input: JSON.stringify({ cwd: f.repo, session_id: 'visitor' }) });
  assert.equal(f.b.record('snapshot', String(claim.id)), null);
  const floor = f.run('hooks/git-floor.mjs', ['prepared'], { env: { ...f.env, MASTER_PLAN_SESSION: 'visitor' }, input: `${'0'.repeat(40)} ${'1'.repeat(40)} refs/heads/main\n` });
  assert.equal(floor.status, 3, floor.stderr);
  f.b.claim({ owner: 'reserved worker', session: 'worker-session', worktree: f.repo, branch: 'main' });
  assert.equal(f.pre('worker-session', path.join(f.repo, 'code.mjs')).status, 0);
});

test('a bound holder may write private scratch but not a different repository or a symlink into one', t => {
  const f = fixture(t);
  f.b.claim({ owner: 'builder', session: 'builder-session', worktree: f.repo });
  assert.equal(f.pre('builder-session', path.join(f.home, 'scratch', 'check.log')).status, 0);
  assert.equal(f.pre('builder-session', path.join(f.home, '.codex', 'notes.json')).status, 0);
  const other = path.join(f.home, 'other'); fs.mkdirSync(other);
  assert.equal(spawnSync('git', ['init', '-q', other], { env: f.env }).status, 0);
  assert.equal(f.pre('builder-session', path.join(other, 'file')).status, 2);
  fs.symlinkSync(other, path.join(f.home, 'scratch-link'));
  assert.equal(f.pre('builder-session', path.join(f.home, 'scratch-link', 'file')).status, 2);
});

test('shell paths expand without inventing a literal variable path in a held folder', t => {
  const f = fixture(t);
  f.b.claim({ owner: 'builder', session: 'builder-session', worktree: f.repo });
  const shell = command => f.run('hooks/pre-tool.mjs', [], { input: JSON.stringify({ cwd: f.repo, session_id: 'visitor', tool_name: 'Bash', tool_input: { command } }) });
  assert.equal(shell(`L='${f.home}'; echo checked > "$L/private-check.log"`).status, 0);
  const unknown = shell('echo checked > "$L/private-check.log"');
  assert.equal(unknown.status, 0, unknown.stderr);
  assert.match(unknown.stdout, /Shell path not checked/);
  assert.equal(shell(`L='${f.repo}'; touch "$L/code.mjs"`).status, 2);
  assert.equal(shell(`L='${f.repo}'; git -C "$L" stash`).status, 2);
  assert.equal(shell(`L='${f.repo}'; cd "$L"; git commit -m fixture`).status, 2);
  assert.equal(shell("touch '$L/code.mjs'").status, 2, 'single quotes name a genuine literal path');
  const unknownCwd = shell('cd "$UNKNOWN" && touch relative.log');
  assert.equal(unknownCwd.status, 0, unknownCwd.stderr);
  assert.match(unknownCwd.stdout, /Shell path not checked/);
  assert.equal(shell(`cd "$UNKNOWN"; touch '${f.repo}/code.mjs'`).status, 2, 'known absolute writes still checked after unknown cd');
});
