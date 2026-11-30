// What the board and git already know, read back in plain words (S2.123; no store of its own beyond the board's records).
//   folders(): every work folder of the project and whether it is finished (R-37049, R-37050). It only lists; it removes nothing.
//   work():    one plain line per piece of work: who, what, and exactly one of three states (R-37061). No git words for the reader.
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { openBoard, locate } from './board.mjs';

const real = (p) => { try { return fs.realpathSync(p); } catch { return path.resolve(p); } };
const run = (cwd, ...args) => spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' });
const out = (cwd, ...args) => { const r = run(cwd, ...args); return r.status === 0 ? r.stdout.trim() : null; };
const when = (t) => new Date(t).toISOString().replace('T', ' ').slice(0, 16);
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

/** The project's main line: `main` or `master` when there is one, else the branch the main checkout is on. */
function baseOf(common, mainDir, asked) {
  if (asked) return asked;
  for (const name of ['main', 'master']) if (out(common, 'rev-parse', '--verify', '--quiet', `refs/heads/${name}`)) return name;
  return out(mainDir, 'symbolic-ref', '--quiet', '--short', 'HEAD');
}
function worktrees(common) {
  const list = [];
  for (const block of (out(common, 'worktree', 'list', '--porcelain') || '').split('\n\n')) {
    const w = {};
    for (const line of block.split('\n')) {
      if (line.startsWith('worktree ')) w.path = real(line.slice(9));
      else if (line.startsWith('branch refs/heads/')) w.branch = line.slice(18);
      else if (line === 'detached') w.detached = true;
      else if (line.startsWith('prunable')) w.missing = true;
    }
    if (w.path) list.push(w);
  }
  return list;
}

export function folders({ cwd = process.cwd(), base: asked = null } = {}) {
  const here = locate(cwd);
  const mainDir = path.basename(here.common) === '.git' ? path.dirname(here.common) : here.worktree;
  const base = baseOf(here.common, mainDir, asked);
  const board = openBoard({ cwd: here.worktree });
  let all;
  try { all = board.claims({ all: true }); } finally { board.close(); }
  const lines = [];
  let finished = 0, total = 0;
  for (const w of worktrees(here.common)) {
    const inside = path.relative(mainDir, w.path);
    const name = w.path === real(mainDir) ? `${w.path} (main checkout)` : inside.startsWith('..') ? `${w.path} (outside the project folder)` : inside;
    const mine = all.filter((c) => c.worktree === w.path || (w.branch && c.branch === w.branch));
    const open = mine.find((c) => c.released == null), last = mine.filter((c) => c.released != null).pop();
    if (w.path === real(mainDir)) { lines.push(`main checkout\t${name}\t${open && !open.stale ? `held by ${open.owner} (${open.task || 'no task'}) since ${when(open.since)} UTC` : 'the project itself; never cleaned'}`); continue; }
    total += 1;
    if (open && !open.stale) { lines.push(`in use\t${name}\theld by ${open.owner} (${open.task || 'no task'}) since ${when(open.since)} UTC`); continue; }
    const why = [], notes = [];
    if (w.missing) why.push('its folder is already gone (only git still lists it)');
    const dirty = w.missing ? 0 : (out(w.path, 'status', '--porcelain', '--untracked-files=normal') || '').split('\n').filter(Boolean).length;
    if (dirty) why.push(`${plural(dirty, 'uncommitted file')}`);
    const ahead = w.missing || !base ? 0 : Number(out(w.path, 'rev-list', '--count', `${base}..HEAD`) || 0);
    if (ahead) why.push(`${plural(ahead, 'commit')} not in ${base}`);
    if (open) notes.push(`claimed by ${open.owner} (${open.task || 'no task'}) but no sign of life since ${when(open.seen)} UTC`);
    if (last) notes.push(`released (${last.releasedHow}) by ${last.owner} on ${when(last.released)} UTC`);
    if (!mine.length) notes.push('never claimed on the board');
    if (why.length) lines.push(`keep\t${name}\t${[...why, ...notes].join('; ')}`);
    else { finished += 1; lines.push(`finished\t${name}\t${[`nobody holds it, nothing uncommitted, its work is already in ${base}`, ...notes].join('; ')}`); }
  }
  lines.push(`${finished} of ${plural(total, 'work folder')} are finished. This lists only: the door never removes a folder. Removing one is for its owner or the project's owner, after checking that nothing installed still runs from it.`);
  return lines;
}

/** The plan's own words for a task id: the title cell of its row in MASTER_PLAN.md, up to its first bracket or colon. */
function plainName(planText, id) {
  if (!id) return 'work with no task named';
  const forms = new Set([id, id.replace(/\./g, '-'), id.replace(/-/g, '.')]);
  for (const line of planText.split('\n')) {
    if (!line.startsWith('|')) continue;
    const cells = line.split('|').map((c) => c.trim()).filter(Boolean);
    if (!cells.some((c) => forms.has(c))) continue;
    const title = cells.filter((c) => !forms.has(c)).sort((a, b) => b.length - a.length)[0] || '';
    const short = title.split(/ \(|: | — /)[0].trim();
    if (short) return short.length > 90 ? `${short.slice(0, 88)}…` : short;
  }
  return `task ${id}`;
}

export function work({ cwd = process.cwd(), base: asked = null, days = 14, now = Date.now() } = {}) {
  const here = locate(cwd);
  const mainDir = path.basename(here.common) === '.git' ? path.dirname(here.common) : here.worktree;
  const base = baseOf(here.common, mainDir, asked);
  let plan = '';
  try { plan = fs.readFileSync(path.join(mainDir, 'MASTER_PLAN.md'), 'utf8'); } catch { /* no plan file: tasks are named by their id */ }
  const board = openBoard({ cwd: here.worktree });
  const lines = [];
  try {
    const seen = new Set();
    for (const c of board.claims({ all: true }).reverse()) {   // the newest claim of each piece speaks for it
      const branch = c.branch || (c.worktree && fs.existsSync(c.worktree) ? out(c.worktree, 'symbolic-ref', '--quiet', '--short', 'HEAD') : null);
      const key = branch || c.worktree;
      if (!key || seen.has(key)) continue;
      seen.add(key);
      const tip = branch ? out(here.common, 'rev-parse', '--verify', '--quiet', `refs/heads/${branch}`) : null;
      let state;
      if (!tip) { if (c.releasedHow !== 'shipped') continue; state = 'inside the project'; }
      else if (branch === base) continue;   // the project's own line is not a piece of work waiting to join
      else if (run(here.common, 'merge-base', '--is-ancestor', tip, base).status === 0) {
        // Everything it has is already in the project. A claim that has made nothing yet is still just a folder.
        const made = (Number(out(here.common, 'log', '-1', '--format=%ct', tip) || 0) + 1) * 1000 > c.since;   // git keeps whole seconds
        state = c.released != null || made ? 'inside the project' : "still only in that agent's folder";
      } else {
        const attempt = board.record('join', key);
        const currentBase = out(here.common, 'rev-parse', '--verify', `refs/heads/${base}`);
        const unresolved = attempt?.state === 'decision' && c.worktree && out(c.worktree, 'rev-parse', '--verify', 'MERGE_HEAD') === currentBase && out(c.worktree, 'diff', '--name-only', '--diff-filter=U');
        if (unresolved && attempt.tip === tip && attempt.baseTip === currentBase) {
          const d = new Date(attempt.since);
          state = `cannot be joined, needs a decision (since ${d.getDate()} ${d.toLocaleString('en-GB', { month: 'short' })} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')})`;
        } else state = "still only in that agent's folder";
      }
      if (state === 'inside the project' && c.released != null && now - c.released > days * 86_400_000) continue;   // old news
      lines.push(`${c.owner}: ${plainName(plan, c.task)} — ${state}`);
    }
  } finally { board.close(); }
  return lines.length ? lines.reverse() : ['no work is recorded on the board yet'];
}
