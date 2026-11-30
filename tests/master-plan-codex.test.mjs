// S2.123 phase 5 (R-37037): Codex gets the same refusals and the same start-of-session list as Claude Code, from the same scripts and the
// same board. Codex's hook contract (read from its own binary, codex-cli 0.164.0: pre-tool-use / session-start command input and
// output schemas) has the same fields as Claude Code's; what differs is its tools: files change through apply_patch (the patch text
// names the files) and commands run through shell / exec_command, sometimes as a word list (["bash","-lc","..."]).
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-home-'));
const HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-codex-home-'));
test.after(() => { fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }); fs.rmSync(HOME, { recursive: true, force: true }); });
const here = path.dirname(fileURLToPath(import.meta.url));
const dir = path.resolve(here, '../board');
const preTool = path.join(dir, 'hooks/pre-tool.mjs'), sessionStart = path.join(dir, 'hooks/session-start.mjs'), door = path.join(dir, 'door.mjs');
const board = await import(path.join(dir, 'board.mjs'));

const clean = (extra = {}) => {
  const env = { ...process.env, HOME, ...extra };
  for (const k of ['CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'MASTER_PLAN_SESSION', 'MASTER_PLAN_GATE']) if (!(k in extra)) delete env[k];
  return env;
};
const git = (cwd, ...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8', env: clean() }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
function project(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-codex-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = fs.realpathSync(fs.mkdirSync(path.join(root, 'proj'), { recursive: true }) || path.join(root, 'proj'));
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n'); fs.writeFileSync(path.join(main, 'MASTER_PLAN.md'), '# plan\n');
  git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  const wt = path.join(main, '.worktrees', 'piece'), elsewhere = path.join(main, '.worktrees', 'other');
  git(main, 'worktree', 'add', '-q', '-b', 'piece', wt); git(main, 'worktree', 'add', '-q', '-b', 'other', elsewhere);
  return { main, wt, elsewhere };
}
const hold = (p, fields) => { const b = board.openBoard({ cwd: p.main }); try { return b.claim({ now: Date.now(), ...fields }); } finally { b.close(); } };
// What Codex sends a PreToolUse command hook (its required fields).
const codex = (p, tool, input, { session = 'thread-other', at = p.elsewhere } = {}) => spawnSync(process.execPath, [preTool], { encoding: 'utf8', cwd: at, env: clean(),
  input: JSON.stringify({ hook_event_name: 'PreToolUse', session_id: session, turn_id: 't1', tool_use_id: 'c1', cwd: at, model: 'gpt', permission_mode: 'default', transcript_path: null, tool_name: tool, tool_input: input }) });
const patch = (...lines) => ['*** Begin Patch', ...lines, '*** End Patch'].join('\n');

test('Codex apply_patch into a worktree someone else holds is refused, naming the holder', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.123', owner: 'claude board builder', session: 's-claude', worktree: p.wt, branch: 'piece' });
  const abs = codex(p, 'apply_patch', { command: patch(`*** Update File: ${path.join(p.wt, 'a.txt')}`, '@@', '-a', '+b') });
  assert.equal(abs.status, 2, 'refused');
  assert.match(abs.stderr, /claude board builder/); assert.match(abs.stderr, /S2\.123/);
  assert.equal(codex(p, 'apply_patch', { input: patch('*** Add File: ../piece/new.txt', '+x') }).status, 2, 'a path relative to where Codex stands');
  assert.equal(codex(p, 'apply_patch', { patch: patch('*** Delete File: ../piece/a.txt') }).status, 2, 'a deletion');
  assert.equal(codex(p, 'apply_patch', { command: patch('*** Update File: a.txt', `*** Move to: ${path.join(p.wt, 'moved.txt')}`, '@@', '-a', '+b') }).status, 2, 'a move into it');
  assert.equal(codex(p, 'apply_patch', { command: patch('*** Update File: a.txt', '@@', '-a', '+b') }).status, 0, 'its own free worktree');
  assert.equal(codex(p, 'apply_patch', { command: patch(`*** Update File: ${path.join(p.wt, 'a.txt')}`, '@@', '-a', '+b') }, { session: 's-claude' }).status, 0, 'the holder');
});

test('Codex shell commands, as text or as a word list, are refused against a held worktree', (t) => {
  const p = project(t);
  hold(p, { task: 'T', owner: 'claude board builder', session: 's-claude', worktree: p.wt, branch: 'piece' });
  const forms = [
    ['shell', { command: ['bash', '-lc', `git -C ${p.wt} stash`] }],
    ['exec_command', { cmd: `cd ${p.wt} && git reset --hard HEAD~1` }],
    ['local_shell', { command: ['git', '-C', p.wt, 'checkout', 'main'] }],
    ['shell', { command: ['bash', '-lc', `echo x > ${path.join(p.wt, 'a.txt')}`], workdir: p.elsewhere }],
    ['exec_command', { cmd: 'git stash', workdir: p.wt }],
  ];
  for (const [tool, input] of forms) {
    const r = codex(p, tool, input);
    assert.equal(r.status, 2, `${tool} ${JSON.stringify(input)} is refused`);
    assert.match(r.stderr, /claude board builder/);
  }
  assert.equal(codex(p, 'shell', { command: ['bash', '-lc', `git -C ${p.wt} status`] }).status, 0, 'reading is never refused');
  assert.equal(codex(p, 'shell', { command: ['bash', '-lc', 'git stash'] }).status, 0, 'its own free worktree');
});

test('a claim through the door from inside Codex is bound to that Codex session without the agent typing any id', (t) => {
  const p = project(t);
  const r = spawnSync(process.execPath, [door, 'claim', '--self', '--owner', 'codex builder', '--task', 'T'], { encoding: 'utf8', cwd: p.wt, env: clean({ CODEX_THREAD_ID: 'thread-7' }) });
  assert.equal(r.status, 0, r.stderr);
  const b = board.openBoard({ cwd: p.main });
  try { assert.equal(b.openClaims()[0].session, 'thread-7'); } finally { b.close(); }
  assert.equal(codex(p, 'apply_patch', { command: patch(`*** Update File: ${path.join(p.wt, 'a.txt')}`, '@@', '-a', '+b') }, { session: 'thread-7', at: p.wt }).status, 0, 'the claiming session writes');
  assert.equal(codex(p, 'apply_patch', { command: patch(`*** Update File: ${path.join(p.wt, 'a.txt')}`, '@@', '-a', '+b') }, { session: 'thread-8', at: p.wt }).status, 2, 'another Codex session in the same folder does not');
});

test('Codex is told who holds what when its session starts', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.123', owner: 'claude board builder', session: 's-claude', worktree: p.wt, branch: 'piece' });
  const r = spawnSync(process.execPath, [sessionStart], { encoding: 'utf8', cwd: p.elsewhere, env: clean(),
    input: JSON.stringify({ hook_event_name: 'SessionStart', session_id: 'thread-1', cwd: p.elsewhere, model: 'gpt', permission_mode: 'default', source: 'startup', transcript_path: null }) });
  assert.equal(r.status, 0);
  const out = JSON.parse(r.stdout);
  assert.equal(out.hookSpecificOutput.hookEventName, 'SessionStart');
  assert.match(out.hookSpecificOutput.additionalContext, /claude board builder holds S2\.123/);
});

test('Codex child claim and notes use its own session instead of an inherited Claude marker', (t) => {
  const p = project(t);
  const env = clean({ CODEX_THREAD_ID: 'codex-child', CLAUDE_CODE_SESSION_ID: 'claude-parent' });
  const claimed = spawnSync(process.execPath, [door, 'claim', '--self', '--owner', 'builder'], { encoding: 'utf8', cwd: p.wt, env });
  assert.equal(claimed.status, 0, claimed.stderr);
  const b = board.openBoard({ cwd: p.main });
  try { assert.equal(b.openClaims()[0].session, 'codex-child'); } finally { b.close(); }
  assert.match(claimed.stdout, /codex-child/);
  const noted = spawnSync(process.execPath, [door, 'note', '--owner', 'builder', 'child note'], { encoding: 'utf8', cwd: p.wt, env });
  assert.equal(noted.status, 0, noted.stderr);
  const after = board.openBoard({ cwd: p.main });
  try { assert.equal(after.notes().at(-1).session, 'codex-child'); } finally { after.close(); }
});

test('same owner name cannot silently rebind another live session claim', (t) => {
  const p = project(t);
  hold(p, { owner: 'codex builder', session: 'prior-session', worktree: p.wt });
  const r = spawnSync(process.execPath, [door, 'claim', '--self', '--owner', 'codex builder'], { encoding: 'utf8', cwd: p.wt, env: clean({ CODEX_THREAD_ID: 'new-session' }) });
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /session|held by/i);
  const b = board.openBoard({ cwd: p.main });
  try { assert.equal(b.openClaims()[0].session, 'prior-session'); } finally { b.close(); }
});

test('the door registers the board with Codex once, keeps what is there, and takes only its own entries away', (t) => {
  const file = path.join(HOME, '.codex', 'hooks.json');
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const theirs = { hooks: { PreToolUse: [{ matcher: 'apply_patch', hooks: [{ type: 'command', command: 'node "/somewhere/sure-gate.mjs"', timeout: 10 }] }], Stop: [{ hooks: [{ type: 'command', command: 'node stop.mjs' }] }] } };
  fs.writeFileSync(file, JSON.stringify(theirs, null, 2));
  const run = (...args) => spawnSync(process.execPath, [door, 'agent', 'codex', ...args], { encoding: 'utf8', cwd: HOME, env: clean() });
  assert.match(run('status').stdout, /not registered/);
  const on = run('on');
  assert.equal(on.status, 0, on.stderr);
  const now = JSON.parse(fs.readFileSync(file, 'utf8'));
  const commands = (event) => (now.hooks[event] || []).flatMap((g) => g.hooks.map((h) => h.command));
  assert.ok(commands('PreToolUse').some((c) => c.includes('master-plan') && c.includes('pre-tool.mjs')), 'before a tool');
  assert.ok(commands('PostToolUse').some((c) => c.includes('post-tool.mjs')), 'after a tool');
  assert.ok(commands('SessionStart').some((c) => c.includes('session-start.mjs')), 'session start');
  assert.ok(commands('PreToolUse').includes('node "/somewhere/sure-gate.mjs"'), 'what was there stays');
  assert.deepEqual(now.hooks.Stop, theirs.hooks.Stop);
  assert.ok(fs.readdirSync(path.dirname(file)).some((f) => f.startsWith('hooks.json.before-master-plan-board')), 'the file as it was is kept beside it');
  run('on');
  const again = JSON.parse(fs.readFileSync(file, 'utf8'));
  assert.equal(again.hooks.PreToolUse.length, now.hooks.PreToolUse.length, 'registering twice adds nothing');
  assert.match(run('status').stdout, /^registered/m);
  assert.equal(run('off').status, 0);
  assert.deepEqual(JSON.parse(fs.readFileSync(file, 'utf8')), theirs, 'off leaves exactly what was there before');
});
