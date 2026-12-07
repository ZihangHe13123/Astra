import asyncio

import pytest

from agent.channels.approvals import _CHAT_PROMPT_BYTES, approval_prompt, await_chat_approval, hide_credentials
from agent.channels.base import ChannelMessage
from agent.runtime.memory import MemoryStore
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry


@pytest.mark.parametrize("action", ["forget", "core_remove", "revise"])
def test_memory_card_describes_the_requested_target_and_scope(tmp_path, action):
    store = MemoryStore(tmp_path / "memory.db")
    store.migrate_core(apply=True)
    record, _ = store.remember(kind="preference", summary="合成偏好", content="合成旧正文",
                                standing="notes" if action == "core_remove" else None)
    tools = ToolRegistry()
    register_memory_tools(tools, store, session_id=lambda: "s", messages=lambda: [
        {"role": "user", "content": "修订"},
        {"role": "user", "content": "delivered fixture", "provenance": "delegate"},
    ])
    args = {"action": action, "memory_id": record.record_id, "content": "新的合成正文"}
    request = tools.get("memory").manual_approval_check(args)
    assert request is not None
    lines = approval_prompt(request, 60, reply_code="AB12").splitlines()
    assert lines[:3] == [f"需要你批准：{request['approval_title']}", f"对象：{request['approval_summary']}",
                         f"范围：{request['scope']}"]
    assert record.record_id[:8] in lines[1] and lines[-1] == "卡号 #AB12"
    assert not any(line.startswith("旧内容：") for line in lines)


def test_chat_card_redacts_before_truncating_and_omits_missing_fields():
    secret = "sk-" + "K" * 25
    title = "变更记忆"
    summary = "合成 " + secret + " " + "字" * 250
    request = {"kind": "memory_forget", "approval_title": title, "approval_summary": summary, "detail": "全量旧内容"}
    prompt = approval_prompt(request, 60)
    assert prompt.splitlines()[1] == "对象：" + hide_credentials(summary)[:200] + "…"
    assert secret not in prompt and "全量旧内容" not in prompt and "范围：" not in prompt
    request.pop("approval_summary")
    request["scope"] = "合成范围"
    assert approval_prompt(request, 60).splitlines()[1] == "范围：合成范围"


def test_non_memory_approval_remains_byte_identical():
    request = {"kind": "file_write", "approval_title": "保存文件", "approval_summary": "不加在卡里",
               "scope": "合成范围", "target": "example.txt", "reason": "用户要求"}
    assert approval_prompt(request, 90, reply_code="12AB").encode() == (
        "需要你批准：保存文件\nexample.txt\n原因：用户要求\n回复“同意”执行一次，“拒绝”取消；2 分钟内没回复就不执行。\n卡号 #12AB"
    ).encode()


def test_memory_card_keeps_its_reply_and_code_within_the_delivery_budget():
    request = {"kind": "memory_forget", "approval_title": "忘记记忆", "approval_summary": "字" * 200,
               "scope": "全局记忆", "target": "合" * 300, "reason": "成" * 450}
    prompt = approval_prompt(request, 60, reply_code="AB12")
    assert len(prompt.encode("utf-8")) <= _CHAT_PROMPT_BYTES
    assert "对象：" + "字" * 200 in prompt and "范围：全局记忆" in prompt
    assert prompt.endswith("回复“同意”执行一次，“拒绝”取消；1 分钟内没回复就不执行。\n卡号 #AB12")


def test_chat_registration_respects_the_channels_smaller_memory_card_limit():
    prompts = []

    class Chat:
        approval_prompt_limit = 145

        def allocate_approval_code(self, message):
            return "AB12"

        async def ask_approval(self, message, prompt, answer):
            prompts.append(prompt)
            answer("deny")
            return True

        async def end_approval(self, owner, notice=""):
            pass

    async def deliver():
        future = asyncio.get_running_loop().create_future()
        message = ChannelMessage("weixin", "person", "person", "fixture")
        request = {"kind": "memory_forget", "approval_title": "忘记记忆", "approval_summary": "忘记 #12345678 简短摘要",
                   "scope": "全局记忆", "target": "T" * 300}
        return await await_chat_approval(Chat(), message, request, future, future.set_result, timeout=1)

    assert asyncio.run(deliver()) == "deny"
    [prompt] = prompts
    assert len(prompt) <= Chat.approval_prompt_limit and prompt.endswith("卡号 #AB12")
    assert "对象：忘记 #12345678 简短摘要\n范围：全局记忆" in prompt


_FAKE_KEY = "sk-ant-api03-" + "Q7rM2xV9-Lp4_Tz8" * 6 + "AA"


@pytest.mark.parametrize("field,value,line", [
    pytest.param("operation", f"轮换 {_FAKE_KEY}", "需要你批准：轮换 sk-ant-a…", id="title-from-operation"),
    pytest.param("agent_reason", f"用户给的令牌{_FAKE_KEY}", "原因：用户给的令牌sk-ant-a…", id="agent-reason"),
    pytest.param("action_label", f"Revoke {_FAKE_KEY}", "将点击：Revoke sk-ant-a…", id="action-label"),
    pytest.param("scope", f"项目记忆（{_FAKE_KEY}）", "范围：项目记忆（sk-ant-a…）", id="memory-scope"),
])
def test_chat_card_hides_credentials_in_every_free_text_line(field, value, line):
    request = {"kind": "memory_forget" if field == "scope" else "file_write", "target": "example.txt", field: value}
    lines = approval_prompt(request, 60).splitlines()
    assert line in lines and _FAKE_KEY not in "\n".join(lines)


def test_chat_card_keeps_ordinary_free_text_lines():
    plain = "sk-learn、task-123、desk-top、risk-assessment-2024-q3-report-final"
    request = {"kind": "memory_forget", "approval_title": plain, "scope": plain, "action_label": plain,
               "agent_reason": plain, "target": "example.txt"}
    assert approval_prompt(request, 60).splitlines()[:5] == [
        f"需要你批准：{plain}", f"范围：{plain}", f"将点击：{plain}", "example.txt", f"原因：{plain}"]
