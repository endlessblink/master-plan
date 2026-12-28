// S2.123, the other half of the request (R-37031: and they tell each other things reliably): an agent leaves a note for the others through
// the door, on the same board, and every other agent is told it: listed when its session starts, and once before its next step if it
// is already working. An agent with no hooks reads the notes through the door. No second store: a note is a board record.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-home-'));
const HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-notes-home-'));
test.after(() => { fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }); fs.rmSync(HOME, { recursive: true, force: true }); });
const here = path.dirname(fileURLToPath(import.meta.url));
const dir = path.resolve(here, '../board');
const preTool = path.join(dir, 'hooks/pre-tool.mjs'), sessionStart = path.join(dir, 'hooks/session-start.mjs'), door = path.join(dir, 'door.mjs');
const board = await import(path.join(dir, 'board.mjs'));

const clean = (extra = {}) => { const env = { ...process.env, HOME, ...extra }; for (const k of ['CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'MASTER_PLAN_SESSION', 'MASTER_PLAN_GATE']) if (!(k in extra)) delete env[k]; return env; };
const git = (cwd, ...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8', env: clean() }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
function project(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-notes-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = fs.realpathSync(fs.mkdirSync(path.join(root, 'proj'), { recursive: true }) || path.join(root, 'proj'));
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n'); fs.writeFileSync(path.join(main, 'MASTER_PLAN.md'), '# plan\n');
  git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  const wt = path.join(main, '.worktrees', 'piece');
  git(main, 'worktree', 'add', '-q', '-b', 'piece', wt);
  return { main, wt };
}
const doorRun = (cwd, args, extra) => spawnSync(process.execPath, [door, ...args], { encoding: 'utf8', cwd, env: clean(extra) });
const hook = (script, cwd, payload) => { const r = spawnSync(process.execPath, [script], { encoding: 'utf8', cwd, env: clean(), input: JSON.stringify(payload) }); assert.equal(r.status, 0, r.stderr); return r.stdout ? JSON.parse(r.stdout) : null; };
const start = (cwd, session) => hook(sessionStart, cwd, { hook_event_name: 'SessionStart', session_id: session, cwd, source: 'startup' });
const step = (cwd, session) => hook(preTool, cwd, { hook_event_name: 'PreToolUse', session_id: session, cwd, tool_name: 'Read', tool_input: { file_path: 'a.txt' } });

test('a note goes in through the door and any agent reads it back through the door', (t) => {
  const p = project(t);
  const r = doorRun(p.wt, ['note', '--owner', 'codex builder', 'I am renaming a.txt to b.txt on branch piece; wait for my commit before touching it']);
  assert.equal(r.status, 0, r.stderr);
  const read = doorRun(p.main, ['notes']);
  assert.match(read.stdout, /codex builder/); assert.match(read.stdout, /renaming a\.txt to b\.txt/);
  assert.notEqual(doorRun(p.main, ['note', '--owner', 'x']).status, 0, 'a note needs words');
  assert.notEqual(doorRun(p.main, ['note', 'words with no name']).status, 0, 'a note says who wrote it');
  assert.match(doorRun(p.main, ['claims']).stdout, /renaming a\.txt to b\.txt/, 'the list of who holds what shows the latest notes too');
});

test('a session that starts is shown the recent notes, with or without open claims', (t) => {
  const p = project(t);
  doorRun(p.wt, ['note', '--owner', 'antigravity', 'the map files are mid-refactor until tonight']);
  assert.match(start(p.main, 's-new').hookSpecificOutput.additionalContext, /antigravity: the map files are mid-refactor until tonight/);
  const claimed = doorRun(p.wt, ['claim', '--self', '--owner', 'antigravity', '--task', 'TF-230'], { MASTER_PLAN_SESSION: 'antigravity-owner' });
  assert.equal(claimed.status, 0, claimed.stderr);
  const text = start(p.main, 's-new-2').hookSpecificOutput.additionalContext;
  assert.match(text, /antigravity holds TF-230/); assert.match(text, /the map files are mid-refactor/);
  const b = board.openBoard({ cwd: p.main });
  try { b.addNote({ text: 'an old note', by: 'someone', now: Date.now() - 25 * 3600_000 }); } finally { b.close(); }
  assert.doesNotMatch(start(p.main, 's-new-3').hookSpecificOutput.additionalContext, /an old note/, 'a note older than a day is not repeated at every start');
  const agy = hook(sessionStart, p.main, { conversationId: 'conv-1', workspacePaths: [p.main] });
  assert.match(agy.injectSteps[0].systemMessage.systemMessage, /the map files are mid-refactor/, 'Antigravity too, in its own shape');
});

test('an agent already working is told a new note once, before its next step; the writer is not told its own', (t) => {
  const p = project(t);
  start(p.main, 's-working');
  assert.equal(step(p.main, 's-working'), null, 'nothing to tell');
  const wrote = doorRun(p.wt, ['note', '--owner', 'codex builder', 'main is broken until I push the fix'], { CODEX_THREAD_ID: 's-writer' });
  assert.equal(wrote.status, 0, wrote.stderr);
  assert.match(step(p.main, 's-working').systemMessage, /codex builder: main is broken until I push the fix/);
  assert.equal(step(p.main, 's-working'), null, 'told once');
  assert.equal(step(p.wt, 's-writer'), null, 'the writer is not told its own note');
  assert.match(step(p.main, 's-never-started').systemMessage, /main is broken/, 'a session that was running before the board was installed is told too');
  const agy = hook(preTool, p.main, { conversationId: 'conv-2', workspacePaths: [p.main], invocationNum: 1 });
  assert.match(agy.injectSteps[0].ephemeralMessage, /main is broken/, 'Antigravity is told before its next model call');
  assert.deepEqual(hook(preTool, p.main, { conversationId: 'conv-2', workspacePaths: [p.main], invocationNum: 2 }), {}, 'once');
});
