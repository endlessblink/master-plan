#!/usr/bin/env node
// After the holder's own tool call (S2.123, R-36758): records what its held worktrees look like now, so that before its next call
// anything that differs can be told as someone else's change (hooks/pre-tool.mjs). Never refuses or prints. The 2 s timer is
// best-effort: synchronous filesystem/database work cannot be interrupted by it. Recovery Git reads have their own deadlines.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openBoard, worktreeOf, snapshotOf } from '../board.mjs';
import { ownsClaim } from '../session.mjs';
import { captureRecovery } from '../recovery.mjs';

// Switched off or out of time, it still answers in the caller's shape: Antigravity reads an answer from every hook it runs.
const OFF = process.env.MASTER_PLAN_GATE === 'off' || fs.existsSync(path.join(os.homedir(), '.config', 'master-plan', 'gate.off'));
let agy = false, raw = '';
const done = () => { if (agy || (raw.includes('"conversationId"') && !raw.includes('"hook_event_name"'))) process.stdout.write('{}'); process.exit(0); };
setTimeout(done, Number(process.env.MASTER_PLAN_HOOK_TIMEOUT_MS) > 0 ? Number(process.env.MASTER_PLAN_HOOK_TIMEOUT_MS) : 2000);
process.stdin.on('data', (d) => { raw += d; });
process.stdin.on('end', () => {
  let board;
  if (OFF) done();
  try {
    const payload = JSON.parse(raw || '{}');
    // Antigravity's shape (conversationId, workspacePaths) wants an empty JSON answer; Claude Code and Codex want none.
    agy = !payload.hook_event_name && ('conversationId' in payload || Boolean(payload.toolCall));
    const session = (agy ? payload.conversationId : payload.session_id) || null;
    const wt = worktreeOf(path.resolve(payload.worktree || payload.cwd || (agy && payload.workspacePaths?.[0]) || process.cwd()));
    if (!wt) done();
    board = openBoard({ cwd: wt, busyMs: 1000 });
    // Only the bound holder may record its work; an unbound reservation owns nobody.
    for (const c of board.openClaims().filter((x) => x.worktree && ownsClaim(x, session))) {
      const now = snapshotOf(c.worktree), was = board.record('snapshot', String(c.id));
      // Written only when it changed: most steps change nothing, and a board write is the slow part.
      if (!was || was.head !== now.head || JSON.stringify(was.files) !== JSON.stringify(now.files)) board.setRecord('snapshot', String(c.id), { ...now, at: Date.now() });
      try {
        const saved = captureRecovery(board, c);
        board.setRecord('recovery-status', String(c.id), { at: Date.now(), state: saved ? (saved.skipped.length ? 'partial' : 'captured') : 'clean', checkpoint: saved?.key, skipped: saved?.skipped.length || 0 });
      } catch (e) { board.setRecord('recovery-status', String(c.id), { at: Date.now(), state: 'failed', reason: e.message }); }
    }
  } catch { /* a missed record is not a refusal */ } finally { try { board?.close(); } catch { /* closing never fails the step */ } }
  done();
});
