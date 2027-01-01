# master-plan

![master-plan cover](cover.png)

A task list agents cannot forget, **and** an optional multi-agent coordination board for **Claude Code**, **OpenAI Codex**, and **Antigravity**.

```
/master-plan:task → /master-plan:next → /master-plan:board (claim & notes) → /master-plan:save → /master-plan:done
```

## The plan: nothing falls between the chairs

Agents say "I'll remember" and then forget. From version 3 the plan does the remembering, in every project where you turn it on:

- **Every message you type is recorded, word for word**, before the agent sees it. The agent has to say what became of it: a task, an answer, or nothing to do and why. Messages from scripts and other agents are kept apart, so they do not flood the list.
- **Every conversation opens with what is open**: messages nobody settled, tasks waiting for you, work that stalled, due dates.
- **The agent is stopped before it finishes** with one of your messages unsettled, or with a task in hand and no word on where it stands. At most twice, so it never gets stuck; what is left is shown to the next conversation. A message that was simply answered costs no extra step: the agent goes on only for a task closed on your words, a message put away, or one you did not write.
- **A message is tied to the right thing.** A task that shares no word with it is refused until the agent says why it fits, a task that was closed earlier cannot carry it, and "someone is still on it" does not settle it. When two tools wrote the same work as two tasks, the agent is asked about it once.
- **What never reached the list is looked for.** `compare` holds what you wrote in the project's chat against what is recorded and adds what is missing. The other way round, `compare --list=yes` names every recorded message nobody has seen in the chat yet, and `compare FILE --looked-up=yes` takes what a lookup of those numbers returned: a short task without reading any chat. Once a day a conversation is asked to do it, and `today` says so when it was not done.
- **Nothing closes without proof**: what was checked, what came out, and which commit. A change you can see waits until you write that it works.
- **A yes is a yes to one thing.** A short yes ("it works", "נראה טוב") closes the one task that waits for you. For anything else the agent copies your whole
  sentence; one sentence closes one task, and the rest of the message stays open. A question, a no, a "wait" or a "yes, but" never closes anything. You are told each time what was
  closed on which words, and `undo` puts it back in one step, with your message open again. The same for dropping a task or switching a rule off. A message that is put away without a task is shown to you too. Switching off the recording or the stop check
  takes a fixed sentence.
- **You see that it is used.** An agent adds one short line to its answer when it took or finished a task, such as `Master Plan: finished "Export button". What was done: a file comes down`. The program words it from what was really recorded, and no agent goes on for it.
- **Changing what is asked cancels the old proof.** A task with an open part stays open. What you asked for is dropped only by you.
- **One agent per task**, with a time limit, so a task held by an agent that vanished is free again.
- **`MASTER_PLAN.md` is written for you to read.** If you do change it by hand, your lines are kept and shown to the agent, not overwritten.
- **Your tasks stay on your computer.** They are kept out of git and copied outside the project after every change, with a checked copy a day for 14 days. If the folder is cleaned, they come back by themselves.

What it cannot promise:

- The agent still decides how to split a message into tasks, and a wrong link that happens to share a word is not caught. Your words stay next to the task, so you can see when something is missing.
- A hook sees only what the program shows it. A message in a conversation without the hook, or in a cloud computer that closed before the connection came back, is found by `compare`, not at once.
- An agent can quote words of yours that do not mean what it says they mean; no program can judge that. It cannot invent them, it is stopped once so that you are told, `today` shows it for three days, and `undo` takes it back.
- When the disk is full nothing can be written; then the agent is told that your message was not kept, and tells you.
- The text that stops an agent is shown to you too; the program has no way to show it only to the agent.
- An agent stopped twice may still finish. What it left open is shown to the next conversation, first in line.
- Codex in the cloud runs no hooks. What you write there is recorded only after `setup --codex-cloud`, by an instruction and a script in the project: at once when the
  environment has the address and a key, otherwise from the pushed branch. A branch that says nothing about who asked is shown; a task that pushes nothing is not seen.

### Turn it on

Needs Python 3.9 or newer and nothing else. On Windows install it from python.org or the Microsoft Store; `python3`, `python` and `py` all do.
Without it every message shows an error that nothing is recorded. It runs on Linux and Windows, and the tests run on both for every change.

**Claude Code** (inside it): `/plugin marketplace add endlessblink/master-plan`, then `/plugin install master-plan`.

**Codex**: `codex plugin marketplace add endlessblink/master-plan`, then `codex plugin add master-plan@master-plan`. Then open Codex and approve its hooks when it asks ("Trust all and continue"), or later with `/hooks`.
Codex skips them until you do, and again after every update; `doctor` says when that happened. Codex's sandbox may not write to this tool's folder;
`setup --codex` allows it, and keeps a copy of your Codex settings as they were. From inside the sandbox there is no network, so with a list on a
server an agent's command there waits on this computer and goes out by itself with your next message.

Then write to the agent, inside your project: *"turn on master-plan here"* (or `/master-plan:start`). It checks what is there, turns it on, and shows you that
your next message was recorded. The commands behind it:

```bash
master-plan start          # this project; brings in the MASTER_PLAN.md that is there
master-plan setup --auto on   # or: every git project without a plan, by itself
master-plan install           # one step without the plugin: start here, and connect the conversations opened in this folder
master-plan doctor         # is it really working here: hooks, database, backup
```

- `check-file MASTER_PLAN.md` shows what an import would do and changes nothing. The original file is always kept.
- A `MASTER_PLAN.md` that is committed in git is not touched until you agree that git stops following it (`start --untrack`); the file itself stays.
- `setup --own-commands on` lets this tool's everyday commands run without a permission question. Closing on your word, dropping, restoring and turning off still ask.
- A project that did not turn it on is left alone, and the four older commands keep working on its `MASTER_PLAN.md` as before.

**Update**: Claude Code: `/plugin marketplace update master-plan`, then `/reload-plugins`, or turn on auto-update for the marketplace in `/plugin`. Codex:
`codex plugin marketplace upgrade`, then trust the hooks again. Conversations that were open before keep the old version until they are started again.

**Turn it off**: write exactly *"turn off master plan in &lt;project folder&gt;"* or *"כבה את מאסטר פלן בפרויקט &lt;project folder&gt;"* as a message of its own, or run `off` yourself in a terminal. Nothing an agent says can stand in for it. `MASTER_PLAN.md` becomes an ordinary file, the list and its copies are kept, and `start` goes on from there.
Removing the plugin stops the recording everywhere and deletes nothing. `MASTER_PLAN=off` in the environment switches the hooks off for one session.

**Another computer**: put the list on a server (below), then `join --name <project>` in a clone of the same project there.

### Conversations that run elsewhere (claude.ai Projects)

A cloud thread of a claude.ai project does not run hooks from your computer or from the repository. It does load the plugins of your
claude.ai account. With an address and a key, the same plugin there works on the one task database here: nothing is copied to the cloud.

1. On the computer with the tasks: `setup --channel chan_... --root <project>`, then `door --new-key cloud --channel chan_...` and `door --port <n>`, with https in front of it.
2. In the cloud environment: the variable `MASTER_PLAN_URL`, and the key as a **network secret** for that host (it never enters the session).
3. In your claude.ai account: add this repository as a marketplace and turn the plugin on. New threads load it.

| Where the owner writes | Recorded | Stopped before finishing | Closing needs proof |
| :- | :- | :- | :- |
| A thread on the computer | yes | yes | yes |
| A cloud thread | through the door | through the door | through the door |
| The project's main chat | through the door (not tried yet); also when it is quoted to a thread, or later with `report` | seen once, not in the official docs | yes, the database refuses |
| Codex on the computer | yes, after its hooks are trusted once | yes | yes |
| Codex in the cloud | by an instruction to the agent, after `setup --codex-cloud`; its hooks do not run there | no | yes, the database refuses |

A cloud thread's first message can arrive before the plugin does, so no event tells of it. The hook therefore also reads the
conversation's own file, at every message and before the agent finishes, and stores what is missing (each message once, by its id).
Where there is no such file, the thread knows only the id of the message that opened it. That is kept as missing, and the agent cannot
finish until it copied the words in with `report`. So a thread's opening is recorded also when the main chat is not connected.

One message can reach both the main chat and the thread that was opened for it. It is stored once, but each of the two has to say what
became of it, and sees what the other wrote. Settling it in one place does not hide it from the other.

The door answers nothing without a key. Twenty wrong keys from one address within ten minutes shut that address out for a quarter of an
hour. Every request is written to `door.log` beside the settings, without the words: which key, which list, and whether it was opened.
`door --remove-key` closes a key at once; its name stays known, so the log can say that somebody still tries it. `door --decoy <name>`
makes a key that opens nothing. Leave it where nobody has a reason to look: whoever tries it gets the answer of a wrong key, and the log
names the decoy.

Whoever holds a real key can store a message in the owner's name. `compare`, which a conversation is asked for once a day, finds those:
it names the recorded messages that do not stand in what was read, the agent looks each up in the chat by its number, and one that is not
there is marked with `--not-there`. The owner is told once, and it counts as nobody's yes until they say that they wrote it (`undo R-…`).
`door --key-link <name>` prints the address of a page that makes a new key and shows it once, so a key can be replaced from a phone
without passing through a chat; the old key stops when the new one is shown.

When the door does not answer, the message is kept in the thread and sent again at every step, and the agent has to tell the owner once at most, at the end of the turn in which the connection dropped. When it is back, only the agent hears what was stored late.
A real claude.ai cloud thread has not been tried yet; the tests use the real command and hook, and Claude Code itself with no project on its side.

### Something that worked and stopped

A service can be up while what it should bring never arrives. A project can therefore leave one small file for each thing that has to
happen, and the program that runs every ten minutes on the machine with the lists (`stopped --all`) reads them. Nothing is read until
`failures --from <folder>` was run in that list. The file is `<check>.json`, put in place with a rename:

```json
{"v": 1, "check": "phone-notice", "title": "The notice reached the phone", "ok": true,
 "at": "2027-01-01T07:00:00Z", "due": "2027-01-01T07:30:00Z", "wait": 20, "part_of": "bot"}
```

`at` is when it was checked and `due` is when the next report has to be there; silence after it is a failure too. `wait` (minutes before
it becomes a task, 20 when left out) and `part_of` (what it depends on; while that fails, only that one is a task) may be left out.
`"ended": true` takes a check away. Put no words of a conversation and no key in it: only these fields are read, from files of up to 4 KB.

- **One task for one failure.** While it lasts nothing more is opened. When it works again that is written in the task, which stays open
  until the cause is known. When it fails again within 30 days after it was closed, the same task is opened again.
- **No flood.** Four short failures in a day count as one. Two reports or more that go silent together are one failure. At most three new tasks
  a day in one list; the rest stand together in one.
- **Who does it.** What fails now comes first in `next`, and up to two conversations that are awake anyway hear of it. No agent is started and nobody
  is called; what fails for hours stands in the daily line.
- **Master Plan itself.** `failures --own` in one list watches that the lists open in time, that copies are made and, with `--door <url>`, that the door answers.

The owner can switch the rule `failures` off for one list. It sees only what a project reports, and it cannot tell a failure from a phone that is switched off.

### Commands

`master-plan` in this page stands for `python3 <the plugin's folder>/plan/mp.py`. There is nothing to put on your PATH: tell the agent what you want, it knows where that is.

| Command | What it does |
| --- | --- |
| `today` | what is open, most urgent first |
| `show T-012` | the whole task: your words, when it counts as done, the notes, its files. `claim` and `next` return the same |
| `requests`, `settle R-012 R-013` | your messages, and what became of each (several with the same answer in one command) |
| `report`, `compare` | bring in a message from the chat; find the ones that were never recorded |
| `task`, `edit`, `drop` | add, change or give up a task |
| `next`, `claim`, `touch`, `release`, `handoff` | take a task, say where it stands, give it back |
| `done`, `approve` | close with proof; you said it works |
| `failures` | what worked and fails now, and what is watched |
| `backup`, `restore`, `doctor` | copy now, put a copy back (`--list` shows all of them; the messages written since that copy come back too), check that everything runs |
| `undo` | a task closed or dropped on your words, or a rule switched on them, is as it was |
| `rule`, `off` | show the rules or switch one off, or turn it all off here, each with your own message |

---

### One list on a server, and work that goes on without it

`share --name <project> --url https://... --admin "ssh <host> <command>"` moves a project's list to the server in one step and keeps a whole
copy here. If anything differs on the other side, nothing changes. The next project needs only `share --name <project>`; add
`--channel chan_...` for its claude.ai project and `--open-to <key>` for a key that cloud conversations already use. `unshare` is for one computer: it goes on
with a list of its own, and the server and the other computers keep theirs. `join` goes back and brings along the open tasks and messages
written meanwhile. `unshare --remove-from-server` takes the list off the server for everyone, and only when you wrote exactly *"delete &lt;name&gt; from the task server"* or *"מחק את &lt;name&gt; משרת המשימות"*.

| | What happens |
|---|---|
| The server answers | the command or message runs there, and the copy here is replaced by the new state |
| It does not | the same command runs on the copy here and waits in line; ids made then look like `T-9010001` and keep working later |
| It refuses one request and takes the others | that one steps aside after a few tries, stays in the list here and is sent again by itself; every new conversation is told of it, and nothing waits behind it |
| Its list was put back from an older copy | what this computer still knows is sent again: messages by themselves, changes as one open message that names them |
| It answers again | what waited goes out in order, each change once, with the time it was really made. `sync --all` does it without waiting for the next command |
| Someone changed the same task meanwhile | the change is **not** applied. It is a conflict, shown to its conversation and to every new one, until `conflict C-1 --apply` or `--drop` |
| Two agents took the same task | the one that reached the server first holds it, and the other is told. While the line is down this can only be found later, not prevented |

Another tool cannot write into the copy: SQLite refuses it. A commit named in `done --commit` is checked on the computer that has the code.

### Messages only

`start --messages-only` (or `share --messages-only`) is for a project that keeps its tasks in its own file or tool. The owner's messages are
recorded and every one has to be settled, by `--link` to a task in the project's own list, `--answered` or `--nothing`. Nothing is written in
the project's folder. `setup --messages off` stops it and keeps what was recorded.

## Optional: the multi-agent board

The board below protects code when several agents share a repository. The plan does not need it.

## Two-Layer Architecture

`master-plan` separates **human-readable task state** from **high-frequency agent coordination** so parallel agents never create merge conflicts on `MASTER_PLAN.md`:

| Layer | Where it lives | What it holds |
| --- | --- | --- |
| **Task plan** | A database in the project's `.watchpost/` folder; `MASTER_PLAN.md` is written from it and is not kept in git. In a project that did not turn the plan on, the file itself is the list, and may be in git. | Tasks, priorities (`P0`–`P3`), what became of each message, and proof. |
| **Live Coordination Board (`board/`)** | Per-repo SQLite DB in `~/.local/share/master-plan/boards/` (never inside `.git`) | Worktree/branch claims, session ownership, cross-agent notes, drift notices, safe branch joining, and unsaved-work recovery snapshots. |

---

## Requirements

- **Node.js `>= 22.5`** (uses built-in `node:sqlite`, zero external npm dependencies)
- **Git** (supports single checkouts and multi-worktree setups)

---

## Installation

### 1. Install as a Claude Code Plugin (Skills)

See [Turn it on](#turn-it-on). It installs the plan above and the 6 skills: `/master-plan:start`, `/master-plan:task`, `/master-plan:next`, `/master-plan:save`, `/master-plan:done`, and `/master-plan:board`.

### 2. Install the Multi-Agent Board CLI (`master-plan-board`)

Clone once and link globally (no `npm install` needed — zero external dependencies):

```bash
git clone https://github.com/endlessblink/master-plan.git ~/.local/share/master-plan/repo
cd ~/.local/share/master-plan/repo
npm link
```

Verify the CLI:

```bash
master-plan-board --help
```

*(Or run directly without linking: `node ~/.local/share/master-plan/repo/board/door.mjs <command>`.)*

### 3. Enable Multi-Agent Guards in Any Git Project

From inside your project repository:

```bash
# 1. Enable the Git floor (protects held branches & stashes from ANY agent or raw git command)
master-plan-board floor on

# The floor cannot hold a single `git stash drop`: git takes the entry out before it asks. The agent hooks below do refuse it.

# 2. Register hooks for the coding agents you use
master-plan-board agent codex on          # Registers hooks in ~/.codex/hooks.json (keeps existing hooks)
master-plan-board agent antigravity on    # Registers hooks in <repo>/.agents/hooks.json (keeps existing hooks)
```

For **Claude Code**, point your `SessionStart`, `PreToolUse`, and `PostToolUse` hooks to:
- `node ~/.local/share/master-plan/repo/board/hooks/session-start.mjs`
- `node ~/.local/share/master-plan/repo/board/hooks/pre-tool.mjs`
- `node ~/.local/share/master-plan/repo/board/hooks/post-tool.mjs`

Every hook **fails open** on errors, timeouts (2s limit), or when switched off — it will never brick your session.

---

## Quick Start

### Task Lifecycle (Skills)

```text
/master-plan:task     Create a task (auto-generates MASTER_PLAN.md if missing)
/master-plan:next     AI-recommended or interactive task picker (supports filters: bugs, planned, active, review)
/master-plan:save     Save WIP commit + push without marking done
/master-plan:done     Run tests, commit, push, and mark task complete
/master-plan:board    Coordinate parallel agents on the shared project board
```

### Multi-Agent Coordination CLI (`master-plan-board`)

```bash
# See who holds which worktree/branch right now
master-plan-board claims

# Plain-English "who works on what" overview (reads task titles from MASTER_PLAN.md)
master-plan-board work

# List all worktrees (in use / finished / keep with reason; read-only)
master-plan-board folders

# Claim the current worktree/branch bound to your own session
master-plan-board claim --owner "claude-builder" --task TASK-42 --self

# Leave a note for all other agents (auto-delivered before their next step)
master-plan-board note --owner "claude-builder" "API schema updated in src/api.ts"
master-plan-board notes

# Safely join finished work into main (checks overlap & conflicts without overwriting)
master-plan-board join

# Release your claim when finished
master-plan-board release --how shipped

# Recover unsaved/uncommitted file checkpoints captured after tool calls
master-plan-board recovery list
master-plan-board recovery export --to /tmp/recovered

# Emergency fail-open kill switch (machine-wide or per-command via MASTER_PLAN_GATE=off)
master-plan-board off
master-plan-board on
```

---

## Safety & Design Guarantees

- **One holder per worktree & branch** — concurrent writes, destructive git commands (`reset --hard`, `clean -f`, force-push), and stray commits into another agent's worktree are refused, naming the holder.
- **Automatic stale expiry** — claims with no sign of life for 30 minutes expire automatically and can be explicitly taken over (`claim --take-over`).
- **Fail-open** — an unreadable board, missing hook, 2-second timeout, or `MASTER_PLAN_GATE=off` lets commands through with one visible notice.
- **No files added to your repo** — all boards and recovery snapshots live in `~/.local/share/master-plan/` (overridable via `MASTER_PLAN_HOME`).

---

## Taking Tasks with Watchpost

Several agents can work on this repo at once. To pick up a task, run `wp-task next --project <this repo>`; it claims one free task and prints the branch, worktree and PR line to use. Renew with `wp-task touch`, and give it back with `wp-task release` if you stop early. See the full claiming rules in this repo's [`CLAUDE.md`](CLAUDE.md).

---

## Deep-Dive Docs

- [Helper Ownership Lifecycle](docs/board-helper-lifecycle.md)
- [Safe Branch Joining](docs/board-joining.md)
- [Unfinished Work Recovery](docs/board-recovery.md)

## Running Tests

`python3 tests/scenarios.py pairs` plays 238 situations: every place you can write from, every kind of message and everything that can go wrong with the
connection, the disk or the program, so that each two of them meet at least once. After each, every message has to be stored once, word for word, or said aloud
to be missing, and nothing closed that nobody settled. `random` lets three conversations run at once with faults that come and go. Both run on Linux and Windows with every change.

```bash
npm test
```

Runs the plan's own tests (`python3 tests/run.py`) and the board's standalone suite (`tests/master-plan-*.test.mjs`) covering claims, session binding, cross-agent notes, drift detection, destructive-command guards, git floor, Codex/Antigravity/Claude hook contracts, branch joining, recovery snapshots, and fail-open safety.

## License

[MIT](LICENSE)
