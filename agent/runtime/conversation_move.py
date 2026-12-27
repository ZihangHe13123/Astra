"""A project change belongs to one live desktop turn, never to saved model messages."""
from __future__ import annotations

import hashlib
import json
import os
import unicodedata
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .conversation_folder import current_folder, same_folder
from .session_store import SessionStore


def has_move(questions: object) -> bool:
    return isinstance(questions, list) and any(
        isinstance(option, dict) and "move_to" in option
        for q in questions if isinstance(q, dict) and isinstance(q.get("options"), list)
        for option in q["options"]
    )


def offers_move(schemas: list[dict]) -> bool:
    for schema in schemas:
        function = schema["function"]
        if function["name"] == "ask_user_question":
            try:
                questions = function["parameters"]["properties"]["questions"]["items"]
                return "move_to" in questions["properties"]["options"]["items"]["properties"]
            except (KeyError, TypeError):
                return False
    return False


def _valid_path(value: object) -> bool:
    return (isinstance(value, str) and os.path.isabs(value) and not value.startswith(("//", "\\\\"))
            and not any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value))


@dataclass(frozen=True)
class Directory:
    raw: str
    path: str
    identity: str

    @classmethod
    def read(cls, value: str) -> Directory:
        if not _valid_path(value) or not Path(value).is_absolute():
            raise ValueError("move_to requires an absolute local directory without control characters")
        try:
            path = os.path.realpath(value, strict=True)
            info = os.stat(path)
            if (not _valid_path(path) or not os.path.isdir(path) or not info.st_ino
                    or not os.access(path, os.R_OK | os.X_OK)):
                raise ValueError("The project must be an accessible directory")
        except (OSError, RuntimeError) as exc:
            raise ValueError("Cannot open the project directory. Check the path and ask again.") from exc
        return cls(value, path, f"{info.st_dev}:{info.st_ino}")

    def check(self) -> None:
        if Directory.read(self.raw) != self:
            raise ValueError("Project directory changed. Ask the user to select it again.")


class MoveAnswer(dict):
    """Only the broker can attach a choice after validating an ordinary answer."""

    def __init__(self, answer: dict, target: str):
        super().__init__(answer)
        self.target = target


def history_id(messages: list) -> str:
    text = json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def saved_history(path: Path, branch: str, workspace: str) -> str:
    """Check the active branch through the storage owner, including tool call/result pairs."""
    store = SessionStore(path)
    if store.branch_id != branch or not store.exists:
        raise ValueError("Session or active branch changed")
    saved = store.load(readonly=True, allow_partial=False)
    if not saved.get("messages") or not same_folder(saved.get("workspace", ""), workspace):
        raise ValueError("Missing session history or different recorded folder")
    return history_id(saved["messages"])


@dataclass
class MoveTurn:
    path: Path
    branch: str
    task: str
    submission: str
    source: Directory
    current: Callable[[], bool]
    decision: tuple[dict, Directory] | None = None
    completed: bool = False

    def offer(self, questions: list[dict], request_id: str, identity: dict) -> tuple[dict, dict[str, Directory]]:
        if not self.current() or identity.get("task_id") != self.task or identity.get("session_id") != self.path.stem:
            raise ValueError("This question no longer belongs to the active desktop turn")
        if self.decision:
            raise ValueError("A project move is already confirmed for this turn. Finish the turn briefly.")
        self.source.check()
        choices = {}
        seen = {self.source.identity}
        for option in questions[0]["options"]:
            if "move_to" not in option:
                continue
            target = Directory.read(option["move_to"])
            if target.identity in seen or same_folder(self.source.path, target.path):
                raise ValueError("The target must differ from the current project and other options")
            seen.add(target.identity)
            choices[option["label"]] = target
            option["move_to"] = target.path
        return ({"move_id": uuid.uuid4().hex, "branch_id": self.branch, "from_workspace": self.source.path,
                 "submission_id": self.submission, "request_id": request_id}, choices)

    def choose(self, offer: dict, choices: dict[str, Directory], answer: dict) -> dict:
        selected = answer["answers"][0]["selected"]
        if not selected or selected[0] not in choices:
            return answer
        if self.decision or not self.current():
            raise ValueError("Project change request expired")
        target = choices[selected[0]]
        self.source.check()
        target.check()
        self.decision = offer, target
        return MoveAnswer(answer, target.path)

    def finish(self) -> dict | None:
        if not self.decision or not self.completed:
            return None
        offer, target = self.decision
        self.decision = None
        self.source.check()
        target.check()
        if not os.path.samefile(".", self.source.path):
            raise ValueError("Source directory changed")
        return {"type": "conversation_move", **offer, "task_id": self.task, "session": self.path.stem,
                "workspace": target.path, "requested": target.raw, "directory_id": target.identity,
                "source_id": self.source.identity, "history_id": saved_history(self.path, self.branch, self.source.path)}


active_move: ContextVar[MoveTurn | None] = ContextVar("desktop_move_turn", default=None)


def verify_start(guard: dict, session_path: Path, *, saved: bool = False) -> None:
    """Called under the session lease, before applying a move and after saving it."""
    source, target = guard["from_workspace"], guard["workspace"]
    if guard.get("recover") is True:
        # Only the recorded side is required for recovery. The other project
        # might no longer exist. A same-named directory is not the one approved.
        if target == source:
            expected = Directory(source, source, guard["source_id"])
        else:
            expected = Directory(guard["requested"], target, guard["directory_id"])
        expected.check()
        if (guard["session"] != session_path.stem or not same_folder(current_folder(), target)
                or not os.path.samefile(".", target)
                or saved_history(session_path, guard["branch_id"], target) != guard["history_id"]):
            raise ValueError("The saved conversation no longer matches the recovery request")
        return
    if (guard["session"] != session_path.stem or not guard["move_id"]
            or not same_folder(current_folder(), target) or not same_folder(os.getcwd(), target)
            or not os.path.samefile(".", target) or same_folder(source, target)
            or Directory.read(source).identity != guard["source_id"]
            or Directory.read(guard["requested"]) != Directory(guard["requested"], target, guard["directory_id"])
            or saved_history(session_path, guard["branch_id"], target if saved else source) != guard["history_id"]):
        raise ValueError("Project directory, session or branch changed during transfer")
