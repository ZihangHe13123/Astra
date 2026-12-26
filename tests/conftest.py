"""pytest configuration — robust tmp_path on Windows.

On Windows, ``os.scandir`` on the basetemp (``pytest-of-<user>``) can
intermittently fail with ``PermissionError: [WinError 5]`` when a filter
driver (anti-virus, search indexer, etc.) temporarily holds the directory.
pytest's own retry loop does **not** include a delay, so all 10 attempts
can fail immediately.

This conftest monkey-patches ``_pytest.pathlib.find_prefixed`` to retry
with an increasing delay, giving transient locks time to clear.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

_COLLECTION_DIR = pytest.StashKey[str]()


@pytest.fixture(autouse=True)
def _environment_ends_with_the_test():
    # Entry points called in-process (the jobs commands, the desktop pages) load the checkout's .env into
    # os.environ and take the proxy variables out. Later tests must not run with one person's settings.
    from agent.runtime import process_env

    before = dict(os.environ)
    private = process_env._kept_credentials.copy()
    yield
    for name in os.environ.keys() | before.keys():
        if name == "PYTEST_CURRENT_TEST":  # pytest's own, different in each phase
            continue
        if name not in before:
            os.environ.pop(name, None)
        elif os.environ.get(name) != before[name] or name in process_env._kept_credentials or name in private:
            # os.unsetenv leaves os.environ unchanged, so even an equal value may need restoring.
            os.environ[name] = before[name]
            if name in private:
                os.unsetenv(name)
    process_env._kept_credentials.clear()
    process_env._kept_credentials.update(private)


@pytest.fixture(autouse=True)
def _isolate_application_environment(request, monkeypatch, _environment_ends_with_the_test):
    # A test launched by Astra inherits its installation, workspace and provider
    # overrides. Each test must be able to choose those independently. Keep
    # explicit acceptance flags and credentials available to opt-in live tests.
    if request.node.get_closest_marker("allow_application_environment") is not None:
        return
    keep = set()
    if request.node.get_closest_marker("allow_real_session_recall_db") is not None:
        keep.update({"ASTRA_SESSION_RECALL_DB", "ASTRA_CONTEXT_INDEX_SESSIONS_DB"})
    for name in tuple(os.environ):
        if name.startswith(("ASTRA_", "AGENT_", "LLM_", "SANDBOX_")) and not (
            name.endswith(("_API_KEY", "_LIVE_TEST")) or "_E2E" in name
            or name.startswith("ASTRA_RUN_")
            or name in keep | {"ASTRA_LIVE_TESTS", "ASTRA_PROVIDER_SMOKE"}
        ):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _wsl_distribution(monkeypatch):
    # Windows runners have WSL without a distribution, and other systems fake Windows. Tests of WSL
    # routing need one either way. A test of a computer without WSL replaces this with an empty tuple.
    from agent.sandbox import wsl

    installed = wsl.registered_distributions() or ("Ubuntu",)
    monkeypatch.setattr(wsl, "registered_distributions", lambda: installed)


@pytest.fixture(autouse=True)
def _isolate_provider_connections(tmp_path, monkeypatch, _isolate_application_environment):
    monkeypatch.setenv("AGENT_CONNECTIONS_DIR", str(tmp_path / "connections"))
    monkeypatch.setenv("AGENT_MODEL_CACHE_DIR", str(tmp_path / "model-cache"))


@pytest.fixture(autouse=True)
def _isolate_local_personas(tmp_path, monkeypatch, _isolate_application_environment):
    monkeypatch.setenv("ASTRA_PERSONA_FILE", str(tmp_path / "persona.local.json"))
    monkeypatch.setenv("ASTRA_LOCAL_MODE_FILE", str(tmp_path / "missing-local-mode.py"))


@pytest.fixture(autouse=True)
def _full_tool_disclosure(request, monkeypatch, _isolate_application_environment):
    # Fixtures script models that call tools by name, as when every tool was sent. Deferred disclosure,
    # the product default, has its own tests (test_tool_disclosure.py, the deferred schema digests);
    # a test that wants it sets ASTRA_TOOL_DISCLOSURE itself.
    if request.node.get_closest_marker("allow_application_environment") is not None:
        return
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "full")


@pytest.fixture(autouse=True)
def _isolate_filesystem_policy(request, tmp_path, monkeypatch, _isolate_application_environment):
    # The default policy is the installation's. A source checkout must not give
    # tests, or the backends they start, the developer's real host roots.
    if request.node.get_closest_marker("allow_application_environment") is not None:
        return
    monkeypatch.setenv("AGENT_FILESYSTEM_CONFIG", str(tmp_path / "installation-filesystem.json"))


@pytest.fixture(autouse=True)
def _isolate_learning_archive(tmp_path, monkeypatch, _isolate_application_environment):
    # Local history is now exposed by session_search too. Tests and their child
    # processes must never read or create the user's real learning archive.
    monkeypatch.setenv("AGENT_LEARNING_PATH", str(tmp_path / "learning.db"))


@pytest.fixture(autouse=True)
def _isolate_peer_mailbox(tmp_path, monkeypatch, _isolate_application_environment):
    # A test backend would otherwise list itself in the user's real directory of
    # open Astra sessions, where the user's own sessions could message it.
    monkeypatch.setenv("ASTRA_PEER_DB", str(tmp_path / "peers.db"))


@pytest.fixture(autouse=True)
def _isolate_session_recall_db(request, tmp_path, monkeypatch, _isolate_application_environment):
    if request.node.get_closest_marker("allow_real_session_recall_db") is not None:
        return
    monkeypatch.setenv(
        "ASTRA_SESSION_RECALL_DB",
        str(tmp_path / "session-recall.db"),
    )
    monkeypatch.setenv(
        "ASTRA_CONTEXT_INDEX_SESSIONS_DB",
        str(tmp_path / "session-recall.db"),
    )


@pytest.fixture(autouse=True)
def _isolate_runtime_state(request, tmp_path, tmp_path_factory, monkeypatch, _isolate_application_environment):
    # Without ASTRA_HOME a source checkout keeps its private state (browser.db, usage, jobs) in
    # <checkout>/.astra, and a backend logs to <checkout>/.logs. An agent whose sandbox names no
    # workdir uses the current directory as its workspace: turn-change snapshots, process logs, image
    # tiles and handoffs land there. The directory is apart from tmp_path, which tests lay out themselves.
    if request.node.get_closest_marker("allow_application_environment") is not None:
        return
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "astra-home"))
    monkeypatch.setenv("AGENT_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))


@pytest.fixture(autouse=True)
def _release_computer_session_descriptors(monkeypatch):
    # A ComputerSessionManager keeps its cache root, cleanup lock, session directory and lease open as
    # raw descriptors until close() proves its helper stopped. Garbage collection never closes raw
    # descriptors, and tests leave managers open, poisoned or mid-failure on purpose: a full run held
    # over 3,000 of them, past select()'s FD_SETSIZE, before the later tests ran. Production keeps at
    # most one current and one retired manager per runtime and closes them through its own teardown.
    from agent.runtime.computer_backend import ComputerSessionManager

    created: list[ComputerSessionManager] = []
    initialize = ComputerSessionManager.__init__

    def tracked(self, *args, **kwargs):
        initialize(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(ComputerSessionManager, "__init__", tracked)
    yield
    for manager in created:
        manager._close_session_fd()
        manager._close_cache_fd()


@pytest.fixture
def without_astra_home(monkeypatch):
    """For tests of a checkout's own layout, <root>/.astra, which ASTRA_HOME replaces."""
    monkeypatch.delenv("ASTRA_HOME", raising=False)


def _patch_win32_scandir_retry() -> None:
    if sys.platform != "win32":
        return

    from _pytest import pathlib as _pl  # type: ignore[attr-defined]

    _original = _pl.find_prefixed

    def _robust_find_prefixed(
        root: Path, prefix: str
    ) -> Iterator[os.DirEntry[str]]:
        max_retries = 6
        for attempt in range(max_retries):
            try:
                yield from _original(root, prefix)
                return
            except PermissionError:
                if attempt == max_retries - 1:
                    raise
                time.sleep(0.15 * (attempt + 1))

    _pl.find_prefixed = _robust_find_prefixed


def pytest_configure(config: pytest.Config) -> None:
    # Keep test-only registration out of the launcher's dependency fingerprint.
    config.addinivalue_line(
        "markers",
        "allow_application_environment: opt-in live acceptance using inherited application settings",
    )
    # Isolate import-time prompt construction too, before test modules import
    # AgentContext. Per-test fixtures below can then supply synthetic overrides.
    persona_state = tempfile.TemporaryDirectory(prefix="astra-test-persona-")
    config.add_cleanup(persona_state.cleanup)
    patch = pytest.MonkeyPatch()
    patch.setenv("ASTRA_PERSONA_FILE", os.path.join(persona_state.name, "persona.local.json"))
    patch.setenv("ASTRA_LOCAL_MODE_FILE", os.path.join(persona_state.name, "missing-local-mode.py"))
    config.add_cleanup(patch.undo)
    _patch_win32_scandir_retry()
    # Collected modules import agent code that acts before any fixture runs: agent.cli.backend opens
    # its log file under AGENT_LOG_DIR or ./.logs, and the delegate tools create ./.astra/processes.
    scratch = tempfile.mkdtemp(prefix="astra-pytest-")
    config.stash[_COLLECTION_DIR] = scratch
    os.environ["AGENT_LOG_DIR"] = os.path.join(scratch, "logs")
    config.add_cleanup(lambda: shutil.rmtree(scratch, ignore_errors=True))


@pytest.hookimpl(wrapper=True)
def pytest_collection(session: pytest.Session):
    previous = os.getcwd()
    os.chdir(session.config.stash[_COLLECTION_DIR])
    try:
        return (yield)
    finally:
        os.chdir(previous)


@pytest.fixture(scope="session")
def warm_native_chrome(request):
    """Pay a fresh Windows runner's first headless Chrome start once, with room for it.

    On new Windows CI machines the first launches printed nothing for a whole
    25-30 s production budget, sometimes for a minute or two, while later
    launches were quick. Tests that start native Chrome check behaviour within
    that budget once Chrome has started; this start is reported.
    """
    import asyncio

    from agent.runtime.cdp_backend import CdpBrowserBackend, find_chrome

    if sys.platform != "win32" or not find_chrome():
        return
    started = time.perf_counter()
    result = asyncio.run(CdpBrowserBackend(find_chrome(), timeout=180).extract("data:text/html,<p>warm-up</p>"))
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(f"headless Chrome first start: {time.perf_counter() - started:.1f}s ({result[:60]!r})")


@pytest.fixture
def context_index_rollback(monkeypatch):
    """Use the former defaults in tests of rank fusion or the old vector floor."""
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY", "0.75")
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_FUSION", "rrf")
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_FUSION_ALPHA", "0.7")
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_FUSION_THRESHOLD", "0")


@pytest.fixture
def unhurried_context_readers(monkeypatch):
    """Default Context Index read budgets for tests of what a read returns, not how fast.

    A long pytest process has gen-2 GC pauses past the production 75 ms (79 ms measured on a
    fast Mac), and one inside a 3 ms read expires its budget and empties the recommendation.
    The 100 ms vector wait is as tight: a process's first numpy import took about 70 ms of it.
    Tests of these limits set them explicitly or use a fake clock, and are unaffected.
    """
    from agent.runtime.context_index import activity_source
    from agent.runtime.context_index.session_source import SessionRecommendationSource

    for reader in (activity_source.ActivityRecommendationReader, SessionRecommendationSource):
        monkeypatch.setitem(reader.__init__.__kwdefaults__, "deadline_ms", 5000)
    monkeypatch.setattr(activity_source, "_VECTOR_WAIT_SECONDS", 5.0)


@pytest.fixture
def unhurried_memory_chains(monkeypatch):
    """Default memory chain budgets for tests of which notes a chain read returns, not how fast.

    The broker and session search give a chain read a few tens of milliseconds. A pause in a long
    pytest process can outlast that, and the read then returns no notes. A broker built with an
    explicit budget keeps it.
    """
    from agent.runtime.context_index.broker import ContextIndexBroker
    from agent.runtime.tools import session_recall

    monkeypatch.setitem(ContextIndexBroker.__init__.__kwdefaults__, "memory_chain_budget_ms", 5000)
    monkeypatch.setattr(session_recall, "_MEMORY_CHAIN_BUDGET_MS", 5000)


_HOLD_OPEN = "import sys\nwith open(sys.argv[1], 'rb'):\n    print('open', flush=True)\n    sys.stdin.readline()\n"


@pytest.fixture
def opened_elsewhere(monkeypatch):
    """Keep a file open in another process, opened as Python opens files: without sharing deletion.

    Windows refuses to remove such a file until that process lets go of it, as it does while another Astra
    process reads the file, and may while a virus scanner looks at it. Elsewhere an open file can be removed,
    so here its removal is refused the same way. ``opened_elsewhere(path)`` returns ``let_go``, which closes it.
    """
    import errno
    import subprocess
    from pathlib import Path

    holders: dict[Path, subprocess.Popen] = {}
    if os.name != "nt":
        unlink = os.unlink

        def refused(path, *, dir_fd=None):
            name = os.fspath(path)
            holder = holders.get(Path(name).resolve()) if dir_fd is None and isinstance(name, str) else None
            if holder is not None and holder.poll() is None:
                raise PermissionError(errno.EACCES, "The process cannot access the file because it is being used "
                                      "by another process", name)
            return unlink(path, dir_fd=dir_fd)

        monkeypatch.setattr(os, "unlink", refused)
        monkeypatch.setattr(os, "remove", refused)

    def hold(path: Path):
        holder = subprocess.Popen([sys.executable, "-c", _HOLD_OPEN, str(path)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
        holders[Path(path).resolve()] = holder
        assert holder.stdout is not None and holder.stdout.readline() == "open\n", f"could not open {path}"
        return lambda: holder.communicate("\n", timeout=30)

    yield hold
    for holder in holders.values():
        if holder.poll() is None:
            holder.communicate("\n", timeout=30)


@pytest.fixture
def stable_browser_checkout(tmp_path_factory):
    """An isolated source fixture for installer tests, independent of the runner's worktree path."""
    from pathlib import Path
    import shutil
    source = Path(__file__).resolve().parents[1]
    # Keep this separate from the temporary installation home. The Windows
    # launcher starts with -I and needs a real importable package at this path.
    target = tmp_path_factory.mktemp("browser-src") / "测试 source"
    for relative in (
        "agent/__init__.py", "agent/runtime/__init__.py", "browser-control-extension/manifest.json",
        "agent/runtime/browser_control_host.py", "agent/runtime/browser_control_transport.py",
        "agent/runtime/browser_control_storage.py", "agent/runtime/browser_control_windows.py",
    ):
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / relative, destination)
    return target
