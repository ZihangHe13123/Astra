import asyncio
import json

import pytest

nbformat = pytest.importorskip("nbformat")
pytest.importorskip("nbclient")
pytest.importorskip("ipykernel")

from agent.runtime.notebook_worker import run_notebook
from agent.runtime.tools.notebook import notebook_code, register_notebook_tools
from agent.runtime.tools.registry import ToolRegistry


def config(path, **overrides):
    settings = {"path": str(path), "output_path": "", "start_cell": 1, "end_cell": 0,
                    "skip_cells": [], "cell_timeout": 10, "kernel_name": "python3"}
    settings.update(overrides)
    return settings


def notebook(tmp_path, cells):
    path = tmp_path / "input notebook.ipynb"
    nbformat.write(nbformat.v4.new_notebook(cells=cells), path)
    return path


@pytest.mark.parametrize("changed", [None, "opened_path", "opened_size", "during_read", "reopened_path"])
def test_windows_source_version_uses_open_handles(tmp_path, monkeypatch, changed):
    import os
    from types import SimpleNamespace

    from agent.runtime import notebook_worker

    path = notebook(tmp_path, [nbformat.v4.new_code_cell("print(1)")])
    named = path.stat()
    reads = 0

    def handle_stat(fd):
        nonlocal reads
        reads += 1
        actual = os.fstat(fd)
        wrong_identity = (changed == "opened_path" and reads == 1) or (changed == "reopened_path" and reads == 3)
        return SimpleNamespace(
            st_dev=actual.st_dev,
            st_ino=actual.st_ino + int(wrong_identity),
            st_size=32 * 1024 * 1024 + 1 if changed == "opened_size" else actual.st_size,
            st_mode=actual.st_mode,
            st_mtime_ns=named.st_mtime_ns + 100,
            st_ctime_ns=named.st_ctime_ns + 100 + (1 if changed == "during_read" and reads == 2 else 0),
        )

    monkeypatch.setattr(notebook_worker, "os", SimpleNamespace(name="nt", path=os.path, fstat=handle_stat))
    if changed:
        error = "source grew" if changed == "opened_size" else "source changed"
        with pytest.raises(ValueError, match=error + " during inspection"):
            notebook_worker.read_selection(config(path))
        if changed in {"opened_path", "opened_size"}:
            assert reads == 1
    else:
        *_, source_version = notebook_worker.read_selection(config(path))
        assert source_version[-2:] == [named.st_mtime_ns + 100, named.st_ctime_ns + 100]
        assert reads == 3


@pytest.mark.parametrize("drive, allowed", [
    (r"\\wsl$\Ubuntu", True), (r"\\WSL.localhost\Debian", True),
    (r"\\?\UNC\wsl.localhost\Debian", True), ("C:", False), (r"\\fileserver\wsl$", False),
])
def test_only_wsl_unc_drives_use_pinned_source_checks(drive, allowed):
    from agent.runtime.tools.notebook import _wsl_unc_drive

    assert _wsl_unc_drive(drive) is allowed


@pytest.mark.parametrize("change", ["ctime", "drive", "identity", "mtime", "size", "reopen_bytes", "approved_bytes"])
def test_mounted_wsl_notebook_binds_locked_source_and_bytes(tmp_path, monkeypatch, change):
    import os
    from contextlib import contextmanager
    from types import SimpleNamespace

    from agent.runtime import approved_file_write, notebook_worker
    from agent.runtime.tools import notebook as tools
    from agent.sandbox.capabilities import NativeWorkspaceMount

    path = notebook(tmp_path, [nbformat.v4.new_code_cell("print(1)")]).resolve()
    mount = NativeWorkspaceMount(str(path.parent))
    context = SimpleNamespace(native_platform="wsl2-bwrap", private_reads=(), native_readonly=())
    settings = config("/workspace/" + path.name, output_path="/workspace/output.ipynb")
    named = path.stat()
    locked = []
    calls = 0

    @contextmanager
    def pin(target, *, freeze_contents=False):
        locked.append((target, freeze_contents))
        try:
            yield
        finally:
            locked.pop()

    def handle_stat(fd):
        nonlocal calls
        assert locked[-1] == (path, True)
        calls += 1
        if change == "reopen_bytes" and calls == 2:
            path.write_bytes(path.read_bytes().replace(b"print(1)", b"print(2)"))
        return SimpleNamespace(
            st_dev=named.st_dev, st_ino=named.st_ino + int(change == "identity" and calls == 3),
            st_size=named.st_size + int(change == "size" and calls == 2),
            st_mode=named.st_mode, st_mtime_ns=named.st_mtime_ns + int(change == "mtime" and calls == 2),
            st_ctime_ns=named.st_ctime_ns + calls,
        )

    monkeypatch.setattr(approved_file_write, "_windows_directory", pin)
    monkeypatch.setattr(tools, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(tools, "_wsl_unc_drive", lambda drive: change != "drive", raising=False)
    monkeypatch.setattr(notebook_worker, "os", SimpleNamespace(name="nt", path=os.path, fstat=handle_stat))
    if change not in {"ctime", "approved_bytes"}:
        with pytest.raises(ValueError, match="source changed during inspection"):
            tools._mounted_selection(settings, mount, context)
        assert not locked
        return

    result = tools._mounted_selection(settings, mount, context)
    assert not locked and result[3] == [0]
    approved = dict(settings, source_sha256=result[4], mounted_version=result[6])
    if change == "approved_bytes":
        path.write_bytes(path.read_bytes().replace(b"print(1)", b"print(2)"))
        with pytest.raises(ValueError, match="source changed after approval"):
            tools._mounted_selection(approved, mount, context)
    else:
        assert tools._mounted_selection(approved, mount, context)[6] == result[6]
    assert not locked


def test_notebook_source_replacement_expires_approval_even_with_identical_contents(tmp_path):
    from agent.runtime.notebook_worker import read_selection

    path = notebook(tmp_path, [nbformat.v4.new_code_cell("print(1)")])
    settings = config(path)
    _, _, _, _, checksum, _, source_version = read_selection(settings)
    replacement = path.with_name("replacement.ipynb")
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)

    with pytest.raises(ValueError, match="source changed during inspection"):
        read_selection({**settings, "source_version": source_version, "source_sha256": checksum})


def test_notebook_source_symlink_retarget_expires_approval(tmp_path):
    from agent.runtime.notebook_worker import read_selection

    path = notebook(tmp_path, [nbformat.v4.new_code_cell("print(1)")])
    replacement = path.with_name("replacement.ipynb")
    replacement.write_bytes(path.read_bytes())
    alias = path.with_name("selected.ipynb")
    try:
        alias.symlink_to(path)
    except OSError as exc:
        pytest.skip(f"Creating symlinks is unavailable: {exc}")
    settings = config(alias)
    resolved, _, _, _, checksum, _, source_version = read_selection(settings)
    assert resolved == path.resolve()
    alias.unlink()
    alias.symlink_to(replacement)

    with pytest.raises(ValueError, match="source path changed"):
        read_selection({
            **settings,
            "source_resolved": str(resolved),
            "source_version": source_version,
            "source_sha256": checksum,
        })


def test_real_kernel_range_skip_and_source_unchanged(tmp_path):
    path = notebook(tmp_path, [
        nbformat.v4.new_markdown_cell("heading"),
        nbformat.v4.new_code_cell("x = 7"),
        nbformat.v4.new_code_cell("raise RuntimeError('must skip')"),
        nbformat.v4.new_code_cell("print(x * 2)"),
        nbformat.v4.new_code_cell("raise RuntimeError('outside range')"),
    ])
    original = path.read_bytes()
    settings = config(path)
    settings.update(end_cell=4, skip_cells=[3])
    result = run_notebook(settings)
    output = nbformat.read(result["output_path"], as_version=4)
    assert path.read_bytes() == original
    assert result["status"] == "completed"
    assert [c["cell"] for c in result["cells"]] == [2, 4]
    assert output.cells[3].outputs[0].text == "14\n"
    assert output.cells[2].outputs == output.cells[4].outputs == []
    assert output.metadata.astra_execution.status == "completed"


def test_cell_failure_preserves_partial_output_without_running_later_cells(tmp_path):
    path = notebook(tmp_path, [
        nbformat.v4.new_code_cell("print('done')"),
        nbformat.v4.new_code_cell("1 / 0"),
        nbformat.v4.new_code_cell("print('must not run')"),
    ])
    settings = config(path)
    settings["output_path"] = str(tmp_path / "partial.ipynb")
    with pytest.raises(Exception, match="ZeroDivisionError"):
        run_notebook(settings)
    output = nbformat.read(settings["output_path"], as_version=4)
    assert output.cells[0].outputs[0].text == "done\n"
    assert output.cells[1].outputs[-1].ename == "ZeroDivisionError"
    assert output.cells[2].outputs == []
    assert output.metadata.astra_execution.status == "failed"


def test_failed_publication_does_not_try_to_replace_the_output_again(tmp_path, monkeypatch):
    from pathlib import Path

    from agent.runtime import notebook_worker

    path = notebook(tmp_path, [nbformat.v4.new_code_cell("print(1)")])
    output = tmp_path / "publication.ipynb"
    replace = notebook_worker.os.replace
    attempts = []

    def unavailable(source, destination, *args, **kwargs):
        if Path(destination).name == output.name:
            attempts.append(destination)
            raise OSError("Fixture could not publish Notebook output")
        return replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(notebook_worker.os, "replace", unavailable)
    with pytest.raises(OSError, match="could not publish"):
        run_notebook(config(path, output_path=str(output)))

    assert len(attempts) == 1
    assert nbformat.read(output, as_version=4).metadata.astra_execution.status == "starting"


def test_existing_output_and_invalid_range_are_refused(tmp_path):
    path = notebook(tmp_path, [nbformat.v4.new_code_cell("print(1)")])
    original = path.read_bytes()
    settings = config(path)
    settings["output_path"] = str(path)
    with pytest.raises(ValueError):
        run_notebook(settings)
    settings["output_path"] = str(tmp_path / "occupied.ipynb")
    (tmp_path / "occupied.ipynb").write_text("keep")
    with pytest.raises(FileExistsError):
        run_notebook(settings)
    assert path.read_bytes() == original
    assert (tmp_path / "occupied.ipynb").read_text() == "keep"


def test_tool_forwards_background_and_task_binding():
    calls = []
    async def execute(code, **kwargs):
        compile(code, "<runner>", "exec")
        calls.append(kwargs)
        return '{"process_id":"p"}'
    registry = ToolRegistry()
    register_notebook_tools(registry, execute, lambda args: None, lambda *args: None)
    result = asyncio.run(registry.get("notebook_execute").fn(
        path="quote' notebook.ipynb", end_cell=5, background=True, _task_id="task"))
    assert json.loads(result)["process_id"] == "p"
    assert calls[0]["background"] is True and calls[0]["_task_id"] == "task"


def test_generated_runner_is_standalone():
    code = notebook_code({"path": "a\"b.ipynb"})
    compile(code, "<runner>", "exec")
    assert "from agent." not in code


def test_real_kernel_timeout_saves_failed_artifact(tmp_path):
    from nbclient.exceptions import CellTimeoutError
    path = notebook(tmp_path, [nbformat.v4.new_code_cell("import time; time.sleep(5)")])
    settings = config(path, cell_timeout=1, output_path=str(tmp_path / "timeout.ipynb"))
    with pytest.raises(CellTimeoutError):
        run_notebook(settings)
    output = nbformat.read(settings["output_path"], as_version=4)
    assert output.metadata.astra_execution.status == "failed"
    assert output.metadata.astra_execution.cells[0].error_type == "CellTimeoutError"


def test_actual_tool_background_poll_and_read(tmp_path):
    from agent.runtime.tools.code import register_code_tools
    from agent.sandbox.local import LocalSandbox
    path = notebook(tmp_path, [nbformat.v4.new_code_cell("print('background verified')")])
    destination = tmp_path / "background.ipynb"

    async def scenario():
        registry = ToolRegistry()
        register_code_tools(registry, LocalSandbox(workdir=str(tmp_path)))
        started = await registry.execute("notebook_execute", {
            "path": str(path), "output_path": str(destination), "background": True,
            "kernel_name": "python3",
        }, task_id="notebook-test")
        process_id = json.loads(started["output"])["process_id"]
        try:
            polled = await registry.execute("process_poll", {"process_id": process_id, "wait_ms": 30000})
            state = json.loads(polled["output"])
            assert state["status"] == "completed", await registry.execute("process_read", {"process_id": process_id, "byte_offset": 0})
            assert state["exit_code"] == 0, state
            read = await registry.execute("process_read", {"process_id": process_id, "byte_offset": 0})
            assert "notebook_finished" in read["output"]
        finally:
            await registry.execute("process_cancel", {"process_id": process_id})
    asyncio.run(scenario())
    output = nbformat.read(destination, as_version=4)
    assert output.cells[0].outputs[0].text == "background verified\n"


@pytest.mark.parametrize("exit_code,expected", [(0, "completed"), (3, "failed")])
def test_background_stderr_does_not_override_exit_code(tmp_path, exit_code, expected):
    from agent.runtime.tools.code import register_code_tools
    from agent.sandbox.local import LocalSandbox

    async def scenario():
        registry = ToolRegistry()
        register_code_tools(registry, LocalSandbox(workdir=str(tmp_path)))
        started = await registry.execute("execute_python", {
            "code": f"import sys; print('diagnostic', file=sys.stderr); sys.exit({exit_code})",
            "background": True,
        })
        process_id = json.loads(started["output"])["process_id"]
        polled = await registry.execute("process_poll", {"process_id": process_id, "wait_ms": 30000})
        state = json.loads(polled["output"])
        assert state["status"] == expected
        assert state["exit_code"] == exit_code
        read = await registry.execute("process_read", {"process_id": process_id, "stream": "stderr"})
        assert "diagnostic" in read["output"]
    asyncio.run(scenario())
