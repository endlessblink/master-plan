// The project board's claims (S2.123; his words R-36538 "אני רוצה שכמה סוכנים יוכלו לעבוד במקביל בביטחון בלי לדרוס אחד את השני").
// Self-contained on purpose: it is meant to move into the master-plan plugin unchanged (R-36578), so it knows nothing about any one
// project. The project is found from where the agent stands (its git repository); every worktree of that repository reads one board.
// The board lives in the user's home data folder (MASTER_PLAN_HOME, default ~/.local/share/master-plan/boards), keyed by the
// repository's real git folder (R-36867): no stash, checkout, reset, re-clone or deletion of a repo can remove it, a backup of .git
// never catches it half-written, and it is never synced even if a project moves into a synced folder. One open claim per worktree and per branch; the
// main checkout is claimable like any worktree (R-36715, "סוכן אחד בכל פעם").
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
function sqlite() {
  const emit = process.emitWarning;
  process.emitWarning = (warning, ...rest) => (String(warning).includes('SQLite') ? undefined : emit.call(process, warning, ...rest));
  try { return require('node:sqlite'); } finally { process.emitWarning = emit; }
}

const HOW = new Set(['shipped', 'let-go', 'handed']);
/** A claim with no sign of life for this long is stale: it blocks nobody, and anyone may take it over (recorded as expired). The
 * holder's own tool calls are its sign of life (hooks/pre-tool.mjs), and so is claiming again through the door. */
export const STALE_MS = (Number(process.env.MASTER_PLAN_CLAIM_STALE_MIN) > 0 ? Number(process.env.MASTER_PLAN_CLAIM_STALE_MIN) : 30) * 60_000;
const real = (p) => { try { return fs.realpathSync(p); } catch { return path.resolve(p); } };
const git = (cwd, ...args) => {
  const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' });
  if (r.status !== 0) throw Error(`not a git project: ${cwd}`);
  return r.stdout.trim();
};

/** Where the agent stands: its worktree's root, its branch, and the project's shared git folder. */
export function locate(cwd = process.cwd()) {
  const worktree = real(git(cwd, 'rev-parse', '--show-toplevel'));
  const common = real(path.resolve(worktree, git(cwd, 'rev-parse', '--git-common-dir')));
  let branch = null;
  try { branch = git(cwd, 'symbolic-ref', '--quiet', '--short', 'HEAD') || null; } catch { /* detached */ }
  return { worktree, branch, common };
}

export const boardsHome = () => path.join(process.env.MASTER_PLAN_HOME || path.join(os.homedir(), '.local', 'share', 'master-plan'), 'boards');
/** A session keeps its claims when its tool cwd moves outside Git. Read the existing
 * boards, never a second session index. Missing/broken databases throw to fail-open. */
export function sessionWorktrees(session) {
  if (!session || !fs.existsSync(boardsHome())) return [];
  const { DatabaseSync } = sqlite(), out = [];
  const files = process.env.MASTER_PLAN_BOARD ? [process.env.MASTER_PLAN_BOARD]
    : fs.readdirSync(boardsHome()).filter((f) => f.endsWith('.db')).map((f) => path.join(boardsHome(), f));
  for (const file of files) {
    const db = new DatabaseSync(file, { readOnly: true });
    try {
      db.exec('PRAGMA busy_timeout=100');
      for (const c of db.prepare('SELECT worktree FROM claims WHERE session=? AND released IS NULL AND seen>=?').all(session, Date.now() - STALE_MS)) {
        if (c.worktree && fs.existsSync(c.worktree)) out.push(c.worktree);
      }
    } finally { db.close(); }
  }
  return out;
}
const projectName = (common) => path.basename(path.basename(common) === '.git' ? path.dirname(common) : common).replace(/[^A-Za-z0-9._-]+/g, '-') || 'project';
/** The board file of a repository: <home>/boards/<name>-<12 hex of its real git folder>.db. */
export function boardFileFor(common) {
  return path.join(boardsHome(), `${projectName(common)}-${crypto.createHash('sha256').update(common).digest('hex').slice(0, 12)}.db`);
}

/** The worktree a path belongs to (the deepest one containing it), or null outside the project. */
export function worktreeOf(file) {
  let dir = real(fs.existsSync(file) && fs.statSync(file).isDirectory() ? file : path.dirname(file));
  while (!fs.existsSync(dir)) dir = path.dirname(dir);
  try { return real(git(dir, 'rev-parse', '--show-toplevel')); } catch { return null; }
}

/** The stash entries of the project, newest first, with the branch each was made on. */
export function stashes(cwd) {
  const r = spawnSync('git', ['-C', cwd, 'stash', 'list', '--format=%H%x09%gs'], { encoding: 'utf8', timeout: 1000 });
  return String(r.status === 0 ? r.stdout : '').split('\n').filter(Boolean).map((line, n) => {
    const [sha, text] = line.split('\t');
    return { n, sha, text, branch: /^(?:WIP on|On) (.+?): /.exec(text)?.[1] || null };
  });
}

/** What a worktree looks like now: its branch tip and every changed or new file with its size and time (R-36758). */
export function snapshotOf(worktree) {
  let head = null;
  try { head = git(worktree, 'rev-parse', 'HEAD'); } catch { /* no commit yet */ }
  const r = spawnSync('git', ['-C', worktree, 'status', '--porcelain=v1', '-z', '--untracked-files=all'], { encoding: 'utf8' });
  const files = {};
  const parts = String(r.stdout || '').split('\0').filter(Boolean);
  for (let i = 0; i < parts.length; i++) {
    const code = parts[i].slice(0, 2), file = parts[i].slice(3);
    if (code.startsWith('R') || code.startsWith('C')) i += 1;   // a rename carries its old name next
    try { const s = fs.statSync(path.join(worktree, file)); files[file] = `${s.size}:${Math.floor(s.mtimeMs)}`; } catch { files[file] = 'deleted'; }
  }
  return { head, files };
}

/** What changed between two snapshots: files new or different, files no longer changed (reverted, stashed or committed), a moved tip. */
export function snapshotDiff(was, now) {
  const changed = Object.keys(now.files).filter((f) => was.files[f] !== now.files[f]);
  const gone = Object.keys(was.files).filter((f) => !(f in now.files));
  return { changed, gone, moved: was.head && now.head && was.head !== now.head ? { from: was.head, to: now.head } : null };
}

class ClaimRefused extends Error {
  constructor(holder) {
    super(`held by ${holder.owner} since ${new Date(holder.since).toISOString()} (${holder.task || 'no task'}; worktree ${holder.worktree || '-'}; branch ${holder.branch || '-'})`
      + (holder.stale ? `; no sign of life since ${new Date(holder.seen).toISOString()}, so it can be taken over (--take-over)` : ''));
    this.holder = holder;
  }
}

const row = (r) => r && ({ id: r.id, task: r.task, owner: r.owner, session: r.session, worktree: r.worktree, branch: r.branch,
  since: r.since, seen: r.seen, released: r.released, releasedHow: r.released_how, to: r.handed_to,
  stale: r.released == null && Date.now() - r.seen > STALE_MS });

/** Opens the project's board. `file` overrides where it lives (MASTER_PLAN_BOARD does too). */
export function openBoard({ cwd = process.cwd(), file = process.env.MASTER_PLAN_BOARD, busyMs = 10_000 } = {}) {
  const here = locate(cwd);
  const boardFile = file || boardFileFor(here.common);
  fs.mkdirSync(path.dirname(boardFile), { recursive: true });
  const { DatabaseSync } = sqlite();
  const db = new DatabaseSync(boardFile);
  db.exec(`PRAGMA busy_timeout=${Math.max(0, Math.floor(busyMs))}`);
  // Two agents opening a new board at the same second: switching it to WAL takes the whole file, and SQLite does not wait for that
  // on its own ("database is locked", seen 28 Nov under load). Retry the setup for up to 5 s; every later write waits by busy_timeout.
  const setup = () => db.exec(`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
    CREATE TABLE IF NOT EXISTS claims (id INTEGER PRIMARY KEY, task TEXT, owner TEXT NOT NULL, session TEXT, worktree TEXT, branch TEXT,
      since INTEGER NOT NULL, seen INTEGER NOT NULL, released INTEGER, released_how TEXT, handed_to TEXT);
    CREATE TABLE IF NOT EXISTS records (kind TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, at INTEGER NOT NULL, by TEXT,
      PRIMARY KEY (kind, key));`);
  for (let tries = 0; ; tries++) {
    try { setup(); break; } catch (e) {
      if (!/locked|busy/i.test(e.message) || tries >= 50) { db.close(); throw e; }
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 100);
    }
  }
  // Which repository this board belongs to, so a repo that moved can find and adopt it (door: boards / adopt).
  if (!db.prepare("SELECT 1 FROM records WHERE kind='board' AND key='repo'").get()) {
    db.prepare("INSERT OR IGNORE INTO records (kind, key, value, at, by) VALUES ('board', 'repo', ?, ?, 'board')").run(JSON.stringify({ common: here.common, name: projectName(here.common) }), Date.now());
  }
  let inTransaction = false;
  const tx = (fn) => {
    if (inTransaction) return fn(); // synchronous compound board operations share one commit/rollback
    db.exec('BEGIN IMMEDIATE'); inTransaction = true;
    try { const out = fn(); db.exec('COMMIT'); return out; }
    catch (e) { db.exec('ROLLBACK'); throw e; }
    finally { inTransaction = false; }
  };
  const open = () => db.prepare('SELECT * FROM claims WHERE released IS NULL ORDER BY id').all().map(row);
  const clash = (claims, { worktree, branch }) => claims.find((c) => (worktree && c.worktree === worktree) || (branch && c.branch === branch));

  return {
    file: boardFile, project: here,
    close: () => db.close(),
    transaction: tx, // synchronous callbacks only; never pass async work across the transaction
    openClaims: open,
    claims: ({ all = false } = {}) => (all ? db.prepare('SELECT * FROM claims ORDER BY id').all().map(row) : open()),
    /** Take a piece. Refused, naming the holder, when its worktree or branch is held by someone else; the same owner refreshes it. */
    claim({ task = null, owner, session = null, worktree = null, branch = null, takeOver = false, now = Date.now() }) {
      if (!owner) throw Error('a claim needs an owner');
      if (!worktree && !branch) throw Error('a claim needs a worktree or a branch');
      const wt = worktree ? real(worktree) : null;
      return tx(() => {
        const held = clash(open(), { worktree: wt, branch });
        // A dead holder's claim (stale) is taken over only when asked, and the board records it: released as expired, handed to the new owner.
        const differentSession = held?.session && held.session !== session;
        if (held && (held.owner !== owner || differentSession) && takeOver && held.stale) {
          db.prepare('UPDATE claims SET released=?, released_how=?, handed_to=? WHERE id=?').run(now, 'expired', owner, held.id);
          const r = db.prepare('INSERT INTO claims (task, owner, session, worktree, branch, since, seen) VALUES (?,?,?,?,?,?,?)').run(task ?? held.task, owner, session, wt ?? held.worktree, branch ?? held.branch, now, now);
          return { ...row(db.prepare('SELECT * FROM claims WHERE id=?').get(r.lastInsertRowid)), tookOver: held };
        }
        if (held && (held.owner !== owner || differentSession)) throw new ClaimRefused(held);
        if (held) { db.prepare('UPDATE claims SET seen=?, task=COALESCE(?, task), session=COALESCE(?, session) WHERE id=?').run(now, task, session, held.id); return { ...held, session: session || held.session, seen: now, stale: false }; }
        const r = db.prepare('INSERT INTO claims (task, owner, session, worktree, branch, since, seen) VALUES (?,?,?,?,?,?,?)').run(task, owner, session, wt, branch, now, now);
        return row(db.prepare('SELECT * FROM claims WHERE id=?').get(r.lastInsertRowid));
      });
    },
    /** Let it go: only the holder can; `how` is shipped, let-go or handed (then `to` names the next owner, who holds it from now). */
    release({ worktree = null, branch = null, task = null, owner, how, to = null, now = Date.now() }) {
      if (!HOW.has(how)) throw Error('release says how: shipped, let-go or handed');
      if (how === 'handed' && !to) throw Error('a hand-off names who takes it');
      const wt = worktree ? real(worktree) : null;
      return tx(() => {
        const claims = open();
        const held = (wt || branch) ? clash(claims, { worktree: wt, branch }) : claims.find((c) => c.owner === owner && (!task || c.task === task));
        if (!held) throw Error('nothing held there');
        if (held.owner !== owner) throw new ClaimRefused(held);
        db.prepare('UPDATE claims SET released=?, released_how=?, handed_to=? WHERE id=?').run(now, how, to, held.id);
        let next = null;
        if (how === 'handed') {
          const r = db.prepare('INSERT INTO claims (task, owner, session, worktree, branch, since, seen) VALUES (?,?,?,?,?,?,?)').run(held.task, to, null, held.worktree, held.branch, now, now);
          next = row(db.prepare('SELECT * FROM claims WHERE id=?').get(r.lastInsertRowid));
        }
        return { released: { ...held, released: now, releasedHow: how, to }, next };
      });
    },
    /** Sign of life: the open claims of this session are seen now (at most one write a minute). */
    heartbeat(session, now = Date.now()) {
      if (!session) return 0;
      return Number(db.prepare('UPDATE claims SET seen=? WHERE released IS NULL AND session=? AND seen < ?').run(now, session, now - 60_000).changes || 0);
    },
    /** Sign of life of one claim, for a holder known without a session (the git floor; at most one write a minute). */
    touch(id, now = Date.now()) {
      return Number(db.prepare('UPDATE claims SET seen=? WHERE released IS NULL AND id=? AND seen < ?').run(now, id, now - 60_000).changes || 0);
    },
    /** Who holds the worktree a path is in (or a branch). Null when nobody does. */
    holderOf({ path: file = null, branch = null }) {
      const wt = file ? worktreeOf(file) : null;
      return clash(open(), { worktree: wt, branch }) || null;
    },
    /** A note for the other agents (R-37031): who wrote it, when, and from which session (so its writer is not told its own). */
    addNote({ text, by, session = null, now = Date.now() }) {
      const words = String(text || '').replace(/\s+/g, ' ').trim().slice(0, 600);
      if (!words) throw Error('a note needs words');
      if (!by) throw Error('a note says who wrote it (--owner)');
      tx(() => db.prepare('INSERT INTO records (kind, key, value, at, by) VALUES (?,?,?,?,?)').run('note', `${String(now).padStart(15, '0')}-${crypto.randomBytes(3).toString('hex')}`, JSON.stringify({ text: words, session }), now, by));
      return { text: words, by, at: now };
    },
    /** Notes written after `since`, oldest first. */
    notes({ since = 0 } = {}) {
      return db.prepare("SELECT value, at, by FROM records WHERE kind='note' AND at > ? ORDER BY key").all(since).map((r) => ({ ...JSON.parse(r.value), at: r.at, by: r.by }));
    },
    /** The notes one session has not been told yet (and did not write), marking them told. A session never seen before is told the last
     * hour's notes: it may have been running before the board was installed. */
    untoldNotes(session, { now = Date.now(), mark = true } = {}) {
      if (!session) return [];
      const seen = db.prepare("SELECT value FROM records WHERE kind='note-seen' AND key=?").get(session);
      const since = seen ? Number(JSON.parse(seen.value)) : now - 3600_000;
      const fresh = this.notes({ since }).filter((n) => n.session !== session);
      // Written only when there is something new to remember: most steps find nothing, and a board write is the slow part.
      if (mark && (!seen || fresh.length)) this.setRecord('note-seen', session, now, { now });
      return fresh;
    },
    /** Shared records (exceptions, the active task of a worktree): kept here, where no stash can take them. */
    setRecord(kind, key, value, { by = null, now = Date.now() } = {}) {
      tx(() => db.prepare('INSERT INTO records (kind, key, value, at, by) VALUES (?,?,?,?,?) ON CONFLICT(kind, key) DO UPDATE SET value=excluded.value, at=excluded.at, by=excluded.by').run(kind, key, JSON.stringify(value), now, by));
    },
    record(kind, key) { const r = db.prepare('SELECT value FROM records WHERE kind=? AND key=?').get(kind, key); return r ? JSON.parse(r.value) : null; },
    records(kind) { return db.prepare('SELECT key, value, at, by FROM records WHERE kind=? ORDER BY key').all(kind).map((r) => ({ key: r.key, value: JSON.parse(r.value), at: r.at, by: r.by })); },
    recordHeaders(kind) { return db.prepare('SELECT key, at, by FROM records WHERE kind=? ORDER BY at').all(kind); },
    deleteRecord(kind, key) { return Number(db.prepare('DELETE FROM records WHERE kind=? AND key=?').run(kind, key).changes); },
  };
}

/** Boards whose recorded repository no longer exists (it moved, often under a new folder name): candidates to adopt, those with this
 * repository's name first. */
export function orphanBoards(common) {
  const name = projectName(common), out = [];
  let files = [];
  try { files = fs.readdirSync(boardsHome()).filter((f) => f.endsWith('.db')).sort((a, b) => Number(b.startsWith(`${name}-`)) - Number(a.startsWith(`${name}-`))); } catch { return out; }
  const { DatabaseSync } = sqlite();
  for (const f of files) {
    const file = path.join(boardsHome(), f);
    if (file === boardFileFor(common)) continue;
    try {
      const db = new DatabaseSync(file, { readOnly: true });
      try {
        const repo = JSON.parse(db.prepare("SELECT value FROM records WHERE kind='board' AND key='repo'").get()?.value || 'null');
        const open = db.prepare('SELECT COUNT(*) AS n FROM claims WHERE released IS NULL').get().n;
        if (repo?.common && !fs.existsSync(repo.common)) out.push({ file, common: repo.common, name: repo.name || projectName(repo.common), open });
      } finally { db.close(); }
    } catch { /* not a board */ }
  }
  return out;
}

/** Adopt a moved repository's old board: allowed only while this repository's own board holds nothing; the old file then becomes this
 * repository's board (one board per repository) and records the new place. */
export function adoptBoard({ cwd = process.cwd(), from }) {
  const here = locate(cwd), target = boardFileFor(here.common);
  if (!from || !fs.existsSync(from)) throw Error(`no board at ${from}`);
  if (path.resolve(from) === target) throw Error('that is already this repository\'s board');
  const { DatabaseSync } = sqlite();
  if (fs.existsSync(target)) {
    const db = new DatabaseSync(target);
    try {
      const used = db.prepare('SELECT COUNT(*) AS n FROM claims').get().n + db.prepare("SELECT COUNT(*) AS n FROM records WHERE NOT (kind='board' AND key='repo')").get().n;
      if (used) throw Error('this repository already has a board with claims or records; nothing was changed');
    } finally { db.close(); }
  }
  const old = new DatabaseSync(from);
  try { old.exec('PRAGMA wal_checkpoint(TRUNCATE)'); } finally { old.close(); }
  for (const f of [target, `${target}-wal`, `${target}-shm`]) fs.rmSync(f, { force: true });
  fs.renameSync(from, target);
  for (const s of ['-wal', '-shm']) fs.rmSync(`${from}${s}`, { force: true });
  const db = new DatabaseSync(target);
  try { db.prepare("UPDATE records SET value=?, at=? WHERE kind='board' AND key='repo'").run(JSON.stringify({ common: here.common, name: projectName(here.common), adoptedFrom: from }), Date.now()); } finally { db.close(); }
  return { file: target };
}
