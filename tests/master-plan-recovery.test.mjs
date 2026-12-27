import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

process.env.MASTER_PLAN_HOME = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-recovery-home-'));
process.env.MASTER_PLAN_SESSION = 'recovery-owner';
test.after(() => fs.rmSync(process.env.MASTER_PLAN_HOME, { recursive: true, force: true }));
const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../board');
const { openBoard } = await import(path.join(dir, 'board.mjs'));
function fixture(t) {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-recovery-'));
  t.after(() => fs.rmSync(cwd, { recursive: true, force: true }));
  const git = (...args) => { const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
  git('init', '-qb', 'main'); git('config', 'user.name', 'Test'); git('config', 'user.email', 'test@example.invalid');
  fs.writeFileSync(path.join(cwd, 'a.txt'), 'original'); git('add', '.'); git('commit', '-qm', 'initial');
  const b = openBoard({ cwd }), claim = b.claim({ owner: 'builder', session: 'recovery-owner', worktree: cwd, branch: 'main' }); b.close();
  const post = () => spawnSync(process.execPath, [path.join(dir, 'hooks/post-tool.mjs')], { cwd, encoding: 'utf8', input: JSON.stringify({ hook_event_name: 'PostToolUse', cwd, session_id: 'recovery-owner', tool_name: 'Write' }) });
  const records = () => { const board = openBoard({ cwd }); try { return board.records('recovery'); } finally { board.close(); } };
  return { cwd, git, claim, post, records };
}

test('after-tool snapshots recover staged, unstaged and never-committed bytes without changing the original index', async (t) => {
  const p = fixture(t);
  fs.writeFileSync(path.join(p.cwd, 'a.txt'), 'staged'); p.git('add', 'a.txt');
  fs.writeFileSync(path.join(p.cwd, 'a.txt'), 'working');
  fs.writeFileSync(path.join(p.cwd, 'never.txt'), 'never committed');
  const before = p.git('status', '--porcelain');
  assert.equal(p.post().status, 0);
  assert.ok(p.records().length > 0, 'recoverable snapshot exists after tool');
  const { exportRecovery } = await import(path.join(dir, 'recovery.mjs'));
  const board = openBoard({ cwd: p.cwd });
  try {
    const key = p.records().at(-1).key, dest = path.join(p.cwd, 'recovered');
    exportRecovery(board, key, dest);
    assert.equal(fs.readFileSync(path.join(dest, 'working', 'a.txt'), 'utf8'), 'working');
    assert.equal(fs.readFileSync(path.join(dest, 'index-0', 'a.txt'), 'utf8'), 'staged');
    assert.equal(fs.readFileSync(path.join(dest, 'working', 'never.txt'), 'utf8'), 'never committed');
    assert.throws(() => exportRecovery(board, key, dest), /exist/i);
  } finally { board.close(); }
  assert.equal(p.git('show', ':a.txt'), 'staged');
  assert.equal(fs.readFileSync(path.join(p.cwd, 'a.txt'), 'utf8'), 'working');
  assert.ok(before.includes('a.txt'));
});

test('snapshots exclude credential and transcript names, preserve deletion metadata and do not follow symlinks', async (t) => {
  const p = fixture(t);
  fs.writeFileSync(path.join(p.cwd, '.env'), 'do-not-copy');
  p.git('add', '-f', '.env'); // Synthetic secret name must test exclusion even when tracked.
  fs.writeFileSync(path.join(p.cwd, 'private.jsonl'), 'do-not-copy-either');
  fs.symlinkSync('/outside/not-read', path.join(p.cwd, 'link'));
  fs.unlinkSync(path.join(p.cwd, 'a.txt'));
  p.post();
  assert.ok(p.records().length > 0, 'snapshot records metadata');
  const manifest = p.records().at(-1).value;
  assert.ok(manifest.skipped.some((s) => s.path === '.env'), JSON.stringify({ skipped: manifest.skipped, status: p.git('status', '--porcelain', '--ignored') }));
  assert.ok(manifest.skipped.some((s) => s.path === 'private.jsonl'));
  assert.doesNotMatch(JSON.stringify(manifest), /do-not-copy/);
  assert.equal(manifest.files['a.txt'].working, null);
  assert.equal(manifest.files.link.working.type, 'symlink');
  assert.equal(manifest.files.link.working.target, '/outside/not-read');
});

test('exports are not recaptured and deleted directories remain recoverable metadata', async (t) => {
  const p = fixture(t);
  fs.mkdirSync(path.join(p.cwd, 'nested'));
  fs.writeFileSync(path.join(p.cwd, 'nested', 'gone.txt'), 'before deletion');
  p.git('add', '.'); p.git('commit', '-qm', 'nested');
  fs.rmSync(path.join(p.cwd, 'nested'), { recursive: true });
  fs.writeFileSync(path.join(p.cwd, 'a.txt'), 'recover me'); p.post();
  const { exportRecovery } = await import(path.join(dir, 'recovery.mjs'));
  const b = openBoard({ cwd: p.cwd });
  try { exportRecovery(b, p.records().at(-1).key, path.join(p.cwd, 'recovered')); } finally { b.close(); }
  p.post();
  const last = p.records().at(-1).value;
  assert.equal(last.files['nested/gone.txt']?.working, null);
  assert.ok(!Object.keys(last.files).some((f) => f.startsWith('recovered/')));
});

test('unchanged content is deduplicated, changed content kept, and over-limit files explicitly skipped', async (t) => {
  const p = fixture(t);
  fs.writeFileSync(path.join(p.cwd, 'never.txt'), 'one'); p.post();
  assert.ok(p.records().length > 0, 'snapshot exists');
  p.post(); assert.equal(p.records().length, 1);
  fs.writeFileSync(path.join(p.cwd, 'never.txt'), 'two'); p.post(); assert.equal(p.records().length, 2);
  const { captureRecovery } = await import(path.join(dir, 'recovery.mjs'));
  fs.writeFileSync(path.join(p.cwd, 'large.txt'), 'x'.repeat(100));
  const board = openBoard({ cwd: p.cwd });
  try { const saved = captureRecovery(board, p.claim, { maxFileBytes: 20 }); assert.ok(saved.skipped.some((s) => s.path === 'large.txt')); } finally { board.close(); }
});

test('literal filenames keep their own index bytes and known credential files are excluded', async (t) => {
  const p = fixture(t);
  for (const [name, value] of [['*.txt', 'literal'], ['z.txt', 'ordinary'], ['.npmrc', 'private-marker'], ['.netrc', 'private-marker'], ['service-account.json', 'private-marker']]) {
    fs.writeFileSync(path.join(p.cwd, name), value); p.git('add', '-f', '--', name);
  }
  p.post();
  const manifest = p.records().at(-1).value;
  assert.doesNotMatch(JSON.stringify(manifest), /private-marker/);
  for (const name of ['.npmrc', '.netrc', 'service-account.json']) assert.ok(manifest.skipped.some((s) => s.path === name), name);
  const { exportRecovery } = await import(path.join(dir, 'recovery.mjs'));
  const b = openBoard({ cwd: p.cwd });
  try { exportRecovery(b, p.records().at(-1).key, path.join(p.cwd, 'out')); } finally { b.close(); }
  assert.equal(fs.readFileSync(path.join(p.cwd, 'out/index-0/*.txt'), 'utf8'), 'literal');
});

test('export refuses another session and nested worktrees; retained checkpoints survive source removal', async (t) => {
  const p = fixture(t);
  fs.writeFileSync(path.join(p.cwd, 'never.txt'), 'saved'); p.post();
  const { exportRecovery, captureRecovery } = await import(path.join(dir, 'recovery.mjs'));
  const b = openBoard({ cwd: p.cwd });
  try {
    const key = p.records().at(-1).key;
    assert.throws(() => exportRecovery(b, key, path.join(p.cwd, 'wrong'), { session: 'other' }), /claimed worktree/);
    p.git('worktree', 'add', '-qb', 'nested', path.join(p.cwd, 'nested'));
    assert.throws(() => exportRecovery(b, key, path.join(p.cwd, 'nested', 'out')), /claimed worktree/);
    fs.unlinkSync(path.join(p.cwd, 'never.txt'));
    exportRecovery(b, key, path.join(p.cwd, 'safe'));
    assert.equal(fs.readFileSync(path.join(p.cwd, 'safe/working/never.txt'), 'utf8'), 'saved');
    for (let i = 0; i < 3; i++) { fs.writeFileSync(path.join(p.cwd, 'a.txt'), String(i)); captureRecovery(b, p.claim, { keep: 2, maxMs: 60000 }); } // how many are kept, not how fast: a busy computer may take longer than a hook would wait
    assert.equal(p.records().length, 2);
    assert.equal(fs.readFileSync(path.join(p.cwd, 'a.txt'), 'utf8'), '2');
  } finally { b.close(); }
});

test('never-committed files are recoverable before the first repository commit', async (t) => {
  const p = fixture(t);
  p.git('checkout', '--orphan', 'unborn'); p.git('rm', '--cached', 'a.txt');
  fs.writeFileSync(path.join(p.cwd, 'never.txt'), 'first work'); p.post();
  assert.ok(p.records().length, 'unborn repository gets a checkpoint');
  assert.equal(p.records().at(-1).value.head, null);
});
