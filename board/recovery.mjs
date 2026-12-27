// Best-effort recovery checkpoints in the existing board, never in the worktree index.
// A checkpoint is not an atomic filesystem snapshot. Exclusions/limits are explicit.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { gzipSync, gunzipSync } from 'node:zlib';
import { spawnSync } from 'node:child_process';
import { worktreeOf } from './board.mjs';
import { currentSession, ownsClaim } from './session.mjs';

const hash = (value) => crypto.createHash('sha256').update(value).digest('hex');
const inside = (root, file) => file === root || file.startsWith(`${root}${path.sep}`);
const safePath = (file) => file && !path.isAbsolute(file) && !file.split(/[\\/]/).some((p) => p === '..' || p === '.git');
export const excludedRecoveryPath = (file) => /(^|\/)(\.env[^/]*|\.ssh|\.aws|\.gnupg|\.codex|\.claude|\.npmrc|\.netrc|\.git-credentials|\.?credentials[^/]*|tokens?\.json|auth(orization)?[^/]*|service[-_]?account[^/]*|id_(rsa|ed25519)|transcripts?)(\/|$)/i.test(file)
  || /\.(pem|key|p12|pfx|jsonl)$/i.test(file);

export function captureRecovery(board, claim, { maxFileBytes = 1024 * 1024, maxTotalBytes = 8 * 1024 * 1024, maxFiles = 100, maxMs = 1000, keep = 50 } = {}) {
  const started = Date.now(), root = fs.realpathSync(claim.worktree);
  const group = hash(root).slice(0, 20), skipped = [], files = {};
  let total = 0;
  const git = (...args) => {
    const left = maxMs - (Date.now() - started);
    if (left <= 0) throw Error('time limit');
    const r = spawnSync('git', ['--literal-pathspecs', '-C', root, ...args], { timeout: Math.min(maxMs / 2, left), maxBuffer: maxFileBytes + 65536 });
    if (r.status === 1 && !r.error && args.join(' ') === 'rev-parse --verify --quiet HEAD') return Buffer.alloc(0);
    if (r.status !== 0) throw Error(r.error ? 'read limit' : 'git read failed');
    return r.stdout;
  };
  const head = git('rev-parse', '--verify', '--quiet', 'HEAD').toString().trim() || null;
  const status = git('status', '--porcelain=v1', '-z', '--untracked-files=all').toString('utf8').split('\0').filter(Boolean);
  const exports = board.records('recovery-export').map((r) => r.value.destination);
  const changed = [];
  for (let i = 0; i < status.length; i++) {
    const code = status[i].slice(0, 2);
    changed.push(status[i].slice(3));
    if (code.includes('R') || code.includes('C')) changed.push(status[++i]);
  }
  const paths = [...new Set(changed)].filter((file) => file && !exports.some((out) => inside(out, path.join(root, file)))).sort();
  if (!paths.length) return null; // Keep the last useful copy after a commit/cleanup.
  const pack = (bytes, mode) => {
    if (bytes.length > maxFileBytes || total + bytes.length > maxTotalBytes) throw Error('size limit');
    total += bytes.length;
    return { type: 'file', mode, size: bytes.length, data: gzipSync(bytes).toString('base64') };
  };
  const working = (file) => {
    const full = path.join(root, file);
    let stat;
    try { stat = fs.lstatSync(full); } catch (e) { if (e.code === 'ENOENT') return null; throw e; }
    if (!inside(root, fs.realpathSync(path.dirname(full)))) throw Error('symlink parent outside folder');
    if (stat.isSymbolicLink()) return { type: 'symlink', target: fs.readlinkSync(full), mode: stat.mode & 0o777 };
    if (!stat.isFile()) throw Error('not a regular file');
    if (stat.size > maxFileBytes || total + stat.size > maxTotalBytes) throw Error('size limit');
    const fd = fs.openSync(full, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
    try {
      const before = fs.fstatSync(fd);
      if (!before.isFile() || before.size > maxFileBytes) throw Error('file changed while reading');
      const buffer = Buffer.alloc(maxFileBytes + 1);
      let length = 0, count;
      while (length < buffer.length && (count = fs.readSync(fd, buffer, length, buffer.length - length, null))) length += count;
      const bytes = buffer.subarray(0, length), after = fs.fstatSync(fd);
      if (before.size !== after.size || before.mtimeMs !== after.mtimeMs || before.ctimeMs !== after.ctimeMs) throw Error('file changed while reading');
      return pack(bytes, after.mode & 0o777);
    } finally { fs.closeSync(fd); }
  };
  for (const [index, file] of paths.entries()) {
    if (!safePath(file) || excludedRecoveryPath(file)) { skipped.push({ path: file, reason: 'excluded sensitive path' }); continue; }
    if (index >= maxFiles || Date.now() - started >= maxMs) { skipped.push({ path: file, reason: 'checkpoint limit' }); continue; }
    try {
      const item = { working: working(file), index: {} };
      for (const row of git('ls-files', '--stage', '-z', '--', file).toString('utf8').split('\0').filter(Boolean)) {
        if (row.slice(row.indexOf('\t') + 1) !== file) throw Error('index path mismatch');
        const [mode, oid, stage] = row.slice(0, row.indexOf('\t')).split(' ');
        if (mode === '160000') { item.index[stage] = { type: 'gitlink', oid }; continue; }
        if (Number(git('cat-file', '-s', oid).toString()) > maxFileBytes) throw Error('index size limit');
        const bytes = git('cat-file', 'blob', oid);
        item.index[stage] = mode === '120000' ? { type: 'symlink', target: bytes.toString('utf8'), mode: 0o777 } : pack(bytes, parseInt(mode, 8) & 0o777);
      }
      files[file] = item;
    } catch (e) { skipped.push({ path: file, reason: e.message }); }
  }
  const content = { version: 1, worktree: root, head, files, skipped };
  const digest = hash(JSON.stringify(content)), last = board.record('recovery-latest', group);
  if (last?.digest === digest) return { ...last, unchanged: true, skipped };
  const at = Date.now(), key = `${group}:${at}:${digest.slice(0, 12)}`, manifest = { ...content, at, claim: claim.id, owner: claim.owner, bytes: total };
  // Content copies are owner-private, including SQLite's sidecars.
  for (const file of [board.file, `${board.file}-wal`, `${board.file}-shm`]) if (fs.existsSync(file)) fs.chmodSync(file, 0o600);
  board.setRecord('recovery', key, manifest, { by: claim.owner, now: at });
  board.setRecord('recovery-latest', group, { key, digest, at, skipped }, { by: claim.owner, now: at });
  const old = board.recordHeaders('recovery').filter((r) => r.key.startsWith(`${group}:`)).sort((a, b) => b.at - a.at);
  for (const r of old.slice(keep)) board.deleteRecord('recovery', r.key);
  return { key, digest, at, skipped };
}

export function exportRecovery(board, key, destination, { session = currentSession() } = {}) {
  const manifest = board.record('recovery', key);
  if (!manifest) throw Error('No recovery checkpoint with that id.');
  const source = board.holderOf({ path: manifest.worktree });
  const parent = fs.realpathSync(path.dirname(destination));
  const destinationWorktree = worktreeOf(parent);
  const target = board.holderOf({ path: parent });
  if (!source || source.stale || !ownsClaim(source, session)
    || !inside(manifest.worktree, parent) || destinationWorktree !== manifest.worktree
    || target?.id !== source.id) throw Error('Export recovery only inside its own currently claimed worktree.');
  if (fs.existsSync(destination)) throw Error('Recovery destination already exists; choose a new folder.');
  for (const file of Object.keys(manifest.files)) if (!safePath(file) || excludedRecoveryPath(file)) throw Error('Unsafe path in recovery checkpoint.');
  fs.mkdirSync(destination, { mode: 0o700 });
  // Register before writing: even an interrupted export must not recursively copy itself.
  board.setRecord('recovery-export', hash(fs.realpathSync(destination)), { destination: fs.realpathSync(destination), checkpoint: key });
  const metadata = { ...manifest, files: {} };
  const write = (file, version, group) => {
    if (!version || version.type !== 'file') return version;
    const target = path.join(destination, group, file);
    fs.mkdirSync(path.dirname(target), { recursive: true, mode: 0o700 });
    const bytes = gunzipSync(Buffer.from(version.data, 'base64'), { maxOutputLength: 1024 * 1024 });
    fs.writeFileSync(target, bytes, { flag: 'wx', mode: 0o600 | (version.mode & 0o100) });
    const { data, ...info } = version;
    return info;
  };
  for (const [file, item] of Object.entries(manifest.files)) {
    metadata.files[file] = { working: write(file, item.working, 'working'), index: {} };
    for (const [stage, value] of Object.entries(item.index)) metadata.files[file].index[stage] = write(file, value, `index-${stage}`);
  }
  // Symlinks and deletions are metadata only: exporting cannot create an escape link.
  fs.writeFileSync(path.join(destination, 'manifest.json'), JSON.stringify(metadata, null, 2), { flag: 'wx', mode: 0o600 });
  return destination;
}
