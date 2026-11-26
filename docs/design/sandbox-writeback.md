# Human-approved writeback for strict coding tasks

Phase 1A ends at frozen review or discard. Phase 1B adds an opt-in path from that frozen state. The ordinary start command and previously created tasks keep their original discard-only authority. The six strict model tools run inside the same private workspace as before. Only the host CLI can request source changes.

## Approval

The operator starts with `--allow-writeback`. Existing inputs are eligible destinations. To authorize consideration of a new path, declare an absent ordinary file with `--new PATH` at start. All parent directories must already exist. A candidate can contain additional files for testing. Only the changed paths explicitly selected in `plan ID PATH ...` can be applied. Source-side Git ignores, sensitive paths, unsupported links, metadata and filesystems are checked before mutation.

The host recomputes both frozen manifests and builds a plan bound to the transaction, owner, source root and parent identities, tool policy, baseline, candidate, selected operations and a fresh nonce. Inspection includes exact modes and hashes. Incomplete text previews and binary changes return bounded summaries until the operator requests --full. Only a plan showing the complete frozen bytes can issue the corresponding approval digest. A new plan replaces the previous plan. The normal terminal entry shows the selection again and takes a separate confirmation on the controlling terminal. An isolated tool invocation, an earlier execution grant or a piped response cannot approve a writeback.

## Publication and recovery

The controller uses the existing transaction lease and a per-source lease in the authority directory. It checks every selected precondition before any source mutation, then rechecks each member. Parent directories are opened without following links. Changed identities, modes or bytes are conflicts. An existing file omitted from the original selection cannot be overwritten by an apparent addition.

Build publishable files in private storage on the same filesystem. Persist approval, expected identities, recovery slots and intent before each source operation. Move an original into its private recovery slot with an exclusive rename. Inspect the actual captured inode and publish by exclusive rename only into an empty destination. An intervening save wins that destination. A multi-file apply may be partially observable, and replacing an existing file briefly vacates its name. Preserve original inodes and expose ambiguous outcomes for human inspection. On systems without the required primitives, stop before publishing.

A successful receipt is immutable and repeating its approval has no further effect. Reconciliation only observes the namespace, staged files and saved originals. It distinguishes completed, untouched, reserved and mixed outcomes using identities as well as content. Where an interrupted replacement reserved an original but did not publish the candidate, a fresh human confirmation may restore that exact original into a still-empty path. Discard must not destroy unresolved recovery evidence.

Source directories and their ancestors must be controlled by the operator or the operating system. Writeback checks ownership, writable parent modes and supported ACLs, including sticky temporary directories. Directory handles bind an operation to the directory object that was approved. A separate process with the same account can also move the whole parent directory while a filesystem call is in progress. Ancestry is checked before and after that call. A disagreement leaves an uncertain result and retained recovery evidence. Keep the project's directory tree in place while approving a writeback.

On Linux, writeback also checks mount IDs, supported inode flags and file creation time. Separate mounts of the same device may reject a cross-mount rename. Filesystems without the recovery identity evidence required for a new journal stop before source publication. A completed receipt and an older prepared journal keep their recorded recovery semantics.

## Acceptance

S06 exercises exact approval, selective application and denial through the real launcher, a local Linux Docker task and a scripted operator terminal. S07 exercises concurrent editor saves, same-name unselected files, changed path identities, invalidated policy, changed candidate and superseded approvals. S08 interrupts real host processes before and after filesystem publication, reconciles without replay, verifies evidence retention and repeats a completed approval. All writeback targets used for engineering acceptance are disposable local projects.
