# Context Index on macOS and Windows

[Home](../README.md) · [Documentation](README.md) · [简体中文](zh-CN/context-index-platforms.md)

The shared code selects MLX on macOS and OpenAI-compatible llama.cpp embeddings
on Windows/Linux. An explicit `ASTRA_EMBEDDING_BACKEND` overrides detection.
macOS retains `mlx-community/Qwen3-Embedding-4B-mxfp8` and the legacy default
`.astra/context-vectors.db`. Install the `embedding` extra on either platform;
MLX is installed only on macOS, while numpy is available on both.

## macOS

Astra's native `embedding_worker.py` owns the MLX model. All local Astra clients
using the same runtime directory and model identity connect to that one worker;
opening another session does not load another copy of the 4B weights. The
worker uses only Astra code and the Python standard library for authenticated
loopback transport. It is not an external memory service or an installed daemon.
There is no extra package dependency.

When a vector file exists, startup and explicitly enabling recommendations
request background warmup, even after an idle shutdown. Explicit index
preparation can start the worker without a vector file. Clients check the
worker every 30 seconds. Health checks do not extend its lifetime. After
`ASTRA_EMBEDDING_IDLE_SECONDS` (default 900, minimum 60) without encoding,
the worker exits and releases the model. Queries never wait for model loading.
If a query arrives before the worker is ready, it uses text retrieval and
signals the client to restart the worker in the background if needed.

The private endpoint/token file defaults to `~/.astra/embedding-runtime`, with
an override in `ASTRA_EMBEDDING_RUNTIME_DIR`. Using different directories creates
separate workers. Diagnose the shared runtime with:

```console
python -m agent.runtime.context_index.embedding_runtime status
```

This reports the owning PID, readiness, busy state and MLX active/cache/peak
allocation bytes without starting a worker. `stop` requests shutdown
of that exact authenticated worker; active clients can restart it on their next
heartbeat, so first close/pause clients when intentionally stopping the model.
These commands also accept `--directory PATH` for an override.

The model retains roughly 4 GiB; sharing eliminates repeated model copies, not
the weights themselves. Single-text, 512-token encoding and immediate scratch
cache release bound routine work. MLX's 6 GiB memory setting is a scheduling
guideline, not a hard OS cap. See the [resource probe](native-memory-recommendation.md#model-memory-and-multiple-sessions)
for actual measured footprint and a reproducible check. Restart Astra sessions
after updating: an already running old backend still owns its original model.

## Windows

For native foreground activity collection, see [Windows activity recorder](windows-activity.md)
and use the separate `.\scripts\activity-control.bat` menu. The embedding menu below only
controls the model service; it does not toggle recording.

Double-click `.\scripts\embedding-control.bat` for a Start / Stop /
Status / Exit menu. Exiting the menu leaves the background service running.
From a terminal, `.\scripts\embedding-control.bat start`, `stop`, or `status` performs one
action without pausing. This is an optional Windows-only helper; nothing in the
macOS startup path calls it.

The default installation paths are `D:\llama-cpp\llama-server.exe` and
`D:\llama-cpp\models\Qwen3-Embedding-4B-Q4_K_M.gguf`. For a different installation,
invoke `scripts/start-embedding-windows.ps1` with `-Server`, `-Model`, and `-Port`
and use the same parameters with `-Action stop` or `-Action status`. Stop checks
the executable, model, embedding arguments, port, and process creation time;
it does not kill every llama.cpp process or an arbitrary port owner.

Download the official [Qwen3-Embedding-4B GGUF](https://huggingface.co/Qwen/Qwen3-Embedding-4B-GGUF).
The provided PowerShell launcher defaults to Q4_K_M and can be given other local
executable/model paths. Run `scripts/start-embedding-windows.ps1`; it launches
a hidden, loopback-only server on port 8088. It is not an installed startup task;
run it again after Windows restarts. Do not point the embedding endpoint at a
chat-only llama.cpp server. The required flags are `--embedding --pooling last`.
Multiple Astra sessions already share this server. They do not start the macOS
MLX worker; the service remains under the existing Windows helper's control.

Each service start generates a new key and disables the slots endpoint. Run the
printed command in the same PowerShell window you will use to launch Astra.
It loads `ASTRA_EMBEDDING_API_KEY` from a [Windows user-protected credential](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.utility/export-clixml?view=powershell-5.1).
Repeat this after restarting the service. The command contains no key. Use a
[llama-server build](https://github.com/ggml-org/llama.cpp/tree/master/tools/server) supporting `LLAMA_API_KEY` and `--no-slots`.

Set these values in the machine's untracked `.env`:

```dotenv
ASTRA_EMBEDDING_BACKEND=llamacpp
ASTRA_EMBEDDING_BASE_URL=http://127.0.0.1:8088/v1
ASTRA_EMBEDDING_MODEL=Qwen3-Embedding-4B-Q4_K_M
ASTRA_EMBEDDING_TIMEOUT=2
ASTRA_CONTEXT_INDEX_SESSION_MS=450
ASTRA_CONTEXT_INDEX_SOURCE_MS=700
```

The HTTP client reuses its connection, bypasses inherited proxy settings, validates
input order/vector shape, and degrades to lexical recommendations on failure.
For authenticated endpoints use `ASTRA_EMBEDDING_API_KEY`. The HTTP timeout is
independent of the broker's bounded wait; an unavailable embedding service must
not prevent normal conversation.

HTTP embeddings default to loopback addresses and `localhost`. For any other
destination Astra uses word matches and pauses vector indexing. The log explains
the block without printing the query or the address. To authorize a trusted
server, including one on your LAN, set `ASTRA_EMBEDDING_ALLOWED_EXTERNAL_URL`
to the exact value of `ASTRA_EMBEDDING_BASE_URL` in your installation's `.env`.
Include the scheme, port and base path. A trailing slash is optional.

This allows that server to receive the text of searches and automatic
recommendations, and content from memories, Wiki pages, conversation history
and any enabled activity indexing. Changing the server requires a new matching
value. Remove the authorization to return to local-only operation. Restart the
backend after editing `.env`.

## Data and enabling

`/context-index session` enables Astra local-record and conversation recommendations.
Text retrieval works without embeddings; an optional prepared semantic index
adds paraphrase candidates through the same native components on both platforms.
`/context-index all` also
enables activity recommendations. `/context-index status` reports the backend and
whether the activity archive/vector file exists; this is not a service health probe.
`/context-index why` shows the latest actual source result and timeout information,
including separate semantic results when those channels ran.
The native `context_inspect` tool provides current-turn counts, budgets,
per-entry retrieval channels and exact current handles on both platforms,
without loading a model or reading archives. The model chooses this tool through
normal tool use; it reads the current recommendation without changing or rerunning
retrieval. Its separate previous-turn summary contains metadata only;
neither it nor the four-entry recommendation limit changes the three-handle
`context_open` limit. See [injection inspection](native-memory-recommendation.md#inspecting-an-injection).

Session readers remain read-only. Native partial-match queries rank by shared
query-character coverage; session and native Activity reuse trigram posting
lists, session also a character-pair index for two-character Chinese words,
and both apply literal-target boundaries before limits. These paths use Python
and SQLite on both platforms with no added service; Session Recall builds the
pair table in its own archive on first use.
Selection uses the retrieval tier for the request. Completed text results
remain available when independent semantic tasks time out.
The budget overrides above are local tuning; the shared defaults remain 75ms
for sessions and 200ms for the broker on both platforms. Activity reserves part
of its 75ms read allowance for independent later channels, retaining completed
results on interruption. Inspection exposes separate archive/semantic errors
and allowlisted phase timings; a read deadline does not establish that the
embedding backend was unavailable. Short read deadlines and phase timings use
`perf_counter`, whose resolution avoids early expiry from the coarse Windows
Python 3.11 monotonic clock.

Activity history is separate data. Git sync does not copy macOS activity archives,
model weights, local settings, or vector indexes. Without an activity archive,
the activity source reports `absent`; it does not start desktop recording.
Import a compatible archive or configure `ASTRA_CONTEXT_INDEX_ACTIVITY_DB` before
enabling this source. To build embeddings from summaries:

```console
python -m agent.runtime.context_index.vector_indexer --activity-db PATH_TO_ACTIVITY_DB
```

Session and structured-memory vectors have their own Astra table in the same
model-scoped vector file. They do not require an Activity archive or desktop
recording. With the configured backend available, run the same command on
Windows (activated `.venv`) or macOS:

```console
python -m agent.runtime.context_index.semantic_indexer
```

The default cap is 128 changed entries per source, newest first. Rerun while
`pending` is nonzero, or set `--max-encode` up to 100,000 for a larger
explicit maintenance run.
`--sessions-db`, `--memory-db`, and `--vectors-db` override the canonical paths;
`--source session` or `--source memory` limits the scope. `--rebuild --max-encode
100000` re-encodes the whole indexed window: the 5,000 latest memory records and
up to the 100,000 latest session messages. Model identity changes require a
separate vector file. A different checkout/archive path is a separate scope,
so copying a vector file alone does not make its evidence usable elsewhere.

On startup, the background maintenance thread waits for warmup before its
first pass, without holding the writer lock or blocking queries. With a ready
backend it maintains up to 16 changed entries per source every 30 seconds.
A kernel lock permits one maintenance writer per vector file at a time.
It commits each entry separately.
Outside the lock, each process preloads session and memory snapshots with a
cooperative 2-second budget per source and checks for cancellation and changes
before caching them. The cache holds up to four snapshots. The interactive
read and broker budgets remain 75 ms and 200 ms respectively.

Writers track changes separately for activity, session and memory (including
Wiki). An activity update leaves warm session and memory snapshots usable.
Read-only queries on older files continue checking the database, WAL and
shared revision until a writer upgrades the relevant tables. This upgrade
does not require re-encoding. Restart Astra after first building the file. Set
`ASTRA_CONTEXT_INDEX_EMBEDDING=off` for text-only operation.

The indexer loads the project `.env`. HTTP model identities use separate default
vector filenames; stored metadata also rejects mismatched model identities even
if vector dimensions agree. Keep `ASTRA_EMBEDDING_MODEL` tied to the actual model
and quantization, and use a new identity/path when changing them. Existing MLX
indexes without metadata remain readable on MLX only. Explicit vector path
overrides must not point a GGUF backend at an old MLX index.

Restart Astra after editing `.env` so the process-wide backend and preferences
reload. macOS does not use the Windows PowerShell launcher or its local paths.

The recommendation pipeline itself is native Astra code on both platforms: no
external memory framework or memory server is required. Query-time retrieval
uses only an already warmed embedding instance and has bounded encoding
concurrency; it never loads a model as a side effect of a query. A cold or busy
backend uses the lexical path. See [native memory recommendation](native-memory-recommendation.md)
for shared budgets, explicit feedback, and regression commands.

## Explicit memory search

`memory(action="search")` defaults to hybrid recipe B. It combines lexical
and local vector matches using reciprocal-rank fusion (RRF) and a cosine
floor of 0.75. If strict lexical lookup finds nothing, R1 retries with a
minimum of one matching query term. The tool returns up to eight records after
checking their current versions, scope and validity.

| Setting | Default | Effect |
| --- | --- | --- |
| `ASTRA_MEMORY_SEARCH_MODE` | `hybrid` | Accepts lowercase `lexical` and `hybrid`. Unset or unrecognized values select hybrid. |
| `ASTRA_MEMORY_SEARCH_FUSION` | `rrf` | Selects rank fusion or `score` fusion. |
| `ASTRA_MEMORY_SEARCH_MIN_SIMILARITY` | 0.75 | Minimum cosine for vector hits. |
| `ASTRA_MEMORY_SEARCH_FUSION_ALPHA` | 0.7 | Cosine weight for score fusion. |
| `ASTRA_MEMORY_SEARCH_FUSION_THRESHOLD` | 0 | Minimum fused score in score mode. |
| `ASTRA_MEMORY_SEARCH_RELAXATION` | `r1` | `r2` is for comparison experiments only. It relaxes lexical search after an empty fusion. |

Set `ASTRA_MEMORY_SEARCH_MODE=lexical` to restore pre-M1.3 search results and
ordering. The final check still drops records that changed or expired before
the reply. Explicitly disabling embeddings with `ASTRA_CONTEXT_INDEX_EMBEDDING=off`
also selects lexical mode and its usual empty-result message. When embeddings
are enabled but the encoder or index is unavailable, including timeouts or read
errors, search uses lexical results and labels an empty result as words-only.

Active search and Context Index share two query-encoding slots per process.
Inside the encoder, a nonblocking lock admits one encoding at a time. When
requests reach that lock simultaneously, only one can use a query vector.
The other requests use word matches for that search.

Recipe B has development-set evidence only. Warm model-query reachable R@8
rose from 33.65% to 37.41% (+3.76 percentage points, paired 95% interval
+0.77 to +6.98). B passed all 11 guardrails. Score-fusion recipe C reached
48.87% overall and failed the `implicit_need` guardrail, where recall fell
from 5.21% to 0%.

The table gives end-to-end tool p95 in milliseconds with live single-query encoding
on the shared MLX Qwen3-Embedding-4B-mxfp8 worker and warm synthetic development archives.

| Records | Background | Lexical | Hybrid B | Increase |
| --- | --- | ---: | ---: | ---: |
| 500 | ordinary | 6.43 | 67.63 | +61.20 |
| 500 | near | 6.37 | 69.29 | +62.92 |
| 2,000 | ordinary | 12.73 | 71.44 | +58.71 |
| 2,000 | near | 12.42 | 72.17 | +59.75 |

All four model-query cells met the 100 ms limit.

## Explicit session search

`session_search` tries word search first. If a plain query returns no hits
or substring search had to accept individual terms, hybrid mode can also
search by meaning. Explicit FTS5 syntax and `sort` keep their original behaviour.

The substring search treats `_`, `%` and backslashes literally. When it falls
back to individual terms in hybrid mode, the tool can use the trigram index
to put matching identifiers such as `my_config` or `useEffect` first.
It fills remaining slots from the recent matches so corrections that omit
the name can still appear. Ordinary mixed-language words and unquoted
hyphenated words such as `follow-up` receive no special priority. Without
a usable index the original substring order is preserved.

For an any-term fallback, the tool skips query encoding once it has
three useful word hits, or fewer if the requested limit is lower. Only
the main snippets count. A snippet that matches only English stopwords
does not count. A single Chinese character can still be a useful match.
If a hybrid lookup runs after this fallback, its word search needs only
one term and filters English stopwords once, as whole tokens. Identifiers
such as `my_config` and `on-call` stay intact. The vector query is unchanged.

The tool keeps the word results if no vector match survives verification,
the best verified match is already visible in full, or the ranked list
adds no new hits. Otherwise, ranked results can replace earlier word hits,
including the only word hit in a small archive.

Ranked results include `matching: "closest"` and a `matching_note`.
For partial vector coverage, the note gives the coverage start date.

For plain queries in hybrid mode, omit `window` to share overlapping
excerpts by message ID. When a match moves into a nearby window, it
keeps its own timestamp and any snippet needed to show the matching text.
The tool can use the remaining space for another match or a longer
excerpt. A lone match can show four neighbours
on either side instead of three when the result limit allows it.
For long messages in closest matches, the tool can move the excerpt to
show more distinct query terms within the same budget. Ties favour the
earlier passage. An explicit `window` keeps fixed excerpts per match.

`context_open` gives the matched message and any corrections priority
over nearby messages. Overlapping session excerpts in one call share
neighbours. The per-turn limit stays at two calls and 2,000 tokens.

| Setting | Default | Effect |
| --- | --- | --- |
| `ASTRA_SESSION_SEARCH_MODE` | `hybrid` | Accepts lowercase `legacy` and `hybrid`. Unset or unrecognized values select hybrid. |
| `ASTRA_SESSION_SEARCH_MIN_SIMILARITY` | 0.60 | Minimum cosine similarity for a vector hit. |
| `ASTRA_SESSION_SEARCH_FUSION` | `rrf` | Combine ranks with reciprocal-rank fusion, or select `score` fusion. |
| `ASTRA_SESSION_SEARCH_FUSION_ALPHA` | 0.7 | Cosine weight in score fusion. |
| `ASTRA_SESSION_SEARCH_FUSION_THRESHOLD` | 0 | Minimum fused score in score fusion. |

Set `ASTRA_SESSION_SEARCH_MODE=legacy` to restore the original output byte
for byte. Without a ready encoder, the tool returns the original word-search
result. This includes disabled embeddings, a Windows installation without a
vector model, and a model that is still loading.

Conversation search, `memory(action="search")` and Context Index share two
query-encoding slots per process. The encoder itself handles one query at a
time. If a concurrent conversation search cannot get an encoding, it returns
the original word results, which may be empty.

Session vectors cover up to the latest 100,000 eligible messages. Older
messages can still match by words. For instructions on extending partial
coverage with `--max-encode`, see [Data and enabling](#data-and-enabling).

The following development results and timings cover the earlier policy
that ran hybrid search only on zero word hits. Warm model-query injected
reachable R@3 rose from 58.33% to 63.27%, a gain of 4.94 percentage points
(paired 95% interval +1.89 to +8.49). The 0.60 threshold passed all nine
guardrails. False injection rose 3.47 percentage points and the near-background
false-selection rate rose 4.78 points, both within their 5-point limits. At
0.55, false injection rose 18.75 points and exceeded the limit. The holdout
was not evaluated.

The table gives end-to-end tool p95 in milliseconds on warm synthetic
archives using the shared MLX Qwen3-Embedding-4B-mxfp8 worker. Each pair
uses the same model query in both modes. The table includes pairs whose
default call entered fallback retrieval. Queries relaxed to individual
terms can now also incur this cost, even when the tool keeps the word results.

| Archive scale | Background | Legacy | Default | Increase |
| --- | --- | ---: | ---: | ---: |
| 500 | ordinary | 1.12 | 60.73 | +59.61 |
| 500 | near | 0.95 | 60.62 | +59.67 |
| 2,000 | ordinary | 1.46 | 64.73 | +63.27 |
| 2,000 | near | 1.41 | 63.62 | +62.21 |

Across model queries and original questions, all eight fallback p95
increases were within the 300 ms limit.

## Retrieval defaults and rollback

These automatic Context Index settings apply to every embedding backend. Plans with `include_recent`
set use the time-anchored tier. This includes questions that name nothing but
their date, messages that only ask to go on, and queries about what just happened. Other
requests, a topic next to a date, and calls without a plan use the default tier.

| Tier | Session and record cosine floor | Fusion | α | Fusion threshold |
| --- | --- | --- | --- | --- |
| `time_anchored` | 0.75 | `rrf` | 0.7 | 0 |
| `default` | 0.60 | `score` | 0.8 | 0.55 |

Each explicit environment variable overrides its corresponding setting in
both tiers. The four variables are `ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY`,
`ASTRA_CONTEXT_INDEX_FUSION`, `ASTRA_CONTEXT_INDEX_FUSION_ALPHA`, and
`ASTRA_CONTEXT_INDEX_FUSION_THRESHOLD`. `/context-index why` reports the tier,
effective settings, override names, and fusion path used for the request.

Score fusion computes `fused = α·cos + (1 − α)·lexical coverage`. A candidate
without a stored vector uses its lexical coverage as the score. A request
without a query vector uses reciprocal-rank fusion (RRF). This covers cold
starts, encoding timeouts, backends that are still warming up, and
`ASTRA_CONTEXT_INDEX_EMBEDDING=off`.

The Activity vector channel admits summaries with cosine similarity of at
least 0.25. When the request uses score fusion, Activity candidates from every
channel participate, including recent activity. The selector drops candidates
whose fused score falls below the request's threshold, 0.55 in the default
tier. Activity quality evidence comes from the synthetic Activity regression
check.

The default tier's four values were selected on the development set and
confirmed on the holdout using the same configuration for every request.
Those runs used `mlx:mlx-community/Qwen3-Embedding-4B-mxfp8` (the value of
`embedding_identity()`) with 2,560-dimensional vectors. Evidence for the
request-level split is limited to development-set comparisons and the
synthetic Activity check. Validation for
llama.cpp GGUF, including the Windows default `Qwen3-Embedding-4B-Q4_K_M`,
and other embedding models is pending. Before using a different model or
running on Windows, run the [quality replay](native-memory-recommendation.md#quality-replay)
or apply the full B0+ rollback below.

### Restore rank fusion only

```dotenv
ASTRA_CONTEXT_INDEX_FUSION=rrf
```

Use this setting to diagnose fusion behavior. It selects rank fusion in both
tiers. The session and record cosine floor stays at 0.60 in `default` and
0.75 in `time_anchored`. The earlier A1-060 run applied RRF and a 0.60 floor
uniformly. It failed four guardrails in the warm development replay.

- ② False injection on refusal cases rose from 78.12% to 82.29%.
- ⑤ The category guardrail failed on `scope_isolation`, where false injection
  rose from 89.58% to 97.92%.
- ⑦ Mean injected tokens rose from 188.24 to 239.36.
- ⑨ Recall was 58.63% at archive size 500 and 51.75% at size 2,000, a gap of
  6.88 percentage points at the displayed precision.

### Restore the full B0+ configuration

Set all four values to restore the retrieval behavior from before M1.2. This
configuration matched B0+ row by row on the development set under the replay
comparison rules.

```dotenv
ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY=0.75
ASTRA_CONTEXT_INDEX_FUSION=rrf
ASTRA_CONTEXT_INDEX_FUSION_ALPHA=0.7
ASTRA_CONTEXT_INDEX_FUSION_THRESHOLD=0
```

Alpha and the fusion threshold affect score fusion only. The block records all
four settings for a complete rollback.

## Memory change notes

Context Index and `context_open` can show a later revision beside an old user message. The link on the
old version determines the wording, even if a different tool wrote the revision.

- Consolidation records its evidence as `archive:<message id>`.
- A foreground `memory` save or revision records `turn-archive:<message id>` for the user turn
  in which it was written. For example, an answer saved after searching history links to the question.
  The question alone does not establish the fact. Each archive gets a stable ID at initialization or
  upgrade. The memory version stores a fingerprint of this ID, the session, message number, timestamp
  and exact user text, without copying the text. Without a unique archived user message in the same
  database and session scope, or after ambiguous mid-turn input, the tool keeps its previous local
  reference. Readers verify the fingerprint again. Moving the archive preserves its identity. Replacing
  it, editing the message or missing a fingerprint on a legacy turn link suppresses the corresponding
  note. Existing records are left unchanged.

The reader verifies the user message, session and timestamp and follows the chain to one effective
replacement visible in the current workspace. Edits linked to the same message produce no note until
a later turn changes the memory. Repeated links to that replacement on one message produce one note.
Pinned, conflicted, forgotten or expired replacements are omitted. Only the revised memory changes
from the effective date shown. Earlier values and other facts retain their meaning.

`session_search` includes the date, replacement ID and summary in `later_memory` on matching or nearby
user messages. Only links to a writing turn add `"link": "saved_in_turn"`.

The stale-v1 evaluation distinguishes six ways a fact can change. Here S means a session message and
R means a structured memory record.

| Mechanism | Why the old message gets a note or stays as written |
| --- | --- |
| `SR>R` | The old message is the source of a record with an eligible replacement. The note points to that replacement. |
| `S>R` | The old value appears only in a message. The new record has no older record linking that message to the revision. |
| `S>S` | Both values appear only in messages. There is no record to follow. |
| `SR>S` | The old message has a record that is still active. Only a later message supplies the update. |
| `R>R` | A record was revised, but the old value has no archived message to annotate. |
| `expired` | The fact ended without a replacement value. |

Notes are enabled by default. Only lowercase `ASTRA_CONTEXT_INDEX_MEMORY_CHAINS=off` disables them.
The switch is read on each call. The **chain lookup** during a Context Index build reads the memory
database only when notes are enabled, the build has a memory database path, the session source is the
local archive reader, and the selection includes a session message. This lookup happens after ranking.
Builds and `context_open` allow 30 ms for it, and `session_search` allows 50 ms. On timeout, the
selected evidence is returned without the notes.

Notes and their explanation may add up to 280 characters and 140 estimated tokens per Context Index
block. If the replacement has its own row, the note gives its date and handle and omits the duplicate summary. To fit the allowance,
Astra shortens summaries first, then drops notes starting with the lowest-ranked row. Setting the
switch to `off` restores the earlier output, with the source-message index left in place. The
development rollback matched all 24,696 rows of the pre-feature stale-v1 replay.

### Evaluation

The paired difference below is the change in answer accuracy, in percentage points, on current-value
questions with a linked revision. Brackets give 95% confidence intervals.

| Synthetic dataset | Original scoring | Scoring only the final answer |
| --- | ---: | ---: |
| stale-v1 development | +34.03 [20.83, 47.92] | +35.07 [22.92, 47.92] |
| stale-v1-h2 holdout | +21.53 [11.81, 32.29] | +22.22 [12.50, 32.64] |

Under the original scoring rule, the changes for **past values / unchanged facts / correct abstention
after expiry** were −0.28 / 0.00 / 0.00 points on development and +0.14 / −0.14 / 0.00 on the
holdout. Scoring only the final answer gave −0.42 / 0.00 / 0.00 on development and
+0.14 / −0.14 / 0.00 on the holdout. Both scoring rules met the prespecified limits.
All data were synthetic and DeepSeek Flash supplied all
answers. End-to-end answer quality was measured for Context Index. Returning the notes in
`context_open` and `session_search` was checked by replay.

In the prior replay, selection and order matched with notes on and off, and removing the annotations
restored the original bytes. At 2,000 records with a warm cache, holdout build p95 increased by
2.29 ms, with zero chain timeouts.

With revision notes enabled by default, all 24,696 stale-v1 development rows matched the explicit-on
reference. With the switch set to `off`, all 24,696 matched the rollback reference. The 37,800 r2
development rows matched the explicit-on reference. These comparisons use the prescribed whole-cell
repeats for errors. On the first runs at scale 2,000, warm Context Index build p95 was 30.65 ms by
default and 31.09 ms with notes off. The default recorded zero chain timeouts in 392 builds.

The synthetic archive held 100,000 messages in 2,000 sessions. Each memory database contained the
base records below plus 200 revision chains. The table gives single-thread p95 for the complete
chain lookup, in milliseconds, over 300 calls per cell after 20 warmups. Six message IDs use the
30 ms Context Index budget; 21 IDs use the 50 ms session search budget.

| Base records | 6 IDs, indexed | 6 IDs, unindexed | 21 IDs, indexed | 21 IDs, unindexed |
| ---: | ---: | ---: | ---: | ---: |
| 1,000 | 0.67 | 0.81 | 0.87 | 0.95 |
| 10,000 | 0.70 | 1.61 | 0.87 | 1.77 |
| 50,000 | 0.73 | 5.74 | 0.97 | 5.99 |
| 200,000 | 0.83 | 21.79 | 1.82 | 22.54 |

All eight indexed single-thread cells met the 5 ms p95 limit. With four simultaneous readers at
200,000 base records, indexed p95 was 3.41 ms for 6 IDs and 6.00 ms for 21. Across both thread
counts, all 4,800 paired lookups returned identical notes with and without the index, and none
reached its deadline.
