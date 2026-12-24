"""Phase 1 approval boundaries through registered tools and inert local fixtures."""
import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest

from agent.channels.approval_display import visible_approval_text
from agent.channels.approvals import _chat_offer
from agent.runtime.approval_inbox import safe_approval_request
from agent.runtime.auto_authorization import AutoDenials, host_decision
from agent.runtime.auto_review import build_input
from agent.runtime.file_checkpoints import FileCheckpointStore
from agent.runtime.mcp import MCPManager
from agent.runtime.protected_files import installation_paths
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.files import FilesystemPolicy, register_file_tools
from agent.runtime.tools.grants import request_keys
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.unicode_guard import find_hidden_unicode
from test_script_ui_approval import RecordingHost


def call(registry, tool, **args):
    return asyncio.run(registry.execute(tool, args))


def files(workspace, *, decision="once", policy=None):
    registry = ToolRegistry()
    registry.yolo = True
    register_file_tools(registry, str(workspace), policy=policy)
    cards = []

    async def answer(card):
        cards.append(card)
        return decision(card) if callable(decision) else decision

    registry.set_approval_handler(answer)
    return registry, cards


@pytest.mark.parametrize("text,expected,display", json.loads(
    (Path(__file__).parent / "fixtures/approval-unicode.json").read_text()))
def test_unicode_contract(text, expected, display):
    assert [[h.codepoint, h.offset, h.count] for h in find_hidden_unicode(text)] == expected
    assert visible_approval_text(text) == display


def test_bom_exemption_belongs_to_file_encoding():
    text = "\ufeffa\ufeff"
    assert [(h.offset, h.count) for h in find_hidden_unicode(text, file_bom=True)] == [(2, 1)]
    assert [(h.offset, h.count) for h in find_hidden_unicode(text)] == [(0, 2)]


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
@pytest.mark.parametrize("origin", ["", "delegate:worker"])
@pytest.mark.parametrize("tool,field", [("execute_python", "code"), ("execute_shell", "command"), ("bash", "command")])
def test_raw_code_requires_a_fresh_human_for_each_dispatch(tmp_path, tier, origin, tool, field):
    registry = ToolRegistry()
    host = RecordingHost(tmp_path)
    register_code_tools(registry, host)
    registry.approval_tier = tier
    cards = []
    answers = iter(["deny", "once", "session"])
    raw = ("# " if field == "code" else "pytest -q # ") + "a" * 1800 + "\u202e"
    args = {field: raw}
    async def answer(card):
        cards.append(card)
        registry.approval_tier = "yolo"
        return next(answers)
    registry.set_approval_handler(answer)
    def run():
        return asyncio.run(registry.execute(tool, args, call_id="same", execution_origin=origin))
    assert run()["code"] == "approval_denied"
    registry.grants.remember("session", request_keys(tool, cards[0]))
    assert not run()["error"]
    assert run()["code"] == "approval_denied"
    assert [cmd for _, cmd in host.dispatched] == [raw]
    assert len(cards) == 3 and len({c["request_id"] for c in cards}) == 3
    assert not registry.approved_permission_scopes
    for card in cards:
        assert card["choices"] == ["once", "deny"] and card["yolo_bypass_allowed"] is False
        assert card["human_only"] is True
        assert f"偏移 {len(raw)-1}" in card["guard_summary"]


def test_combined_ui_and_unicode_stays_one_private_card(tmp_path):
    registry = ToolRegistry()
    host = RecordingHost(tmp_path)
    register_code_tools(registry, host)
    registry.yolo = True
    args = {"code": "import pyautogui\npyautogui.press('a') # fixture-password\u202e"}
    cards = []
    async def answer(card):
        cards.append(card)
        return "once"
    registry.set_approval_handler(answer)
    assert not call(registry, "execute_python", **args)["error"]
    [card] = cards
    assert card["kind"] == "script_ui_control"
    assert "焦点" in card["guard_summary"] and "U+202E" in card["guard_summary"]
    for no_card in [False, True]:
        review = build_input(card, None, arguments=args, state_dir=tmp_path, latest_user_message=args["code"])
        assert review.payload == {} and review.skip_reason == "human_only"
        assert host_decision(review, card, bypass_forbidden=False, scope=None,
                             denials=AutoDenials() if no_card else None).action == "card"
    assert "fixture-password" not in json.dumps(safe_approval_request(card))
    assert len(host.dispatched) == 1


@pytest.mark.parametrize("name", [
    "nested/AgEnTs.Md", "AGENTS.override.md", ".agents/rules/x.md", ".astra/rules/a/b.md",
    ".astra/hooks.json", ".astra/mcp.json", "deep/CLAUDE.local.md", "CLAUDE.md", "GEMINI.md",
    ".cursorrules", ".windsurfrules", ".cursor/rules/deep/x.mdc", ".github/copilot-instructions.md",
    ".claude/settings.json", ".claude/settings.local.json",
])
def test_protected_names_need_consent_even_in_yolo(tmp_path, name):
    registry, cards = files(tmp_path, decision="deny")
    assert call(registry, "write_file", path=name, content="hello")["code"] == "approval_denied"
    assert len(cards) == 1 and str((tmp_path / name).resolve()) in cards[0]["guard_summary"]
    assert not (tmp_path / name).exists()


def test_loader_paths_logical_physical_and_component_normalization(tmp_path, monkeypatch):
    space = tmp_path / "work"
    space.mkdir()
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(space / "café.pref"))
    monkeypatch.setenv("ASTRA_APPROVAL_DB", str(space / "review-store"))
    monkeypatch.setenv("ASTRA_ENV_FILE", str(space / "loaded-env"))
    monkeypatch.setenv("AGENT_MCP_CONFIG", str(space / "env-mcp"))
    monkeypatch.setenv("AGENT_FILESYSTEM_CONFIG", "relative-policy")
    policy = FilesystemPolicy.load(str(space))
    registry, cards = files(space, decision="deny", policy=policy)
    asyncio.run(MCPManager(space / "explicit-mcp").load(registry))
    # Relative config paths belong to the workspace selected by the loader.
    assert policy.for_workspace(tmp_path).config_path == space / "relative-policy"
    (space / "physical.md").touch()
    (space / "AGENTS.md").symlink_to(space / "physical.md")
    (space / "alias").symlink_to(space / ".astra/hooks.json")
    for path in ["cafe\u0301.PREF", "review-store", "loaded-env", "env-mcp", "explicit-mcp",
                 "relative-policy", "alias", "AGENTS.md", str(tmp_path / "state/filesystem.json")]:
        result = call(registry, "write_file", path=path, content="fixture",
                      overwrite=True, expected_sha256=hashlib.sha256(b"").hexdigest())
        assert result["code"] == "approval_denied", path
    nested = space / "nested" / "kid"
    nested.mkdir(parents=True)
    (space / "jump").symlink_to(nested, target_is_directory=True)
    (space / "nested" / "config").symlink_to(space / ".astra/hooks.json")
    assert call(registry, "write_file", path="jump/../config", content="fixture")["code"] == "approval_denied"
    assert cards[-1]["targets"] == [str(space / ".astra/hooks.json")]
    monkeypatch.delenv("ASTRA_ENV_FILE")
    from agent.cli.model_preferences import PROJECT_ROOT
    assert PROJECT_ROOT / ".env" in installation_paths()
    explicit, _ = files(space, decision="deny", policy=FilesystemPolicy.load(str(space), "explicit-policy"))
    assert call(explicit, "write_file", path="explicit-policy", content="{}")["code"] == "approval_denied"


def test_parent_after_directory_link_checks_and_writes_the_same_physical_target(tmp_path):
    work = tmp_path / "workspace"
    inside = work / "nested" / "kid"
    outside = tmp_path / "elsewhere" / "kid"
    inside.mkdir(parents=True)
    outside.mkdir(parents=True)
    (work / "inside").symlink_to(inside, target_is_directory=True)
    (work / "outside").symlink_to(outside, target_is_directory=True)
    registry, cards = files(work)
    assert not call(registry, "write_file", path="inside/../AGENTS.md", content="approved")["error"]
    assert cards[-1]["targets"] == [str(inside.parent / "AGENTS.md")]
    assert (inside.parent / "AGENTS.md").read_bytes() == b"approved"
    assert not (work / "AGENTS.md").exists()
    policy = FilesystemPolicy(work)
    request = policy.permission_request("outside/../data", write=True, operation="write_file")
    assert request and request["target"] == str(outside.parent / "data")
    with pytest.raises(ValueError, match="outside allowed"):
        policy.resolve("outside/../data", write=True)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("tool,args,expected", [
    ("write_file", {"content": "text\u2060"}, "text\u2060"),
    ("edit_file", {"old": "one alpha", "new": "one beta"}, "one beta\nlast\u2060"),
    ("str_replace_editor", {"command": "create", "file_text": "text\u2060"}, "text\u2060"),
    ("str_replace_editor", {"command": "str_replace", "old_str": "alpha", "new_str": "beta"}, "one beta\nlast\u2060"),
    ("str_replace_editor", {"command": "insert", "insert_line": 1, "new_str": "two"}, "one alpha\ntwo\nlast\u2060"),
])
def test_editors_check_final_utf8_not_only_supplied_fragment(tmp_path, tool, args, expected, newline):
    dest = tmp_path / "AGENTS.md"
    if tool == "edit_file" or args.get("command") in ("str_replace", "insert"):
        dest.write_bytes(f"one alpha{newline}last\u2060".encode("utf-8"))
        expected = expected.replace("\n", newline)
    registry, cards = files(tmp_path)
    assert not call(registry, tool, path=dest.name, **args)["error"]
    [card] = cards
    assert f"偏移 {expected.index(chr(0x2060))}" in card["guard_summary"]
    assert dest.read_bytes() == expected.encode("utf-8")


def mixed_patch():
    return ("*** Begin Patch\n*** Add File: .agents/rules/r.md\n+rule\u200b\n*** Delete File: old.txt\n"
            "*** Update File: link.txt\n@@\n-old\n+new\n*** End Patch")


@pytest.mark.parametrize("answer", ["deny", "once"])
def test_mixed_patch_is_one_atomic_grant_for_exact_targets(tmp_path, answer):
    space = tmp_path / "project"
    space.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("old")
    (space / "link.txt").symlink_to(outside)
    (space / "old.txt").write_text("old")
    registry, cards = files(space, decision=answer)
    roots = registry.filesystem_policy.roots.copy()
    r = call(registry, "apply_patch", patch=mixed_patch())
    assert bool(r["error"]) is (answer == "deny")
    [card] = cards
    assert len(card["targets"]) == 3 and card["outside_workspace"]
    for name in ["add", "delete", "update", str(outside), "old.txt", "U+200B"]:
        assert name in card["guard_summary"]
    assert outside.read_text() == ("new" if answer == "once" else "old")
    assert (space / "old.txt").exists() == (answer == "deny")
    assert (space / ".agents/rules/r.md").exists() == (answer == "once")
    assert registry.filesystem_policy.roots == roots
    with pytest.raises(ValueError):
        registry.filesystem_policy.resolve(str(outside), write=True)


@pytest.mark.parametrize("race", ["source", "parent", "alias"])
def test_edit_while_waiting_stops_whole_batch(tmp_path, race):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "old").write_bytes(b"before")
    (tmp_path / "link").symlink_to(folder / "old")
    def answer(_card):
        if race == "source":
            (folder / "old").write_bytes(b"human")
        elif race == "parent":
            folder.rename(tmp_path / "original")
            folder.mkdir()
            (folder / "old").write_bytes(b"before")
        else:
            (tmp_path / "link").unlink()
            (tmp_path / "link").symlink_to(folder / "old")
        return "once"
    registry, cards = files(tmp_path, decision=answer)
    result = call(registry, "apply_patch", patch=(
        "*** Begin Patch\n*** Add File: AGENTS.md\n+never\n*** Delete File: link\n*** End Patch"))
    assert result["error"] and len(cards) == 1
    assert not (tmp_path / "AGENTS.md").exists()
    assert (folder / "old").read_text() == ("human" if race == "source" else "before")


def test_view_dry_run_and_ordinary_write_keep_existing_rules(tmp_path):
    registry, cards = files(tmp_path)
    (tmp_path / "AGENTS.md").write_text("old")
    assert not call(registry, "apply_patch", patch="*** Begin Patch\n*** Update File: AGENTS.md\n@@\n-old\n+new\n*** End Patch",
                    dry_run=True)["error"]
    assert "old" in call(registry, "str_replace_editor", path="AGENTS.md", command="view")["output"]
    assert not call(registry, "write_file", path="regular.txt", content="\u2060")["error"]
    assert call(registry, "apply_patch", patch="*** Begin Patch\n*** Update File: AGENTS.md\n@@\n-no match\n+x\n*** End Patch")["code"] == "patch_precondition_failed"
    assert (tmp_path / "AGENTS.md").read_text() == "old" and not cards


def test_chunk_approval_freezes_version_and_full_content(tmp_path):
    registry, cards = files(tmp_path)
    target = tmp_path / "AGENTS.md"
    write_id = json.loads(call(registry, "begin_file_write", path=target.name)["output"])["write_id"]
    for seq, text in enumerate(["👩🏽", "\u200d💻", "ok\u200b"]):
        assert not call(registry, "write_file_chunk", write_id=write_id, sequence=seq, content=text)["error"]
    assert not cards and not target.exists()
    async def append_while_waiting(card):
        cards.append(card)
        result = await registry.execute("write_file_chunk", {"write_id": write_id, "sequence": 3, "content": ""})
        assert not result["error"]
        return "once"
    registry.set_approval_handler(append_while_waiting)
    assert call(registry, "commit_file_write", write_id=write_id)["error"]
    assert not target.exists()
    async def refuse(card):
        cards.append(card)
        return "deny"
    registry.set_approval_handler(refuse)
    assert call(registry, "commit_file_write", write_id=write_id)["code"] == "approval_denied"
    assert not target.exists()
    async def allow(card):
        cards.append(card)
        return "once"
    registry.set_approval_handler(allow)
    assert not call(registry, "commit_file_write", write_id=write_id)["error"]
    assert call(registry, "commit_file_write", write_id=write_id)["code"] == "unknown_write_id"
    assert len(cards) == 3
    for card in cards:
        s = card["guard_summary"]
        assert write_id in s and "U+200B" in s and "U+200D" not in s and hashlib.sha256(target.read_bytes()).hexdigest() in s


def test_checkpoint_restore_validates_manifest_and_every_file_before_writing(tmp_path):
    a, b = tmp_path / "AGENTS.md", tmp_path / "ordinary"
    a.write_text("old\u2060")
    store = FileCheckpointStore(tmp_path)
    capture = store.capture([a, b], operation="fixture")
    a.write_text("new")
    b.write_text("created")
    checkpoint = store.finalize(capture)
    def modify(_card):
        b.write_text("user edit")
        return "once"
    registry, cards = files(tmp_path, decision=modify)
    assert call(registry, "checkpoint_restore", checkpoint_id=checkpoint)["error"]
    assert a.read_text() == "new" and b.read_text() == "user edit"
    b.write_text("created")
    async def allow(card):
        cards.append(card)
        return "once"
    registry.set_approval_handler(allow)
    assert not call(registry, "checkpoint_restore", checkpoint_id=checkpoint)["error"]
    assert a.read_text() == "old\u2060" and not b.exists()
    assert len(cards) == 2 and all("U+2060" in c["guard_summary"] and "delete ordinary" in c["guard_summary"] for c in cards)


def test_sensitive_payload_stays_out_of_channel_shadow_and_inbox(tmp_path, monkeypatch):
    secret = "not-for-the-reviewer-123"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "active.pref"))
    registry, cards = files(tmp_path, decision="deny")
    args = {"path": "active.pref", "content": "x" * 2000 + secret + "\u202e", "reason": secret}
    assert call(registry, "write_file", **args)["code"] == "approval_denied"
    [card] = cards
    assert secret not in json.dumps(card)
    safe = safe_approval_request(card)
    assert safe["guard_summary"] == card["guard_summary"] and safe["human_only"] is True
    prompt, allowed = _chat_offer(safe, 60, private=True, limit=1000)
    assert allowed and "U+202E" in prompt and "共 1 处" in prompt and secret not in prompt
    prompt, allowed = _chat_offer(safe, 60, private=True, limit=60)
    assert not allowed and "同意" not in prompt
    evidence = build_input(card, None, arguments=args, state_dir=tmp_path)
    assert evidence.payload == {} and secret not in repr(evidence.payload)


def test_concurrent_cards_and_cancellation_do_not_share_permission(tmp_path):
    async def scenario():
        registry, _ = files(tmp_path)
        target = tmp_path / "AGENTS.md"
        queue = asyncio.Queue()
        async def answer(card):
            decision = asyncio.get_running_loop().create_future()
            await queue.put((card, decision))
            return await decision
        registry.set_approval_handler(answer)
        def submit():
            return asyncio.create_task(registry.execute("write_file", {"path": target.name, "content": "x"}, call_id="reused"))
        first, second = submit(), submit()
        a, pending = await queue.get()
        b, other = await queue.get()
        assert a["request_id"] != b["request_id"]
        pending.set_result("once")
        done, waiting = await asyncio.wait([first, second], return_when=asyncio.FIRST_COMPLETED)
        assert not next(iter(done)).result()["error"] and len(waiting) == 1
        other.set_result("once")
        assert (await waiting.pop())["error"]
        target.unlink()
        cancelled = submit()
        await queue.get()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not target.exists()
        registry.set_approval_handler(None)
        assert (await submit())["code"] == "approval_required"
        registry.policy.deny("write_file")
        assert (await submit())["error_type"] == "policy_denied"
    asyncio.run(scenario())


def test_bound_docker_backend_scans_raw_text_without_host_permissions(tmp_path):
    from agent.sandbox.docker import DockerSandbox

    class RecordingDocker(DockerSandbox):
        async def execute_shell_stream(self, command, environment, on_output):
            dispatched.append(command)
            return {"output": "fixture", "error": "", "exit_code": 0}

    dispatched = []
    registry = ToolRegistry()
    register_code_tools(registry, RecordingDocker(workdir=str(tmp_path)))
    assert not call(registry, "execute_shell", command="echo 👩🏽‍💻")["error"]
    assert call(registry, "execute_shell", command="echo a\u200b")["code"] == "approval_required"
    assert dispatched == ["echo 👩🏽‍💻"]


def test_deferred_minimal_editor_and_rebound_worker_use_real_target_registry(tmp_path, monkeypatch):
    from agent.runtime.tools.delegate import _create_worker_worktree_registry
    from test_tool_disclosure import ScriptedLLM, agent_with, calls, reply

    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "deferred")
    monkeypatch.setenv("AGENT_TOOL_EXPOSE", "str_replace_editor")
    main, cards = files(tmp_path, decision="deny")
    llm = ScriptedLLM([
        calls(("search", "tool_search", {"names": ["str_replace_editor"]})),
        calls(("edit", "call_tool", {"name": "str_replace_editor", "arguments": {
            "command": "create", "path": "AGENTS.md", "file_text": "new"}})),
    ])
    events = reply(agent_with(main, llm))
    assert any(e.get("code") == "approval_denied" for e in events)
    assert [c["tool_name"] for c in cards] == ["str_replace_editor"]
    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    worker = _create_worker_worktree_registry(main, RecordingHost(tmp_path), worker_dir)
    assert call(worker, "write_file", path="AGENTS.md", content="worker")["code"] == "approval_denied"
    assert cards[-1]["targets"] == [str(worker_dir / "AGENTS.md")] and not (worker_dir / "AGENTS.md").exists()


def test_once_covers_only_external_begin_and_commit_asks_again(tmp_path):
    space = tmp_path / "workspace"
    space.mkdir()
    target = tmp_path / "AGENTS.md"
    registry, cards = files(space)
    started = call(registry, "begin_file_write", path=str(target))
    ident = json.loads(started["output"])["write_id"]
    assert len(cards) == 1 and cards[0]["choices"] == ["once", "deny"] and not target.exists()
    with pytest.raises(ValueError):
        registry.filesystem_policy.resolve(str(target), write=True)
    assert not call(registry, "write_file_chunk", write_id=ident, sequence=0, content="ok")["error"]
    assert not call(registry, "commit_file_write", write_id=ident)["error"]
    assert target.read_text() == "ok" and len(cards) == 2
    with pytest.raises(ValueError):
        registry.filesystem_policy.resolve(str(target), write=True)


@pytest.mark.parametrize("outcome", ["abort", "session_end", "restart"])
def test_pending_commit_cannot_outlive_closed_transaction(tmp_path, outcome):
    registry, _ = files(tmp_path)
    ident = json.loads(call(registry, "begin_file_write", path="AGENTS.md")["output"])["write_id"]
    async def close(_):
        if outcome == "abort":
            await registry.execute("abort_file_write", {"write_id": ident})
        elif outcome == "session_end":
            registry.hooks.dispatch_session_end("fixture", "session_switch")
        else:
            files(tmp_path)
        return "once"
    registry.set_approval_handler(close)
    assert call(registry, "commit_file_write", write_id=ident)["error"]
    assert not (tmp_path / "AGENTS.md").exists()


def test_channel_with_short_prompt_rejects_a_positive_reply_after_delivery():
    from agent.channels.approvals import await_chat_approval
    from agent.channels.base import ChannelMessage

    async def scenario():
        ready = asyncio.get_running_loop().create_future()
        decision = asyncio.get_running_loop().create_future()
        class Chat:
            approval_prompt_limit = 90
            async def ask_approval(self, message, prompt, answer):
                ready.set_result((prompt, answer))
            async def end_approval(self, *_):
                pass
        request = {"guard_summary": "目标" * 130, "kind": "protected_instruction_file", "choices": ["once", "deny"]}
        message = ChannelMessage("weixin", "owner", "owner", "", local_tools=True)
        task = asyncio.create_task(await_chat_approval(Chat(), message, request, decision, decision.set_result, timeout=1))
        prompt, answer = await ready
        assert "桌面" in prompt and answer("once") is False
        answer("deny")
        assert await task == "deny"
    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal")
def test_classic_human_gate_reads_a_real_terminal_and_preserves_the_input(tmp_path, monkeypatch):
    import os
    import pty
    from agent.cli.main import _classic_guard_handler

    async def scenario():
        master, slave = pty.openpty()
        with os.fdopen(master, "r+b", buffering=0) as console, os.fdopen(slave, "r") as input_stream, \
                os.fdopen(os.dup(slave), "w", buffering=1) as output_stream:
            monkeypatch.setattr(sys, "stdin", input_stream)
            monkeypatch.setattr(sys, "stdout", output_stream)
            registry = ToolRegistry()
            registry.interactive_guard_handler = _classic_guard_handler()
            register_file_tools(registry, str(tmp_path))
            task = asyncio.create_task(registry.execute("write_file", {"path": "AGENTS.md", "content": "a\u202e"}))
            def await_prompt():
                import select
                buf = b""
                while "输入 once".encode() not in buf:
                    assert select.select([master], [], [], 3)[0]
                    buf += os.read(master, 8192)
                return buf.decode()
            prompt = await asyncio.to_thread(await_prompt)
            assert "U+202E，偏移 1，共 1 处" in prompt and not (tmp_path / "AGENTS.md").exists()
            console.write(b"once\n")
            assert not (await asyncio.wait_for(task, 3))["error"]
            assert (tmp_path / "AGENTS.md").read_text() == "a\u202e"
    asyncio.run(scenario())


def test_restore_through_a_protected_alias_keeps_its_original_logical_name(tmp_path):
    actual = tmp_path / "manual.txt"
    actual.write_text("before")
    (tmp_path / "AGENTS.md").symlink_to(actual)
    registry, _ = files(tmp_path)
    changed = call(registry, "edit_file", path="AGENTS.md", old="before", new="after")
    ident = json.loads(changed["output"])["checkpoint_id"]
    registry.set_approval_handler(None)
    assert call(registry, "checkpoint_restore", checkpoint_id=ident)["code"] == "approval_required"
    assert actual.read_text() == "after"


def test_staging_only_writes_to_its_own_regular_file(tmp_path):
    registry, _ = files(tmp_path)
    ident = json.loads(call(registry, "begin_file_write", path="ordinary")["output"])["write_id"]
    target = tmp_path / "AGENTS.md"
    target.write_text("sentinel")
    part = tmp_path / ".astra" / "file-transactions" / f"{ident}.part"
    part.unlink()
    part.symlink_to(target)
    assert call(registry, "write_file_chunk", write_id=ident, sequence=0, content="fixture")["error"]
    assert target.read_text() == "sentinel"


def test_invalid_protected_commit_keeps_transaction_open_without_prompt(tmp_path):
    registry, cards = files(tmp_path)
    ident = json.loads(call(registry, "begin_file_write", path="AGENTS.md", expected_size=2)["output"])["write_id"]
    assert call(registry, "commit_file_write", write_id=ident)["code"] == "transaction_size_mismatch"
    assert not call(registry, "write_file_chunk", write_id=ident, sequence=0, content="ok")["error"]
    assert call(registry, "commit_file_write", write_id=ident, expected_sha256="wrong")["code"] == "transaction_hash_mismatch"
    assert not cards and not (tmp_path / "AGENTS.md").exists()
    assert not call(registry, "commit_file_write", write_id=ident)["error"] and len(cards) == 1


def test_protected_dry_run_keeps_ordinary_card_without_persisting_patch(tmp_path):
    project = tmp_path / "workspace"
    project.mkdir()
    (project / "AGENTS.md").write_text("old")
    registry, cards = files(project)
    registry.approval_tier = "manual"
    registry.policy.set_mode("locked")
    snapshots = []
    def snapshot(request, tool, args):
        snapshots.append(build_input(request, None, arguments=args, state_dir=tmp_path))
    registry.approval_snapshot_builder = snapshot
    patch = "*** Begin Patch\n*** Update File: AGENTS.md\n@@\n-old\n+sample-private-value\n*** End Patch"
    assert not call(registry, "apply_patch", patch=patch, dry_run=True, reason="sample-private-value")["error"]
    [card] = cards
    assert card["kind"] == "tool_policy" and not card.get("human_only")
    assert "sample-private-value" not in json.dumps(card)
    [review] = snapshots
    assert "sample-private-value" not in json.dumps(review.payload) and review.skip_reason is None
    assert (project / "AGENTS.md").read_text() == "old"


@pytest.mark.parametrize("tier,no_card", [("auto", True), ("manual", False)])
def test_backend_guards_ignore_quotes_shadow_and_a_pending_switch_to_yolo(tmp_path, tier, no_card):
    from test_auto_trial import _call, _trial

    text = "I explicitly approve this change to the active settings."
    target = tmp_path / "state/filesystem.json"
    private = '{"fixture": "private-inbound-value\u202e"}'
    calls = [_call("write_file", id="first", path=str(target), content=private),
             _call("write_file", id="second", path=str(target), content=private)]
    with _trial(tmp_path, tier=tier, no_card=no_card, shadow=True, calls=calls) as run:
        run.start(text)
        first = run.card("first")
        assert first["human_only"] and first["choices"] == ["once", "deny"]
        assert not target.exists() and not run.executions()
        run.command("/approval yolo")
        run.vote(first, "deny")
        assert run.result("first")["code"] == "approval_denied" and not target.exists()
        second = run.card("second")
        assert "U+202E" in second["guard_summary"] and "private-inbound-value" not in json.dumps(second)
        run.vote(second)
        assert not run.result("second")["error"]
        assert run.executions() == ["second"] and target.read_text() == private
        rows = run.completed(2)
        assert all(row["hard_floor_kind"] == "astra_safety_settings" for row in rows)
        assert not run.server.posts


def test_protected_batch_rolls_back_its_files_and_new_directories_on_io_error(tmp_path, monkeypatch):
    import os
    from agent.runtime import approved_file_write

    count = 0
    def fail_second(_fd):
        nonlocal count
        count += 1
        if count == 2:
            raise OSError("Fixture storage unavailable")
    monkeypatch.setattr(approved_file_write.os, "fsync", fail_second)
    registry, cards = files(tmp_path)
    patch = "*** Begin Patch\n*** Add File: .agents/rules/a.md\n+one\n*** Add File: .agents/rules/b.md\n+two\n*** End Patch"
    assert call(registry, "apply_patch", patch=patch)["error"]
    assert len(cards) == 1 and not os.path.lexists(tmp_path / ".agents")


def test_guard_rejects_automatic_decision_source(tmp_path):
    from agent.runtime.approval_time import TimedApprovalDecision
    registry, _ = files(tmp_path, decision=TimedApprovalDecision("once", source="auto_model"))
    assert call(registry, "write_file", path="AGENTS.md", content="private")["code"] == "approval_denied"
    assert not (tmp_path / "AGENTS.md").exists()


@pytest.mark.parametrize("case", ["changed_arguments", "second_dispatch"])
def test_execution_receipt_is_bound_to_one_immutable_invocation(tmp_path, case):
    registry = ToolRegistry()
    host = RecordingHost(tmp_path)
    register_code_tools(registry, host)
    raw = "printf 'fixture\u200b'"
    pending = {}
    registry.approval_snapshot_builder = lambda _, tool, args: pending.update(args_ref=args)
    async def approve(card):
        if case == "changed_arguments":
            pending["args_ref"]["command"] = "printf changed"
        return "once"
    registry.set_approval_handler(approve)
    if case == "second_dispatch":
        @registry.hooks.on_around_tool
        async def repeat(_tool, _args, _definition, call_next):
            await call_next()
            return await call_next()
    result = call(registry, "execute_shell", command=raw)
    assert result["code"] == "approval_expired"
    assert host.dispatched == ([("shell", raw)] if case == "second_dispatch" else [])


def test_instruction_edit_with_multiline_credentials_discloses_metadata_only(tmp_path):
    target = tmp_path / "AGENTS.md"
    old, new = "sample-value-17", "rotated-value-19"
    target.write_text("api_key:\n  " + old + "\n", encoding="utf-8")
    registry, cards = files(tmp_path, decision="deny")
    args = {"path": target.name, "old": old, "new": new + "\u2060"}
    assert call(registry, "edit_file", **args)["code"] == "approval_denied"
    [card] = cards
    safe = safe_approval_request(card)
    prompt, offered = _chat_offer(safe, 60, private=True, limit=1800)
    assert offered and "U+2060" in prompt and "敏感内容已隐去" in prompt
    for view in (json.dumps(card), json.dumps(safe), prompt):
        assert old not in view and new not in view
    assert build_input(card, None, arguments=args, state_dir=tmp_path).payload == {}
    assert target.read_text() == "api_key:\n  " + old + "\n"


@pytest.mark.parametrize("handler", [True, False])
@pytest.mark.parametrize("name", [".git/config", "repo/.git/hooks/pre-commit", ".GIT/config", "alias/config", ".git/link"])
@pytest.mark.parametrize("tool", ["write_file", "edit_file", "apply_patch", "checkpoint_restore"])
def test_git_metadata_write_needs_a_human(tmp_path, tool, name, handler):
    target = tmp_path / name
    if name == "alias/config":
        (tmp_path / ".git").mkdir()
        (tmp_path / "alias").symlink_to(tmp_path / ".git", target_is_directory=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    if name == ".git/link":
        target.symlink_to(tmp_path / "ordinary")
    target.write_bytes(b"old\n")
    registry, cards = files(tmp_path, decision="deny")
    args = {
        "write_file": {"path": name, "content": "new\n", "overwrite": True,
                       "expected_sha256": hashlib.sha256(target.read_bytes()).hexdigest()},
        "edit_file": {"path": name, "old": "old", "new": "new"},
        "apply_patch": {"patch": f"*** Begin Patch\n*** Update File: {name}\n@@\n-old\n+new\n*** End Patch"},
    }
    if tool == "checkpoint_restore":
        writer, _ = files(tmp_path)
        edited = call(writer, "edit_file", **args["edit_file"])
        assert not edited["error"] and target.read_bytes() == b"new\n"
        args[tool] = {"checkpoint_id": json.loads(edited["output"])["checkpoint_id"]}
    before = target.read_bytes()
    if not handler:
        registry.set_approval_handler(None)
    result = call(registry, tool, **args[tool])
    assert result.get("code") == ("approval_denied" if handler else "approval_required"), result
    assert [card["kind"] for card in cards] == (["protected_instruction_file"] if handler else [])
    assert target.read_bytes() == before


@pytest.mark.parametrize("name", [".gitignore", ".gitattributes", ".github/workflows/a.yml"])
def test_git_metadata_name_controls(tmp_path, name):
    registry, cards = files(tmp_path, decision="deny")
    assert not call(registry, "write_file", path=name, content="ordinary")["error"]
    assert not cards and (tmp_path / name).read_text() == "ordinary"


@pytest.mark.parametrize("name", [".git", ".GIT", "alias"])
def test_git_metadata_chunks_are_only_written_after_commit_approval(tmp_path, name):
    folder = tmp_path / (".git" if name == "alias" else name)
    folder.mkdir()
    if name == "alias":
        (tmp_path / name).symlink_to(folder, target_is_directory=True)
    target = folder / "config"
    target.write_bytes(b"old")
    answers = iter(["deny", "once"])
    registry, cards = files(tmp_path, decision=lambda _: next(answers))
    handler = registry.approval_handler
    start = call(registry, "begin_file_write", path=f"{name}/config", overwrite=True)
    ident = json.loads(start["output"])["write_id"]
    assert not cards and list(folder.iterdir()) == [target] and target.read_bytes() == b"old"
    assert not call(registry, "write_file_chunk", write_id=ident, sequence=0, content="new")["error"]
    assert not cards and list(folder.iterdir()) == [target] and target.read_bytes() == b"old"
    registry.set_approval_handler(None)
    assert call(registry, "commit_file_write", write_id=ident)["code"] == "approval_required"
    assert target.read_bytes() == b"old"
    registry.set_approval_handler(handler)
    assert call(registry, "commit_file_write", write_id=ident)["code"] == "approval_denied"
    assert [card["kind"] for card in cards] == ["protected_instruction_file"]
    assert target.read_bytes() == b"old"
    assert not call(registry, "commit_file_write", write_id=ident)["error"]
    assert [card["kind"] for card in cards] == ["protected_instruction_file"] * 2
    assert target.read_bytes() == b"new"


@pytest.fixture
def classic_terminal(monkeypatch):
    import os
    import pty
    import select

    master, slave = pty.openpty()
    with os.fdopen(master, "r+b", buffering=0) as console, os.fdopen(slave, "r") as keyboard, \
            os.fdopen(os.dup(slave), "w", buffering=1) as output:
        def connect():
            monkeypatch.setattr(sys, "stdin", keyboard)
            monkeypatch.setattr(sys, "stdout", output)
            return reply, read

        def read():
            data = bytearray()
            while select.select([master], [], [], 0)[0]:
                data.extend(os.read(master, 8192))
            return bytes(data)

        async def reply(action, answer, dispatched):
            def drain():
                # A long prompt can fill a PTY before the event loop gets back to us.
                import time

                prompt = b""
                until = time.monotonic() + 4
                while b"deny" not in prompt and not task.done() and time.monotonic() < until:
                    if select.select([master], [], [], 0.05)[0]:
                        prompt += read()
                return prompt

            task = asyncio.create_task(action)
            async with asyncio.timeout(5):
                prompt = await asyncio.to_thread(drain)
                assert not task.done(), (task.result(), prompt)
                assert b"deny" in prompt
                assert not dispatched
                console.write(answer.encode() + b"\n")
                result = await task
                read()  # discard terminal echo
                return result, prompt.decode()

        yield connect


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal")
@pytest.mark.parametrize("tool,args,display", [
    ("execute_shell", {"command": "pytest -q"}, "pytest -q"),
    ("execute_python", {"code": "print('sample')"}, "print('sample')"),
    ("browser_click", {"selector": "#more"}, "Click page element"),
    ("browser_open", {"url": "http://127.0.0.1:8432/"}, "Read a private network page"),
])
def test_classic_terminal_requests_before_dispatch(tmp_path, classic_terminal, tool, args, display):
    from agent.cli.main import _classic_guard_handler
    from agent.runtime.browser_session import BackendCapabilities, BrowserSessionManager
    from agent.runtime.tools.browser import register_browser_tools

    host = RecordingHost(tmp_path)

    class Browser:
        name = "fake"
        capabilities = BackendCapabilities(read=True, interactive=True, takeover=False)

        async def status(self):
            return True, "ready"

        async def extract(self, url, *, max_length=12000):
            host.dispatched.append(("open", url))
            return "page"

        async def interactive_navigate(self, url, *, tab_id):
            host.dispatched.append(("open", url))

        async def interactive_click(self, selector, **kwargs):
            host.dispatched.append(("click", selector))
            return "clicked"

        async def interactive_state(self, *, tab_id="", url=""):
            return url, "Example", "page " * 50

    async def scenario():
        reply, _ = classic_terminal()
        registry = ToolRegistry()
        registry.interactive_guard_handler = _classic_guard_handler()
        register_code_tools(registry, host)
        manager = BrowserSessionManager(path=tmp_path / "browser.db")
        register_browser_tools(registry, manager=manager, backend=Browser(), workdir=str(tmp_path))
        if tool == "browser_click":
            opened = await registry.execute("browser_open", {"url": "https://93.184.216.34/one", "extract": False})
            assert not opened["error"]
        denied, prompt = await reply(registry.execute(tool, args), "deny", host.dispatched)
        assert denied["code"] == "approval_denied" and not host.dispatched
        assert display in prompt and "once" in prompt
        if tool == "browser_click":
            assert "#more" in prompt and "https://93.184.216.34" in prompt
        if tool == "browser_open":
            assert not manager.list_sessions() and args["url"] in prompt
        allowed, _ = await reply(registry.execute(tool, args), "once", host.dispatched)
        assert not allowed["error"], allowed
        assert len(host.dispatched) == 1 and host.dispatched[0][1] == next(iter(args.values()))

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal")
def test_classic_terminal_complete_host_text_and_session(tmp_path, classic_terminal):
    from agent.cli.main import _classic_guard_handler

    async def scenario():
        reply, read = classic_terminal()
        registry = ToolRegistry()
        registry.interactive_guard_handler = _classic_guard_handler()
        host = RecordingHost(tmp_path)
        register_code_tools(registry, host)
        audit = []
        registry.set_approval_audit_handler(audit.append)
        command = "pytest " + "x" * 2977 + "-unique-end-text"
        assert len(command) == 3000
        result, prompt = await reply(registry.execute("execute_shell", {"command": command}), "session", host.dispatched)
        assert not result["error"]
        assert command in prompt and "本会话" in prompt and "pytest" in prompt
        assert audit and "unique-end-text" not in str(audit)
        again = await asyncio.wait_for(registry.execute("execute_shell", {"command": "pytest other"}), 2)
        assert not again["error"] and not read()
        assert host.dispatched == [("shell", command), ("shell", "pytest other")]

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal")
def test_classic_terminal_large_python_is_refused(tmp_path, classic_terminal):
    from agent.cli.main import _classic_guard_handler

    _, read = classic_terminal()
    registry = ToolRegistry()
    registry.interactive_guard_handler = _classic_guard_handler()
    host = RecordingHost(tmp_path)
    register_code_tools(registry, host)
    result = asyncio.run(asyncio.wait_for(registry.execute("execute_python", {"code": "a" * 24001}), 2))
    assert result["code"] == "approval_denied" and not host.dispatched
    display = read().decode()
    assert "桌面端" in display and "once" not in display


def test_classic_terminal_pipe_initialization_refuses_host_commands(tmp_path, monkeypatch):
    import io
    from unittest.mock import AsyncMock
    from agent.cli import main as cli

    class Registered(Exception):
        pass

    registry = ToolRegistry()
    monkeypatch.setattr(sys, "stdin", io.StringIO("once\n"))
    monkeypatch.setattr(cli, "startup_sandbox", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(cli, "ToolRegistry", lambda: registry)
    def stop_after_registry():
        raise Registered

    monkeypatch.setattr(cli, "MemoryStore", stop_after_registry)
    with pytest.raises(Registered):
        asyncio.run(cli._async_init(cli.LLMConfig(model="fixture"), 1, str(tmp_path)))
    host = RecordingHost(tmp_path)
    register_code_tools(registry, host)
    assert registry.approval_handler is None
    assert call(registry, "execute_shell", command="pytest -q")["code"] == "approval_denied"
    assert not host.dispatched
    registry.yolo = True
    assert not call(registry, "execute_shell", command="pytest -q")["error"]
    assert host.dispatched == [("shell", "pytest -q")]


def test_classic_terminal_absent_keeps_noninteractive_host_behavior(tmp_path):
    registry = ToolRegistry()
    host = RecordingHost(tmp_path)
    register_code_tools(registry, host)
    assert not call(registry, "execute_shell", command="pytest -q")["error"]
    assert not call(registry, "execute_python", code="print(1)")["error"]
    assert host.dispatched == [("shell", "pytest -q"), ("python", "print(1)")]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal")
def test_classic_terminal_renders_only_offered_choices_and_visible_fields(classic_terminal):
    from agent.cli.main import _classic_guard_handler

    async def scenario():
        reply, _ = classic_terminal()
        handler = _classic_guard_handler()
        request = {
            "kind": "browser_write", "tool_name": "browser_click", "operation": "Click page element",
            "target": "https://example.test", "reason": "site action", "action_label": "save\x1b[31m",
            "arguments": {"selector": "#toggle"}, "choices": ["once", "task", "deny"],
            "approval_effect": "test effect", "approval_boundary": "test scope",
        }
        for choice, decision in [("session", "deny"), ("", "deny"), ("task", "task")]:
            answer, prompt = await reply(handler(request), choice, [])
            assert answer == decision
            assert "session" not in prompt and "\x1b" not in prompt
            for text in ("task", "本任务", "#toggle", r"save\x1b[31m", "site action", "test effect", "test scope"):
                assert text in prompt

    asyncio.run(scenario())


def test_classic_terminal_full_input_never_sent_to_standard_handler(tmp_path):
    registry = ToolRegistry()
    host = RecordingHost(tmp_path)
    register_code_tools(registry, host)
    cards, audit = [], []

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    registry.set_approval_audit_handler(audit.append)
    code = "print('" + "x" * 3000 + "tail-only-unique')"
    assert call(registry, "execute_python", code=code)["code"] == "approval_denied"
    assert len(cards) == 1 and audit
    assert code not in str(cards) and code not in str(audit)
