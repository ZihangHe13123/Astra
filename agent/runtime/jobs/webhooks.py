"""Signed delivery parsing for a fixed persistent job."""

import hashlib
import hmac
import json
import re

MAX_BODY_BYTES = 256 * 1024
_EVENT = re.compile(r"[A-Za-z0-9_-]{1,80}(?:\.[A-Za-z0-9_-]{1,80})?")
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


class WebhookError(ValueError):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


def event_filter(value: object) -> str:
    if not isinstance(value, str) or (value != "*" and not _EVENT.fullmatch(value)):
        raise ValueError("Choose a webhook event, such as push, workflow_run.completed, or *.")
    return value


def configured_event(spec: dict) -> str:
    trigger = spec.get("trigger") or {}
    return trigger["event"] if trigger.get("type") == "webhook" else spec.get("webhook_event", "")


def verify(secret: str, signature: str, body: bytes) -> None:
    expected = "sha256=" + hmac.new(secret.encode("ascii"), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode("ascii"), signature.encode("utf-8")):
        raise WebhookError(401, "Invalid webhook signature.")


def delivery(body: bytes, github_event: str | None, github_id: str | None) -> tuple[str, str, dict]:
    try:
        data = json.loads(body.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        # Reject non-finite numbers before the payload reaches the job database.
        json.dumps(data, allow_nan=False)
    except (ValueError, RecursionError):
        raise WebhookError(400, "Expected a JSON object.") from None
    github = github_event is not None or github_id is not None
    name = github_event if github else data.get("event")
    identity = github_id if github else data.get("id")
    if (
        not isinstance(name, str)
        or not _EVENT.fullmatch(name)
        or not isinstance(identity, str)
        or not _ID.fullmatch(identity)
    ):
        raise WebhookError(400, "Expected a valid event name and delivery ID.")
    if github and not re.fullmatch(r"[a-z0-9_]+", name):
        raise WebhookError(400, "Invalid GitHub event name.")
    if github and name == "workflow_run" and not isinstance(data.get("workflow_run"), dict):
        raise WebhookError(400, "Expected a GitHub workflow run.")
    action = data.get("action", "") if github else ""
    action = action if isinstance(action, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", action) else ""
    if github:
        # Keep CI outcomes visible even when GitHub puts a large object before them.
        info = {key: data[key] for key in ("action", "ref", "before", "after") if key in data}
        for key, fields in (
            ("repository", ("full_name",)),
            (
                "workflow_run",
                (
                    "id",
                    "name",
                    "run_number",
                    "run_attempt",
                    "status",
                    "conclusion",
                    "head_branch",
                    "head_sha",
                    "html_url",
                    "jobs_url",
                ),
            ),
            ("check_run", ("id", "name", "status", "conclusion", "html_url")),
        ):
            if isinstance(obj := data.get(key), dict):
                info[key] = {field: obj[field] for field in fields if field in obj}
        evidence = info or data
    else:
        evidence = data.get("data")
    encoded = json.dumps(evidence, ensure_ascii=True, separators=(",", ":"))
    return (
        identity,
        name,
        {
            "type": "webhook",
            "event": name,
            "action": action,
            "delivery_id": identity,
            "source": "github" if github else "generic",
            "data_excerpt": encoded[:8000],
            "truncated": len(encoded) > 8000,
        },
    )
