# Board recovery checkpoints

Claims and after-tool hooks save changed working files, untracked files and staged
versions into the existing local board database. They never stage, stash, commit,
reset or replace original files. This is best-effort recovery, not an atomic backup.

List available checkpoints and the latest hook capture status:

```sh
node ~/.local/share/master-plan/board/door.mjs recovery
```

Export a checkpoint from its currently claimed worktree into a **new** folder:

```sh
node ~/.local/share/master-plan/board/door.mjs recovery export --id CHECKPOINT --to ./recovered-copy
```

Review `manifest.json` before using the copy. `working/` contains working bytes;
`index-0/` contains staged bytes (conflict stages use separate numbered folders).
Deletions, symbolic links and submodules are metadata only. No links are recreated.
Existing destinations, another session's claim, stale claims and nested worktrees
are refused. Exported folders are registered in the same board and not recaptured.

Limits: 100 changed paths, 1 MiB per file version, 8 MiB total bytes per checkpoint,
latest 50 changed checkpoints per worktree. Unchanged content is deduplicated.
Old generated checkpoints expire; original files never do. Ignored files are not
enumerated. Known credential, authorization and transcript filenames are excluded,
including tracked files. Filename exclusions cannot detect secrets embedded in
ordinary source files. The board database and exported files are owner-private.

Git reads have bounded subprocess deadlines and output sizes; the one-second
capture budget and two-second hook timer are best-effort, not hard wall-clock
limits on synchronous filesystem, compression or database work. Oversized, changing,
excluded or unreadable files are listed as skipped. A failed capture is recorded
in the board's recovery status. Checkpoint availability does not imply complete
coverage, and a clean workspace does not delete its last useful recovery copy.
