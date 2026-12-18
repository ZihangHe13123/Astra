# Skill learning and manual review

[Home](../README.md) · [Documentation](README.md) · [简体中文](zh-CN/skill-learning.md)

Astra can save reusable methods directly as skills while working. It does not
require a candidate, an experiment and an activation decision for every lesson.
The model chooses when a lesson is worth saving; it is not required to create
one after every conversation.

## Use the library

```text
/skills
/skills show <name> [file]
/skills create [name] [description]
/skills create --template <name> <description>
/skills health --preview [name ...]
/skills dormant|archive|broken|restore <name> [name ...]
/skills feedback <task-id>
```

`/skills create` drafts a complete skill in conversation before saving. Use
`--template` for the original empty template operation.

Skills contain `SKILL.md` and optional `references/`, `templates/`, `scripts/`
or `assets/`. The model saves its own summaries with `skill_manage(origin="auto")`
and uses `origin="user"` for content added at the user's request. Only the catalog
is injected; full instructions are read on demand. Packaged core rules have
their own [loading contract](runtime/core-rules.md).

### Organize skills

`/skills health --preview` inspects maintenance rights, catalog size, files,
dependencies, issues and reasons for skipping entries locally without writing.
Name several skills to estimate how much space hiding them would save. An
untracked read count shows as `unknown`. A tracked skill with no reads shows `0`.

Run `/skills dormant report-export label-printer` to preview a selection.
Confirm by running the full command with `--confirm` printed at the end.
Changes to the selection or files require another preview. Visibility is
specific to the library, workspace and platform. User skills and skills of
unknown origin are eligible. Built-ins are excluded. Files and ownership stay intact.

| Action | Effect |
| --- | --- |
| `dormant` | Leave the standing catalog. A model can find the skill with `skills_list(query=...)`. Reading it keeps it active across compaction for the current task only. |
| `archive` | Stop ordinary searches, reads and reloading immediately. Users can still inspect it with `/skills show`. |
| `broken` | Confirm a failure and stop ordinary use. For a suspected problem use `/skills flag <name> <note>`. |
| `restore` | Check dependencies, clear the failure state and return to the active catalog. |

Scope checks cover direct reads and attachments. Existing conversations keep
their catalog snapshot. To see newly saved skills or dormancy changes, start
a conversation or run `/guidance refresh --now` when idle. A frozen catalog
cannot grant access to an archived or broken skill.

Use a task ID from `/tasks` with `/skills feedback` to inspect local skill
versions and tool outcomes separately. A failure does not establish which
skill was used. Missing historical versions are never inferred from current
files. If a saved `SKILL.md` exceeds the suggested 6,000 characters,
`skill_manage` suggests trimming it and leaves the saved content intact.

## Skill ownership

| Source | Meaning | Included in `/learn review` |
| --- | --- | --- |
| `auto` | A method summarized and maintained by the model | Yes |
| `user` | A skill added, installed or edited on the user's behalf | No |
| `builtin` | Packaged core rules | No |

Automatic skills normally live in `.astra/skills/learned/<name>/`. New user skills
go under `user/`; existing categories are retained. `AGENT_SKILLS_PATH` can select
another library. Ownership comes from the writer's provenance record, not a
claim in the skill text or the directory name. Unknown ownership is protected
as user content. `/skills` shows ownership and category.

When the model reads the `SKILL.md` of a skill that is not built in, the result starts with one line that says who maintains the skill and whether the model may change it now. The model corrects an automatic skill that the learning journal still recognizes before it finishes the task, and gives you a concrete revision instead when it cannot save (for example, while learning is off); for any other skill it gives you a concrete revision instead of editing it or creating a replacement. When the model saves or changes a skill, its final reply says which skill and what changed; every automatic save is in `/learn history` and can be undone with `/learn undo`.

Skills should explain when to use a method, its steps, limitations and source.
They are listed in the normal skill catalog and read through `skill_view` when
relevant. A recorded experience does not establish that its commands still work
on another machine or version.

## Review a batch

```text
/learn
/learn review
/learn history
/learn history <run-id>
/learn undo <run-id>
/learn undo <run-id> <skill-name>
```

If a batch independently revised A and B and B was edited again, specify A
to undo just its revision. Later changes to the target block the undo.
Linked revisions and merges must stay together. Use `/skills restore` to
return a hidden skill to the active catalog.

`/learn review [skill-name]` starts an ordinary conversation using the current
model and reasoning effort. The first turn reads automatic skills and their
sources, proposes concrete changes, and describes useful verification. It is
read-only: the model cannot save edits or execute procedures in that turn.
User-owned skills remain protected review targets.

Reply with a question, a correction, “only change the second item”, or “continue”.
The selected changes use the existing skill journal and undo mechanism. “Continue”
covers the concrete editing and verification plan just presented. Content review,
saved edits, actual execution, and successful verification are reported separately.

Each snapshot includes at most four skills and 24,000 content/source characters.
The model may make multiple normal tool calls; the former separate 90-second,
4,096-token reviewer request is no longer used by the command. A successful apply
advances the shared batch cursor. Oversized and protected entries are reported as
not checked. A named review targets that skill without moving the batch cursor.

Snapshots are session-bound and kept in memory while you discuss the proposal.
A restart requires a fresh snapshot and reconciliation with the earlier proposal.
Changed files, invalid actions, and incomplete batch decisions are rejected. The
library is not locked while waiting for your reply. Applied versions and reasons
remain in `.astra/skills-learning/`; `/learn history` and `/learn undo` still work.
Undo refuses to overwrite subsequent edits.

Ctrl+C cancels the active conversation turn. A message sent during generation
steers that same turn and does not lift its read-only restriction; finish the
proposal before authorizing execution in a later turn. Already committed changes
remain in history when a turn is interrupted.

`/learn mode off` pauses automatic saving and idle review. `/learn mode review`
restores the previous background setting without replaying tasks from the
disabled period. Explicit `/learn review` remains available.

## Check for possible issues while idle

Idle review defaults to off. Use `/learn background` to inspect the scope,
model, destination, budget and any pause reason before opting in.

| Command | Effect |
| --- | --- |
| `/learn background suggest` | Start at the current end of the task journal. Only add flags. |
| `/learn background model <key>` | Select a review model explicitly. |
| `/learn background model default` | Follow the current memory consolidation model. Pause if neither is configured. |
| `/learn background allow <destination-id>` | Authorize the displayed external destination for this scope. Consolidation and Wiki grants are separate. |
| `/learn background revoke` | Revoke external access. A sent request cannot be recalled. Its late result is discarded. |
| `/learn background budget 4` | Set the daily request limit (default 4). Optionally append a daily spending cap. |
| `/learn background off` | Stop requests and hide review flags. |

While idle, the desktop or terminal backend can send the skill name, version,
step IDs, outcomes, necessary redacted arguments, failure excerpts and short
redacted feedback. Successful output, write payloads and full conversations stay
out of the request. Wiki can remain off. A local endpoint may forward requests.

For up to seven days after task completion, review considers the next two user
messages on the same branch. It stops at the next read of the same skill. If
feedback immediately prompts that read, the foreground handles it and the
message is excluded from review. A count of mid-task messages accompanies
failures or feedback only. Changed skills and unavailable sources are skipped.

HTTP 429 and 503 count toward the request limit with zero recorded cost.
Review retries after backoff within the budget.
Unknown outcomes count toward the daily limit. The reviewer skips that
evidence and backs off. If spending is capped and cost is unknown, it pauses
until the next budget period. Global usage limits also apply.

A direct `skill_view` of `SKILL.md` can show up to two numbered flags after
the maintainer line. Only the original conversation can see the redacted
quote. Other conversations of the same owner in scope see a feedback notice.
Inaccessible sources and other owners or scopes see no flag. The foreground
model checks relevant steps read-only, corrects model-maintained skills or
suggests user edits. Idle review never executes or modifies a skill.

To dismiss a false alarm the model calls `skill_manage` with action `resolve`,
the skill name, a verification note and the displayed `issue_id`. Only IDs
shown in this task qualify. The ID is optional for a single flag. Resolving
does not edit the skill. Old flags disappear after a version change. If a
frozen tool list lacks the action, refresh with `/guidance refresh --now`
while idle or use `/skills resolve <name> <id>` manually.

## Migrate an older library

```text
/learn migrate
```

Migration backs up the old SQLite store and imports eligible automatic skill
summaries using the existing file transaction and undo mechanism. It records
original IDs and destinations, so repeating migration does not duplicate skills.
Name collisions and old patches cannot overwrite user skills. Original database
records remain available as history. The old candidate queue itself (the
reviewer, trials and the `/learn legacy` commands) is retired; `/learn` shows how
many candidates are not yet migrated.

Observations and environment notes stay in the historical archive rather than
becoming skills. They can be retrieved through
[local history search](local-history-retrieval.md). A historical candidate count
therefore need not equal the automatic-skill count or the review batch size.

## Maintenance references

The conversation entry is in `agent/runtime/command_workflows.py` and its
operation adapters in `agent/cli/conversation_commands.py`. Storage, migration,
history and undo remain in `skill_learning.py`, `skill_curation.py`,
`skill_provenance.py`, `skill_migration.py` and `agent/cli/learning_commands.py`.
Tests cover ownership, cursor progress, invalid output, concurrent changes,
migration and undo. The optional `scripts/skill_curation_acceptance.py` exercises
copies of historical data; keep source records and model outputs out of Git.
