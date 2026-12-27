"""Delivery receipts survive rework, old writers and simultaneous sessions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Event

import pytest

from agent.cli import sessions
from agent.runtime.peer_link import PeerError, PeerLink
from agent.runtime.work_items import WorkItems
from agent.ui.queries import query


@pytest.fixture
def exchange(tmp_path, monkeypatch):
    db = tmp_path / "peers.db"
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    monkeypatch.setenv("ASTRA_PEER_DB", str(db))
    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path / "sessions")
    thread = sessions.session_path("personal")
    manager, worker = PeerLink(db), PeerLink(db)
    manager.join("personal", "Lyra", path=thread, conversation="personal")
    worker.join("work", "project", path=thread.with_name("work.json"), conversation="work", workspace=str(tmp_path))
    item = WorkItems(db, thread=thread).save(title="report", goal="check references")
    task = manager.send("Write a report", to="project", item_id=item["item_id"])["task_id"]
    assert worker.claim_inbox()
    return manager, worker, task


def detail(task, delivery_id=None):
    return query({"method": "today_task", "params": {"task_id": task, "delivery_id": delivery_id}})


def complete(manager, worker, task, body="D1"):
    worker.update(task, "completed", body)
    [message] = manager.claim_inbox()
    assert message["body"] == body
    return detail(task)


def test_a_bare_task_id_cannot_accept_a_delivery(exchange):
    m, w, task = exchange
    complete(m, w, task)
    with pytest.raises(PeerError):
        m.update(task, "accepted", "I saw an old version")
    with pytest.raises(PeerError):
        m.send("wrong result", task_id=task)
    assert not w.has_mail() and detail(task)["state"] == "to-check"


@pytest.mark.parametrize("original", ["main", "b" * 32])
def test_a_return_requires_the_original_reply_version_not_another_open_branch(exchange, tmp_path, original):
    from agent.runtime.conversation_branches import branch_scope

    manager, worker, _ = exchange
    worker.leave()
    path = tmp_path / "sessions/project.json"

    def join(branch):
        worker.join(branch_scope(path, branch), "project", conversation="project", path=path, workspace=str(tmp_path))

    join(original)
    task = manager.send("Check the table", to=worker.peer_id)["task_id"]
    assert worker.claim_inbox()
    report = complete(manager, worker, task)
    worker.leave()
    join("a" * 32)
    args = dict(task_id=task, version=report["version"], operation_id="return")
    with pytest.raises(PeerError, match="different reply version"):
        manager.send("fix row one", **args)
    assert not worker.has_mail() and detail(task)["version"] == report["version"]
    worker.leave()
    # An identically named conversation in a different folder is independent.
    other = PeerLink(manager.path)
    other.join("project", "other project", conversation="project", path=tmp_path / "other/project.json")
    with pytest.raises(PeerError, match="not open"):
        manager.send("fix row one", **args)
    join(original)
    manager.send("fix row one", **args)
    assert [r["body"] for r in worker.claim_inbox()] == ["fix row one"]
    assert not other.has_mail()


def test_each_return_and_review_is_bound_to_the_actual_delivery(exchange):
    m, w, task = exchange
    first = complete(m, w, task)
    assert first["number"] == 1
    v1 = first["version"]
    args = dict(task_id=task, version=v1, operation_id="return-one")
    answer = m.send("missing references", **args)
    assert m.send("missing references", **args) == answer
    with pytest.raises(PeerError):
        m.send("different text", **args)
    assert [r["body"] for r in w.claim_inbox()] == ["missing references"]
    m.send("more detail", task_id=task, version=detail(task)["version"])
    with pytest.raises(PeerError, match="unread"):
        w.update(task, "completed", "not final")
    w.claim_inbox()
    second = complete(m, w, task, "D2")
    assert second["number"] == 2 and second["version"] != v1
    assert [d["id"] for d in second["deliveries"]] == [first["delivery_id"], second["delivery_id"]]
    with pytest.raises(PeerError):
        m.update(task, "accepted", "reviewed D1", version=v1)
    with pytest.raises(PeerError):
        m.send("old request", task_id=task, version=v1)
    assert not w.has_mail() and detail(task)["state"] == "to-check"
    approval = dict(version=second["version"], operation_id="accept-two")
    result = m.update(task, "accepted", "verified D2", **approval)
    assert result == m.update(task, "accepted", "verified D2", **approval)
    assert detail(task)["review"] == "verified D2"
    old = detail(task, first["delivery_id"])
    assert old["state"] == "returned" and old["report"] == "D1" and not old.get("version")
    assert old["decision"]["reason"] == "missing references" and old["latest_delivery_id"] == second["delivery_id"]
    assert [entry["text"] for entry in second["instructions"]] == ["Write a report", "missing references", "more detail"]


def test_an_old_sql_writer_cannot_decide_or_reopen_guarded_work(exchange):
    m, w, task = exchange
    complete(m, w, task)
    with closing(sqlite3.connect(m.path)) as db:
        for sql in ("accepted_at=1, review='older client'", "state='working', messages=messages+1"):
            with pytest.raises(sqlite3.IntegrityError), db:
                db.execute("UPDATE peer_tasks SET " + sql + " WHERE task_id=?", (task,))
    assert detail(task)["state"] == "to-check"


def test_offline_return_does_not_dispose_of_the_report(exchange):
    m, w, task = exchange
    first = complete(m, w, task)
    w.leave()
    with pytest.raises(PeerError):
        m.send("missing", task_id=task, version=first["version"])
    assert detail(task) == {**first, "session_status": "closed"}


def test_racing_review_and_return_commit_only_once(exchange):
    m, w, task = exchange
    version = complete(m, w, task)["version"]

    def submit(accept):
        try:
            if accept:
                return m.update(task, "accepted", "checked", version=version)
            return m.send("redo", task_id=task, version=version)
        except PeerError:
            return None

    with ThreadPoolExecutor(2) as threads:
        results = list(threads.map(submit, [True, False]))
    assert sum(bool(r) for r in results) == 1
    assert len(w.claim_inbox()) == (0 if results[0] else 1)
    with closing(sqlite3.connect(m.path)) as db:
        assert db.execute("SELECT count(*) FROM peer_decisions WHERE task_id=?", (task,)).fetchone()[0] == 1


@pytest.mark.parametrize("operation_id", ["same-button", ""])
@pytest.mark.parametrize("pause_after", ["receipt", "preflight"])
def test_interleaved_retries_return_the_single_committed_receipt(exchange, monkeypatch, operation_id, pause_after):
    from agent.runtime.peer_deliveries import Operation

    m, w, task = exchange
    args = dict(task_id=task, version=complete(m, w, task)["version"], operation_id=operation_id)
    checked, resume = Event(), Event()
    target, method = (Operation, "replay") if pause_after == "receipt" else (PeerLink, "preflight")
    check = getattr(target, method)

    def pause(*args):
        result = check(*args)
        if not checked.is_set():
            assert result is None
            checked.set()
            assert resume.wait(10)
        return result

    monkeypatch.setattr(target, method, pause)
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(m.send, "redo", **args)
        try:
            assert checked.wait(5)
            receipt = m.send("redo", **args)
        finally:
            resume.set()
        assert waiting.result(timeout=5) == receipt
    assert m.send("redo", **args) == receipt
    with pytest.raises(PeerError):
        m.send("different", **args)
    assert [r["body"] for r in w.claim_inbox()] == ["redo"]
    with closing(sqlite3.connect(m.path)) as db:
        assert db.execute("SELECT count(*) FROM peer_decisions WHERE task_id=?", (task,)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM peer_operations WHERE task_id=?", (task,)).fetchone()[0] == 1


def test_retry_replays_the_answer_even_if_the_worker_already_stopped_again(exchange, monkeypatch):
    m, w, task = exchange
    w.update(task, "input-required", "which sample?")
    [question] = m.claim_inbox()
    args = dict(task_id=task, version=question["version"], operation_id="answer")
    checked, resume = Event(), Event()
    original = m._unheard_stop

    def pause(db, row, *, consume=True):
        if not consume and not checked.is_set():
            checked.set()
            assert resume.wait(10)
        return original(db, row, consume=consume)

    monkeypatch.setattr(m, "_unheard_stop", pause)
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(m.send, "blue", **args)
        try:
            assert checked.wait(5)
            receipt = m.send("blue", **args)
            assert [r["body"] for r in w.claim_inbox()] == ["blue"]
            assert w.stop_unfinished([task], "interrupted after answering")
        finally:
            resume.set()
        assert waiting.result(timeout=5) == receipt
    assert not w.has_mail()
    [stop] = m.claim_inbox()
    assert "interrupted after answering" in stop["body"]


def test_attempts_follow_the_delivery_not_the_number_of_calls(exchange):
    from agent.runtime.peer_deliveries import Attempt

    m, w, task = exchange
    first = w.begin_attempt(task, "run1", "new")
    m.send("include PDF", task_id=task, version=detail(task)["version"])
    with pytest.raises(PeerError, match="unread"):
        w.update(task, "completed", "not final", attempt=Attempt(first, 4.5, 0.0, ("Denied operation",)))
    assert not detail(task)["deliveries"]
    w.claim_inbox()
    second = w.begin_attempt(task, "run2", "resumed")
    latest = Attempt(second, 1.0, None, ())
    receipt = w.update(task, "completed", "two calls", attempt=latest)
    assert w.update(task, "completed", "two calls", attempt=latest) == receipt
    assert len(m.claim_inbox()) == 1
    report = detail(task)
    assert report["number"] == 1 and len(report["attempts"]) == 2
    one, two = report["attempts"]
    assert (one["seconds"], one["cost"], one["currency"], one["status"]) == (4.5, 0, "USD", "continued")
    assert two["cost"] is None and two["recovery"] == "resumed" and two["status"] == "completed"
    m.send("rework", task_id=task, version=report["version"])
    w.claim_inbox()
    assert not detail(task)["attempts"]
    assert detail(task, report["delivery_id"])["attempts"] == report["attempts"]


def test_rollback_between_inserting_a_return_and_publishing_it(exchange):
    m, w, task = exchange
    first = complete(m, w, task)
    with closing(sqlite3.connect(m.path)) as db, db:
        db.execute("CREATE TRIGGER stop_return BEFORE UPDATE ON peer_tasks BEGIN SELECT RAISE(ABORT,'cut'); END")
    with pytest.raises(sqlite3.IntegrityError):
        m.send("missing", task_id=task, version=first["version"])
    assert detail(task) == first and not w.has_mail()
    with closing(sqlite3.connect(m.path)) as db:
        for table in ("peer_decisions", "peer_operations"):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE task_id=?", (task,)).fetchone()


def test_a_review_request_has_no_authority_and_is_bound_to_one_report(exchange):
    m, w, task = exchange
    first = complete(m, w, task)
    version = first["version"]
    with pytest.raises(PeerError):
        w.request_review(task, version, "wrong")
    m.request_review(task, version, "one")
    m.request_review(task, version, "one")
    m.request_review(task, version, "from-phone")
    assert detail(task)["state"] == "to-check" and not w.has_mail()
    review = m.take_review()
    assert review["version"] == version and review["body"] == "D1"
    assert m.take_review() is None
    m.send("fix", task_id=task, version=version)
    w.claim_inbox()
    second = complete(m, w, task, "D2")
    m.request_review(task, second["version"], "newer")
    m.update(task, "accepted", "checked", version=second["version"])
    assert m.take_review() is None


def test_retries_can_be_looked_up_before_reopening_a_worker(exchange):
    from agent.runtime.peer_deliveries import Operation
    m, w, task = exchange
    first = complete(m, w, task)
    op = Operation(task, first["version"], "send", "fix", "id-one")
    assert m.preflight(op) is None
    sent = m.send(op.text, task_id=task, version=op.version, operation_id=op.operation_id)
    w.claim_inbox()
    complete(m, w, task, "D2")
    w.leave()
    assert m.preflight(op) == sent
    with pytest.raises(PeerError):
        m.preflight(Operation(task, op.version, "send", "different", "id-two"))


def test_previous_worker_cannot_report_after_another_has_taken_new_instructions(exchange):
    m, first, task = exchange
    current = complete(m, first, task)
    m.send("change the scope", task_id=task, version=current["version"])
    new = PeerLink(first.path)
    new.join("work", "project", conversation="work", path=first.path.parent / "sessions/work.json",
             workspace=str(first.path.parent))
    assert new.claim_inbox()
    with pytest.raises(PeerError):
        first.update(task, "completed", "repeat of D1")
    new.update(task, "completed", "new report")
    assert detail(task)["report"] == "new report"


def test_an_older_reader_cannot_consume_the_delivery_or_post_a_supplement(exchange):
    m, w, task = exchange
    w.update(task, "completed", "D1")
    with closing(sqlite3.connect(m.path)) as db:
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("UPDATE peer_messages SET delivered_at=123 WHERE task_id=? AND state='completed'", (task,))
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("INSERT INTO peer_messages(message_id,task_id,sender,sender_name,recipient,body,created_at) "
                       "VALUES ('old',?,?,'Lyra',?,'start again',1)", (task, m.peer_id, w.peer_id))
    assert len(m.claim_inbox()) == 1 and not w.has_mail()


def reopen(worker, workspace=None):
    root = worker.path.parent
    worker.join("work", "project", path=root / "sessions/work.json", conversation="work",
                workspace=str(workspace or root))


@pytest.mark.parametrize("restart", [True, False], ids=["new-process", "switch-back"])
def test_project_resumes_already_read_work_after_rejoining(exchange, restart):
    m, w, task = exchange
    w.update(task, "working", "started")
    if restart:
        with closing(sqlite3.connect(m.path)) as db, db:
            db.execute("UPDATE peers SET pid=-1 WHERE peer_id=?", (w.peer_id,))
        w = PeerLink(m.path)
    else:
        w.leave()
    reopen(w)
    assert not w.has_mail()
    assert not w.finish_unreported([task], "ordinary reply to the person")
    w.update(task, "completed", "continued in the project")
    assert detail(task)["report"] == "continued in the project"


def test_rejoining_does_not_mark_supplements_read(exchange):
    m, w, task = exchange
    m.send("add Linux", task_id=task, version=detail(task)["version"])
    w.leave()
    reopen(w)
    with pytest.raises(PeerError, match="unread"):
        w.update(task, "completed", "Windows only")
    assert [r["body"] for r in w.claim_inbox()] == ["add Linux"]
    complete(m, w, task, "both platforms")


@pytest.mark.parametrize("accept", [True, False], ids=["accept", "return"])
def test_relocated_project_keeps_frozen_delivery_and_can_continue(exchange, tmp_path, accept):
    m, w, task = exchange
    first = complete(m, w, task)
    w.leave()
    folder = tmp_path / "renamed"
    folder.mkdir()
    reopen(w, folder)
    ref = detail(task)["version"]
    assert detail(task)["workspace"] == first["workspace"]
    if accept:
        m.update(task, "accepted", "verified D1", version=ref)
        assert detail(task)["review"] == "verified D1"
    else:
        with pytest.raises(PeerError):
            m.send("stale destination", task_id=task, version=first["version"])
        m.send("more detail", task_id=task, version=ref)
        assert [r["body"] for r in w.claim_inbox()] == ["more detail"]
        assert complete(m, w, task, "D2")["workspace"] == str(folder)
        assert detail(task, first["delivery_id"])["workspace"] == first["workspace"]


def test_fresh_confirmation_after_an_unfinished_review(exchange):
    m, w, task = exchange
    ref = complete(m, w, task)["version"]
    m.request_review(task, ref, "first")
    assert m.take_review()["version"] == ref
    m.request_review(task, ref, "first")
    assert m.take_review() is None
    m.request_review(task, ref, "again")
    m.request_review(task, ref, "also-from-phone")
    assert m.take_review()["version"] == ref
    assert m.take_review() is None


def test_a_delivery_echoes_only_instructions_that_preceded_it(exchange):
    from agent.runtime.peer_link import incoming_prompt
    m, w, task = exchange
    w.update(task, "completed", "D1")
    m.send("use blue", task_id=task, version=detail(task)["version"], operation_id="from-phone")
    m.send("label axes", task_id=task, version=detail(task)["version"])
    assert len(w.claim_inbox()) == 2
    w.update(task, "completed", "D2")
    one, two = m.claim_inbox()
    # What was sent after the first report is told as that, never as something the report had been asked for.
    assert "supplements" not in one and one["followed"] == ["use blue", "label axes"]
    assert incoming_prompt([one], m.peer_id).index("Sent to it after that reply") < incoming_prompt([one], m.peer_id).index("use blue")
    prompt = incoming_prompt([two], m.peer_id)
    assert prompt.index("Write a report") < prompt.index("use blue") < prompt.index("label axes")
    assert "version" not in one and two["version"] == detail(task)["version"]


@pytest.mark.parametrize("reopened", [False, True])
def test_an_unread_stop_must_reach_lyra_even_after_a_button_click(exchange, reopened):
    m, w, task = exchange
    w.stop_unfinished([task], "quota exhausted")
    ref = detail(task)["version"]
    answer = m.send("go on", task_id=task, version=ref, operation_id="from-ui", reopened=reopened)
    assert answer.get("sent") is False and not w.has_mail()
    [notice] = m.claim_inbox()
    assert "quota exhausted" in notice["body"]
    assert m.send("go on", task_id=task, version=ref, operation_id="retry")["state"] == "working"
    assert [r["body"] for r in w.claim_inbox()] == ["go on"]


def test_attempt_cost_stays_with_the_report_after_a_return(exchange):
    from agent.runtime.peer_deliveries import Attempt
    m, w, task = exchange
    run = w.begin_attempt(task, "retry-later", "new")
    w.stop_unfinished([task], "quota", attempt=Attempt(run, 3, 0.5, ()))
    assert m.claim_inbox()
    m.send("go on", task_id=task, version=detail(task)["version"])
    assert w.claim_inbox()
    run = w.begin_attempt(task, "retry-now", "resumed")
    w.update(task, "completed", "D1", attempt=Attempt(run, 5, 1, ()))
    assert m.claim_inbox()
    report = detail(task)
    assert [r["cost"] for r in report["attempts"]] == [0.5, 1]
    m.send("rework", task_id=task, version=report["version"])
    assert not detail(task)["attempts"]
    assert detail(task, report["delivery_id"])["attempts"] == report["attempts"]


def test_supplement_receipt_gives_the_next_version_and_guides_stale_calls(exchange):
    m, w, task = exchange
    ref = detail(task)["version"]
    reply = m.send("first", task_id=task, version=ref)
    assert reply.get("version") == detail(task)["version"] != ref
    with pytest.raises(PeerError, match="peer_list"):
        m.send("second", task_id=task, version=ref)
    m.send("second", task_id=task, version=reply["version"])
    assert m.send("first", task_id=task, version=ref) == reply
    assert [r["body"] for r in w.claim_inbox()] == ["first", "second"]


@pytest.mark.parametrize("action", ["cancel", "take-over", "supplement", "replacement", "new-run"])
def test_a_late_run_cannot_replace_a_newer_instruction_or_owner(exchange, action):
    from agent.runtime.peer_deliveries import Attempt
    m, w, task = exchange
    run = Attempt(w.begin_attempt(task, "lost", "new"), 1, 1, ())
    with closing(sqlite3.connect(m.path)) as db, db:
        db.execute("UPDATE peers SET heartbeat_at=0 WHERE peer_id=?", (w.peer_id,))
    assert m.reclaim([task])
    [stopped] = m.claim_inbox()
    w.heartbeat("idle")
    if action == "cancel":
        m.update(task, "canceled", "done elsewhere", version=stopped["version"])
    elif action == "take-over":
        w.take_over(task)
    elif action == "supplement":
        m.send("new scope", task_id=task, version=stopped["version"])
        assert w.claim_inbox()
    elif action == "replacement":
        reopen(PeerLink(m.path))
    else:
        w.begin_attempt(task, "next", "resumed")
    with pytest.raises(PeerError):
        w.update(task, "completed", "obsolete", attempt=run)
    assert not detail(task)["deliveries"]


def test_a_review_is_released_only_before_admission_and_while_current(exchange):
    m, w, task = exchange
    ref = complete(m, w, task)["version"]
    m.request_review(task, ref, "request")
    first = m.take_review()
    m.release_review(first)
    assert m.take_review() == first
    m.request_review(task, ref, "new-confirmation")
    m.release_review(first)
    assert m.take_review()["version"] == ref
    assert m.take_review() is None
    m.send("change it", task_id=task, version=ref)
    m.release_review(first)
    assert m.take_review() is None


def test_a_long_initial_request_cannot_hide_a_later_correction(exchange):
    from agent.runtime.peer_link import incoming_prompt
    m, w, _ = exchange
    original = "Compare output. " + "details " * 750 + "End of request."
    sent = m.send(original, to="project")
    task = sent["task_id"]
    m.send("Use the second sample.", task_id=task, version=sent["version"], operation_id="user")
    assert len(w.claim_inbox()) == 2
    w.update(task, "completed", "report")
    [result] = m.claim_inbox()
    prompt = incoming_prompt([result], m.peer_id)
    assert "Use the second sample." in prompt and "Compare output." in prompt
    m.request_review(task, result["version"], "check")
    review = incoming_prompt([m.take_review()], m.peer_id, review=True)
    assert original in review and review.count("Use the second sample.") == 1


def test_a_late_failure_closes_the_attempt_after_a_false_loss(exchange):
    from agent.runtime.peer_deliveries import Attempt
    m, w, task = exchange
    run = Attempt(w.begin_attempt(task, "late", "new"), 11, 0.3, ())
    with closing(sqlite3.connect(m.path)) as db, db:
        db.execute("UPDATE peers SET heartbeat_at=0 WHERE peer_id=?", (w.peer_id,))
    assert m.reclaim([task]) and m.claim_inbox()
    assert detail(task)["attempts"][0]["status"] == "unconfirmed"
    w.stop_unfinished([task], "out of quota", attempt=run)
    assert "out of quota" in m.claim_inbox()[0]["body"]
    [attempt] = detail(task)["attempts"]
    assert (attempt["status"], attempt["cost"]) == ("failed", 0.3)
    assert not w.stop_unfinished([task], "same failure", attempt=run) and not m.has_mail()


def test_concurrent_supplements_to_one_version_admit_a_single_winner(exchange):
    m, w, task = exchange
    version = detail(task)["version"]

    def post(index):
        text = f"distinct correction {index}"
        try:
            m.send(text, task_id=task, version=version)
        except PeerError as exc:
            assert "peer_list" in str(exc)
            return None
        return text

    with ThreadPoolExecutor(4) as writers:
        winners = list(filter(None, writers.map(post, range(4))))
    assert len(winners) == 1
    assert [r["body"] for r in w.claim_inbox()] == winners


def test_over_budget_instructions_keep_the_latest_correction_and_full_explicit_review(exchange):
    from agent.runtime.peer_link import MAX_TEXT, incoming_prompt
    m, w, task = exchange
    correction = "Earlier " + "x" * (MAX_TEXT - 8)
    ref = m.send(correction, task_id=task, version=detail(task)["version"])["version"]
    m.send("Latest change.", task_id=task, version=ref)
    assert len(w.claim_inbox()) == 2
    w.update(task, "completed", "report")
    [result] = m.claim_inbox()
    notice = incoming_prompt([result], m.peer_id)
    assert "Earlier corrections omitted" in notice and "Latest change." in notice and correction not in notice
    m.request_review(task, result["version"], "explicit")
    review = incoming_prompt([m.take_review()], m.peer_id, review=True)
    assert correction in review and review.count("Latest change.") == 1


@pytest.mark.parametrize("reply", ["question", "stop", "note", "report"])
def test_every_reply_carries_what_was_added_before_it(exchange, reply):
    from agent.runtime.peer_link import incoming_prompt
    m, w, task = exchange
    m.send("only blue", task_id=task, version=detail(task)["version"], operation_id="from-phone")
    assert w.claim_inbox()
    if reply == "question":
        w.update(task, "input-required", "The template is red. Follow it?")
    elif reply == "stop":
        w.stop_unfinished([task], "quota")
    elif reply == "note":
        w.send("Shall I follow the red template?", task_id=task)
    else:
        w.update(task, "completed", "D1")
    [message] = m.claim_inbox()
    prompt = incoming_prompt([message], m.peer_id)
    assert prompt.index("Write a report") < prompt.index("only blue") and prompt.count("only blue") == 1
    assert message["version"] == detail(task)["version"]


@pytest.mark.parametrize("read", [False, True])
def test_answered_question_reports_current_work_without_a_pending_heading(exchange, read):
    from agent.runtime.peer_link import incoming_prompt

    m, w, task = exchange
    w.update(task, "input-required", "Which format?")
    m.send("Use a PDF", task_id=task, version=detail(task)["version"], operation_id="answer")
    if read:
        assert [row["body"] for row in w.claim_inbox()] == ["Use a PDF"]
    [reply] = m.claim_inbox()
    assert reply["task_state"] == "working"
    prompt = incoming_prompt([reply], m.peer_id)
    assert "· input-required ·" not in prompt and "task now working" in prompt
    assert prompt.index("Which format?") < prompt.index("Use a PDF")
    assert "version" not in reply and "answer a question" not in prompt and "already answered" in prompt


@pytest.mark.parametrize("read_first", [False, True])
def test_later_progress_has_the_answer_but_cannot_reopen_a_question_from_a_previous_batch(exchange, read_first):
    from agent.runtime.peer_link import incoming_prompt

    m, w, task = exchange
    w.update(task, "input-required", "Which units?")
    if read_first:
        [pending] = m.claim_inbox()
        assert "answer a question" in incoming_prompt([pending], m.peer_id)
    answer = m.send("Use kg.", task_id=task, version=detail(task)["version"], operation_id="from-phone")
    assert [msg["body"] for msg in w.claim_inbox()] == ["Use kg."]
    w.update(task, "working", "Converting now")
    if not read_first:
        [old] = m.claim_inbox(limit=1)
        assert "version" not in old and "Use kg." in incoming_prompt([old], m.peer_id)
    [progress] = m.claim_inbox()
    prompt = incoming_prompt([progress], m.peer_id)
    assert prompt.count("Use kg.") == 1 and "already answered" in prompt
    assert answer["version"] not in prompt and "answer a question" not in prompt
    w.update(task, "input-required", "Round the results?")
    [latest] = m.claim_inbox()
    assert latest["version"] == detail(task)["version"]
    assert "answer a question" in incoming_prompt([latest], m.peer_id)


@pytest.mark.parametrize("previous", ["report", "stop"])
def test_returning_a_report_or_restarting_work_does_not_answer_a_question(exchange, previous):
    from agent.runtime.peer_link import incoming_prompt

    m, w, task = exchange
    if previous == "report":
        complete(m, w, task)
    else:
        assert w.stop_unfinished([task], "quota")
        assert m.claim_inbox()
    m.send("Carry on.", task_id=task, version=detail(task)["version"], operation_id="from-phone")
    assert w.claim_inbox()
    w.update(task, "working", "Making progress")
    [progress] = m.claim_inbox()
    assert progress["version"] == detail(task)["version"]
    assert "already answered" not in incoming_prompt([progress], m.peer_id)


def test_a_question_the_person_already_answered_is_not_open_again(exchange):
    from agent.runtime.peer_link import incoming_prompt
    m, w, task = exchange
    w.update(task, "input-required", "The template is red. Follow it?")
    m.send("No, only blue", task_id=task, version=detail(task)["version"], operation_id="from-phone")
    assert [r["body"] for r in w.claim_inbox()] == ["No, only blue"]
    w.update(task, "input-required", "With a caption?")
    first, second = m.claim_inbox()

    # Alone, the first one tells the answer and asks for none. It gives no reference to act with.
    prompt = incoming_prompt([first], m.peer_id)
    assert prompt.index("Follow it?") < prompt.index("No, only blue") and "answer a question" not in prompt
    assert "version" not in first and detail(task)["version"] not in prompt
    with pytest.raises(PeerError, match="peer_list"):
        m.send("Follow the template", task_id=first["task_id"])
    assert not w.has_mail()

    # The second is still open, with the answer to the first among what was asked for.
    prompt = incoming_prompt([second], m.peer_id)
    assert "No, only blue" in prompt and "answer a question" in prompt
    combined = incoming_prompt([first, second], m.peer_id)
    assert combined.count("· input-required ·") == 1 and "task now input-required" in combined
    assert "is not waiting for you" not in combined
    assert second["version"] == detail(task)["version"]
    m.send("Yes", task_id=task, version=second["version"])
    assert [r["body"] for r in w.claim_inbox()] == ["Yes"]


def test_a_report_the_person_already_returned_is_not_checked_again(exchange):
    from agent.runtime.peer_link import incoming_prompt
    m, w, task = exchange
    w.update(task, "completed", "D1")
    m.send("add sources", task_id=task, version=detail(task)["version"], operation_id="from-desktop")
    [report] = m.claim_inbox()
    prompt = incoming_prompt([report], m.peer_id)
    assert "add sources" in prompt and "own claim" not in prompt and "version" not in report


def test_an_answer_that_used_the_last_message_is_not_told_as_an_open_task_at_its_limit(exchange, monkeypatch):
    from agent.runtime import peer_link
    m, w, task = exchange
    monkeypatch.setattr(peer_link, "MAX_TASK_MESSAGES", 3)
    w.update(task, "input-required", "Follow the template?")
    m.send("No", task_id=task, version=detail(task)["version"], operation_id="from-phone")
    prompt = peer_link.incoming_prompt(m.claim_inbox(), m.peer_id)
    assert "message limit" not in prompt and "\nNo\n" in prompt


def test_a_stop_heard_while_sending_tells_what_the_person_had_added(exchange):
    m, w, task = exchange
    ref = m.send("only blue", task_id=task, version=detail(task)["version"], operation_id="from-phone")["version"]
    assert w.claim_inbox()
    w.stop_unfinished([task], "quota")
    told = m.send("go on", task_id=task, version=ref)
    assert told["sent"] is False and told["next"].index("quota") < told["next"].index("only blue")
    assert not m.has_mail() and not w.has_mail()


@pytest.mark.parametrize("when", ["before", "between", "after"])
def test_batch_shows_a_correction_once_on_the_right_side_of_progress(exchange, when):
    from agent.runtime.peer_link import incoming_prompt

    m, w, task = exchange
    correction = "BLUE ONLY " + "保留原有坐标轴。" * 800
    for i in range(6):
        if i == {"before": 0, "between": 2, "after": 5}[when]:
            m.send(correction, task_id=task, version=detail(task)["version"], operation_id="phone")
            assert [r["body"] for r in w.claim_inbox()] == [correction]
        if i < 5:
            w.update(task, "working", f"Step {i}")
    w.update(task, "completed", "Final report")
    batch = m.claim_inbox()
    assert len(batch) == 6
    goals = {batch[0]["item_id"]: "check references"}
    prompt = incoming_prompt(batch, m.peer_id, goals)
    assert prompt.count(correction) == 1
    assert prompt.count("What you had asked for: Write a report") == 1
    assert prompt.count("check references") == 1
    assert all(prompt.count(f"Step {i}") == 1 for i in range(5))
    if when == "between":
        assert prompt.index("Step 1") < prompt.index(correction) < prompt.index("Step 2")
    if when == "after":
        assert prompt.index("Step 4") < prompt.index(correction) < prompt.index("Final report")
    assert batch[-1]["version"] in prompt and "own claim" in prompt
    # A standalone message still has all of its context. Building the prompt is non-destructive.
    assert correction in incoming_prompt([batch[-1]], m.peer_id)
    assert incoming_prompt(batch, m.peer_id, goals) == prompt


def test_batch_preserves_distinct_sends_and_keeps_their_task_and_delivery_boundaries(exchange):
    from agent.runtime.peer_link import incoming_prompt

    m, w, first = exchange
    second = m.send("Other chart", to="project")["task_id"]
    w.claim_inbox()
    text = "keep the original title"

    def add(task, key):
        m.send(text, task_id=task, version=detail(task)["version"], operation_id=key)
        assert [r["body"] for r in w.claim_inbox()] == [text]

    add(first, "a")
    w.update(first, "completed", "First draft")
    add(second, "b")
    w.update(second, "working", "Other progress")
    add(first, "c")
    w.update(first, "completed", "Second draft")
    w.update(second, "input-required", "Which legend?")
    batch = m.claim_inbox()
    prompt = incoming_prompt(batch, m.peer_id)
    assert prompt.count(text) == 3  # two distinct instructions on the first task, one on the second
    assert prompt.index("First draft") < prompt.index("Other progress") < prompt.index("Second draft")
    assert prompt.index("Second draft") < prompt.index("Which legend?")
    assert "version" not in batch[0]
    assert batch[2]["version"] in prompt and batch[3]["version"] in prompt
    assert incoming_prompt([batch[2]], m.peer_id).count(text) == 2


def test_batch_shares_the_correction_budget_across_tasks_without_losing_access_to_full_text(exchange):
    from agent.runtime.peer_link import MAX_TEXT, incoming_prompt

    m, w, first = exchange
    second = m.send("Other chart", to="project")["task_id"]
    w.claim_inbox()
    for task, char in ((first, "甲"), (second, "乙")):
        text = char * (MAX_TEXT * 3 // 4)
        m.send(text, task_id=task, version=detail(task)["version"])
        assert w.claim_inbox()[0]["body"] == text
        w.update(task, "completed", f"Report for {char}")
    batch = m.claim_inbox()
    prompt = incoming_prompt(batch, m.peer_id)
    assert prompt.count("甲") + prompt.count("乙") - 2 <= MAX_TEXT
    assert "peer_list" in prompt and "omitted" in prompt
    for reply, char in zip(batch, ("甲", "乙"), strict=True):
        task = reply["task_id"]
        assert reply["version"] in prompt and f"Report for {char}" in prompt
        m.request_review(task, reply["version"], "check-" + char)
        full = incoming_prompt([m.take_review()], m.peer_id, review=True)
        assert char * (MAX_TEXT * 3 // 4) in full


@pytest.mark.parametrize("latest", ["working", "note", "question"])
def test_batch_only_invites_an_answer_to_a_new_pending_question(exchange, latest):
    from agent.runtime.peer_link import incoming_prompt

    m, w, task = exchange
    w.update(task, "input-required", "Should the chart be red?")
    m.send("Use blue.", task_id=task, version=detail(task)["version"], operation_id="mobile")
    assert w.claim_inbox()
    if latest == "note":
        w.send("Drawing now.", task_id=task)
    elif latest == "working":
        w.update(task, "working", "Drawing now.")
    else:
        w.update(task, "input-required", "Include dates?")
    old, new = m.claim_inbox()
    prompt = incoming_prompt([old, new], m.peer_id)
    ref = detail(task)["version"]
    assert "version" not in old and "Do not answer" in prompt
    if latest == "question":
        assert "Include dates?" in prompt and "answer a question" in prompt
        assert prompt.count(ref) == 1 and new["version"] == ref
    else:
        assert "Drawing now." in prompt and "answer a question" not in prompt
        assert ref not in prompt
    assert prompt.count("Use blue.") == 1


@pytest.mark.parametrize("state", ["unread", "closed", "canceled", "unrelated"])
def test_later_mail_never_proves_that_work_resumed(exchange, state):
    from agent.runtime.peer_link import CLOSED_BEFORE_START, incoming_prompt

    m, w, task = exchange
    w.update(task, "input-required", "Which branch?")
    text = "also test Windows" if state == "unrelated" else "use dev"
    sent = m.send(text, task_id=task, version=detail(task)["version"],
                  operation_id="" if state == "unrelated" else "from-phone")
    assert w.has_mail()
    if state == "closed":
        w.leave()
        assert m.reclaim([task])
    elif state == "canceled":
        m.update(task, "canceled", "No longer needed", version=sent["version"])
    batch = m.claim_inbox()
    prompt = incoming_prompt(batch, m.peer_id)
    assert "It went on" not in prompt and "is not waiting for you" not in prompt
    assert "version" not in batch[0] and prompt.count(text) == 1 and "Do not answer" in prompt
    if state == "closed":
        assert CLOSED_BEFORE_START in prompt and "A task that stopped" in prompt
    elif state == "canceled":
        assert "canceled" in prompt
    else:
        assert w.has_mail() and "peer_list" in prompt


def test_batch_question_guidance_belongs_to_its_own_task_even_with_unrelated_progress(exchange):
    from agent.runtime.peer_link import incoming_prompt

    m, w, first = exchange
    second = m.send("Check the totals", to="project")["task_id"]
    assert w.claim_inbox()
    w.update(first, "input-required", "Which units?")
    m.send("Use kg.", task_id=first, version=detail(first)["version"], operation_id="mobile")
    assert w.claim_inbox()
    w.update(first, "working", "Converting.")
    w.update(second, "input-required", "Round the numbers?")
    w.update(first, "working", "Converted.")
    batch = m.claim_inbox()
    prompt = incoming_prompt(batch, m.peer_id)
    assert detail(first)["version"] not in prompt and prompt.count("Use kg.") == 1
    assert prompt.index("Round the numbers?") < prompt.index("answer a question with peer_send") < prompt.index("Converted.")
    m.send("Yes.", task_id=second, version=batch[2]["version"])
    assert [r["body"] for r in w.claim_inbox()] == ["Yes."]


def test_batch_orders_the_answer_before_a_later_stop_heard_during_a_send(exchange):
    m, w, task = exchange
    w.update(task, "input-required", "Which file?")
    ref = m.send("Use book.csv", task_id=task, version=detail(task)["version"], operation_id="phone")["version"]
    assert w.claim_inbox()
    assert w.stop_unfinished([task], "quota")
    told = m.send("go on", task_id=task, version=ref)
    assert told["sent"] is False and not m.has_mail() and not w.has_mail()
    text = told["next"]
    assert text.index("Which file?") < text.index("Use book.csv") < text.index("quota")
    assert "Do not answer" in text and text.count("Use book.csv") == 1


@pytest.mark.parametrize("legacy_guard", [False, True])
def test_queued_progress_keeps_the_unclaimed_request_and_delivery_revision(tmp_path, legacy_guard):
    from test_peer_link import make_pair

    manager, worker, clock = make_pair(tmp_path, personal=True)
    task = manager.send("Check the layout", to=worker.peer_id)["task_id"]
    with closing(sqlite3.connect(manager.path)) as db:
        if legacy_guard:
            # Previous installations allowed only these two non-advancing transitions.
            with db:
                db.execute("DROP TRIGGER peer_delivery_guard")
                db.execute("""CREATE TRIGGER peer_delivery_guard BEFORE UPDATE OF messages,state ON peer_tasks
                    WHEN OLD.versioned=1 AND NEW.revision!=OLD.revision+1 AND NOT (
                        OLD.state!='completed' AND NEW.state IN ('working','input-required') AND NEW.revision=OLD.revision
                        AND NEW.requirements=OLD.requirements AND NEW.current_delivery=OLD.current_delivery
                        AND NEW.accepted_at IS NULL)
                    BEGIN SELECT RAISE(ABORT,'This task needs a delivery-aware Astra.'); END""")
            PeerLink(manager.path, site="mac", clock=clock)

        def stored():
            return db.execute("SELECT state, revision, requirements, current_delivery, messages "
                              "FROM peer_tasks WHERE task_id=?", (task,)).fetchone()

        initial = stored()
        assert initial[0] == "submitted"
        # No corresponding message, even though this update would leave the state alone.
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("UPDATE peer_tasks SET messages=messages+1 WHERE task_id=?", (task,))
        worker.send("Queued for review", task_id=task)
        assert stored() == (*initial[:-1], initial[-1] + 1)
        assert [row["body"] for row in manager.claim_inbox()] == ["Queued for review"]
        assert [row["body"] for row in worker.claim_inbox()] == ["Check the layout"]
        assert not worker.claim_inbox() and not manager.claim_inbox()
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("UPDATE peer_tasks SET state='submitted', messages=messages+1 WHERE task_id=?", (task,))
        assert stored()[0] == "working"
