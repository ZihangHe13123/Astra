"""What a settings change ends, what it keeps, and what the person is told about it."""

import asyncio
import json
import time

import pytest

from agent.cli import connections, followup_preferences as prefs, memory_consolidation_preferences as memory
from agent.cli.jobs_commands import execute_jobs_command, job_model_key
from agent.cli.jobs_worker import run_check
from agent.runtime.followups import suggestion_archive, suggestions
from agent.runtime.followups.assistance import _limited
from agent.runtime.followups.delivery import fire_due
from agent.runtime.followups.research import DISABLED, UNAUTHORIZED
from agent.runtime.followups.view import item_view
from test_followup_delivery import deliver as deliver_checks
from test_followup_planner import Script, run_plan
from test_followup_research_delivery import research_item
from test_followup_storage import DAY
from test_persistent_jobs_worker import provider as provider  # noqa: F401
from test_proactive_assistance import claim, home as home, propose, worker
from test_proactive_suggestions import make_offer


def second():
    return job_model_key("second")


@pytest.fixture
def cloud(home, monkeypatch):
    """Both models need a grant now. The loopback address stands in for a cloud one."""
    def switch():
        monkeypatch.setattr(connections, "is_local_url", lambda _: False)
        monkeypatch.chdir(home.jobs.home)
    return switch


def grant():
    prefs.set_preference("allow", prefs.preferences()["model"]["destination_id"])
    prefs.set_preference("executor-allow", prefs.preferences()["assistance"]["model"]["destination_id"])


def inherit():
    """Follow the memory review's model and grant instead of having its own."""
    memory.save_consolidation_model(job_model_key("fixture"))
    memory.allow_consolidation_egress(prefs.preferences()["model"]["destination_id"])
    prefs.set_preference("model", "default")
    prefs.update_preferences(memory.consolidation_settings_path(), lambda settings: settings.pop("followups_egress", None))
    assert prefs.preferences()["grant_source"] == "consolidation" and prefs.assistance_epoch()


def forget_model(home, name):
    models = home.jobs.home / "models.yaml"
    models.write_text(models.read_text().split(f"  {name}:")[0])


KEPT = {
    "planner_model": lambda: prefs.set_preference("model", second()),
    "executor_model": lambda: prefs.set_preference("executor", second()),
    "web_on": lambda: prefs.set_preference("assistance-web", "on"),
    "web_off": lambda: prefs.set_preference("assistance-web", "off"),
    "renewed": grant,
    "level": lambda: prefs.set_preference("assistance", "low"),
    # Choosing another model drops a grant that does not fit it. That is not the person taking it back.
    "grant_dropped": lambda: (inherit(), memory.save_consolidation_model("none")),
    # Follow-ups have a grant of their own here, so the memory review's is not theirs to lose.
    "memory_revoked": memory.revoke_consolidation_egress,
}
WITHDRAWN = {
    "followups_off": (lambda: prefs.set_preference("off"), "已关闭主动帮助"),
    "assistance_off": (lambda: prefs.set_preference("assistance", "off"), "已关闭主动帮助"),
    "off_and_on": (lambda: (prefs.set_preference("off"), prefs.set_preference("on")), "已关闭主动帮助"),
    "planner_revoked": (lambda: prefs.set_preference("revoke"), "已撤回授权"),
    "executor_revoked": (lambda: prefs.set_preference("executor-revoke"), "已撤回授权"),
    "revoked_and_renewed": (lambda: (prefs.set_preference("executor-revoke"), grant()), "已撤回授权"),
    "memory_revoked": (lambda: (inherit(), memory.revoke_consolidation_egress()), "已撤回授权"),
}


def goals(home):
    with home.jobs.connect() as db:
        return db.execute("SELECT count(*) FROM assistance_goals").fetchone()[0]


def status(home):
    [row] = suggestion_archive.listing(home.jobs.home)["items"]
    return row["status"]


@pytest.mark.parametrize("snoozed", [False, True])
@pytest.mark.parametrize("change", KEPT)
def test_a_shown_suggestion_and_its_goal_outlive_other_changes(home, provider, cloud, change, snoozed):
    now = time.time()
    run_id = make_offer(home, provider, now)
    cloud()
    grant()
    if snoozed:
        due = suggestions.feedback(home.jobs, run_id, "later", now)["due"]
    KEPT[change]()
    assert bool(suggestions.listing(home.jobs.home)) != snoozed
    fire_due(home.jobs, now + 1)
    assert not suggestion_archive.listing(home.jobs.home)["items"] and goals(home) == 1
    if snoozed:
        fire_due(home.jobs, due + 1)
        now = due + 1
    [row] = suggestions.listing(home.jobs.home, now=now)
    assert row["id"] == run_id
    assert suggestions.feedback(home.jobs, run_id, "open", now)["material"]
    assert suggestions.reserve_selection(home.jobs, run_id, now)["material"]


@pytest.mark.parametrize("change", WITHDRAWN)
def test_a_withdrawal_archives_at_once_and_says_why(home, provider, cloud, change):
    act, label = WITHDRAWN[change]
    run_id = make_offer(home, provider)
    cloud()
    grant()
    act()
    # Before any background pass, too.
    assert not suggestions.listing(home.jobs.home)
    with pytest.raises(ValueError):
        suggestions.feedback(home.jobs, run_id, "open", time.time())
    fire_due(home.jobs, time.time() + 1)
    assert status(home) == label and not goals(home)
    prefs.set_preference("on")
    prefs.set_preference("assistance", "active")
    grant()
    fire_due(home.jobs, time.time() + 2)
    assert not suggestions.listing(home.jobs.home) and status(home) == label


@pytest.mark.parametrize("change", ["planner_model", "executor_model", "web_on"])
def test_work_in_progress_stops_and_can_be_arranged_again(home, provider, change):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    provider.reply = lambda body: KEPT[change]() or json.dumps(
        {"action": "suggest", "missing": [], "summary": "已整理", "material": "先核对截止日期，再排投递顺序。"})
    assert worker(home, run)["quiet"]
    with home.jobs.connect() as db:
        assert db.execute("SELECT state,reason,material FROM assistance").fetchone()[:] == ("silent", "settings_changed", "")
    assert goals(home) == 1 and not suggestions.listing(home.jobs.home)

    def again():
        [goal] = script.requests[-1][0]["assistance"]["goals"]
        return {"help": {"goal": goal["goal"], "step": goal["step"], "goal_id": goal["id"], "evidence": goal["evidence"]}}

    home.record_message("personal", "校招名单更新了", at=now + 60)
    script = Script(again)
    assert run_plan(home, script, now=now + 700)["assistance"] == "ready"
    fire_due(home.jobs, now + 701)
    assert home.jobs.claim_due(now=now + 701)


def test_work_that_has_not_started_waits_through_a_missing_grant(home, cloud):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    cloud()
    for later in (1, 2):
        fire_due(home.jobs, now + later)
    assert not home.jobs.jobs() and goals(home) == 1
    grant()
    fire_due(home.jobs, now + 3)
    assert len(home.jobs.jobs()) == 1


def test_a_promoted_suggestion_returns_to_the_list_when_the_model_changes(home, provider):
    now = time.time()
    run_id = make_offer(home, provider, now)

    def urgent():
        packet = script.requests[-1][0]
        [goal] = packet["assistance"]["goals"]
        return {"help": {"action": "promote", "goal": goal["goal"], "step": goal["step"], "goal_id": goal["id"],
                         "evidence": [packet["new_messages"][0]["id"], *goal["evidence"]]}}

    home.record_message("personal", "校招今晚就截止了", at=now + 60)
    script = Script(urgent)
    assert run_plan(home, script, now=now + 700)["assistance"] == "promoted"
    assert not suggestions.listing(home.jobs.home)
    prefs.set_preference("executor", second())
    fire_due(home.jobs, now + 701)
    [row] = suggestions.listing(home.jobs.home)
    assert row["id"] == run_id and goals(home) == 1
    assert deliver_checks(home, now + 702) == ([], [])


@pytest.mark.parametrize(("change", "label"), [("evidence", "依据已变化"), ("expired", "已过期"), ("legacy", "已归档")])
def test_the_archive_names_what_ended_a_suggestion(home, provider, change, label):
    now = time.time()
    make_offer(home, provider, now)
    later = now + (8 * DAY if change == "expired" else 1)
    if change == "evidence":
        with home.jobs.transaction() as db:
            db.execute("UPDATE personal_messages SET text='别的话'")
    elif change == "legacy":
        with home.jobs.transaction() as db:
            db.execute("UPDATE assistance SET state='silent',material='',reason='stale'")
    fire_due(home.jobs, later)
    assert status(home) == label
    assert not suggestions.listing(home.jobs.home, now=later)


def test_an_expired_suggestion_says_so_before_the_cleanup(home, provider):
    make_offer(home, provider)
    with home.jobs.transaction() as db:
        db.execute("UPDATE assistance SET expires=?", (time.time() - 1,))
    assert status(home) == "已过期"


# Follow-up checks.

def check_item(home, now, **options):
    return research_item(home, start=now - 1, **{"end": now + 3 * DAY, **options})


def run_now(home, now):
    run = home.jobs.claim_due(now=now)
    assert run and run["spec"]["check"]
    asyncio.run(run_check(home.jobs, run))
    home.jobs.deliver_pending(now=now)
    return home.jobs.run(run["id"])


ANSWER = '今天公布了价格。\nMETA: {"answered": true, "published": null, "next_from": null}'


def test_checks_follow_the_main_model_without_a_grant(home, provider, cloud):
    now = time.time()
    cloud()
    ident = check_item(home, now)
    assert not prefs.preferences()["assistance"]["model"]["ready"] and not prefs.preferences()["checks_paused"]
    fire_due(home.jobs, now)
    provider.reply = ANSWER
    assert run_now(home, now)["state"] == "completed"
    assert [r["body"]["model"] for r in provider.requests] == ["jobs-fixture"]
    fire_due(home.jobs, now)
    assert item_view(home.item(ident))["closed_reason"] == "已查到"


def test_an_authorized_executor_runs_the_checks(home, provider, cloud):
    now = time.time()
    cloud()
    ident = check_item(home, now)
    prefs.set_preference("executor", second())
    for later in range(3):
        fire_due(home.jobs, now + later)
    # Waiting is not a check, for the item or for the day, and it never falls back to the main model.
    assert not home.jobs.jobs() and home.item(ident)["state"] == "open" and not home.item(ident)["checks_done"]
    shown = json.loads(execute_jobs_command(["followups", "status"], home=home.jobs.home)[0])
    assert shown["checks_paused"] == "unauthorized" and shown["checks_today"] == 0
    with home.jobs.connect() as db:
        assert db.execute("SELECT count(*) FROM followup_events WHERE event='deferred'").fetchone()[0] == 1
        assert not _limited(db, now + 3), "a check that has to wait must not hold back prepared help"
    prefs.set_preference("executor-allow", prefs.preferences()["assistance"]["model"]["destination_id"])
    # The main switch for proactive help does not matter to checks.
    prefs.set_preference("assistance", "off")
    fire_due(home.jobs, now + 4)
    provider.reply = ANSWER
    assert run_now(home, now + 4)["spec"]["model"] == second()
    assert [r["body"]["model"] for r in provider.requests] == ["jobs-second"]


@pytest.mark.parametrize("stage", ["before", "during"])
def test_a_revoked_check_stops_and_does_not_count(home, provider, cloud, monkeypatch, stage):
    now = time.time()
    cloud()
    ident = check_item(home, now)
    prefs.set_preference("executor", second())
    destination = prefs.preferences()["assistance"]["model"]["destination_id"]
    prefs.set_preference("executor-allow", destination)
    fire_due(home.jobs, now)
    if stage == "before":
        prefs.set_preference("executor-revoke")
    else:
        provider.tool_rounds = 5
        provider.tool_call = ("current_time", "{}")
        model_request = provider.RequestHandlerClass.do_POST

        def answer(handler):
            model_request(handler)
            if provider.requests:  # The first call only counts tokens.
                prefs.set_preference("executor-revoke")

        monkeypatch.setattr(provider.RequestHandlerClass, "do_POST", answer)
    run = run_now(home, now)
    assert (run["state"], run["detail"]) == ("failed", UNAUTHORIZED)
    assert len(provider.requests) == int(stage == "during")
    fire_due(home.jobs, now + 1)
    item = home.item(ident)
    assert item["state"] == "open" and item["checks_done"] == 0 and deliver_checks(home, now + 1) == ([], [])
    prefs.set_preference("executor-allow", destination)
    fire_due(home.jobs, now + 2)
    assert home.item(ident)["state"] == "firing"


@pytest.mark.parametrize(("why", "label"), [("unauthorized", "没查成：执行模型未授权"), ("unavailable", "没查成：执行模型不可用")])
def test_an_item_no_model_could_check_says_so_once(home, cloud, why, label):
    now = time.time()
    cloud()
    ident = check_item(home, now, end=now + 100)
    prefs.set_preference("executor", second())
    if why == "unavailable":
        forget_model(home, "second")
    fire_due(home.jobs, now)
    assert prefs.preferences()["checks_paused"] == why
    if why == "unauthorized":
        # A grant that comes after the last moment does not turn it into "nothing new".
        prefs.set_preference("executor-allow", prefs.preferences()["assistance"]["model"]["destination_id"])
    for later in (101, 102):
        fire_due(home.jobs, now + later)
        home.jobs.deliver_pending(now=now + later)
    assert item_view(home.item(ident))["closed_reason"] == label
    saved, desktop = deliver_checks(home, now + 103)
    assert len(saved) == len(desktop) == 1 and label in saved[0] and "耳机价格" in saved[0]
    assert deliver_checks(home, now + 104) == ([], []) and not home.jobs.inbox()
    assert not home.jobs.claim_due(now=now + 104)


def test_reminders_stay_on_the_main_model(home, cloud):
    from test_followup_delivery import seed

    now = time.time()
    cloud()
    prefs.set_preference("executor", second())
    ident = seed(home, now=now)
    fire_due(home.jobs, now)
    assert home.item(ident)["state"] == "firing" and home.jobs.jobs()[0]["spec"]["model"] == ""


@pytest.mark.parametrize("switch", ["none", "assistance", "research", "off"])
def test_queued_followup_respects_switch(home, provider, switch):
    now = time.time()
    ident = check_item(home, now)
    fire_due(home.jobs, now)
    if switch != "none":
        prefs.set_preference(switch, "off" if switch != "off" else "")
    fire_due(home.jobs, now + 1)
    run = home.jobs.claim_due(now=now + 1)
    assert run and run["spec"]["check"]
    provider.reply = ANSWER
    result = worker(home, run)
    if switch in ("none", "assistance"):
        assert len(provider.requests) == 1 and result["state"] == "completed"
    else:
        assert not provider.requests and result["detail"] == DISABLED
        if switch == "off":
            prefs.set_preference("on")
        else:
            prefs.set_preference("research", "on")
        fire_due(home.jobs, now + 2)
        assert home.item(ident)["checks_done"] == 0


@pytest.mark.parametrize("switch", ["none", "research", "off"])
def test_inflight_followup_respects_switch(home, provider, monkeypatch, switch):
    from test_proactive_research import SEARCH, script_server

    now = time.time()
    check_item(home, now)
    fire_due(home.jobs, now)
    run = home.jobs.claim_due(now=now)
    script_server(monkeypatch, provider, [SEARCH], final_reply=ANSWER)
    post = provider.RequestHandlerClass.do_POST
    after_stop = []

    def answering(handler):
        if switch != "none" and provider.requests:
            after_stop.append(handler.path)  # Include /tokenize, which also carries the prompt.
        elif switch != "none" and "chat/completions" in handler.path:
            prefs.set_preference(switch, "off" if switch != "off" else "")
        post(handler)

    monkeypatch.setattr(provider.RequestHandlerClass, "do_POST", answering)
    result = worker(home, run)
    assert not after_stop
    assert len(provider.source_requests) == int(switch == "none")
    assert len(provider.requests) == (2 if switch == "none" else 1)
    if switch != "none":
        assert result["detail"] == DISABLED and not result["output"]


@pytest.mark.parametrize("disable", [False, True])
def test_search_rechecks_followups_at_each_redirect(home, provider, monkeypatch, disable):
    from test_proactive_research import SEARCH, script_server

    now = time.time()
    check_item(home, now)
    fire_due(home.jobs, now)
    script_server(monkeypatch, provider, [SEARCH], final_reply=ANSWER)
    get = provider.RequestHandlerClass.do_GET
    paths = []

    def moved(handler):
        paths.append(handler.path.split("?")[0])
        if paths[-1] != "/search":
            return get(handler)
        if disable:
            prefs.set_preference("off")
        handler.send_response(301)
        handler.send_header("Location", "/moved" + handler.path)
        handler.end_headers()

    monkeypatch.setattr(provider.RequestHandlerClass, "do_GET", moved)
    result = worker(home, home.jobs.claim_due(now=now))
    if disable:
        assert paths == ["/search"] and result["detail"] == DISABLED
        assert len(provider.requests) == 1
    else:
        assert paths == ["/search", "/moved/search"]
        tools = [m["content"] for m in provider.requests[-1]["body"]["messages"] if m["role"] == "tool"]
        assert any("Public finding 1" in text for text in tools)


@pytest.mark.parametrize("disable", [False, True])
def test_default_model_rechecks_followups_on_redirect(home, provider, monkeypatch, disable):
    from test_followup_delivery import seed

    now = time.time()
    seed(home, now=now)
    fire_due(home.jobs, now)
    post = provider.RequestHandlerClass.do_POST
    redirected = []

    def redirect(handler):
        if not handler.path.endswith("/chat/completions"):
            return post(handler)
        handler.rfile.read(int(handler.headers["Content-Length"]))
        redirected.append(handler.path)
        if disable:
            prefs.set_preference("off")
        handler.send_response(307)
        handler.send_header("Location", "/v1/answer")
        handler.end_headers()

    monkeypatch.setattr(provider.RequestHandlerClass, "do_POST", redirect)
    result = worker(home, home.jobs.claim_due(now=now))
    assert len(redirected) == 1 and len(provider.requests) == int(not disable)
    assert result["detail"] == (DISABLED if disable else "")


@pytest.mark.parametrize("flow", ["event", "research", "ordinary"])
@pytest.mark.parametrize("disable", ["none", "queued", "before_delivery"])
def test_scheduler_after_turning_followups_off(home, provider, flow, disable):
    from agent.runtime.jobs.scheduler import tick
    from test_jobs_delivery import reminder
    from test_followup_delivery import seed

    now = time.time()
    if flow == "event":
        seed(home, now=now)
    elif flow == "research":
        check_item(home, now)
    else:
        reminder(home.jobs, home.jobs.home, next_at=now, targets=[])
    fire_due(home.jobs, now)
    if disable == "queued":
        prefs.set_preference("off")
    provider.reply = ANSWER if flow == "research" else "Fixture result"
    tick(home.jobs, now=now + 1)
    if disable == "before_delivery":
        prefs.set_preference("off")
    saved, desktop = deliver_checks(home, now=now + 2)
    sample = (len(provider.requests), len(saved), len(desktop))
    if flow == "ordinary":
        assert sample == (0, 1, 0)
    elif disable == "none":
        assert sample[0] == sample[1] == 1, sample
    else:
        assert sample == (int(disable == "before_delivery"), 0, 0), sample


@pytest.mark.parametrize("fault", ["_append_jsonl", "save_snapshot"])
@pytest.mark.parametrize(("kind", "after"), [
    ("check", "turn"), ("assistance", "turn"),
    ("ordinary", "retry"), ("ordinary", "turn"), ("ordinary", "reload"),
])
def test_thread_result_survives_a_failed_save(home, provider, monkeypatch, fault, kind, after):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from agent.runtime.context import AgentContext
    from agent.runtime.jobs.delivery import JobDelivery, RETRY_SECONDS
    from agent.runtime.jobs.thread import thread_recorder
    from agent.runtime.session_store import SessionStore
    from test_jobs_delivery import check, finish

    store, now = home.jobs, time.time()
    if kind == "ordinary":
        check(store, store.home, next_at=now, targets=[])
        run = finish(store, now, output="Weekly report")
    else:
        if kind == "check":
            check_item(home, now)
            fire_due(store, now)
            provider.reply = ANSWER
            run = store.claim_due(now=now)
        else:
            assert propose(home, now)["assistance"] == "ready"
            run = claim(home, now)
        assert worker(home, run)["state"] == "completed"

    # A new thread exercises the first snapshot, after the journal has already committed.
    path = store.home / "personal.json"
    agent = SimpleNamespace(context=AgentContext())
    agent.context.set_session(str(path))
    key = ("job:" if kind == "ordinary" else "followup:") + run["id"]
    due = max(push["next_try"] for push in store.pushes(run["id"]))
    events = []

    async def pump():
        thread = thread_recorder(agent, asyncio.Lock(), events.append)
        delivery = JobDelivery(store, desktop=events.append, weixin=None, thread=thread)
        with monkeypatch.context() as m:
            failed = Mock(side_effect=OSError("simulated disk failure"))
            m.setattr(SessionStore, fault, failed)
            await delivery.deliver_due(now=due)
            failed.assert_called_once()
        assert not events
        if after == "turn":
            agent.context.add_user("继续")
            agent.context.add_assistant("好的")
            await agent.context.save_async()
        elif after == "reload":
            agent.context = AgentContext()
            agent.context.set_session(str(path))
            agent.context.load()
        await delivery.deliver_due(now=due + RETRY_SECONDS[0])

    asyncio.run(pump())
    saved = SessionStore(path).load(readonly=True)["messages"]
    assert sum(m.get("provenance") == key for m in saved) == 1
    if after == "turn":
        assert [m["content"] for m in saved if not m.get("provenance")] == ["继续", "好的"]
    if kind == "ordinary":
        assert store.pushes(run["id"])[0]["state"] == "sent"
