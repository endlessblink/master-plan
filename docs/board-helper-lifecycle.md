# Helper ownership contract (built, not connected to runtime)

The board door now supports an exact helper run identity. This alone does **not**
automatically claim or release TermFleet helpers. Native admission and the existing
supervisor must call it at the boundaries below; those changes require the owner of
the desktop lane. No provider calls, terminals, service restarts or launch-policy
changes are included here.

## Existing decisions

- D22: approved startup policy remains authoritative. Missing startup permissions
  still become the existing question card; this contract grants none.
- D23 and its R9 refinement: the existing supervisor owns helper execution and
  closing. A launch reply or ended turn alone cannot release a claim.
- D62: use each provider's structured start/events/stop contract. Do not infer a
  provider session from the launcher or terminal text.
- S2.76: preserve the helper's recorded owner and request identity.

## Start

Inside the actual helper session, before its first project write:

```sh
node ~/.local/share/master-plan/board/door.mjs helper start --request REQUEST_ID --owner NAME --task TASK_ID
```

The session comes from that process's own provider marker. Never invoke this from
the parent and borrow its identity. Request ids are unique across all helpers of a
project. Retries with the same identity reuse one claim; a conflicting or ended
request refuses. The claim and lifecycle record share one SQLite transaction.
The launcher must clear inherited parent session markers before the provider starts.
A board override disagreeing with the provider session refuses. Admission also
enforces the selected work folder/branch policy; the generic board still permits an
explicitly approved claim on the main checkout and does not invent an isolation policy.
An unavailable door or hook must be reported as unavailable ownership coverage;
it must not be reported as a successful claim.

## Recorded result and termination

The supervisor first reads the durable result store and the current provider run.
Only when the exact run has ended, with no further work using that claim, it calls:

```sh
node ~/.local/share/master-plan/board/door.mjs helper finish --request REQUEST_ID < receipt.json
```

The JSON receipt has `session`, `resultRef`, `resultDigest` (SHA-256 hex) and
`runEnded: true`. It contains a result reference, never raw conversation text.
The supervisor must verify that evidence; the local board checks identity and
atomicity, and does not authenticate another service's store. This is not a new
authorization channel. A user-written receipt is not runtime completion evidence.
The recorded caller identity is audit context, not authenticated supervisor authority.

The board atomically saves the receipt and releases precisely the recorded claim
as `let-go`, not `shipped`. Duplicate identical receipts are harmless. Different
sessions, changed claims or conflicting receipts refuse. A crash or storage failure
cannot leave a released claim without its receipt. Failed/abandoned starts need an
explicit recorded outcome from the supervisor; never release on launch-wrapper exit.

## Remaining runtime wiring

Native request admission currently lives in `src-tauri/src/child_intake.rs` and
`src-tauri/src/owner_exclusive_launch.rs`. `termfleet-child` exits on a launch reply,
so it cannot observe helper completion. The bot completion publisher records an
ended turn; it explicitly does not authorize closing or prove the run has ended.
Wire the actual provider-start and supervisor-end boundaries, then test ordinary,
bot-started and routine helpers with controlled local fixtures before any live run.
TermFleet should read the board; lifecycle mutations go through this door. Do not
create a second claim database or treat request publication as helper execution.
