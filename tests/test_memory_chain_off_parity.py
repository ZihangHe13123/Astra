"""Captured byte digests of the three entries on b819326df, with identical handle issuance."""

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
from itertools import count
import json
from unittest.mock import patch

from agent.evals.environment import temporary_environment
from agent.evals.memory.isolation import isolated_state, path_guard
from agent.evals.memory.world import simulated_clock
from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.broker import ContextIndexBroker
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import SessionRecall
from agent.runtime.tools import session_recall as tool


class ArchiveClock(datetime):
    """Keep the legacy search timestamp's OS-local presentation fixed in this fixture."""

    @classmethod
    def fromtimestamp(cls, timestamp, tz=None):
        return super().fromtimestamp(timestamp, tz or UTC)


def capture(root):
    now = datetime(2025, 4, 18, 12, tzinfo=UTC)
    message = "I put the indigo caliper under the drafting board."
    with (
        isolated_state(root) as paths,
        path_guard(root),
        temporary_environment({"ASTRA_CONTEXT_INDEX_MEMORY_CHAINS": "off", "AGENT_TIMEZONE": "UTC"}),
    ):
        store = MemoryStore(paths.memory_db)
        sr = SessionRecall(paths.session_recall_db)
        try:
            sr.init_db()
            with (
                simulated_clock(now),
                patch("agent.runtime.session_recall._session_id", return_value="archive-fixture"),
            ):
                session = sr.get_or_create_session("tool-workshop", title="Fixture workshop")
            mid = sr.log_message(session, "user", message, timestamp=(now - timedelta(days=2)).timestamp())
            with simulated_clock(now):
                old = store.record_store.add(
                    kind="observation",
                    content=message,
                    source_session_id="tool-workshop",
                    source_message_id=f"archive:{mid}",
                )
                store.record_store.supersede(old.record_id, content="The measuring instrument is in the linen pouch.")
            broker = ContextIndexBroker(
                "session",
                900,
                SessionRecommendationSource(sr.db_path),
                ActivityRecommendationReader(paths.home / "absent.db"),
            )
            serial = count(1)
            with (
                patch("secrets.token_hex", side_effect=lambda n: format(next(serial), f"0{n * 2}x")),
                patch.object(tool, "_SR", sr),
                patch("agent.runtime.session_recall.datetime", ArchiveClock),
            ):
                pack = asyncio.run(
                    broker.build(
                        "Where is my indigo caliper?",
                        "capture",
                        "current",
                        WorkspaceIdentity("", "", ""),
                        now + timedelta(days=1),
                        frozenset(),
                        memory_path=paths.memory_db,
                    )
                )
                anchor = next(row.handle for row in pack.rows if row.source == "session")
                return (
                    pack.rendered,
                    broker.open([anchor], 0),
                    tool._search(query="indigo caliper", source_type="astra"),
                )
        finally:
            sr.close()


def test_three_default_outputs_match_main_bytes(tmp_path):
    rendered, opened, search = capture(tmp_path)
    # Check the new scroll coordinates, then compare every other byte to the
    # original chain-off fixture, including the archived session's real title.
    location = " · message_id=1"
    assert rendered.count(location) == 1
    rendered = rendered.replace(location, "")
    location = "session_id=archive-fixture\n<item>message_id=1 "
    assert opened.count(location) == 1
    opened = opened.replace(location, "<item>")
    # Default discovery now returns single-line JSON. Check its
    # exact wire format, then restore the original indentation for byte parity.
    assert isinstance(search, str)
    payload = json.loads(search)
    assert search == json.dumps(payload, ensure_ascii=False)
    # A message id alone opens its conversation; the hint used to ask for the pair.
    hint = "Read a message with around_message_id"
    assert payload["partial"].count(hint) == 1
    payload["partial"] = payload["partial"].replace(hint, "Read a message with session_id + around_message_id")
    original = json.dumps(payload, ensure_ascii=False, indent=2)
    assert [hashlib.sha256(x.encode()).hexdigest() for x in (rendered, opened, original)] == BASELINE


BASELINE = [
    "f14890caf3c6728ff9e299ab56d020dd55f4b9555ac2bd7dcf031f723846f81a",
    "123efbd6509c22b30ce3cf28a3d7282ad2b7e18c4c8f1d1f195b24bf71eee738",
    "750fdd6bc50ca8330816f8a7554434fb3b0a5c068f0427b7c47c8ecce78f3457",
]
