#!/usr/bin/env node
// At session start (S2.123 phase 2): the open claims on this project's board, only those (who, task, worktree, branch, since), so an
// agent knows what not to touch before it starts. A project with no plan file has no board, and is told so plainly.
import fs from 'node:fs';
import path from 'node:path';
import { openBoard, worktreeOf } from '../board.mjs';

const when = (t) => new Date(t).toISOString().replace('T', ' ').slice(0, 16);
// Antigravity (conversationId, workspacePaths; no hook_event_name) takes its words as an injected system message and always wants JSON.
let agy = false;
const out = (text) => {
  process.stdout.write(JSON.stringify(agy ? { injectSteps: [{ systemMessage: { systemMessage: text } }] } : { hookSpecificOutput: { hookEventName: 'SessionStart', additionalContext: text } }));
  process.exit(0);
};
const quiet = () => { if (agy) process.stdout.write('{}'); process.exit(0); };

let raw = '';
const timeout = Number(process.env.MASTER_PLAN_HOOK_TIMEOUT_MS) > 0 ? Number(process.env.MASTER_PLAN_HOOK_TIMEOUT_MS) : 2000;
setTimeout(() => { if (agy || (raw.includes('"conversationId"') && !raw.includes('"hook_event_name"'))) process.stdout.write('{}'); process.exit(0); }, timeout);
process.stdin.on('data', (d) => { raw += d; });
process.stdin.on('end', () => {
  let payload = {};
  try { payload = JSON.parse(raw || '{}'); } catch { /* defaults */ }
  agy = !payload.hook_event_name && 'conversationId' in payload;
  const at = path.resolve(payload.worktree || payload.cwd || (agy && payload.workspacePaths?.[0]) || process.cwd());
  const wt = worktreeOf(at);
  if (!wt) quiet();
  if (!fs.existsSync(path.join(wt, 'MASTER_PLAN.md'))) out('This project has no board (no MASTER_PLAN.md), so claims are not kept or enforced here.');
  let board;
  try {
    board = openBoard({ cwd: wt });
    const open = board.openClaims();
    const cfg = (() => { try { return JSON.parse(fs.readFileSync(path.join(wt, '.master-plan.json'), 'utf8')); } catch { return null; } })();
    // Notes the other agents left through the door in the last day (R-37031); this session counts as told them from now.
    const session = (agy ? payload.conversationId : payload.session_id) || null;
    const recent = board.notes({ since: Date.now() - 24 * 3600_000 }).filter((n) => n.session !== session).slice(-5);
    try { board.untoldNotes(session); } catch { /* a missed mark only repeats a note once */ }
    const notes = recent.length ? `\nNotes from the other agents (leave yours through the door: note --owner <you> "<words>"):\n${recent.map((n) => `- ${when(n.at)} UTC, ${n.by}: ${n.text}`).join('\n')}` : '';
    if (!open.length) out(`Board: nothing is claimed in this project right now. Claim your piece before your first write${cfg?.door ? ` (${cfg.door})` : ''}.${notes}`);
    const lines = open.map((c) => `- ${c.owner} holds ${c.task || 'a piece'}: worktree ${c.worktree ? path.relative(path.dirname(board.project.common), c.worktree) || '.' : '-'}, branch ${c.branch || '-'}, since ${when(c.since)} UTC${c.stale ? ` (no sign of life since ${when(c.seen)} UTC: it blocks nobody and can be taken over)` : ''}`);
    out(`Board, open claims (do not write, stash, reset, check out, merge or rebase what someone else holds):\n${lines.join('\n')}${notes}`);
  } catch { quiet(); } finally { board?.close(); }
});
