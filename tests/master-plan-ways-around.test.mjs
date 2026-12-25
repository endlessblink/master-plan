// Ways to reach a held worktree, branch or stash that do not look like it at first: wrapped commands, other redirections, the shared stash, the remote.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const BOARD = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'board');

function world(t) {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'mp-ways-')));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const home = path.join(tmp, 'home'), root = path.join(tmp, 'root'), other = path.join(tmp, 'other');
  for (const d of [home, root]) fs.mkdirSync(d);
  const base = Object.fromEntries(Object.entries(process.env).filter(([k]) => !/^(CLAUDE|CODEX|MASTER_PLAN|GIT_)/.test(k)));
  const env = { ...base, HOME: home, USERPROFILE: home, GIT_CONFIG_GLOBAL: os.devNull, MASTER_PLAN_FLOOR: path.join(BOARD, 'hooks', 'git-floor.mjs') };
  const run = (bin, args, cwd, session, input) => spawnSync(bin, args, { cwd, input, encoding: 'utf8', env: { ...env, ...(session ? { MASTER_PLAN_SESSION: session } : {}) } });
  const git = (cwd, args, session) => run('git', ['-c', 'user.name=t', '-c', 'user.email=t@t', ...args], cwd, session);
  const door = (cwd, session, ...args) => { const r = run(process.execPath, [path.join(BOARD, 'door.mjs'), ...args], cwd, session); assert.equal(r.status, 0, r.stderr); return r; };
  const pre = (cwd, session, command) => run(process.execPath, [path.join(BOARD, 'hooks', 'pre-tool.mjs')], cwd, session,
    JSON.stringify({ hook_event_name: 'PreToolUse', session_id: session, cwd, tool_name: 'Bash', tool_input: { command } }));
  git(root, ['init', '-q', '-b', 'main']);
  fs.writeFileSync(path.join(root, 'a.txt'), 'one\n');
  git(root, ['add', 'a.txt']); git(root, ['commit', '-q', '-m', 'a']);
  git(root, ['worktree', 'add', '-q', '-b', 'feature', other]);
  door(root, 'sess-one', 'claim', '--self', '--owner', 'one', '--main');
  door(other, 'sess-two', 'claim', '--self', '--owner', 'two');
  return { root, other, git, door, pre };
}

test('a held worktree stays held however the command is written', (t) => {
  const { root: r, other, pre } = world(t);
  const refused = [`cd ${r} && git checkout -- a.txt`, `(cd ${r} && git checkout -- a.txt)`, `timeout 5 git -C ${r} checkout -- a.txt`, `timeout -s KILL 5 git -C ${r} checkout -- a.txt`,
    `nohup git -C ${r} checkout -- a.txt`, `time git -C ${r} checkout -- a.txt`, `sudo -u me git -C ${r} checkout -- a.txt`, `nice -n 5 rm ${r}/a.txt`,
    `if true; then git -C ${r} checkout -- a.txt; fi`, `for x in 1; do rm ${r}/a.txt; done`, `pushd ${r}; git checkout -- a.txt`, `{ git -C ${r} checkout -- a.txt; }`,
    `echo x >| ${r}/a.txt`, `echo x &> ${r}/a.txt`, `echo x 2>${r}/a.txt`, `echo x >&${r}/a.txt`, `git --git-dir=${r}/.git --work-tree=${r} checkout -- a.txt`, `git --git-dir ${r}/.git checkout -- a.txt`,
    `echo $(git -C ${r} checkout -- a.txt)`, `X=$(rm ${r}/a.txt)`, `echo "\`rm ${r}/a.txt\`"`, `perl -i -pe s/o/x/ ${r}/a.txt`, `rsync x ${r}/a.txt`, `find ${r} -name a.txt -delete`,
    `echo a.txt | xargs git -C ${r} checkout --`, `env -C ${r} git checkout -- a.txt`, `env --chdir=${r} rm a.txt`, `GIT_DIR=${r}/.git GIT_WORK_TREE=${r} git checkout -- a.txt`, `git -C ${r} apply x.patch`,
    `cat <<EOF\ndon't\nEOF\ngit -C ${r} checkout -- a.txt`, `bash <<'EOF'\ncd ${r}\ngit checkout -- a.txt\nEOF`, `cat <<EOF\n$(rm ${r}/a.txt)\nEOF`,
    `find ${r} -name a.txt -exec rm {} \;`, `eval 'git -C ${r} checkout -- a.txt'`];
  for (const c of refused) assert.equal(pre(other, 'sess-two', c).status, 2, c);
  const fine = [`git commit -m "$(cat <<'EOF'\nfix: cleaner\n\ngit reset --hard is not used any more\nDon't (ever\nEOF\n)"`, `cat > mine.txt <<'EOF'\nrm ${r}/a.txt $(rm ${r}/a.txt)\nEOF`, `echo $((1 << 2))`, `env -C ${r} ls`, `git -C ${r} apply --check x.patch`, `git -C ${r} status`, `(cd ${r} && git log); touch mine.txt`, `cd ${r}; cd ${other}; rm -f mine.txt`, `find ${r} -name a.txt -exec grep one {} \;`, `timeout 5 cat ${r}/a.txt 2>&1`,
    `echo $(cat ${r}/a.txt) > mine.txt`, `echo $((1 + 2))`, `perl -ne print ${r}/a.txt`, `bash -c 'cd ${r}; ls'; touch mine.txt`, `pushd ${r}; popd; touch mine.txt`, 'echo "(rm a)" \'$(rm b)\''];
  for (const c of fine) { const x = pre(other, 'sess-two', c); assert.equal(x.status, 0, `${c}: ${x.stderr}`); }
});

test('the one stash of all worktrees: an entry made on a held branch is its holder\'s', (t) => {
  const { root, other, git, door, pre } = world(t);
  door(root, 'sess-one', 'floor', 'on');
  fs.writeFileSync(path.join(root, 'a.txt'), 'precious work\n');
  assert.equal(git(root, ['stash'], 'sess-one').status, 0);
  for (const c of ['git stash clear', 'git stash drop', 'git stash pop', 'git stash drop stash@{0}']) assert.equal(pre(other, 'sess-two', c).status, 2, c);
  assert.notEqual(git(other, ['stash', 'clear'], 'sess-two').status, 0);
  assert.match(git(root, ['stash', 'list']).stdout, /stash@\{0\}/);
  fs.writeFileSync(path.join(other, 'a.txt'), 'mine\n');
  assert.equal(git(other, ['stash'], 'sess-two').status, 0);
  assert.equal(pre(other, 'sess-two', 'git stash pop').status, 0);
  assert.equal(pre(other, 'sess-two', 'git stash drop 1').status, 2);
  const popped = git(other, ['stash', 'pop'], 'sess-two');
  assert.equal(popped.status, 0, popped.stderr);
  assert.match(git(root, ['stash', 'list']).stdout, /on main/);
  assert.equal(git(root, ['stash', 'pop'], 'sess-one').status, 0);
  assert.equal(fs.readFileSync(path.join(root, 'a.txt'), 'utf8'), 'precious work\n');
});

test('a held branch is not deleted on the remote, and the main branch by nobody', (t) => {
  const { root, other, pre } = world(t);
  for (const c of ['git push origin --delete feature', 'git push origin :feature', 'git push origin :refs/heads/feature', 'git push --mirror origin', 'git push -d origin main', 'git push origin :master'])
    assert.equal(pre(root, 'sess-one', c).status, 2, c);
  for (const c of ['git push origin main', 'git push origin --delete old-idea', 'git push origin main:main']) assert.equal(pre(root, 'sess-one', c).status, 0, c);
  assert.equal(pre(other, 'sess-two', 'git push origin --delete feature').status, 0);
});
