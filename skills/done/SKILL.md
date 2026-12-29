---
name: done
description: Task completion workflow — run tests, write regression tests for the work, commit, push, and update MASTER_PLAN.md. Use when a task is finished and ready to ship. Triggers on "/done", "mark done", "task complete", "finish task", "ship it".
---

# Task Completion Workflow

Finalize a completed task: verify tests pass, add regression tests, commit changes, update MASTER_PLAN.md, and push.

## First: does this project keep its tasks in the database?

Run `python3 "${CLAUDE_PLUGIN_ROOT}/plan/mp.py" today` inside the project (on Windows without `python3`: `python` or `py -3`; the
session start message gives the whole command that works here). Below, `master-plan` stands for that command.

- It lists what is open: **follow this section only and skip the rest of this page.** Never edit `MASTER_PLAN.md` by
  hand there; it is written from the database after every change.
- It says the project is not on master-plan: use the file workflow below, and offer the owner once to turn it on
  (`/master-plan:start`).

1. Run the project's checks. A failing check means it is not done: fix it, or `touch` the task with a note.
2. Close it with what you checked and what came out, in real sentences:
   `master-plan done T-012 --checked "what you ran or looked at" --result "what came out" --evidence "a link, a file, or the lines the check printed" --commit <sha> --not-visible "why the owner cannot see it"`
   - No code changed: `--no-code "why"` instead of `--commit`.
   - The owner can see the change: `--try "what to try"` instead of `--not-visible`. It then waits; tell the owner what to try.
3. The owner wrote that it works: `master-plan approve T-012 --request R-020 --words "..."` (the number of that message, and the owner's whole sentence that says so). If it does not work:
   `master-plan status T-012 open --why "what the owner saw"`.
   A short yes needs no `--words` when one task waits. One sentence closes one task, and the rest of the message stays open. The program does not
   judge what the words mean, you do: in doubt leave it open and ask. Tell the owner in your answer what you closed on which words. If they say it
   was wrong: `master-plan undo T-012`. The same goes for `drop` and `rule`.
   A message of several parts, or one that led to a choice on a card, also needs `--parts "R-020.1 done: what shows it; R-020.2 T-034; R-020.3 said"`:
   where each part of what the owner asked went. What is not done gets a task of its own. When a tool closes the task after a merge, say it before:
   `master-plan parts T-012 "..."`. A choice on a card settles only what the card asked. After such a choice every
   `done` ends with `less: nothing`, or `less: what is missing, T-034`: compare with the owner's words, not with the card.
4. A task with an open part, or one that waits for another task, does not close. Finish the part; do not drop it to get past this.
5. Something the owner asked for is dropped only by the owner's own message: `master-plan drop T-012 --why "..." --request R-021 --words "..."`.
6. Commit, push and merge only as the project's own rules allow.

---

# The file workflow (projects without the database)

## Triggers

- `/master-plan:done` - Main command
- "mark done", "task complete", "finish task", "ship it"

## Workflow

### Step 1: Check What Changed

Run git status to see what files were modified:

```bash
git status
git diff --stat
```

Output immediately:
```
Files changed:
- [list of modified files]
```

### Step 2: Get Task Information

Use `AskUserQuestion` to collect:

1. **Task ID** (header: "Task ID")
   - Options: "Tracked task (enter ID)" or "Quick fix (no task ID)"

2. **Run tests?** (header: "Tests")
   - Options: "Yes — run test suite (Recommended)" or "Skip tests"

Then ask in plain text: "What's a brief summary of the changes? (1-2 sentences)"

**IMPORTANT**: Wait for user to provide the summary before proceeding.

### Step 3: Run Tests (unless skipped)

Detect and run the project's test command. Check in order:
1. If `package.json` exists → `npm test`
2. If `Cargo.toml` exists → `cargo test`
3. If `pyproject.toml` or `setup.py` exists → `pytest`
4. If `Makefile` with `test` target → `make test`
5. If `go.mod` exists → `go test ./...`

**If tests fail**: STOP immediately. Report failures. Do NOT proceed.
**If tests pass**: Continue.
**If no test command found**: Warn user and continue.

### Step 4: Create Regression Tests for the Work

Before committing, lock in what was just built or fixed with a regression test, so a fixed bug can't silently return and new behavior stays covered. The new tests are committed together with the change.

#### 4a. Decide if tests apply (smart auto)

Inspect the diff (`git diff`, `git diff --stat`) and **decide for yourself** — don't ask the user; you have the diff and they don't. Just decide and report what you did:

- **Testable code changed** (logic, functions, components, endpoints, bug fixes) **AND** a test framework is detected → write regression tests covering it.
- **Docs/config/styling-only** changes (`.md`, comments, formatting, lockfiles, asset-only) → skip with a one-line note: `Regression tests: skipped (no testable code changed).`
- **Testable code changed but NO test framework exists** → use your judgment: scaffold a minimal test setup and add coverage when the change is meaningful or risky; otherwise skip with a one-line note. Report whichever you chose.

#### 4b. Write the tests

For each meaningful change in the diff:

- **Bug fix** → write a test that *fails against the old behavior and passes with the fix* (reproduce the bug, then assert the corrected result).
- **New feature/behavior** → cover the happy path plus at least one edge case.
- Place tests beside the project's existing tests, matching its framework and conventions (file naming, helpers, fixtures). Reuse the framework detected in Step 3:
  - `package.json` → the configured runner (vitest / jest / playwright)
  - `pyproject.toml` / `setup.py` → pytest
  - `Cargo.toml` → `cargo test`
  - `go.mod` → `go test`

#### 4c. Run the new tests and confirm they pass

Run the newly added tests (and the full suite if it's fast). **If a new test fails, fix the test or the code before continuing — never commit red tests.**

#### 4d. Stage the tests with the change

Add the new test files so they land in the same commit as the work they cover.

### Step 5: Update MASTER_PLAN.md (if tracked task)

**Skip this step if user selected "Quick fix (no task ID)".**

**CRITICAL**: Tasks may appear in **multiple locations**. Update ALL of them:

#### 5a. Summary/Roadmap Table

Find the task row and update:

```markdown
# Before:
| **TASK-XXX** | **Title** | **P2** | PLANNED | ... |

# After:
| ~~**TASK-XXX**~~ | ✅ **Title** | **P2** | ✅ DONE (YYYY-MM-DD) | ... |
```

#### 5b. Subtask/Bullet Lists

```markdown
# Before:
- TASK-XXX: Description

# After:
- ~~TASK-XXX~~: ✅ Description
```

#### 5c. Detailed Section Header

```markdown
# Before:
### TASK-XXX: Title (IN PROGRESS)

# After:
### ~~TASK-XXX~~: Title (✅ DONE)
```

#### 5d. Verify Subtask Bullets One by One

Collect all `- [ ]` bullets within the task's `###` section. For each one, determine how to verify it:

**If a directly related test exists and tests passed (Steps 3 and 4):**
A bullet is considered test-covered if the test name, file, or output explicitly references the same feature or behavior described in the bullet. Mark it `[x]` automatically.

**Otherwise — interview the user for each unchecked bullet:**

```
AskUserQuestion({
  questions: [{
    question: "Was this subtask completed? \"[subtask text]\"",
    header: "Subtask",
    multiSelect: false,
    options: [
      { label: "Yes — mark complete", description: "Change [ ] to [x]" },
      { label: "No — leave incomplete", description: "Keep as [ ] for follow-up" }
    ]
  }]
})
```

- **Yes** → change `- [ ]` to `- [x]`
- **No** → leave as `- [ ]` and record in an **incomplete list**

**After reviewing all bullets — decide the outcome:**

- **All bullets are `[x]`** → proceed to mark the task ✅ DONE (steps 5e–5f)
- **Any bullet remains `[ ]`** → the task is NOT done. Skip steps 5a, 5c, 5e, 5f entirely. Instead:
  1. Keep the `###` section header as-is (do not add strikethrough or ✅)
  2. Update `**Status**:` to `IN PROGRESS (YYYY-MM-DD)` with today's date
  3. Leave the section in `## Active Work` — do NOT move it to `## Completed`
  4. Commit and push the progress (using `wip(TASK-XXX):` prefix), then report incomplete items (Step 7)

#### 5e. Update the **Status**: Line (fully complete tasks only)

Find the `**Status**:` line inside the task's `###` section and replace it:

```markdown
# Before:
**Status**: IN PROGRESS (2026-02-23)

# After:
**Status**: ✅ DONE (YYYY-MM-DD)
```

Use today's date.

#### 5f. Move Section to ## Completed (fully complete tasks only)

Cut the entire `###` block (from the `### ~~TASK-XXX~~:` header line down to, but not including, the next `###` or `##` heading) and append it under the `## Completed` section. If no `## Completed` section exists, create one at the end of the file.

**Never move a section with unchecked `- [ ]` bullets to `## Completed`.**

#### 5g. Verify All Updated

```bash
grep "TASK-XXX" docs/MASTER_PLAN.md
```

Confirm: if fully complete, all occurrences show strikethrough and ✅ DONE. If incomplete, confirm the section remains in Active Work with IN PROGRESS status.

### Step 6: Commit and Push

Stage all relevant files (including the regression tests from Step 4). **NEVER commit**:
- `.env*` files
- `credentials*.json` or files containing secrets
- `node_modules/`, `__pycache__/`, `target/`, `.venv/`
- Backup files, generated stats, lock files (unless intentional)

Prefer staging specific files by name over `git add -A`.

```bash
# Stage code files
git add <changed-files>
git add docs/MASTER_PLAN.md  # if tracked task

# Commit
git commit -m "$(cat <<'EOF'
feat(TASK-XXX): Brief summary from user

- Key change 1
- Key change 2

Co-Authored-By: Claude <noreply@anthropic.com>
EOF
)"

# Push
git push
```

**For quick fixes (no task ID):**
```bash
git commit -m "$(cat <<'EOF'
fix: Brief summary from user

Co-Authored-By: Claude <noreply@anthropic.com>
EOF
)"
git push
```

**Commit prefix conventions:**
- `feat(TASK-XXX):` — New feature
- `fix(BUG-XXX):` — Bug fix
- `chore(TASK-XXX):` — Maintenance
- `refactor(TASK-XXX):` — Code refactoring
- `docs(TASK-XXX):` — Documentation only

### Step 7: Report Completion

**If all subtasks were completed:**

```
## ✅ Task Complete

- **Task**: TASK-XXX (or "Quick fix")
- **Summary**: [user's summary]
- **Tests**: ✅ Passed (or ⏭️ Skipped)
- **Regression tests**: [N added — file names] (or ⏭️ Skipped — reason)
- **Subtasks**: ✅ All complete
- **Commit**: [short hash] — [message]
- **Push**: ✅ Pushed to origin
- **MASTER_PLAN.md**: Moved to Completed
```

**If any subtasks remain incomplete:**

```
## 🔄 Progress Saved — Task Still In Progress

- **Task**: TASK-XXX
- **Summary**: [user's summary]
- **Tests**: ✅ Passed / ⏭️ Skipped
- **Regression tests**: [N added — file names] / ⏭️ Skipped — reason
- **Subtasks**: ⚠️ [N] incomplete (see below)
- **Commit**: [short hash] — wip(TASK-XXX): [message]
- **Push**: ✅ Pushed to origin
- **MASTER_PLAN.md**: Remains IN PROGRESS in Active Work

### Incomplete Subtasks
- [ ] [subtask text]
- [ ] [subtask text]

Run `/master-plan:next` to pick this task back up and finish these items.
```

## Important Rules

1. **NEVER skip commit/push** — Changes must be pushed to the remote
2. **ALWAYS collect summary** — Don't proceed without knowing what changed
3. **Update ALL locations** in MASTER_PLAN.md for tracked tasks
4. **Verify with grep** after updating MASTER_PLAN.md
5. **Wait for user input** — Don't assume or skip questions
6. **Test failures block completion** — If tests fail, stop and report
7. **All subtasks must be `[x]` before marking DONE** — A task with any `[ ]` bullet stays IN PROGRESS
8. **`## Completed` is for fully finished tasks only** — Never move a section there while any subtask is unchecked
9. **Tests only auto-check bullets with an explicitly related test** — All other unchecked bullets require user confirmation
10. **Lock in work with regression tests** — When testable code changed and a framework exists, write tests covering it before committing; never commit red tests

## Files to NEVER Commit

- `.env*` files (secrets)
- `credentials*.json`
- Private keys, tokens
- Generated/cached files (`node_modules/`, `dist/`, `__pycache__/`)
- OS files (`.DS_Store`, `Thumbs.db`)
