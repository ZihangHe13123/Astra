import json
import os
from datetime import timedelta
from pathlib import Path

import pytest

from agent.evals.memory import consolidation, followups, live, run
from agent.runtime import llm
from agent.runtime.jobs.store import JobStore

FIXTURE = followups.FIXTURE.with_name("followups-research-v1.json")


def test_research_score_requires_dates_kind_evidence_and_requested_flag():
    expected = {"action":"add", "kind":["followup"], "from_date":["2026-12-07","2026-12-07"],
                "to_date":["2026-12-08","2026-12-11"], "waiting":True, "evidence":["sony"]}
    actual = {"action":"add", "kind":"followup", "window":{"from":"2026-12-07 23:00","to":"2026-12-11 18:00"},
              "waiting":True, "evidence":[7], "legal_plan":False}
    def matches(row, want=expected):
        return followups.matches(row, want, {"sony":7}, {})
    assert matches(actual)
    assert not matches({**actual,"kind":"event"})
    assert not matches({**actual,"evidence":[8]})
    assert not matches({**actual,"waiting":False})
    assert not matches({**actual,"window":{**actual["window"],"from":"2026-12-08"}})
    assert not matches({**actual,"window":{**actual["window"],"to":"2026-12-12"}})
    assert matches({**actual,"waiting":False}, {k:v for k,v in expected.items() if k != "waiting"})


@pytest.mark.parametrize("wrong", [False, True])
def test_scripted_research_worlds_are_isolated_and_score_false_positives(tmp_path, monkeypatch, wrong):
    calls = []
    class Model:
        async def chat_limited(self, messages, **options):
            payload = json.loads(messages[1]["content"])
            [msg] = payload["new_messages"]
            home = Path(os.environ["ASTRA_HOME"])
            calls.append((home, Path(os.environ["AGENT_SETTINGS_PATH"]), msg["text"]))
            assert payload["now"] == "2026-12-04 10:00 周五"
            text = msg["text"]
            ref = msg["id"]
            addition = {"kind":"followup", "what":"新品价格", "question":"价格多少？", "known":"", "evidence":[ref]}
            cases = {
                "听说苹果下周三公布新 iPad 的价格": ("09:20","微信","09","12",False),
                "等索尼下周一公布新耳机的价格，我再决定买不买": ("09:25","和 Lyra 的对话","07","11",True),
                "不知道那款新出的机械键盘什么时候降价": ("09:40","和 Lyra 的对话","06","16",False)}
            result = {}
            if text in cases:
                clock, place, start, end, waiting = cases[text]
                assert not payload["items"] and not payload["existing_jobs"]
                assert (msg["sent"], msg["place"]) == (f"2026-12-04 {clock} 周五", place)
                if wrong:
                    start, end, waiting = "08", "13", False
                result = {"add":[{**addition,"window":{"from":"2026-12-"+start,"to":"2026-12-"+end},"waiting":waiting}]}
            elif text == "iPad 价格已经出来了，我看到了":
                [item] = payload["items"]
                assert item["kind"] == "followup" and item["what"] == "iPad 价格"
                assert item["window"]["from"].startswith("2026-12-09") and item["window"]["to"].startswith("2026-12-12")
                assert (msg["sent"],msg["place"]) == ("2026-12-04 09:50 周五","微信")
                result = {"close":[{"id":item["id"],"reason":"dismissed" if wrong else "done","evidence":[ref]}]}
            else:
                assert not payload["items"]
                assert text in {"我的签证还在审，结果出来会发邮件给我","听说那家店下周开业，到时候我路过就知道了",
                                "苹果发布会是哪天来着？哦我查到了，是下周三","帮我每天看看比特币的价格"}
                if "比特币" in text:
                    [job] = payload["existing_jobs"]
                    assert (job["kind"],job["name"]) == ("check","比特币价格")
                    [saved] = JobStore(home).jobs()
                    assert saved["spec"]["calendar"]["time"] == "09:00" and len(saved["spec"]["calendar"]["days"]) == 7
                else:
                    assert not payload["existing_jobs"]
                if wrong and "签证" in text:
                    result = {"add":[{**addition,"window":{"from":"2026-12-07","to":"2026-12-10"}}]}
            return {"content":json.dumps(result,ensure_ascii=False)}
    monkeypatch.setattr(live, "resolve_live_config", lambda _: (None, "fixture"))
    monkeypatch.setattr(llm, "LLMClient", lambda _: Model())
    monkeypatch.setattr(consolidation, "host_offset_at", lambda _: timedelta(hours=8))
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    before = os.environ["ASTRA_HOME"], os.environ["AGENT_SETTINGS_PATH"]
    output = tmp_path / "results.json"
    assert run.main(["--followups","--fixture",str(FIXTURE),"--out",str(output),"--quiet"]) == 0
    report = json.loads(output.read_text())
    assert report["isolation"]["violations"] == [] and report["followups"]["failures"] == []
    scores = report["followups"]["summary"]
    assert (scores["worlds"],scores["expected"],scores["controls"]) == (8,4,4)
    assert scores["hit"] == (0 if wrong else 1)
    assert (scores["extra"],scores["control_extra"]) == ((5,1) if wrong else (0,0))
    assert (os.environ["ASTRA_HOME"],os.environ["AGENT_SETTINGS_PATH"]) == before
    assert len(calls) == len({home for home,_,_ in calls}) == len({text for _,_,text in calls}) == 8
    assert all(settings.is_relative_to(home.parent) for home,settings,_ in calls)
