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
| `auto` | A skill the model learned or the user explicitly delegated to it | In its original workspace and platform |
| `user` | A skill added, installed or edited on the user's behalf | No |
| `builtin` | Packaged core rules | No |

Automatic skills normally live in `.astra/skills/learned/<name>/`. New user skills
go under `user/`; existing categories are retained. `AGENT_SKILLS_PATH` can select
another library. Ownership comes from the writer's provenance record, not a
claim in the skill text or the directory name. Unknown ownership is protected
as user content. `/skills` shows ownership and category.

A local operator can use `LearnedSkills.transfer_maintenance` to delegate
specific installed skills by name and file digest. The model cannot grant
itself access. Built-ins stay read-only. The transfer preserves all files,
paths and read access. Use `/learn undo <run-id> [skill-name]` in the original
workspace to undo a whole transfer or a single entry. Later edits block undo.

| Skill | Read access | Automatic edits |
| --- | --- | --- |
| Delegated shared skill | Trusted workspaces using the same library, subject to local visibility | Ordinary patches and supporting file writes on the recorded OS platform |
| Workspace-only skill, including a newly learned skill | Original workspace and platform | Original workspace and platform |
| User or built-in skill | Existing read rules | None |

The first line of a `skill_view` document identifies the maintainer. If the
model cannot save a change, it explains what blocks it and can suggest a
specific revision. For example, `/learn mode review` enables saving when
learning is off. Attachments and built-ins are returned verbatim. Shared
files must contain only reusable instructions. Keep private project facts
and conversation excerpts out of those files. When the model corrects a
confirmed issue, it names the skill and summarizes its changes in the final
reply. If a skill is protected, the model should propose the change and
leave the installed skill in place without creating a replacement.

For older grants without a platform, Astra compares the original scope hash
with the current workspace and OS. A library at `<checkout>/.astra/skills`
can also prove a match using that Git root and the current OS. For a custom
library with no match, an operator can repeat `transfer_maintenance` on the
same version in the original workspace. Confirmation is logged and reversible.
A verified ordinary edit also records the platform. Reading alone changes
neither the grant nor the files.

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

In a trusted workspace with maintenance access to a shared skill,
`/learn history` and `/learn history <run-id>` include ordinary shared edits.
Only the workspace that wrote an edit can see its session and excerpts.
Other workspaces see the ID, time, status, action, skill and relative file.
Use `/learn undo <run-id>` to revert a single ordinary patch or file write.
If the current files or ownership record have changed, undo stops.

Moving a conversation preserves its full history. Skill edits can quote only
user messages and tool results verified for the current workspace and platform.
The session header stores fingerprints for up to three recent candidates.
Messages without provenance in older sessions and requests replayed on retry
or resume are skipped. Older whole-message fingerprints expire on upgrade,
so excerpts may be sparse until new messages arrive. Existing skill change
records remain unchanged.

The granting workspace retains transfers, manual and idle reviews, merges,
migrations and their undo records, including the reverse record for a shared
edit. Review snapshots exclude evidence from other workspaces. Usage,
visibility, idle review permissions and budgets stay local. A review in the
granting workspace does not count uses in another project.

If a batch independently revised A and B and B was edited again, specify A
to undo just its revision. Later changes to the target block the undo.
Linked revisions and merges must stay together. Use `/skills restore` to
return a hidden skill to the active catalog.

`/learn review [skill-name]` starts an ordinary conversation using the current
model and reasoning effort. The first turn reads eligible automatic skills and their
local sources, proposes concrete changes, and describes useful verification. It is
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
suggests user edits. The `suggest` mode leaves files unchanged. Idle review
never runs a skill.

To dismiss a false alarm the model calls `skill_manage` with action `resolve`,
the skill name, a verification note and the displayed `issue_id`. Only IDs
shown in this task qualify. The ID is optional for a single flag. Resolving
does not edit the skill. Old flags disappear after a version change. If a
frozen tool list lacks the action, refresh with `/guidance refresh --now`
while idle or use `/skills resolve <name> <id>` manually.

## Idle library maintenance (candidate build)

`/learn background auto` keeps the flags and lets the reviewer rewrite,
merge or archive model-maintained skills without individual confirmation.
The model can make mistakes and does not test procedures. Switch back to
`suggest` to stop maintenance while retaining flags. Changing modes or
revoking permission invalidates decisions in flight.

Check the model and destination with `/learn background`. Earlier external
grants cover flag evidence only. When paused for `egress_scope`, running
`/learn background allow <destination-id>` in `auto` also authorizes full
`SKILL.md` documents, names, descriptions, attachment presence and health
counts. Attachments, flag text, source excerpts and conversations stay local
during maintenance. A document requiring redaction is skipped in full.

After ten idle minutes, task feedback takes priority. Each scope gets at most
one maintenance request per day for up to four skills within the shared budget.
Only active, unpinned skills qualify. Valid flags on any file and edits to
`SKILL.md` within 24 hours defer review. With attachments, the reviewer can
only revise the body while preserving the description and references. The
entire batch must validate before saving. One identifiable error pauses only
that version. Ambiguous batch failures get priority as separate reviews.

Archived skills stay on disk and immediately stop serving ordinary reads.
The catalog updates in new conversations or after `/guidance refresh --now`
while idle. Changes appear in a UI notice and in `/learn history <run-id>`.

- `/learn undo <run-id>` restores content, provenance and visibility together.
  Append a skill name only for an independent rewrite. Later edits block undo.
- `/skills restore <name>` restores visibility alone. Use undo for a full merge.
- Undoing a background change or restoring a background archive pauses the
  affected skills. Resume with `/learn background resume <name>`. Undoing a
  foreground save does not pause maintenance.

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
