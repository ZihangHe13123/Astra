# Memory Wiki: checking and recovering skipped updates

Use this guide when the merge history contains skipped operations and the related digests are already marked `merged`. Run each slash command in an Astra conversation that uses the original data directory. Previews, progress checks and backups send no model requests. Recovery uses the authorized merge model and can incur charges.

## Why skipped updates can remain when nothing is pending

A digest's status says whether its batch of input was processed. Each page operation has its own write result. Older versions also recorded a batch that contained skipped operations as `done`. The current version recomputes results from the operation history and keeps the old log, the original digests and the source IDs. The ordinary `/memory wiki run` still handles routine upkeep.

Every update or retire operation needs the page's **current integer version** from the page directory. Only the program increases a version, after a successful update. If the model writes version `3` as the string `"3"` while the page ID, the snapshot ID and the current version all match, Astra corrects the format locally and saves a model request.

A missing field or a version that does not match is still checked as before. When confirmation is needed, the background run sends at most one extra request. It contains only the type, page ID, current version and snapshot ID of the operations to confirm. The reply must match those fields exactly and cannot change the text of the original operation. Every page, evidence, project, length and write check still applies. Other verified operations in the same batch are kept. A page that has changed in the meantime is never overwritten with older text.

## Order of steps after an update

1. Before updating, quit every Astra instance and background process that uses the same memory database, and keep an offline copy of the original data directory. After updating, start with the same installation's sessions, session archive and memory database so that old and new programs never write to the database at the same time. Recovery needs only the updated program. It does not rebuild indexes or regenerate digests.
2. Check the models, authorization, today's usage and history of both stages. If there is no `recover` command, check which backend version is running. Do not reset the Wiki, delete pages or rerun every session to clear skipped updates.

```text
/memory wiki status
/memory wiki history 30
/memory wiki recover backup
/memory wiki recover --dry-run
```

3. Note the full path of the backup file, the page count before recovery, the skipped counts and the budget. The backup uses SQLite's online backup and runs `quick_check`. It contains the whole memory database. Keep it in a protected location on the same machine. It does not include the separate session files or the session archive.
4. Read the preview. If the history, the session archive or the workspace ownership clearly does not match, check the data directory first. Start recovery only when the cost and the data scope are acceptable.

```text
/memory wiki recover
/memory wiki recover status
```

5. Note the recovery ID in the output. The background run picks the job up at the next idle moment, so keep Astra open. While it shows `queued` or `running`, only check progress. The authorization and evidence checks run before and after the first request, before a correction and at commit.
6. Check the result once the job has finished or paused. The last two commands below use p9 as an example. Spot-check other affected pages the same way.

```text
/memory wiki recover status
/memory wiki recover --dry-run
/memory wiki status
/memory wiki history 50
/memory wiki pages
/memory wiki show p9
```

### Checking the result

- Start with the **unique historical IDs**. Recoverable, already covered, no replay needed and unrecoverable should add up to that total. Do not add the number of historical occurrences to the unique count. The same fact can be supported by several pieces of evidence. If the preview shows fewer recoverable items than you expect, check the reasons. Do not replay covered, withdrawn or forgotten content to make the numbers match.
- Recovery reuses the saved digests only, so a recovery job sends no digest requests. The ordinary background upkeep keeps its own progress. Recovery groups IDs by target page and workspace, at most 40 IDs per group. The actual number of requests depends on duplicates, corrections, limits and source changes.
- Recovery only adds sourced history lines with their original dates to the original active page. The title, summary, current state, open items and existing citations stay. Recovery alone does not change the page count. Look at the new batch and the affected pages: the old entries are still there, the added entries carry citations, and recent conclusions have not been replaced by older information.
- A recovered ID still counts in the historical failure record. For acceptance, look at the current recoverable count, the pending retries and the category totals. Unless something has changed since, a new preview should not list a recovered item again. If `retry` remains, check its reason first.

## Pausing, retrying and costs

```text
/memory wiki recover status
/memory wiki recover resume
```

`paused` means an interruption, an authorization change or a limit stopped further writes. `retry` means some items are unfinished. Fix the cause before resuming. Resuming processes only the unfinished part, and groups that were committed are not sent again. If the network drops or the process exits, the model may already have charged for a request. Content without a durable write receipt needs an explicit resume. The system never repeats a paid request on its own.

By default there are at most 40 merge requests per day, shared with ordinary merges. Once the limit is reached you can resume the next day. If you accept paying for **at most 5** extra requests today, choose the command below that matches the current stage. Any integer from 1 to 40 works. The extension applies only on the authorization day of this run. A retry needs it again, and ordinary merges and the next day's limit keep their usual values. The preview estimates cost from the locally configured prices, the estimated input and 32,000 output tokens per request. It does not include extra corrections or later resumes. Without a price it shows unknown. The provider's billing is authoritative.

```text
/memory wiki recover --extra-requests 5
/memory wiki recover resume --extra-requests 5
```

| Status or reason | Meaning and what to do |
| --- | --- |
| `done`, `partial` | Everything passed, or only part was written. The history lists the skipped operations and their new citations. |
| `recoverable`, `rejected`, `failed` | A failure with citations to check, a rejection that left no recoverable citation, or a whole request that failed. The live preview is authoritative. |
| `version_missing`, `version_type`, `version_value` | The model left out the version, used the wrong type or gave the wrong value. Older `version` records have no original reply. |
| `concurrent_change`, `stale_snapshot`, `page_deleted` | The page changed, the snapshot or version chain is no longer valid, or the target page was deleted or is no longer valid. Check the latest page first. |
| `ready`, `covered`, `recovered` | Still recoverable, already covered by another write, or written by a recovery job. |
| `duplicate`, `obsolete`, `expired` | The same evidence already exists or the model confirmed it means the same, the content is out of date, or it appears only in an older version. Old conclusions are not rewritten to fill in IDs. |
| `source_missing`, `source_changed`, `withdrawn`, `forgotten` | No valid source, the evidence changed, it was withdrawn, or it was forgotten. Source checks are never bypassed. |
| `sensitive`, `cross_project`, `no_target` | Sensitive information, a workspace mismatch, or no verifiable existing target. No replacement page is created automatically. |
| `page_full`, `omitted` | Over 4,000 characters, or the model did not handle the item. Check the page space or the model output before resuming. |
| `merge_daily_limit`, `usage_budget` | The merge request limit or the ordinary usage budget was reached. A one-time extra authorization affects only the number of merges. |
| `authorization_changed`, `consent_revoked` | The selected model, destination or authorization changed. Check the settings of both stages before deciding whether to resume. |
| `interrupted`, `transport_error` | The job was interrupted or the outcome of a request is unknown. Check the recovery progress before deciding whether to retry. |

If you decide to permanently ignore a piece of evidence that is waiting for a retry, use `/memory wiki recover ignore c41`, with the actual ID in place of c41. The command keeps the digest and the pages, records `ignored`, and later recoveries skip it.

## Rolling back and handling problems

Prefer rolling back by recovery ID, and do not use a merge batch number as a recovery ID. The example below uses recovery ID 1 from `recover status`. Make sure the job has stopped first.

```text
/memory wiki recover rollback 1
/memory wiki recover status
/memory wiki pages
```

A rollback restores the job's writes and citations in reverse order within one transaction. If a page has since been changed again, forgotten or deleted, the whole rollback is cancelled and later changes are not overwritten. After a successful rollback the corresponding evidence is recorded as withdrawn. The original digests are not reset, and charges already incurred cannot be undone.

Use the database backup only when you need to restore the whole memory database and accept losing every other memory change made after the backup. First quit every Astra process completely. Save the current database together with its `-wal`, `-shm` and `-journal` files of the same name, and move them all out of the original location. Copy the verified backup to the original database path under the original file name. Never mix a backup with an old WAL. After restarting, check `/memory wiki status`, `/memory wiki pages` and `/memory wiki history 30`. The backup may also contain content that was later forgotten, so do not re-enable background upkeep until you have finished checking.
