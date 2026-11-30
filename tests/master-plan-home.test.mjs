// S2.123, the manager's decisions after checking the research on this machine (R-36867, R-36868):
// (b) the board lives in the user's home data folder, keyed by the repository's real git folder, not inside .git: deleting or
//     re-cloning a repo cannot take it, a backup of .git never catches it half-written, and it is never synced even if a project later
//     moves into Dropbox. Every worktree still reads the same one. A repo that moved finds its old board through the door ("adopt").
// (c) the agent hooks refuse switching git's own hooks off (-c core.hooksPath=…, git config core.hooksPath), which in a throwaway repo
//     let a commit through the git-level guard (28 Nov).
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-home-'));
process.env.MASTER_PLAN_HOME = home;
test.after(() => fs.rmSync(home, { recursive: true, force: true }));
const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../board');
const board = await import(path.join(dir, 'board.mjs'));
const door = path.join(dir, 'door.mjs'), preTool = path.join(dir, 'hooks/pre-tool.mjs');
const git = (cwd, ...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
function repo(t, name = 'proj') {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-repo-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const main = path.join(root, name); fs.mkdirSync(main);
  git(main, 'init', '-q', '-b', 'main'); git(main, 'config', 'user.email', 'f@example.invalid'); git(main, 'config', 'user.name', 'F');
  fs.writeFileSync(path.join(main, 'a.txt'), 'a\n'); git(main, 'add', '.'); git(main, 'commit', '-qm', 'one');
  return { root, main };
}
const run = (cwd, ...args) => spawnSync(process.execPath, [door, ...args], { cwd, encoding: 'utf8', env: { ...process.env } });

test('the board lives in the home data folder, keyed by the repository, and every worktree reads the same one', (t) => {
  const r = repo(t), other = repo(t, 'proj');
  const wt = path.join(r.main, '.worktrees', 'w'); git(r.main, 'worktree', 'add', '-q', '-b', 'w', wt);
  const a = board.openBoard({ cwd: r.main }), b = board.openBoard({ cwd: wt }), c = board.openBoard({ cwd: other.main });
  t.after(() => { a.close(); b.close(); c.close(); });
  assert.ok(a.file.startsWith(path.join(home, 'boards') + path.sep), `under the home data folder: ${a.file}`);
  assert.ok(!a.file.startsWith(r.root), 'nothing inside the repository, .git included');
  assert.equal(a.file, b.file, 'every worktree reads the same board');
  assert.notEqual(a.file, c.file, 'two repositories with the same folder name still have their own');
  assert.match(path.basename(a.file), /^proj-[0-9a-f]{12}\.db$/, 'the file name says which project it is');
  assert.equal(a.record('board', 'repo')?.common, fs.realpathSync(path.join(r.main, '.git')), 'the board records which repository it belongs to');
});

test('a repository that moved finds its old board through the door and adopts it, claims included', (t) => {
  const r = repo(t);
  const b = board.openBoard({ cwd: r.main }); b.claim({ task: 'S2.123', owner: 'builder', worktree: r.main }); const oldFile = b.file; b.close();
  const moved = path.join(r.root, 'moved'); fs.renameSync(r.main, moved);
  const said = run(moved, 'claims');
  assert.equal(said.status, 0, said.stderr);
  assert.match(said.stdout, /no open claims/);
  assert.match(said.stdout, /board .*proj.* (moved|no longer exists).*adopt/is, 'the door offers the old board');
  const adopt = run(moved, 'adopt', oldFile);
  assert.equal(adopt.status, 0, adopt.stderr);
  assert.match(run(moved, 'claims').stdout, /builder.*S2\.123/s, 'the claims came along');
  assert.ok(!fs.existsSync(oldFile), 'one board per repository: the old file is gone');
  const again = board.openBoard({ cwd: moved }); t.after(() => again.close());
  assert.equal(again.record('board', 'repo')?.common, fs.realpathSync(path.join(moved, '.git')), 'it now records the new place');
  assert.notEqual(run(moved, 'adopt', path.join(home, 'boards', 'nope.db')).status, 0, 'adopting a board that does not exist is refused');
});

test('switching git\'s own hooks off is refused: -c core.hooksPath and git config core.hooksPath', (t) => {
  const r = repo(t);
  const bash = (command) => spawnSync(process.execPath, [preTool], { encoding: 'utf8', env: { ...process.env, MASTER_PLAN_GATE: '' },
    input: JSON.stringify({ hook_event_name: 'PreToolUse', session_id: 's', cwd: r.main, worktree: r.main, tool_name: 'Bash', tool_input: { command } }) });
  for (const command of ['git -c core.hooksPath=/dev/null commit -m x', 'git -c core.hookspath=/tmp/x merge piece', 'git config core.hooksPath /dev/null',
    'git config --local core.hooksPath ""', 'git config --global core.hooksPath ~/none', 'git config --unset core.hooksPath', 'cd sub && git -C . -c core.hooksPath= stash']) {
    const res = bash(command);
    assert.equal(res.status, 2, `refused: ${command}`); assert.match(res.stderr, /hooksPath/i);
  }
  for (const command of ['git config --get core.hooksPath', 'git config user.name', 'git -c color.ui=never status']) assert.equal(bash(command).status, 0, `allowed: ${command}`);
});
