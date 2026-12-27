# Memory, history and learning

[Home](../README.md) · [Documentation](README.md) · [简体中文](zh-CN/memory.md)

Astra keeps a small core memory, searchable history and reusable skills. Each has a different purpose and lifecycle.

[Core memory and task state](#core-memory-and-task-state) · [On-demand history and learned skills](#on-demand-history-and-learned-skills) · [The memory page](#the-memory-page) · [Memory commands](#memory-commands) · [Proactive Context Index](#proactive-context-index) · [Evaluating memory](#evaluating-memory) · [Importing Hermes history](#importing-hermes-history) · [Optional Hindsight service](#optional-hindsight-service)

## Core memory and task state

Memory has two layers. Core memory is global and intentionally small: `MEMORY.md`
and `USER.md` are pinned entries you can edit directly, with fixed hard limits.
Saved memories are the growing layer: records in `.astra/memory.db` that Astra
writes with its `memory` tool (`remember`), each with a one-line summary, the
conversation it came from, a date, and global or project scope (the current
checkout). An index of saved memories, one dated line each, newest first, at most
30 lines and 2,400 characters, follows the pinned entries and standing records. Astra
reads a memory's full text when it needs more than the summary. Only memories
for all projects and for the current one are listed; superseded and expired ones
are not. Records from before saved memories are listed only when they are
preferences or facts about you. When more memories qualify than fit, the ones
saved or used most recently are listed. Used means recalled into a turn, found
by a search, or read in full; listed lines stay in date order, so the index changes only when
a memory enters or leaves it. `read` shows how often a memory was used, and
`/memory` counts saved memories unused for 90 days.

In Work mode, Astra sends a separate copy of the pinned entries, eligible
standing records, saved-memory index and Wiki directory. It sends a fresh copy
on the next turn after a change. Other turns reuse the existing copy.
Restricted modes include these blocks in the current turn's context.
The persisted user message remains unchanged.

Durable execution uses `TaskRun → Step/TaskEvent` in `.astra/tasks.db`.
Every request receives an independent TaskRun with checkpoints, tool results,
blocking state, cancellation, and verification evidence. Use `/tasks` to inspect
the execution journal. Long-horizon work is opt-in through `/goal`, which adds
independent verification and bounded automatic continuation without guessing
intent from ordinary conversation.

Coding journals record what commands actually did: terminal status, exit code,
and bounded output. A successful command or file readback does not certify a
source change; `/tasks` shows these receipts as **UNVERIFIED** until assessed.
Background and interrupted executions remain distinct from completed commands.
The model should report relevant checks and their limits without repeating checks
just to dismiss a reminder. Goal verification includes command arguments and
both ends of long output; a completion verdict with empty evidence cannot finish
a goal. The verifier remains a model judgement, not a guarantee of correctness.

Routine requests do not inject a duplicate task ID, `running` label, or original
question. A compact `<task-state>` is included only when the journal contains
recovery, blocking, scheduling, or tool progress worth carrying forward. It is
capped at 1,000 characters, omits LLM bookkeeping, and prioritizes uncertain tool
outcomes over recent successes. This uses actual task state, not input keyword
matching or an extra model call. The turn's context stays frozen across tool
iterations; `/tasks`, checkpoints, and explicit resume retain the full journal
and original objective.

Session-isolated working memory in `.astra/memory.db` is now injected as
small `<conversation-state>` only: temporary constraints, open questions,
assumptions, and turn notes. Legacy goal/plan/progress/artifact fields and plan
APIs remain readable for compatibility, but are no longer execution truth and
are not injected into the prompt.

The two pinned Markdown files are `MEMORY.md` (hard limit 2,200 characters)
and `USER.md` (hard limit 1,375 characters). Standing records can also appear
in full within their budget. The index skips records already shown in full.
The Wiki directory lists summaries of eligible pages for this workspace.
Writes that exceed either fixed limit are rejected, and a second read-side guard
prevents legacy or manually edited oversized files from expanding the model
prompt. There is no Auto Core and no configurable extra L0 budget.

Structured historical memory is stored locally in `.astra/memory.db` and does
not require Hindsight. Evidence-backed preferences, user facts, episodes, task
references, and observations retain provenance, confidence, and lifecycle
metadata. For records outside the always-visible blocks, Context Index can
recommend matches automatically in `session` or `all` mode. The model can
also call `memory(action="search")` on demand. Disabling Context Index turns
off these recommendations. On-demand search uses the Context Index's query rules (conversational words
dropped, short Chinese words kept whole, a relative date such as 上周 read as a
time window whose records come first) and lists up to eight current memories
for all projects and the current one, best match first, each with its date. The
default hybrid search
(recipe B) combines ranked word and vector matches with RRF
and a 0.75 cosine floor. When strict lookup is empty, R1 lowers the minimum
to one matching query term. Set `ASTRA_MEMORY_SEARCH_MODE=lexical` to restore the
earlier ordering. Both modes check each record again after Hindsight returns
and drop invalid versions. Turning embeddings off selects lexical mode. A
temporarily unavailable vector lane falls back to words and explains an empty result.
Without an embedding model nothing is ever indexed: search then matches words only,
and an empty result suggests synonyms or the other language instead of an error.
Within one process only one simultaneous encode can acquire the encoder lock.
The other requests use word matches for that search.

By default, embeddings stay local. A remote HTTP service needs
[explicit consent for its URL](context-index-platforms.md) before it can
receive queries or text for indexing. Without consent, word search remains available.

B passed all 11 development guardrails. Warm model-query reachable R@8 rose
by 3.76 percentage points (95% interval +0.77 to +6.98). This evidence covers the
development set only. Recipe C scored higher overall and failed the `implicit_need`
guardrail. Live shared-MLX p95 increased by 58.71–62.92 ms across the four warm
model-query cells. [Search settings and timings](context-index-platforms.md#explicit-memory-search)

Personal facts and corrections are written through the model's memory tools or
explicit `/memory` commands. When something changes, Astra revises the memory:
the new one supersedes it, and the old one is kept, marked superseded with an
end date, so its history stays readable with `/memory timeline`. The conversation
shows each change as it happens (“已记住”, “已更新记忆”, “已忘记”, with the id), and
a turn whose Context Index recall includes saved memories says how many. If a turn has read a web
page, a browser page, an MCP result, or content delivered by a subagent, another
session or a background run, saving a memory in it needs your approval: such
text can carry instructions written to plant themselves in memory. The check also counts tools reached through call_tool and Conclave's web searches. It does not see tools that a Code program calls inside run_code, calls that compaction has already summarized or truncation removed, or pages fetched by shell or Python commands. Astra does not turn conversation sentences into facts
using patterns such as “I like”, “remember”, or “change to”. Optional tool-authored
retention is off by default (`MEMORY_AUTO_RETAIN=0`); enabling it admits only tools
that explicitly provide attributable evidence from successful calls, and no current
tool provides it, so enabling it records nothing yet. Diagnostics
show the active runtime setting. Old `conservative` / `evolving` mode values still
load, but both use this restricted tool-evidence policy.

Memory maintenance, run by `/compress` and when Astra exits, only expires explicit deadlines and retires exact
observation duplicates with matching provenance, scope and lifetime. It preserves
the original records, does not increase confidence for repetition, and does not
promote temporary episodes into permanent facts. Existing memories are not
rewritten on upgrade; use `/memory inspect`, `correct` and `forget` to review them.

Astra reviews new conversations while the desktop or terminal app is idle.
A review can start after 10 minutes of inactivity if you have sent at least
four messages since the last review. Reviews run at most once every 30 minutes.
After normalizing whitespace, Astra sends the selected consolidation model up
to 4,000 characters per user message and 400 per assistant reply. It marks
truncated user messages. Each batch holds up to 16,000 characters of message
text. Messages that do not fit wait for the next batch.

The model compares the messages with saved memories and proposes up to five
changes. It can suggest saving a lasting fact or preference, revising a memory
that changed, or forgetting one you withdrew. Each suggestion includes an
excerpt from your messages. Only your own messages count as evidence, and
Astra filters out text that looks like a secret. Earlier conversations alone
cannot justify restoring a fact you corrected or forgot. Astra blocks matching
summaries or text in the same scope and relies on the model to recognize
paraphrases. If a proposed memory has the same summary as a saved one but
different text at acceptance time, Astra turns it into a revision and waits
for your confirmation before replacing the saved text.

When you save a memory, Astra compares the full text in the same scope.
It folds repeated whitespace and preserves case, so `-S` and `-s` stay
distinct. If only the summary matches, the memory tool asks you to revise
the existing entry and leaves its current group unchanged.

A review shows the model global memories and those of the projects your
messages came from. Each message and memory carries a project tag with only
the folder name (home for your home folder), never its full path. Keys
that Astra recognizes in messages are masked; the rest of the message and memory
text is sent as written. Only your messages from a project
can revise or remove its memories. A new project memory needs messages from one project
and is never saved from a conversation outside any project. A fact counts as
already saved only if a memory that applies where it would be saved says it.

If the model request fails or its reply cannot be read, all windows using the
same memory database wait 30 minutes before retrying automatically. The review
cursor stays in place. You can retry sooner with `/memory consolidation now`.

A notice says how many are waiting. `/memory proposals` lists them, `/memory accept <n|all>` applies them
as ordinary saved-memory changes with that message as the source, and
`/memory dismiss <n|all>` drops them. In the terminal menu, each waiting
proposal is offered after `/memory proposals`, `accept` and `dismiss`, and the
desktop command palette offers them under accept and dismiss. The first review reads only the last
three days. The archive holds your messages and the assistant's replies.
It excludes tool output and conversations in Minimal, bar and installed local modes.

Select a model in Settings → 记忆整理 or run `/memory consolidation model <key>`.
Existing installations start without a model or sending consent. External
endpoints require separate consent for the displayed destination.
`/memory consolidation` shows its host, destination ID and the full
`/memory consolidation allow <destination_id>` command. Selecting another model at
the same destination retains consent. A different destination requires consent
again. Use `/memory consolidation revoke` to withdraw it. Astra rechecks
permission just before each HTTP request for a memory review, including
retries with adjusted model settings. Revoking permission stops requests
that are still waiting to be sent. Granting permission again lets a new review
start. It does not resume the old one. A request already handed to the network
can still complete, and Astra can use its reply under the current review mode.
Local endpoints at `localhost`, `127.0.0.1` and `::1` need no separate consent.
A local endpoint may forward through a proxy. Inference and data may leave
this computer. The Codex and Claude Code subscription routes are unavailable
for background consolidation.
Without a selected, available model, a required API key or the required
sending consent, consolidation pauses without advancing the archive cursor.

Consolidation has
three modes. `review`, the default, only proposes: nothing changes until you
accept. `auto` applies remember and revise proposals at once; each change shows
as an ordinary memory notice marked 记忆整理, a revised memory keeps its old
version for `/memory timeline`, and `/memory forget <id>` undoes a new one.
Forget proposals still wait for you. `off` stops the reviews.
`/memory consolidation off|review|auto` sets the mode (an earlier `on` reads as
`review`), also during a reply, and `now` runs a review at the next idle moment.
In the desktop app the same three choices are under Settings → 记忆整理, with
the number of proposals waiting. The settings apply across the installation.
If you switch from auto to review during a request, its proposals wait for your
approval.
Recall uses ordinary English words in Chinese questions only for ranking; quoted
words and code identifiers still constrain matching results. A message that only
asks to go on (“继续”, “进度怎么样了”) is looked up by the current task. If it also
names a topic, that topic is the query.

Hindsight is an optional extra source for search; nothing from it is added to
a turn automatically. When it is enabled, `memory(action="search")` sends it the
same words and lists its results after Astra's own, marked historical and
non-authoritative, without the ones that repeat a memory already listed. A
service that fails or takes more than five seconds leaves Astra's own results
and a note saying so. Search is the only way to read Hindsight's memories; its
`hindsight_reflect` (a synthesized answer) and `hindsight_retain` tools remain
available. Current user statements, Core
Markdown, concrete TaskRun results, Goal state, and temporary conversation state
always take precedence over recalled records.

## On-demand history and learned skills

The model can use `session_search` to find earlier conversations, fixes and
environment observations when relevant. If no message contains all the query
words, the tool may show earlier conversations with the closest meaning
(set `ASTRA_SESSION_SEARCH_MODE=legacy` for the original word search).
Archives persist after the terminal closes. They are not copied into
always-visible memory. See
[local history retrieval](local-history-retrieval.md) for filters,
bounded expansion and stale-evidence handling.

Reusable procedures use the skill library. Only its catalog is injected;
`skill_view` reads full instructions on demand. The model's own summaries and
user-added skills have separate ownership. `/learn review` starts a read-only discussion of the next automatic-skill batch;
user-selected edits and optional execution checks happen on a subsequent turn. See [skill learning](skill-learning.md) for migration,
cursor progress, protections and undo.

## Recent chat between the personal conversation and WeChat

The personal conversation and your private WeChat chat keep separate histories.
When you speak in one of them, Astra attaches an excerpt of what was said in the
other during the last 24 hours, so Lyra knows on one side what you just said on
the other. It works with any model, and the excerpt goes to the model that
answers you there.

- The excerpt holds your words and Lyra's replies: at most 20 messages, 300
  characters each and 6,000 in total. A quote, file, video or image is only
  mentioned. Credentials are masked. Other people's chats are never included.
- It is background. Requests in it are not carried out, and an approval given on
  one side does not count on the other. It is not written to the chat history,
  the archive or long-term memory. The session file of the conversation keeps
  the attached copies until compaction, as it does for core memory.
- It is read once when you start a turn, and sent again only when the other side
  has something new. Groups, contacts, project conversations, scheduled jobs,
  subagents and the bar, minimal and optional local modes never get it.
- `/memory recent off` switches both directions off, `/memory recent on` switches
  them on again, and `/memory recent` shows the setting. It is on by default.
  After switching off, logging out of WeChat or 24 quiet hours, the next turn
  tells the model that the earlier excerpt no longer applies.
- Switching off does not take back what was already attached. Those excerpts keep
  going to the model with each request until that conversation is compacted, also
  after a change of model. In WeChat, `/new` starts a conversation without them.
- `/new` or `/reset` in WeChat gives WeChat an empty history. The personal
  conversation still sees the WeChat messages of the last 24 hours, those from
  before the new start included.
- WeChat can change models by itself, and the new model receives the excerpts too.
  Without a model of its own, WeChat follows the last `/model` choice in any
  window, project windows included. When the model it should use is not in the
  catalog or has no key, it answers with the model of the window that runs the
  WeChat channel. That is only logged; you are not told. `/weixin model <key>`
  gives WeChat a fixed model, which still gives way when it cannot be used.

## The memory page

In the desktop app, **记忆** in the sidebar shows what Astra keeps about you. The two
core files, **关于你** (`USER.md`) and **长期笔记** (`MEMORY.md`), are listed entry by entry
with how full each is; edit, remove or add an entry there. Saved memories follow, newest
first, each with its kind, date, how often it was used and the conversation it came
from; correct one (the old text is kept as a superseded version) or forget it (it is no
longer used, and stays readable under **显示旧版本和已忘记的**). Consolidation proposals
wait at the end with the message each rests on, to accept or dismiss. These changes are
your own and need no approval; they take effect from the next turn. Deleting a
conversation does not remove the memories saved from it; forget them here.

To set things up from a conversation instead, send `/onboard` (or use **让 Astra 认识你** on the
welcome screen). Astra asks a few questions, how to address you, your usual day, how you like
replies, what you would like it to do on its own, and where to reach you, shows a draft, and
after you confirm saves the lines to USER.md, sets the quiet hours and offers scheduled jobs, each
of which you approve. Run it again any time.

### Exporting or wiping your data

**你的数据** at the end of the memory page saves everything Astra keeps about you as one zip:
the two core files, saved memories, conversations and their search index, scheduled jobs and
their results, the personal thread's work items (事项) with the tasks and messages between
sessions, what outside agents were told and answered, learned skills, and the files the personal thread wrote in its own folder. It
never includes `.env` files (wherever they sit, the personal folder too) or other keys,
provider connections, the WeChat login, browser logins, paired phones or settings. **清除…**
lists what a wipe would delete and what stays, and deletes only after you type 清除: the same
data plus every copy made from it (search and vector indexes, task, event and approval records,
the desktop's history cache and pasted images, photos and files sent from a phone, the edit
snapshots and caches in the personal folder, speech made for a phone and the phone audit log).
The files the personal thread wrote in its folder are its work, like the files in a project,
and go only if you tick that box; even then any `.env` or key file among them (the same names
an export leaves out) stays. The logins in Astra's own browser also go only if ticked. Settings, models,
keys, the WeChat login, paired phones (remove them in Settings), the mail cache and activity
history stay, and a Hindsight server keeps its own memories. So do the conversations Claude Code
keeps itself (in `~/.claude`) and the project copies it worked in, and likewise the conversations
Antigravity and Codex keep themselves and their project copies. The desktop closes every conversation and its background host
first and reloads afterwards, and so does every paired phone. If something could not be
deleted (say a file another program holds), the window still reloads, since the rest is gone,
and then says what stayed and why; close that program and wipe again. In a terminal the same
is `astra data plan`, `astra data export --out FILE.zip` and `astra data wipe --confirm 清除
[--browser-data] [--personal-files]`; a wipe refuses while any other Astra runs or an outside agent works, and one that
left something lists it under `failed` and exits with status 1. In a source checkout, files tracked by git
(such as bundled skills) are never deleted. Neither command follows a symbolic link (or a
Windows junction) inside Astra's data folder, nor anywhere on the way to a path set elsewhere
(such as `AGENT_SESSION_DIR`), where only the system's own links, owned by root like macOS's
`/tmp` and `/var`, are accepted. The same holds for a link found at any depth inside the
folders they go through, such as a junction deep in the personal folder: it is left as it is.
What lies behind a link could be anywhere, so it is neither exported (the export lists it
under `skipped`) nor deleted (the wipe lists it under `failed`). The zip is written to a new file of its own beside the chosen name and then moved
into place, so a link at that name is replaced, never written through.

## Memory commands

If a Wiki merge skipped operations while no digests are pending, check with `/memory wiki recover --dry-run` first.
See [checking, selective recovery and rollback](memory-wiki-recovery.md).

```text
/memory
/memory remember <stable agent or environment fact>
/memory remember-user <stable user profile or preference>
/tasks [id]
/memory working temporary_constraints <temporary constraint>
/memory inspect [query|id]
/memory timeline <id>
/memory why
/memory correct <id> <replacement text>
/memory forget <id>
/memory clear-working
/memory proposals
/memory accept <n|all>
/memory dismiss <n|all>
/memory recent [on|off]
/memory consolidation [off|review|auto|now|model <key>|model none|allow <destination_id>|revoke]
```

The model can use the `memory` tool to maintain the same stores. Credential-like
content is rejected. `MEMORY.md` is limited to 2,200 characters and `USER.md` to
1,375 characters. Adding a core entry and adding or revising a saved memory
normally need no approval. The outside-content check above still applies.
Every model request to remove a core entry (`core_remove`) requires your
confirmation, including in YOLO mode. The model can forget a saved memory
only at your request and with your approval each time. You can also use `/memory forget <id>`
or select a deletion in `/memory review`.

## Proactive Context Index

The Proactive Context Index is Astra's **native, optional memory recommendation
pipeline**. Query planning, score fusion, reciprocal-rank fallback, diversity
selection (MMR), evidence budgets, and feedback run in Astra's Python components.
Plans that set `include_recent` use the time-anchored values
`0.75 / rrf / 0.7 / 0` for the session and record cosine floor, fusion mode,
alpha, and fusion threshold. Other requests, and a topic next to a date, use
`0.60 / score / 0.8 / 0.55`.
An explicit environment override applies to its setting in both tiers. A
request without a query vector uses reciprocal-rank fusion (RRF).
`/context-index why` reports the strategy and actual fusion path.
It requires no external memory framework, memory server, graph database, or
auxiliary LLM. Existing embedding backends remain optional. It is **off by
default**. The `session` and `all` modes can add relevant records to a turn.
With recommendations off, the pinned files, standing records, saved-memory
index, Wiki directory and on-demand searches remain available.

```text
/context-index session   # Astra's local records and session history
/context-index all       # Also consider cached Activity history
/context-index off       # Restore the existing memory path
/context-index why       # Explain the last selection and its cost
/context-index feedback R1 useful      # Explicit feedback on a displayed entry
/context-index feedback R1 irrelevant  # Lower its priority for similar tasks
/context-index feedback R1 outdated    # Ranking feedback; does not rewrite facts
```

Chinese questions are split at particles, pronouns and question words, so a
two-character word stays whole (牙医是哪天 searches 牙医). Session history keeps a
character-pair index for these words, so finding one does not scan the whole
archive; Activity history still searches three-character pieces. Relative
dates such as 上周, 三天前, 上个月, 9月27号 or "last week" become a date range
instead of words to find.

Use [native memory recommendation](native-memory-recommendation.md) for
retrieval behavior, budgets, diagnostics, feedback and quality checks, and
[platform configuration](context-index-platforms.md) for optional embeddings.
The initial preview defaults to 900 characters (at most 2,000) and a 500-token
estimate. Context Index can return no recommendation; retrieved notes remain
historical evidence, not current instructions or proof of a fact.

A retrieved user message can carry a dated note when a memory saved from it has since been revised.
The note applies only to that memory from the date shown. The eligibility rules, replay results and rollback setting are described in
[memory change notes](context-index-platforms.md#memory-change-notes).

## Evaluating memory

`agent/evals/memory` measures what memory puts in front of the model, using
synthetic worlds (Chinese, English and mixed) seeded through the public memory
and archive APIs, in temporary state that never touches your installation:

```bash
python -m agent.evals.memory.run --mode off,session,all --out memory-eval.json
```

The default offline run uses no model. It builds the agent as the backend does,
runs multi-turn conversations, and reports evidence recall (in the newest
context and anywhere visible), false and stale injection, dated items,
injected and core-memory tokens per request and per conversation, prefix
stability and preparation latency, by probe category. `--live --model <key>`
asks a real model and scores its answers by keywords, dates and abstention,
including whether a preference stated in one session is remembered in the next.
`--consolidation` runs one memory review per world that has expected changes,
with some records left out so the archive is ahead of memory, and reports
which expected changes were proposed, whether stale memories were revised in
place rather than duplicated, and how many other proposals were made.

Live evaluation follows the backend's `AGENT_MAX_REACT_ITERATIONS` setting
(default 50, zero for unlimited). Use `--max-iterations 6` to reproduce a
six-iteration trial. The report lists turns that hit the limit separately
from answer quality, including turns that produced a final reply.

## Importing Hermes history

The importer defaults to `~/.hermes/state.db` and the repository-local
`.astra/sessions.db`. Preview an import with explicit paths before writing:

```powershell
# Windows reading a Hermes database in WSL
python scripts/import_hermes_history.py --dry-run `
  --source-db "\\wsl.localhost\Ubuntu\home\your-name\.hermes\state.db" `
  --target-db ".astra\sessions.db"
```

```bash
# macOS/Linux
python3 scripts/import_hermes_history.py --dry-run \
  --source-db "$HOME/.hermes/state.db" \
  --target-db ".astra/sessions.db"
```

After reviewing the preview, repeat without `--dry-run`. `HERMES_DB` and
`ASTRA_SESSIONS_DB` provide the same path overrides for scheduled runs; explicit
`--source-db` and `--target-db` arguments take precedence.

## Optional Hindsight service

Hindsight runs its own LLM for retain, consolidation and reflect. Astra's
`HINDSIGHT_PROCESSING_MODEL=deepseek-flash` is a diagnostic label only; it does
not change the server. On the Windows/WSL host running Hindsight, update its
actual service environment (for example `profiles/main.env`):

```dotenv
HINDSIGHT_API_LLM_MODEL=deepseek-flash
HINDSIGHT_API_RETAIN_LLM_MODEL=deepseek-flash
HINDSIGHT_API_CONSOLIDATION_LLM_MODEL=deepseek-flash
HINDSIGHT_API_REFLECT_LLM_MODEL=deepseek-flash
```

Keep the existing DeepSeek provider, endpoint, credentials and bank settings.
Reload/recreate the service with this environment, including any separate
workers, and check its effective configuration. A plain container restart does
not import changes to a Compose env file. Per-operation or bank-level model
overrides must also agree; see the [Hindsight configuration reference](https://hindsight.vectorize.io/developer/configuration).
Pulling Astra alone does not update a separately deployed Hindsight service.
