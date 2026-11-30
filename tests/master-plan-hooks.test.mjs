// S2.123 phase 2. Reading the board alone stops nobody (manager's answer to R-36564): at the moment of a risky action the hook checks
// the board and refuses, naming the holder. Each test replays one of 28 Nov's collisions with the payload Claude Code sends a
// PreToolUse / SessionStart hook. Nothing here is registered with any agent yet: the scripts are run directly.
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
const preTool = path.join(dir, 'hooks/pre-tool.mjs'), sessionStart = path.join(dir, 'hooks/session-start.mjs');
const board = await import(path.join(dir, 'board.mjs'));

const git = (cwd, ...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
function project(t, { plan = true } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-hooks-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = fs.realpathSync(fs.mkdirSync(path.join(root, 'proj'), { recursive: true }) || path.join(root, 'proj'));
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n');
  if (plan) fs.writeFileSync(path.join(main, 'MASTER_PLAN.md'), '# plan\n');
  // A project that has a door says so; only there is a hand edit of its rendered files refused (the others still edit by hand today).
  if (plan) fs.writeFileSync(path.join(main, '.master-plan.json'), JSON.stringify({ door: 'node scripts/plan-door.mjs', rendered: ['MASTER_PLAN.md'] }));
  git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  const wt = path.join(main, '.worktrees', 'piece');
  git(main, 'worktree', 'add', '-q', '-b', 'piece', wt);
  const elsewhere = path.join(main, '.worktrees', 'other');
  git(main, 'worktree', 'add', '-q', '-b', 'other', elsewhere);
  return { main, wt, elsewhere };
}
const hold = (p, fields) => { const b = board.openBoard({ cwd: p.main }); try { return b.claim({ now: Date.now(), ...fields }); /* a live claim: the 30-minute dead-holder rule counts from now */ } finally { b.close(); } };
const run = (script, payload) => {
  assert.ok(fs.existsSync(script), `${path.basename(script)} exists`);
  return spawnSync(process.execPath, [script], { input: JSON.stringify(payload), encoding: 'utf8', cwd: payload.cwd });
};
const write = (p, { file, session = 's-other', at = p.elsewhere, tool = 'Write' }) => run(preTool,
  { hook_event_name: 'PreToolUse', session_id: session, cwd: at, worktree: at, tool_name: tool, tool_input: { file_path: file, content: 'x' } });
const bash = (p, { command, session = 's-other', at = p.elsewhere }) => run(preTool,
  { hook_event_name: 'PreToolUse', session_id: session, cwd: at, worktree: at, tool_name: 'Bash', tool_input: { command } });

test('collision 1: a write into a worktree someone else holds is refused, naming the holder', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.120', owner: 'bot-core builder', session: 's-builder', worktree: p.wt, branch: 'piece' });
  const r = write(p, { file: path.join(p.wt, 'CLAUDE.md') });
  assert.equal(r.status, 2, 'refused');
  assert.match(r.stderr, /bot-core builder/); assert.match(r.stderr, /S2\.120/);
  assert.equal(write(p, { file: path.join(p.wt, 'a.txt'), at: p.wt, session: 's-someone' }).status, 2, 'standing in that worktree does not make another session its holder (one at a time, R-36715)');
  assert.equal(write(p, { file: path.join(p.wt, 'a.txt'), session: 's-builder' }).status, 0, 'the holder by its own session writes from anywhere');
  hold(p, { task: 'loose', owner: 'codex helper', worktree: p.elsewhere });
  assert.equal(write(p, { file: path.join(p.elsewhere, 'a.txt'), at: p.elsewhere, session: 's-any' }).status, 2, 'a sessionless reservation does not belong to a visitor');
  hold(p, { owner: 'codex helper', session: 's-helper', worktree: p.elsewhere });
  assert.equal(write(p, { file: path.join(p.elsewhere, 'a.txt'), at: p.elsewhere, session: 's-helper' }).status, 0, 'the explicitly bound session writes');
  assert.equal(write(p, { file: path.join(p.main, 'a.txt'), at: p.main }).status, 0, 'a worktree nobody holds is free');
  assert.equal(write(p, { file: path.join(p.wt, 'b.txt'), tool: 'Edit' }).status, 2, 'Edit too');
});

test('a hand edit of the rendered plan file is refused for everyone and points at the door', (t) => {
  const p = project(t);
  const r = write(p, { file: path.join(p.main, 'MASTER_PLAN.md'), at: p.main, session: 's-x', tool: 'Edit' });
  assert.equal(r.status, 2);
  assert.match(r.stderr, /door/i);
  const shell = bash(p, { command: `echo hi >> ${path.join(p.main, 'MASTER_PLAN.md')}`, at: p.main });
  assert.equal(shell.status, 2, 'by shell too');
});

test('collision 2: stash, reset or checkout in a checkout someone else holds is refused (the main checkout included)', (t) => {
  const p = project(t);
  hold(p, { task: 'unify', owner: 'manager', session: 's-m', worktree: p.main });
  for (const command of ['git stash -u -m pre-unify', `git -C ${p.main} reset --hard`, `cd ${p.main} && git checkout -- .`, 'git restore .', 'git clean -fd']) {
    const r = bash(p, { command, at: command.startsWith('git ') && !command.includes(' -C ') ? p.main : p.elsewhere });
    assert.equal(r.status, 2, `refused: ${command}`); assert.match(r.stderr, /manager/);
  }
  assert.equal(bash(p, { command: 'git stash', at: p.elsewhere }).status, 0, 'in a worktree nobody holds it is the agent\'s own business');
  assert.equal(bash(p, { command: 'git status && git log -1', at: p.main }).status, 0, 'reading is never refused');
});

test('collision 3: merging, rebasing onto or deleting a branch someone else holds is refused until it is released', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.120', owner: 'bot-core builder', session: 's-builder', worktree: p.wt, branch: 'piece' });
  for (const command of ['git merge piece', 'git merge --no-ff -m x piece', 'git rebase piece', 'git cherry-pick piece', 'git branch -D piece', `git worktree remove ${p.wt}`]) {
    const r = bash(p, { command, at: p.elsewhere });
    assert.equal(r.status, 2, `refused: ${command}`); assert.match(r.stderr, /bot-core builder/);
  }
  const b = board.openBoard({ cwd: p.main }); b.release({ worktree: p.wt, owner: 'bot-core builder', how: 'shipped' }); b.close();
  assert.equal(bash(p, { command: 'git merge piece', at: p.elsewhere }).status, 0, 'released: free to merge');
});

test('a shell write into a worktree someone else holds is refused', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.120', owner: 'bot-core builder', session: 's-builder', worktree: p.wt });
  for (const command of [`echo x > ${path.join(p.wt, 'f.txt')}`, `cp a.txt ${p.wt}/`, `rm ${path.join(p.wt, 'a.txt')}`, `sed -i s/a/b/ ${path.join(p.wt, 'a.txt')}`, `tee ${path.join(p.wt, 'g.txt')} < a.txt`]) {
    assert.equal(bash(p, { command, at: p.elsewhere }).status, 2, `refused: ${command}`);
  }
  assert.equal(bash(p, { command: `cat ${path.join(p.wt, 'a.txt')}`, at: p.elsewhere }).status, 0, 'reading another\'s worktree is fine');
});

test('a Claude agent claiming through the door is bound to its own session without typing it', (t) => {
  const p = project(t);
  const door = path.join(dir, 'door.mjs');
  // The door binds the claim itself, from the marker Claude Code puts in every command it runs (R-37253: the hook used to rewrite the
  // command and auto-allow it, which answered twice when a note was waiting and skipped every check on the rest of the command).
  const env = { ...process.env, CLAUDE_CODE_SESSION_ID: 's-builder' }; delete env.CODEX_THREAD_ID; delete env.MASTER_PLAN_SESSION;
  const claimed = spawnSync(process.execPath, [door, 'claim', '--self', '--owner', 'builder', '--task', 'S2.123'], { encoding: 'utf8', cwd: p.wt, env });
  assert.equal(claimed.status, 0, claimed.stderr);
  const b = board.openBoard({ cwd: p.main });
  try { assert.equal(b.openClaims()[0].session, 's-builder'); b.addNote({ text: 'a note is waiting for everyone', by: 'someone', session: 's-else' }); } finally { b.close(); }
  hold(p, { task: 'T', owner: 'other holder', session: 's-other-holder', worktree: p.elsewhere, branch: 'other' });
  for (const command of [`node ${door} claim --owner builder --task S2.123`, `cd ${p.wt} && node ~/.local/share/master-plan/board/door.mjs claim --owner builder`]) {
    const r = run(preTool, { hook_event_name: 'PreToolUse', session_id: `s-reader-${command.length}`, cwd: p.wt, worktree: p.wt, tool_name: 'Bash', tool_input: { command } });
    assert.equal(r.status, 0, r.stderr);
    const out = JSON.parse(r.stdout);   // exactly one JSON answer, also with a note waiting
    assert.equal(out.hookSpecificOutput, undefined, 'the command is not rewritten and not auto-allowed');
    assert.match(out.systemMessage, /a note is waiting for everyone/);
  }
  const chained = run(preTool, { hook_event_name: 'PreToolUse', session_id: 's-builder', cwd: p.wt, worktree: p.wt, tool_name: 'Bash', tool_input: { command: `node ${door} claim --owner builder && git -C ${p.elsewhere} stash` } });
  assert.equal(chained.status, 2, 'the rest of a command that starts with a claim is still checked');
  assert.match(chained.stderr, /other holder/);
});

test('outside any project, and with nothing held, nothing is refused', (t) => {
  const p = project(t);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-free-')); t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  assert.equal(write(p, { file: path.join(tmp, 'x.txt'), at: tmp }).status, 0);
  assert.equal(bash(p, { command: 'git stash && git merge piece', at: p.main }).status, 0);
});

test('session start lists only the open claims, and a project with no plan file is told it has no board', (t) => {
  const p = project(t);
  hold(p, { task: 'S2.120', owner: 'bot-core builder', session: 's-builder', worktree: p.wt, branch: 'piece' });
  const r = run(sessionStart, { hook_event_name: 'SessionStart', session_id: 's-new', cwd: p.main });
  assert.equal(r.status, 0, r.stderr);
  const said = JSON.parse(r.stdout).hookSpecificOutput.additionalContext;
  assert.match(said, /bot-core builder/); assert.match(said, /S2\.120/); assert.match(said, /piece/);
  const bare = project(t, { plan: false });
  const none = JSON.parse(run(sessionStart, { hook_event_name: 'SessionStart', session_id: 's-new', cwd: bare.main }).stdout).hookSpecificOutput.additionalContext;
  assert.match(none, /no board/i);
});
