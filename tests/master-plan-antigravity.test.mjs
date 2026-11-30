// S2.123 (R-37038): Antigravity on the same board through the same scripts. Its hook contract is read from its own CLI binary's bundled
// document "Lifecycle Hooks (hooks.json)" (agy, 27 Oct 2026 build), not from a sample: camelCase input (conversationId, workspacePaths,
// toolCall { name, args }), a PreToolUse answer {"decision":"deny","reason":...}, an empty answer for "no opinion" (its changelog: empty
// decisions are handled safely), SessionStart / PreInvocation answers as injectSteps. Every answer is JSON on stdout with exit 0.
// Antigravity must supply its own conversation marker when claiming; cwd alone never proves ownership.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-home-'));
const HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-agy-home-'));
test.after(() => { fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }); fs.rmSync(HOME, { recursive: true, force: true }); });
const here = path.dirname(fileURLToPath(import.meta.url));
const dir = path.resolve(here, '../board');
const preTool = path.join(dir, 'hooks/pre-tool.mjs'), postTool = path.join(dir, 'hooks/post-tool.mjs'), sessionStart = path.join(dir, 'hooks/session-start.mjs'), door = path.join(dir, 'door.mjs');
const board = await import(path.join(dir, 'board.mjs'));

const clean = () => { const env = { ...process.env, HOME }; for (const k of ['CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'MASTER_PLAN_SESSION', 'MASTER_PLAN_GATE']) delete env[k]; return env; };
const git = (cwd, ...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8', env: clean() }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
function project(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-agy-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = fs.realpathSync(fs.mkdirSync(path.join(root, 'proj'), { recursive: true }) || path.join(root, 'proj'));
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n'); fs.writeFileSync(path.join(main, 'MASTER_PLAN.md'), '# plan\n'); fs.writeFileSync(path.join(main, '.gitignore'), '.agents/\n');
  git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  const wt = path.join(main, '.worktrees', 'piece');
  git(main, 'worktree', 'add', '-q', '-b', 'piece', wt);
  fs.mkdirSync(path.join(main, '.agents'), { recursive: true });
  return { main, wt, agents: path.join(main, '.agents') };
}
const hold = (p, fields) => { const b = board.openBoard({ cwd: p.main }); try { return b.claim({ now: Date.now(), ...fields }); } finally { b.close(); } };
// What Antigravity sends: the hook runs in the folder that holds hooks.json (<workspace>/.agents).
const common = (p, conversation = 'conv-1') => ({ conversationId: conversation, workspacePaths: [p.main], transcriptPath: '/x/transcript.jsonl', artifactDirectoryPath: '/x/artifacts', modelName: 'auto', lastUserInput: 'go' });
const run = (script, p, payload) => {
  const r = spawnSync(process.execPath, [script], { encoding: 'utf8', cwd: p.agents, env: clean(), input: JSON.stringify(payload) });
  assert.equal(r.status, 0, `Antigravity hooks always exit 0 (${r.stderr})`);
  return JSON.parse(r.stdout || 'null');
};
const tool = (p, name, args, conversation) => run(preTool, p, { toolCall: { name, args }, stepIdx: 3, ...common(p, conversation) });

test('Antigravity file tools into a worktree someone else holds are denied, naming the holder', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.123', owner: 'claude board builder', session: 's-claude', worktree: p.wt, branch: 'piece' });
  for (const [name, args] of [
    ['write_to_file', { TargetFile: path.join(p.wt, 'new.txt'), CodeContent: 'x', Overwrite: true }],
    ['replace_file_content', { TargetFile: path.join(p.wt, 'a.txt'), TargetContent: 'a', ReplacementContent: 'b' }],
    ['multi_replace_file_content', { TargetFile: path.join(p.wt, 'a.txt'), ReplacementChunks: [] }],
    ['code_action', { AbsolutePath: path.join(p.wt, 'a.txt') }],
    ['move', { SourcePath: path.join(p.main, 'a.txt'), DestinationPath: path.join(p.wt, 'b.txt') }],
    ['delete_directory', { DirectoryPath: path.join(p.wt, 'sub') }],
  ]) {
    const out = tool(p, name, args);
    assert.equal(out.decision, 'deny', `${name} is denied`);
    assert.match(out.reason, /claude board builder/); assert.match(out.reason, /S2\.123/);
  }
  assert.deepEqual(tool(p, 'write_to_file', { TargetFile: path.join(p.main, 'new.txt'), CodeContent: 'x' }), { decision: 'allow' }, 'its own free checkout: allow');
  assert.deepEqual(tool(p, 'view_file', { AbsolutePath: path.join(p.wt, 'a.txt') }), { decision: 'allow' }, 'reading is never refused');
});

test('Antigravity commands against a held worktree are denied', (t) => {
  const p = project(t);
  hold(p, { task: 'T', owner: 'claude board builder', session: 's-claude', worktree: p.wt, branch: 'piece' });
  for (const args of [
    { CommandLine: `git -C ${p.wt} stash`, Cwd: p.main },
    { CommandLine: 'git reset --hard HEAD~1', Cwd: p.wt },
    { CommandLine: `echo x > ${path.join(p.wt, 'a.txt')}`, Cwd: p.main },
    { CommandLine: 'git merge piece' },
  ]) {
    const out = tool(p, 'run_command', args);
    assert.equal(out.decision, 'deny', `${args.CommandLine} is denied`);
    assert.match(out.reason, /claude board builder/);
  }
  assert.deepEqual(tool(p, 'run_command', { CommandLine: 'git status', Cwd: p.wt }), { decision: 'allow' });
  assert.deepEqual(tool(p, 'run_command', { CommandLine: 'git stash', Cwd: p.main }), { decision: 'allow' }, 'its own free checkout');
  assert.equal(tool(p, 'run_command', { CommandLine: 'git -c core.hooksPath=/dev/null commit -m x', Cwd: p.main }).decision, 'deny', 'switching git\'s hooks off is denied here too');
});

test('Antigravity is told who holds what at session start, in its own answer shape', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.123', owner: 'claude board builder', session: 's-claude', worktree: p.wt, branch: 'piece' });
  const out = run(sessionStart, p, common(p));
  assert.match(out.injectSteps[0].systemMessage.systemMessage, /claude board builder holds S2\.123/);
});

test('Antigravity binds its conversation and is told once, before its next model call, when someone else changed it', (t) => {
  const p = project(t);
  const claimed = spawnSync(process.execPath, [door, 'claim', '--self', '--owner', 'antigravity', '--task', 'TF-230'], { encoding: 'utf8', cwd: p.main, env: { ...clean(), MASTER_PLAN_SESSION: 'conv-1' } });
  assert.equal(claimed.status, 0, claimed.stderr);
  assert.deepEqual(tool(p, 'write_to_file', { TargetFile: path.join(p.main, 'mine.txt'), CodeContent: 'x' }), { decision: 'allow' }, 'the holder writes');
  fs.writeFileSync(path.join(p.main, 'mine.txt'), 'x\n');
  assert.deepEqual(run(postTool, p, { toolCall: { name: 'write_to_file', args: {} }, stepIdx: 4, ...common(p) }), {}, 'after its own step: an empty answer');
  assert.deepEqual(run(preTool, p, { invocationNum: 2, initialNumSteps: 5, ...common(p) }), {}, 'nothing changed: nothing to tell');
  fs.writeFileSync(path.join(p.main, 'a.txt'), 'someone else was here\n');
  const told = run(preTool, p, { invocationNum: 3, initialNumSteps: 6, ...common(p) });
  assert.match(told.injectSteps[0].ephemeralMessage, /Someone else changed your held worktree/);
  assert.match(told.injectSteps[0].ephemeralMessage, /a\.txt/);
  assert.deepEqual(run(preTool, p, { invocationNum: 4, initialNumSteps: 7, ...common(p) }), {}, 'told once');
});

test('working in its claimed worktree is Antigravity\'s sign of life', (t) => {
  const p = project(t);
  const old = Date.now() - 20 * 60_000;
  hold(p, { task: 'TF-230', owner: 'antigravity', session: 'conv-1', worktree: p.main, branch: 'main', now: old });
  assert.deepEqual(tool(p, 'run_command', { CommandLine: 'git status', Cwd: p.main }), { decision: 'allow' });
  const b = board.openBoard({ cwd: p.main });
  try { assert.ok(b.openClaims()[0].seen > old + 60_000, 'seen now'); } finally { b.close(); }
});

// Antigravity's own review of the installed adapter (29 Nov, R-37252, R-37253, R-37254).
test('the tool names Antigravity says it really uses today (write_file, edit_file with Path) are denied against a held worktree', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.123', owner: 'claude board builder', session: 's-claude', worktree: p.wt, branch: 'piece' });
  for (const name of ['write_file', 'edit_file']) {
    const out = tool(p, name, { Path: path.join(p.wt, 'a.txt'), Content: 'x' });
    assert.equal(out.decision, 'deny', `${name} is denied`);
    assert.match(out.reason, /claude board builder/);
    assert.deepEqual(tool(p, name, { Path: path.join(p.main, 'a.txt'), Content: 'x' }), { decision: 'allow' }, `${name} in its own checkout: allow`);
  }
});

test('a door claim typed by Antigravity gets exactly one answer in its own shape, and the rest of the command is still checked', (t) => {
  const p = project(t);
  hold(p, { task: 'T', owner: 'claude board builder', session: 's-claude', worktree: p.wt, branch: 'piece' });
  const claim = 'node ~/.local/share/master-plan/board/door.mjs claim --owner antigravity --task TF-230';
  const r = spawnSync(process.execPath, [preTool], { encoding: 'utf8', cwd: p.agents, env: clean(), input: JSON.stringify({ toolCall: { name: 'run_command', args: { CommandLine: claim, Cwd: p.main } }, stepIdx: 1, ...common(p) }) });
  assert.equal(r.status, 0);
  assert.deepEqual(JSON.parse(r.stdout), { decision: 'allow' }, 'one clean answer: allow');
  assert.equal(tool(p, 'run_command', { CommandLine: `${claim} && git -C ${p.wt} stash`, Cwd: p.main }).decision, 'deny');
});

test('the door says plainly where the Antigravity registration reaches and what holds regardless', (t) => {
  const p = project(t);
  for (const args of [['on'], ['status']]) {
    const out = doorRun(p, ...args).stdout;
    assert.match(out, /only while this project is the folder open in Antigravity/);
    assert.match(out, /git floor still protects branches and stashes/);
  }
});

// Antigravity works live in its own lane: whatever goes wrong in the guard, its tool call must go through as if no hook were there.
test('fail-open in Antigravity\'s shape: slow, broken, switched off or missing, the guard always answers "no opinion" and exits 0', (t) => {
  const p = project(t);
  hold(p, { task: 'T', owner: 'claude board builder', session: 's-claude', worktree: p.wt, branch: 'piece' });
  const denied = { toolCall: { name: 'write_to_file', args: { TargetFile: path.join(p.wt, 'x.txt') } }, stepIdx: 1, ...common(p) };
  const raw = (script, extra = {}, payload = denied) => spawnSync(process.execPath, [script], { encoding: 'utf8', cwd: p.agents, env: { ...clean(), ...extra }, input: JSON.stringify(payload) });
  assert.equal(JSON.parse(raw(preTool).stdout).decision, 'deny', 'control: this call is denied when the guard works');
  const junk = path.join(HOME, 'junk.db'); fs.writeFileSync(junk, 'not a database, not at all, '.repeat(200));
  const off = path.join(HOME, '.config', 'master-plan', 'gate.off');
  for (const [why, extra] of [
    ['slower than its limit', { MASTER_PLAN_HOOK_TEST_STALL_MS: '900', MASTER_PLAN_HOOK_TIMEOUT_MS: '200' }],
    ['an unreadable board', { MASTER_PLAN_BOARD: junk }],
    ['off for one process', { MASTER_PLAN_GATE: 'off' }],
    ['the machine-wide switch', {}],
  ]) {
    if (why === 'the machine-wide switch') { fs.mkdirSync(path.dirname(off), { recursive: true }); fs.writeFileSync(off, 'off\n'); }
    for (const script of [preTool, postTool]) {
      const r = raw(script, extra);
      assert.equal(r.status, 0, `${why}: exit 0 (${path.basename(script)})`);
      const expected = script === preTool ? { decision: 'allow' } : {};
      assert.deepEqual(JSON.parse(r.stdout), expected, `${why}: fail-open (${path.basename(script)})`);
    }
  }
  fs.rmSync(off);
  // The registered command itself, when the guard cannot even start (not installed, or node fails): still allow.
  doorRun(p, 'on');
  const command = JSON.parse(fs.readFileSync(path.join(p.agents, 'hooks.json'), 'utf8'))['master-plan-board'].PreToolUse[0].hooks[0].command;
  const sh = spawnSync('sh', ['-c', command], { encoding: 'utf8', cwd: p.agents, env: clean(), input: JSON.stringify(denied) });   // HOME is a throwaway: no guard is installed there
  assert.equal(sh.status, 0); assert.deepEqual(JSON.parse(sh.stdout), { decision: 'allow' });
});
const doorRun = (p, ...args) => spawnSync(process.execPath, [door, 'agent', 'antigravity', ...args], { encoding: 'utf8', cwd: p.wt, env: clean() });

test('the door registers the board with Antigravity in the workspace, keeps other hooks, and takes only its own away', (t) => {
  const p = project(t);
  const file = path.join(p.agents, 'hooks.json');
  const theirs = { 'lint-checker': { PostToolUse: [{ matcher: 'run_command', hooks: [{ type: 'command', command: './scripts/lint.sh', timeout: 10 }] }] } };
  fs.writeFileSync(file, JSON.stringify(theirs, null, 2));
  const d = (...args) => spawnSync(process.execPath, [door, 'agent', 'antigravity', ...args], { encoding: 'utf8', cwd: p.wt, env: clean() });
  assert.match(d('status').stdout, /not registered/);
  const on = d('on');
  assert.equal(on.status, 0, on.stderr);
  const now = JSON.parse(fs.readFileSync(file, 'utf8'));
  assert.deepEqual(now['lint-checker'], theirs['lint-checker'], 'what was there stays');
  const ours = now['master-plan-board'];
  assert.equal(ours.PreToolUse[0].matcher, 'run_command|shell_exec|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content');
  assert.match(ours.PreToolUse[0].hooks[0].command, /pre-tool\.mjs/);
  assert.match(ours.PostToolUse[0].hooks[0].command, /post-tool\.mjs/);
  assert.match(ours.SessionStart[0].command, /session-start\.mjs/, 'flat handlers for session start');
  assert.match(ours.PreInvocation[0].command, /pre-tool\.mjs/, 'notices arrive before the model is called');
  assert.match(ours.PreToolUse[0].hooks[0].command, /\|\| echo '\{"decision":"allow"\}'$/, 'a guard that cannot start still allows');
  d('on');
  assert.deepEqual(JSON.parse(fs.readFileSync(file, 'utf8')), now, 'registering twice changes nothing');
  assert.match(d('status').stdout, /^registered/m);
  assert.equal(d('off').status, 0);
  assert.deepEqual(JSON.parse(fs.readFileSync(file, 'utf8')), theirs, 'off leaves exactly what was there before');
});

test('a visitor cannot write, refresh or snapshot a sessionless reservation', (t) => {
  const p = project(t), seen = Date.now() - 120_000;
  const reserved = hold(p, { owner: 'reserved helper', worktree: p.main, now: seen });
  assert.equal(tool(p, 'write_file', { Path: path.join(p.main, 'mine.txt') }).decision, 'deny');
  run(postTool, p, { toolCall: { name: 'write_file', args: {} }, ...common(p) });
  const b = board.openBoard({ cwd: p.main });
  try {
    assert.equal(b.openClaims()[0].seen, seen, 'visitor does not extend the reservation');
    assert.equal(b.record('snapshot', String(reserved.id)), null, 'visitor does not become the snapshot owner');
  } finally { b.close(); }
});
