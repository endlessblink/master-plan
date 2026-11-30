---
name: board
description: Coordinate multiple AI agents working in parallel on the same git repository. Claim worktrees/branches, leave cross-agent notes, inspect who works on what, safely join finished work into main, and manage hooks for Claude Code, Codex, Antigravity, and Git.
---

# Multi-Agent Project Board

Coordinate parallel agents (Claude Code, Codex, Antigravity) on any git project without overwriting each other's work or causing merge conflicts on `MASTER_PLAN.md`.

All live coordination state lives in a per-repository SQLite database under `~/.local/share/master-plan/boards/` (never inside the git working tree), while `MASTER_PLAN.md` remains the clean human-readable task view.

## Triggers

- `/master-plan:board`
- "who is working on what", "claim this worktree", "leave a note for the other agent", "join my branch", "enable board hooks"

## Core Commands

Run via `master-plan-board` (or `node /path/to/master-plan/board/door.mjs`):

```bash
# Inspect active claims and who works on what
master-plan-board claims
master-plan-board work
master-plan-board folders

# Claim your current worktree/branch before editing (binds to your own session)
master-plan-board claim --owner "<agent-name>" --task <TASK-ID> --self

# Leave a note for all other agents (delivered automatically on their next step)
master-plan-board note --owner "<agent-name>" "<message>"
master-plan-board notes

# Safely join finished work into the main branch (never overwrites others' claims)
master-plan-board join

# Release your claim when done
master-plan-board release --how shipped

# Recover unsaved work snapshots
master-plan-board recovery list
master-plan-board recovery export --to <dir>
```

## Hook & Git Floor Setup

```bash
# Enable git-level branch/stash protection (applies to every agent and raw git command)
master-plan-board floor on

# Register hooks for specific coding agents
master-plan-board agent codex on
master-plan-board agent antigravity on

# Emergency machine-wide kill switch (fail-open)
master-plan-board off
master-plan-board on
```

## Rules

1. **Always check `claims` before editing** a shared repository so you never collide with another agent's worktree or branch.
2. **Never edit a door-rendered `MASTER_PLAN.md` by hand** when a plan door is active — use the door CLI.
3. **Claims auto-expire after 30 minutes of inactivity**; stale claims can be taken over explicitly with `claim --take-over`.
4. **Never borrow another agent's session marker** — always claim with your own session (`--self`).
