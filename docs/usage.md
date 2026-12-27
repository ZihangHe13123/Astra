# Everyday use

[Home](../README.md) · [Documentation](README.md) · [简体中文](zh-CN/usage.md)

Choose a model, adjust the interface and manage work in the terminal.

[Model connections](#model-connections) · [Model time context](#model-time-context) · [Reasoning intensity](#reasoning-intensity) · [Structured clarification](#structured-clarification) · [TUI themes](#tui-themes) · [Durable tasks](#durable-tasks)

## Keeping and resetting conversations

In Work mode, `/reset` saves the current conversation and starts a new one. You can
reopen the previous conversation from history even when you launched Astra with
`AGENT_SESSION`. Minimal clears its current history. Bar and the optional local mode each open
a fresh conversation in their own mode.

Wait for a reply or tool to finish, or cancel it, before using `/reset` or
`/compress`. The same backend also declines to switch, reload or rename the
conversation while it is replying. You can still open other conversations on
the desktop and toggle reasoning display with `/think on` and `/think off`.
If an automatic summary fails, Astra keeps the history when
the request, tool definitions and reserved reply tokens fit the model window.
When the window is unknown, Astra uses the configured budget.

## Conversational commands

These commands start normal model turns, keeping their evidence available for
follow-up questions and selected actions:

| Command | Conversation |
| --- | --- |
| `/learn review [skill-name]` | Read-only skill review, then user-selected edits and verification. |
| `/doctor [section or symptom]` | Explain fresh diagnostic evidence and propose checks or repairs. |
| `/diagnostics [section]` | Explain the current runtime snapshot. |
| `/conclave <question>` | Research using the existing tool and discuss its findings. |
| `/skills create [name] [description]` | Draft a useful user skill before saving. |
| `/memory review [query]` | Review current memory IDs and sources, then apply selected corrections. |
| `/handoff [notes]` | Prepare and save a redacted handoff; follow up to refine it. |

Review, skill drafting, memory review and diagnosis begin with read-only turns.
Once the proposal is complete, reply to choose the changes or execution checks.
Prepared handoffs use a distinct filename so an automatic exit snapshot cannot
overwrite them. Commands require a connected model in the work conversation.

Use `/doctor --raw [section]`, `/diagnostics --raw [section]`, `/diagnostics json`,
or `/handoff --raw [notes]` for direct output. `/skills create --template <name>
<description>` creates an empty template. Status, settings, history, undo and
cancellation commands still execute directly.

`/diagnostics --raw startup` compares the current Python sources in `agent/runtime`,
`agent/cli` and `agent/sandbox` with their startup fingerprints. It also reports
sandbox source changes separately. Use `/doctor --raw sandbox` for sandbox status.

## Edit feedback and skill health

In a trusted workspace, Python and TypeScript edits can return new type errors to the next model
request. Astra uses an installed Pyright or TypeScript language server, the project's configuration,
and in-memory before and after versions. A later file change invalidates pending feedback.
The check accepts files up to 256 KiB and has a 10-second deadline. An unavailable checker or a
timeout leaves the write receipt valid. Set `ASTRA_EDIT_DIAGNOSTICS=off` to disable it.

- `/skills health [name]` lists usage, open issues, broken local references and explicitly named
  missing tools. Counts include successful historical reads attributable to the installed skill.
- `/skills flag NAME NOTE` records a revision issue. `/skills resolve NAME ID` closes it.
- `/learn review` prioritizes flagged and unhealthy learned skills, then usage within each group.
  Each batch advances the current review pass. You choose which proposals to apply.

## Model connections

Run `/connect` to choose a provider, its API route, and an API key or environment
variable. Astra requests that endpoint's model list, then opens the searchable
model menu. No existing key is needed to open setup. Connecting saves the provider;
selecting a model makes it the startup default.

```text
/connect
/model
/model deepseek::deepseek-flash
/doctor
```

In `/model`, choose a connected provider with Enter, then type to filter its
models. Recent selections appear on the first level. The provider submenu also
has **Refresh model list** and **Back to providers**. To use an unlisted model,
type its exact ID after `provider::` and choose **Use model ID**.

Astra fetches only the provider you open, uses a one-hour cache, and offers manual
refresh. Nothing polls in the background. Rows distinguish `live`, `cache`,
`stale-cache`, `preset`, and manually entered models. An error remains visible
when cached or preset entries are shown. A successful empty response is not replaced by an old list; the current selection
may remain visible with a `selected` label.
A list response does not verify chat access, billing entitlement, or tool support.

The connection panel supports DeepSeek, Qwen / Model Studio, Zhipu, Hunyuan, MiniMax,
Kimi (Kimi Code membership or open platform API), OpenRouter, and custom OpenAI-compatible endpoints. Regular API, Coding / Token
Plan and region routes stay separate; Astra never retries a plan key on a
regular API. For workspace-specific Qwen endpoints, paste the base URL from the
provider console. Existing local discovery, including oMLX, remains available. The two
bundled local presets are listed once `QWEN_BASE_URL` or `GEMMA_BASE_URL` in `.env` holds
your server's address; any other local server connects as a custom endpoint.
Native non-compatible protocols need their own adapters.

Bundled per-model settings in `config/models.yaml` and machine-specific overrides
in `.astra/models.yaml` remain supported. Known models keep their own settings;
new model IDs use advertised metadata when available, otherwise a conservative
32K context and 4K output budget with no assumed vision or reasoning support.
Edit the model override if the provider requires specific limits or parameters.

Keys entered in the panel are masked, travel through a dedicated control message,
and are saved only in `.astra/connections/*.json`, outside Git and conversation
history. POSIX files use owner-only permissions; Windows uses the installation's
user-directory permissions. Environment references store only the variable name.
Model metadata is cached separately in `.astra/model-cache`, scoped to endpoint
and credential. Both live under the installation state (or `ASTRA_HOME`) and are
preserved by `astra update`. They are local private files, not an encrypted vault.

The legacy command is still accepted:

```text
/connect my-local http://127.0.0.1:8084/v1 LLM_API_KEY
```

Its third argument is an environment-variable **name**, never the key value.
In the plain CLI, `/connect` offers numbered choices and a hidden key prompt;
`/model <provider>::` lists that provider's models.

To configure a provider in `.env` instead, edit the file in the installation
directory. For example, the bundled DeepSeek profile reads these existing
entries; set them with your own API key:

```dotenv
DEEPSEEK_API_KEY=your-api-key
LLM_MODEL=deepseek-flash
LLM_BASE_URL=https://api.deepseek.com
```

### ChatGPT and Claude subscriptions

**ChatGPT / Codex.** Use the Codex models available to your ChatGPT account
without an API key or changes to `.env`. In a new terminal, run
`astra auth login` (if Windows cannot find `astra` yet, run
`.\astra.bat auth login` from the installation directory), open the displayed
URL, enter the one-time code and approve the login. Then start Astra and choose
**ChatGPT / Codex** in `/model`. Inside Astra, `/connect` → **ChatGPT / Codex →
Subscription** does the same. Connect each computer separately. The
[Codex login guide](codex-oauth.md) covers the account setting that device-code
login needs, reasoning summaries, and what to do when GPT models are missing
after an update.

**Claude / Claude Code.** Use your Claude subscription through your own
signed-in, unmodified [Claude Code](https://code.claude.com/docs/en/setup) CLI.
Astra starts `claude` for each model call and never reads, stores or forwards
your Claude login. Usage counts against your Claude plan at the Claude Code /
Agent SDK rate. Install the CLI and sign in:

```text
curl -fsSL https://claude.ai/install.sh | bash
claude auth login
```

Then enter `/connect` inside Astra, select **Claude / Claude Code →
Subscription**, and choose `fable`, `opus`, `sonnet` or `haiku` in `/model`.

Claude calls Astra's tools natively through a local bridge that never runs them;
Astra runs them with its usual approvals. The CLI runs without its own tools,
settings files or saved sessions, and `ANTHROPIC_*` variables in Astra's
environment are not passed to it, so a provider switcher or API key cannot
redirect or bill the request. If `claude` is not on `PATH`, set
`ASTRA_CLAUDE_CODE_COMMAND` to its absolute path.

### DeepSeek model migration

Astra uses `deepseek-flash` (DeepSeek V4.1 Flash) for its built-in DeepSeek
profile, including native image input, thinking controls, and the `flash` /
`fast` worker aliases. On the official `api.deepseek.com` endpoint, saved V4
Flash, Vision Exp, and temporary V4.1 selections resolve to this profile;
retired names are not offered as separate models. `deepseek-v4-pro` remains a
selectable text-only profile of its own. Custom and local endpoints keep their
own model IDs. The 1M context and 384K output allowances are unchanged.

The [September 10 announcement](https://api-docs.deepseek.com/zh-cn/updates/)
retires V4 Flash and Vision Exp immediately; the scheduled September 14 V4 Pro
redirect was later reversed — DeepSeek keeps serving `deepseek-v4-pro` with
unchanged billing. Astra keeps V4 Pro selectable as its own model. Existing
Astra processes need a restart to load the updated adapter.

### DeepSeek vision tiling

The `deepseek-flash` profile preserves detail in large local or
base64 images with original-pixel tiling. The preference defaults to ON, applies
immediately, and is saved as `vision_tiles_enabled` in `.astra/settings.json`:

```text
/vision-tiles
/vision-tiles on
/vision-tiles off
```

When enabled for that configured DeepSeek vision model, Astra creates lossless
768 x 768 detail crops with 64 px overlap plus an overview. Requests are capped
at 32 images; if every crop does not fit, the model selects additional crops
through the request-scoped tile tool. Generated tiles are cached under
`.astra/image-cache/tiles` with bounded cleanup.

Original-pixel tiling is guaranteed only for local paths and base64 image data.
External image URLs are sent directly because Astra does not download them, and
small animated GIFs are sent directly without tiling. An animated GIF that
requires tiling fails closed with a recoverable error instead of silently
sending a provider-downscaled image.
`/vision-tiles off` restores direct image sending, so DeepSeek may downscale
large images and lose detail. Other model profiles remain unaffected.

## Model time context

User messages carry a model-only timestamp such as
`<message_time>2026-09-14T00:30:00+08:00 周一</message_time>`. The weekday comes from
the same local date as the timestamp; replaying history keeps the original date.
When `AGENT_TIMEZONE` names a zone other than the system's, each message also carries
the date in that zone, whatever its words say. Dates saved with older messages are
replayed as they were sent.
The visible time rail is unchanged, and output/history filters recognize both
old ISO-only markers and the weekday form. Existing sessions need no migration.
Use `current_time` when an exact current time or a different timezone is needed.

## Reasoning intensity

`/effort` controls reasoning intensity independently of persona, tools and output budgets.

```text
/effort
/effort low
/effort high
/effort xhigh
/effort max
```

The default is `high`. `xhigh` reasons more deeply than `high` at a higher token
cost, still well below `max`, which costs the most and can overthink. The
selected `reasoning_effort` is saved in `.astra/settings.json` and applies to the
next model request. The DeepSeek, Codex and Claude adapters send it: DeepSeek
runs `xhigh` as `high`, and a Codex model without `xhigh` runs at its highest
level below it. Other adapters keep their existing behavior and report that the
preference is not applied. Model configuration continues to own the output
budget. `/think` controls reasoning visibility separately.

Old saved `agent_mode` values migrate as `coding` → `max`, `chat` → `high`.
The old coding/chat commands are retired.

## Tool form (PTC)

`/ptc` selects the tool form the model receives.

- `native` (default) exposes native tool calls only.
- `code` exposes `run_code`, tools that require approval, image tools, a few
  interaction tools, and `tool_search` and `call_tool` for deferred disclosure.
  The model calls the other core tools from a `run_code` program.
- `both` exposes all native tools and `run_code`.

The preference is saved as `ptc_mode` in `.astra/settings.json` and applies to
conversations that have yet to send their first request. Existing conversations,
including restored ones, keep the form they applied. To apply current settings
without clearing history, use `/guidance refresh --now` while idle. This also
refreshes project instructions and the skill catalog. Switching models, `/reload code`
and `/vision-tiles` reapply the current conversation's tool list using the
preference at that time.

With `/sandbox off` and `/ptc both` or `/ptc code`, a fresh conversation
uses restricted QuickJS by default. Run `uv sync --locked` after upgrading.
The JavaScript body runs in a disposable process with no direct filesystem,
environment, subprocess, module or network API. Tools retain Local permissions
and their own approvals. This is an engine boundary. Use Native or Docker when
the tools themselves need OS isolation.

```js
const files = await Promise.all(["a.txt", "b.txt"].map(path => tools.read_file({path})))
return files.map(text => text.length)
```

Await each tool or state call, either individually or through `Promise.all` for
independent reads. An unused call never starts. If the program ends with requests
in flight, check their effects before repeating any writes. Changing the sandbox
while the model is responding or an approval is pending invalidates that dispatch.

Use `await sleep(ms)`, `print` and JSON values. Temporary state uses `await store(key, value)`,
`await load(key)`, `await keys()` and `await remove(key)`. With `yield_time_ms`, only
independent reads and state queries are allowed. Collect with `code_wait` or
`code_cancel`. The JS heap limit is 32 MiB, with a 2-second CPU budget and
the normal program deadline including approvals.

Native (macOS Seatbelt or Linux and WSL2 bubblewrap) and Docker keep Python.
The explicit `RUN_CODE_ALLOW_HOST=1` opt-in keeps host Python with its inherited
environment. Leave it unset for restricted JavaScript. If a sandbox change
leaves the tool list in a different language, `/ptc status` shows both languages
and `/guidance status` lists `tools` as pending. Switch back or apply
`/guidance refresh --now` before using `run_code`. A failed launch never retries on
another engine or backend. When
`run_code` is unavailable, new conversations use `native`
and `/ptc` explains why. A program calling a tool that returns an image receives
an `[ImageResult]` error. Bar, Minimal and local modes use their fixed tool lists.
WeChat and QQ follow the same conversation rules, and restricted QQ turns
always use `native` because they have no `run_code`. Other open backends read the
new preference the next time they start. The old `code_mode` setting is retired.
`/mode` directs you to `/effort` or `/ptc`.

The status bar displays the current conversation's form as `TOOLS NATIVE`,
`TOOLS PTC` or `TOOLS BOTH` after the effort label, followed by the model,
context usage and latest tool result.
The model stays in the summary while tools run. `Ctrl+L` opens session and
context details without repeating the model, reasoning indicator or latest
tool result. Narrow windows shorten secondary labels to keep the model,
context usage and expansion shortcut visible; Computer Use control state
takes priority in very small windows.

After each successful model request, the status bar shows its average output
speed in `tok/s` (`t/s` in compact layouts). This uses the provider's
`completion_tokens` divided by that request's elapsed time, including the
first-token wait and excluding tool execution. DeepSeek's count includes
reasoning tokens. The expanded `SPEED` row shows the token count and duration;
this is the latest completed request's average, not a live token estimate.
Missing usage does not produce an estimated rate. Switching models or sessions
clears the previous measurement.

## Structured clarification

During non-trivial coding work, Astra may pause to show a question card with
selectable options and a custom answer. The answer resumes the same agent turn.
Once the request is clear, Astra can populate the Working Plan panel, establish
Goal Mode, and begin work when the original request authorized implementation.

A goal can require executable acceptance checks. For example:

~~~text
/goal gated {"objective":"Produce the test report","checks":[{"type":"command","command":"python -m pytest -q"},{"type":"artifact","path":"out/report.txt"}]}
~~~

The command runs in the selected workspace through the usual shell permissions. On macOS and Linux
ordinary sequences stop on failure, so `build; echo done` fails when the build fails. Write
`step || true` for a step that may fail.

When you set a goal on macOS or Linux, Astra rejects checks that could hide a failure in the
following ways and suggests a rewrite. Put an `&&` chain in its own check. Follow each background
job immediately with `wait $!`. For a single job you can also save its PID and later use
`wait "$PID"` or stop the service with `kill "$PID"`. A bare `wait` cannot verify the job.
You can compare output directly with a nonempty value, as in `test "$(cat VERSION)" = "1.2.3"`.
For an empty or negated comparison, or to pass output to another command, assign it first,
as in `V=$(git status --porcelain); test -z "$V"`. Existing goals keep their checks and use
the command's actual exit status. These rules do not detect every failure inside a script.

Each gated goal command gets 300 seconds by default. Set `ASTRA_GOAL_CHECK_TIMEOUT`
to a positive number of whole seconds in `.env` and restart Astra to change it.
Ordinary shell calls and GitHub job queries keep the sandbox limit. A timed-out
check waits for review. Inspect any effects before running `/goal check` or
replacing the check with a shorter one using `/goal replace gated`.

An artifact must be a nonempty regular file. Add `sha256` to require an exact digest. A GitHub Actions job check accepts
`{"type":"github_job","repo":"owner/repo","id":12345,"sha":"<full commit SHA>"}`.
It queries GitHub through `gh` in the active execution environment. Queued jobs are checked every
minute while the session stays open, without spending a goal round. Once CI passes, Astra checks
the command and files again before asking the independent verifier. Use `/goal check` to recheck
after reopening the session, `/goal history` for receipts, and `/goal replace gated {...}` to change
binding checks.

A choice is not a security approval. Filesystem, shell, MCP, workflow, and
host-execution operations still use their existing approval checks. On
messaging channels the interactive question tool returns a recoverable failure,
so the model can ask again in ordinary text instead of opening a hidden wait.

## Other Astra sessions

For work items, hand-offs and result checks, use the personal thread on the
desktop or the phone web app. WeChat and QQ still support chat, images, files,
lookups, reminders and scheduled follow-ups.

Astra sessions open on the same computer can hand each other work. Ask one in
plain words, for example "ask the session doing the slides which figure it
used", and Astra calls `peer_list` to find the other session and `peer_send` to
open a task for it. When the other session is idle it starts a turn on its own
with the request, marked as coming from another session rather than from you,
and reports back with `peer_task_update`: `working`, `input-required` to ask a
question, then `completed`, `failed` or `rejected`. The reply starts a turn in
the session that asked. A session that is busy reads its mail when its current
turn ends. When several tasks wait, it does one per turn, in the order they
arrived, and each result goes only to the session that asked for it.

Follow-ups and requests for changes wait in order until the current turn ends.
The session must read them before it can submit a result. If you resume work
in the project itself, reporting progress or attempting to submit a result
also releases any follow-ups held during the interruption.

Stopping a session that works on a task also keeps the messages it has not
read, even after it asked a question. They arrive when the requester answers
or continues the task. A follow-up sent before the requester heard of the stop
does not restart the work: Astra reports the stop first and can then send the
message again.

Only a result reported as `completed` can be checked and marked `accepted`.
The requester can return it for changes until the message limit is reached.
Work that ended before it was finished (a stopped or failed turn, a step limit,
a session that closed) comes back as `input-required` with the reason, never as
`completed`.

In automatic approval, the review model does not see what the task is about
unless you allow it. To send it the task's first request and the requester's
latest message, preview with `/approval review status auto handoff` and
confirm with the command it prints, or tick the box in the desktop's
permission settings. The model uses them only to understand the task. They
never count as your permission. A cancellation, takeover or the end of the
turn stops pending requests from sending this background. After automatic
review refuses a call, the session can still finish another way and report
the result explicitly. If the task is still in progress at the end of that
turn and no instructions are waiting, Astra returns it as `input-required`
with the reason and the session's last answer.

```text
/peers
/peers name <new name>
/peers takeover [task ID]
```

`/peers` lists the open sessions and this session's open tasks with them.
A session is named after the start of its first request; `/peers name` renames
it, and the name survives reopening the session. A task cannot be sent to a
closed session: Astra says so instead of leaving it unread. On the desktop, the
[personal thread](gui.md#personal-thread) can open the session again.

Use `/peers takeover` in the session doing the work, to carry on there yourself.
It closes every open task other sessions gave this one, or only the one whose ID
you give (`/peers` shows the IDs), as `canceled`. The session that asked is told
and can send nothing more on it. After takeover or withdrawal, queued instructions
will no longer start a turn. The withdrawal notice still arrives.
The terminal does not take `/peers` while a reply
is running, so wait for the reply or cancel it first. **接管** on the desktop does
the same for every open task there; it also works during a reply, which goes on.

```text
/agents
/agents cc on
/agents cc off
/agents cc model <name>
/agents antigravity on
/agents antigravity off
/agents antigravity model <name>
/agents codex on
/agents codex off
/agents codex model <name>
```

On the desktop, the personal thread can also give work in a project to Claude Code, once
you switch that on with `/agents cc on`. It is off by default and is not available on
Windows yet. Claude Code sends the task text and the project's code to Anthropic
and uses your own allowance. It needs the `claude` command, already logged in.
`/agents` shows whether it is on, its model and whether the command was found.
Changes apply to the next work handed over, without a restart; a conversation that began before
this was available gets the option after `/guidance refresh --now`.

Claude Code works in a copy of the project on a new branch, made from the last
commit, and does not commit there. It goes on when Astra closes, and its result waits
in the mailbox. Sending work back continues the same Claude Code conversation with
the same model. Switching it off stops new work and work sent back, not what is
already running. What it was told and answered is kept under `.astra/external-agents/`.

Work can go to Google Antigravity in the same way, with its own switch, `/agents antigravity on`,
also off by default. It sends the task text and the project's code to Google and uses your own
allowance. Set it up yourself first: [install the `agy` command](https://antigravity.google/docs/cli),
then sign in with [`agy login`](https://antigravity.google/docs/cli/install). Astra does neither for
you and does not read that login. If `agy` is neither on `PATH` nor in `~/.local/bin`, set
`ASTRA_ANTIGRAVITY_COMMAND` to its absolute path. It uses the model set in Antigravity itself unless
you name one from `agy models`; `/agents antigravity model default` goes back to that. It works in its
auto mode: commands run in [its sandbox](https://antigravity.google/docs/sandbox), without network access, and
one that cannot work there, such as a test run that needs tools outside the copy, Antigravity may run
outside it after its own review, with your own permissions. Anything it asks permission for is
refused and listed at the end of its result.

**Codex CLI** is a separate, opt-in destination on macOS and Linux. Install the CLI and
sign in with `codex login`, then use `/agents codex on`. The CLI uses your own account
and sends the task and relevant code to OpenAI. If the executable is missing from
`/agents`, set `ASTRA_CODEX_COMMAND` to its absolute path. A custom `CODEX_HOME` is
respected. To refresh an older conversation's tool list, use `/guidance refresh --now`
while it is idle. Selecting Codex as Astra's model does not turn on this destination.

Ask Lyra to **give Codex a task in a project** and confirm the scope. By default Codex
can edit the new Git worktree, which starts at the project's latest commit. For a review,
ask for **read-only Codex review** before Lyra dispatches it. Today and the task details
show the access level. Both modes use the CLI sandbox. Dispatch uses the peer mailbox
and does not require Lyra to launch a shell command. An operation that the sandbox
refuses may appear in the run record even when Codex returns a report.

**Both modes ignore user and project Codex `.rules` files, including explicit allow and
forbidden rules.** If a task depends on a local prohibition, do not delegate it this way.
New assignments and follow-ups run without automatic privilege escalation, local MCP tools,
plugins or hooks. Before each turn Astra asks the CLI for the configured MCP servers and
disables them individually. If it cannot get that list, the task stops. Astra's own dispatch
policy still applies. These options leave other Codex sessions and your settings unchanged.

The CLI selects the model unless you specify one for the task or set a preference with
`/agents codex model <name>`. Use `/agents codex model default` to clear that preference.
Follow-ups keep the original copy and access level and use the saved thread ID. If that
thread is gone, the task stops. A later explicit retry supplies the earlier instructions
in a new thread. Use a new task for a different access level. Turning Codex off prevents
new dispatches and reopening a closed worker. It leaves current work running.

Lyra gets a specific hint if the allowance runs out, the model is unavailable or you need
to sign in again. Astra keeps raw provider errors out of the conversation. It never retries
the task or switches models automatically.

The personal thread receives the final report for review. Astra keeps the task text,
thread ID, command status and final result under `.astra/external-agents/`. It filters
the CLI event stream before storing it. Codex maintains its own history separately.
Earlier jobs started manually in the terminal stay separate.

Each session works with its own tools and permissions, so a session in YOLO mode
does the requested work without approvals, as it would for your own request. A
request from another session never changes what you asked this one to do. To
keep two sessions from talking forever, ordinary messages and progress reports
stop at 20 messages per task. The assignee can still deliver a result, report
failure, decline the task or ask a question. If a question needs an answer at
the limit, withdraw the task and start another under the same work item.
The requester can still accept a result or cancel unfinished work. If a result needs changes at the limit, cancel it with a reason and
start a new task under the same work item. Reopen closed items first.
Each session can open up to 20 tasks an hour. The directory, mailbox,
task board and the personal thread's work items are one
SQLite file, `.astra/peers.db`. It keeps the name this computer had when it was first used, so
a new network name changes nothing. If two session folders (`AGENT_SESSION_DIR`) share it, each
has its own personal thread, with its own tasks and work items. A conversation moved to another
session folder keeps its tasks.

## TUI themes

Use `/theme` to list the Ink TUI themes. `/theme hermes`, `/theme classic`,
`/theme nord`, `/theme dracula`, `/theme solarized`, and `/theme gruvbox`
switch immediately. `hermes` is the default warm gold-and-cream skin modeled
after Hermes CLI; `classic` preserves the original bright ANSI styling. The
selection is saved separately in `.astra/tui-settings.json`.

## Voice output

`/voice on` reads replies aloud through a configured speech endpoint, `/voice use
<name>` switches voice and `/voice stop` silences the current reply. Speech never
enters the conversation. See [Voice output](voice.md) for setup.

## Durable tasks

Every user turn is journaled to `.astra/tasks.db` using SQLite WAL.
LLM/tool boundaries create checkpoints, completed tool results are reused after
a restart, and tools left in an uncertain in-flight state are never replayed
automatically.

```text
/tasks
/tasks <task-id>
/resume <task-id>
/cancel [task-id]
```

The Ink TUI keeps reading commands while a task runs. The first `Ctrl+C`
requests a durable cancellation; pressing it again forces the process to exit.
Resume is restricted to the original session so its conversation checkpoint is
available.

Host Shell and Python approvals apply to the directory where the command runs.
The same command in a different project requires separate approval. Older exact
rules saved without a directory no longer apply.

If saving an “Always allow” rule fails, the current call is approved and the grant
lasts only for this conversation. The desktop and terminal show a notice. Chat
channels include it in the reply. Activity distinguishes saved rules, session-only
grants and unknown outcomes. Older records only show the choice you made.

Changing the automatic approval card switch takes effect on the next review.
With cards off, a risk-tagged request still needs verified words of authorization,
a positive review and local policy checks. Mandatory confirmations still appear.

YOLO can be changed while a reply is streaming or tools are running:
`/yolo` toggles it, `/yolo on` and `/yolo off` set it explicitly, and
`/yolo status` reports the current setting. `Ctrl+Y` also toggles it from
approval panels, questions, and tool details without submitting the input draft.
The input bar displays `YOLO` while enabled. Turning it on releases pending
approvals that support YOLO with a one-time decision. Mandatory permission
checks still apply. In the Native sandbox, every Git write (including
`git_add`, `git_commit` and `git_push`) runs on the host and needs your
confirmation, even with YOLO or `AGENT_ALLOW_GIT_WRITE` enabled. Outside
Native, YOLO skips the Git write prompt. Turning it off restores approval checks at subsequent
tool boundaries, including running Team members. It does not cancel a tool
that has already been authorized or erase separately granted session permissions.
YOLO is available in Work and Minimal modes. Commands that cannot run during a
reply show an explanation; `/help` lists the available controls.

`git_add` skips `checkpoints`, `turn-changes`, `processes`, `process-output`,
`handoffs` and `tool-results` under each workspace's `.astra` directory.
You can still stage project hooks and skills. Previously staged files remain
in the index. Review them with `git diff --staged` before committing.

`git_log` lists a range such as `main..HEAD`, named paths and whole messages.
`git_show` prints one commit's changes with `patch`. `git_diff` compares the
working tree with a revision, two commits (`A..B`), or only the staged or
unstaged changes, and with `check` reports whitespace errors and leftover
conflict markers.

In an older conversation using the default on-demand tool list, ask Astra to
look up the Git tools again with `tool_search` to see the new options. For a
conversation with the full tool list, run `/guidance refresh --now` while idle.

Automatic approval treats Git results as private. Until your next message,
Astra checks web requests against the latest 64 KiB of private results.
A match of 24 consecutive characters blocks automatic approval. Other web
requests still go through review.

Each finished tool call is one row in terminal history: what was done, to what,
a short result, the time it took, how it ended, and its number. The output
itself is not printed there. Run `/tool <id>` to open a numbered result, or
press `Ctrl+O` for the latest result. In the detail panel Left and Right step
to the result before or after the one shown, Up/Down and PageUp/PageDown
scroll, and Escape or `Ctrl+O` closes it. `TUI_MAX_TOOL_RESULTS` controls how
many results are kept for that.
Slash-command suggestions use a fixed-height scrolling window so filtering does
not leak old menu rows into terminal scrollback. `TUI_COMMAND_MENU_ROWS` defaults
to 8; arrow keys still traverse every matching command.

To attach an image in the terminal, paste the path to an existing local image
on its own. An `[Image #N]` placeholder appears beside your question. Press Enter
when the draft is ready. You can also use `/image "path with spaces.png" question`.
The desktop file picker and clipboard can add images to the current draft.

Mentioning a file or URL in a sentence keeps the text and spacing intact.
Ordinary messages include the path of each selected image. If an attachment
exceeds the upload limit, Astra shows a notice and sends the text without that
image. For `/image`, the model also receives the path and a note identifying
which image was skipped.
