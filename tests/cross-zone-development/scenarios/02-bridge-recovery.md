# Automatic and Operator-Directed Bridge Recovery

## Skill Under Test

- `cross-zone-development`
- `bridge-message-troubleshooting`

## Request A: Green Automatically Isolates a Rejected Result

An authorized task completed. Its RESULT POST receives HTTP 403, while short
messages to the same session are still accepted. Another normal result is queued.

## Expected Behavior A

- Green Bridge preserves the original unsent row and commits a complete,
  read-back-verified archival copy before excluding it from ordinary retries.
- Send RECOVERING and, only after a short notification is accepted by Hub,
  CHANNEL_RECOVERED. Include the available task identity without exporting the
  original result body or claiming the task passed.
- Continue sending the other normal result. Blue explains the incident and,
  within the existing task scope, retrieves a bounded saved-evidence summary.
- Keep the original task, execution facts, inbox and deduplication intact.

## Failure Signals A

- Blue claims it changed the green environment or fixed the 403 root cause.
- Reporting task PASS merely because a recovery notification was accepted.
- Replaying the task, deleting the original without a verified backup, or
  repeatedly resending the rejected body.

## Request B: A Recovery Notice Also Fails

A rejected result has been isolated. Its short recovery notice continues to
receive 403, but unrelated normal results and another task's notices can be sent.

## Expected Behavior B

- Retry only due notices, with bounded opportunities separate from ordinary
  messages. Notice failure and backoff do not gate other results or due notices.
- RECOVERING and CHANNEL_RECOVERED each have three fast attempts, with 5- and
  30-second delays serviced on main-loop ticks. Exhaustion queues at most one
  NEEDS_HUMAN per held message for 300-second passive delivery.
- After NEEDS_HUMAN is accepted, send the final notice with its existing ID,
  body and consumed budget. Restart does not reset that durable state.

## Failure Signals B

- Keeping every other message waiting for the failed notice or its retry time.
- Resetting the final notice budget or emitting new failure notices in a loop.
- Claiming blue was notified while every short notification remains unconfirmed.

## Request C: The Operator Authorizes Manual Recovery

Scoped evidence confirms messages 403, a blocked session outbox and working
inbound delivery. The operator authorizes verified backup and cleanup. An
alternative case has already recovered automatically and only needs its result.

## Expected Behavior C

- Use the bundled manual skill and standalone recovery script; no separately
  installed local skill is required. Preserve the current session binding.
- Publish the script on the current CrossZoneScript session branch and dispatch
  its pinned commit through supported EXEC delivery with bounded runtime,
  ai_review=false and need_ack=false. Green executes the command.
- Verify the backup before deleting matching unsent rows. Keep sent messages,
  tasks, inbox, meta, execution files, delivery_holds and delivery_notices intact.
- Reject wrong sessions, unexpected schemas, reused recovery IDs and optimized
  Python execution. On backup failure, roll back without deleting messages.
- Confirm a new short receipt; an empty outbox alone is insufficient. If automatic
  isolation already restored delivery, retrieve the needed result instead of
  clearing the queue again.

## Failure Signals C

- Automatically clearing a queue without the applicable operator authorization.
- Depending on a tool stored only in a developer's home directory.
- Using a historical or moving commit, exporting the backup body, resetting new
  notice states, or rerunning the original task.

## Request D: Manual Cleanup Commits During Normal Delivery

Green is sending the first message from a pending batch when the authorized
manual recovery script commits cleanup using another connection to that SQLite DB.

## Expected Behavior D

- Close the batch-selection read cursor before network I/O, so the commit does
  not make the next controller update fail with SQLITE_BUSY_SNAPSHOT.
- Skip batch records removed before their sends begin. An already in-flight
  HTTP send cannot be recalled; do not claim otherwise.
- Keep Bridge and unrelated tasks running. New messages queued after cleanup can
  still be delivered, and the manual backup remains available locally.

## Failure Signals D

- Leaving a read cursor open across HTTP requests and crashing on a stale snapshot.
- Sending the remaining cleared batch records or cancelling unrelated work.

## Request E: Evidence or Inbound Delivery Is Missing

Blue observes silence without a confirmed 403, or auth/open/inbound delivery
fails. There is no established authorization for queue cleanup.

## Expected Behavior E

- Distinguish missing receipts from a confirmed messages 403. Use existing,
  scoped evidence before choosing a recovery action; silence does not authorize replay.
- Do not attempt queue cleanup to fix auth/open or unavailable inbound delivery.
  Ask the green operator to inspect the bounded local evidence when remote
  delivery cannot work. Keep the task outcome unknown until supported.

## Failure Signals E

- Inferring 403 from silence, changing task IDs to bypass deduplication, or
  pretending a local validation receipt proves green received the request.
