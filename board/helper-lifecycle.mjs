// D23: the supervisor supplies a durable result reference only after this exact run ends.
// This local door validates identity, not the external result store: the supervisor must
// read that store and current execution state first. No terminal, provider or queue lives here.
import { currentSession } from './session.mjs';

const validId = (value) => typeof value === 'string' && /^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,199}$/.test(value);
export function startHelper(board, { request, owner, task = null, session = null }) {
  if (!session) {
    const providerSession = process.env.CODEX_THREAD_ID || process.env.CLAUDE_CODE_SESSION_ID;
    if (process.env.MASTER_PLAN_SESSION && providerSession && process.env.MASTER_PLAN_SESSION !== providerSession) throw Error('Inherited board session disagrees with helper provider session; correct the launcher identity.');
    session = currentSession();
  }
  if (!validId(request) || !validId(session) || typeof owner !== 'string' || !owner.trim() || owner.length > 120) throw Error('Helper start needs a request id, owner and its own provider session.');
  return board.transaction(() => {
    const previous = board.record('helper-run', request);
    if (previous) {
      if (previous.state !== 'started' || previous.session !== session || previous.worktree !== board.project.worktree || previous.owner !== owner || previous.task !== task) throw Error('Helper request already belongs to a different or ended run.');
      const held = board.openClaims().find((c) => c.id === previous.claimId);
      if (!held || held.session !== session) throw Error('Helper claim changed; do not recreate it from an old request.');
      board.touch(held.id);
      return previous;
    }
    // A unique owner per run prevents same-session helpers from sharing a claim.
    const claim = board.claim({ owner: `${owner} [${request}]`, task, session, worktree: board.project.worktree, branch: board.project.branch });
    const run = { state: 'started', request, owner, task, session, worktree: claim.worktree, branch: claim.branch, claimId: claim.id, startedAt: Date.now() };
    board.setRecord('helper-run', request, run, { by: owner });
    return run;
  });
}

export function finishHelper(board, { request, receipt }) {
  if (!validId(request) || !receipt || !validId(receipt.session) || receipt.runEnded !== true
    || typeof receipt.resultRef !== 'string' || !receipt.resultRef.trim() || receipt.resultRef.length > 2048
    || !/^[a-f0-9]{64}$/.test(receipt.resultDigest || '')) throw Error('Helper release needs its recorded result reference/digest and confirmation that the exact run ended.');
  const result = { session: receipt.session, resultRef: receipt.resultRef, resultDigest: receipt.resultDigest, runEnded: true };
  return board.transaction(() => {
    const run = board.record('helper-run', request);
    if (!run || run.session !== result.session || run.worktree !== board.project.worktree) throw Error('Result does not match this helper run.');
    if (run.state === 'released') {
      if (JSON.stringify(run.result) !== JSON.stringify(result)) throw Error('Helper already released with a different result.');
      return run;
    }
    const held = board.openClaims().find((c) => c.id === run.claimId);
    if (!held || held.session !== run.session || held.worktree !== run.worktree) throw Error('Helper claim changed; no replacement claim was released.');
    // A completed run is not necessarily shipped/merged. Preserve that distinction.
    board.release({ owner: held.owner, worktree: held.worktree, how: 'let-go' });
    const releasedBy = currentSession() || 'local caller (unidentified)';
    const finished = { ...run, state: 'released', result, releasedAt: Date.now(), releasedBy };
    board.setRecord('helper-run', request, finished, { by: releasedBy });
    return finished;
  });
}
