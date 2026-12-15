<!-- watchpost-claiming:start (written by wp-agent-setup from Watchpost docs/agent-rules/claiming.md; change it there) -->
## Taking work from Watchpost (Noam 15.12.2026)

Any agent (Claude, Codex, anything) may be told "take a free Watchpost task here, do it, open a PR". Several agents may
work on this repo at once; these rules keep them from colliding.

- Take a task only with `wp-task next --project <this repo>` (a named one: `wp-task claim --project <repo> --id <ID>`).
  Exit 0: it is yours. 3: someone else holds it, take another. 5: nothing free, stop. 4: Watchpost did not answer,
  do not start.
- You are one session, named `<tool>:<session id>`. `wp-task whoami` shows the name; if it has none, pick one once
  (for example `codex:` and 8 random letters) and pass `--agent <name>` on every call.
- Work only in the worktree and branch that `next`/`claim` printed (its `start:` line makes them), never in the main
  checkout.
- Renew while you work: `wp-task touch --project <repo> --id <ID>` at least every 10 minutes. A lease runs out after
  30 minutes; then another agent may take the task and your token stops working.
- The pull request body must hold the line `next`/`claim` printed: `Watchpost: <project>#<ID> gen <n>`. Without it,
  or after your lease passed to someone else, Assembly Line does not merge.
- Never merge, and never push to main or master. Assembly Line merges; the task closes when its change is live.
- When you stop before the end (stuck, out of tokens, session ending), give it back with where it stands:
  `wp-task release --project <repo> --id <ID> --note "<state of the work>"` (or `wp-task handoff ... --reason stuck`).
  The next agent that calls `next` gets the task with your note.
<!-- watchpost-claiming:end -->
