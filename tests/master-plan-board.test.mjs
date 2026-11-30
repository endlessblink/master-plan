// S2.123, his words R-36538 "אני רוצה שכמה סוכנים יוכלו לעבוד במקביל בביטחון בלי לדרוס אחד את השני" and R-36715 ("סוכן אחד בכל פעם":
// the main checkout is claimable like any worktree). Phase 1: what an agent holds is a stored claim on its project's board, written only
// through the door. The board is found from the repo itself (any project, not only this one) and lives where no stash, checkout or
// reset can remove it. 28 Nov showed why: nothing recorded who held coach-record while three other agents changed it.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

// The board lives in the user's home data folder (MASTER_PLAN_HOME); these tests use a throwaway one, never the real one.
process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-home-'));
test.after(() => fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }));
const here = path.dirname(fileURLToPath(import.meta.url));
const moduleFile = path.resolve(here, '../board/board.mjs');
const doorFile = path.resolve(here, '../board/door.mjs');
const board = fs.existsSync(moduleFile) ? await import(moduleFile) : {};
const openBoard = (options) => { assert.equal(typeof board.openBoard, 'function', 'no board module yet'); return board.openBoard(options); };

const git = (cwd, ...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
/** A throwaway project with one extra worktree on its own branch. */
function project(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-board-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = path.join(root, 'proj');
  fs.mkdirSync(main);
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n'); git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  const wt = path.join(main, '.worktrees', 'piece');
  git(main, 'worktree', 'add', '-q', '-b', 'piece', wt);
  return { root, main, wt };
}

test('the door is there: a board module and a door command', () => {
  assert.equal(typeof board.openBoard, 'function', 'board/board.mjs exports openBoard');
  assert.ok(fs.existsSync(doorFile), 'board/door.mjs exists');
});

test('every worktree of a project reads the same board, and another project has its own', (t) => {
  const a = project(t), b = project(t);
  const fromMain = openBoard({ cwd: a.main }), fromWt = openBoard({ cwd: a.wt }), other = openBoard({ cwd: b.main });
  t.after(() => { fromMain.close(); fromWt.close(); other.close(); });
  assert.equal(fromMain.file, fromWt.file, 'one board per project, whatever worktree the agent is in');
  assert.notEqual(fromMain.file, other.file, 'each project has its own');
  assert.ok(!fromMain.file.startsWith(a.main + path.sep) || fromMain.file.includes(`${path.sep}.git${path.sep}`), 'the board is not a file in any working tree');
});

test('a worktree is held by one owner at a time; a second claim is refused and names the holder and since when', (t) => {
  const p = project(t);
  const b = openBoard({ cwd: p.main }); t.after(() => b.close());
  const mine = b.claim({ task: 'S2.120', owner: 'bot-core builder', session: 's-a', worktree: p.wt, branch: 'piece', now: 1000 });
  assert.equal(mine.owner, 'bot-core builder');
  assert.throws(() => b.claim({ task: 'TF-230', owner: 'Antigravity', session: 's-b', worktree: p.wt, now: 2000 }),
    (e) => /held by bot-core builder/.test(e.message) && /since/.test(e.message) && e.holder?.owner === 'bot-core builder');
  assert.throws(() => b.claim({ task: 'X', owner: 'Antigravity', session: 's-b', branch: 'piece', now: 2000 }), /held by bot-core builder/, 'the branch too');
  assert.equal(b.openClaims().length, 1);
});

test('the main checkout is claimable like any worktree, one holder at a time (R-36715)', (t) => {
  const p = project(t);
  const b = openBoard({ cwd: p.wt }); t.after(() => b.close());
  b.claim({ task: 'unify', owner: 'manager', session: 's-m', worktree: p.main, now: 1 });
  assert.throws(() => b.claim({ task: 'other', owner: 'Antigravity', session: 's-b', worktree: p.main, now: 2 }), /held by manager/);
  assert.equal(b.holderOf({ path: path.join(p.main, 'a.txt') })?.owner, 'manager');
  assert.equal(b.holderOf({ path: path.join(p.wt, 'a.txt') }), null, 'a file in a nested worktree belongs to that worktree, not to the main checkout');
});

test('only the holder releases; release says how (shipped, let go, handed to someone by name)', (t) => {
  const p = project(t);
  const b = openBoard({ cwd: p.main }); t.after(() => b.close());
  b.claim({ task: 'S2.120', owner: 'builder', session: 's-a', worktree: p.wt, branch: 'piece', now: 1 });
  assert.throws(() => b.release({ worktree: p.wt, owner: 'Antigravity', how: 'let-go', now: 2 }), /held by builder/);
  assert.throws(() => b.release({ worktree: p.wt, owner: 'builder', how: 'whatever', now: 2 }), /shipped|let-go|handed/);
  const handed = b.release({ worktree: p.wt, owner: 'builder', how: 'handed', to: 'manager', now: 3 });
  assert.equal(handed.next?.owner, 'manager', 'a hand-off is a new claim for the named owner');
  assert.equal(b.holderOf({ path: p.wt })?.owner, 'manager');
  b.release({ worktree: p.wt, owner: 'manager', how: 'shipped', now: 4 });
  assert.equal(b.openClaims().length, 0);
  const history = b.claims({ all: true });
  assert.deepEqual(history.map((c) => [c.owner, c.releasedHow]), [['builder', 'handed'], ['manager', 'shipped']]);
});

test('two agents claiming the same worktree at the same moment: exactly one wins', async (t) => {
  const p = project(t);
  const run = (owner) => new Promise((resolve) => {
    const c = spawn(process.execPath, [doorFile, 'claim', '--self', '--task', 'T', '--owner', owner, '--worktree', p.wt], { cwd: p.main, env: { ...process.env, MASTER_PLAN_SESSION: `session-${owner}` }, stdio: ['ignore', 'pipe', 'pipe'] });
    let out = ''; c.stdout.on('data', (d) => { out += d; }); c.stderr.on('data', (d) => { out += d; });
    c.on('close', (code) => resolve({ code, out }));
  });
  const results = await Promise.all(['one', 'two', 'three', 'four'].map(run));
  assert.equal(results.filter((r) => r.code === 0).length, 1, JSON.stringify(results));
  assert.ok(results.filter((r) => r.code !== 0).every((r) => /held by/.test(r.out)), `the others are told who holds it: ${JSON.stringify(results)}`);
});

test('a stash, a checkout or a reset in any worktree cannot remove a claim', (t) => {
  const p = project(t);
  let b = openBoard({ cwd: p.wt });
  b.claim({ task: 'S2.120', owner: 'builder', session: 's-a', worktree: p.wt, now: 1 });
  b.close();
  fs.writeFileSync(path.join(p.main, 'scratch.txt'), 'x');
  git(p.main, 'stash', '-u'); git(p.main, 'reset', '--hard', '-q'); git(p.wt, 'checkout', '-q', '--', '.');
  b = openBoard({ cwd: p.main }); t.after(() => b.close());
  assert.equal(b.holderOf({ path: p.wt })?.owner, 'builder');
});

test('the door command claims, lists and releases, and its refusal names the holder', (t) => {
  const p = project(t);
  const door = (...args) => spawnSync(process.execPath, [doorFile, ...args], { cwd: p.wt, encoding: 'utf8', env: { ...process.env, MASTER_PLAN_SESSION: `session-${args[args.indexOf('--owner') + 1] || 'reader'}` } });
  const claimed = door('claim', '--self', '--task', 'S2.120', '--owner', 'builder');
  assert.equal(claimed.status, 0, claimed.stderr);
  assert.match(claimed.stdout, /claimed .*piece/i, 'branch and worktree default to where the agent stands');
  const refused = door('claim', '--self', '--task', 'other', '--owner', 'Antigravity');
  assert.notEqual(refused.status, 0); assert.match(refused.stderr, /held by builder/);
  assert.match(door('claims').stdout, /builder.*S2\.120.*piece/s);
  assert.equal(door('release', '--owner', 'builder', '--how', 'shipped').status, 0);
  assert.doesNotMatch(door('claims').stdout, /builder/);
});

test('a named reservation binds once to its owning session', (t) => {
  const p = project(t), b = openBoard({ cwd: p.main }); t.after(() => b.close());
  const reserved = b.claim({ owner: 'helper', worktree: p.wt });
  assert.equal(reserved.session, null);
  assert.throws(() => b.claim({ owner: 'visitor', session: 'visitor-session', worktree: p.wt }), /held by helper/);
  const bound = b.claim({ owner: 'helper', session: 'helper-session', worktree: p.wt });
  assert.equal(bound.id, reserved.id); assert.equal(bound.session, 'helper-session');
  assert.throws(() => b.claim({ owner: 'helper', session: 'other-session', worktree: p.wt }), /held by helper/);
});
