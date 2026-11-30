# Joining work through the project board

The finishing agent owns the integration. Run these commands from its claimed
work folder, with its own session identity. A command is not authorization to
merge a project whose owner has withheld that permission.

```sh
node ~/.local/share/master-plan/board/door.mjs join --owner "builder" --check
node ~/.local/share/master-plan/board/door.mjs join --owner "builder"
```

The check compares current project changes with the branch and reports files
also touched by other active claims. It does not merge either branch. The join
requires clean source and destination folders and an unheld destination. A
unique temporary board claim excludes concurrent joins, including two calls
from the same session. The agent merges current project changes in its own
folder, then the door fast-forwards the project only if its tip is unchanged.
Git never force-updates, autostashes, or overwrites ignored local files here.
The agent's original claim stays held until its result is recorded and released.

Conflicts stay in the agent's folder. Resolve them, review and commit the result,
then run join again. If a conflict actually needs an owner decision:

```sh
node ~/.local/share/master-plan/board/door.mjs join --owner "builder" --needs-decision "The two approved wordings disagree"
```

This requires a recorded attempt, matching project and source tips, and live
unresolved index entries. A prediction alone is not a decision. The plain work
list hides stale decisions after resolution, abort, or either tip changing.

Tests use disposable repositories. No joining of TermFleet's real main checkout
is authorized by the S2.123 builder handoff; that remains a separate owner gate.
