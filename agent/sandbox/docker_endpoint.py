"""Resolve and retain the local Docker socket owning a live host bind."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from agent.runtime.process_env import inherited_environment

_BOUND: ContextVar[str] = ContextVar("astra_docker_endpoint", default="")


def local_endpoint(explicit=""):
    endpoint = _BOUND.get() or explicit
    if not endpoint:
        context = os.getenv("DOCKER_CONTEXT")
        endpoint = "" if context else os.getenv("DOCKER_HOST", "")
        if not endpoint:
            config = Path(os.getenv("DOCKER_CONFIG") or Path.home() / ".docker")
            if not context:
                try:
                    context = json.loads((config / "config.json").read_bytes()).get("currentContext")
                except FileNotFoundError:
                    pass
            if context and context != "default":
                key = hashlib.sha256(context.encode()).hexdigest()
                try:
                    meta = json.loads((config / "contexts" / "meta" / key / "meta.json").read_bytes())
                    if meta["Name"] != context:
                        raise ValueError("Docker context changed")
                    endpoint = meta["Endpoints"]["docker"]["Host"]
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    raise ValueError("Cannot verify the selected Docker context's local endpoint") from exc
            else:
                endpoint = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
    if not isinstance(endpoint, str) or not (
        os.name != "nt"
        and endpoint.startswith("unix:///")
        or os.name == "nt"
        and endpoint.lower().startswith("npipe:////./pipe/")
    ):
        raise ValueError("A live host workspace bind requires a verified local Docker endpoint")
    return endpoint


def socket_identity(endpoint):
    if endpoint.startswith("unix://"):
        try:
            s = Path(endpoint[7:]).stat()
            return s.st_dev, s.st_ino
        except FileNotFoundError:
            pass
    return None


def docker_env(endpoint):
    env = inherited_environment()
    env.pop("DOCKER_CONTEXT", None)
    env["DOCKER_HOST"] = local_endpoint(endpoint)
    return env


@contextmanager
def bind_endpoint(endpoint):
    binding = _BOUND.set(local_endpoint(endpoint))
    try:
        yield
    finally:
        _BOUND.reset(binding)
