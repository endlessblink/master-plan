// S2.123, the manager's two conditions before these hooks sit in front of every tool call on the machine (R-36741, R-36742):
// 1. A dead holder (crashed, closed or replaced session) never blocks everyone: a claim with no sign of life for 30 minutes is stale,
//    the hooks stop refusing against it and say so, and taking it over is explicit and recorded on the board.
// 2. The guard never blocks by failing: an error, an unreadable board or a slow hook lets the call through with one visible line; one
//    switch (MASTER_PLAN_GATE=off, or a machine-wide off file) turns every refusal off at once.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

// The board lives in the user's home data folder (MASTER_PLAN_HOME); these tests use a throwaway one, never the real one.
process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-home-'));
test.after(() => fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }));
const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../board');
const board = await import(path.join(dir, 'board.mjs'));
const preTool = path.join(dir, 'hooks/pre-tool.mjs'), door = path.join(dir, 'door.mjs');
const M = 60_000;
const git = (cwd, ...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
function project(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-safe-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = path.join(root, 'proj'), home = path.join(root, 'home');
  fs.mkdirSync(main); fs.mkdirSync(home);
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n'); git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  const wt = path.join(main, '.worktrees', 'piece'), other = path.join(main, '.worktrees', 'other');
  git(main, 'worktree', 'add', '-q', '-b', 'piece', wt); git(main, 'worktree', 'add', '-q', '-b', 'other', other);
  return { main, wt, other, home };
}
const env = (p, extra = {}) => { const e = { ...process.env, HOME: p.home, ...extra }; for (const key of ['MASTER_PLAN_GATE', 'MASTER_PLAN_SESSION', 'CODEX_THREAD_ID', 'CLAUDE_CODE_SESSION_ID']) delete e[key]; delete e.NODE_TEST_CONTEXT; return { ...e, ...extra }; };
const writeInto = (p, file, { session = 's-other', extra = {} } = {}) => spawnSync(process.execPath, [preTool], { encoding: 'utf8', env: env(p, extra),
  input: JSON.stringify({ hook_event_name: 'PreToolUse', session_id: session, cwd: p.other, worktree: p.other, tool_name: 'Write', tool_input: { file_path: file, content: 'x' } }) });
const said = (r) => { try { return JSON.parse(r.stdout || '{}').systemMessage || ''; } catch { return ''; } };
const holdAt = (p, seenMinutesAgo) => {
  const b = board.openBoard({ cwd: p.main });
  try { return b.claim({ task: 'S2.120', owner: 'bot-core builder', session: 's-builder', worktree: p.wt, now: Date.now() - seenMinutesAgo * M }); } finally { b.close(); }
};

test('a holder with no sign of life for 30 minutes no longer blocks anyone, and the agent is told why', (t) => {
  const p = project(t);
  holdAt(p, 31);
  const r = writeInto(p, path.join(p.wt, 'x.txt'));
  assert.equal(r.status, 0, 'a stale claim never refuses');
  assert.match(said(r), /bot-core builder/); assert.match(said(r), /stale|no sign of life/i); assert.match(said(r), /take.?over/i);
  const fresh = project(t); holdAt(fresh, 5);
  assert.equal(writeInto(fresh, path.join(fresh.wt, 'x.txt')).status, 2, 'a live claim still refuses');
});

test('the holder\'s own tool calls are its sign of life', (t) => {
  const p = project(t);
  holdAt(p, 29);
  const own = spawnSync(process.execPath, [preTool], { encoding: 'utf8', env: env(p), input: JSON.stringify({ hook_event_name: 'PreToolUse',
    session_id: 's-builder', cwd: p.wt, worktree: p.wt, tool_name: 'Read', tool_input: { file_path: path.join(p.wt, 'a.txt') } }) });
  assert.equal(own.status, 0);
  const b = board.openBoard({ cwd: p.main }); t.after(() => b.close());
  assert.ok(Date.now() - b.openClaims()[0].seen < M, 'seen is refreshed by the holder\'s own call');
});

test('taking over a dead holder\'s claim is explicit and recorded; a live claim cannot be taken over', (t) => {
  const p = project(t);
  holdAt(p, 45);
  const run = (...args) => spawnSync(process.execPath, [door, ...args], { cwd: p.other, encoding: 'utf8', env: env(p, { MASTER_PLAN_SESSION: 'manager-session' }) });
  assert.notEqual(run('claim', '--self', '--owner', 'manager', '--worktree', p.wt).status, 0, 'not without saying take-over');
  const took = run('claim', '--self', '--owner', 'manager', '--worktree', p.wt, '--take-over');
  assert.equal(took.status, 0, took.stderr);
  assert.match(took.stdout, /took over .*bot-core builder/i);
  const b = board.openBoard({ cwd: p.main }); t.after(() => b.close());
  const all = b.claims({ all: true });
  assert.deepEqual(all.map((c) => [c.owner, c.releasedHow || null, c.to || null]), [['bot-core builder', 'expired', 'manager'], ['manager', null, null]]);
  const live = project(t); holdAt(live, 2);
  const refused = spawnSync(process.execPath, [door, 'claim', '--self', '--owner', 'manager', '--worktree', live.wt, '--take-over'], { cwd: live.other, encoding: 'utf8', env: env(live, { MASTER_PLAN_SESSION: 'manager-session' }) });
  assert.notEqual(refused.status, 0); assert.match(refused.stderr, /held by bot-core builder/);
});

test('one switch turns every refusal off at once: MASTER_PLAN_GATE=off, or the machine-wide off file', (t) => {
  const p = project(t);
  holdAt(p, 1);
  const file = path.join(p.wt, 'x.txt');
  assert.equal(writeInto(p, file).status, 2, 'refused while on');
  assert.equal(writeInto(p, file, { extra: { MASTER_PLAN_GATE: 'off' } }).status, 0, 'the environment switch');
  const off = spawnSync(process.execPath, [door, 'off'], { cwd: p.main, encoding: 'utf8', env: env(p) });
  assert.equal(off.status, 0, off.stderr);
  assert.equal(writeInto(p, file).status, 0, 'the off file, for every session on the machine at once');
  spawnSync(process.execPath, [door, 'on'], { cwd: p.main, encoding: 'utf8', env: env(p) });
  assert.equal(writeInto(p, file).status, 2, 'and back on');
});

test('a guard that cannot judge lets the call through with one visible line: unreadable board, error, too slow', (t) => {
  const p = project(t);
  holdAt(p, 1);
  const file = path.join(p.wt, 'x.txt');
  const broken = path.join(p.home, 'not-a-board'); fs.mkdirSync(broken);
  const unreadable = writeInto(p, file, { extra: { MASTER_PLAN_BOARD: broken } });
  assert.equal(unreadable.status, 0); assert.match(said(unreadable), /could not check/i);
  const slow = writeInto(p, file, { extra: { MASTER_PLAN_HOOK_TEST_STALL_MS: '5000', MASTER_PLAN_HOOK_TIMEOUT_MS: '300' } });
  assert.equal(slow.status, 0, 'never blocked by its own slowness'); assert.match(said(slow), /could not check/i);
  const garbage = spawnSync(process.execPath, [preTool], { input: '{not json', encoding: 'utf8', env: env(p) });
  assert.equal(garbage.status, 0); assert.match(said(garbage), /could not check/i);
});
