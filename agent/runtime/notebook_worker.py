"""Notebook runner embedded into the selected sandbox's Python execution."""

import hashlib
import json
import stat
import sys
import os
from contextlib import ExitStack, nullcontext
import time
import uuid
from pathlib import Path


def read_selection(config):
    import nbformat

    source = Path(config["path"]).expanduser().resolve(strict=True)
    if config.get("source_resolved", str(source)) != str(source):
        raise ValueError("Notebook source path changed before inspection")
    if source.suffix.lower() != ".ipynb" or not source.is_file() or source.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Expected an .ipynb file of at most 32 MiB")
    with source.open("rb") as stream:
        initial = os.fstat(stream.fileno())

        def version(info):
            return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]

        if not stat.S_ISREG(initial.st_mode):
            raise ValueError("Notebook source is not a regular file")
        raw = stream.read(32 * 1024 * 1024 + 1)
        source_version = version(initial)
        if (
            version(os.fstat(stream.fileno())) != source_version
            or version(source.stat()) != source_version
            or config.get("source_version", source_version) != source_version
        ):
            raise ValueError("Notebook source changed during inspection")
    if len(raw) > 32 * 1024 * 1024:
        raise ValueError("Notebook source grew during inspection")
    checksum = hashlib.sha256(raw).hexdigest()
    if config.get("source_sha256", checksum) != checksum or config.get("source_resolved", str(source)) != str(source):
        raise ValueError("Notebook source changed after approval")
    nb = nbformat.reads(raw.decode("utf-8-sig"), as_version=4)
    nbformat.validate(nb)
    count = len(nb.cells)
    start, end = config["start_cell"], config["end_cell"] or count
    skip = set(config["skip_cells"])
    if not 1 <= start <= end <= count or any(i < 1 or i > count for i in skip):
        raise ValueError("Cell indices must be within the notebook (1-based, inclusive)")
    chosen = [i for i in range(start - 1, end) if i + 1 not in skip and nb.cells[i].cell_type == "code"]
    if not chosen:
        raise ValueError("Selected range contains no executable code cells")
    candidate = (
        Path(config["output_path"]).expanduser()
        if config["output_path"]
        else source.with_name(source.stem + ".executed-" + uuid.uuid4().hex[:8] + ".ipynb")
    )
    output = candidate.resolve()
    if output == source or output.suffix.lower() != ".ipynb":
        raise ValueError("Output must be a different .ipynb file")
    if os.path.lexists(candidate):
        raise FileExistsError(f"Notebook output already exists: {output}")
    parent = output.parent.stat()
    if config.get("output_resolved", str(output)) != str(output) or config.get(
        "output_parent", [parent.st_dev, parent.st_ino]
    ) != [parent.st_dev, parent.st_ino]:
        raise ValueError("Notebook output directory changed after approval")
    kernel = config.get("kernel_name") or nb.metadata.get("kernelspec", {}).get("name", "python3")
    return source, output, nb, chosen, checksum, kernel, source_version


def native_kernel_manager():
    from jupyter_client.kernelspec import KernelSpecManager

    return KernelSpecManager(
        kernel_dirs=[str(Path(p) / "share/jupyter/kernels") for p in dict.fromkeys((sys.prefix, sys.base_prefix))],
        ensure_native_kernel=True,
    )


def kernel_identity(kernel, spec=None, *, native=False):
    if native and kernel != "python3":
        raise ValueError("Native Notebook requires the installation's verified python3 IPC kernel")
    if spec is None:
        from jupyter_client.kernelspec import KernelSpecManager

        manager = native_kernel_manager() if native else KernelSpecManager()
        spec = manager.get_kernel_spec(kernel)
    if native and (
        spec.language.lower() != "python"
        or spec.env
        or not any(
            Path(spec.resource_dir).resolve().is_relative_to(Path(p).resolve()) for p in (sys.prefix, sys.base_prefix)
        )
        or list(spec.argv)[-4:] != ["-m", "ipykernel_launcher", "-f", "{connection_file}"]
        or list(spec.argv)[1:-4] not in ([], ["-Xfrozen_modules=off"])
        or spec.argv[0] not in ("python", "python3", sys.executable)
        or "kernel_provisioner" in spec.metadata
    ):
        raise ValueError("Native Notebook requires the installation's verified python3 IPC kernel")
    material = json.dumps([spec.resource_dir, spec.to_dict()], sort_keys=True, default=str).encode("utf-8")
    return str(spec.language).lower(), hashlib.sha256(material).hexdigest()


def run_notebook(config):
    with ExitStack() as handles:
        return _run_notebook(config, handles)


def _run_notebook(config, handles):
    try:
        import nbformat
        from nbclient import NotebookClient
    except ImportError as exc:
        raise RuntimeError(
            "Notebook execution requires nbclient, nbformat and a Jupyter kernel "
            "in the selected execution environment; install Astra's notebook extra."
        ) from exc
    source, output, nb, chosen, checksum, kernel, source_version = read_selection(config)
    client = NotebookClient(
        nb,
        timeout=config["cell_timeout"],
        kernel_name=kernel,
        resources={"metadata": {"path": str(source.parent)}},
        allow_errors=False,
        force_raise_errors=True,
        store_widget_state=False,
    )
    manager = client.create_kernel_manager()
    native = config.get("native_ipc") is True
    if native:
        scratch = Path(os.environ["TMPDIR"]).resolve(strict=True)
        manager.kernel_spec_manager = native_kernel_manager()
        loopback = config.get("native_loopback") is True
        manager.transport = "tcp" if loopback else "ipc"
        manager.ip = "127.0.0.1" if loopback else str(scratch / "jk")
        manager.cache_ports = loopback
        manager.connection_file = str(scratch / "kernel.json")
    if "kernel_digest" in config and kernel_identity(kernel, manager.kernel_spec, native=native)[1] != config["kernel_digest"]:
        raise ValueError("Notebook kernel changed after approval")
    if __package__:
        # Direct Python-library entry. The embedded worker is a standalone program.
        from .tools.notebook import check_direct_notebook

        config = {
            **config,
            "cell_programs": check_direct_notebook(
                {**config, "source_sha256": checksum, "source_version": source_version, "kernel_name": kernel},
                source,
                output,
            ),
        }
    # Discard stale outputs in the new copy, including cells outside the selection.
    for cell in nb.cells:
        if cell.cell_type == "code":
            cell.outputs = []
            cell.execution_count = None
            cell.metadata.pop("execution", None)
    nb.metadata.pop("widgets", None)
    report = {
        "source": str(source),
        "output_path": str(output),
        "status": "starting",
        "selected_cells": [i + 1 for i in chosen],
        "cells": [],
        "fresh_kernel": True,
    }
    nb.metadata["astra_execution"] = report
    # Refuse existing destinations before launching a kernel or executing any code.
    parent = output.parent.stat()
    parent_id = tuple(config.get("output_parent", (parent.st_dev, parent.st_ino)))
    directory = None
    if os.name == "posix":
        directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
        handles.callback(os.close, directory)
        opened = os.fstat(directory)
        if (opened.st_dev, opened.st_ino) != parent_id:
            raise ValueError("Notebook output directory changed")
    elif __package__ or "_host_pin_directory" in globals():
        if __package__:
            from .approved_file_write import pin_directory
        else:
            pin_directory = globals()["_host_pin_directory"]
        directory = pin_directory(handles, output.parent, parent_id, output.parent, create=False)
    name = output if directory is None else output.name

    def state():
        return os.stat(name, dir_fd=directory, follow_symlinks=False)

    def write_new(filename):
        descriptor = os.open(
            filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600, dir_fd=directory
        )
        stream = os.fdopen(descriptor, "wb")
        try:
            encoded = nbformat.writes(nb).encode("utf-8")
            if not encoded.endswith(b"\n"):
                encoded += b"\n"
            stream.write(encoded)
            stream.flush()
            os.fsync(descriptor)
            version = os.fstat(descriptor)
            if os.name != "posix":
                stream.close()  # Windows replacement requires closing the file first.
            return version, hashlib.sha256(encoded).digest(), stream
        except BaseException:
            stream.close()
            raise

    if native:
        assert manager.kernel_spec is not None
        manager.kernel_spec.argv = [sys.executable, "-I", "-m", "ipykernel_launcher", "-f", "{connection_file}"]
        handles.enter_context(client.setup_kernel())
    owned, checksum, owner = write_new(name)
    # VirtioFS can recycle a guest inode between close and rename. Keep the
    # currently published inode alive until the next publication succeeds.
    handles.callback(lambda: owner.close())

    def save():
        nonlocal owned, checksum, owner

        def verify():
            flags = (
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            )
            with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
                current = os.fstat(stream.fileno())
                if (
                    not os.path.samestat(current, owned)
                    or current.st_size != owned.st_size
                    or current.st_mode != owned.st_mode
                    or hashlib.file_digest(stream, "sha256").digest() != checksum
                    or not os.path.samestat(current, state())
                ):
                    raise RuntimeError("Notebook output changed externally; refusing to overwrite it")

        verify()
        nb.metadata["astra_execution"] = report
        temporary = Path(name).with_name(".astra-notebook-" + uuid.uuid4().hex)
        pending = None
        try:
            saved, digest, pending = write_new(temporary)
            verify()
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            owner.close()
            owned, checksum, owner = saved, digest, pending
            pending = None
        finally:
            if pending is not None:
                pending.close()
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass

    def emit(event, **values):
        print(json.dumps({"event": event, "output_path": str(output), **values}, ensure_ascii=False), flush=True)

    emit("notebook_started", selected_cells=report["selected_cells"])
    try:
        with nullcontext() if native else client.setup_kernel():
            for number, index in enumerate(chosen, 1):
                entry = {"cell": index + 1, "status": "running"}
                report["cells"].append(entry)
                report["status"] = "running"
                save()
                emit("cell_started", cell=index + 1)
                began = time.monotonic()
                original_source = nb.cells[index].source
                nb.cells[index].source = config.get("cell_programs", {}).get(str(index), original_source)
                try:
                    client.execute_cell(nb.cells[index], index, execution_count=number)
                except BaseException as exc:
                    entry.update(status="failed", error_type=type(exc).__name__)
                    raise
                else:
                    entry["status"] = "completed"
                finally:
                    nb.cells[index].source = original_source
                    entry["duration_ms"] = int((time.monotonic() - began) * 1000)
                    save()
                    emit("cell_finished", **entry)
        report["status"] = "completed"
    except BaseException as exc:
        report.update(status="failed", error_type=type(exc).__name__)
        raise
    finally:
        save()
        emit("notebook_finished", status=report["status"], cells=report["cells"])
    return report
