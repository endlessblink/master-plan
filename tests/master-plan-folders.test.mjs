// S2.123, Noam's follow-up (R-37049, R-37050: "בתיקייה משלו אבל איך זה מתחבר לפרויקט? זה לא סתם יתפוס ים מקום וייצור בעיות?"): the door
// shows, from what the board and git already record (no new store), which work folders are finished (nobody holds them, nothing
// uncommitted, their branch is already in the main line) and which must stay and why. It only lists; it never removes anything. And a
// claim says out loud when its owner already holds another folder: one folder per active agent, not one per task.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-home-'));
const HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-folders-home-'));
test.after(() => { fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }); fs.rmSync(HOME, { recursive: true, force: true }); });
const here = path.dirname(fileURLToPath(import.meta.url));
const dir = path.resolve(here, '../board');
const door = path.join(dir, 'door.mjs');
const board = await import(path.join(dir, 'board.mjs'));

const clean = () => { const env = { ...process.env, HOME }; for (const k of ['CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'MASTER_PLAN_SESSION', 'MASTER_PLAN_GATE']) delete env[k]; return env; };
const git = (cwd, ...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8', env: clean() }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
const doorRun = (cwd, ...args) => spawnSync(process.execPath, [door, ...args], { encoding: 'utf8', cwd, env: { ...clean(), MASTER_PLAN_SESSION: 'folders-builder-session' } });
function project(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-folders-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = fs.realpathSync(fs.mkdirSync(path.join(root, 'proj'), { recursive: true }) || path.join(root, 'proj'));
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n'); fs.writeFileSync(path.join(main, 'MASTER_PLAN.md'), '# plan\n'); fs.writeFileSync(path.join(main, '.gitignore'), '.worktrees/\n');
  git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  const add = (name) => { const wt = path.join(main, '.worktrees', name); git(main, 'worktree', 'add', '-q', '-b', name, wt); return wt; };
  return { main, add };
}
const hold = (p, fields) => { const b = board.openBoard({ cwd: p.main }); try { return b.claim({ now: Date.now(), ...fields }); } finally { b.close(); } };
const line = (out, name) => out.split('\n').find((l) => l.includes(`.worktrees/${name}`)) || '';

test('the door lists every work folder and says which are finished and why the others stay', (t) => {
  const p = project(t);
  const merged = p.add('merged'), ahead = p.add('ahead'), dirty = p.add('dirty'), held = p.add('held'), dead = p.add('dead'), shipped = p.add('shipped');
  git(ahead, 'commit', '-q', '--allow-empty', '-m', 'not in main yet');
  fs.writeFileSync(path.join(dirty, 'a.txt'), 'half done\n');
  hold(p, { task: 'T1', owner: 'codex builder', session: 's1', worktree: held, branch: 'held' });
  hold(p, { task: 'T2', owner: 'gone builder', session: 's2', worktree: dead, branch: 'dead', now: Date.now() - 40 * 60_000 });
  hold(p, { task: 'T3', owner: 'claude builder', session: 's3', worktree: shipped, branch: 'shipped' });
  const b = board.openBoard({ cwd: p.main }); try { b.release({ worktree: shipped, owner: 'claude builder', how: 'shipped' }); } finally { b.close(); }
  const before = fs.readdirSync(path.join(p.main, '.worktrees')).sort();
  const r = doorRun(p.main, 'folders');
  assert.equal(r.status, 0, r.stderr);
  const out = r.stdout;
  assert.match(line(out, 'merged'), /^finished/, 'never claimed, clean, branch already in main');
  assert.match(line(out, 'shipped'), /^finished/); assert.match(line(out, 'shipped'), /released \(shipped\) by claude builder/);
  assert.match(line(out, 'dead'), /^finished/); assert.match(line(out, 'dead'), /gone builder.*no sign of life/, 'a dead holder does not keep a finished folder');
  assert.match(line(out, 'held'), /^in use/); assert.match(line(out, 'held'), /codex builder/); assert.match(line(out, 'held'), /T1/);
  assert.match(line(out, 'ahead'), /^keep/); assert.match(line(out, 'ahead'), /1 commit not in main/);
  assert.match(line(out, 'dirty'), /^keep/); assert.match(line(out, 'dirty'), /1 uncommitted file/);
  assert.match(out.split('\n').find((l) => l.includes(`\t${p.main}\t`) || l.endsWith(`\t${p.main}`) || l.includes(`${p.main} `)) || out, /main checkout/, 'the main checkout is named and never called finished');
  assert.match(out, /3 of 6 work folders are finished/);
  assert.match(out, /lists only/i, 'and says it removes nothing');
  assert.deepEqual(fs.readdirSync(path.join(p.main, '.worktrees')).sort(), before, 'nothing was removed');
  assert.equal(git(p.main, 'worktree', 'list').split('\n').length, 7);
});

// R-37061 ("אבל אין לי איך לעקוב אחרי המיזוגים האלו ולהבין אותם"): he never follows merges. One plain line per piece of work: who, what
// in the plan's own words, and exactly one of three states. No branch names, no hashes, no git words.
test('the door answers, one plain line per piece of work, where it stands: in the agent\'s folder, inside the project, or needing a decision', (t) => {
  const p = project(t);
  fs.writeFileSync(path.join(p.main, 'MASTER_PLAN.md'), '# plan\n| ID | Area | Task | Status |\n| T-1 | Chat | Readable bot rows in the chat (28 Nov): rows instead of a wall of text | Working |\n| T-2 | Map | Dead terminal cards leave the map | Working |\n| T-3 | Board | Agents in parallel without overwriting each other | Working |\n');
  git(p.main, 'commit', '-qam', 'plan');
  const inside = p.add('pc-a'), waiting = p.add('pc-b'), clash = p.add('pc-c');
  hold(p, { task: 'T-1', owner: 'codex builder', session: 's1', worktree: inside, branch: 'pc-a' });
  hold(p, { task: 'T-2', owner: 'antigravity', worktree: waiting, branch: 'pc-b' });
  hold(p, { task: 'T-3', owner: 'claude builder', session: 's3', worktree: clash, branch: 'pc-c' });
  fs.writeFileSync(path.join(inside, 'rows.txt'), 'rows\n'); git(inside, 'add', '.'); git(inside, 'commit', '-qm', 'rows'); git(p.main, 'merge', '-q', 'pc-a');
  fs.writeFileSync(path.join(waiting, 'map.txt'), 'map\n'); git(waiting, 'add', '.'); git(waiting, 'commit', '-qm', 'map');
  fs.writeFileSync(path.join(clash, 'a.txt'), 'theirs\n'); git(clash, 'commit', '-qam', 'theirs');
  fs.writeFileSync(path.join(p.main, 'a.txt'), 'ours\n'); git(p.main, 'commit', '-qam', 'ours');
  // The owner explicitly escalated an attempted join; a prediction alone is not a decision.
  assert.notEqual(spawnSync('git', ['-C', clash, 'merge', '--no-edit', 'main'], { encoding: 'utf8' }).status, 0);
  const recorded = board.openBoard({ cwd: p.main });
  try { recorded.setRecord('join', 'pc-c', { state: 'decision', tip: git(clash, 'rev-parse', 'HEAD'), baseTip: git(p.main, 'rev-parse', 'HEAD'), since: Date.now() }); } finally { recorded.close(); }
  const r = doorRun(p.main, 'work');
  assert.equal(r.status, 0, r.stderr);
  const row = (who) => r.stdout.split('\n').find((l) => l.startsWith(who)) || '';
  assert.match(row('codex builder'), /Readable bot rows in the chat/); assert.match(row('codex builder'), /inside the project$/);
  assert.match(row('antigravity'), /Dead terminal cards leave the map/); assert.match(row('antigravity'), /still only in that agent's folder$/);
  assert.match(row('claude builder'), /Agents in parallel without overwriting each other/); assert.match(row('claude builder'), /cannot be joined, needs a decision \(since \d{1,2} \w+ \d\d:\d\d\)$/);
  assert.doesNotMatch(r.stdout, /\b(branch|merge|commit|rebase|worktree|HEAD|pc-[abc]|[0-9a-f]{7,40})\b/, 'no branch names, hashes or git words');
  const since = /since ([^)]+)\)/.exec(row('claude builder'))[1];
  assert.equal(/since ([^)]+)\)/.exec(doorRun(p.main, 'work').stdout.split('\n').find((l) => l.startsWith('claude builder')))[1], since, 'since when it was first seen, kept on the board');
  git(waiting, 'commit', '-q', '--allow-empty', '-m', 'more');
  const b = board.openBoard({ cwd: p.main }); try { b.release({ worktree: waiting, owner: 'antigravity', how: 'let-go' }); } finally { b.close(); }
  assert.match(doorRun(p.main, 'work').stdout.split('\n').find((l) => l.startsWith('antigravity')), /still only in that agent's folder$/, 'work that was let go but never joined is still shown');
});

test('a claim says so when its owner already holds another folder: one folder per active agent', (t) => {
  const p = project(t);
  const one = p.add('one'), two = p.add('two');
  const first = doorRun(one, 'claim', '--self', '--owner', 'codex builder', '--task', 'T1');
  assert.equal(first.status, 0, first.stderr);
  assert.doesNotMatch(first.stdout, /already hold/);
  const second = doorRun(two, 'claim', '--self', '--owner', 'codex builder', '--task', 'T2');
  assert.equal(second.status, 0, 'said, not refused');
  assert.match(second.stdout, /already hold/); assert.match(second.stdout, /\.worktrees\/one/); assert.match(second.stdout, /one folder per active agent/i);
});
