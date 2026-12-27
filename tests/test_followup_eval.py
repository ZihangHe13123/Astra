import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agent.evals.memory import consolidation, live, run
from agent.runtime import llm

FIXTURE = Path(__file__).resolve().parents[1] / "agent/evals/memory/data/followups-dates-v1.json"


class WorldModel:
    def __init__(self, *, wrong=False):
        self.calls = []
        self.wrong = wrong

    async def chat_limited(self, messages, **options):
        payload = json.loads(messages[1]["content"])
        home = Path(os.environ["ASTRA_HOME"])
        self.calls.append((home, Path(os.environ["AGENT_SETTINGS_PATH"]), payload, options))
        [message] = payload["new_messages"]
        text, ref = message["text"], message["id"]
        assert payload["now"] == "2026-12-04 10:00 周五"
        reply = {"add": [], "update": [], "close": []}
        dates = {"下周三上午十点要去字节二面": "2026-12-09 10:00", "月底前要把签证材料交给中介": "2026-12-31",
                 "后天上午要去医院复查": "2026-12-06 09:00", "明天下午三点跟房东看房": "2026-12-04 15:00",
                 "我周五前把季度报告发给老板": "2026-12-04", "周二下午两点看牙医": "2026-12-08 14:00"}
        if text in dates or (self.wrong and text.startswith("如果")):
            at = "2026-12-18" if self.wrong else dates[text]
            kind = "commitment" if "报告" in text else "event"
            plan_at = "2026-12-03 10:00" if "季度报告" in text else "2026-12-04 11:00"
            reply["add"].append({"kind": kind, "what": text, "event_at": at, "evidence": [ref],
                                 "plan": {"at": plan_at, "how": "attach"}})
        elif text.startswith("牙医改"):
            [target] = payload["items"]
            reply["update"].append({"id":target["id"], "event_at":"2026-12-10 10:00",
                                    "plan":{"at":"2026-12-09 18:00","how":"push"}, "evidence":[ref]})
        elif "取消" in text or "别提醒" in text:
            [target] = payload["items"]
            reason = "cancelled" if "取消" in text else "dismissed"
            reply["close"].append({"id":target["id"],"reason":"postponed" if self.wrong else reason,"evidence":[ref]})
        elif "提醒我吃药" in text:
            assert [j["name"] for j in payload["existing_jobs"]] == ["吃药"]
        return {"content":json.dumps(reply,ensure_ascii=False)}


@pytest.mark.parametrize("wrong", [False, True])
def test_cli_scores_all_thirteen_worlds_with_the_shared_planner_and_isolated_state(tmp_path, monkeypatch, wrong):
    scripted = WorldModel(wrong=wrong)
    keys = []
    monkeypatch.setattr(live, "resolve_live_config", lambda key: (keys.append(key), "fixture"))
    monkeypatch.setattr(llm, "LLMClient", lambda config: scripted)
    monkeypatch.setattr(consolidation, "host_offset_at", lambda moment: timedelta(hours=8))
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    previous = (os.environ.get("ASTRA_HOME"), os.environ.get("AGENT_SETTINGS_PATH"))
    output = tmp_path / "report.json"
    assert run.main(["--followups","--out",str(output),"--quiet","--reasoning","high"]) == 0
    report = json.loads(output.read_text())
    assert keys == ["deepseek-flash"] and report["meta"]["tier"] == "followups"
    assert report["isolation"]["violations"] == [] and not report["followups"]["failures"]
    result = report["followups"]["summary"]
    assert result["worlds"] == 13 and result["expected"] == 9 and result["controls"] == 5
    if wrong:
        assert result["hit"] < 1 and result["control_extra"] == 1 and result["extra"] >= 1
        assert result["rejected"]["bad_reason"] == 2
    else:
        assert result["hit"] == 1 and result["extra"] == result["control_extra"] == 0
        assert result["rejected"] == {"late_plan": 1}
        assert all(step["hit"] for world in report["followups"]["worlds"] for step in world["expected"])
    assert len(scripted.calls) == 14 and len({c[0] for c in scripted.calls}) == 13
    assert all(settings.is_relative_to(home.parent) and home != Path(previous[0]) for home,settings,_,_ in scripted.calls)
    assert (os.environ.get("ASTRA_HOME"), os.environ.get("AGENT_SETTINGS_PATH")) == previous
    assert all(opt["reasoning_effort"] == "high" for _,_,_,opt in scripted.calls)
    [cross_month] = [msg for _,_,body,_ in scripted.calls for msg in body["new_messages"] if "季度报告" in msg["text"]]
    assert cross_month["sent"] == "2026-11-30 10:00 周一"
    [month_end] = [msg for _,_,body,_ in scripted.calls for msg in body["new_messages"]
                   if msg["text"] == "月底前要把签证材料交给中介"]
    assert (month_end["sent"], month_end["place"]) == ("2026-12-04 09:30 周五", "和 Lyra 的对话")
    assert output.with_suffix(".md").is_file()


@pytest.mark.parametrize(("offset", "expected_worlds"), [(8, 1), (0, 0)])
def test_custom_fixture_world_model_and_timezone_guard_exclude_skips(tmp_path, monkeypatch, offset, expected_worlds):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    scripted = WorldModel()
    keys = []
    monkeypatch.setattr(live, "resolve_live_config", lambda key: (keys.append(key), "scripted"))
    monkeypatch.setattr(llm, "LLMClient", lambda _: scripted)
    offsets = []
    def host(moment):
        offsets.append(moment)
        return timedelta(hours=offset)
    monkeypatch.setattr(consolidation, "host_offset_at", host)
    data = json.loads(FIXTURE.read_text())
    ident = data["worlds"][0]["id"]
    custom = tmp_path / "custom.json"
    custom.write_text(json.dumps(data), encoding="utf-8")
    output = tmp_path / "limited.json"
    assert run.main(["--followups","--fixture",str(custom),"--world",ident,"--model","local-test",
                     "--reasoning","off","--out",str(output)]) == 0
    assert offsets == [datetime.fromisoformat("2026-12-04T10:00:00+08:00")]
    result = json.loads(output.read_text())["followups"]
    [world] = result["worlds"]
    assert world["id"] == ident and result["summary"]["worlds"] == expected_worlds
    if expected_worlds:
        assert keys == ["local-test"]
        assert scripted.calls[0][-1]["disable_thinking"] and "reasoning_effort" not in scripted.calls[0][-1]
    else:
        assert "offset" in world["skipped"] and "+08:00" in world["skipped"] and not scripted.calls
        assert result["summary"]["hit"] is None and result["summary"]["controls"] == 0


def test_scoring_requires_the_evidence_for_this_event_and_the_requested_time_window():
    from agent.evals.memory.followups import matches

    expect={"action":"add","kind":["event"],"date":"2026-12-06","time_range":["06:00","12:00"],"allow_all_day":True,
            "evidence":["mine"]}
    got={"action":"add","id":"f000000000001","kind":"event","all_day":False,"event_at":"2026-12-06 12:00",
         "evidence":[3],"legal_plan":True}
    assert matches(got, expect, {"mine":3}, {})
    assert not matches({**got,"event_at":"2026-12-06 12:01"}, expect, {"mine":3}, {})
    assert not matches({**got,"evidence":[4]}, expect, {"mine":3}, {})
    assert not matches({**got,"legal_plan":False}, expect, {"mine":3}, {})
    assert matches({**got,"event_at":"2026-12-06","all_day":True}, expect, {"mine":3}, {})
    change = {"action":"update","target":"dentist","date":"2026-12-10","time":"10:00"}
    assert not matches({**got,"action":"update","event_at":"2026-12-10 10:00"}, change, {}, {"dentist":"different"})


def test_eval_scores_a_legal_immediate_attachment_for_a_last_minute_event(tmp_path, monkeypatch):
    from test_followup_planner import Script, addition

    data = json.loads(FIXTURE.read_text())
    world = data["worlds"][0]
    # Run the interview world five minutes before its timed event.
    data["now"] = "2026-12-09T09:55:00+08:00"
    custom = tmp_path / "last-minute.json"
    custom.write_text(json.dumps({**data, "worlds": [world]}))
    model = Script({"add": [addition(1, event_at="2026-12-09 10:00", plan={"at": "2026-12-08 20:00", "how": "push"})]})
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    monkeypatch.setattr(live, "resolve_live_config", lambda key: (None, "script"))
    monkeypatch.setattr(llm, "LLMClient", lambda config: model)
    monkeypatch.setattr(consolidation, "host_offset_at", lambda moment: timedelta(hours=8))
    out = tmp_path / "result.json"
    assert run.main(["--followups", "--fixture", str(custom), "--out", str(out), "--quiet"]) == 0
    summary = json.loads(out.read_text())["followups"]["summary"]
    assert (summary["expected"], summary["hit"], summary["extra"], summary["rejected"]) == (1, 1, 0, {"late_plan": 1})
