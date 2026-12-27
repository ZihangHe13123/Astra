# Development, testing and maintenance

[Home](../README.md) · [Documentation](README.md) · [简体中文](zh-CN/development.md)

Run these commands from the source checkout. Keep individual test reports in ignored local storage.

Pytest isolates inherited Astra installation, workspace and model settings, so
launching it through an agent uses the same fixture configuration as a clean
shell. Tests can still set their own environment with `monkeypatch`. Explicit
live acceptance may opt into inherited settings with the
`allow_application_environment` marker; ordinary tests should use temporary state.

[Reproducible development and maintenance setup](#reproducible-development-and-maintenance-setup) · [Maintenance entry points](#maintenance-entry-points) · [Deterministic replay evaluations](#deterministic-replay-evaluations) · [Verify](#verify)

## Reproducible development and maintenance setup

`uv.lock` and the lockfiles in `ui-core`, `ui-tui` and `ui-gui` are committed. With Python 3.11+, Node
18+ and [uv](https://docs.astral.sh/uv/) installed, run from the repository root
on any supported platform:

```text
uv sync --locked --python 3.11 --extra dev --extra mcp --extra tracing --extra server --extra notebook --extra documents --extra voice --extra weixin
npm --prefix ui-core ci
npm --prefix ui-core run build
npm --prefix ui-tui ci
```

`.python-version` pins 3.11, so `uv sync` without `--python`, for example in a new
worktree, uses the same interpreter as CI. The development extra pins pytest, Ruff and Pyright. Add `--extra embedding`
when the local embedding backend is needed; model downloads and native helper
installation are separate. On an existing environment, `uv sync --inexact`
preserves additional installed packages. The shared `astra setup` command uses
`uv sync --locked --inexact`, records enabled extras and dependency freshness,
and runs these locked installation steps plus the interface build. Dependency
conflict checks still apply. The manual commands above remain useful for
development and release checks; use `astra setup` afterward to record the
verified environment.

For desktop development use Node.js 22.19+ and `astra setup --gui --extra dev`.
See [desktop checks](gui.md#development-checks) for the separate GUI acceptance suite.
The normal release gate builds and tests `ui-core` before the TUI; GUI checks remain optional.

The Python wheel contains the Agent, bundled model profiles and Session Recall.
The Ink and Electron UIs, repository-local skills and macOS native helper require the source
checkout and their respective setup steps.

## Compare committed Python revisions

Run the review command in a trusted Astra checkout with pytest installed.
The first example checks the current commit. The second applies the same
independent test file to two revisions.

```sh
.venv/bin/python -m agent.cli.review_tests --target HEAD tests/test_query_profiler.py
.venv/bin/python -m agent.cli.review_tests --repo . --base HEAD^ --target HEAD --extra-test scratch/test_review.py
```

The CLI reads local Git blobs without switching branches. Each run uses its own
temporary tree, home, temporary files and Astra state. Both revisions use the
target's `tests/` directory. Use `--test-root` only for a dedicated test directory.
Select files or pytest node IDs. Repeat `--extra-test` for additional files.
`--data` copies a JSON, JSONL, CSV or TXT file beside them. The default pytest
timeout is 180 seconds per revision. Change it with `--timeout`.

Read `status`, per-revision `exit_code` and `counts`, and `comparison.transitions`
in the JSON output. Exit 0 requires a passing target and a comparable baseline
if supplied. A baseline with reproduced failures can qualify. Exit 1 means the
target failed. Exit 2 covers errors or incomplete evidence, including skipped
target tests, missing selectors and mismatched collections. Test output is
bounded. Run a failing node directly for more detail.

Use authorized code in the existing sandbox. The CLI creates no new permission
boundary. It skips editable package hooks and third-party pytest plugin autoload,
and rejects Git symlinks and submodules. Follow the project's usual procedure
for tests requiring those features, live services, a writable checkout or Git history.

## Maintenance entry points

Windows wrappers remain supported alongside their POSIX counterparts:

| Operation | Windows | macOS/Linux |
| --- | --- | --- |
| Start Astra | `astra.bat` | `./astra.sh` |
| Migrate legacy state | `.\scripts\astra-migrate.bat` | `./scripts/astra-migrate.sh` |
| Run release gate | `scripts\phase_t_gate.cmd` | `./scripts/phase_t_gate.sh` |
| Build sandbox image | `scripts\build-sandbox-image.ps1` | `./scripts/build-sandbox-image.sh` |

Inside the TUI, `/maintenance preview 30` lists expired generated artifacts;
`/maintenance apply 30` removes eligible files and performs passive SQLite WAL
checkpoints. `/maintenance checkpoint` only checkpoints configured databases.
Nested temporary files are considered only inside explicitly configured
generated artifact directories. Root-level `.astra/*.tmp` files retain the
24-hour stale-file policy. Sessions, memory, skills, tasks and checkpoints are
excluded, including misleading `.tmp` names. Symlinks are not followed; files
changed since planning are skipped. Windows additionally verifies file content,
because its creation timestamp does not detect all rewrites. SQLite migration,
backup and checkpoint connections are closed before replacing or removing files.
This is artifact maintenance, not deletion of conversation or activity history.

## Deterministic replay evaluations

Persona and context invariants can be checked without starting a model server:

```powershell
python -m agent.evals.replay
python -m agent.evals.replay --category context-compression
python -m agent.evals.replay --case legacy-work-session-migrates --json
```

Editable JSONL cases live in `evals/persona_invariants.jsonl`. Every run writes
the replayed session artifacts and a structured `report.json` below
`.astra/evals/runs/`. An editable install also exposes the same runner as
`agent-lab-eval`.

## Verify

Install the locked development environment described above first. The release gate runs
Ruff, Pyright, all TUI tests, TUI typecheck/build and the Python suite. Ruff uses
an explicit correctness-focused rule set in `pyproject.toml`; formatting rules
are not a release requirement. Optional acceptance gates are separate:

```text
uv run --locked --extra dev --extra mcp --extra tracing --extra server --extra notebook --extra documents --extra voice --extra weixin python scripts/phase_t_gate.py --wheel-smoke
```

During development, run focused checks locally. Before the final cloud run,
complete the local macOS acceptance gate:

```bash
./scripts/phase_t_gate.sh --keep-going --wheel-smoke --native --context-index-performance
```

This includes the Swift suite and the production-sized lexical Context Index
latency/coverage fixture. The latter disables embedding, isolates the vector
database path, runs separately from ordinary tests and retains its original
thresholds.
`--provider-smoke` explicitly enables real model requests. A green automated
gate does not establish live desktop action effects, Appshot capture permission,
or acceptance against a real provider; those still need targeted manual checks.
For final cross-platform acceptance, run the checks at the final commit on
Ubuntu, macOS and Windows. You can collect results from matching local machines
or start one manual run from **Actions → Maintenance → Run workflow**. Record
the commit, operating system, commands and results for each platform; report
unavailable platforms as not run. If a check fails, fix and verify it locally
before rerunning. The manual Maintenance workflow checks the normal gate and
wheel smoke on all three platforms, with native/performance acceptance on macOS.
Each platform runs five jobs at once: one runs every check except the Python
tests (`--skip-python-tests`), and four each run a part of the Python suite
(`--python-part K/4`). A part takes whole test files, dealt out in path order,
and runs them in one process in sequence, so together the parts run every
collected test once.

The separate [Launcher compatibility workflow](../.github/workflows/launcher.yml)
runs automatically when its listed launcher files change in a push or pull
request, and also supports **Run workflow**. It exercises source discovery,
native command forwarding, real Git updates, process exclusion and recovery on
all three platforms. A passing local macOS run does not establish Windows CMD,
PowerShell or Linux acceptance; verify the target commit's completed jobs.

Check the event and repository conditions of each job. In the private
development repository, the [desktop workflow](../.github/workflows/desktop.yml)
allows a manual **Run workflow** on macOS and Windows while automatic desktop
runs are disabled. A skipped or blocked job provides no test result. Record
local acceptance separately and list any untested platforms as pending.

The Maintenance gate uses `--keep-going` to collect
independent check failures in one run and still exits unsuccessfully if any
check fails; local invocations stop at the first failure by default. Native
macOS/POSIX permission tests require those host capabilities; portable rejection
and protocol checks still run on Windows. The sandbox image tests require a
Linux Docker engine. Appshot integration separates Swift dependency/build time
from the bounded end-to-end test run.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check agent tests scripts
.\.venv\Scripts\python.exe -m pyright agent scripts/phase_t_provider_smoke.py
npm --prefix ui-tui run build
```

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check agent tests scripts
.venv/bin/python -m pyright agent scripts/phase_t_provider_smoke.py
npm --prefix ui-tui run build
```
