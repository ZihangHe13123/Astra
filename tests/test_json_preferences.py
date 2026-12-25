"""Saving the shared settings: while Windows refuses to replace a file that somebody is reading, over a file that
cannot be read, and next to another save."""

import json
import os
import threading
from types import SimpleNamespace

import pytest

from agent.runtime import json_preferences
from agent.runtime.instance_lock import InstanceLock
from agent.runtime.json_preferences import UnreadablePreferences, update_preferences


def refusal(winerror=None):
    """What os.replace raises: Windows adds its own code, other systems have no such attribute."""
    error = PermissionError(13, "Access is denied")
    if winerror is not None:
        error.winerror = winerror
    return error


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"theme": "nord"}', encoding="utf-8")
    return path


@pytest.fixture
def clock(monkeypatch):
    """Time passes only while the code under test waits."""
    clock = SimpleNamespace(now=100.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(json_preferences, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    return clock


def assert_nothing_left_behind(settings):
    assert {path.name for path in settings.parent.iterdir()} == {"settings.json", "settings.json.lock"}
    lock = InstanceLock(settings.with_name("settings.json.lock"))
    lock.acquire()
    lock.release()


def test_a_change_is_saved_once_the_reader_closes_the_file(settings, monkeypatch):
    # On Windows the system itself refuses while the file is open; elsewhere the test refuses the same way.
    real_replace = os.replace
    refusals = []
    with settings.open("rb") as reader:
        def replace(source, target):
            try:
                if os.name != "nt" and not reader.closed:
                    raise refusal(5)
                real_replace(source, target)
            except PermissionError as exc:
                refusals.append(exc)
                if len(refusals) == 3:
                    reader.close()
                raise

        monkeypatch.setattr(json_preferences.os, "replace", replace)
        update_preferences(settings, lambda data: data.update(sandbox_mode="local"))

    assert len(refusals) == 3
    assert json.loads(settings.read_text(encoding="utf-8")) == {"theme": "nord", "sandbox_mode": "local"}
    assert_nothing_left_behind(settings)


@pytest.mark.parametrize("winerror", [5, 32])
def test_a_refusal_that_lasts_is_reported_and_leaves_the_settings_alone(settings, monkeypatch, clock, winerror):
    before = settings.read_bytes()
    started = clock.now
    attempts = []

    def replace(source, target):
        attempts.append(source)
        raise refusal(winerror)

    monkeypatch.setattr(json_preferences.os, "replace", replace)
    with pytest.raises(PermissionError) as raised:
        update_preferences(settings, lambda data: data.update(sandbox_mode="local"))

    assert raised.value.winerror == winerror
    assert len(attempts) > 1 and len(set(attempts)) == 1
    # Other writers give up on the lock after 5 seconds, so this one must be done well before that.
    assert clock.now - started < 2.5
    assert settings.read_bytes() == before
    assert_nothing_left_behind(settings)


@pytest.mark.parametrize("error", [refusal(), OSError(28, "No space left on device")])
def test_other_failures_are_reported_at_once(settings, monkeypatch, clock, error):
    before = settings.read_bytes()
    started = clock.now
    attempts = []

    def replace(source, target):
        attempts.append(source)
        raise error

    monkeypatch.setattr(json_preferences.os, "replace", replace)
    with pytest.raises(OSError) as raised:
        update_preferences(settings, lambda data: data.update(sandbox_mode="local"))

    assert raised.value is error
    assert len(attempts) == 1 and clock.now == started
    assert settings.read_bytes() == before
    assert_nothing_left_behind(settings)


# What a hand edit or an editor that is still saving can leave behind.
UNREADABLE = {
    "one comma too many": b'{"theme": "nord", "approval_deny_rules": ["rm"],}\n',
    "empty": b"",
    "not an object": b'["theme"]\n',
    "not UTF-8": '{"theme": "\u5317"}'.encode("gbk"),
}


@pytest.fixture(params=UNREADABLE.values(), ids=UNREADABLE.keys())
def unreadable(request, settings):
    settings.write_bytes(request.param)
    return settings


def test_a_file_that_cannot_be_read_is_reported_and_left_as_it_is(unreadable):
    before = unreadable.read_bytes()
    with pytest.raises(UnreadablePreferences, match="settings.json"):
        update_preferences(unreadable, lambda data: data.update(sandbox_mode="local"))
    assert unreadable.read_bytes() == before
    assert_nothing_left_behind(unreadable)


def test_a_file_its_caller_writes_whole_can_be_replaced(unreadable):
    update_preferences(unreadable, lambda data: data.update(cursor="7"), keep_unreadable=False)
    assert json.loads(unreadable.read_text(encoding="utf-8")) == {"cursor": "7"}


def _saves():
    """Every way a command or a card saves one setting of its own into the shared file."""
    from agent.cli import (
        bar_preferences, context_index_preferences, external_agent_preferences, memory_consolidation_preferences, mode_preferences,
        model_preferences, persona_preferences, ptc_preferences, search_preferences, usage_commands,
        vision_tile_preferences, voice_preferences,
    )
    from agent.runtime.tools.grants import AllowRules

    return {
        "allow rule": lambda: AllowRules(model_preferences.model_settings_path()).add("k" * 32, label="write", tool="t"),
        "allow rule removed": lambda: AllowRules(model_preferences.model_settings_path()).remove("k" * 32),
        "bar output": lambda: bar_preferences.save_bar_output_mode("stream"),
        "budget": lambda: usage_commands.set_budget("5000"),
        "context index": lambda: context_index_preferences.save_context_index_preferences("session"),
        "outside agent": lambda: external_agent_preferences.save_agent_preference("cc", enabled=True),
        "effort": lambda: mode_preferences.save_reasoning_effort("low"),
        "memory consolidation": lambda: memory_consolidation_preferences.save_memory_consolidation_mode("review"),
        "memory reasoning": lambda: memory_consolidation_preferences.save_memory_consolidation_reasoning("high"),
        "model": lambda: model_preferences.save_selected_model("m", {"m"}),
        "persona": lambda: persona_preferences.save_selected_persona("work"),
        "price": lambda: usage_commands.set_price("m", ["1", "2"]),
        "search": lambda: search_preferences.save_selected_search_provider("exa"),
        "tool form": lambda: ptc_preferences.save_ptc_mode("code"),
        "vision tiles": lambda: vision_tile_preferences.save_vision_tiles_enabled(False),
        "voice": lambda: voice_preferences.VoicePreferences().save(enabled=True),
    }


@pytest.mark.parametrize("name", _saves())
def test_saving_one_setting_never_costs_the_others(settings, monkeypatch, name):
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    save = _saves()[name]
    others = {"theme": "nord", "approval_deny_rules": ["rm"]}
    settings.write_text(json.dumps(others), encoding="utf-8")
    save()
    saved = json.loads(settings.read_text(encoding="utf-8"))
    assert {key: saved[key] for key in others} == others and len(saved) > len(others)

    settings.write_bytes(UNREADABLE["one comma too many"])
    with pytest.raises(OSError):
        save()
    assert settings.read_bytes() == UNREADABLE["one comma too many"]


def test_the_bar_output_mode_waits_for_a_save_in_progress(settings, monkeypatch):
    from agent.cli.bar_preferences import load_bar_output_mode, save_bar_output_mode

    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    bar = threading.Thread(target=save_bar_output_mode, args=("stream",))

    def change(data):
        bar.start()
        bar.join(0.3)  # long enough to write, if it did not wait for this save
        data["sandbox_mode"] = "local"

    update_preferences(settings, change)
    bar.join(10)
    assert load_bar_output_mode() == "stream"
    assert json.loads(settings.read_text(encoding="utf-8")) == {
        "theme": "nord", "sandbox_mode": "local", "bar_output_mode": "stream"}


def test_state_files_astra_owns_recover_from_damage(tmp_path, monkeypatch):
    from agent.channels.weixin import WeixinAccount, WeixinStore
    from agent.cli.provider_connections import connections_path, save_connection
    from agent.runtime.jobs.calendar import quiet_hours, set_quiet_hours

    monkeypatch.setenv("AGENT_CONNECTIONS_DIR", str(tmp_path / "connections"))
    store = WeixinStore(tmp_path / "weixin")
    damaged = [store.root / "account.json", store.root / "sync.json", connections_path() / "test.json",
               tmp_path / "jobs" / "preferences.json"]
    for path in damaged:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"half": ', encoding="utf-8")

    epoch, _, _ = store.claim_sync()
    assert store.save_sync("cursor", [], epoch) and store.sync_buf() == "cursor"
    store.save_account(WeixinAccount("a", "t", "https://example.test", "u"))
    assert store.account().account_id == "a"
    save_connection("test", {"route_id": "custom", "base_url": "http://127.0.0.1:9/v1"})
    assert json.loads((connections_path() / "test.json").read_text(encoding="utf-8"))["connection"]["route_id"] == "custom"
    window = {"start": "23:00", "end": "07:00"}
    set_quiet_hours(tmp_path, window)
    assert quiet_hours(tmp_path) == window
