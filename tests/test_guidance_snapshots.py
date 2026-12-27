import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from agent.runtime.context import AgentContext
from agent.runtime.project_instructions import ProjectInstructions
from agent.runtime.react import ReActAgent
from agent.runtime.skills import SkillStore
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.core.msg import ContentBlock, Msg
from agent.cli.guidance_commands import execute_guidance_command
from agent.cli.skill_commands import execute_skill_command


def project(tmp_path, name="project"):
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    (root / "AGENTS.md").write_text("Root contract v1", encoding="utf-8")
    return root


class RecordingLLM:
    def __init__(self):
        self.requests = []

    async def chat_stream(self, messages, tools, **kwargs):
        self.requests.append(copy.deepcopy((messages, tools)))
        yield {"type": "done", "content": "done", "usage": None}


def agent_for(root, monkeypatch, *, context=None):
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "trusted")
    store = SkillStore(root / "skills")
    llm = RecordingLLM()
    agent = ReActAgent("fixture", llm, ToolRegistry(), system_prompt="Shared identity", skill_store=store)
    agent._sandbox = SimpleNamespace(workdir=str(root))
    if context is not None:
        agent.context = context
    return agent, llm, store


def reply(agent, text):
    asyncio.run(agent.reply(Msg(content=[ContentBlock.text(text)])))


def test_discovery_is_deduplicated_frozen_and_bounded(tmp_path):
    root = project(tmp_path)
    area = root / "src" / "nested"
    area.mkdir(parents=True)
    (root / "src" / "AGENTS.md").write_text("Area contract", encoding="utf-8")
    (area / "AGENTS.md").write_text("Area contract", encoding="utf-8")
    loader = ProjectInstructions(root, trusted=True, max_bytes=512)
    discovered = loader.discover({str(area / "future.py")})
    assert discovered.count("Area contract") == 1
    assert loader.discover({str(area / "future.py")}) == ""
    (root / "AGENTS.md").write_text("Changed root", encoding="utf-8")
    restored = ProjectInstructions(root, trusted=True, snapshot=loader.snapshot())
    assert "Root contract v1" in restored.base_prompt
    assert "Changed root" not in restored.base_prompt
    assert "Area contract" in restored.discovered_prompt
    assert len((loader.base_prompt + loader.discovered_prompt).encode()) <= 512


def test_discovery_rejects_external_and_symlinked_instructions(tmp_path):
    root = project(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "AGENTS.md").write_text("External authority", encoding="utf-8")
    area = root / "src"
    area.mkdir()
    (area / "AGENTS.md").symlink_to(outside / "AGENTS.md")
    loader = ProjectInstructions(root, trusted=True)
    assert loader.discover({str(outside / "file.py"), str(area / "file.py")}) == ""
    restored = ProjectInstructions(root, trusted=False, snapshot=loader.snapshot())
    assert restored.base_prompt == restored.discovered_prompt == ""


def test_utf8_budget_reports_truncation(tmp_path):
    root = project(tmp_path)
    (root / "AGENTS.md").write_text("中文规则" * 300, encoding="utf-8")
    loader = ProjectInstructions(root, trusted=True, max_bytes=256)
    assert len(loader.base_prompt.encode()) <= 256
    assert "\ufffd" not in loader.base_prompt
    assert loader.warnings


def test_duplicate_content_is_not_readmitted_with_a_smaller_remaining_budget(tmp_path):
    root = project(tmp_path)
    text = "Shared contract. " * 20
    (root / "AGENTS.md").write_text(text, encoding="utf-8")
    area = root / "src"
    area.mkdir()
    (area / "AGENTS.md").write_text(text, encoding="utf-8")
    loader = ProjectInstructions(root, trusted=True, max_bytes=768)
    assert loader.discover({str(area / "file.py")}) == ""
    restored = ProjectInstructions(root, trusted=True, snapshot=loader.snapshot())
    assert restored.discovered_prompt == ""


def test_disk_changes_are_pending_until_explicit_application(tmp_path, monkeypatch):
    root = project(tmp_path)
    agent, llm, store = agent_for(root, monkeypatch)
    reply(agent, "first")
    first_messages, first_tools = llm.requests[0]
    first_tool_cost = agent.context._tools_token_cost
    (root / "AGENTS.md").write_text("Root contract v2", encoding="utf-8")
    store.create("new-skill", "---\nname: new-skill\ndescription: Newly saved guidance\n---\nInstructions")
    agent.tools.register(ToolDef("new_tool", "New tool", {"type": "object", "properties": {}}, lambda: "ok"))
    reply(agent, "second")
    second_messages, second_tools = llm.requests[1]
    assert second_messages[:len(first_messages)] == first_messages
    assert second_tools == first_tools
    assert agent.context._tools_token_cost == first_tool_cost
    assert "Root contract v2" not in second_messages[0]["content"]
    status = agent.guidance_status()
    assert status["pending"]["project"] and status["pending"]["skills"]
    before = copy.deepcopy(agent.context.messages)
    agent.refresh_session_guidance()
    assert agent.context.messages == before
    reply(agent, "third")
    third_messages, third_tools = llm.requests[2]
    assert "Root contract v2" in third_messages[0]["content"]
    assert "new-skill" in third_messages[0]["content"]
    assert any(item["function"]["name"] == "new_tool" for item in third_tools)


def test_a_channel_style_follows_the_guidance_through_its_application_refresh_and_reset(tmp_path, monkeypatch):
    style = "[Chat style] Short messages, like texting."
    root = project(tmp_path)
    context = AgentContext(system_prompt="Shared identity")
    context.set_channel_style(style)
    agent, llm, _store = agent_for(root, monkeypatch, context=context)

    def system(index: int) -> str:
        return llm.requests[index][0][0]["content"]

    reply(agent, "first")
    assert "Root contract v1" in system(0) and "<available-skills>" in system(0)
    assert system(0).endswith("</available-skills>\n\n" + style)
    (root / "AGENTS.md").write_text("Root contract v2", encoding="utf-8")
    reply(agent, "second")
    assert system(1) == system(0)
    agent.refresh_session_guidance()
    reply(agent, "third")
    assert "Root contract v2" in system(2) and system(2).endswith("</available-skills>\n\n" + style)
    agent.reset_conversation()
    reply(agent, "fourth")
    assert system(3) == system(2)


def test_guidance_survives_cold_restore_and_workspace_a_b_a(tmp_path, monkeypatch):
    a, b = project(tmp_path, "a"), project(tmp_path, "b")
    (b / "AGENTS.md").write_text("Project B only", encoding="utf-8")
    agent, llm, _store = agent_for(a, monkeypatch)
    agent.context.set_session(str(tmp_path / "a.json"))
    reply(agent, "first")
    first = copy.deepcopy(llm.requests[0])
    agent.context.save()
    (a / "AGENTS.md").write_text("A changed on disk", encoding="utf-8")
    restored = AgentContext(system_prompt="Shared identity")
    restored.set_session(str(tmp_path / "a.json"))
    assert restored.load(readonly=True)
    other, other_llm, _ = agent_for(a, monkeypatch, context=restored)
    reply(other, "continued")
    assert other_llm.requests[0][0][:len(first[0])] == first[0]
    assert other_llm.requests[0][1] == first[1]
    parked = other.context
    other.context = AgentContext(system_prompt="Shared identity")
    other._sandbox.workdir = str(b)
    reply(other, "B")
    assert "Project B only" in other_llm.requests[-1][0][0]["content"]
    other.context = parked
    other._sandbox.workdir = str(a)
    reply(other, "back to A")
    assert "Project B only" not in other_llm.requests[-1][0][0]["content"]
    assert "A changed on disk" not in other_llm.requests[-1][0][0]["content"]


def test_applied_guidance_survives_later_save_cold_restore_and_reply_branch(tmp_path, monkeypatch):
    from agent.runtime.conversation_branches import ConversationBranches
    from agent.runtime.message_source import message_source_ref
    from agent.runtime.session_store import SessionStore

    root = project(tmp_path)
    agent, llm, skills = agent_for(root, monkeypatch)
    path = tmp_path / "refreshed.json"
    agent.context.set_session(str(path))
    reply(agent, "first")
    agent.context.save()
    (root / "AGENTS.md").write_text("Root contract v2", encoding="utf-8")
    skills.create("applied-skill", "---\nname: applied-skill\ndescription: Applied guidance\n---\nInstructions")
    output, error = execute_guidance_command(agent, ["refresh", "--now"])
    assert not error and "Applied saved guidance" in output
    reply(agent, "after refresh")
    agent.context.save()
    applied_request = copy.deepcopy(llm.requests[-1])
    applied_snapshot = copy.deepcopy(agent.context.guidance_snapshot)
    assert "Root contract v2" in applied_request[0][0]["content"]
    assert "applied-skill" in applied_request[0][0]["content"]

    # Later disk changes stay pending even after a cold restore.
    (root / "AGENTS.md").write_text("Root contract v3 pending", encoding="utf-8")
    saved = SessionStore(path)
    before = {file: file.read_bytes() for file in saved.related_paths() if file.is_file()}
    restored = AgentContext(system_prompt="Shared identity")
    restored.set_session(str(path))
    assert restored.load(readonly=True)
    assert restored.guidance_snapshot == applied_snapshot
    assert {file: file.read_bytes() for file in before} == before
    other, other_llm, _ = agent_for(root, monkeypatch, context=restored)
    reply(other, "continue after restart")
    assert other_llm.requests[0][0][:len(applied_request[0])] == applied_request[0]
    assert other_llm.requests[0][1] == applied_request[1]
    assert other.guidance_status()["pending"]["project"]

    source = saved.load(readonly=True)
    branches = ConversationBranches(path)
    state = branches.state()
    reference = message_source_ref(source["messages"][-1], len(source["messages"]) - 1)
    ticket = branches.prepare_retry(reference, branch_id=state["branch_id"], expected_revision=state["revision"])
    staged = other.context.stage_session(str(path), branch_id=ticket["candidate_branch_id"])
    assert staged.guidance_snapshot == applied_snapshot


def test_response_versions_inherit_guidance_and_stage_without_mutating_source(tmp_path, monkeypatch):
    from agent.runtime.conversation_branches import ConversationBranches
    from agent.runtime.message_source import message_source_ref
    from agent.runtime.session_store import SessionStore

    root = project(tmp_path)
    agent, _llm, _store = agent_for(root, monkeypatch)
    path = tmp_path / "conversation.json"
    agent.context.set_session(str(path))
    # A replayable image exercises persisted multimodal user-message shapes.
    from PIL import Image
    import base64
    from io import BytesIO
    image = BytesIO()
    Image.new("RGB", (2, 2), "white").save(image, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(image.getvalue()).decode()
    asyncio.run(agent.reply(Msg(content=[ContentBlock.text("describe"), ContentBlock.image_url(data_url)])))
    agent.context.save()
    source = SessionStore(path).load(readonly=True)
    source_bytes = SessionStore(path).header_path.read_bytes()
    branches = ConversationBranches(path)
    state = branches.state()
    reference = message_source_ref(source["messages"][-1], len(source["messages"]) - 1)
    candidate = branches.prepare_retry(reference, branch_id=state["branch_id"], expected_revision=state["revision"])
    assert candidate["seed"]["guidance_snapshot"] == source["guidance_snapshot"]
    staged = agent.context.stage_session(str(path), branch_id=candidate["candidate_branch_id"])
    assert staged.guidance_snapshot == agent.context.guidance_snapshot
    assert staged.guidance_snapshot is not agent.context.guidance_snapshot
    staged.guidance_snapshot["names"].append("candidate-only")
    assert "candidate-only" not in agent.context.guidance_snapshot["names"]
    assert SessionStore(path).header_path.read_bytes() == source_bytes
    assert agent.context.system_prompt == "Shared identity"
    assert json.loads(source_bytes)["system_prompt"] == "Shared identity"


@pytest.mark.parametrize("mode", ["minimal_mode", "local_mode"])
def test_guidance_commands_cannot_inject_isolated_modes(tmp_path, monkeypatch, mode):
    root = project(tmp_path)
    agent, _llm, _store = agent_for(root, monkeypatch)
    setattr(agent, mode, True)
    agent.context.set_stable_system_suffix("")
    agent.refresh_session_guidance()
    assert agent.context.effective_system_prompt == "Shared identity"
    assert agent.context.guidance_snapshot == {}


def test_shared_commands_reject_busy_application_before_saving(tmp_path, monkeypatch):
    root = project(tmp_path)
    agent, _llm, store = agent_for(root, monkeypatch)
    before_messages = copy.deepcopy(agent.context.messages)
    output, error = execute_skill_command(store, ["create", "blocked", "description", "--now"], agent=agent, busy=True)
    assert error and not output
    assert not (store.root / "user" / "blocked").exists()
    assert agent.context.messages == before_messages
    output, error = execute_guidance_command(agent, ["refresh", "--now"], busy=True)
    assert error and not output
    output, error = execute_skill_command(store, ["create", "saved", "description"], agent=agent)
    assert not error and "new conversation" in output
    assert agent.guidance_status()["pending"]["skills"]
    output, error = execute_skill_command(store, ["create", "applied", "description", "--now"], agent=agent)
    assert not error and "Applied saved guidance" in output
    assert not agent.guidance_status()["pending"]["skills"]


def test_main_agent_discovers_regional_guidance_at_tool_boundary(tmp_path, monkeypatch):
    root = project(tmp_path)
    area = root / "src"
    area.mkdir()
    (area / "AGENTS.md").write_text("Regional contract", encoding="utf-8")
    agent, _llm, _ = agent_for(root, monkeypatch)

    class ToolLLM(RecordingLLM):
        async def chat_stream(self, messages, tools, **kwargs):
            self.requests.append(copy.deepcopy((messages, tools)))
            if len(self.requests) == 1:
                yield {"type": "tool_calls", "calls": [{"id": "read-1", "name": "read_file",
                        "arguments": '{"path":"src/file.py"}'}], "content": "", "reasoning_content": "", "usage": None}
            else:
                yield {"type": "done", "content": "done", "usage": None}

    llm = ToolLLM()
    agent.llm = llm
    agent.tools.register(ToolDef("read_file", "Read fixture", {"type": "object", "properties": {"path": {"type": "string"}}}, lambda path: "file content"))
    reply(agent, "read the regional file")
    first, second = llm.requests[0][0], llm.requests[1][0]
    assert second[:len(first)] == first
    assert "Regional contract" not in first[0]["content"]
    assert "Regional contract" in str(second[len(first):])
    assert "Regional contract" not in str(agent.context.messages)


@pytest.mark.parametrize("relative,absolute", [
    (".github/workflows/Build.yml", False),
    ("Package/API/Handler.py", False),
    ("Package/API/Handler.py", True),
])
def test_scoped_rules_use_project_relative_spelling_in_a_turn(tmp_path, monkeypatch, relative, absolute):
    root = project(tmp_path)
    area = root / "App"
    target = area / relative
    target.parent.mkdir(parents=True)
    target.write_text("fixture", encoding="utf-8")
    rules = root / ".astra" / "rules"
    rules.mkdir(parents=True)
    (rules / "match.md").write_text(
        f"---\npaths: [App/{relative}]\n---\nMatched project rule.", encoding="utf-8",
    )
    (rules / "other.md").write_text(
        f"---\npaths: [{relative.lower().lstrip('.')}]\n---\nUnrelated rule.", encoding="utf-8",
    )
    agent, _, _ = agent_for(area, monkeypatch)

    class Reader(RecordingLLM):
        async def chat_stream(self, messages, tools, **kwargs):
            self.requests.append(copy.deepcopy((messages, tools)))
            if len(self.requests) == 1:
                yield {"type": "tool_calls", "calls": [{"id": "read", "name": "read_file",
                       "arguments": json.dumps({"path": str(target) if absolute else "./" + relative})}],
                       "content": "", "usage": None}
            else:
                yield {"type": "done", "content": "done", "usage": None}

    llm = Reader()
    agent.llm = llm
    agent.tools.register(ToolDef("read_file", "Read fixture",
                                  {"type": "object", "properties": {"path": {"type": "string"}}},
                                  lambda path: (area / path).read_text(encoding="utf-8")))
    reply(agent, "read the file")
    first, second = (request[0] for request in llm.requests)
    assert second[:len(first)] == first
    assert str(second[len(first):]).count("Matched project rule.") == 1
    assert "Unrelated rule." not in str(second)
    assert "Matched project rule." not in str(agent.context.messages)


def test_worker_uses_shared_loader_and_restores_frozen_project_guidance(tmp_path, monkeypatch):
    from test_delegate_conversation_resume import Harness, RecordingLLM as WorkerLLM, _load_closed

    root = project(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "trusted")
    area = root / "src"
    area.mkdir()
    (area / "AGENTS.md").write_text("Worker regional contract", encoding="utf-8")

    async def scenario():
        llm = WorkerLLM([
            {"content": "", "tool_calls": [{"id": "read-1", "name": "read_file", "arguments": '{"path":"src/file.py"}'}]},
            {"content": "Report", "tool_calls": []},
        ])
        harness = Harness(root, monkeypatch, llm)
        harness.registry.register(ToolDef("read_file", "Read fixture", {"type": "object", "properties": {"path": {"type": "string"}}}, lambda path: "file content", risk="read"))
        team, spawned = await harness.spawn(keep_alive=True)
        agent_id = spawned["agent"]["id"]
        idle = await harness.idle(agent_id, calls=2)
        assert "Root contract v1" in llm.requests[0][0]["content"]
        assert "Worker regional contract" in str(llm.requests[1])
        assert llm.requests[1][:len(llm.requests[0])] == llm.requests[0]
        await harness.cancel(spawned["process"]["process_id"])
        saved = _load_closed(idle["conv_path"])
        assert any(item["body"] == "Root contract v1" for item in saved["state"]["project_guidance"]["records"])
        # The projection's state is saved; it holds no snapshot, since no runtime notice
        # (once the turn budget) is projected into a worker's requests any more.
        assert saved["state"]["runtime_context_projection"].get("snapshots", []) == []
        (root / "AGENTS.md").write_text("Different root after restart", encoding="utf-8")
        restarted = await harness.call("team_restart", team_id=team["id"], agent="worker")
        try:
            await harness.idle(agent_id, calls=3)
            assert "Root contract v1" in llm.requests[2][0]["content"]
            assert "Different root after restart" not in llm.requests[2][0]["content"]
            assert "Worker regional contract" in str(llm.requests[2])
        finally:
            await harness.cancel(restarted["process"]["process_id"])

    asyncio.run(scenario())


def test_worker_applies_a_scoped_rule_once_across_relative_absolute_and_resumed_reads(tmp_path, monkeypatch):
    from test_delegate_conversation_resume import Harness, RecordingLLM as WorkerLLM

    root = project(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "trusted")
    area = root / ".github"
    area.mkdir()
    target = area / "Build.yml"
    target.write_text("fixture", encoding="utf-8")
    rules = root / ".astra" / "rules"
    rules.mkdir(parents=True)
    source = rules / "first.md"
    source.write_text("---\npaths: [.github/Build.yml]\n---\nWorker scoped contract", encoding="utf-8")
    (rules / "second.md").write_text("---\npaths: [.github/build.yml]\n---\nOther contract", encoding="utf-8")

    def read(i, name):
        return {"content": "", "tool_calls": [{"id": f"read-{i}", "name": "read_file",
                                                "arguments": json.dumps({"path": name})}]}

    async def scenario():
        done = {"content": "Report", "tool_calls": []}
        llm = WorkerLLM([read(1, str(target)), read(2, ".github/Build.yml"), done, read(3, str(target)), done])
        harness = Harness(root, monkeypatch, llm)
        harness.registry.register(ToolDef("read_file", "Read fixture",
                                          {"type": "object", "properties": {"path": {"type": "string"}}},
                                          lambda path: (root / path).read_text(encoding="utf-8"), risk="read"))
        team, spawned = await harness.spawn(keep_alive=True)
        agent_id = spawned["agent"]["id"]
        try:
            await harness.idle(agent_id, calls=3)
            first, second, third = llm.requests
            assert "Worker scoped contract" not in str(first)
            assert second[:len(first)] == first
            assert str(second[len(first):]).count("Worker scoped contract") == 1
            assert str(third).count("Worker scoped contract") == 1
            assert "Other contract" not in str(third)
        finally:
            await harness.cancel(spawned["process"]["process_id"])
        source.write_text("---\npaths: [.github/Build.yml]\n---\nChanged after restart", encoding="utf-8")
        restarted = await harness.call("team_restart", team_id=team["id"], agent="worker")
        try:
            await harness.idle(agent_id, calls=5)
            assert str(llm.requests[-1]).count("Worker scoped contract") == 1
            assert "Changed after restart" not in str(llm.requests[-1])
        finally:
            await harness.cancel(restarted["process"]["process_id"])

    asyncio.run(scenario())


def test_worker_scoped_rule_only_follows_trusted_local_paths(tmp_path):
    root = project(tmp_path)
    (root / "vendor" / ".git").mkdir(parents=True)
    rules = root / ".agents" / "rules"
    rules.mkdir(parents=True)
    (rules / "local.md").write_text("---\npaths: [*.py]\n---\nLocal scoped rule", encoding="utf-8")
    guidance = ProjectInstructions(root, trusted=True)
    for path in ("vendor/dependency.py", "../elsewhere.py", "dist/asset.py", "https://example.invalid/read.py"):
        assert not guidance.discover_tool_call({"path": path})
    assert not guidance.discover_tool_call("{malformed")
    assert "Local scoped rule" in guidance.discover_tool_call({"path": "code.py"})
    assert not guidance.discover_tool_call({"path": "other.py"})
    untrusted = ProjectInstructions(root, trusted=False, snapshot=guidance.snapshot())
    assert not untrusted.discover_tool_call({"path": "code.py"})


@pytest.mark.parametrize("trusted", [True, False])
@pytest.mark.parametrize("ending", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_worker_patch_discovers_guidance_only_for_successful_file_tools(tmp_path, monkeypatch, trusted, ending):
    from agent.runtime.tools.files import register_file_tools
    from test_delegate_conversation_resume import Harness, RecordingLLM as WorkerLLM

    root = project(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setenv("ASTRA_PROJECT_TRUST", "trusted" if trusted else "")
    area = root / ".github"
    area.mkdir()
    (area / "AGENTS.md").write_text("Regional instructions", encoding="utf-8")
    (area / "Old.py").write_bytes(b"before" + ending)
    (area / "Retired.py").write_bytes(b"retired" + ending)
    rules = root / ".agents" / "rules"
    rules.mkdir(parents=True)
    for i, stem in enumerate(("Build", "Old", "Retired", "build")):
        (rules / f"rule-{i}.md").write_text(
            f"---\npaths: [.github/{stem}.py]\n---\nRule for {stem}", encoding="utf-8",
        )
    patch = ("*** Begin Patch\n*** Add File: .github/Build.py\n+app\n"
             "*** Update File: .github/Old.py\n@@\n-before\n+after\n"
             "*** Delete File: .github/Retired.py\n*** End Patch")
    missing = "*** Begin Patch\n*** Delete File: .github/Build.py\n*** End Patch"

    def call(identity, tool, **args):
        return {"content": "", "tool_calls": [{"id": identity, "name": tool, "arguments": json.dumps(args)}]}

    async def scenario():
        llm = WorkerLLM([
            call("other", "git_status", patch=patch),
            call("missing", "read_file", path=".github/Build.py"),
            call("refused", "apply_patch", patch=missing),
            call("done", "apply_patch", patch=patch),
            call("reread", "read_file", path=".github/Build.py"),
            {"content": "Report", "tool_calls": []},
        ])
        registry = ToolRegistry()
        register_file_tools(registry, str(root))
        registry.register(ToolDef("git_status", "A different tool with a patch field",
                                  {"type": "object", "properties": {"patch": {"type": "string"}}},
                                  lambda patch: "unrelated", risk="read"))
        harness = Harness(root, monkeypatch, llm, registry=registry)
        _, spawned = await harness.spawn(keep_alive=True, mode="worker")
        try:
            await harness.idle(spawned["agent"]["id"], calls=6)
            assert (area / "Build.py").read_bytes() == b"app\n"
            assert (area / "Old.py").read_bytes() == b"after" + ending
            assert not (area / "Retired.py").exists()
            messages = llm.requests[-1]
            results = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
            assert "unrelated" in results["other"] and "patch_precondition_failed" in results["refused"]
            for marker in ("Regional instructions", "Rule for Build", "Rule for Old", "Rule for Retired"):
                assert results["done"].count(marker) == int(trusted)
                assert str(messages).count(marker) == int(trusted)
            assert "Rule for build" not in str(messages)
            for earlier, later in zip(llm.requests, llm.requests[1:]):
                assert later[:len(earlier)] == earlier
        finally:
            await harness.cancel(spawned["process"]["process_id"])

    asyncio.run(scenario())


def test_main_agent_patch_uses_the_file_tools_path_spelling(tmp_path, monkeypatch):
    from agent.runtime.tools.files import register_file_tools

    root = project(tmp_path)
    area = root / ".github"
    area.mkdir()
    (area / "AGENTS.md").write_text("Regional instructions", encoding="utf-8")
    rules = root / ".agents" / "rules"
    rules.mkdir(parents=True)
    (rules / "build.md").write_text("---\npaths: [.github/Build.py]\n---\nBuild instructions", encoding="utf-8")
    agent, llm, _ = agent_for(root, monkeypatch)
    register_file_tools(agent.tools, str(root))
    agent.tools.yolo = True

    async def patch_then_reply(messages, tools, **kwargs):
        llm.requests.append(copy.deepcopy((messages, tools)))
        if len(llm.requests) == 1:
            patch = "*** Begin Patch\n*** Add File: .github\\Build.py\n+app\n*** End Patch"
            yield {"type": "tool_calls", "calls": [{"id": "patch", "name": "apply_patch",
                   "arguments": json.dumps({"patch": patch})}], "content": "", "usage": None}
        else:
            yield {"type": "done", "content": "done", "usage": None}

    monkeypatch.setattr(llm, "chat_stream", patch_then_reply)
    reply(agent, "create the fixture")
    assert (area / "Build.py").read_bytes() == b"app\n"
    first, second = (request[0] for request in llm.requests)
    assert second[:len(first)] == first
    for marker in ("Regional instructions", "Build instructions"):
        assert str(second[len(first):]).count(marker) == 1
        assert marker not in str(agent.context.messages)
