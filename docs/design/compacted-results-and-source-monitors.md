# Compacted tool results and scheduled source checks

## Rereading a result

After a committed conversation compaction the summary names an index for
`session_search(record_id=…)`. Each entry identifies the tool and call and has
its own paged reference. The journal of the active branch owns the index.
Already journaled messages supply their original canonical text. A result
compacted before its first save travels with the index in the same journal
write. A registry spill receipt can identify the complete original output.
Private, next-request-only results are excluded. Inspecting or preparing an
idle summary has no archival effect.

Use the index's `earlier_index` for a prior compaction and `next_record_id`
for the next page. Append `:N` to a base result ID to start at character N.
If a verified spill has been moved or changed, the response can still point
to its original bounded journal preview. An older session with only a textual
spill path can recover its journaled text. A persistent worker with
`session_search` reads its own checkpoint journal.

## Checking a source on a schedule

A scheduled check may specify a public HTTP(S) URL and an optional JSON
Pointer. For example, `--monitor-url https://api.github.com/repos/ORG/REPO/releases/latest --monitor-pointer /tag_name`
compares release tags. JSON objects are compared independently of key order.
Other text is compared with CRLF normalized to LF. The fetch accepts up to
256 KiB and same-origin redirects. The first observation and each change go
to the model with bounded evidence. An unchanged source records a quiet
occurrence with zero model usage. The existing notification policy applies
after a model response. A failed fetch, missing field, interrupted check or
incomplete model answer leaves the last successful baseline available for
the next run. Changing the source, selector or check prompt starts a new
baseline.
