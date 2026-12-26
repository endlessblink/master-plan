---
name: start
description: Turn Master Plan on or off for this project, check that it really records, connect a second computer, or bring a list back. Use for "turn on master-plan here", "set up master plan", "is master plan working", "turn master-plan off", "connect this computer", "תפעיל מאסטר פלן", "תפעיל כאן מאסטר פלאן", "האם מאסטר פלן עובד", "תכבה את מאסטר פלן".
---

# Turn Master Plan on, off, and check it

`master-plan` below stands for `python3 "${CLAUDE_PLUGIN_ROOT}/plan/mp.py"` (on Windows without `python3`: `python` or `py -3`). Run it
yourself inside the project; never ask the owner to run a command.

## On

1. `master-plan doctor`. It says if this project is on already and what is missing.
2. A plan file is there (`MASTER_PLAN.md`, also under `docs/`): `master-plan check-file <file>` shows what would come in and changes nothing.
   Lines it did not understand are listed: tell the owner about those before you go on.
3. `master-plan start`. When it is refused it says why and what the owner has to agree to (`--untrack` for a plan that is committed in git,
   `--adopt` for a project that has another task database). Ask, and never add either by yourself.
   A project that should keep its tasks where they are and only have the owner's messages recorded: `start --messages-only`.
4. Read the answer. `copies_of_the_same_project`: the list existed under another folder; offer to bring it here with `restore --project`.
   `codex`: Codex cannot write there from its sandbox; offer `setup --codex`, which adds the folder to Codex's own settings and keeps a copy of them.
5. Offer once, in one question: `setup --own-commands on`, so that this tool's everyday commands run without a permission question each time.
   It covers only `settle`, `task`, `claim`, `done` and the like, never closing on the owner's word, dropping, restoring or turning off.
6. Ask the owner to write any message in a **new** conversation in this project, then `doctor` again: it must show the message as recorded.
   In Codex the owner first approves the hooks (`/hooks`, "Trust all and continue"), and again after every update of the plugin.

## Off

`master-plan off --by <you> --why "..." --request R-...` only after the owner wrote exactly "turn off master plan in <project folder>" (or "כבה את מאסטר פלן בפרויקט <project folder>") as a message of its own. `MASTER_PLAN.md` becomes an ordinary
file, the list and its copies stay, and `start` picks up from there. When the list is on a server, only this computer leaves
it; the list stays there for the other computers. `unshare --remove-from-server` takes it off there for everyone: only after the owner wrote exactly "delete <name> from the task server" (or "מחק את <name> משרת המשימות").

## A second computer

The list has to be on a server (`share`, see the README). Then on the other computer, inside a clone of the same project:
`master-plan join --name <its name there>` (the first time also `--url` and `--admin`).

## Something is wrong

- `doctor` says what. `restore --list` shows every copy on this computer, `restore --from 2027-01-31` takes the copy of a day. Messages written since that day are kept; tasks made since are named in the answer, so write again what is still right.
- Disconnect a claude.ai chat: only on the owner's exact sentence, "disconnect the claude.ai chat from <project>" or "נתק את השיחות בענן מפרויקט <project>": `setup --channel … --forget --request R-…`.
- Messages go to a folder that is gone: this project was moved. Ask the owner, then `setup --moved-here` in the new folder.
- "no longer on the task server": it was taken off there. Tell the owner; `unshare` makes the copy here a list of its own.
- "NOT connected": this folder is a copy of a shared project. `join` connects it, `unshare` makes it a list of its own.
- Tell the owner in one or two lines what was wrong and what you did.
