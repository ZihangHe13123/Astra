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
        message = ChannelMessage("weixin", "person", "person", "fixture", local_tools=True)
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


def test_chat_approval_shows_invisible_characters_and_padding_but_keeps_the_original_request():
    from copy import deepcopy

    request = {"kind": "host_execution", "approval_title": "测试\u202e标题", "agent_reason": "看\u200b样本",
               "target": "中文 👩🏽‍💻" + " " * 40 + "尾部", "action_label": "选\t项", "choices": ["once", "deny"]}
    original = deepcopy(request)
    prompt = approval_prompt(request, 60, reply_code="AB12")
    assert r"测试\u{202E}标题" in prompt and r"看\u{200B}样本" in prompt
    assert r"选\t项" in prompt and "中文 👩🏽‍💻" in prompt
    assert "40" in prompt and " " * 40 not in prompt and "尾部" in prompt
    assert prompt.endswith("卡号 #AB12") and request == original


def test_chat_approval_keeps_credential_warning_and_footer_when_preview_is_bounded():
    request = {"kind": "host_execution", "credential_outbound": True, "choices": ["once", "deny"],
               "target": "合成目标" * 100, "agent_reason": "\u2066" * 2000}
    prompt = approval_prompt(request, 60, reply_code="AB12")
    assert "可能向外发送凭证" in prompt
    assert len(prompt.encode("utf-8")) <= _CHAT_PROMPT_BYTES
    assert "同意" in prompt and prompt.endswith("卡号 #AB12")


def test_shell_card_uses_its_designated_target_or_the_visible_command():
    request = {"tool_name": "bash", "arguments": {"command": "样本\u2066内容"}, "choices": ["once", "deny"]}
    assert r"样本\u{2066}内容" in approval_prompt(request, 60)
    card = approval_prompt({**request, "target": "原审批目标"}, 60)
    assert "原审批目标" in card and "样本" not in card


def test_chat_draft_with_hidden_padding_remains_a_desktop_decision():
    from agent.channels.approvals import _chat_offer

    source = {"draft": {"to": "收件人", "text": "头部" + " " * 42 + "尾部"}, "choices": ["once", "deny"]}
    prompt, votable = _chat_offer(source, 60, private=True, limit=1800, reply_code="AB12")
    assert not votable and "桌面" in prompt and "头部" not in prompt
    source["draft"]["text"] = "你好 ☀️\n第二行"
    prompt, votable = _chat_offer(source, 60, private=True, limit=1800, reply_code="AB12")
    assert votable and source["draft"]["text"] in prompt and prompt.endswith("卡号 #AB12")


def test_narrow_card_keeps_its_choices_and_warning_when_full_instructions_will_not_fit():
    async def scenario():
        decision = asyncio.get_running_loop().create_future()

        class Chat:
            approval_prompt_limit = 100

            def allocate_approval_code(self, _message):
                return "AB12"

            async def ask_approval(self, _message, prompt, answer):
                assert len(prompt) <= self.approval_prompt_limit
                assert "可能向外发送凭证" in prompt and prompt.endswith("卡号 #AB12")
                assert all(label in prompt for label in ("同意", "拒绝", "本任务", "本会话", "以后都允许"))
                answer("once")
                return True

            async def end_approval(self, _owner, _notice=""):
                pass

        message = ChannelMessage("weixin", "person", "person", "fixture", local_tools=True)
        request = {"kind": "computer_foreground_takeover", "credential_outbound": True, "target": "长" * 300,
                   "choices": ["once", "task", "session", "always", "deny"]}
        return await await_chat_approval(Chat(), message, request, decision, decision.set_result, timeout=1)

    assert asyncio.run(scenario()) == "once"
