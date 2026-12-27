# Persistent reminders and scheduled checks

`astra jobs` stores jobs, execution history and delivery receipts in the selected
`ASTRA_HOME`, independently of the in-memory `/wakeup` feature. GUI and TUI users
can manage the same jobs with `/jobs`; this does not change the current chat or
its model-request prefix. Skill interoperability is not part of this feature.

**Before upgrading**

The first time this version opens `ASTRA_HOME/jobs/jobs.sqlite3`, it upgrades the
database to v18. Older versions refuse to open it. If you may need to roll back,
quit Astra and its background host before upgrading and copy the entire
`ASTRA_HOME/jobs/` directory to a safe location. To roll back, quit both again,
keep the upgraded directory separately and restore the backup. It contains only
the jobs and receipts recorded before the backup. Check pending reminders before
resuming to avoid duplicate deliveries.

Create a reminder without a model:

```sh
astra jobs add stretch --after 600 --reminder --prompt "Take a short break"
```

Create a recurring read-only check, recording the original authorization:

```sh
astra jobs add project-status --every 3600 --workdir /path/to/project \
  --prompt "Read the project status and summarize anything that needs attention" \
  --request "Check this project each hour and leave results in my local inbox"
```

A check follows the default model, the one selected when it runs. `--model KEY`
pins a configured model instead; `astra jobs update ID --model KEY` changes it later
and `--model default` returns to following the default, as does the model menu on
the desktop's jobs page. `--web` explicitly enables existing search/fetch tools, and `--mail` lets the check read the
configured mailboxes (read-only; see [mail](integrations.md#read-only-163-mail)). On macOS,
`--read-calendar` lets it read Calendar and Reminders, never change them
([calendar](integrations.md#calendar-and-reminders-macos)).
While today's model usage is over the daily budget (`/usage budget`), checks that come
due are recorded as skipped and not pushed; the next day they run as usual. Reminders and a
run you ask for still run.
Checks expose file reading/search and time tools, with no shell, writes, memory
providers, Computer Use, delegates or channel sends. Each execution has a fresh
session under `ASTRA_HOME/jobs/runs/ID/`, loading project guidance under current
trust rules. Credentials remain in the selected profile's existing configuration;
they are not stored in the job.

Run a check every weekday at a local time, and hear from it only when something changed:

```sh
astra jobs add rust-news --time 08:00 --days mon,tue,wed,thu,fri --web --notify on_change \
  --prompt "Look for new Rust 2026 edition discussions" \
  --request "Tell me each weekday morning if there are new Rust edition discussions"
```

`--time HH:MM` repeats on `--days` (default every day) in `--tz` (an IANA zone; default this
computer's), so 08:00 stays 08:00 across daylight-saving changes. With `--notify on_change` a
check is given the last result the person was told and answers `NO_UPDATE` when nothing is new;
that run is kept as a quiet result. Each run records its token usage.

Checks that cover the same ground can share a series so they do not repeat each other: with
`--series "AI news"` on a morning and an evening digest, each run is given what every check in
that series last told the person within 36 hours (up to 3,000 characters each) and is asked to
leave out what that already covered unless there is news since. `astra jobs update ID --series ""`
takes a check out of its series; the jobs tool takes `series` too. Reminders have no series.

In a conversation, Astra can manage the same jobs with its `jobs` tool when you ask for something
at a time or on a schedule ("remind me at 3pm", "every morning…"). Creating, changing, resuming,
removing or running a job now is shown to you for approval first, in the desktop or in WeChat; the
job records your own words as its authority: your message and the questions you answered after it.
Listing and pausing need no approval. Its `quiet` action sets the quiet hours, also with approval.

While the Astra desktop app is open (also from the tray), its background host runs due jobs.
Every result is written into the **personal thread** (see [desktop](gui.md#personal-thread)) as
Astra's own message, so you can ask about it there; that happens at once, quiet hours or not.
Results are then pushed: by default as a desktop notification, which a paired phone with
notifications on also receives. A job can add WeChat: a message to the person who logged WeChat
in, which also joins that chat's conversation so a reply can refer to it. WeChat gets the whole
result as one message where it fits, split at paragraphs when longer, not as chat bubbles: WeChat
lets the bot send only a few messages after each one from you (past 8,000 characters the rest is in the inbox);
the desktop notification shows its start. `--targets` chooses
(`desktop` by default for new jobs; `desktop,weixin` adds WeChat; empty for no push), and
`astra jobs update ID --targets ...` changes it later. Every result stays in the inbox. Quiet
results and records of missed slots are not pushed. A push that fails is tried again after 1, 5,
15 and 30 minutes. It expires 12 hours after the run started. When quiet hours delay a push,
the 12 hours start at the end of that quiet period. Retries do not reset the clock.
WeChat pauses between chunks. Once the recipient is known, a pending delivery cannot switch
people. A new bot login for the same person can retry if the first chunk was definitely not sent;
after a chunk is accepted or its outcome is uncertain, a changed login cannot repeat the delivery.

To send deliverables with a result, choose `--targets weixin --attach reports/daily.pdf` when
adding the job. Repeat `--attach` for up to eight exact files relative to the job's working
directory. Astra snapshots the selected files when a run finishes successfully, up to 50 MiB
in total. The current WeChat recipient, send roots and size limits apply at delivery.
`astra jobs update ID --attach FILE` replaces the selection and `--clear-attachments` removes it.
The inbox and `astra jobs show ID` show a receipt for each file. A send with an uncertain
outcome is left unconfirmed so retrying the other files cannot send it twice.

Check results and pause notices wait out the quiet hours, 23:00–08:00 unless changed with
`astra jobs quiet START END` or `astra jobs quiet off`; a reminder is sent at the time it was set
for. The desktop starts the background host while a channel is switched on or a job may still run
or push (the job store keeps `jobs/active` for it).

The desktop's **定时任务** page shows the same jobs, results and quiet hours, with pause, resume,
run-once and remove buttons.

Without the desktop, start the independent scheduler in another terminal:

```sh
astra jobs serve
```

This is a foreground process, stopped with Ctrl+C. No OS service is installed
automatically. It continues across GUI restarts if its terminal remains open.
You can instead use your OS scheduler to invoke `astra jobs tick` periodically;
kernel locks prevent competing tickers from dispatching the same occurrence.
When all schedulers are stopped, jobs remain saved and execute on the next tick
only if they are within their catch-up window.

```sh
astra jobs list
astra jobs show JOB_ID
astra jobs history JOB_ID
astra jobs inbox
astra jobs inbox --read OCCURRENCE_ID
astra jobs pause JOB_ID
astra jobs resume JOB_ID
astra jobs remove JOB_ID
astra jobs run JOB_ID
```

`run` explicitly creates a new manual occurrence; it does not retry an old one or
advance the original recurring schedule. Pause/remove affect future scheduled
occurrences; they do not cancel a running check. Removal preserves audit history.
Completed one-shot jobs cannot be resumed; create a new job for another reminder.
Local inbox insertion and its receipt commit atomically, so restart cannot insert
the same notification twice. `astra jobs serve` and `tick` fill the inbox; pushes are sent by the desktop's background host.

Schedules use `--after SECONDS`, `--every SECONDS` (minimum 60), `--time HH:MM`, or `--at` with an
ISO timestamp containing `Z` or a numeric offset. You can combine `--at`/`--after`
with `--every` for a different first instant. Intervals are elapsed-time periods;
`--every 86400` does not track daylight saving changes, `--time` does. For example, a one-shot time is `--at 2026-10-06T09:00:00+08:00`.

A one-time reminder is sent on the next tick however late it is, including
reminders already scheduled with the default of 300 seconds. If it is more than
five minutes late, the message starts with the original local time and the delay.
Use `--catch-up SECONDS` (1–86400) to set a different limit. For example,
`astra jobs update ID --catch-up 14400` allows up to four hours of delay.
The jobs tool takes `catch_up_minutes` when adding or changing a job.

One-time checks default to five minutes. Repeating jobs default to one hour for
a time of day or half the interval, capped at one hour, for other repeats.
Missed ranges are explicitly recorded as `skipped` and delivered to the local inbox;
`list` and `show` also expose `last_outcome`, separately from the schedule state.
A completed one-shot schedule does not mean its last occurrence succeeded. At
most the latest eligible slot is executed, never a burst of past slots. Model-free
reminders are serviced while a check worker is running, so a slow model request
does not hold their delivery until that check completes. A running occurrence
still blocks another occurrence of the same job; later missed slots follow the
same accounting policy.

A job can also start on an event instead of a time. `--on-mail-from TEXT` and
`--on-mail-subject TEXT` (with `--on-mail-folder`, default the inbox) start it when new mail
arrives whose sender or subject contains the text, in every configured mailbox unless
`--on-mail-account` (a name or address) names one; `--on-new-file PATTERN` starts it when a new
file matching the pattern (such as `'*.pdf'`) appears directly in `--workdir`. The desktop host and standalone `astra jobs serve` look every five minutes;
`astra jobs tick` also looks once. The first look that reaches the folder or mailbox only
notes where things stand (an empty folder included), so mail and files already there never start
a run; so does the first look at a mailbox set up later. A file is new when its name was not in the folder at the previous look, so a copied, moved
or unpacked file counts even with an old date, and changing a file already there does not start
a run. One look starts at most five runs per job, oldest first (across mailboxes, so a busy one does not keep
another's mail waiting); the rest wait for the next look,
so none is lost. After the first look, a notification check fills each folder's oldest gap in batches
of up to 100, even if a manual query has already cached the newest page. The notification cursor
keeps track of failed downloads. When only the body is missing, verified headers can still
trigger a notification. Missing headers are checked again while later readable mail can
trigger once. Queued events keep the message's full ref, so a
rebuilt folder or replaced account cannot redirect a worker to another message. Workers use
only the stored sender and subject for older events without a verifiable ref. A
reminder started this way delivers its text with the mail's sender and subject or the file's
name; a check is told which mail or file started it (and can read the mail). Results of
event-started jobs wait out the quiet hours like check results. The jobs tool's `on_new_mail` and
`on_new_file` do the same from a conversation.

Jobs stop themselves in two cases, and the reason reaches the inbox:

- A recurring job pauses after 3 failed or unknown runs in a row.
- When the desktop or a messaging channel has recorded no message from you for 7 days, recurring
  jobs pause instead of running on unattended. One-shot jobs still run.

Resuming starts again from the next scheduled time; slots that passed while a job was paused are
not caught up. `astra jobs run`, or the tool's `run`, adds one occurrence without moving the schedule;
`astra jobs run ID --queue` leaves it to the running scheduler, as the desktop page does.

`--idle SECONDS` limits inactivity, reset by actual model/tool events (default
120 seconds); `--timeout SECONDS` is a separate hard run limit (default 2700 for a
check with `--web`, otherwise 900).

Workers run in an owned process group on POSIX and a Windows Job on Windows.
On interruption, the scheduler stops that group/job and checks the execution
owner lease before recording an unknown outcome. If cleanup cannot be confirmed,
the active occurrence remains fenced until recovery observes that the owner has
exited; it is never automatically replayed. POSIX gives the worker a bounded
grace period to close detached provider processes before stopping its group.
`--iterations N` bounds the ReAct loop (default 30 for a check with `--web`,
otherwise 10; maximum 50). `astra jobs update ID --iterations N --timeout SECONDS`
changes them for later runs, and the tool's `update` takes `max_rounds` and
`time_limit_minutes`. A check that a safety guard stops still answers from what it
found: out of rounds, the same call a fourth time in a turn, a tool's calls for the
turn used up, or a tool failing again and again. That answer is the result, marked
"rounds used up" or "stopped early", maybe incomplete, in the inbox and the push,
and it does not count toward the failures that pause a job. A response the
runtime had to discard, an empty one or one cut off, with the model asked again
in the same run, is not a failure either: the check fails only when asking again
fails too, when the turn itself fails or runs out of time, or when the runtime
stops it without an answer, as it does when the conversation no longer fits the
model. If an execution
owner disappears or a running worker must be terminated, the occurrence becomes
`unknown` and is never automatically replayed. Inspect its saved session before
starting another check. A child still alive after its scheduler exits retains its
kernel ownership lock and may finish normally; the next tick delivers its result.

The saved session of a finished run can be read in the desktop's **后台任务**
([desktop](gui.md#scheduled-jobs-and-activity)). `astra jobs transcripts` lists the
saved runs with the space each job takes, and `astra jobs continue RUN` copies one into
a new ordinary conversation. Nothing is cleaned up automatically: delete one with
`astra jobs transcripts --delete-run RUN`, or a job's with `--delete-group JOB`
(`assistance` for proactive research, `followup` for follow-up checks). Results stay.

The scheduler serves one home per process. To use a different profile, launch a
separate process with that profile's `ASTRA_HOME` and configuration. A home-local
`.env`, when present, is loaded for jobs. Keep model/settings overrides within that
profile. Job parameters cannot change a worker's home, credentials or live session.

## Personal follow-ups and proactive assistance

While idle, Astra does two things in the background, based on your personal chat
and your private Weixin chat:

- **Follow-up checks** watch one question whose answer does not exist yet, such as
  a price to be announced next week. Astra searches the public web around that date
  and writes to you only when there is news. At most 5 checks a day, 4 per question.
- **Proactive assistance** picks something useful from recent conversations and
  prepares a draft, list or comparison before you ask. It searches your earlier
  personal conversations first and, with web access on, the public web. At most
  6 runs can start per local day across online research, offline work and project reviews.
  Each start counts once even if interrupted. The first web access is recorded separately.
  Additional work waits until the next day. Results go to the suggestion list, and important ones
  to the chat.

Both are configured at the top of the **Scheduled jobs** page. The *planning*
model decides what to follow and prepare. The *background* model does the work for
both features, and it stays available when proactive assistance is off. By default
it is your main model: checks then need no grant, while proactive assistance does.
Once you choose a model, both wait until you allow its destination. They never fall
back to the main model, and waiting does not count as a check. An item that expires
without a single check says why, and tells you once in the personal chat.

Changing a model, granting access again or switching web access only stops work in
progress. Turning follow-ups or proactive assistance off, or withdrawing a grant,
archives every current suggestion at once.

Turning off follow-ups also stops queued automatic follow-ups from making new
requests or sending notifications. Requests already sent cannot be recalled.
Reminders you scheduled explicitly continue to run.

The planner keeps copies of personal and WeChat messages and prunes copies older
than 14 days on each new message. Turning off follow-ups clears those copies,
leaving conversations and existing items intact. Disabling only research or
proactive assistance keeps the copies.

Keys found in conversations are hidden before the planning, background or
memory-review model sees them. After a run has read any web content, it can no
longer search earlier conversations. With web access enabled, eligible public links
in your selected messages can be opened directly. Links seen only in surrounding
conversation or history must also appear in public search results or a page already read.
When only you have the material a task needs, the run ends quietly.
A search returns each match with the conversation around it. If a model that can use
tools does not answer, it is asked once more. A run that never gets an answer is
recorded as failed, not as having nothing to say.

One planning request reviews reminders, public checks and optional proactive
assistance. A single message can lead to both an interview reminder and a set
of practice questions. Asking Astra to drop the practice questions leaves the
reminder in place. The planner compares new requests with existing work to
avoid repeating the same investigation.

Proactive assistance revisits a goal at a specific time only when the planner
requests it. Otherwise it waits for a new message, relevant source change or
report. A completed review or delivery does not schedule another review for
tomorrow. Ordinary reminders and public checks keep their existing schedules.

The planner can make up to 24 requests per local day. Project-only reviews
leave the last request available for personal work. Each project is reviewed
separately from the same collection of sources. Opening or delivering a
suggestion checks its sources and authorization again.

In your personal chat or your own private Weixin chat, you can ask to stop,
postpone or redirect a step. **The change takes effect when the next background
review saves its decision.** Research already in progress may finish. Obsolete
results stay out of suggestions and chat. A message that has already started
writing may still arrive once. Delivered messages stay in the conversation.

For immediate control, use the suggestion controls or explicitly request task
management. In those same chats, `jobs` can list unpublished work and pause a
specific `a:` ID in the same turn. Pausing preserves the goal and prevents
further requests and publication. Requests already sent still count toward usage.

With project sources enabled, the planner reviews each workspace separately
and can select shared topics from a fixed list. Cross-project comparisons use
those labels without combining the original conversations. Unrelated activity
in a workspace leaves work based on unchanged sources valid.

Only an automatic push, including a promoted suggestion, asks your personal
chat model for a short introduction. Once the chat is idle, the model uses
the active persona, current branch and relevant memories. The body and
sources stay intact in the same message. You can expand them and ask a
follow-up directly. Ordinary reminders, suggestions that stay in the list
and manually continuing a suggestion skip this extra request.

Every research run keeps its process on this computer, including one that ended with
nothing worth telling you: the goal, the material it was given, its searches and its
answer. You can read it later and go on from it. Stopping proactive assistance,
withdrawing a permission or forgetting a memory does not delete it, and it can quote
what was forgotten; delete the process itself for that.

Each result gets at most one extra model request. It counts toward usage
and runs without tools or further research. If you start chatting, delivery
waits. After a retry or restart, Astra reuses the introduction only if it
still fits the conversation. If the model is unavailable, the budget is
exhausted or generation fails, eligible results keep the original summary.
Obsolete results are skipped.

## Webhook events

Create a job for GitHub Actions completions, or attach the trigger to a saved
job with `astra jobs update JOB_ID --on-webhook workflow_run.completed`.
An attached webhook keeps the existing schedule and delivery settings.

```sh
astra jobs add ci-review --on-webhook workflow_run.completed \
  --prompt "Report the workflow name, branch and conclusion." \
  --request "Notify me when a GitHub Actions run finishes."
astra jobs webhook-key JOB_ID
```

Use the returned key as the webhook secret. Start `astra jobs listen` in the
same Astra home. It listens on `127.0.0.1:8901` by default and needs the
`server` extra. The existing agent API also serves this route. The desktop
background host or `astra jobs serve` consumes queued events. For an external
sender, route a reachable HTTPS URL to `POST /v1/jobs/JOB_ID/webhook`.
For GitHub select **Workflow runs**, content type **application/json**, and
the job secret. The receiver verifies `X-Hub-Signature-256` over the original
body. See [GitHub's delivery verification guide](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries).

Other senders post a UTF-8 JSON object such as
`{"id":"ci-71","event":"ci.finished","data":{"conclusion":"failure"}}`.
Use a matching event filter or `*`. Sign the exact request bytes with
HMAC-SHA256 using the key as printed. Send the lowercase hex digest in
`X-Hub-Signature-256: sha256=<digest>`. Maximum body size is 256 KiB.
The receiver returns 202 after committing the event and 200 for a duplicate
or a filtered event. A reused delivery ID with different data returns 409.
Rotation uses `astra jobs webhook-key JOB_ID --rotate`. To detach an
additional webhook use `astra jobs update JOB_ID --on-webhook ''`. For a
webhook-only job, pause or remove it through the regular jobs commands.
