"""Route channel messages through the main Astra agent without context leaks."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import replace
from typing import Any, NamedTuple, Protocol
from pathlib import Path

from agent.runtime.followups.turns import followup_turn
from agent.core.msg import ContentBlock, Msg
from agent.runtime.async_io import durable_io
from agent.runtime import conversation_folder
from agent.runtime.tools.grants import enter_grant_space, leave_grant_space
from agent.runtime.tools.access_scope import CHAT_TOOLS, tool_access_scope
from agent.runtime.usage import reset_usage_context, set_usage_context
from agent.runtime.prompt_budget import prompt_token_budget
from agent.runtime.prompts import channel_prompt_profile
from agent.runtime.context import AgentContext
from agent.runtime.interrupted_batch import recover_tool_batch
from agent.runtime.context_compressor import ContextCompressor
from agent.runtime.json_preferences import update_preferences
from agent.runtime.jobs.store import note_interaction
from agent.runtime.paths import state_dir, state_path
from agent.runtime.session_recall import TurnMessages, hide_turn_messages, restore_turn_messages
from agent.runtime.session_store import SessionWriteConflict
from agent.ui.session_ownership import SessionLeaseUnavailable, claim_session

from .base import ChannelMessage, ProgressSink, ReplySink


logger = logging.getLogger(__name__)
active_channel: contextvars.ContextVar[str] = contextvars.ContextVar(
    "astra_active_channel",
    default="",
)
active_channel_message: contextvars.ContextVar[ChannelMessage | None] = (
    contextvars.ContextVar("astra_active_channel_message", default=None)
)
# What a channel turn sent besides text ("file", "voice"). A list the turn's tools append to,
# since a tool may run in a task of its own, where setting a variable would not reach the turn.
channel_turn_media: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "astra_channel_turn_media", default=None,
)
# Delivery-only notices. Never add these to model history or the archived assistant reply.
channel_turn_notices: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "astra_channel_turn_notices", default=None,
)


def _channel_style(channel: str) -> str:
    """How to talk on a channel, added to the system prompt of its conversations only."""
    if channel == "weixin":
        from .weixin import CHAT_STYLE

        return CHAT_STYLE
    return ""


# A message that is nothing but one of these starts a new conversation with that chat.
NEW_CONVERSATION_COMMANDS = frozenset({"/new", "/reset"})
NEW_CONVERSATION_REPLY = "已开始新的对话，之前的聊天记录都保存着。"
SESSION_LEASE_BUSY_REPLY = "这个对话正在别的 Astra 窗口里打开，请关掉后再发一次"


def channel_conversations_path() -> Path:
    """Which conversation each chat is in now, when it started a new one with /new."""
    return state_path("channels", "conversations.json")


def channel_session_name(message: ChannelMessage) -> str:
    kind = "group" if message.is_group else "private"
    identity = f"{message.channel}:{kind}:{message.conversation_id}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    base = f"channel_{message.channel}_{kind}_{digest}"
    # Revoking local access must never hydrate an old owner conversation containing local data.
    return base + ("_chat_v1" if message.channel in {"qq", "weixin"} and not message.local_tools else "")


class ChannelArchive(Protocol):
    """Archive one message; return where it was written so the turn can keep it out of search."""

    def __call__(self, session_name: str, role: str, text: str, *,
                 persona: str, workspace: str) -> Awaitable[TurnMessages | None]: ...


class AgentChannelRouter:
    """Serialize use of a stateful ReActAgent and park one context per chat."""

    class WindowView(NamedTuple):
        """The window's own conversation and model client."""
        context: Any
        llm: Any

    def __init__(self, agent, turn_lock: asyncio.Lock, session_root: Path,
                 *, admission: Callable[[], bool] | None = None,
                 model_for: Callable[[str], Any] | None = None, tasks: Any = None,
                 work_settings: Callable[[], Mapping[str, Any]] | None = None,
                 archive: ChannelArchive | None = None,
                 on_weixin_message: Callable[[AgentContext, ChannelMessage], str | None] | None = None):
        self.agent = agent
        self.turn_lock = turn_lock
        self.session_root = Path(session_root)
        self.admission = admission or (lambda: True)
        # A channel's own model client, or None to answer with the agent's.
        self.model_for = model_for or (lambda channel: None)
        # The work agent's own settings that a private mode of the window (/bar, /minimal, a local mode) has
        # replaced on the agent, by attribute; empty in work mode. A chat's turn runs with them.
        self.work_settings = work_settings or (lambda: {})
        # The task store, when there is one: each chat turn is recorded there as a run with
        # its steps, like a desktop turn, so the activity page shows what Astra did in chats.
        self.tasks = tasks
        self.archive = archive
        self.on_weixin_message = on_weixin_message
        self._contexts: dict[str, AgentContext] = {}
        self._template = agent.context
        # The window's own, put aside while a chat's turn borrows agent.context and agent.llm.
        self._lent: AgentChannelRouter.WindowView | None = None
        # The channel of that turn ("weixin", "qq").
        self._borrower = ""
        # The window's own values of the agent settings that turn runs with in their place.
        self._window_settings: dict[str, Any] = {}

    def window_setting(self, attribute: str) -> Any:
        """The window's own value of an agent setting: while a chat's turn runs with the work agent's
        value in its place, the one the turn put aside; otherwise the agent's."""
        if attribute in self._window_settings:
            return self._window_settings[attribute]
        return getattr(self.agent, attribute)

    def window_view(self) -> AgentChannelRouter.WindowView:
        """The window's own conversation and model client. A chat's turn borrows agent.context and agent.llm
        and keeps the window's aside until it ends; a window command (/effort, /model) or what the window is told
        about its model must use these, so it never reaches a chat's client or conversation."""
        return self._lent or self.WindowView(self.agent.context, self.agent.llm)

    @property
    def borrower(self) -> str:
        """The channel whose turn has borrowed the agent ("weixin", "qq"), or "" while the window has it. What
        needs the agent itself, not only the window's conversation (/reset, another session, a mode, /compress,
        /reload), has to wait until that turn ends."""
        return self._borrower if self._lent is not None else ""

    def parked_contexts(self) -> list[tuple[str, AgentContext]]:
        """Each chat's conversation this process holds between its turns, by session name."""
        return list(self._contexts.items())

    def release_contexts(self) -> None:
        """Forget conversations and their leases after the channel has drained."""
        self._contexts.clear()

    @staticmethod
    def _current_sessions() -> dict:
        try:
            data = json.loads(channel_conversations_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _session_name(self, message: ChannelMessage) -> str:
        """The chat's current conversation: the first one, or the last started with /new."""
        base = channel_session_name(message)
        current = self._current_sessions().get(base)
        return current if isinstance(current, str) and current.startswith(f"{base}_") else base

    async def _start_new_conversation(self, message: ChannelMessage) -> str:
        """Close the chat's conversation (kept on disk) and send its next message to a new one."""
        base = channel_session_name(message)
        old = self._session_name(message)
        context = self._contexts.pop(old, None)
        if context is not None:
            await context.save_async()
            context.record_session_end("new_conversation")
        stamp = time.strftime("%Y%m%d_%H%M%S")
        name, n = f"{base}_{stamp}", 1
        while name == old or any(self.session_root.glob(f"{name}.*")):
            n += 1
            name = f"{base}_{stamp}_{n}"
        await asyncio.to_thread(update_preferences, channel_conversations_path(),
                                lambda data: data.__setitem__(base, name), keep_unreadable=False)
        logger.info("channel %s started a new conversation", message.channel)
        return NEW_CONVERSATION_REPLY

    async def _start_task(self, message: ChannelMessage, context: AgentContext) -> str:
        if self.tasks is None:
            return ""
        task_id = ""
        model = getattr(getattr(self.agent.llm, "config", None), "model", "")
        session_id = context.session_scope

        def start() -> None:
            nonlocal task_id
            run = self.tasks.start_run(
                f"channel:{message.channel}:{uuid.uuid4().hex}",
                (message.text or message.attachments.partition("\n")[0])[:8000],
                session_id=session_id, session_path=context.session_path, model=model, source=message.channel)
            task_id = str(run.get("id") or "")

        try:
            await durable_io(start)
        except asyncio.CancelledError:
            # The write can commit after cancellation, before handle() receives the ID.
            if task_id:
                await self._finish_task(task_id, "cancelled")
            raise
        except Exception:
            logger.exception("channel turn not recorded in the task store")
        return task_id

    async def _finish_task(self, task_id: str, outcome: str) -> None:
        try:
            await durable_io(self.tasks.finish_run, task_id, outcome)
        except Exception:
            logger.exception("channel turn outcome not recorded in the task store")

    async def _archive_message(self, session_name: str, context: AgentContext, role: str,
                               text: str) -> TurnMessages | None:
        if self.archive is None:
            return None
        try:
            written = await self.archive(session_name, role, text, persona=context.persona_id,
                                         workspace=context.workspace or conversation_folder.current_folder())
        except Exception as exc:
            logger.warning("Channel archive write failed (%s)", type(exc).__name__)
            return None
        return written if isinstance(written, TurnMessages) else None

    async def record_outbound(self, channel: str, conversation_id: str, text: str) -> None:
        """Keep a message Astra sent on its own, such as a job result, in that private chat's
        conversation, so the person's reply ("tell me more about the second one") has it."""
        message = ChannelMessage(channel=channel, conversation_id=conversation_id, sender_id=conversation_id,
                                 text="", local_tools=channel == "weixin")
        async with self.turn_lock:
            session_name = self._session_name(message)
            try:
                context = self._context(session_name, channel)
                context.add_assistant(text)
                await context.save_async()
            except (SessionLeaseUnavailable, SessionWriteConflict) as exc:
                logger.error("channel outbound history not saved: %s", exc)
                return
            # This private delivery has no owner authorization for a QQ recipient.
            if channel != "qq":
                await self._archive_message(session_name, context, "assistant", text)

    def _budget(self, llm) -> int:
        """Compact a channel conversation for the model answering it: its own, or the window's."""
        config = getattr(llm, "config", None)
        limit = getattr(config, "context_limit", None)
        if config is None or not limit:
            return self._template.max_prompt_tokens
        return prompt_token_budget(limit, config.max_tokens, model=config.model, provider=config.provider,
                                   auto_compact_token_limit=config.auto_compact_token_limit)

    def _context(self, session_name: str, channel: str = "") -> AgentContext:
        cached = self._contexts.get(session_name)
        if cached is not None:
            return cached
        template = self._template
        context = AgentContext(
            system_prompt=template.system_prompt,
            max_messages=template.max_messages,
            max_prompt_tokens=template.max_prompt_tokens,
            show_reasoning=False,
        )
        context.persona_id = template.persona_id
        context.persona_definition_version = template.persona_definition_version
        context.persona_state_revision = template.persona_state_revision
        context.persona_active_mode = template.persona_active_mode
        context.persona_relationship_context = template.persona_relationship_context
        context.persona_affect = template.persona_affect
        context.set_stable_system_suffix(getattr(template, "_stable_system_suffix", ""))
        # Not in the suffix: guidance rebuilds that at each turn from the conversation's own snapshot.
        context.set_channel_style(_channel_style(channel))
        context.set_tools_token_cost(getattr(template, "_tools_token_cost", 0))
        context.compressor = ContextCompressor(self.agent.llm)
        context.enforce_session_ownership = True
        context.set_session(str(self.session_root / f"{session_name}.json"))
        context.load()
        recover_tool_batch(context, self.tasks, mark=True)
        conversation_folder.rebind_system_context(context, "channel")
        self._use_channel_persona(context, channel)
        self._contexts[session_name] = context
        return context

    def _use_channel_persona(self, context: AgentContext, channel: str) -> None:
        """A channel's own version of the selected persona, when there is one (WeChat: tone, no actions).

        A conversation still on another persona switches when it is opened: its system prompt is
        rebuilt once and later turns keep that prefix. One already on the version is left as it is.
        """
        template = self._template
        profile = channel_prompt_profile(template.persona_id, channel)
        if profile is None or (context.persona_id, context.persona_definition_version) == (profile.name, profile.version):
            return
        state = replace(profile.default_state(), relationship_context=template.persona_relationship_context,
                        affect=template.persona_affect)
        context.set_persona(state, profile.system_prompt(state))

    def _chat_context(self, session_name: str) -> AgentContext:
        """Contacts never inherit the owner's prompt, persona relationship or static suffix."""
        if session_name not in self._contexts:
            context = AgentContext(system_prompt=(
                "You are Astra, a helpful chat assistant. Answer this contact using conversation "
                "content and available public web tools. Local files, history, memories and system "
                "operations require the owner's separate authorization."),
                max_prompt_tokens=self._template.max_prompt_tokens, show_reasoning=False)
            context.compressor = ContextCompressor(self.agent.llm)
            context.enforce_session_ownership = True
            context.set_session(str(self.session_root / f"{session_name}.json"))
            context.load()
            recover_tool_batch(context, self.tasks, mark=True)
            conversation_folder.rebind_system_context(context, "channel")
            self._contexts[session_name] = context
        return self._contexts[session_name]

    def _use_turn_settings(self, saved: dict[str, Any], restricted: bool) -> None:
        """Set on the agent what a chat's turn runs with, keeping in ``saved`` what each setting replaced.

        A private mode of the window (/bar, /minimal, a local mode) puts its own memory, tools and runtime providers
        on the agent itself. A chat's turn runs with the work agent's own instead, the same whatever the
        window's mode; the mode gets its own back when the turn ends. A contact's QQ or WeChat turn then gets no owner
        context and only the chat tools.
        """
        def use(attribute: str, value: Any) -> None:
            saved.setdefault(attribute, getattr(self.agent, attribute, None))
            setattr(self.agent, attribute, value)

        for attribute, value in self.work_settings().items():
            use(attribute, value)
        if restricted:
            work_tools = getattr(self.agent, "tool_allowlist", None)
            for attribute in ("memory_store", "memory_router", "memory_retainer", "external_memory_provider",
                              "context_index_broker", "runtime_context_provider", "runtime_turn_context_provider",
                              "_turn_context_key", "_turn_context_block", "_standing_memory_block"):
                if hasattr(self.agent, attribute):
                    use(attribute, "" if attribute.startswith("_") else None)
            for attribute in ("recent_chat_provider", "_recent_chat", "_recent_chat_read"):
                if hasattr(self.agent, attribute):
                    use(attribute, None)
            use("tool_allowlist", set(CHAT_TOOLS if work_tools is None else CHAT_TOOLS & work_tools))
            # Reuse the runtime's zero-injection contract: no project/skill guidance from the owner.
            use("minimal_mode", True)

    async def handle(
        self,
        message: ChannelMessage,
        reply_sink: ReplySink | None = None,
    ) -> str:
        if not self.admission():
            return "Astra is preparing a restart. Please retry after it reconnects."
        session_name = self._session_name(message)
        async with self.turn_lock:
            if not self.admission():
                return "Astra is preparing a restart. Please retry after it reconnects."
            restricted = message.channel in {"qq", "weixin"} and not message.local_tools
            try:
                if (not message.images and not message.attachments
                        and message.text.strip().lower() in NEW_CONVERSATION_COMMANDS):
                    lease = claim_session(self.session_root / f"{session_name}.json")
                    try:
                        return await self._start_new_conversation(message)
                    finally:
                        del lease
                context = self._chat_context(session_name) if restricted else self._context(session_name, message.channel)
            except SessionLeaseUnavailable as exc:
                logger.error("channel turn could not take the session lease: %s", exc)
                return SESSION_LEASE_BUSY_REPLY
            except SessionWriteConflict as exc:
                logger.error("channel history not saved: %s", exc)
                return ""
            note_interaction(state_dir())
            llm = self.model_for(message.channel)
            context.max_prompt_tokens = self._budget(llm)
            previous = self.agent.context
            previous_llm = self.agent.llm
            self._lent = self.WindowView(previous, previous_llm)
            self._borrower = message.channel
            self.agent.context = context
            if llm is not None:
                self.agent.llm = llm
            if context.compressor is not None:
                context.compressor.llm = self.agent.llm
            token = active_channel.set(message.channel)
            # This chat's own approvals: the desktop's grants never cover it, nor another chat's.
            space_token = enter_grant_space(f"channel:{session_name}")
            usage_tokens = set_usage_context(source="channel", session=session_name)
            message_token = active_channel_message.set(message)
            media: list[str] = []
            media_token = channel_turn_media.set(media)
            notices: list[str] = []
            notices_token = channel_turn_notices.set(notices)
            # What the turn's settings replaced on the agent, given back when it ends.
            saved: dict[str, Any] = {}
            self._window_settings = saved
            ceiling = tool_access_scope.get()
            allowed = (CHAT_TOOLS if ceiling is None else ceiling & CHAT_TOOLS) if restricted else ceiling
            access_token = tool_access_scope.set(allowed)
            task_id, outcome = "", "failed"
            hidden_token = None
            try:
                self._use_turn_settings(saved, restricted)
                followup_place = ""
                if self.on_weixin_message is not None and message.channel == "weixin" and not message.is_group:
                    followup_place = self.on_weixin_message(context, message) or ""
                content = message.text
                if message.is_group and message.sender_name:
                    content = f"[QQ 群成员 {message.sender_name}]\n{content}"
                # The person's words and what they sent are separate blocks; a provider takes no empty one.
                content_blocks = [ContentBlock.text(block) for block in (content, message.attachments) if block]
                content_blocks.extend(
                    ContentBlock.image_url(image.data_url)
                    for image in message.images
                )
                msg = Msg(
                    sender=message.sender_id,
                    role="user",
                    content=content_blocks,
                    metadata={
                        "channel": message.channel,
                        "channel_session": session_name,
                        "channel_message_id": message.message_id,
                    },
                )
                task_id = await self._start_task(message, context)
                if task_id:
                    msg.metadata["task_id"] = task_id
                chunks: list[str] = []
                phase_chunks: list[str] = []
                archive_turn = self.archive is not None and not restricted and not message.is_group
                archive_chunks: list[str] = []

                async def flush_phase() -> None:
                    if reply_sink is None or not phase_chunks:
                        return
                    phase = "".join(phase_chunks).strip()
                    phase_chunks.clear()
                    if phase:
                        try:
                            await reply_sink(phase)
                        except Exception as exc:
                            # Only the transport knows which pieces can safely be sent again.
                            # Losing a progress message must not abandon a live tool batch.
                            logger.warning("channel %s reply delivery failed (%s)", message.channel, type(exc).__name__)

                # What the runtime said about an error the turn went on from.
                notice = ""
                if archive_turn:
                    # session_search must not hand this turn its own request back.
                    hidden_token = hide_turn_messages(await self._archive_message(
                        session_name, context, "user", msg.get_text() or "(empty message)"))
                with followup_turn(followup_place):
                    async with aclosing(self.agent.reply_stream(msg)) as stream:
                        async for event in stream:
                            if event.get("type") == "chunk":
                                chunk = str(event.get("content") or "")
                                chunks.append(chunk)
                                phase_chunks.append(chunk)
                                if archive_turn:
                                    archive_chunks.append(chunk)
                            elif event.get("type") == "tool_calls":
                                # A ReAct tool call closes the current assistant phase.
                                # Send its prose now instead of holding every phase until
                                # the entire tool/task loop completes.
                                await flush_phase()
                            elif event.get("type") == "error":
                                if event.get("cancelled") is True or event.get("code") == "cancelled":
                                    # The runtime also translates cancellation of a child
                                    # request into an event. Keep an online inbox serving
                                    # later messages. Only a transport stop leaves the
                                    # pending input for the next owner to acknowledge.
                                    task = asyncio.current_task()
                                    if task is not None and not task.cancelling():
                                        outcome = "cancelled"
                                        return "这条消息还没处理完，任务已中断。需要的话请再发一次。"
                                    raise asyncio.CancelledError
                                chunk = f"[Error: {event.get('message', 'Request failed')}]"
                                if event.get("recoverable"):
                                    # The runtime discarded a response and asked again, or stopped the tools and
                                    # answers from what it has. That is for the person only if no answer follows.
                                    notice = chunk
                                elif not chunks:
                                    chunks.append(chunk)
                                    phase_chunks.append(chunk)
                if notice and not chunks:
                    chunks.append(notice)
                    phase_chunks.append(notice)
                if notices:
                    note = "\n\n" + "\n".join(dict.fromkeys(notices))
                    chunks.append(note)
                    phase_chunks.append(note)
                if not isinstance(reply_sink, ProgressSink):
                    await flush_phase()
                context.save()
                # A saved turn owes only its final text. Archive and task
                # bookkeeping can still be interrupted by a channel handover.
                outcome = "completed"
                response = "".join(chunks).strip() or ("" if media else "(no response)")
                if reply_sink is not None and chunks:
                    response = "".join(phase_chunks).strip() if isinstance(reply_sink, ProgressSink) else ""
                if isinstance(reply_sink, ProgressSink) and reply_sink.save_reply is not None:
                    await reply_sink.save_reply(response)
                if archive_chunks:
                    text = "".join(archive_chunks)
                    if text:
                        await self._archive_message(session_name, context, "assistant", text)
                return response
            except SessionWriteConflict as exc:
                logger.error("channel history not saved: %s", exc)
                return ""
            except asyncio.CancelledError:
                if outcome != "completed":
                    outcome = "cancelled"
                raise
            finally:
                if hidden_token is not None:
                    restore_turn_messages(hidden_token)
                tool_access_scope.reset(access_token)
                for attribute, value in saved.items():
                    setattr(self.agent, attribute, value)
                self._window_settings = {}
                channel_turn_media.reset(media_token)
                channel_turn_notices.reset(notices_token)
                active_channel_message.reset(message_token)
                reset_usage_context(usage_tokens)
                leave_grant_space(space_token)
                active_channel.reset(token)
                self.agent.context = previous
                self.agent.llm = previous_llm
                self._lent = None
                self._borrower = ""
                # Restore the whole window before any cancellable wait. The
                # turn lock stays held until the journal has settled.
                if task_id:
                    await self._finish_task(task_id, outcome)
