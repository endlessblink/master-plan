import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../board');
process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-helper-home-'));
test.after(() => fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }));
const { openBoard } = await import(path.join(dir, 'board.mjs'));
function fixture(t) {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-helper-'));
  t.after(() => fs.rmSync(cwd, { recursive: true, force: true }));
  const git = (...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr); };
  git('init', '-qb', 'main'); git('config', 'user.name', 'Test'); git('config', 'user.email', 'test@example.invalid');
  fs.writeFileSync(path.join(cwd, 'a'), 'a'); git('add', '.'); git('commit', '-qm', 'initial');
  const door = (args, input = {}, env = {}) => spawnSync(process.execPath, [path.join(dir, 'door.mjs'), 'helper', ...args], { cwd, encoding: 'utf8', input: JSON.stringify(input), env: { ...process.env, MASTER_PLAN_SESSION: '', CODEX_THREAD_ID: 'child-session', CLAUDE_CODE_SESSION_ID: 'parent-session', ...env } });
  const board = openBoard({ cwd }); t.after(() => board.close());
  return { cwd, door, board };
}
const start = ['start', '--request', 'request-1', '--owner', 'test helper', '--task', 'S2.123'];
const receipt = { session: 'child-session', resultRef: 'record://fixture/result-1', resultDigest: 'a'.repeat(64), runEnded: true };

test('helper start claims through the door using its own provider session and retries are idempotent', (t) => {
  const p = fixture(t), first = p.door(start);
  assert.equal(first.status, 0, first.stderr || first.stdout);
  assert.equal(p.board.openClaims().length, 1);
  assert.equal(p.board.openClaims()[0].session, 'child-session');
  assert.equal(p.door(start).status, 0);
  assert.equal(p.board.openClaims().length, 1);
});

test('a recorded result and actual ended run release exactly that helper claim; retries are safe', (t) => {
  const p = fixture(t); assert.equal(p.door(start).status, 0);
  const finish = ['finish', '--request', 'request-1'];
  assert.notEqual(p.door(finish, { ...receipt, runEnded: false }).status, 0);
  assert.notEqual(p.door(finish, { ...receipt, resultRef: '' }).status, 0);
  assert.notEqual(p.door(finish, { ...receipt, session: 'parent-session' }).status, 0);
  assert.equal(p.board.openClaims().length, 1);
  assert.equal(p.door(finish, receipt).status, 0);
  assert.equal(p.board.openClaims().length, 0);
  assert.equal(p.door(finish, receipt).status, 0);
  assert.notEqual(p.door(finish, { ...receipt, resultDigest: 'b'.repeat(64) }).status, 0);
  assert.equal(p.board.record('helper-run', 'request-1').state, 'released');
});

test('helper admission cannot borrow another agent claim and a stale finish cannot release a replacement', (t) => {
  const p = fixture(t);
  p.board.claim({ owner: 'other', session: 'other-session', worktree: p.cwd, branch: 'main' });
  assert.notEqual(p.door(start).status, 0);
  assert.equal(p.board.record('helper-run', 'request-1'), null);
  p.board.release({ owner: 'other', worktree: p.cwd, how: 'let-go' });
  assert.equal(p.door(start).status, 0);
  const claim = p.board.openClaims()[0];
  p.board.release({ owner: claim.owner, worktree: p.cwd, how: 'let-go' });
  const next = p.board.claim({ owner: claim.owner, session: claim.session, worktree: p.cwd, branch: 'main' });
  assert.notEqual(p.door(['finish', '--request', 'request-1'], receipt).status, 0);
  assert.equal(p.board.openClaims()[0].id, next.id);
});

test('failed durable lifecycle recording rolls back both claim and release', async (t) => {
  const p = fixture(t), { startHelper, finishHelper } = await import(path.join(dir, 'helper-lifecycle.mjs'));
  const write = p.board.setRecord;
  p.board.setRecord = (...args) => { write(...args); throw Error('simulated storage failure'); };
  assert.throws(() => startHelper(p.board, { request: 'atomic', owner: 'helper', session: 'child-session' }), /storage failure/);
  assert.equal(p.board.openClaims().length, 0);
  assert.equal(p.board.record('helper-run', 'atomic'), null);
  p.board.setRecord = write;
  const run = startHelper(p.board, { request: 'atomic', owner: 'helper', session: 'child-session' });
  p.board.setRecord = (...args) => { write(...args); throw Error('simulated storage failure'); };
  assert.throws(() => finishHelper(p.board, { request: 'atomic', receipt }), /storage failure/);
  assert.equal(p.board.openClaims()[0].id, run.claimId);
  assert.equal(p.board.record('helper-run', 'atomic').state, 'started');
});

test('helper refuses an inherited override that disagrees with its actual provider session', (t) => {
  const p = fixture(t), result = p.door(start, {}, { MASTER_PLAN_SESSION: 'parent-session' });
  assert.notEqual(result.status, 0);
  assert.equal(p.board.openClaims().length, 0);
});
