#!/usr/bin/env node
// The one door to the project board's claims (S2.123). Works in any git project, from any of its worktrees.
//   door.mjs claim --self --owner <name> [--task <id>] [--session <id>] [--worktree <dir>] [--branch <name>] [--main]
//   door.mjs release --owner <name> --how shipped|let-go|handed [--to <name>] [--worktree <dir>] [--branch <name>] [--task <id>]
//   door.mjs claims            open claims (who, task, worktree, branch, since)
//   door.mjs who <path>        who holds the worktree that path is in
//   door.mjs note --owner <name> "<words>"   leave a note for the other agents (they are told at session start and before their next step)
//   door.mjs notes             the latest notes (any agent, also one with no hooks)
//   door.mjs work              one plain line per piece of work: who, what, and one of three states (in that agent's folder / inside
//                              the project / cannot be joined, needs a decision); no git words
//   door.mjs folders           every work folder: finished (nobody holds it, clean, already in the main line), in use, or keep and
//                              why; lists only, never removes anything   [--base <branch> for both]
//   door.mjs join --owner <name> [--base main] [--check | --needs-decision "reason"]
//   door.mjs recovery          list checkpoints and last capture status
//   door.mjs recovery export --id <checkpoint> --to <new-folder-inside-own-worktree>
//   door.mjs helper start --request <id> --owner <name> [--task <id>] (inside the helper session)
//   door.mjs helper finish --request <id> (supervisor sends recorded result receipt as JSON on stdin)
//     check: report predicted conflicts and overlap only; otherwise merge current project into own folder, then fast-forward the
//     unheld clean project folder. An actual unresolved attempt is required before an owner can ask for a decision.
//   door.mjs off | on         the one switch: refusals off (or on again) for every session on this machine at once
//   door.mjs adopt <board>     a repository that moved takes its old board (listed by `claims` when one is found)
//   door.mjs agent codex|antigravity on | off | status   register the board's hooks with that agent's own hook system (what was there stays; the
//                              file as it was is kept beside it)
//   door.mjs floor on | off | status  the git-level guard of this repository: git itself refuses to move a held branch or stash out
//                              of a held worktree, for any agent and any plain git command (hooks/git-floor.mjs)
//   claim --take-over          take over a claim whose holder shows no sign of life (stale); recorded as expired
// Worktree and branch default to where the command is run. A refusal exits 3 and names the holder.
// Also off for one process: MASTER_PLAN_GATE=off.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { openBoard, locate, orphanBoards, adoptBoard } from './board.mjs';
import { currentSession, claimingSession, ownsClaim } from './session.mjs';
export const offFile = () => path.join(os.homedir(), '.config', 'master-plan', 'gate.off');

// The git floor: one small hook in the repository's shared hooks folder (so every worktree has it), which hands the question to the
// installed guard. It only ever refuses on the guard's own "refused" answer (exit 3): no node, no guard, a crash or the off switch
// all let git through.
const FLOOR_MARK = 'master-plan board: git floor';
const FLOOR_STUB = `#!/bin/sh
# ${FLOOR_MARK} (installed by the board's door: door.mjs floor on | off | status). Do not edit; remove with: door.mjs floor off
[ "$1" = prepared ] || exit 0
[ "$MASTER_PLAN_GATE" = off ] && exit 0
[ -e "$HOME/.config/master-plan/gate.off" ] && exit 0
guard="\${MASTER_PLAN_FLOOR:-$HOME/.local/share/master-plan/board/hooks/git-floor.mjs}"
[ -f "$guard" ] || exit 0
command -v node >/dev/null 2>&1 || exit 0
node "$guard" "$@"
[ $? -eq 3 ] && exit 1
exit 0
`;
// Agents whose own hook system calls the board's hooks (the same three scripts for every agent; hooks/*.mjs read each agent's shape).
// Each entry points at the installed copy, never at a checkout.
const HOOKS_MARK = '/master-plan/board/hooks/';
const hook = (script, extra = {}) => ({ type: 'command', command: `node "${path.join(os.homedir(), '.local', 'share', 'master-plan', 'board', 'hooks', script)}"`, timeout: 5, ...extra });
const AGENTS = {
  // Codex (hooks.json; the same contract as Claude Code, read from codex-cli 0.164.0). No matcher: Codex names its tools differently
  // across versions (apply_patch, shell, exec_command, Bash), and the hook itself leaves every tool it does not know alone.
  codex: {
    name: 'Codex', file: () => path.join(process.env.CODEX_HOME || path.join(os.homedir(), '.codex'), 'hooks.json'),
    events: (config, create) => (create ? (config.hooks ||= {}) : config.hooks || {}),
    entries: {
      SessionStart: () => ({ hooks: [hook('session-start.mjs')] }),
      PreToolUse: () => ({ hooks: [hook('pre-tool.mjs', { statusMessage: 'project board' })] }),
      PostToolUse: () => ({ hooks: [hook('post-tool.mjs')] }),
    },
    after: 'Codex runs a new hook only after its owner has trusted it once in Codex itself, and only in sessions started after that',
  },
  // Antigravity (contract from its own bundled "Lifecycle Hooks" document): one named hook in the workspace's .agents/hooks.json (the
  // project's main checkout, or --workspace <dir>). Tool events are grouped under a matcher, the others are flat handler lists. Its
  // notices arrive before a model call (PreInvocation), since a tool answer cannot carry words. Every handler ends in "no opinion" if
  // the guard cannot even start, so Antigravity's tools never hang on it.
  antigravity: {
    name: 'Antigravity',
    file: () => {
      const here = locate();
      const workspace = flags.get('workspace') || (path.basename(here.common) === '.git' ? path.dirname(here.common) : here.worktree);
      return path.join(path.resolve(workspace), '.agents', 'hooks.json');
    },
    events: (config, create) => (create ? (config[AGY_NAME] ||= {}) : config[AGY_NAME] || {}),
    entries: {
      SessionStart: () => agyHook('session-start.mjs'),
      PreInvocation: () => agyHook('pre-tool.mjs'),
      PreToolUse: () => ({ matcher: 'run_command|shell_exec|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content', hooks: [agyHook('pre-tool.mjs', '{"decision":"allow"}')] }),
      PostToolUse: () => ({ matcher: 'run_command|shell_exec|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content', hooks: [agyHook('post-tool.mjs')] }),
    },
    tidy: (config) => { if (config[AGY_NAME] && !Object.keys(config[AGY_NAME]).length) delete config[AGY_NAME]; },
    after: 'It reaches Antigravity only while this project is the folder open in Antigravity (a workspace hook, loaded after the folder is trusted); in any other folder it does nothing. The git floor still protects branches and stashes regardless',
  },
};
const AGY_NAME = 'master-plan-board';
const agyHook = (script, fallback = '{}') => { const h = hook(script); return { ...h, command: `"${process.execPath}" ${h.command.slice('node '.length)} || echo '${fallback}'` }; };
function floorPlace() {
  const here = locate();
  const out = spawnSync('git', ['-C', here.worktree, 'rev-parse', '--git-path', 'hooks'], { encoding: 'utf8' });
  if (out.status !== 0) throw Error('git could not say where this repository keeps its hooks');
  let dir = path.resolve(here.worktree, out.stdout.trim());
  try { dir = fs.realpathSync(dir); } catch { /* not made yet */ }
  return { dir, file: path.join(dir, 'reference-transaction'), shared: dir === path.join(here.common, 'hooks') };
}

const [command, ...rest] = process.argv.slice(2);
const flags = new Map(), positional = [];
for (let i = 0; i < rest.length; i++) {
  if (!rest[i].startsWith('--')) { positional.push(rest[i]); continue; }
  const key = rest[i].slice(2);
  if (key === 'main' || key === 'take-over' || key === 'check' || key === 'self') { flags.set(key, true); continue; }
  flags.set(key, rest[++i]);
}
const say = (line) => process.stdout.write(`${line}\n`);
const when = (t) => new Date(t).toISOString().replace('T', ' ').slice(0, 16);
let board;
try {
  if (command === 'off' || command === 'on') {
    if (command === 'off') { fs.mkdirSync(path.dirname(offFile()), { recursive: true }); fs.writeFileSync(offFile(), `off since ${new Date().toISOString()}\n`); }
    else fs.rmSync(offFile(), { force: true });
    say(command === 'off' ? 'board refusals are OFF for every session on this machine' : 'board refusals are on');
    process.exit(0);
  }
  if (command === 'adopt') {
    const r = adoptBoard({ from: positional[0] });
    say(`adopted ${positional[0]} as this repository's board (${r.file})`);
    process.exit(0);
  }
  if (command === 'agent') {
    const agent = AGENTS[positional[0]];
    if (!agent) throw Error(`Use: agent ${Object.keys(AGENTS).join('|')} on | off | status`);
    const file = agent.file();
    const read = () => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch (e) { if (e.code === 'ENOENT') return null; throw Error(`${file} cannot be read as JSON (${e.message}); nothing was changed`); } };
    const config = read() || {};
    const events = agent.events(config, false);
    const ours = (h) => typeof h?.command === 'string' && h.command.includes(HOOKS_MARK);
    const has = (event) => (events?.[event] || []).some((g) => ours(g) || (g.hooks || []).some(ours));
    const registered = Object.keys(agent.entries).filter(has);
    const write = () => {
      if (fs.existsSync(file)) fs.copyFileSync(file, `${file}.before-master-plan-board-${new Date().toISOString().replace(/[-:]/g, '').slice(0, 15)}`);
      fs.mkdirSync(path.dirname(file), { recursive: true });
      const tmp = `${file}.${process.pid}.tmp`;
      fs.writeFileSync(tmp, `${JSON.stringify(config, null, 2)}\n`); fs.renameSync(tmp, file);
    };
    if (positional[1] === 'on') {
      const missing = Object.keys(agent.entries).filter((e) => !has(e));
      if (missing.length) {
        const target = agent.events(config, true);
        for (const event of missing) (target[event] ||= []).push(agent.entries[event]());
        write();
      }
      say(`registered with ${agent.name}: ${Object.keys(agent.entries).join(', ')} (${file})${agent.after ? `. ${agent.after}` : ''}`);
    } else if (positional[1] === 'off') {
      if (registered.length) {
        for (const event of Object.keys(events)) {
          if (!Array.isArray(events[event])) continue;
          events[event] = events[event].filter((g) => !ours(g)).map((g) => (Array.isArray(g.hooks) && g.hooks.some(ours) ? { ...g, hooks: g.hooks.filter((h) => !ours(h)) } : g)).filter((g) => !Array.isArray(g.hooks) || g.hooks.length);
          if (!events[event].length) delete events[event];
        }
        agent.tidy?.(config);
        write();
      }
      say(`not registered with ${agent.name}`);
    } else say(registered.length === Object.keys(agent.entries).length ? `registered with ${agent.name}: ${registered.join(', ')} (${file})${agent.after ? `. ${agent.after}` : ''}`
      : registered.length ? `partly registered with ${agent.name}: only ${registered.join(', ')} (${file})` : `not registered with ${agent.name}`);
    process.exit(0);
  }
  if (command === 'floor') {
    const f = floorPlace();
    const state = !fs.existsSync(f.file) ? 'absent' : fs.readFileSync(f.file, 'utf8').includes(FLOOR_MARK) ? 'ours' : 'foreign';
    const foreign = () => { throw Error(`${f.file} is this project's own git hook, not the board's; it was left as it is. The floor needs that one hook (reference-transaction).`); };
    if (positional[0] === 'on') {
      if (!f.shared) throw Error(`this repository keeps its git hooks outside its own git folder (core.hooksPath = ${f.dir}); the floor is not installed there. Nothing was changed.`);
      if (state === 'foreign') foreign();
      fs.mkdirSync(f.dir, { recursive: true });
      const tmp = `${f.file}.${process.pid}.tmp`;
      fs.writeFileSync(tmp, FLOOR_STUB, { mode: 0o755 }); fs.renameSync(tmp, f.file);
      say(`installed: git itself now asks the board before it moves a held branch or stashes out of a held worktree, in every worktree of this repository (${f.file})`);
    } else if (positional[0] === 'off') {
      if (state === 'foreign') foreign();
      fs.rmSync(f.file, { force: true });
      say('not installed: the git floor is off for this repository');
    } else say(state === 'ours' ? `installed (${f.file})` : state === 'foreign' ? `not installed: ${f.file} is the project's own hook` : 'not installed');
    process.exit(0);
  }
  if (command === 'folders' || command === 'work') {
    const { folders, work } = await import('./overview.mjs');
    for (const line of (command === 'folders' ? folders : work)({ base: flags.get('base') || null })) say(line);
    process.exit(0);
  }
  if (command === 'join') {
    const { join } = await import('./join.mjs');
    say(join({ owner: flags.get('owner'), base: flags.get('base') || 'main', needsDecision: flags.get('needs-decision') || null, check: flags.has('check') }));
    process.exit(0);
  }
  board = openBoard();
  const here = locate();
  if (command === 'helper') {
    const { startHelper, finishHelper } = await import('./helper-lifecycle.mjs');
    if (positional[0] === 'start') say(JSON.stringify(startHelper(board, { request: flags.get('request'), owner: flags.get('owner'), task: flags.get('task') || null })));
    else if (positional[0] === 'finish') {
      let input = '';
      for await (const chunk of process.stdin) { input += chunk; if (input.length > 8192) throw Error('Helper receipt is too large.'); }
      say(JSON.stringify(finishHelper(board, { request: flags.get('request'), receipt: JSON.parse(input) })));
    } else throw Error('Use helper start or helper finish.');
  } else if (command === 'claim') {
    const worktree = flags.get('worktree') || (flags.has('branch') ? null : here.worktree);
    const session = claimingSession({ self: flags.has('self'), requested: flags.get('session') });
    const c = board.claim({ owner: flags.get('owner'), task: flags.get('task') || null, session,
      worktree, branch: flags.get('branch') || (flags.has('worktree') ? null : here.branch), takeOver: flags.has('take-over') });
    // One folder per active agent, not one per task (R-37049): said, never refused, when this owner already holds another folder.
    const others = board.openClaims().filter((o) => o.owner === c.owner && o.id !== c.id && o.worktree && o.worktree !== c.worktree);
    if (others.length) say(`You already hold ${others.map((o) => `${path.relative(path.dirname(here.common), o.worktree) || o.worktree} (${o.task || 'no task'})`).join(', ')}. One folder per active agent, not one per task: carry on in that folder, or release it (release --how shipped|let-go) so it can be cleaned.`);
    if (c.tookOver) say(`took over from ${c.tookOver.owner} (no sign of life since ${when(c.tookOver.seen)}); recorded as expired`);
    say(`claimed ${c.task || ''} for ${c.owner}: worktree ${c.worktree || '-'}, branch ${c.branch || '-'}, since ${when(c.since)}`);
    say(`Bound to this calling session: ${session}. This does not assign the folder to another agent; release it before that agent claims for itself.`);
    if (c.worktree) {
      try { const { captureRecovery } = await import('./recovery.mjs'); const saved = captureRecovery(board, c); if (saved?.skipped.length) say(`Recovery checkpoint is partial: ${saved.skipped.length} excluded or over-limit files; inspect it before relying on recovery.`); }
      catch { say('Recovery checkpoint could not be captured; the claim still succeeded.'); }
    }
  } else if (command === 'recovery') {
    if (positional[0] === 'export') {
      const held = board.holderOf({ path: here.worktree });
      if (!ownsClaim(held)) throw Error('Export recovery from your own claimed folder.');
      const destination = path.resolve(flags.get('to') || '');
      const parent = fs.realpathSync(path.dirname(destination));
      if (!flags.get('to') || !(parent === here.worktree || parent.startsWith(`${here.worktree}${path.sep}`))) throw Error('Choose a new recovery folder inside your own claimed folder.');
      const { exportRecovery } = await import('./recovery.mjs');
      say(exportRecovery(board, flags.get('id'), destination));
    } else {
      for (const r of board.recordHeaders('recovery')) say(`${r.key}\t${when(r.at)}\t${r.by || ''}`);
      for (const r of board.records('recovery-status')) say(`claim ${r.key}: ${r.value.state}, ${r.value.skipped || 0} skipped${r.value.reason ? ` (${r.value.reason})` : ''}, ${when(r.value.at)}`);
    }
  } else if (command === 'release') {
    const hasTarget = flags.has('worktree') || flags.has('branch') || flags.has('task');
    const r = board.release({ owner: flags.get('owner'), how: flags.get('how'), to: flags.get('to') || null, task: flags.get('task') || null,
      worktree: flags.get('worktree') || (hasTarget ? null : here.worktree), branch: flags.get('branch') || null });
    say(`released ${r.released.task || ''} (${r.released.how || r.released.releasedHow})${r.next ? `; now held by ${r.next.owner}` : ''}`);
  } else if (command === 'claims') {
    const open = board.openClaims();
    if (!open.length) say('no open claims');
    for (const o of orphanBoards(here.common)) say(`A board for ${o.name} (${o.file}) belongs to a repository that has moved or no longer exists (${o.common}; ${o.open} open claim(s)). If it is this repository's, adopt it: door.mjs adopt ${o.file}`);
    for (const c of open) say(`${c.owner}\t${c.task || '-'}\t${c.worktree || '-'}\t${c.branch || '-'}\tsince ${when(c.since)}`);
    for (const n of board.notes({ since: Date.now() - 24 * 3600_000 }).slice(-5)) say(`note\t${when(n.at)}\t${n.by}: ${n.text}`);
  } else if (command === 'note') {
    // A note for the other agents: listed when their session starts and said once before their next step (hooks), read back by anyone
    // with `notes`. The writer's own session is not told its own note.
    const n = board.addNote({ text: positional.join(' '), by: flags.get('owner'), session: flags.get('session') || currentSession() });
    say(`note left for the other agents (${when(n.at)}): ${n.text}`);
  } else if (command === 'notes') {
    const all = board.notes({ since: flags.has('since-hours') ? Date.now() - Number(flags.get('since-hours')) * 3600_000 : 0 }).slice(-20);
    if (!all.length) say('no notes');
    for (const n of all) say(`${when(n.at)}\t${n.by}: ${n.text}`);
  } else if (command === 'who') {
    const c = board.holderOf({ path: positional[0] || here.worktree });
    say(c ? `${c.owner} (${c.task || 'no task'}) since ${when(c.since)}` : 'nobody holds it');
  } else {
    say('Use: claim | release | claims | who | note | notes | work | folders | join | recovery | helper | floor | agent | off | on | adopt'); process.exitCode = 2;
  }
} catch (error) {
  process.stderr.write(`${error.message}\n`);
  process.exitCode = error.holder ? 3 : 1;
} finally { board?.close(); }
