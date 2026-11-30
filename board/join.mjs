// The finishing owner integrates its own work. Nothing is stashed, reset or forced.
// Conflicts remain in the owner's folder; only that owner may ask for a decision.
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { locate, openBoard, snapshotOf } from './board.mjs';
import { currentSession, ownsClaim } from './session.mjs';

const run = (cwd, ...args) => spawnSync('git', ['-C', cwd, ...args], {
  encoding: 'utf8', timeout: 60_000, maxBuffer: 4 * 1024 * 1024,
  env: { ...process.env, GIT_MERGE_AUTOEDIT: 'no' },
});
const read = (cwd, ...args) => {
  const r = run(cwd, ...args);
  if (r.status !== 0) throw Error(r.error?.message || r.stderr || `git ${args[0]} failed`);
  return r.stdout.trim();
};
const clean = (cwd) => {
  if (read(cwd, 'status', '--porcelain', '--untracked-files=all')) throw Error(`Uncommitted work in ${cwd}; commit or resolve it yourself before joining. Nothing was discarded.`);
};

function earlyCheck(cwd, board, claim, baseTip, tip) {
  const changed = (ref) => read(cwd, 'diff', '--name-only', `${baseTip}...${ref}`).split('\n').filter(Boolean);
  const mine = new Set([...changed(tip), ...Object.keys(snapshotOf(claim.worktree).files)]);
  const overlaps = [];
  for (const other of board.openClaims()) {
    if (other.id === claim.id || other.stale || !other.worktree || !other.branch) continue;
    const files = [...new Set([...changed(`refs/heads/${other.branch}`), ...Object.keys(snapshotOf(other.worktree).files)])].filter((f) => mine.has(f));
    if (files.length) overlaps.push({ owner: other.owner, files });
  }
  const preview = run(cwd, 'merge-tree', '--write-tree', baseTip, tip);
  if (![0, 1].includes(preview.status)) throw Error('The early join check could not finish; no merge was started.');
  return { predictedConflict: preview.status === 1, overlaps, baseTip, tip, checked: Date.now() };
}

export function join({ cwd = process.cwd(), owner, base = 'main', needsDecision = null, check = false } = {}) {
  const here = locate(cwd), session = currentSession(), board = openBoard({ cwd });
  let targetClaim = null;
  try {
    const claim = board.holderOf({ path: here.worktree });
    if (!claim || claim.owner !== owner || claim.stale || !ownsClaim(claim, session)) throw Error('Only the current owning session may join this folder. Claim it through the door first.');
    if (!here.branch || here.branch === base) throw Error('Join from your own work branch, not the project branch.');
    const baseTip = read(cwd, 'rev-parse', '--verify', `refs/heads/${base}^{commit}`);
    const tip = read(cwd, 'rev-parse', 'HEAD');
    const previous = board.record('join', here.branch);
    if (check) {
      const result = earlyCheck(cwd, board, claim, baseTip, tip);
      board.setRecord('join-check', here.branch, result, { by: owner });
      return [result.predictedConflict ? 'Conflicts predicted; resolve them in your own folder when joining.' : 'No conflict predicted with the current project.', ...result.overlaps.map((o) => `Overlapping work with ${o.owner}: ${o.files.join(', ')}`)].join('\n');
    }
    if (needsDecision) {
      if (!previous || previous.state !== 'conflicts' || previous.baseTip !== baseTip || previous.tip !== tip) throw Error('Record an actual unresolved join attempt against the current project before asking for a decision.');
      const conflicts = read(cwd, 'diff', '--name-only', '--diff-filter=U').split('\n').filter(Boolean);
      if (!conflicts.length || read(cwd, 'rev-parse', '--verify', 'MERGE_HEAD') !== baseTip) throw Error('This join no longer has unresolved conflicts against the current project.');
      board.setRecord('join', here.branch, { ...previous, conflicts, state: 'decision', reason: String(needsDecision).slice(0, 1000), since: Date.now() }, { by: owner });
      return 'cannot be joined, needs a decision';
    }
    const target = read(cwd, 'worktree', 'list', '--porcelain').split('\n\n').find((block) => block.split('\n').includes(`branch refs/heads/${base}`));
    const targetPath = target?.split('\n').find((line) => line.startsWith('worktree '))?.slice(9);
    if (!targetPath || path.resolve(targetPath) === here.worktree) throw Error('The project branch needs a separate checked-out folder.');
    clean(here.worktree); clean(targetPath);
    const holder = board.holderOf({ path: targetPath });
    if (holder) throw Error(`Project folder is held by ${holder.owner}; reconcile or release that claim before joining.`);
    // Unique operation owner makes the board's atomic claim exclude another join,
    // even when both calls carry the same session and human-readable owner name.
    targetClaim = board.claim({ owner: `${owner} joining (${randomUUID()})`, session, task: claim.task, worktree: targetPath, branch: base });
    board.touch(claim.id);
    const attempted = { state: 'attempting', base, baseTip, tip, since: Date.now(), worktree: here.worktree };
    board.setRecord('join', here.branch, attempted, { by: owner });
    board.setRecord('join-check', here.branch, earlyCheck(cwd, board, claim, baseTip, tip), { by: owner });
    const merged = run(here.worktree, 'merge', '--no-edit', '--no-autostash', '--no-overwrite-ignore', baseTip);
    if (merged.status !== 0) {
      const conflicts = read(here.worktree, 'diff', '--name-only', '--diff-filter=U').split('\n').filter(Boolean);
      board.setRecord('join', here.branch, { ...attempted, state: conflicts.length ? 'conflicts' : 'failed', conflicts }, { by: owner });
      throw Error(conflicts.length ? `Resolve these conflicts in your own folder, commit, then run join again: ${conflicts.join(', ')}` : 'Joining current project changes failed; inspect your folder before retrying.');
    }
    const joinedTip = read(here.worktree, 'rev-parse', 'HEAD');
    // Recheck after the owner's merge: no update may silently overwrite a new project step.
    clean(targetPath);
    if (read(targetPath, 'rev-parse', 'HEAD') !== baseTip || read(targetPath, 'symbolic-ref', '--short', 'HEAD') !== base) throw Error('The project moved while you prepared the join; inspect it and retry.');
    const promoted = run(targetPath, 'merge', '--ff-only', '--no-autostash', '--no-overwrite-ignore', joinedTip);
    if (promoted.status !== 0) throw Error('The project could not take the prepared work; nothing was forced. Inspect and retry.');
    if (read(targetPath, 'rev-parse', 'HEAD') !== joinedTip) throw Error('Project read-back differs from the prepared work.');
    board.setRecord('join', here.branch, { ...attempted, state: 'joined', tip: joinedTip, joined: Date.now() }, { by: owner });
    return 'inside the project';
  } finally {
    try { if (targetClaim) board.release({ owner: targetClaim.owner, worktree: targetClaim.worktree, how: 'let-go' }); } finally { board.close(); }
  }
}
