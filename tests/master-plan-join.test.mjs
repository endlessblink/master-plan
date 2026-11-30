import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-join-home-'));
test.after(() => fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }));
const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../board');
const { openBoard } = await import(path.join(dir, 'board.mjs'));
const { work } = await import(path.join(dir, 'overview.mjs'));
const git = (cwd, ...args) => {
  const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr); return r.stdout.trim();
};
function fixture(t, conflict = false) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-join-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = path.join(root, 'main'), own = path.join(root, 'own'); fs.mkdirSync(main);
  git(main, 'init', '-qb', 'main'); git(main, 'config', 'user.name', 'Test'); git(main, 'config', 'user.email', 'test@example.invalid');
  fs.writeFileSync(path.join(main, 'shared.txt'), 'initial\n'); git(main, 'add', '.'); git(main, 'commit', '-qm', 'initial');
  git(main, 'worktree', 'add', '-qb', 'piece', own);
  fs.writeFileSync(path.join(own, conflict ? 'shared.txt' : 'piece.txt'), 'piece\n'); git(own, 'add', '.'); git(own, 'commit', '-qm', 'piece');
  fs.writeFileSync(path.join(main, conflict ? 'shared.txt' : 'main.txt'), 'current\n'); git(main, 'add', '.'); git(main, 'commit', '-qm', 'current');
  const b = openBoard({ cwd: own }); b.claim({ owner: 'builder', session: 'join-owner', worktree: own, branch: 'piece', task: 'S2.123' }); b.close();
  const run = (...args) => spawnSync(process.execPath, [path.join(dir, 'door.mjs'), 'join', '--owner', 'builder', '--base', 'main', ...args], {
    cwd: own, encoding: 'utf8', env: { ...process.env, MASTER_PLAN_SESSION: 'join-owner', GIT_EDITOR: 'true', GIT_MERGE_AUTOEDIT: 'no' },
  });
  return { main, own, run };
}

test('the finishing owner joins current project changes in its folder before fast-forwarding the project', (t) => {
  const p = fixture(t);
  const r = p.run(); assert.equal(r.status, 0, r.stderr);
  assert.equal(git(p.main, 'rev-parse', 'HEAD'), git(p.own, 'rev-parse', 'HEAD'));
  assert.equal(fs.readFileSync(path.join(p.main, 'piece.txt'), 'utf8'), 'piece\n');
  assert.equal(fs.readFileSync(path.join(p.own, 'main.txt'), 'utf8'), 'current\n');
  assert.match(work({ cwd: p.own }).join('\n'), /inside the project/);
});

test('dirty project or someone elses claim prevents joining without changing either tip', (t) => {
  const p = fixture(t), mainTip = git(p.main, 'rev-parse', 'HEAD'), ownTip = git(p.own, 'rev-parse', 'HEAD');
  fs.writeFileSync(path.join(p.main, 'unsaved.txt'), 'keep');
  const dirty = p.run(); assert.notEqual(dirty.status, 0); assert.match(dirty.stderr, /uncommitted|dirty/i);
  fs.unlinkSync(path.join(p.main, 'unsaved.txt'));
  const b = openBoard({ cwd: p.main }); b.claim({ owner: 'other', session: 'other-session', worktree: p.main, branch: 'main' }); b.close();
  const held = p.run(); assert.notEqual(held.status, 0); assert.match(held.stderr, /held|other/i);
  assert.equal(git(p.main, 'rev-parse', 'HEAD'), mainTip); assert.equal(git(p.own, 'rev-parse', 'HEAD'), ownTip);
});

test('predicted conflict is not a decision; attempted conflict stays in own folder until owner explicitly escalates', (t) => {
  const p = fixture(t, true), mainTip = git(p.main, 'rev-parse', 'HEAD');
  assert.doesNotMatch(work({ cwd: p.own }).join('\n'), /needs a decision/);
  const attempt = p.run(); assert.notEqual(attempt.status, 0); assert.match(attempt.stderr, /resolve/i);
  assert.equal(git(p.main, 'rev-parse', 'HEAD'), mainTip);
  assert.ok(git(p.own, 'ls-files', '-u'));
  assert.doesNotMatch(work({ cwd: p.own }).join('\n'), /needs a decision/);
  const escalated = p.run('--needs-decision', 'Both edits change the approved wording');
  assert.equal(escalated.status, 0, escalated.stderr);
  assert.match(work({ cwd: p.own }).join('\n'), /needs a decision/);
  fs.writeFileSync(path.join(p.own, 'shared.txt'), 'resolved\n'); git(p.own, 'add', 'shared.txt');
  assert.doesNotMatch(work({ cwd: p.own }).join('\n'), /needs a decision/, 'staged resolution invalidates old decision');
  git(p.own, 'commit', '-qm', 'resolve own conflict');
  assert.equal(p.run().status, 0);
  assert.equal(fs.readFileSync(path.join(p.main, 'shared.txt'), 'utf8'), 'resolved\n');
  assert.match(work({ cwd: p.own }).join('\n'), /inside the project/);
});

test('joining never overwrites an ignored local target file', (t) => {
  const p = fixture(t);
  fs.writeFileSync(path.join(p.main, '.git', 'info', 'exclude'), 'piece.txt\n');
  fs.writeFileSync(path.join(p.main, 'piece.txt'), 'private local content');
  const tip = git(p.main, 'rev-parse', 'HEAD');
  const r = p.run(); assert.notEqual(r.status, 0);
  assert.equal(fs.readFileSync(path.join(p.main, 'piece.txt'), 'utf8'), 'private local content');
  assert.equal(git(p.main, 'rev-parse', 'HEAD'), tip);
});

test('early check reports touched-file overlap with another claim without joining anything', (t) => {
  const p = fixture(t), other = path.join(path.dirname(p.main), 'other');
  git(p.main, 'worktree', 'add', '-qb', 'other', other);
  fs.writeFileSync(path.join(other, 'piece.txt'), 'other unfinished work');
  const b = openBoard({ cwd: p.main }); b.claim({ owner: 'other builder', session: 'other', worktree: other, branch: 'other' }); b.close();
  const mainTip = git(p.main, 'rev-parse', 'HEAD'), ownTip = git(p.own, 'rev-parse', 'HEAD');
  const checked = p.run('--check');
  assert.equal(checked.status, 0, checked.stderr);
  assert.match(checked.stdout, /other builder.*piece.txt/);
  assert.equal(git(p.main, 'rev-parse', 'HEAD'), mainTip);
  assert.equal(git(p.own, 'rev-parse', 'HEAD'), ownTip);
});

test('another session with the same name and a branch-only target claim cannot join', (t) => {
  const p = fixture(t), tip = git(p.main, 'rev-parse', 'HEAD');
  const wrong = spawnSync(process.execPath, [path.join(dir, 'door.mjs'), 'join', '--owner', 'builder'], { cwd: p.own, encoding: 'utf8', env: { ...process.env, MASTER_PLAN_SESSION: 'different' } });
  assert.notEqual(wrong.status, 0); assert.match(wrong.stderr, /owning session/);
  const b = openBoard({ cwd: p.main }); b.claim({ owner: 'branch holder', session: 'other', branch: 'main' }); b.close();
  const held = p.run(); assert.notEqual(held.status, 0); assert.match(held.stderr, /branch holder/);
  assert.equal(git(p.main, 'rev-parse', 'HEAD'), tip);
});

test('two simultaneous joins by the same session cannot share or release each others project claim', async (t) => {
  const p = fixture(t), root = path.dirname(p.main), entered = path.join(root, 'entered'), proceed = path.join(root, 'proceed');
  const hook = path.join(p.main, '.git', 'hooks', 'pre-merge-commit');
  fs.writeFileSync(hook, `#!/bin/sh\ntouch '${entered}'\ni=0\nwhile [ ! -f '${proceed}' ] && [ "$i" -lt 100 ]; do sleep 0.05; i=$((i+1)); done\n`, { mode: 0o755 });
  const child = spawn(process.execPath, [path.join(dir, 'door.mjs'), 'join', '--owner', 'builder'], { cwd: p.own, env: { ...process.env, MASTER_PLAN_SESSION: 'join-owner' }, stdio: ['ignore', 'pipe', 'pipe'] });
  let stderr = ''; child.stderr.on('data', (d) => { stderr += d; }); child.stdout.resume();
  const done = new Promise((resolve) => child.on('exit', resolve));
  t.after(() => { if (fs.existsSync(root)) fs.writeFileSync(proceed, 'go'); if (child.exitCode == null) child.kill(); });
  for (let n = 0; n < 100 && !fs.existsSync(entered); n++) await new Promise((resolve) => setTimeout(resolve, 20));
  assert.ok(fs.existsSync(entered), 'first join reached merge while holding project');
  const second = p.run(); assert.notEqual(second.status, 0);
  const b = openBoard({ cwd: p.main });
  try { assert.match(b.holderOf({ path: p.main }).owner, /builder joining/); } finally { b.close(); }
  fs.writeFileSync(proceed, 'go');
  assert.equal(await done, 0, stderr);
  const after = openBoard({ cwd: p.main });
  try { assert.equal(after.holderOf({ path: p.main }), null); assert.equal(after.holderOf({ path: p.own }).owner, 'builder'); } finally { after.close(); }
});
