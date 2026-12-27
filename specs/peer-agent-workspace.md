# Peer Agent workspace

Status: the local stage, sessions on one computer, is implemented (see Local
stage below). The cross-machine design remains a proposal and is not approved
for implementation. This public summary preserves the design questions without
personal deployment inventories.

## Intended use

Allow explicitly paired Astra installations to collaborate in their own local
environments. Either peer can request a task, exchange clarifications and return
an artifact. Reaching a peer outside the local network is a core requirement;
a successful same-network demo would not satisfy it.

Each installation owns its identity, permissions, settings and memory. A task
brief shares only the context needed for that task. This is not automatic memory
merging, whole-history access or bidirectional working-directory synchronization.

## Candidate design

The existing [Worker and Team runtime](../docs/design/worker-runtime-v1.md) provides
useful local task and message concepts. A remote transport may reuse those
concepts, but its storage, locking and failure behavior must be checked for
cross-process operation before adopting them.

- Pair known installations explicitly and exchange a bounded capability summary.
  Authentication, encryption, revocation and replay protection require a reviewed
  protocol; local trust alone is not sufficient.
- Use site-qualified identifiers and monotonic sequence numbers for ordering and
  deduplication. Do not use wall-clock timestamps as message identity.
- Keep a durable outbox and bounded delivery deadlines. A disconnection must leave
  the task's last known status visible, without silently repeating an operation.
- Let the executing peer own task progress and request additional input when
  needed. Cancellation and reconnection need explicit acknowledgments.
- Send artifact metadata separately from file bytes. Validate declared size and
  content hash, land files in an inbox, and avoid overwriting an active workspace.
  Preserve both copies of conflicting binary documents.

## Local stage (implemented)

Astra sessions open on the same computer can hand each other tasks
(`agent/runtime/peer_link.py`; usage in [docs/usage.md](../docs/usage.md)).

- One SQLite file in the state directory, `peers.db`, holds the directory of open
  sessions, the mailbox and the task board. SQLite's file locks make it safe
  across backend processes; every write is one short `BEGIN IMMEDIATE`
  transaction.
- A peer is a session, identified as `{site}:{session}`. A reopened session keeps
  its identity, its name and its unread mail.
- The mailbox keeps the site name, so renaming the computer changes no identity.
  Sessions known under another name of this computer are brought under the kept
  one each time the mailbox is opened. One still open in an older version keeps
  writing under its old name and follows after it has closed. It counts as open
  while its process runs and was heard from within a day. After a computer slept
  longer than that, quit the older version before opening the new one, or the
  task it was working on cannot be returned.
- Two session folders can hold conversations of the same name. The first to join
  keeps the plain identity; the main version of the other becomes
  `branch_<path digest>_main`. The `conversations` table keeps each identity and
  the conversation's first run. A moved conversation is recognized by that run.
  A folder that is merely out of reach hands its identity to nobody.
- Outside coding agents (Claude Code and Google Antigravity, each off until the
  user turns it on) take tasks through the same mailbox. A worker process runs
  the agent in its own copy of the project on a new branch and reports the
  result. A failed or stopped run returns to the requester and is not repeated.
- Task states follow A2A: submitted, working, input-required, completed, failed,
  canceled and rejected. Taking a task's mail moves it to working, and the
  requester answering a question or sending a result back moves it back to
  working. Acceptance is not an eighth state: the task stays completed, with the
  time and a note of what was checked. Order comes from the mailbox sequence,
  never from clocks.
- One turn takes the unread mail of one task, or replies to tasks it handed out,
  oldest first, so its answer belongs to one task. After a takeover, withdrawal,
  failure or refusal the old instructions are no longer delivered; the notice is.
- An idle session in local Work mode claims its mail every second and starts a
  turn with it; a busy session reads its mail when its turn ends. The turn says
  the request comes from another session, not the user, and grants nothing. The
  work runs with the receiving session's own permissions.
- If a turn ends normally without a report, no message of the task is unread and
  nothing new was sent, its last answer becomes the result, marked as unreported.
  A turn that was stopped, failed or had an action refused returns the task as
  input-required with the reason. Nothing is repeated on its own.
- A result cannot be reported while a message of the task is unread: delivery and
  that check share one transaction. The next turn reads it first.
- When the executing session disappears for 30 seconds, the task goes back to the
  requester. Unread additions wait and are delivered when the work continues.
- Two sessions must not talk forever: at 20 messages a task takes no ordinary
  messages, though it can still be reported, accepted or withdrawn. An accepted
  task takes no more, and a session opens at most 20 tasks an hour.
- Tools: `peer_list`, `peer_send` and `peer_task_update`; the personal thread also
  has `work_items` ([personal thread](personal-thread.md)). Messaging channels have
  none of them. Commands: `/peers`, `/peers name` and `/peers takeover`.

The cross-machine stage keeps these envelopes and replaces only the transport
underneath, adding the pairing, authentication and encryption described above.

## Decisions still required

| Topic | Question to resolve |
| --- | --- |
| Reachability | Which direct, tunnel or relay path works on the actual networks? |
| Availability | Is the peer always running, or what supported mechanism can wake it? |
| Pairing | How are credentials established, revoked and renewed? |
| Task lifecycle | Which states survive restart, and when may a sender safely retry? |
| File access | Which directories are shared, and how are incoming files accepted? |
| Concurrency | Which operations require a lease, and what happens after expiry? |
| Context | What is the brief budget, and how does a peer request missing evidence? |

Network reachability and waking a powered-down machine are separate requirements.
Both need deployment evidence; neither follows from the presence of an HTTP API.

## Acceptance before release

1. From outside the local network, reach a freshly restarted peer and complete a
   read-only task with the configured authentication.
2. Complete a task that asks for clarification, resumes and delivers an artifact
   whose bytes match the declared hash. Repeat with the roles reversed.
3. Disconnect and restart during delivery; demonstrate no lost accepted message
   and no repeated side effect. Distinguish unknown outcome from safe retry.
4. Reject an unpaired peer, revoked credential, replayed request, invalid artifact
   and write outside the declared access scope.
5. Demonstrate cancellation, peer unavailability, conflicting file edits and
   lease expiry without claiming unverified completion.

Tests should use synthetic files and injected clocks. Real-network acceptance
requires a separate explicit deployment; it is not part of this proposal.
