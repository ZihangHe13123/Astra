# Tool execution and filesystem access

[Home](../README.md) · [Documentation](README.md) · [简体中文](zh-CN/execution.md)

Configure where tools run, which files they can access and how execution is approved.

## Subagents

`delegate_task` starts subagents, one or a batch (`tasks`). Each has a name in its
conversation, given with `name` or generated (`explorer-1`, `worker-2`), and
stays for the whole conversation: after its report it waits idle, holding no
memory or slot, and `delegate_send(to=<name>, message=...)` gives it more work,
which it does from its saved conversation, so its earlier requests start the next
one unchanged. A message to a working subagent reaches it before its next step.
One whose last step's outcome is unknown, such as an interrupted write, is not
picked up by a message; `recover=true` brings it back read-only. `delegate_cancel`
stops its current work and `close=true` ends it for the conversation;
`delegate_list` shows them all and `delegate_wait` waits for a report or message (given
`subagents`, for those subagents' reports only, while a message from any subagent still comes
through; other reports stay for normal delivery). A subagent can be closed after a backend restart
too, by name, without being run again.
Later turns of the session reach the subagents earlier turns started.

A subagent writes to its parent with `delegate_send(to="parent")`; that arrives
in the parent's conversation between its steps and wakes a parent waiting for
it. Subagents given the same `group` may also write to each other by name; one
without a group writes only to its parent, and a subagent reads messages only
while it works. A worker with `isolation=worktree` keeps its checkout under
`.astra/delegate-worktrees/<id>` when it has local files or its commit is unique
to that checkout. A clean checkout can be reclaimed once a local branch or tag
contains its commit. The desktop subagent card records the directory, branch
(or detached HEAD), commit, and recovery ref when present. To reopen a saved
commit in a new directory, run `git worktree add --detach <new-directory> <recovery-ref>`
from the repository. The recovery ref preserves committed files. Local edits remain
in the retained directory.

Subagents have no turn limit. A run ends when its model answers without a tool
call, when it is stopped, or when its time limit passes (`timeout`, 1,800
seconds by default, 14,400 at most, per assignment, counted while it holds a
slot). Sixteen run at once (`ASTRA_DELEGATE_CONCURRENCY`). A subagent's history
is compacted like the main agent's. In a Work session the parent does not wait
for them at the end of its turn; see
[When background work finishes](session-lifecycle.md#when-background-work-finishes).

Agent Teams of earlier versions (`team`, `team_spawn`, `team_send`, `team_wait`,
`team_inbox`, `team_task`, `team_restart`) and `delegate_poll` were merged into
these tools. A conversation whose tool list has them still runs them; new
conversations are not offered them.

Worker `lifecycle` records identify the completion reason, actual limits, last idle
entry/deadline, active and idle monotonic seconds, and wall elapsed seconds.
`observed_at` identifies the diagnostic snapshot; active/idle snapshots are saved
at transitions. Host sleep can advance wall time without advancing monotonic time.
After a crash, `recovered_at` is the detection time and timings remain the last
durable observation, not an invented time of death. Reasons survive process-log
pruning. A subagent without a saved conversation starts again from a bounded
checkpoint of its transcript (`delegate_send` with `recover=true`).

## Shell results and full output

Host `execute_shell` uses Bash with `pipefail`, including WSL. A command such as
`pytest | tail -n 30` retains pytest's failing pipeline status. An explicit
`set +o pipefail` restores last-command pipeline semantics when needed. This does
not enable `errexit` or change Docker and persistent Minimal Bash shell options.

On Windows, `environment=auto` runs Linux-style commands (`ls`, `grep`, `/tmp/...`)
in WSL Bash and everything else in `cmd.exe`. On a computer without a WSL
distribution every command runs in `cmd.exe`, and the tool description tells the
model so; `environment=wsl` is then refused with a reason. Astra reads the
installed distributions from the current user's registration once at startup, so
restart it after installing one. A name in `AGENT_WSL_DISTRO` counts
only when that distribution is installed, and Docker Desktop's own distributions do
not count.

Process receipts contain `output_reader` with a callable `process_read` (or
`delegate_read`) argument object. Truncated foreground output also retains a
process handle. Use it to page the full output without adding artifact directories
to the file tool's allowed roots.

A foreground run that is stopped at the sandbox time limit returns what it wrote
before the stop, marked as a partial result, together with how to rerun it past
the limit. A run stopped at the limit, by `process_cancel` or by stopping the
turn is stopped together with the processes it started (its process group on
macOS and Linux, its process tree on Windows). A process that moved to its own
session is not reached, and a timeout result says when one still holds the run's
output. A Minimal `bash` command that exceeds its limit returns what it printed;
the shell is reset, as it is when a `bash` call is cancelled, and the next result
says so. A failure whose text is longer than the inline limit (a failing test
run, for example) is shortened to its start and end, and the full text is saved
with its path in the result.

[Minimal Bash environment](#minimal-bash-environment) · [Host filesystem access](#host-filesystem-access) · [Tool policy and tracing](#tool-policy-and-tracing)

## Minimal Bash environment

Minimal Mode's `bash` tool keeps one persistent interactive shell, so working
directory and exported variables survive between calls. On Windows that shell
runs as WSL Bash and needs an installed distribution; on macOS/Linux it runs as
native Bash and reports the neutral `posix` environment.

Each command has a 300-second timeout by default. `ASTRA_PERSISTENT_BASH_TIMEOUT`
is the preferred cross-platform override and takes precedence.
`ASTRA_WSL_PERSISTENT_TIMEOUT` is the legacy fallback, consulted only when the
preferred variable is unset; despite its name, it remains accepted for backward
compatibility on both WSL and native hosts.

## Host filesystem access

### Native workspace boundaries

`/sandbox native` uses Seatbelt on macOS and bubblewrap on Linux or WSL2. Within
the Native sandbox, other Git-registered checkouts of the selected repository
are hidden when they fall inside a writable root. A linked checkout opened as
its own workspace stays writable and its shared Git metadata stays read-only.

On macOS, `/sandbox status` shows which developer commands Native can find,
which appear only on the host PATH, and which it cannot find. This checks
paths without launching the tools. Run `/sandbox native` after replacing a
tool to refresh the check. The sandbox looks for Node, npm, npx, pnpm, uv
and uvx in standard installation directories, including `~/.local/bin`,
`/usr/local/bin` and selected Node versions on PATH under nvm, fnm or Volta.
It imports eligible executables and the npm or pnpm package they need as
read-only. Arbitrary shims, installations writable by other users and
tools inside protected locations do not get extra read access.

Programs still use a temporary home and a restricted environment. An
installed command can need a dependency or a network connection that is
unavailable in Native.

On macOS, programs can use Python process pools. Tools such as `tsx` can
listen on and connect to Unix sockets in their own temporary directory.
Commands with network proxy access can connect only to the proxy socket.
When the Command Line Tools SDK is installed, Astra sets `SDKROOT` for C,
C++ and Swift. Each run starts with an empty compiler cache, so Swift builds
can take longer.

Astra keeps credentials loaded from `.env` out of the environment inherited by
sandbox supervisors and other child processes. An [MCP server](integrations.md#mcp)
must declare each credential it needs. With the sandbox off, local commands
still receive the full environment, including these credentials.

On macOS, sandboxed programs can inspect the startup arguments and environment
of other programs running as the same user. Keep secrets out of command lines
and shell exports. Restart any long-running workers started before the update.

#### Git in Native

The built-in status, log, diff, show and branch tools run inside Native.
Shell commands also keep Git metadata read-only. Built-in Git writes
such as staging and committing request one host execution per call. This
can run repository hooks and use the network. Check the repository and
command on the card. Only a human can approve this transition, including
in Auto and YOLO or with `AGENT_ALLOW_GIT_WRITE=1`. The next call stays in
Native. A failed or declined call never retries automatically on the host.

Approved commands use your global Git identity for the workspace. Git still
applies overrides from the repository you commit to. Global aliases, credential
helpers, hooks and signing settings stay out of the temporary configuration.

#### Giving one command access to a directory

Describe which input or output directory outside the workspace the task needs.
The tool supplies the existing directory's absolute physical path in one
`directory_access` object on each Shell or Python call that needs it, for
example `{"path":"/path/to/input data","mode":"read"}`. Mode `write` allows
reading and writing. The selected directory tree is visible to that process
and its children. Network restrictions, private paths and Git protection
still apply. File tool permissions remain separate. The persistent Bash
session and `unsandboxed` calls do not accept this option.

Manual and YOLO ask before extending the visible directories. Auto can review
a read-only request inferred from the task. For read-write access, name the
exact absolute directory in your latest message. The reviewer considers the
whole program and can approve only one call. An existing grant can cover a request for the same directory with
equal or narrower access. A human can choose once, the current task when
available, or the current conversation. To remember a directory for this
project across sessions, enter the corresponding command yourself.

| Command | Effect |
| --- | --- |
| `/sandbox allow read "/path/to/input data"` | Save read access for this project. |
| `/sandbox allow write "/path/to/output"` | Save read and write access for this project. |
| `/sandbox grants` | List saved project directories, including expired entries. |
| `/sandbox revoke "/path/to/output"` | Remove the saved directory and its task or session permissions in the current runtime. |

Grant access using the physical directory path. For revocation, you can also
use a symlink to that directory. An exact grant path takes precedence even
if it has since been deleted or replaced by a link. For a broken link, use
the saved path from `/sandbox grants`.

Replacing the workspace or directory invalidates the grant. Revocation also
invalidates pending requests for that path in this runtime. Stop running
processes separately if needed.

#### Installing locked dependencies offline

Select `/sandbox native` in a new conversation. Ask Astra to preview
`ui-core/package-lock.json` with `native_dependencies`, then ask to install
the reviewed selection or use the cache only. Tool search lists this under
`dependencies`. Ordinary Shell commands retain their network restrictions.

| Action | Result |
| --- | --- |
| `plan` (default) | Check the lock and private project cache. Report missing packages, destination and plan digest without downloading or installing. |
| `install` | Request one approval for missing downloads. The host fetches only those files and verifies hashes. Native installs offline. |
| `offline` | Require a complete, verified project cache. Missing or damaged entries stop the operation. |

Set `lockfile` to a workspace-relative path. Review the lockfile first.
Hashes verify that bytes match the lock. They cannot establish whether the
code is trustworthy.

- **npm** uses `package-lock.json` version 2 or 3 and the adjacent
  `package.json`. If a project or linked package is missing its manifest,
  `dependency_manifest_missing` identifies the workspace-relative file to restore.
  Registry packages need exact versions, canonical npm
  tarball URLs and SHA-512. Local package links must stay in the visible
  workspace. Native populates a temporary npm cache and runs
  `npm ci --offline`, which replaces an existing `node_modules`.
  Lifecycle scripts are disabled unless explicitly requested with
  `allow_scripts=true` and approved for this run.
- **Python** uses the default runtime dependency graph of a single-project
  `uv.lock`. The installer selects SHA-256 pinned PyPI wheels compatible
  with Native Python and uses uv offline in the project's `.venv`. Native
  needs Python and uv. An existing virtual environment must match the
  interpreter version. On WSL2 the distro's system Python also needs
  packaging or pip's bundled packaging to identify compatible wheels.

Downloading, replacing an existing installation or enabling lifecycle
scripts requires a fresh human decision, including in Auto and YOLO.
One card covers the reviewed plan. Cache entries are private to a workspace,
project directory identity and source. Native receives only read-only copies
of the selected packages. The limits are 128 MiB per file and 2,048 files
or 512 MiB per operation.

Only official HTTPS artifact URLs are accepted. Private indexes, Git
dependencies, source builds and extra network downloads by lifecycle scripts
are unsupported. Check the destination after an installation failure.
There is no automatic retry or host installation fallback.

#### Local previews and development APIs

In a new conversation select `/sandbox native`. Ask Astra to build your
Vite project in Native and preview `dist` for ten minutes, keeping the
link open after the reply. Tool search groups `native_preview` and
`native_local_http` under `local_dev`.

**Previewing a built site.** Point `native_preview` at a static directory
containing `index.html`. For Vite or React, run the project's build first.
After a one-time human decision Astra serves the approved snapshot on a
temporary port on `127.0.0.1`. Page scripts run in the viewing browser.
Preview trusted builds and keep the random access link private.

| Action | Effect |
| --- | --- |
| Start | Use `action=start` with a workspace-relative `directory`. The default is 600 seconds, capped at 1,800. |
| Task | The default `lifetime=task` closes when the current task finishes. Use it for checks during the same turn. |
| Session | Specify `lifetime=session` to keep the link after a successful reply. Expiration, session end or a backend switch closes it. Cancellation revokes new previews for the interrupted turn. |
| Inspect or stop | Use `/sandbox previews` for the current branch's IDs, links and remaining time. `/sandbox stop-preview <id>` closes a link immediately. The tool also offers `list` and `stop`. |

Static assets include HTML, CSS, JavaScript, common images and fonts.
Hidden directories, node_modules, links, source maps and ordinary JSON
configuration files are excluded. The limits are 4,096 entries, 16 MiB
per file and 64 MiB per snapshot. Rebuild and start a new preview after
edits. Vite hot module replacement is outside this feature.

**Connecting a frontend.** Optionally include a single `api_url` such as
`http://127.0.0.1:3000/api/items` when starting the preview. The page
can request `fetch('/api/items')` to read JSON. Only GET on that exact path
is permitted, up to 120 requests per preview. No query, browser cookie or
client header is forwarded. A replaced service requires a new approval.

**Making one request.** Ask Astra to use `native_local_http` with an
explicit HTTP URL and port. The target must be an identifiable, separate
IPv4 loopback listener. `localhost` maps to `127.0.0.1`. Wildcard listeners,
management ports, external domains, LAN hosts, custom authorization headers
and redirects are refused. Responses are limited to 1 MiB of text or JSON.
POST, PUT and PATCH accept a JSON object up to 16 KiB.

Auto may review one GET or HEAD without a query or body if the user
explicitly supplied the full URL in the latest message. Queries and POST,
PUT, PATCH or DELETE require a human decision. YOLO cannot silently
approve a new local connection. Native Shell and Python retain their
network isolation. Check the service before retrying an interrupted write.

#### Making one public API request

Select `/sandbox native` in a new conversation. Ask Astra to use
`native_public_http` to read `https://api.example.org/v1/items`, replacing
the example with your public endpoint. Tool search lists it under `public_api`.
The host sends one request. Shell, Python and their children remain offline.

| Request | Approval |
| --- | --- |
| Exact URL in the latest user message, GET or HEAD on port 443 without a query or body | Eligible for a single Auto review, subject to private data checks and installation rules. |
| Port 8443, a query string, POST, PUT, PATCH or DELETE | The user reviews the method, URL and any data to be sent. |

Manual and YOLO require user approval. Each decision applies to one call.
DNS resolution starts only after approval. Ending the session or switching
the sandbox or approval tier invalidates pending requests.

- Use HTTPS and a lowercase ASCII public domain on port 443 or 8443.
  URLs may contain up to 512 characters, a plain path and a simple query.
  IP literals, percent encoding, credentials, custom headers and redirects
  are rejected. Every DNS answer must be public. The host pins the selected
  address and verifies the original domain's TLS certificate.
- Only POST, PUT and PATCH can carry a JSON object, up to 1,024 bytes.
  Check the outgoing data yourself. Common credential checks cannot identify
  all private information in a path, query or body.
- The result contains the status, media type and up to 1 MiB of uncompressed
  text or JSON, marked as external content. If a write was sent but its outcome
  is unknown, check the remote state before deciding whether to retry.

#### Granting a foreground program access to one HTTPS origin

Start a new conversation in `/sandbox native`. Existing conversations keep their
original tool definitions. On `execute_shell` or `execute_python`, set
`network_access` to `{"origin":"https://api.example.org"}`, substituting a
trusted public origin. Use a lowercase ASCII domain on port 443 or 8443.
Omit `foreground_yield_ms` or set it to 0. The call stays in the foreground.
Background jobs, directory grants, host execution, persistent Bash and delegated
workspaces cannot use this option.

**Review the program first.** The program and its children can send readable
workspace data in paths or queries. Manual, Auto and YOLO require a human
grant for the run, task (if available) or session. Task and session grants
last up to 30 minutes. Each call must explicitly request the same origin.
Subdomains and other ports require independent grants. Command restrictions
still apply. Nothing is added to permanent rules.

| Command | Effect |
| --- | --- |
| `/sandbox network` | List active grants for this workspace and conversation branch, with scope and remaining seconds. |
| `/sandbox revoke-network https://api.example.org` | Revoke pending and active grants for this origin. New requests stop even in a running program. Data already sent cannot be recalled. |

Append the desired path to `ASTRA_PROXY_URL`, keeping any existing path.
`ASTRA_PROXY_ORIGIN` names the approved upstream. On macOS the client must
connect through `ASTRA_PROXY_SOCKET`. On Linux and WSL2 the listener exists
only on loopback inside the invocation's own network namespace.

```sh
# macOS
curl -fsS --unix-socket "$ASTRA_PROXY_SOCKET" "$ASTRA_PROXY_URL/v1/items"
# Linux and WSL2
curl -fsS "$ASTRA_PROXY_URL/v1/items"
```

```python
import http.client, os, socket
from urllib.parse import urlsplit

url = urlsplit(os.environ["ASTRA_PROXY_URL"] + "/v1/items")
client = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
if path := os.getenv("ASTRA_PROXY_SOCKET"):
    client.sock = socket.socket(socket.AF_UNIX)
    client.sock.settimeout(10)
    client.sock.connect(path)
client.request("GET", url.path)
print(client.getresponse().read().decode())
client.close()
```

```js
const http = require("node:http")
http.get(process.env.ASTRA_PROXY_URL + "/v1/items",
  { socketPath: process.env.ASTRA_PROXY_SOCKET }, res => res.pipe(process.stdout))
```

The proxy allows up to 32 GET or HEAD requests per run, with up to 1 MiB of
uncompressed text or JSON per response. The host checks DNS, TLS, grants
and private data on each request. It fixes the destination and discards client
headers. Redirects, credentials, CONNECT, general HTTPS_PROXY tunneling and
direct outbound TCP remain unavailable. Use `native_public_http` for separately
approved writes. The channel closes at exit. Never share or store its temporary
URL or socket path.

#### Hiding historical directories

To hide historical artifacts, add `native_sandbox.hidden_paths_by_workspace`
to the installation's `settings.json`. Use the workspace's absolute physical
path as the key and relative paths to existing directories within it.

```json
{
  "native_sandbox": {
    "hidden_paths_by_workspace": {
      "/path/to/project": ["output/archive", "output/old-fixtures"]
    }
  }
}
```

The mask also applies in a subdirectory whenever it exposes that part of the
workspace. Every configured archive must be reachable through real directories.
Native rejects writable roots inside a hidden directory. Sibling output
directories stay available for normal builds and test reports.

The inventory checks visible entries for nested Git metadata, protected paths
and hard links. It stops after 500,000 entries and reports the largest groups
visited so far. An invalid nested Git entry is reported with its path.

Native shares the inventory across approval and launch for the same invocation.
It checks directory identities and installation settings before dispatch, and
rebuilds the inventory if directory entries changed during preparation or
approval. `/sandbox status` shows the last verification and its time. To
request a fresh platform check immediately, run `/sandbox native`.

### Isolated coding tasks

From the project directory, `astra sandbox start` starts a separate strict task. Pass the current working files you authorize it to read. Copy the returned transaction ID into the following commands in place of `ID`. The source launcher also accepts these commands as `python /path/to/astra.py sandbox ...`.

```sh
astra sandbox start --image astra-sandbox:agent-system-dev src/example.py tests/test_example.py
astra sandbox ask ID "Update the selected example and run its tests"
astra sandbox call ID execute_shell '{"command":"python -m pytest -q -p no:cacheprovider"}'
astra sandbox review ID
astra sandbox discard ID
astra sandbox purge ID
```

`ask` runs a fresh Astra model turn with the configured provider and the selected task copy. Each turn shares the task's files. `call`, `review`, `status`, `list`, `discard` and `purge` run without a model. The dedicated registry exposes `read_file`, literal `search_files`, `write_file`, exact-match `edit_file`, `execute_python` and foreground POSIX `execute_shell`. The chat command `/sandbox strict` displays these entry instructions and the current chat backend. Regular chat requests continue to use the backend shown by `/sandbox status`.

Use a local Docker Unix socket and a trusted, preinstalled Linux Python image with GNU timeout. The default is `python:3.12-slim`. The development image adds pytest. Strict tasks pin the local image ID, run non-root with networking disabled and give each foreground call a fresh container attached to the task's private tmpfs. The workspace is limited to 32 MiB and 1,024 inodes. The worker has 256 MiB memory, one CPU, 64 PIDs, 16 MiB scratch space and 64 KiB retained per output stream. If the controller disappears, an independent deadline in the worker ends its processes. The command deadline defaults to 30 seconds and can be set at start with `--timeout` (1–120 seconds). Each task accepts up to 128 calls. A missing engine, image or required mount option stops the operation.

Select up to 256 individual ordinary files, at most 1 MiB per file and 8 MiB total. The input is the current file content, including selected uncommitted or untracked files. Admission rejects links, special files, hidden paths and recognized credential filenames. Review the contents of explicitly selected files before using a remote model. Directory inputs, native Windows source admission, background jobs, host sidecars, browser, MCP, delegates and Git metadata are outside this profile. Source admission currently requires POSIX no-follow directory handles.

The host pins the local Docker socket and daemon identity for each new task and checks the actual container profile. Admission verifies the effective memory, swap, CPU and PID controls in the trusted holder. A missing or unverifiable required control stops startup. An oversized tool input is rejected before dispatch so earlier edits in the copy can still be reviewed.

Review freezes the candidate and releases the Docker resources. The report covers regular-file paths, contents and permission bits. Text previews have a shared size budget; large and binary files have size and digest summaries. Empty directories and directory metadata are outside the file manifest. A default task or a task created before writeback support has discard-only authority. Discard deletes baseline and candidate bytes and keeps host receipts, bounded command output and any task conversation for inspection. Host control lives under `ASTRA_HOME/sandbox-transactions`, or in the per-user Astra data directory if the checkout would otherwise contain it.

`purge ID` removes a discarded task's full host directory, including receipts, command output and conversations. For an applied task, use `purge ID --include-originals` only after deciding that you no longer need the saved originals for rollback. Busy tasks and tasks in other states require discard or reconciliation before purge. If recursive removal fails after the directory is renamed, the command exits with an error and reports the remaining path.

After interruption run `astra sandbox list` from the same project, then `status ID` and `discard ID`. A lost controller or restarted workspace holder produces an uncertain outcome. Repeating a call with an existing receipt cannot replay it. A reviewed task is immutable and repeated discard is safe. The design and the measured baseline are recorded in the [transaction design](design/sandbox-transactions.md) and internal evaluation baseline (unpublished).

### Approving a source writeback

Enable writeback when opening a new task. List each new destination with `--new` while the path is absent. Existing inputs and declared outputs must have ordinary names under existing directories. The following example freezes three candidate changes and authorizes the two paths named in the plan. Substitute the actual transaction ID and approval digest.

~~~sh
astra sandbox start --allow-writeback --new note.txt calc.py keep.txt
astra sandbox ask ID "Update the calculator, its note and keep.txt"
astra sandbox review ID
astra sandbox plan ID calc.py note.txt
astra sandbox apply ID APPROVAL_DIGEST
~~~

The host prints the selected changes and takes an explicit response from the controlling terminal. File hashes, modes, transaction, source, policy and the selected operations are bound together. A fresh plan supersedes its predecessor. A refusal revokes the displayed plan. A binary or truncated change first returns a bounded summary. Repeat the plan with --full to inspect its exact frozen bytes in base64 and obtain an approval digest. The terminal confirmation repeats the selected hashes and modes. These commands are available to the operator outside the model's tool registry.

Writeback requires macOS or Linux with verified exclusive rename support and private recovery storage on the same filesystem as every destination. The operator must own the ordinary single-link files. The controller also checks source-side ignore rules, parent identities, existing file identities, bytes and modes. A destination that appeared after admission is a conflict. Newly created files in directories with file-inheritable ACLs or Linux mandatory-access labels require manual handling. Existing files retain their group and supported access metadata. macOS special file flags and capability-bearing Linux replacements are unsupported. Filesystem-specific storage policies such as compression and CoW have not been qualified.

A replacement moves the original to a private recovery slot and briefly leaves the source name vacant. Each move refuses an occupied destination. The batch can be partially visible to other processes. An editor that holds an old writable descriptor can still write to the retained original inode. The receipt identifies its recovery slot. Processes with independent host-account or terminal control are trusted; the terminal challenge protects the strict task boundary.

Keep the source tree in place during writeback. A directory handle pins its object, while checking its present ancestry is a separate operation. Both the source and its parents must be under trusted ownership and access controls. On Linux the recovery directory and every destination must share a mount ID. New recovery journals also require a filesystem reporting file creation times and supporting the checked file metadata. An uncertain or mixed result retains evidence for inspection.

After a lost connection or a stopped controller, inspect the transaction from the same project.

~~~sh
astra sandbox status ID
astra sandbox reconcile ID
astra sandbox restore-missing ID APPROVAL_DIGEST
~~~

Reconciliation observes each path and its recovery slots. An unresolved or mixed result from `reconcile` or `restore-missing` has CLI exit code 3. `restore-missing` takes fresh terminal confirmation and can return a verified reserved original only to a still-empty path. A newer editor file is preserved. Inspect mixed results before starting any new work. Repeat application of a completed approval returns its historical receipt. Discard never reverts an applied change. Completed and unresolved journals retain their original files in the private recovery directory printed by the CLI.

### Ordinary chat execution

Use `/sandbox status` to check where Python and shell commands run. Select
`/sandbox native` for macOS Seatbelt or bubblewrap on Linux or Windows via WSL2, `/sandbox on` for Docker or `/sandbox off`
for guarded host execution. The saved choice in `.astra/settings.json` takes
precedence over `SANDBOX_DOCKER` at startup. Without a saved choice,
`SANDBOX_DOCKER=native` selects Native. Automatic mode never selects it.

#### Native on macOS, Linux and Windows

Open a project and run `/sandbox native`. Astra checks the workspace and tests
isolation before running your code. A failed switch leaves the previous choice
in effect. A saved Native choice that cannot be verified blocks execution
and leaves chat available. Check `/sandbox status` before continuing.

- On macOS, Astra probes Seatbelt with `/usr/bin/sandbox-exec` and verifies
  the launchd job owner. Network access, including loopback, is blocked.
- On Linux, use a regular account with user namespaces enabled, a kernel with
  pidfd support, `libseccomp.so.2` and a system-owned `/usr/bin/bwrap` with
  `--bind-fd`, `--ro-bind-fd` and `--disable-userns` support. On Debian, the
  packages are `bubblewrap` and `libseccomp2`. Each invocation gets its own
  loopback interface. Processes in that invocation can talk to each other,
  with no access to host listeners or external networks.
  If Ubuntu denies loopback setup during the probe, check with your administrator
  whether the distribution's `bwrap-userns-restrict` AppArmor profile is enabled.
  You can also select Docker with `/sandbox on`.
- On Windows, start Astra from Windows and select a dedicated WSL2 distribution.
  Use the Linux prerequisites above plus Bash, Git, util-linux, `/usr/bin/python3`
  and `wslpath`. The default Linux user must be unprivileged. Disable Windows
  executable interop in this distribution with `enabled=false` under `[interop]`
  in `/etc/wsl.conf`, then restart that distribution after saving any work.
  This also affects other programs in that distribution. Astra does not change
  WSL settings. It checks the running kernel and tests the interop boundary.
- Use `wsl --list --verbose` to check the name and version. Set `native_wsl_distro`
  in Astra's `settings.json` to choose a distribution for Native only. Otherwise
  Astra uses `AGENT_WSL_DISTRO`, then the WSL default. Open a local drive project
  or a `\\wsl.localhost\Distro\…` project in that distribution. Check the Linux
  path with `/sandbox status`. Use Linux paths in Python and Bash. Shell accepts
  `auto` or `wsl`. Both run in that distribution. WSL1, Windows commands and
  cross-distribution project paths are rejected.
- Python and shell programs use the project directly. Writes to ordinary
  project files persist immediately. The child gets a temporary home, a temporary
  cache and a limited tool search path.
- Use a project directory outside Astra's private state. The home directory,
  the personal workspace inside `ASTRA_HOME`, and system directories cannot
  serve as Native projects. Existing Astra state, the project `.env`, Git metadata
  and instruction files have additional restrictions. Keep unrelated secrets
  outside the project. This mode does not hide all project files.
- The execution timeout also applies to background jobs. Output and supervisor
  records use a private directory outside the project. A job retains its
  execution mode across later switches. Stopping it also stops its descendants.
- Use `execute_python` or `execute_shell`. Persistent Bash, Minimal mode,
  `run_code` and detached worktree delegates require a different selection.
  File tools, browser tools and other integrations keep their own policies.

#### Docker and automatic selection

With Docker selected, chat remains available during a Docker outage. Code execution
fails without switching to the host. After Docker recovers, submit a new request.
Failed calls are never replayed automatically by the sandbox.

Without a saved choice, set `SANDBOX_DOCKER=true` for Docker or `false` for the
host. In the default `auto` mode, interactive clients use the host on Windows.
On macOS and Linux they try Docker first and may select the host if the probe
fails. The [API](integrations.md#optional-openai-compatible-api) requires Docker
in automatic mode on all platforms.

Host execution keeps the local timeout, output limit and dangerous-command checks. The
`read_file`, `search_files`, `write_file`, and `edit_file` tools instead use an
explicit host-filesystem policy, so approved Windows drives and WSL UNC paths
can be accessed without exposing them to arbitrary sandboxed commands.

Within a task, Auto can reuse a reviewer's approval for the same external
file and tool (`read_file` or `stat_file`), or the same directory, search
tool and file filter (`search_files` or `search_text`). You can change pages
or search terms. Each call reads current data. Sensitive targets, approvals
with risk tags and searches with `include_ignored` enabled stay separate.
Changing the instructions, target or review policy requires a fresh review.

If a timeout, API error or invalid response interrupts a local read review,
an interactive chat can offer a one-time decision even in no-card mode.
This also applies to Native read-only directory requests. Check the entire
program before approving. Explicit refusals and unattended tasks stay blocked.

The current workspace is always read-write. Copy
`config/filesystem.example.json` to `.astra/filesystem.json` and replace its
portable `shared-files` placeholder with the host path you intend to expose.
Add extra roots as `ro` or `rw`; external roots should normally stay read-only.
`AGENT_FILESYSTEM_CONFIG` can select a different policy file.

For a project mounted in Docker, Astra mounts the existing `.git` directory or
linked-worktree pointer at the project root read-only. This also applies to
delegated worktrees. Git commands that update the index or references cannot
run inside that container, even with approval. Astra reports the restriction
before launching a hard reset. Ordinary project files retain the workspace's
configured access. Explicit Git tools keep their own approval requirements.

The default Docker image is the small `python:3.12-slim` base image. For
Minimal `run_code` checks that need project dependencies or `pytest`, build the
shared development image and opt into it:

```powershell
.\scripts\build-sandbox-image.ps1
$env:ASTRA_DOCKER_IMAGE = "astra-sandbox:agent-system-dev"
```

On macOS/Linux, use the matching POSIX wrapper:

```bash
./scripts/build-sandbox-image.sh
export ASTRA_DOCKER_IMAGE=astra-sandbox:agent-system-dev
```

The development image mirrors the base dependencies and the `mcp`, `server`,
`tracing`, and `dev` extras from `pyproject.toml`. It also includes Git,
ripgrep, and curl. It exposes no Docker CLI, Node.js/npm commands, browsers, or
GUI tools; Pyright alone uses a private Node runtime supplied by its Python
package, and TUI checks remain host-side. Containing curl does not enable
networking: Astra still launches the sandbox with `--network none` by default.
A strict root `.dockerignore` sends only the sandbox Dockerfile and requirements
file to Docker, so project secrets, state, virtual environments, dependencies,
and unrelated source never enter the build context.

The same setting can be added to `.env`. Image building needs network access
once; containers still run with `--network none` unless the active sandbox is
explicitly configured otherwise. The project source remains mounted at
`/workspace`, so checks use the current working tree rather than a copy baked
into the image.

Windows example:

```json
{
  "roots": [
    {"path": "D:\\shared", "mode": "ro"},
    {"path": "\\\\wsl.localhost\\Ubuntu\\home\\user", "mode": "ro"}
  ]
}
```

macOS example:

```json
{
  "roots": [
    {"path": "/Users/your-name/shared-files", "mode": "ro"}
  ]
}
```

The same rule applies to `send_file_roots` in `.astra/channels.json`: use a
Windows path such as `D:\\allowed\\outputs`, or a macOS path such as
`/Users/your-name/allowed/outputs`. The committed channel example uses the
portable repository-relative `outputs` placeholder.

File tools need a separate grant for paths outside the configured roots and
for writes to a read-only root. Manual mode asks you. Auto mode sends the
request for review first. YOLO skips this grant process, so attempts without
the necessary access fail. Protected paths keep their own restrictions.

## Tool policy and tracing

`AGENT_TOOL_POLICY` accepts `permissive`, `safe`, or `locked`. In safe/locked
mode a denied tool can be approved for the current process with
`/permissions allow <tool-name>`.

Tool execution uses the following guards and controls:

- `TOOL_MAX_INLINE_CHARS=12000` is the inline size of a tool's text output. An
  output up to twice that size, and no longer than
  `TOOL_MAX_FRESH_RESULT_CHARS`, stays in the conversation whole. A longer one
  is written in full to `TOOL_RESULT_DIR` and kept in durable history as a
  bounded head/tail preview of the inline size; up to
  `TOOL_MAX_FRESH_RESULT_CHARS=100000` characters of it are shown in full to
  the immediately following model iteration, and later ones get the preview.
  That fallback rewrites an earlier message, and a provider reads everything
  after a rewritten message again at the uncached price; below twice the
  inline size the preview saves too little to pay for that. A tool with its
  own limit follows the same rule. Opaque base64/data-URL payloads are never
  inlined as text noise.
- Old tool results stay in a conversation in use as they were read: a model
  request carries each one whole, or as the preview the history keeps. Clearing
  one would rewrite an earlier message, and a provider with a prompt cache reads
  everything after the first message that changed again at the uncached price.
  Live, until 2026-11-13, clears made 44% of what DeepSeek Flash read uncached
  and nearly a third of what Claude Code did, about 21k tokens re-read for every
  2k a clear took off. A long conversation is made shorter by history compaction
  alone, a summary in place of its older part. When no summary can shorten a
  conversation over its threshold, the superseded runtime and memory snapshots,
  kept only so that the cached prefix stays the same, are retired as a last
  resort; the conversation itself is untouched. The first request of a turn
  compacts at the model's compaction line. A request inside a turn compacts
  there too when the summary would take off at least a quarter of the line, by
  the compressor's plan and without writing it; what a compaction takes off is
  no longer read in each later request. When it would take off less, the
  request waits until the conversation is a third past the line, within what
  the model's window takes with room for the answer, so a turn over a history
  that was summarized already does not rewrite it each time it reaches the line;
  the next turn compacts at the line. When a compaction leaves the turn past
  that third (a long request in a small window), the next one waits until the
  window is full instead of being repeated at each step, and the turn stops only
  when the window cannot take its next request. A request that comes after a
  provider with a known cache lifetime has let the conversation go (Claude Code:
  an hour) compacts at the line, which then costs nothing more. The summary is
  asked for by repeating the last request, so the model reads the conversation
  itself, from the cache. That request may pass the compaction line; it has to
  fit what the model's window takes with room for the answer. Otherwise the
  summary is written from a transcript, which holds at most 60,000 characters:
  long messages and tool results are cut, and the oldest are left out. That is
  also the way when the window is not known, when the provider has just refused
  the request as too long, and, for a conversation past the line, when the
  cache has gone or the model was changed since the last request, because
  repeating it would then be paid in full. Each compaction says in the
  conversation which of the two its summary was written from, and why when it
  was a transcript, or how much came from the cache if the
  provider said so; the backend's log line has
  the same after `method=summary`. The newest messages, about 20,000 estimated
  tokens in any language, stay word for word. When that part starts inside the
  current turn, its request stays too, and the one summary covers the turn's
  earlier work as well; written from a transcript, that work gets a second
  summary of its own. A subagent's
  conversation rebuilt to fit a smaller budget has nothing cached to keep: there
  completed read steps are dropped and old read results cleared first, oldest
  first, down to `TOOL_RESULT_PROMPT_BUDGET_CHARS=24000` characters, keeping the
  `TOOL_RESULT_KEEP_RECENT=5` most recent.
- Compaction preserves the latest user message verbatim, even a one-character
  reply. The model summarizes older turns and updates `User Constraints` for
  corrections, revocations and task scope. Legacy `Protected Context` entries
  are historical input. The runtime no longer selects preferences by keyword.
  When space permits, a short recap follows the retained messages. It quotes
  the current request and tool progress, then highlights constraints, decisions,
  critical context and remaining work. The latest user message takes precedence.
  The next compaction removes the old recap before building a new one.
- Idle compaction: a Claude Code conversation is summarized before its cache
  goes, so one the person comes back to after that starts shorter. Between
  turns the backend checks the desktop's conversation and each chat's. One
  whose last turn has finished and whose cache nobody has read for 54 minutes
  (`ASTRA_IDLE_COMPACT_AFTER_SECONDS=3240`) gets a checkpoint summary if the
  compressor's plan says it would take off at least
  `ASTRA_IDLE_COMPACT_MIN_GAIN=10000` tokens, its budget for the summary
  already taken off: the summary request reads the whole conversation and
  writes the summary, and is wasted if the person comes back within the hour.
  `ASTRA_IDLE_COMPACT_MIN_TOKENS`, when set, also asks for a last request of
  that size. The summary is asked for by repeating that last request,
  as history compaction does, so the CLI reads it from the cache; never from a
  transcript, which would be read whole. A model change since that request
  skips it. The summary is kept beside the history, which does not change, and
  that request keeps the cache another hour. The next turn uses the summary
  only if it starts an hour or more after the last request that read the cache,
  the summary request included, and the history still begins with what was
  summarized: the summary then replaces that part and the rest stays word for
  word. Otherwise the summary is dropped and the conversation goes on in full.
  One summary per pause. It is saved with the conversation, with when its
  request read the cache, so after a restart the next turn applies the same
  rules to it. A conversation is opened as it was written (a message of
  several text parts, such as a text with an attached image's name, keeps
  them), so after a restart its history and its next request are those the
  cache was written for. A restart before the conversation has been quiet for
  54 minutes writes none: the new process does not have the last request to
  repeat, and a repeat that missed the cache would cost more than the summary
  saves. A turn that starts while it is
  being written interrupts it, since the model client may have one request
  slot, and one that has not come back in ten minutes is given up. If the CLI
  could not take the request turn by turn with Astra's cache breakpoint, it is
  not sent at all. It is sent only if the model's window holds it with room
  for the answer, sized as the provider reported the last request plus what it
  adds; it may pass the compaction line. When no summary is written for one of
  these reasons, a warning in the backend's log says why. A summary that came
  back counts as a read of the cache when it was asked for. The backend's log
  says what became of each summary, after `idle compaction: summary`: `not
  written`, `cancelled` and why, or an id (saved with the summary, so it
  survives a restart) and `ready` with the conversation's session, then under
  the same id `used` (messages and tokens before and after) or `dropped` and
  why. A summary is ready once it is kept, even if the attempt is cut short
  while it is being saved. One dropped because the cache was still there says
  whether the summary request kept it (the last turn was an hour or more
  before) or the last turn did, so what the summaries cost can be weighed
  against what they saved.
  `ASTRA_IDLE_COMPACT_MIN_TOKENS=off` (or `0`) turns this off, and a summary
  written before is then dropped at its conversation's next turn. The text CLI
  and scheduled checks do not take part.
- `TOOL_FAILURE_THRESHOLD=3` opens a per-tool circuit after equivalent
  consecutive failures, then performs one final synthesis with tools disabled.
- `PROMPT_CACHE_STABLE_TOOLS=1` keeps one provider-visible tool manifest for
  the work session. Tool budgets and circuits remain enforced at execution
  time without deleting schemas between ReAct iterations.
- `ASTRA_TOOL_DISCLOSURE=deferred` (the default) sends a small core set (`CORE_TOOLS` in
  `agent/runtime/tools/disclosure.py`, plus a few per conversation kind) with
  `tool_search` and `call_tool`; `full` sends every default tool, as before.
  The other tools stay registered and run as before. `tool_search` lists them by
  family and returns full definitions as its result; `call_tool` then runs one
  under its own name, so approvals, repeat guards, events and the interface see
  that tool. Calling a tool whose definition was not handed over in this
  conversation does not run it; the result hands the definition over instead.
  The tool list never changes within a conversation (specs/tool-disclosure.md).
  Search accepts Chinese keywords such as 邮件, 日历 and 幻灯片. Exact names come
  first. Repeat a paged search with its returned offset to get more definitions.
  Channel file sending appears in messaging conversations. Deferred discovery offers
  wakeup reporting during a scheduled check. Full mode keeps the report tool for
  future wakeups in the same conversation.
  Exa image search and image loading are enabled together when Exa credentials
  are configured. The bundled dependency lookup is available in packaged installations.
- With `PROMPT_CACHE_STABLE_TOOLS=0`, `TOOL_PROGRESSIVE_EXPOSURE=1` restores
  the legacy list: each turn starts with the core tools and the model opens
  other groups with `activate_tool_group`. This reduces the first uncached prompt but causes more prefix-cache
  invalidations.
- `AGENT_TOOL_EXPOSE` and `AGENT_TOOL_HIDE` take comma-separated tool names.
  The first adds opt-in tools to the manifest: `conclave` (the `/conclave`
  command works without it), `notebook_execute`, `project_verifier_init`,
  `git_pull`, `git_reset`, `git_revert`, `extract_url` and `browser_extract`
  (`fetch_url` and `web_extract` read pages; the browser tools render them) and
  `search_status`. The second removes default tools.
  A tool named in both stays hidden. Hidden tools remain available to modes
  and workflows that list them explicitly.
- `skills_list(query=...)` searches active and dormant skills. In deferred
  mode, discover it with `tool_search(family="skills")`.
- `AGENT_MAX_REACT_ITERATIONS=50` sets a coarse total-turn safety ceiling. Set
  it to `0` for no fixed ceiling; repeated-call, failure-circuit, prompt-budget,
  and cancellation guards remain active.

Set `AGENT_TRACE_ENABLED=1` to emit OpenTelemetry spans. When the SDK and OTLP
exporter are installed, `OTEL_EXPORTER_OTLP_ENDPOINT` selects a Phoenix or other
OTLP-compatible collector.
