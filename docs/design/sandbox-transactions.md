# Strict sandbox transactions

## Phase 0 and Phase 1A

The development baseline is d2579fbfc. Phase 0 records the existing execution boundaries, deterministic evals, the direct-Docker comparison and the SWE-bench round-independence blocker. Phase 1A ends at frozen review and discard. The owner decides whether to start Phase 1B after seeing the live Docker evidence.

A human opens one explicitly scoped coding task and selects its input files. A dedicated task registry exposes foreground shell/Python and ordinary file read, write, edit and search. Every call works on the same private workspace. The existing conversation, regular Docker/host selection, Minimal Bash, background supervisor, workers, scheduled jobs, browser, MCP and Computer Use retain their own contracts. The strict task has no registrations for these surfaces. Persistent grants and worktree membership cannot enlarge its mount set.

### Trusted Control Plane

The host owns the transaction lease, source identity, admitted paths, baseline bytes and manifest, policy and image identity, execution receipts, frozen candidate and diff. Control storage is outside the source project and inaccessible to the task. Admission reads the selected current files, including dirty or untracked ordinary files, through directory handles. It rejects unsupported file types, links and reserved inputs. Selecting a file authorizes disclosure of its actual bytes, including any secrets a user put in an otherwise ordinary source file.

### Untrusted Execution Plane

A Linux Docker engine and a preinstalled trusted image are required. A transaction-private, capacity- and inode-limited tmpfs volume contains only the task copy. A trusted idle container holds the volume alive, and a separate disposable non-root container runs each admitted tool call. The task has a read-only root filesystem, bounded temporary storage, memory, CPUs, PIDs, output and execution time. Mounts, credentials, Docker socket and host execution are unavailable to the task. The volume is kept alive only by recorded Docker resources, never by a shared pool. An unavailable engine, image or required resource control prevents execution.

### Freeze and discard

The host serializes commands under the task lease. At review it verifies the worker has exited, collects bounded regular-file bytes from the quiescent volume through the trusted holder, computes the manifest and candidate digest, and removes its Docker resources. Candidate data and terminal output are untrusted. The host derives execution and cleanup status independently. A lost connection, incomplete command or interrupted snapshot keeps an observable uncertain outcome. Discard removes only owned resources, clears private file copies and retains receipt metadata. The source has no mutation path in this release.

### Host writeback in Phase 1B

The opt-in Phase 1B implementation and acceptance contract are described in [human-approved writeback](sandbox-writeback.md). A separate human approval must bind the owner, transaction, policy, baseline, exact candidate digest, paths and operations. Immediately before writing, the host must recheck the source identity, candidate and current file identities and content. Per-file replacement and a durable write-ahead journal will support reconciliation of interrupted multi-file changes. Mixed or uncertain outcomes require observation before another action. Phase 1A has no apply command, host replay or writeback grant.

## Acceptance

Phase 1A checks successful and failing tools, timeout, cancellation, controller or worker interruption, concurrent transactions, missing Docker, bounded output and storage, review and repeated discard. Compare independent source manifests including unrelated and untracked files. Use synthetic state and report real Docker separately from deterministic replays and policy fixtures. Retain Memory and Context Index measurements without tuning them in this phase. S06–S08 of the original proposal belong to Phase 1B.
