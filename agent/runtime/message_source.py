"""Read-only content identity for canonical message inspection and navigation."""
from __future__ import annotations

import hashlib
import json

# These start a new exchange, but are not the person's own words. Compaction
# must retain the request without granting it authority for learning or edits.
RUNTIME_TURN_STARTS = frozenset({
    "session_wakeup", "command_workflow", "peer_message", "background_completion", "goal_continuation",
})

# Provenance of a message the person sent while a turn was running.
USER_STEERING = "user_steering"
# The person's own words saved inside a running turn. They continue that turn rather than start another.
PERSON_WITHIN_TURN = frozenset({"user_question_answer", USER_STEERING})


def message_source_ref(message: dict, index: int) -> dict:
    """A content-verified canonical position shared by runtime and GUI readers."""
    digest = hashlib.sha256()
    for chunk in json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":")).iterencode(message):
        for offset in range(0, len(chunk), 64 * 1024):
            digest.update(chunk[offset:offset + 64 * 1024].encode("utf-8"))
    return {"index": index, "digest": digest.hexdigest()}
