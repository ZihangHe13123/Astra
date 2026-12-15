"""An explicit directory request on one Native Shell or Python invocation."""

from __future__ import annotations

from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path

from agent.sandbox.native_policy import DirectoryAccess, _settings, directory_identity
from . import approval_policy
from .json_preferences import update_preferences
from .tools.grants import current_grant_space


DIRECTORY_SCHEMA = {
    "type": "object",
    "description": (
        "Native only. Request one existing directory outside the workspace for this command and its children. "
        "Use read for input, write only for an intended output directory. Supply the same directory on each call "
        "that needs it. This keeps network and private files restricted. Incompatible with unsandboxed."
    ),
    "properties": {
        "path": {"type": "string", "description": "Absolute physical directory on the host."},
        "mode": {"type": "string", "enum": ["read", "write"]},
    },
    "required": ["path", "mode"],
    "additionalProperties": False,
}


def _key(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _prefix(workspace, path):
    return "native-directory:" + _key(workspace, path) + ":"


def _rows(settings, workspace):
    projects = settings.get("project_directories", {})
    if not isinstance(projects, dict) or not isinstance(projects.get(workspace, []), list):
        raise ValueError("Invalid Native project directory settings")
    return projects.get(workspace, [])


def _revocation_path(value, workspace, rows, registry):
    target = Path(value).expanduser()
    if not target.is_absolute() or ".." in target.parts:
        raise ValueError("Use the absolute path shown by /sandbox grants")
    # The original grant may have expired because its path was deleted or
    # replaced with a link. Never redirect that revocation to a different grant.
    path = str(target)
    if any(row["path"] == path for row in rows) or (
        registry is not None and registry.grants.has_directory(_prefix(workspace, path))
    ):
        return path
    try:
        directory, _, _ = directory_identity(target.resolve(strict=True))
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Cannot resolve this directory. Use the path shown by /sandbox grants.") from exc
    return str(directory)


def project_command(native, args, registry=None):
    """Project persistence is available only from the user's settings command."""
    workspace = str(Path(native.workdir).resolve(strict=True))
    settings_path, prefs = _settings()
    if args == ["grants"]:
        rows = _rows(prefs, workspace)
        lines = [f"Native project · {workspace}"]
        for row in rows:
            access = DirectoryAccess(**row)
            try:
                access.verify()
                suffix = ""
            except (OSError, ValueError):
                suffix = " (expired)"
            lines.append(f"{access.mode} · {access.path}{suffix}")
        if not rows:
            lines.append("No project directory grants.")
        return "\n".join(lines)
    if len(args) == 3 and args[0] == "allow" and args[1] in ("read", "write"):
        access = DirectoryAccess.resolve(workspace, args[2], args[1])
        for rule in approval_policy.installation(settings_path).load():
            if rule.kind == "path_prefix":
                approval_policy.check_path(rule, Path(access.path), tree=True)
        # Exercise the same backend, isolation and root checks before saving.
        native._build_policy(directory_access=access)
        path = access.path
    elif len(args) == 2 and args[0] == "revoke":
        access = None
        path = _revocation_path(args[1], workspace, _rows(prefs, workspace), registry)
    else:
        raise ValueError("Usage: /sandbox allow read|write <directory> | /sandbox grants | /sandbox revoke <directory>")

    saved = [row for row in _rows(prefs, workspace) if row["path"] == path]

    def apply(data):
        settings = data.setdefault("native_sandbox", {})
        current = _rows(settings, workspace)
        if not access and (
            _revocation_path(args[1], workspace, current, registry) != path
            or [row for row in current if row["path"] == path] != saved
        ):
            raise ValueError("The directory or grant changed. Check /sandbox grants and try again.")
        rows = [r for r in current if r["path"] != path]
        if access:
            access.verify()
            rows.append(asdict(access))
        projects = settings.setdefault("project_directories", {})
        if rows:
            projects[workspace] = rows
        else:
            projects.pop(workspace, None)

    if access or saved:
        update_preferences(settings_path, apply, keep_unreadable=True)
    active = False
    if registry is not None:
        active = registry.grants.revoke_directory(_prefix(workspace, path))
    if access:
        return f"Native project · {access.mode} · {path}\nOnly calls requesting this directory receive access."
    if not saved and not active:
        note = "\nAny pending requests for this directory were invalidated." if registry is not None else ""
        return f"No matching saved or active Native directory grant · {path}{note}"
    return f"Native directory revoked for new calls · {path}"


class DirectoryPermit:
    """One candidate, never a mutation of the router's default policy."""

    def __init__(self, native, router, registry, spec):
        from .tools.registry import approval_conversation_scope

        if not isinstance(spec, dict) or set(spec) != {"path", "mode"}:
            raise ValueError("directory_access needs exactly path and mode")
        self.access = access = DirectoryAccess.resolve(native.workdir, spec["path"], spec["mode"])
        approval_policy.path_boundary(access.path, tree=True)
        self.registry = registry
        self.native = native
        self.router = router
        self.selection = getattr(router, "selection_generation", 0)
        self.generation = registry.approval_generation
        self.space = current_grant_space()
        self.conversation = registry._parent_approval_scope or approval_conversation_scope.get()
        self.prefix = _prefix(access.workspace, access.path)
        self.revision = registry.grants.directory_revision(self.prefix)
        self.keys = [self.prefix + _key(self.space, self.conversation, asdict(a)) for a in self.versions()]
        self.approved = False
        self.task_id = ""
        self.coverage = ""
        native.prepare_directory(access, self.check)

    def versions(self):
        yield self.access
        if self.access.mode == "read":
            yield replace(self.access, mode="write")

    def previous(self, task_id):
        self.task_id = task_id
        rows = _rows(_settings()[1], self.access.workspace)
        if any(asdict(a) in rows for a in self.versions()):
            return "project"
        held = self.registry.grants.covering(self.keys, task_id)
        return held if held in {"task", "session"} else ""

    def request(self):
        access = self.access
        label = "只读" if access.mode == "read" else "读写"
        return {
            "kind": "native_directory",
            "target": access.path,
            "access": access.mode,
            "workspace": access.workspace,
            "outside_workspace": True,
            "approval_title": f"Native 沙箱申请{label}目录",
            "approval_summary": f"{label} · {access.path}",
            "approval_effect": "本次程序及子进程可访问该目录树。网络和私有文件限制继续生效。",
            "approval_boundary": f"仅限申请的目录和权限 · {access.workspace}",
            "approval_question": f"允许本次程序{label}访问此目录吗？",
        }

    def authorize(self, decision, source, task_id, *, reused):
        self._current()
        if not reused and source in {"auto_rule", "policy", "yolo", "timer", "auto_deny"}:
            raise ValueError("A Native directory requires a human grant or one-time Auto review")
        if not reused and decision in {"task", "session"}:
            if source == "auto_model":
                raise ValueError("Only a human can extend a Native grant beyond this call")
            self.registry.grants.remember(decision, self.keys[:1], task_id=task_id)
        self.task_id = task_id
        self.coverage = decision
        self.approved = True

    def _current(self):
        from .tools.registry import approval_conversation_scope

        if self.native.selection_parent is not None:
            parent, owner, generation = self.native.selection_parent
            if not parent.is_selected(owner) or parent.selection_generation != generation:
                raise ValueError("The delegating Native sandbox selection changed")
        if (self.registry.approval_generation != self.generation
                or self.registry.grants.directory_revision(self.prefix) != self.revision
                or self.space != current_grant_space()
                or self.conversation != (self.registry._parent_approval_scope or approval_conversation_scope.get())
                or getattr(self.router, "selection_generation", 0) != self.selection
                or hasattr(self.router, "is_selected") and not self.router.is_selected(self.native)
                or getattr(self.router, "current", self.router) is not self.native):
            raise ValueError("Native directory authorization changed before launch")
        self.access.verify()
        approval_policy.path_boundary(self.access.path, tree=True)

    def check(self):
        self._current()
        if not self.approved or self.coverage != "once" and not self.previous(self.task_id):
            raise ValueError("Native directory permission is absent or expired")
