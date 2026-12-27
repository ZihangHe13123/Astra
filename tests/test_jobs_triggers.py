"""Event-started jobs: new mail that matches, or a new file in a folder, starts a run once."""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_mail163_service import ClientFactory, ScriptedClient, message

from agent.cli.jobs_commands import execute_jobs_command
from agent.mail163.models import FETCH_REFUSED, FolderSnapshot, MailConfig
from agent.mail163.service import MailService
from agent.runtime.jobs.delivery import JobDelivery
from agent.runtime.jobs.scheduler import tick
from agent.runtime.jobs.store import ACTIVE_MARKER, INACTIVE_SECONDS, JobStore, note_interaction
from agent.runtime.jobs.triggers import MAX_EVENTS, TriggerWatcher
from agent.runtime.tools.jobs import register_jobs_tool
from agent.runtime.tools.mail import register_mail_tool
from agent.runtime.tools.registry import ToolRegistry


def mail_config(tmp_path: Path) -> MailConfig:
    mail_dir = tmp_path / "mail"
    return MailConfig(project_root=tmp_path, account="me@gmail.com", auth_code="x", host="imap.gmail.com", port=993,
                      database_path=mail_dir / "cache.sqlite3", attachments_dir=mail_dir / "attachments",
                      max_body_bytes=4096, default_folders=("INBOX",), sent_folder="[Gmail]/Sent Mail", send_id=False)


class Mailbox:
    def __init__(self, tmp_path: Path, name: str = "main"):
        self.messages: dict[int, object] = {}
        self.validity = 7
        self.client = ScriptedClient(snapshots={}, messages={})
        config = mail_config(tmp_path)
        if name != "main":
            config = replace(config, name=name, account=f"me@{name}.example", database_path=tmp_path / "mail" / name)
        self.service = lambda: MailService(config, client_factory=ClientFactory(self.client))

    def deliver(self, uid: int, sender: str, subject: str, received_at: float | None = None) -> None:
        self.messages[uid] = replace(message("INBOX", self.validity, uid, subject=subject, received_at=received_at),
                                     sender=sender)
        self._publish()

    def renumber(self, validity: int) -> None:
        self.validity = validity
        self.messages = {uid: replace(item, uidvalidity=validity) for uid, item in self.messages.items()}
        self._publish()

    def _publish(self) -> None:
        uids = frozenset(self.messages)
        self.client.snapshots["INBOX"] = FolderSnapshot("INBOX", self.validity, uids, {uid: () for uid in uids})
        self.client.messages.update({("INBOX", uid): item for uid, item in self.messages.items()})


def reminder(store: JobStore, tmp_path: Path, trigger: dict, **kwargs) -> dict:
    return store.add(name="导师来信", prompt="导师来信了", original_request="导师来信就告诉我", kind="reminder",
                     workdir=tmp_path, trigger=trigger, **kwargs)


def outputs(store: JobStore) -> list[str]:
    return [row["output"] for row in store.history() if row["state"] == "completed"]


def test_new_mail_that_matches_starts_one_run_each_and_old_mail_none(tmp_path):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    box.deliver(1, "Prof Tan <tan@example.edu>", "Old thread")
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    watcher = TriggerWatcher(store, mail_service=box.service)
    assert job["spec"]["mail"] is False and job["next_at"] > 1e11
    assert watcher.look() == 0 and store.trigger_cursor(job["id"]).partition("@")[0] == "7:1"
    box.deliver(2, "Newsletter <news@example.com>", "Weekly digest")
    box.deliver(3, "Prof Tan <tan@example.edu>", "Meeting moved to 3pm")
    assert watcher.look() == 1
    tick(store)
    assert outputs(store) == ["导师来信了\n新邮件：Prof Tan <tan@example.edu> — Meeting moved to 3pm"]
    assert watcher.look() == 0 and len(outputs(store)) == 1
    for uid in range(4, 4 + MAX_EVENTS + 3):
        box.deliver(uid, "tan@example.edu", f"note {uid}")
    assert watcher.look() == MAX_EVENTS
    # A mailbox that renumbered its messages starts over from where it stands now.
    box.renumber(8)
    box.deliver(50, "tan@example.edu", "after renumbering")
    assert watcher.look() == 0 and store.trigger_cursor(job["id"]).partition("@")[0] == "8:50"


def test_a_new_file_that_matches_starts_a_run_and_others_do_not(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    (folder / "old.pdf").write_text("x")
    store = JobStore(tmp_path / "home")
    job = reminder(store, folder, {"type": "file", "pattern": "*.pdf"})
    watcher = TriggerWatcher(store)
    assert watcher.look() == 0
    later = time.time() + 5
    for name in ("syllabus.pdf", "notes.txt", ".hidden.pdf"):
        (folder / name).write_text("x")
        os.utime(folder / name, (later, later))
    assert watcher.look() == 1
    tick(store)
    assert outputs(store) == ["导师来信了\n新文件：syllabus.pdf"]
    assert watcher.look() == 0
    assert job["spec"]["workdir"] == str(folder.resolve())


def test_an_event_started_job_pauses_after_a_week_without_the_person(tmp_path):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    box.deliver(1, "tan@example.edu", "x")
    now = time.time()
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan"}, now=now)
    note_interaction(store.home, now=now)
    TriggerWatcher(store, mail_service=box.service).look(now=now + INACTIVE_SECONDS + 60)
    assert store.job(job["id"])["state"] == "paused" and store.job(job["id"])["paused_reason"] == "inactive"


def test_a_mail_started_reminder_waits_out_the_quiet_hours(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    box.deliver(1, "tan@example.edu", "x")
    reminder(store, tmp_path, {"type": "mail", "from": "tan"}, targets=["weixin"])
    watcher = TriggerWatcher(store, mail_service=box.service)
    watcher.look()
    box.deliver(2, "tan@example.edu", "late night")
    watcher.look()
    tick(store)
    sent: list[str] = []

    async def push(text: str, _store, _id) -> None:
        sent.append(text)

    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    # The push was queued now, so the night has to come after it: the next 23:30 there, and the morning after.
    night = datetime.now(ZoneInfo("Asia/Singapore")).replace(hour=23, minute=30, second=0, microsecond=0)
    if night.timestamp() <= time.time():
        night += timedelta(days=1)
    morning = (night + timedelta(days=1)).replace(hour=8, minute=0)
    run = store.history()[0]
    with store.transaction() as db:
        db.execute("UPDATE runs SET created_at=? WHERE id=?", (night.timestamp(), run["id"]))
        # A push queued during the real quiet hours already carries that morning's release. Drop it with the old time.
        db.execute("UPDATE pushes SET quiet_end=NULL WHERE run_id=?", (run["id"],))
    asyncio.run(JobDelivery(store, desktop=None, weixin=push).deliver_due(now=night.timestamp()))
    assert sent == []
    asyncio.run(JobDelivery(store, desktop=None, weixin=push).deliver_due(now=morning.timestamp()))
    assert sent == ["【定时任务：导师来信】\n导师来信了\n新邮件：tan@example.edu — late night"]


def test_the_tool_and_command_line_start_jobs_on_events(tmp_path, monkeypatch):
    registry = ToolRegistry()
    asked: list[dict] = []

    async def approve(request):
        asked.append(request)
        return "once"

    registry.set_approval_handler(approve)
    register_jobs_tool(registry, home=tmp_path / "home", workdir=lambda: tmp_path,
                       request=lambda: "导师来邮件就提醒我", model_key=lambda: "fixture")

    def call(**args):
        return asyncio.run(registry.execute("jobs", args, call_id="c"))

    made = call(action="add", name="导师来信", prompt="总结导师的新邮件", on_new_mail={"from": "tan@", "folder": "inbox"})
    job = json.loads(made["output"])["job"]
    assert job["mail"] is True and job["next_run"] == "" and job["schedule"] == "on new mail from 'tan@'"
    assert asked[-1]["target"] == "有新邮件时：发件人含「tan@」；一次只读检查：工作区文件、你的邮件"
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    call(action="add", name="新课件", kind="reminder", prompt="有新课件", on_new_file={"folder": str(downloads), "pattern": "*.pdf"})
    assert asked[-1]["target"].startswith(f"「{downloads.resolve()}」里出现新的 *.pdf 文件时")
    before = len(asked)
    for args in ({"action": "add", "name": "x", "prompt": "x", "on_new_mail": {"from": "a"}, "time": "08:00"},
                 {"action": "add", "name": "x", "prompt": "x", "on_new_file": {"folder": str(tmp_path / "missing")}},
                 {"action": "update", "job_id": job["job_id"], "on_new_mail": {"from": "b"}}):
        assert call(**args)["error_type"] == "invalid_input"
    assert len(asked) == before
    with pytest.raises(ValueError, match="event"):
        JobStore(tmp_path / "home").update(job["job_id"], request="改成每天", calendar={"time": "08:00", "tz": "UTC"})
    output, error = execute_jobs_command(["add", "news", "--reminder", "--prompt", "x", "--on-mail-subject", "deadline"],
                                         home=tmp_path / "home", workdir=tmp_path)
    assert error == "" and json.loads(output)["spec"]["trigger"] == {"type": "mail", "from": "", "subject": "deadline",
                                                                      "folder": "INBOX"}
    # No time of its own: nothing formats the far-future sentinel, which Windows cannot represent.
    assert json.loads(output)["next_at_utc"] is None
    listed = json.loads(execute_jobs_command(["list"], home=tmp_path / "home", workdir=tmp_path)[0])
    assert {job["next_at_utc"] for job in listed if job["spec"].get("trigger")} == {None}
    assert execute_jobs_command(["add", "x", "--reminder", "--prompt", "x", "--on-new-file", "*", "--time", "08:00"],
                                home=tmp_path / "home", workdir=tmp_path)[1]


def queued_events(store: JobStore, job_id: str) -> list[dict]:
    with store.transaction() as db:
        rows = db.execute("SELECT payload FROM trigger_events WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
    return [json.loads(row["payload"]) for row in rows]


@pytest.mark.parametrize("kind", ["file", "mail"])
def test_removing_a_trigger_discards_only_unclaimed_events_for_that_job(tmp_path, kind):
    store = JobStore(tmp_path / "home")
    removed, kept = [reminder(store, tmp_path, {"type": kind})["id"] for _ in range(2)]
    first, second = [{"type": kind, "name": str(i)} for i in (1, 2)]
    assert store.fire(removed, [first, second], "2") == 2
    assert store.fire(kept, [second], "2") == 1
    run = store.claim_due()
    assert run and run["job_id"] == removed
    assert store.finish(run["id"], "completed", output="done", quiet=True)
    store.deliver_pending()
    store.set_state(kept, "paused")
    _, error = execute_jobs_command(["remove", removed], home=store.home, workdir=tmp_path)
    assert not error
    store = JobStore(store.home)
    assert store.fire(removed, [second], "3") == 0
    assert queued_events(store, removed) == [first]
    assert store.run(run["id"])["state"] == "completed"
    assert queued_events(store, kept) == [second]
    store.set_state(kept, "removed")
    assert not (store.root / ACTIVE_MARKER).exists()


def test_scheduler_clears_waiting_events_left_by_an_older_removal(tmp_path):
    store = JobStore(tmp_path / "home")
    job = reminder(store, tmp_path, {"type": "mail"})["id"]
    store.fire(job, [{"type": "mail", "uid": 7}], "7")
    with store.transaction() as db:
        db.execute("UPDATE jobs SET state='removed' WHERE id=?", (job,))
    assert (store.root / ACTIVE_MARKER).exists()
    assert tick(JobStore(store.home))["executed"] == []
    assert not queued_events(store, job) and not store.history(job)
    assert not (store.root / ACTIVE_MARKER).exists()


def test_paused_queue_survives_removal_of_the_last_runnable_job_without_waking_the_host(tmp_path):
    store = JobStore(tmp_path / "home")
    paused, removed = [reminder(store, tmp_path, {"type": "mail"})["id"] for _ in range(2)]
    marker = store.root / ACTIVE_MARKER
    for job in (paused, removed):
        store.fire(job, [{"type": "mail", "uid": 7}], "7")
    store.set_state(paused, "paused")
    assert marker.exists()
    store.set_state(removed, "removed")
    assert not marker.exists()
    reopened = JobStore(store.home)
    assert reopened.claim_due() is None and not marker.exists()
    reopened.set_state(paused, "enabled")
    assert marker.exists()
    run = reopened.claim_due()
    assert run and run["job_id"] == paused and run["spec"]["event"]["uid"] == 7
    assert reopened.finish(run["id"], "completed", output="delivered", quiet=True)
    reopened.deliver_pending()
    assert reopened.claim_due() is None and not reopened.history(removed)


def test_removal_between_event_commit_and_marker_touch_keeps_the_host_asleep(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "home")
    job = reminder(store, tmp_path, {"type": "file"})["id"]
    marker = store.root / ACTIVE_MARKER
    other = JobStore(store.home)
    touch = Path.touch

    def remove_before_touch(path, *args, **kwargs):
        if path == marker and other.job(job)["state"] == "enabled":
            other.set_state(job, "removed")
        return touch(path, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", remove_before_touch)
    store.fire(job, [{"type": "file", "name": "test.md"}], "1")
    assert other.job(job)["state"] == "removed"
    assert queued_events(other, job) == [] and not marker.exists()


def test_removal_does_not_clear_a_concurrently_resumed_queue_marker(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "home")
    first, other = [reminder(store, tmp_path, {"type": "mail"})["id"] for _ in range(2)]
    store.fire(other, [{"type": "mail", "uid": 42}], "42")
    store.set_state(other, "paused")
    marker = store.root / ACTIVE_MARKER
    second = JobStore(store.home)
    unlink = Path.unlink

    def resume_before_unlink(path, *args, **kwargs):
        if path == marker and second.job(other)["state"] == "paused":
            second.set_state(other, "enabled")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", resume_before_unlink)
    store.set_state(first, "removed")
    assert second.job(other)["state"] == "enabled" and marker.exists()
    run = store.claim_due()
    assert run and run["job_id"] == other and run["spec"]["event"]["uid"] == 42


def test_a_file_is_new_by_its_name_appearing_not_by_its_time(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    (folder / "existing.pdf").write_text("x")
    store = JobStore(tmp_path / "home")
    job = reminder(store, folder, {"type": "file", "pattern": "*.pdf"})
    watcher = TriggerWatcher(store)
    assert watcher.look() == 0
    # Copied, moved or unpacked: the file keeps a time from a month ago and is still new.
    month_ago = time.time() - 30 * 86400
    (folder / "copied.pdf").write_text("x")
    os.utime(folder / "copied.pdf", (month_ago, month_ago))
    assert watcher.look() == 1
    # Changing a file that was already there is not a new file, however often.
    for edit in ("y", "z"):
        later = time.time() + 60
        (folder / "existing.pdf").write_text(edit)
        os.utime(folder / "existing.pdf", (later, later))
        assert watcher.look() == 0
    # Removed and back again is new again.
    (folder / "copied.pdf").unlink()
    assert watcher.look() == 0
    (folder / "copied.pdf").write_text("x")
    os.utime(folder / "copied.pdf", (month_ago, month_ago))
    assert watcher.look() == 1
    assert [event["name"] for event in queued_events(store, job["id"])] == ["copied.pdf", "copied.pdf"]


def test_a_time_cursor_from_before_names_were_kept_still_starts_the_files_after_it(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    store = JobStore(tmp_path / "home")
    job = reminder(store, folder, {"type": "file", "pattern": "*.pdf"})
    base = time.time() - 100
    for index, name in enumerate(("seen.pdf", "same-a.pdf", "same-b.pdf", "after.pdf")):
        (folder / name).write_text("x")
        when = base + (10 if name.startswith("same") else index * 20)
        os.utime(folder / name, (when, when))
    # Written by the earlier watcher: everything up to same-a.pdf at its time was taken.
    store.fire(job["id"], [], f"{base + 10!r}|same-a.pdf")
    assert TriggerWatcher(store).look() == 2
    assert [event["name"] for event in queued_events(store, job["id"])] == ["same-b.pdf", "after.pdf"]
    assert TriggerWatcher(store).look() == 0


def test_more_new_files_than_one_look_takes_all_start_a_run_each_once(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    store = JobStore(tmp_path / "home")
    job = reminder(store, folder, {"type": "file", "pattern": "*.pdf"})
    watcher = TriggerWatcher(store)
    watcher.look()
    later = time.time() + 5
    # Eight with times of their own, then six sharing one time: a look stops among them and goes on later.
    for index in range(8):
        (folder / f"{index}.pdf").write_text("x")
        os.utime(folder / f"{index}.pdf", (later + index, later + index))
    for name in "abcdef":
        (folder / f"same-{name}.pdf").write_text("x")
        os.utime(folder / f"same-{name}.pdf", (later + 20, later + 20))
    counts = [watcher.look() for _ in range(5)]
    assert counts == [MAX_EVENTS, MAX_EVENTS, 4, 0, 0]
    names = [event["name"] for event in queued_events(store, job["id"])]
    assert names == [f"{index}.pdf" for index in range(8)] + [f"same-{name}.pdf" for name in "abcdef"]


def test_more_new_mail_than_one_look_or_page_takes_all_starts_a_run_each_once(tmp_path):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    box.deliver(1, "tan@example.edu", "before")
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    watcher = TriggerWatcher(store, mail_service=box.service)
    watcher.look()
    # Seventy new messages, more than the newest-fifty page; every tenth is from the sender watched for.
    for uid in range(2, 72):
        box.deliver(uid, "tan@example.edu" if uid % 10 == 0 else "news@example.com", f"mail {uid}")
    counts = [watcher.look() for _ in range(3)]
    assert counts == [MAX_EVENTS, 2, 0]
    assert [event["uid"] for event in queued_events(store, job["id"])] == [10, 20, 30, 40, 50, 60, 70]


def test_an_empty_folder_watched_from_the_start_triggers_on_its_first_mail(tmp_path):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    box._publish()  # The inbox exists and is empty.
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    watcher = TriggerWatcher(store, mail_service=box.service)
    assert watcher.look() == 0 and store.trigger_cursor(job["id"]).partition("@")[0] == "7:0"
    box.deliver(1, "tan@example.edu", "first")
    box.deliver(2, "tan@example.edu", "second")
    assert watcher.look() == 2
    assert [event["subject"] for event in queued_events(store, job["id"])] == ["first", "second"]


def test_a_look_that_cannot_reach_the_mailbox_sets_no_baseline_and_loses_nothing(tmp_path):
    from agent.mail163.imap_client import MailNetworkError

    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    watcher = TriggerWatcher(store, mail_service=box.service)
    box.client.enter_error = MailNetworkError("IMAP connection failed")
    assert watcher.look() == 0 and store.trigger_cursor(job["id"]) is None
    box.client.enter_error = None
    box.deliver(1, "tan@example.edu", "there when the first look succeeds")
    # The first look that succeeds notes where things stand: what was there is not new to the job.
    assert watcher.look() == 0 and store.trigger_cursor(job["id"]).partition("@")[0] == "7:1"
    box.client.enter_error = MailNetworkError("IMAP connection failed")
    box.deliver(2, "tan@example.edu", "while unreachable")
    assert watcher.look() == 0
    box.client.enter_error = None
    assert watcher.look() == 1
    assert [event["subject"] for event in queued_events(store, job["id"])] == ["while unreachable"]


def test_a_mail_trigger_watches_every_mailbox_unless_it_names_one(tmp_path):
    store, main, work = JobStore(tmp_path / "home"), Mailbox(tmp_path), Mailbox(tmp_path, "work")
    main.deliver(1, "tan@example.edu", "old in main")
    work.deliver(1, "tan@example.edu", "old at work")
    every = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    only_work = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": "", "account": "work"})
    watcher = TriggerWatcher(store, mail_service=lambda: [main.service(), work.service()])
    assert watcher.look() == 0  # Each mailbox's first look notes where it stands.
    main.deliver(2, "tan@example.edu", "new in main")
    work.deliver(2, "tan@example.edu", "new at work")
    assert watcher.look() == 3
    assert [(event["account"], event["subject"]) for event in queued_events(store, every["id"])] == [
        ("main", "new in main"), ("work", "new at work")]
    assert [(event["account"], event["subject"]) for event in queued_events(store, only_work["id"])] == [
        ("work", "new at work")]
    places = json.loads(store.trigger_cursor(every["id"]).partition(":")[2])
    assert {name: mark.partition("@")[0] for name, mark in places.items()} == {"main": "7:2", "work": "7:2"}
    tick(store)
    assert "导师来信了\n新邮件（work）：tan@example.edu — new at work" in outputs(store)
    assert watcher.look() == 0


def test_a_mail_trigger_from_one_mailbox_keeps_its_place_when_more_are_added(tmp_path):
    store, main, work = JobStore(tmp_path / "home"), Mailbox(tmp_path), Mailbox(tmp_path, "work")
    main.deliver(1, "tan@example.edu", "before")
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    assert TriggerWatcher(store, mail_service=main.service).look() == 0
    assert store.trigger_cursor(job["id"]).partition("@")[0] == "7:1"
    store.fire(job["id"], [], "7:1")  # A cursor saved before account binding was introduced.
    # A second mailbox is set up, with mail from before; main gets one new message meanwhile.
    for uid in (1, 2, 3):
        work.deliver(uid, "tan@example.edu", f"already at work {uid}")
    main.deliver(2, "tan@example.edu", "while adding a mailbox")
    both = TriggerWatcher(store, mail_service=lambda: [main.service(), work.service()])
    assert both.look() == 1
    assert [event["subject"] for event in queued_events(store, job["id"])] == ["while adding a mailbox"]
    work.deliver(4, "tan@example.edu", "new at work")
    assert both.look() == 1 and queued_events(store, job["id"])[-1]["subject"] == "new at work"
    # And back to main alone: its place is kept, and so is work's for when it returns.
    main.deliver(3, "tan@example.edu", "main alone again")
    assert TriggerWatcher(store, mail_service=main.service).look() == 1
    work.deliver(5, "tan@example.edu", "work returns")
    assert both.look() == 1 and queued_events(store, job["id"])[-1]["subject"] == "work returns"


def test_jobs_name_the_mailbox_a_mail_trigger_watches(tmp_path):
    registry = ToolRegistry()
    asked: list[dict] = []

    async def approve(request):
        asked.append(request)
        return "once"

    registry.set_approval_handler(approve)
    register_jobs_tool(registry, home=tmp_path / "home", workdir=lambda: tmp_path,
                       request=lambda: "工作邮箱里导师来信就提醒我", model_key=lambda: "fixture")
    made = asyncio.run(registry.execute("jobs", {"action": "add", "name": "导师来信", "kind": "reminder", "prompt": "x",
                                                 "on_new_mail": {"from": "tan@", "account": "work"}}, call_id="c"))
    job = json.loads(made["output"])["job"]
    assert job["schedule"] == "on new mail from 'tan@' in mailbox 'work'"
    assert asked[-1]["target"].startswith("有新邮件时（work）：发件人含「tan@」")
    output, error = execute_jobs_command(["add", "news", "--reminder", "--prompt", "x", "--on-mail-subject", "deadline",
                                          "--on-mail-account", "work", "--on-mail-folder", "Projects"],
                                         home=tmp_path / "home", workdir=tmp_path)
    assert error == "" and json.loads(output)["spec"]["trigger"] == {
        "type": "mail", "from": "", "subject": "deadline", "folder": "Projects", "account": "work"}


def test_a_mailbox_gets_its_place_even_when_another_fills_the_look(tmp_path):
    store, main, work = JobStore(tmp_path / "home"), Mailbox(tmp_path), Mailbox(tmp_path, "work")
    main.deliver(1, "tan@example.edu", "old in main")
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    assert TriggerWatcher(store, mail_service=main.service).look() == 0
    work.deliver(1, "tan@example.edu", "old at work")
    for uid in range(2, 2 + MAX_EVENTS):
        main.deliver(uid, "tan@example.edu", f"new in main {uid}")
    watcher = TriggerWatcher(store, mail_service=lambda: [main.service(), work.service()])
    assert watcher.look() == MAX_EVENTS
    # work was looked at in that full look, and its place taken there: what arrives next is new.
    work.deliver(2, "tan@example.edu", "new at work")
    assert watcher.look() == 1
    assert queued_events(store, job["id"])[-1]["subject"] == "new at work"


def test_an_event_from_a_mailbox_other_than_main_names_it_even_alone(tmp_path):
    store, main, work = JobStore(tmp_path / "home"), Mailbox(tmp_path), Mailbox(tmp_path, "work")
    work.deliver(1, "tan@example.edu", "old at work")
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    watcher = TriggerWatcher(store, mail_service=work.service)
    assert watcher.look() == 0
    work.deliver(2, "tan@example.edu", "new at work")
    assert watcher.look() == 1
    [event] = queued_events(store, job["id"])
    assert event["account"] == "work"
    # main is set up before the run reads it: the event still means work's message 2, not main's.
    main.deliver(2, "tan@example.edu", "main's message 2")
    registry = ToolRegistry()
    register_mail_tool(registry, project_root=tmp_path, service=lambda: [main.service(), work.service()])
    text = asyncio.run(registry.execute("mail", {"action": "read", "uid": event["uid"], "folder": event["folder"],
                                                 "account": event["account"]}, call_id="m"))["output"]
    assert "new at work" in text and "main's message" not in text
    work.renumber(8)
    work.deliver(2, "other@example.edu", "different message with the same UID")
    result = asyncio.run(registry.execute("mail", {"action": "read", "ref": event["ref"]}, call_id="original"))
    assert "new at work" in result["output"] and "different message" not in result["output"]


@pytest.mark.parametrize("empty", [True, False])
def test_a_burst_over_the_sync_limit_advances_only_through_downloaded_mail(tmp_path, empty):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    if empty:
        box._publish()
    else:
        box.deliver(1, "old@example.org", "already there")
    job = reminder(store, tmp_path, {"type": "mail", "from": "wanted@"})
    watcher = TriggerWatcher(store, mail_service=box.service)
    assert watcher.look() == 0
    for uid in range(2, 204):
        box.deliver(uid, "wanted@example.org" if uid in {2, 103, 203} else "other@example.org", str(uid))
    assert [watcher.look() for _ in range(4)] == [1, 1, 1, 0]
    assert [event["uid"] for event in queued_events(store, job["id"])] == [2, 103, 203]


def test_existing_cache_holes_and_new_watcher_get_different_bounds(tmp_path):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    box.deliver(1, "old@example.org", "already there")
    original = reminder(store, tmp_path, {"type": "mail", "from": "wanted@"})
    watcher = TriggerWatcher(store, mail_service=box.service)
    assert watcher.look() == 0
    for uid in range(2, 204):
        box.deliver(uid, "wanted@example.org" if uid in {103, 203} else "other@example.org", str(uid))
    service = box.service()
    service.store.apply_folder_sync(service.config.account, "INBOX", 7, set(box.messages),
                                    (box.messages[203],), {}, time.time())
    later = reminder(store, tmp_path, {"type": "mail", "from": "wanted@"})
    assert [watcher.look() for _ in range(3)] == [0, 1, 1]
    assert [event["uid"] for event in queued_events(store, original["id"])] == [103, 203]
    assert not queued_events(store, later["id"])


@pytest.mark.parametrize("action", ["recent", "search"])
def test_interactive_mail_returns_the_newest_arrival_on_the_first_query(tmp_path, action):
    box = Mailbox(tmp_path)
    box.deliver(1, "mail@example.org", "alert initial")
    box.service().sync(["INBOX"])
    for uid in range(2, 204):
        box.deliver(uid, "mail@example.org", f"alert {uid}")
    registry = ToolRegistry()
    register_mail_tool(registry, project_root=tmp_path, service=box.service)
    args = {"action": action, "limit": 1}
    if action == "search":
        args["query"] = "alert"
    result = asyncio.run(registry.execute("mail", args, call_id="recent"))
    assert "Subject: alert 203" in result["output"]
    assert box.client.fetch_calls[-1] == ("INBOX", set(range(104, 204)))


def test_manual_poll_before_watcher_does_not_hide_arrivals_even_when_initially_empty(tmp_path):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    box._publish()
    config = replace(box.service().config, sync_limit=1)

    def open_box():
        return MailService(config, client_factory=ClientFactory(box.client))

    job = reminder(store, tmp_path, {"type": "mail", "from": "wanted@"})
    watcher = TriggerWatcher(store, mail_service=open_box)
    assert watcher.look() == 0
    for uid in range(1, 203):
        box.deliver(uid, "wanted@example.org" if uid <= 3 else "other@example.org", f"note {uid}")
    for uid in range(203, 206):
        box.deliver(uid, "other@example.org", f"note {uid}")
        assert open_box().recent(limit=1)["items"][0]["uid"] == uid
        assert watcher.look() == 1
    assert [event["uid"] for event in queued_events(store, job["id"])] == [1, 2, 3]


def test_read_by_uid_still_finds_an_early_uncached_message_after_a_burst(tmp_path):
    box = Mailbox(tmp_path)
    box.deliver(1, "mail@example.org", "baseline")
    box.service().sync(["INBOX"])
    for uid in range(2, 204):
        box.deliver(uid, "mail@example.org", f"note {uid}")
    assert box.service().read("INBOX", 2)["item"]["subject"] == "note 2"


def test_an_incomplete_fetch_never_publishes_a_cursor_past_a_missing_message(tmp_path, monkeypatch):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    box.deliver(1, "old@example.org", "baseline")
    job = reminder(store, tmp_path, {"type": "mail", "from": "wanted@"})
    watcher = TriggerWatcher(store, mail_service=box.service)
    assert watcher.look() == 0
    box.deliver(2, "wanted@example.org", "matching")
    box.deliver(3, "other@example.org", "later")
    fetch = box.client.fetch_messages
    with monkeypatch.context() as scoped:
        scoped.setattr(box.client, "fetch_messages",
                       lambda folder, snapshot, uids: fetch(folder, snapshot, uids - {2}))
        assert watcher.look() == 0
    assert watcher.look() == 1
    assert [event["uid"] for event in queued_events(store, job["id"])] == [2]


@pytest.mark.parametrize("mode", [
    "missing_header", "missing_body", "empty_header", "empty_body", "nil_structure", "missing_both",
])
@pytest.mark.parametrize("limit", [1, 100])
def test_retry_partial_imap_downloads_without_losing_or_repeating_later_mail(tmp_path, mode, limit):
    from test_mail163_imap import MalformedMessageImap

    from agent.mail163.imap_client import Imap163Client

    server = MalformedMessageImap(mode)
    server.search_data = [b""]
    config = replace(mail_config(tmp_path), sync_limit=limit)

    def service():
        return MailService(config, client_factory=lambda config: Imap163Client(config, connection_factory=lambda *_: server))

    store = JobStore(tmp_path / "home")
    job = reminder(store, tmp_path, {"type": "mail", "from": "example.com"})["id"]

    def look():
        return TriggerWatcher(JobStore(store.home), mail_service=service).look()

    assert look() == 0
    server.search_data = [b"40 41"]
    look()
    cached = service().read("INBOX", 40, refresh=False)["item"]
    assert cached["warnings"] and not cached["body_text"]
    needs_headers = mode in {"missing_header", "empty_header", "missing_both"}
    if not needs_headers:
        assert cached["sender"] == "broken@example.com" and cached["subject"] == "Broken message"
    for _ in range(3):
        look()
    assert [event["uid"] for event in queued_events(store, job)] == ([41] if needs_headers else [40, 41])
    # A new watch starts at the current mailbox position, including unreadable old mail.
    other = reminder(store, tmp_path, {"type": "mail"})["id"]
    assert look() == 0
    server.mode = "healthy"
    assert service().search("Broken message", folder="INBOX", refresh=True)["items"][0]["uid"] == 40
    server.commands.clear()
    assert look() == int(needs_headers)
    assert look() == 0
    assert not queued_events(store, other)
    assert sorted(event["uid"] for event in queued_events(store, job)) == [40, 41]
    assert store.trigger_cursor(job).partition("@")[0] == "77:41"
    item = service().read("INBOX", 40, refresh=True)["item"]
    assert item["sender"] == "broken@example.com" and item["body_text"] == "good" and not item["warnings"]
    assert not any(cmd[:3] == ("uid", "FETCH", "40") for cmd in server.commands)


@pytest.mark.parametrize("layout", ["pdf", "mixed", "alternative"])
@pytest.mark.parametrize("missing", [True, False], ids=["zero-bytes", "blank-line"])
def test_header_retry_considers_parts_beyond_the_preferred_text(tmp_path, layout, missing):
    from test_mail163_imap import MalformedMessageImap

    from agent.mail163.imap_client import Imap163Client

    empty = b'("TEXT" "PLAIN" NIL NIL NIL "7BIT" 0 0)'
    pdf = b'("APPLICATION" "PDF" ("NAME" "sample.pdf") NIL NIL "BASE64" 44)'
    server = MalformedMessageImap("empty_message" if missing else "no_fields")
    server.bodies["1"] = b""
    server.structure = {
        "pdf": pdf,
        "mixed": b"(" + empty + b" " + pdf + b' "MIXED")',
        "alternative": b"(" + empty + b' ("TEXT" "HTML" NIL NIL NIL "7BIT" 10 1) "ALTERNATIVE")',
    }[layout]
    config = mail_config(tmp_path)
    store = JobStore(tmp_path / "home")
    jobs = [reminder(store, tmp_path, {"type": "mail", key: value})["id"]
            for key, value in (("from", "broken@"), ("subject", "Broken message"))]

    def look():
        service = MailService(config, client_factory=lambda config: Imap163Client(config, connection_factory=lambda *_: server))
        return TriggerWatcher(JobStore(store.home), mail_service=lambda: service).look()

    server.search_data = [b""]
    assert look() == 0
    server.search_data = [b"40"]
    assert look() == 0
    server.mode = "healthy"  # Headers are now available. The plain-text part stays empty.
    assert look() == (2 if missing else 0)
    assert look() == 0
    for job in jobs:
        assert [event["uid"] for event in queued_events(store, job)] == ([40] if missing else [])


def test_bad_imap_command_fails_the_sync_without_advancing_the_watch(tmp_path):
    from test_mail163_imap import MalformedMessageImap

    from agent.mail163.imap_client import Imap163Client

    class BadCommand(MalformedMessageImap):
        def uid(self, command, *args):
            status, data = super().uid(command, *args)
            return ("BAD", data) if status == "NO" else (status, data)

    server = BadCommand("rejected_body")
    config = mail_config(tmp_path)

    def service():
        return MailService(config, client_factory=lambda config: Imap163Client(config, connection_factory=lambda *_: server))

    store = JobStore(tmp_path / "home")
    job = reminder(store, tmp_path, {"type": "mail", "from": "example.com"})["id"]

    def look():
        return TriggerWatcher(JobStore(store.home), mail_service=service).look()

    server.search_data = [b""]
    assert look() == 0
    cursor = store.trigger_cursor(job)
    success = service().folder_state("INBOX").last_success
    server.search_data = [b"40 41"]
    assert look() == 0 and store.trigger_cursor(job) == cursor
    state = service().folder_state("INBOX")
    assert state.last_error_code == "protocol_error" and state.last_success == success
    server.mode = "healthy"
    assert look() == 2 and look() == 0
    assert [event["uid"] for event in queued_events(store, job)] == [40, 41]


def test_repaired_header_gaps_share_the_limit_with_other_mailboxes_and_expire_on_renumber(tmp_path, monkeypatch):
    from agent.runtime.jobs import triggers

    monkeypatch.setattr(triggers, "MAIL_PAGE", 2)
    store, main, work = JobStore(tmp_path / "home"), Mailbox(tmp_path), Mailbox(tmp_path, "work")
    main._publish()
    work._publish()
    job = reminder(store, tmp_path, {"type": "mail"})["id"]

    def look():
        return TriggerWatcher(store, mail_service=lambda: [main.service(), work.service()]).look()

    assert look() == 0
    for uid in range(1, 10):
        main.deliver(uid, "x@example.org", str(uid))
        main.messages[uid] = replace(main.messages[uid], fetch_error="headers", sender="", subject="")
    main.deliver(10, "x@example.org", "good")
    assert [look(), look()] == [1, 0]
    for uid in range(1, 9):
        main.deliver(uid, "x@example.org", str(uid), received_at=100 + uid)
    for uid in range(1, 5):
        work.deliver(uid, "y@example.org", str(uid), received_at=100 + uid)
    assert [look(), look(), look(), look()] == [5, 5, 2, 0]
    assert sorted((e["account"], e["uid"]) for e in queued_events(store, job)) == (
        [("main", uid) for uid in [*range(1, 9), 10]] + [("work", uid) for uid in range(1, 5)])
    main.renumber(8)
    main.deliver(9, "x@example.org", "different generation")
    assert look() == 0


def test_single_message_sync_alternates_repair_with_new_arrivals_across_restarts(tmp_path):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    config = replace(box.service().config, sync_limit=1)
    job = reminder(store, tmp_path, {"type": "mail"})["id"]

    def look():
        return TriggerWatcher(JobStore(store.home), mail_service=lambda: MailService(
            config, client_factory=ClientFactory(box.client))).look()

    box._publish()
    assert look() == 0
    box.deliver(1, "x@example.org", "temporarily missing")
    box.messages[1] = replace(box.messages[1], fetch_error="headers", subject="", sender="")
    box._publish()
    assert look() == 0
    box.deliver(1, "x@example.org", "repaired")
    for uid in range(2, 6):
        box.deliver(uid, "x@example.org", f"new {uid}")
        look()
    assert 1 in {event["uid"] for event in queued_events(store, job)}
    look()
    assert sorted(event["uid"] for event in queued_events(store, job)) == list(range(1, 6))
    assert all(len(uids) <= 1 for _, uids in box.client.fetch_calls)


def test_a_mailbox_whose_cache_cannot_be_opened_does_not_stop_the_others_triggers(tmp_path, monkeypatch):
    import agent.mail163.config as mail_config_module
    import agent.mail163.service as mail_service_module

    store, main = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    main.deliver(1, "tan@example.edu", "old in main")
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    work = replace(mail_config(tmp_path), name="work", account="me@work.example",
                   database_path=tmp_path / "mail" / "broken.sqlite3")
    work.database_path.parent.mkdir(parents=True, exist_ok=True)
    work.database_path.write_bytes(b"not a sqlite database")
    # The configured mailboxes as the watcher loads them, each opened on a scripted server.
    monkeypatch.setattr(mail_config_module, "load_mail_accounts", lambda root, **kwargs: [mail_config(tmp_path), work])
    real = mail_service_module.MailService
    monkeypatch.setattr(mail_service_module, "MailService",
                        lambda config: real(config, client_factory=ClientFactory(main.client)))
    watcher = TriggerWatcher(store)
    assert watcher.look() == 0
    main.deliver(2, "tan@example.edu", "new in main")
    assert watcher.look() == 1 and queued_events(store, job["id"])[-1]["subject"] == "new in main"


def test_a_busy_mailbox_does_not_keep_another_mailboxs_older_mail_waiting(tmp_path):
    store, main, work = JobStore(tmp_path / "home"), Mailbox(tmp_path), Mailbox(tmp_path, "work")
    for box in (main, work):
        box.deliver(1, "tan@example.edu", "old", received_at=1.0)
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    watcher = TriggerWatcher(store, mail_service=lambda: [main.service(), work.service()])
    assert watcher.look() == 0
    work.deliver(2, "tan@example.edu", "at work, before the rush", received_at=100.0)
    # main, looked at first, has a full look's worth of newer matching mail every time.
    for rush in range(3):
        for uid in range(2 + rush * MAX_EVENTS, 2 + (rush + 1) * MAX_EVENTS):
            main.deliver(uid, "tan@example.edu", f"rush {uid}", received_at=200.0 + uid)
        assert watcher.look() == MAX_EVENTS
    subjects = [event["subject"] for event in queued_events(store, job["id"])]
    # The oldest first, across mailboxes: work's message in the first look, and nothing of main's skipped.
    assert subjects[0] == "at work, before the rush"
    assert subjects[1:] == [f"rush {uid}" for uid in range(2, 2 + 3 * MAX_EVENTS - 1)]
    assert watcher.look() == 1 and queued_events(store, job["id"])[-1]["subject"] == f"rush {1 + 3 * MAX_EVENTS}"


def test_backlogs_in_several_mailboxes_drain_once_each_and_in_order(tmp_path):
    store, main, work = JobStore(tmp_path / "home"), Mailbox(tmp_path), Mailbox(tmp_path, "work")
    for box in (main, work):
        box.deliver(1, "tan@example.edu", "old")
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    watcher = TriggerWatcher(store, mail_service=lambda: [main.service(), work.service()])
    assert watcher.look() == 0
    for uid in range(2, 8):
        main.deliver(uid, "news@example.com" if uid == 4 else "tan@example.edu", f"main {uid}", received_at=10.0 * uid)
    for uid in (2, 3):
        work.deliver(uid, "tan@example.edu", f"work {uid}", received_at=10.0 * uid + 5)
    assert [watcher.look() for _ in range(3)] == [MAX_EVENTS, 2, 0]
    assert [event["subject"] for event in queued_events(store, job["id"])] == [
        "main 2", "work 2", "main 3", "work 3", "main 5", "main 6", "main 7"]


def test_newer_mail_left_out_of_a_full_look_is_taken_by_the_next(tmp_path):
    store, main, work = JobStore(tmp_path / "home"), Mailbox(tmp_path), Mailbox(tmp_path, "work")
    for box in (main, work):
        box.deliver(1, "tan@example.edu", "old", received_at=1.0)
    job = reminder(store, tmp_path, {"type": "mail", "from": "tan@", "subject": ""})
    watcher = TriggerWatcher(store, mail_service=lambda: [main.service(), work.service()])
    assert watcher.look() == 0
    for uid in range(2, 2 + MAX_EVENTS):
        main.deliver(uid, "tan@example.edu", f"main {uid}", received_at=10.0 + uid)
    work.deliver(2, "news@example.com", "not watched for", received_at=50.0)
    work.deliver(3, "tan@example.edu", "newer at work", received_at=60.0)
    # main's five fill the look; work's message, newer than all of them, keeps its place for the next one.
    assert watcher.look() == MAX_EVENTS
    assert "newer at work" not in [event["subject"] for event in queued_events(store, job["id"])]
    assert watcher.look() == 1 and queued_events(store, job["id"])[-1]["subject"] == "newer at work"
    assert watcher.look() == 0


def test_due_reminder_is_delivered_while_a_mailbox_sync_is_stuck(tmp_path, monkeypatch):
    import threading

    from agent.runtime.jobs.host import JobsHost

    monkeypatch.setenv("ASTRA_JOBS_TRIGGER_SECONDS", "0.1")
    host = JobsHost(tmp_path / "home", desktop=None, weixin=None, tick_seconds=0.025)
    box = Mailbox(tmp_path)
    box.deliver(1, "fixture", "existing")
    watched = reminder(host.store, tmp_path, {"type": "mail", "from": "fixture"})
    entered, release = threading.Event(), threading.Event()
    service = box.service()
    sync = service.sync
    workers = []

    def held(folders):
        workers.append(threading.current_thread())
        entered.set()
        if not release.wait(8):
            raise TimeoutError
        return sync(folders)

    monkeypatch.setattr(service, "sync", held)
    monkeypatch.setattr(host.triggers, "_mail_service", lambda: service)

    async def scenario():
        host.start()
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            due = host.store.add(name="scheduled", prompt="drink water", original_request="remind me",
                                 kind="reminder", workdir=tmp_path, next_at=time.time())
            deadline = time.monotonic() + 3
            while not host.store.inbox() and time.monotonic() < deadline:
                await asyncio.sleep(0.025)
            assert [item["output"] for item in host.store.inbox()] == ["drink water"]
            assert len(host.store.history(due["id"])) == 1
            assert host.store.trigger_cursor(watched["id"]) is None
        finally:
            try:
                await asyncio.wait_for(host.close(), timeout=1)
            finally:
                release.set()
                for worker in workers:
                    await asyncio.to_thread(worker.join, 3)
        assert len(workers) == 1 and not workers[0].is_alive()
        assert host.store.trigger_cursor(watched["id"]) is None

    asyncio.run(scenario())


def test_jobs_serve_ticks_before_a_slow_trigger_finishes_and_stops_polling(tmp_path, monkeypatch):
    import threading

    from agent.runtime.jobs import scheduler

    entered, release = threading.Event(), threading.Event()
    workers = []

    def held(self):
        workers.append(threading.current_thread())
        entered.set()
        release.wait(4)
        return 0

    def first_tick(store):
        assert entered.wait(2)
        assert workers[0] is not threading.current_thread()
        assert not release.is_set()
        raise KeyboardInterrupt

    monkeypatch.setattr(TriggerWatcher, "look", held)
    monkeypatch.setattr(scheduler, "tick", first_tick)
    try:
        with pytest.raises(KeyboardInterrupt):
            execute_jobs_command(["serve"], home=tmp_path, allow_execution=True)
    finally:
        release.set()
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(2)
    assert len(workers) == 1 and not workers[0].is_alive()


def test_trigger_polling_recovers_after_an_error_and_wakes_the_scheduler(tmp_path, monkeypatch):
    import threading

    watcher = TriggerWatcher(JobStore(tmp_path))
    started = threading.Event()
    scans = []

    def intermittent():
        scans.append(threading.current_thread())
        if len(scans) == 1:
            raise OSError("temporarily unavailable")
        started.set()
        return 1

    monkeypatch.setattr(watcher, "look", intermittent)
    watcher.start(0.1)
    watcher.start(0.1)
    try:
        watcher.wait(3)
        assert started.is_set()
    finally:
        watcher.close()
        for worker in set(scans):
            worker.join(2)
    assert len(set(scans)) == 1 and not scans[0].is_alive()


@pytest.mark.parametrize("kind", ["mail", "file"])
def test_resuming_watch_rebaselines_without_losing_queued_or_future_events(tmp_path, kind):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    folder = tmp_path / "downloads"
    folder.mkdir()
    job = reminder(store, folder, {"type": kind})["id"]

    def deliver(index):
        if kind == "mail":
            box.deliver(index, "sender@example.org", str(index))
        else:
            (folder / str(index)).touch()

    deliver(1)
    watcher = TriggerWatcher(store, mail_service=box.service)
    assert watcher.look() == 0
    deliver(2)
    assert watcher.look() == 1
    store.set_state(job, "paused")
    deliver(3)
    assert watcher.look() == 0
    store = JobStore(store.home)
    store.set_state(job, "enabled")
    assert store.trigger_cursor(job) is None
    watcher = TriggerWatcher(store, mail_service=box.service)
    assert watcher.look() == 0 and store.trigger_cursor(job) is not None
    deliver(4)
    store.set_state(job, "enabled")  # An idempotent resume must not reset the cursor.
    assert watcher.look() == 1
    assert watcher.look() == 0
    assert len(tick(store)["executed"]) == 2
    key = "subject" if kind == "mail" else "name"
    assert [event[key] for event in queued_events(store, job)] == ["2", "4"]


def test_watcher_read_started_before_pause_cannot_restore_an_old_cursor(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "home")
    folder = tmp_path / "downloads"
    folder.mkdir()
    job = reminder(store, folder, {"type": "file"}, now=900)["id"]
    watcher = TriggerWatcher(store)
    assert watcher.look(now=950) == 0
    read = store.trigger_cursor

    def crossing_pause(job_id):
        cursor = read(job_id)
        other = JobStore(store.home)
        other.set_state(job_id, "paused", now=1001)
        (folder / "during-pause").touch()
        other.set_state(job_id, "enabled", now=1002)
        return cursor

    with monkeypatch.context() as patch:
        patch.setattr(store, "trigger_cursor", crossing_pause)
        assert watcher.look(now=1000) == 0
    assert read(job) is None and queued_events(store, job) == []
    assert watcher.look(now=1010) == 0
    (folder / "new").touch()
    assert watcher.look(now=1020) == 1
    assert [event["name"] for event in queued_events(store, job)] == ["new"]


@pytest.mark.parametrize("stage", ["headers", "body"])
@pytest.mark.parametrize("limit", [1, 10])
@pytest.mark.parametrize("read_first", [True, False], ids=["recent", "watch"])
def test_refused_uid_does_not_block_the_next_uid_and_is_repaired_exactly_once(tmp_path, stage, limit, read_first):
    from test_mail163_imap import MalformedMessageImap

    from agent.mail163.imap_client import Imap163Client

    class Refused(MalformedMessageImap):
        def uid(self, command, *args):
            if self.mode == "rejected_headers" and args[0] == "40" and "HEADER.FIELDS" in str(args[-1]):
                return b"NO", [b"private fixture"]
            return super().uid(command, *args)

    peer = Refused("rejected_" + stage)
    config = replace(mail_config(tmp_path), sync_limit=limit)

    def service():
        return MailService(config, client_factory=lambda c: Imap163Client(c, connection_factory=lambda *_: peer))

    store = JobStore(tmp_path / "home")
    job = reminder(store, tmp_path, {"type": "mail", "from": "example.com"})["id"]

    def look():
        return TriggerWatcher(JobStore(store.home), mail_service=service).look()

    peer.search_data = [b""]
    assert look() == 0
    cursor = store.trigger_cursor(job)
    if read_first:
        peer.search_data = [b"40"]
        assert look() == 0 and store.trigger_cursor(job) == cursor
    peer.search_data = [b"40 41"]
    if read_first:
        assert service().recent()["items"][0]["uid"] == 41
        # Only the refused UID remains to be fetched. This is still a failed
        # sync even though the cache has a new, verified message.
        refused = service().sync()
        assert refused.status == "failed" and refused.folders[0].error_code == "protocol_error"
    assert sum(look() for _ in range(4)) == 1
    assert [event["uid"] for event in queued_events(store, job)] == [41]
    cached = service().read("INBOX", 40, refresh=False)["item"]
    assert cached["warnings"] and "private fixture" not in str(cached)
    if stage == "body":
        assert (cached["subject"], cached["sender"]) == ("Broken message", "broken@example.com")
    peer.mode = "healthy"
    assert look() == 1 and look() == 0
    assert [event["uid"] for event in queued_events(store, job)] == [41, 40]
    assert service().read("INBOX", 40, refresh=False)["item"]["body_text"] == "good"


@pytest.mark.parametrize("stage", ["headers", "body"])
def test_a_persistently_refused_fetch_does_not_stall_later_pages_of_verified_mail(tmp_path, stage):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    job = reminder(store, tmp_path, {"type": "mail"})["id"]

    def look():
        return TriggerWatcher(JobStore(store.home), mail_service=box.service).look()

    box._publish()
    assert look() == 0
    good = list(range(2, MAX_EVENTS + 5))
    box.deliver(1, "sender@example.org", "refused")
    box.messages[1] = replace(box.messages[1], fetch_error=stage, warnings=(FETCH_REFUSED,))
    for uid in good:
        box.deliver(uid, "sender@example.org", str(uid))
    assert [look(), look(), look()] == [MAX_EVENTS, len(good) - MAX_EVENTS, 0]
    assert [event["uid"] for event in queued_events(store, job)] == good
    assert box.service().folder_state("INBOX").last_error_code == "protocol_error"
    box.deliver(1, "sender@example.org", "repaired")
    assert look() == 1 and look() == 0
    assert [event["uid"] for event in queued_events(store, job)] == [*good, 1]


@pytest.mark.parametrize("previous", ["none", "renumber", "resume"])
def test_a_failed_retry_cannot_establish_a_watch_baseline_from_cached_mail(tmp_path, previous):
    store, box = JobStore(tmp_path / "home"), Mailbox(tmp_path)
    job = reminder(store, tmp_path, {"type": "mail"})["id"]

    def look():
        return TriggerWatcher(JobStore(store.home), mail_service=box.service).look()

    if previous != "none":
        box._publish()
        assert look() == 0
        if previous == "renumber":
            box.renumber(box.validity + 1)
        else:
            store.set_state(job, "paused")
            store.set_state(job, "enabled")
    cursor = store.trigger_cursor(job)
    box.deliver(1, "sender@example.org", "refused")
    box.messages[1] = replace(box.messages[1], fetch_error="body", warnings=(FETCH_REFUSED,))
    box.deliver(2, "sender@example.org", "old")
    assert box.service().recent()["items"]
    assert look() == 0 and store.trigger_cursor(job) == cursor
    box.deliver(1, "sender@example.org", "repaired")
    assert look() == 0 and store.trigger_cursor(job) != cursor
    box.deliver(3, "sender@example.org", "new")
    assert look() == 1 and look() == 0
    assert [event["uid"] for event in queued_events(store, job)] == [3]


@pytest.mark.parametrize("limit", [1, 10])
def test_invalid_mime_word_keeps_its_message_and_next_uid_without_repeating_notices(tmp_path, limit):
    from test_mail163_imap import MalformedMessageImap
    from agent.mail163.imap_client import Imap163Client

    peer = MalformedMessageImap("bad_encoded_word")
    config = replace(mail_config(tmp_path), sync_limit=limit)
    store = JobStore(tmp_path / "home")
    job = reminder(store, tmp_path, {"type": "mail"})["id"]

    def service():
        return MailService(config, client_factory=lambda c: Imap163Client(c, connection_factory=lambda *_: peer))

    def look():
        return TriggerWatcher(JobStore(store.home), mail_service=service).look()

    peer.search_data = [b""]
    assert look() == 0
    peer.search_data = [b"40 41"]
    assert sum(look() for _ in range(3)) == 2
    assert [event["uid"] for event in queued_events(store, job)] == [40, 41]
    cached = service().read("INBOX", 40, refresh=False)["item"]
    assert cached["subject"] == "Invoice =?utf-8?B?A?= pending"
    assert cached["warnings"] and cached["body_text"] == "good"
    assert service().read("INBOX", 41, refresh=False)["item"]["subject"] == "Status ✓"
    assert len(tick(JobStore(store.home))["executed"]) == 2
    assert not look() and not tick(JobStore(store.home))["executed"]
