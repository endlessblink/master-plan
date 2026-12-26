#!/usr/bin/env node
// The git floor (S2.123 phase 3, R-37036): the board's refusals for ANY agent, also one with no hook system, because git itself asks.
// Git calls this (through the small stub the door installs as the repository's reference-transaction hook, shared by every worktree)
// before it changes any branch or the stash. It protects history, not files:
//   - a held branch is not moved, reset, committed to or deleted by anyone but its holder, from any worktree, by any git command;
//   - nothing is stashed out of a held worktree by anyone but its holder (git refuses before it touches the files).
// It cannot stop a plain file write or a checkout's file changes (git has no hook before those); the holder is told of such changes by
// the board's notice (hooks/pre-tool.mjs).
// Who is the holder: a claim bound to a session belongs to the process that carries that session's marker (Claude Code and Codex put
// theirs in every command they run; any other agent can set MASTER_PLAN_SESSION). Unbound records are reservations, never ownership. Exit 3 refuses; everything else lets git through.
// Fail-open (R-36742): the off switch, a dead holder, an unreadable board, any error or more than 2 s let git through, with one line.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { currentSession, ownsClaim } from '../session.mjs';

const session = currentSession();
const letThrough = (why) => { process.stderr.write(`master-plan board: could not check (${String(why).slice(0, 160)}); git was let through.\n`); process.exit(0); };
if (process.argv[2] !== 'prepared') process.exit(0);
if (process.env.MASTER_PLAN_GATE === 'off' || fs.existsSync(path.join(os.homedir(), '.config', 'master-plan', 'gate.off'))) process.exit(0);
const timeout = Number(process.env.MASTER_PLAN_HOOK_TIMEOUT_MS) > 0 ? Number(process.env.MASTER_PLAN_HOOK_TIMEOUT_MS) : 2000;
setTimeout(() => letThrough(`it took more than ${timeout} ms`), timeout);
// Git hands its hooks its own view of the repository (GIT_DIR and friends); the board must find worktrees by path, as everyone does.
for (const k of Object.keys(process.env)) if (/^GIT_(DIR|WORK_TREE|INDEX_FILE|COMMON_DIR|PREFIX|OBJECT_DIRECTORY|ALTERNATE_OBJECT_DIRECTORIES|NAMESPACE)$/.test(k)) delete process.env[k];

const when = (t) => new Date(t).toISOString().replace('T', ' ').slice(0, 16);

async function main(lines) {
  const updates = lines.map((l) => l.split(' ')).filter((p) => p.length >= 3).map(([, to, ...ref]) => ({ to, ref: ref.join(' ') }))
    .filter((u) => u.ref.startsWith('refs/heads/') || u.ref === 'refs/stash');
  if (!updates.length) return;
  const { openBoard, locate, stashes } = await import('../board.mjs');
  let here = null;
  try { here = locate(process.cwd()); } catch { /* git run from outside any worktree (--git-dir): only branches can be judged */ }
  let board;
  try { board = openBoard({ cwd: here ? here.worktree : process.cwd(), busyMs: 1000 }); } catch (e) { letThrough(`the board cannot be read: ${e.message}`); }
  try {
    const claims = board.openClaims();
    const mine = c => ownsClaim(c, session);
    const told = new Set();
    for (const u of updates) {
      if (u.ref === 'refs/stash') { // one stack for all worktrees: taking an entry away is judged by the branch it was made on
        const all = stashes(process.cwd()), keep = /^0+$/.test(u.to) ? all.length : all.findIndex((x) => x.sha === u.to);
        const taken = keep < 0 ? [] : all.slice(0, keep);
        if (taken.length) {
          const entry = taken.find((x) => claims.some((c) => c.branch === x.branch && !mine(c) && !c.stale));
          if (!entry) continue;
          const c = claims.find((x) => x.branch === entry.branch && !mine(x) && !x.stale);
          process.stderr.write(`Refused by the project board: the stash "${entry.text}" belongs to branch ${c.branch}, held by ${c.owner} (${c.task || 'no task'}). All worktrees of a project share one stash. Nothing was changed.\n`);
          process.exit(3);
        }
      }
      const branch = u.ref.startsWith('refs/heads/') ? u.ref.slice('refs/heads/'.length) : null;
      // A branch is held by name; a worktree's own branch and its stash are held with the worktree.
      const held = claims.find((c) => (branch && c.branch === branch) || (here && c.worktree === here.worktree && (!branch || branch === here.branch)));
      if (!held) continue;
      if (mine(held)) { board.touch(held.id); continue; }   // the holder's own git step is its sign of life
      const what = branch ? `branch ${branch}` : `the stash of worktree ${here.worktree}`;
      if (held.stale) {
        if (!told.has(held.id)) process.stderr.write(`master-plan board: ${what} is claimed by ${held.owner} (${held.task || 'no task'}), but it has shown no sign of life since ${when(held.seen)} UTC, so it does not block you. If you continue there, take it over through the door (claim --take-over).\n`);
        told.add(held.id);
        continue;
      }
      process.stderr.write(`Refused by the project board: ${what} is held by ${held.owner} (${held.task || 'no task'}) since ${when(held.since)} UTC, `
        + `worktree ${held.worktree || '-'}, branch ${held.branch || '-'}. Git changed no branch and no stash. Work in your own worktree and branch, or ask the holder `
        + `to release it (the project's door: claims / release). An unbound reservation must be claimed with --self from its owning session. Never borrow another session marker. `
        + `The owner's one switch: MASTER_PLAN_GATE=off.\n`);
      process.exit(3);
    }
  } finally { try { board.close(); } catch { /* closing never refuses */ } }
}

let raw = '';
process.stdin.on('data', (d) => { raw += d; });
process.stdin.on('end', () => {
  const run = () => main(raw.split('\n').filter(Boolean)).then(() => process.exit(0), (e) => letThrough(e.message));
  const stall = Number(process.env.MASTER_PLAN_HOOK_TEST_STALL_MS) || 0;   // tests only: proves the time limit holds
  if (stall > 0) setTimeout(run, stall); else run();
});
