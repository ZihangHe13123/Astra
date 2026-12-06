# Terminal prompt rewind and webhook jobs

## Rewind a prompt

In an idle terminal with an empty composer, press Esc twice. The picker lists
saved text prompts in the current conversation and branch, newest first. Arrow
keys select a prompt and left/right page through older history. Enter opens the
text for editing in the current branch. F opens it for editing with a fork on
send. Ctrl+U clears the editor and Esc leaves it without sending. Tab shows the
saved branches and Enter switches to the selected head.

The backend validates the session, mode, branch, manifest revision, original
message index and content digest before submitting the edited text. Forking
copies the conversation up to the selected question and starts a new turn on
that head. The original continuation stays available in the branch picker.
Past tool calls remain historical and existing changes to files remain in the
workspace. The edited prompt is literal text, including a leading slash.
Attachments, runtime notifications and compaction summaries are omitted from
the picker. Rewinding works on history still present in the selected head.

## Receive a webhook

Each opted-in job has its own signing key and event filter. A signed request
adds an event to the existing queue. Receipt deduplication and queue insertion
share a SQLite transaction. Workers keep the job's prompt, permissions and
delivery targets. The original schedule may also keep running. Pausing the
job suspends new deliveries. Removing a webhook revokes its key and removes
its queued, unclaimed deliveries. See [persistent jobs](../persistent-jobs.md#webhook-events)
for the sender contract and setup.
