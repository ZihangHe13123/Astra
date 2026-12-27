"""Read through the UI protocol, with real ledger boundaries and untrusted per-attempt files."""
import json
import sqlite3

import pytest

from agent.cli import sessions
from agent.runtime.peer_deliveries import Attempt
from agent.runtime.peer_link import PeerLink
from agent.ui.queries import query
from agent.ui.today import task_detail


@pytest.fixture
def attempt(tmp_path, monkeypatch):
    home = tmp_path / "state"
    db = home / "peers.db"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("ASTRA_PEER_DB", str(db))
    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path / "sessions")
    manager, worker = PeerLink(db), PeerLink(db)
    manager.join("personal", "Lyra", path=sessions.session_path("personal"))
    worker.agent = "antigravity"
    folder = "antigravity_a0b1c2d3e4f5"
    worker.join(folder, "Antigravity", workspace="/private/fixture")
    task = manager.send("Review", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    key = worker.begin_attempt(task, "a" * 32, "new")
    output = home / "external-agents" / folder / "001.stdout"
    output.parent.mkdir(parents=True)
    output.write_bytes(line(type="attempt", id=key))
    return manager, worker, task, key, output


def line(**values):
    return json.dumps(values).encode() + b"\n"


def step(call, at, status="started", category="read", **extra):
    return line(type="step", call=call, at=at, status=status, category=category, **extra)


def report(task, **params):
    return query({"method": "today_task", "params": {"task_id": task, **params}})


def test_query_pairs_out_of_order_and_repeated_calls_ignores_unfinished_lines_and_heartbeats(attempt):
    manager, worker, task, key, output = attempt
    end = step(2, 31, "returned")
    with output.open("ab") as f:
        f.write(step(1, 12, "returned") + step(1, 13) + step(2, 14, file="notes.md", body="PRIVATE_TEXT")
                + step(3, 15, category="command") + step(1, 16, "returned") + end[:-1])
    def progress():
        return report(task)["attempts"][0]["progress"]
    live = progress()
    assert (live["running"], live["returned"], live["last_at"]) == (2, 1, 15)
    assert live["current"]["category"] == "command"
    assert "PRIVATE" not in str(live) and "call" not in str(live)
    worker.heartbeat("busy")
    assert progress() == live
    with output.open("ab") as f:
        f.write(end[-1:] + step(2, 48, "returned") + step(3, 49, "started"))
    assert (progress()["returned"], progress()["last_at"]) == (2, 31)
    assert "progress" not in task_detail(manager.path.parent, task)["attempts"][0]
    assert not manager.has_mail()
    with sqlite3.connect(manager.path) as db:
        assert "PRIVATE" not in "".join(db.iterdump()) and "notes.md" not in "".join(db.iterdump())
    version = manager.tasks()[0]["version"]
    manager.update(task, "canceled", "Withdrawn", version=version)
    assert not progress()["running"] and progress()["steps"][1]["status"] == "unknown"


def test_last_twenty_are_scoped_to_the_selected_delivery_and_counts_include_older_steps(attempt):
    manager, worker, task, key, output = attempt
    with output.open("ab") as f:
        for i in range(1, 29):
            f.write(step(i, i, "returned", file=f"{i}.txt"))
    worker.update(task, "completed", "First", attempt=Attempt(key, 1, 0, ()))
    manager.claim_inbox()
    first = report(task)
    history = first["attempts"][0]["progress"]
    assert history["returned"] == 28
    assert [i["file"] for i in history["steps"]] == [f"{i}.txt" for i in range(9, 29)]
    assert key not in json.dumps(first)
    manager.send("Again", task_id=task, version=first["version"])
    worker.claim_inbox()
    again = worker.begin_attempt(task, "b" * 32, "resumed")
    output.with_name("002.stdout").write_bytes(line(type="attempt", id=again) + step(1, 49, category="write"))
    assert report(task)["attempts"][0]["progress"]["current"]["category"] == "write"
    assert report(task, delivery_id=first["delivery_id"])["attempts"] == first["attempts"]


@pytest.mark.parametrize("bad", [
    b'{"type":"step","call":', pytest.param(b'x' * 200_000 + b'\n', id="oversized-record"),
    step(1, 2, file="/private/x/SECRET.md"),
    step(1, 2, category="SECRET"), step(1, float("nan")), step(None, 12), step(2, 12, file=".env"),
    step(1, 2, status="SECRET"), step(1, 1, file="x\\u202epdf.txt"), step(1, 2, file="secret_key.txt"),
])
def test_corrupt_records_cannot_change_the_report_or_publish_unfiltered_fields(attempt, bad):
    _, worker, task, key, output = attempt
    worker.update(task, "completed", "Intact", attempt=Attempt(key, 1, 0, ()))
    with output.open("ab") as f:
        f.write(bad)
    result = report(task)
    assert "SECRET" not in str(result) and "secret_key" not in str(result) and ".env" not in str(result)
    assert result["report"] == "Intact" and result["attempts"][0]["cost"] == 0
    assert "progress" not in result["attempts"][0] or "file" not in result["attempts"][0]["progress"]["steps"][0]


def test_long_readable_filenames_survive_both_filters_without_exposing_opaque_names(attempt):
    from agent.runtime.external_progress import Progress

    _, _, task, _, output = attempt
    names = ["memory_consolidation_preferences.py", "external-command-runner-configuration.md", "task-command-execution-preview.md"]
    hidden = ["a" * 32 + ".txt", "access_token_for_command_runner_tests.json", "sk-proj-" + "xY7_" * 9 + ".txt",
              "d848f19e-52ba-4f3f-9709-155fb1c75ded.log"]
    with output.open("ab") as f:
        progress = Progress(lambda **values: f.write(line(**values)))
        for index, name in enumerate(names + hidden):
            progress.step(str(index), "returned", "read", path="/private/fixture/" + name)
    saved = output.read_text()
    assert all(name in saved for name in names) and not any(name in saved for name in hidden)
    steps = report(task)["attempts"][0]["progress"]["steps"]
    assert [s["file"] for s in steps if "file" in s] == names


def test_files_need_the_right_identity_and_a_regular_local_file(attempt):
    manager, worker, task, key, output = attempt
    for header in (b"", line(type="attempt", id="b"*32), line(session="old")):
        output.write_bytes(header + step(1, 5))
        assert "progress" not in report(task)["attempts"][0]
    target = output.parent.parent / "outside"
    target.write_bytes(line(type="attempt", id=key) + step(1, 10))
    output.unlink()
    try:
        output.symlink_to(target)
    except OSError:
        pytest.skip("Symlinks unavailable")
    assert "progress" not in report(task)["attempts"][0]

def test_one_page_budget_across_continuations_and_no_duplicate_parent_in_parallel_count(attempt):
    from agent.runtime.peer_link import PeerError

    manager, worker, task, key, output = attempt
    with output.open("ab") as f:
        for i in range(1, 17):
            f.write(step(i, i, "returned"))
    manager.send("Also include tests", task_id=task, version=report(task)["version"])
    with pytest.raises(PeerError, match="unread"):
        worker.update(task, "completed", "not handed back", attempt=Attempt(key, 3, .15, ()))
    worker.claim_inbox()
    second = worker.begin_attempt(task, "c" * 32, "resumed")
    new = output.with_name("002.stdout")
    with new.open("wb") as f:
        f.write(line(type="attempt", id=second))
        for i in range(1, 12):
            f.write(step(i, 100 + i, "returned"))
        f.write(step(12, 112, "launched", "agent", child=1))
        f.write(step(13, 113, "requested", "read", child=1))
    old, active = report(task)["attempts"]
    assert old["status"] == "continued"
    assert old["progress"]["returned"] == 16 and len(old["progress"]["steps"]) == 7
    assert len(active["progress"]["steps"]) == 13 and active["progress"]["running"] == 1
    assert active["progress"]["current"]["category"] == "read"
    worker.update(task, "completed", "final", attempt=Attempt(second, 5, .3, ()))
    old, done = report(task)["attempts"]
    assert not done["progress"]["running"]
    assert [s["status"] for s in done["progress"]["steps"][-2:]] == ["launched", "unknown"]
