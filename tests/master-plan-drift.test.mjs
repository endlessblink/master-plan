// S2.123, the manager's "detected, with a clear alert" (R-36758): an agent with no hooks can still write into a held worktree. The
// holder's own hooks notice it at its next step: after each of its own actions the worktree's changed files (and its branch tip) are
// recorded; before the next one, anything that differs was made by someone else, and the holder is told at once, naming the files and
// since when. A notice, never a refusal. Also (R-36759): the plan door's add names the number it gave on its last line.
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
const here = path.dirname(fileURLToPath(import.meta.url));
const dir = path.resolve(here, '../board');
const board = await import(path.join(dir, 'board.mjs'));
const pre = path.join(dir, 'hooks/pre-tool.mjs'), post = path.join(dir, 'hooks/post-tool.mjs');
const git = (cwd, ...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
function project(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-drift-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = path.join(root, 'proj'), home = path.join(root, 'home'); fs.mkdirSync(main); fs.mkdirSync(home);
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n'); git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  const wt = path.join(main, '.worktrees', 'piece'); git(main, 'worktree', 'add', '-q', '-b', 'piece', wt);
  const b = board.openBoard({ cwd: main }); b.claim({ task: 'S2.123', owner: 'bot-core builder', session: 's-builder', worktree: wt, branch: 'piece' }); b.close();
  return { main, wt, home };
}
const env = (p) => { const e = { ...process.env, HOME: p.home }; delete e.MASTER_PLAN_GATE; return e; };
const payload = (p, file, session = 's-builder') => JSON.stringify({ hook_event_name: 'PreToolUse', session_id: session, cwd: p.wt, worktree: p.wt,
  tool_name: 'Write', tool_input: { file_path: path.join(p.wt, file), content: 'x' } });
const before = (p, file = 'mine.txt', session) => spawnSync(process.execPath, [pre], { input: payload(p, file, session), encoding: 'utf8', env: env(p) });
const after = (p, file = 'mine.txt', session) => {
  assert.ok(fs.existsSync(post), 'hooks/post-tool.mjs exists');
  return spawnSync(process.execPath, [post], { input: payload(p, file, session), encoding: 'utf8', env: env(p) });
};
const said = (r) => { try { return JSON.parse(r.stdout || '{}').systemMessage || ''; } catch { return ''; } };

test('a file someone else wrote into the holder\'s worktree is reported at the holder\'s next step, naming it and since when, once', (t) => {
  const p = project(t);
  before(p); fs.writeFileSync(path.join(p.wt, 'mine.txt'), 'mine'); after(p);
  fs.writeFileSync(path.join(p.wt, 'CLAUDE.md'), 'written by another agent');   // no hook ran: an agent without hooks
  const r = before(p, 'next.txt');
  assert.equal(r.status, 0, 'a notice, not a refusal');
  assert.match(said(r), /CLAUDE\.md/); assert.match(said(r), /not made by you|someone else/i); assert.match(said(r), /since \d{4}-\d\d-\d\d \d\d:\d\d/);
  assert.doesNotMatch(said(r), /mine\.txt/, 'its own change is not reported');
  after(p, 'next.txt');
  assert.equal(said(before(p, 'third.txt')), '', 'told once');
});

test('the holder\'s own changes are never reported', (t) => {
  const p = project(t);
  for (const f of ['one.txt', 'two.txt']) { before(p, f); fs.writeFileSync(path.join(p.wt, f), f); after(p, f); }
  assert.equal(said(before(p, 'three.txt')), '');
});

test('a commit, stash or reset someone else made in the held worktree is reported too', (t) => {
  const p = project(t);
  before(p); fs.writeFileSync(path.join(p.wt, 'work.txt'), 'half done'); after(p);
  git(p.wt, 'stash', '-u');   // what 18:05 did, by an agent with no hooks
  const r = before(p, 'next.txt');
  assert.match(said(r), /work\.txt/); assert.match(said(r), /gone|reverted|no longer/i);
  after(p, 'next.txt');
  git(p.wt, 'commit', '--allow-empty', '-qm', 'someone else');
  assert.match(said(before(p, 'n2.txt')), /branch .*moved|new commit/i);
});

test('nothing is computed for a session that holds nothing', (t) => {
  const p = project(t);
  fs.writeFileSync(path.join(p.wt, 'x.txt'), 'x');
  assert.equal(said(before(p, 'y.txt', 's-somebody')), '');
});
